"""原始运费不变，用本人可见的同条件确认记录校准下一次建议。"""
import hashlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.core.errors import AppError, ErrorCode
from app.modules.pricing.express_freight import ExpressBatchEstimateRequest, catalog, estimate_batch
from app.modules.pricing.model import LogisticsQuote

D = Decimal
METHOD = '快递确认反馈'


class FreightFeedbackInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    estimate: ExpressBatchEstimateRequest
    provider: str = Field(min_length=1, max_length=64)
    source_version: str = Field(min_length=1, max_length=32)
    quote_version_id: int = Field(gt=0)
    baseline_total: Decimal = Field(ge=0, max_digits=16, decimal_places=2, allow_inf_nan=False)
    reason: Literal['carrier_confirmed', 'packing_changed', 'temporary_discount', 'estimate_only', 'unknown'] = 'unknown'


def context_key(payload, provider):
    def number(value): return format(D(value).normalize(), 'f')
    packages = sorted((p.label, number(getattr(p, 'length_cm', 0)), number(getattr(p, 'width_cm', 0)), number(getattr(p, 'height_cm', 0)),
                       number(p.weight_kg), p.package_count) for p in payload.packages)
    rules = next(c for c in catalog()['carriers'] if c['name'] == provider)
    context = [catalog()['version'], rules, payload.sku_id,
               number(payload.sku_quantity) if payload.sku_quantity is not None else None, payload.packaging_mode,
               payload.origin, payload.province, payload.city.strip().removesuffix('市'), provider, packages]
    return hashlib.sha256(json.dumps(context, ensure_ascii=False).encode()).hexdigest()


def correction(baseline, samples):
    # 同一报价反复编辑或改版只算一个样本。
    seen, ratios = set(), []
    for sample in samples:
        identity = sample.get('quote_id', sample['charge_id'])
        if identity in seen:
            continue
        seen.add(identity)
        base, actual = D(sample['baseline_total']), D(sample['confirmed_total'])
        if base > 0 and actual > 0:
            ratios.append(actual / base)
    result = {'used': False, 'sample_count': len(ratios), 'baseline_total': baseline,
              'adjustment': D(0), 'factor': D(1), 'message': '同条件确认记录不足，暂按原表试算。'}
    if len(ratios) < 3:
        return baseline, result
    def median(values):
        values = sorted(values); n = len(values)
        return values[n // 2] if n % 2 else (values[n // 2 - 1] + values[n // 2]) / 2
    center = median(ratios)
    consistent = [r for r in ratios if abs(r - center) <= center * D('0.15')]
    if len(consistent) < 3 or len(consistent) * 3 < len(ratios) * 2:
        result['message'] = '同条件确认价差异较大，暂不自动校正，请核对包装或快递加收。'
        return baseline, result
    factor = median(consistent)
    proposed = baseline * factor
    if proposed > D('99999999999999.99') or proposed < D('0.005'):
        result['message'] = '历史修正结果超出可用金额范围，暂不应用，请核对确认价。'
        return baseline, result
    total = proposed.quantize(D('0.01'), rounding=ROUND_HALF_UP)
    result.update(used=True, consistent_count=len(consistent), factor=factor,
                  adjustment=total - baseline,
                  message=f'参考本人近期{len(consistent)}笔同条件快递确认价校正，仍需核对最终金额。')
    return total, result


async def apply_feedback(session, user, payload, result):
    if payload.sku_id is None or payload.packaging_mode not in ('single', 'carton'):
        return result
    from app.core.data_scope import scoped_owner_ids
    from app.modules.customer.model import Customer
    from app.modules.customer.visibility import customer_scope_clause_from
    from app.modules.quote.model import Quote, QuoteCharge, QuoteVersion
    owner_ids = await scoped_owner_ids(session, user)
    stmt = (select(LogisticsQuote, QuoteCharge, Quote.id)
        .join(QuoteCharge, QuoteCharge.id == LogisticsQuote.raw_data['feedback']['charge_id'].as_integer())
        .join(QuoteVersion, QuoteVersion.id == QuoteCharge.quote_version_id)
        .join(Quote, Quote.id == QuoteVersion.quote_id)
        .join(Customer, Customer.id == LogisticsQuote.customer_id)
        .where(LogisticsQuote.shipping_method == METHOD, LogisticsQuote.created_by == user.id,
               LogisticsQuote.created_at >= datetime.now(UTC) - timedelta(days=90),
               Quote.deleted_at.is_(None), Quote.status != 'voided', Customer.deleted_at.is_(None),
               Quote.customer_id == LogisticsQuote.customer_id,
               QuoteCharge.charge_type == 'logistics', QuoteCharge.is_discount.is_(False),
               QuoteCharge.freight_payer.in_(['customer', 'company']), QuoteCharge.currency == 'CNY',
               QuoteCharge.logistics_confirmed_at.is_not(None))
        .order_by(LogisticsQuote.id.desc()).limit(500))
    if owner_ids is not None:
        stmt = stmt.where(customer_scope_clause_from(owner_ids))
    rows = (await session.execute(stmt)).all()
    from app.core.config import settings
    from app.modules.pricing.freight_bills import verified_totals
    actual = await verified_totals(session, rows, payload) if settings.jst_freight_start else {}
    for option in result['options']:
        key = context_key(payload, option['provider'])
        samples, billed, seen = [], [], set()
        for row, charge, quote_id in rows:
            feedback = (row.raw_data or {}).get('feedback', {})
            if quote_id in seen:
                continue
            seen.add(quote_id)
            if row.id in actual and feedback.get('context_key') == key:
                billed.append(dict(feedback, confirmed_total=str(actual[row.id])))
            elif (charge.freight_payer == 'customer' and feedback.get('eligible') and feedback.get('context_key') == key
                    and D(feedback['confirmed_total']) == charge.amount):
                samples.append(feedback)
        total, info = correction(option['total'], billed)
        if info['used']:
            info['message'] = f"参考 {info['consistent_count']} 笔同条件快递账单校正"
            info['source'] = 'bill'
        else:
            total, info = correction(option['total'], samples)
        option['total'], option['calibration'] = total, info
    result['options'].sort(key=lambda o: (o['total'], o['provider']))
    return result


async def record_feedback(session, user, version, charge, feedback):
    from app.modules.quote.model import Quote, QuoteItem
    from app.modules.pricing.logistics import _json_safe
    if feedback.quote_version_id != version.id:
        raise AppError(ErrorCode.VERSION_CONFLICT, '报价版本已变化，请重新试算运费', 409)
    if charge.charge_type != 'logistics' or charge.is_discount:
        raise AppError(ErrorCode.PARAM_ERROR, '只有运费记录可以关联运费试算', 422)
    if feedback.source_version != catalog()['version']:
        raise AppError(ErrorCode.VERSION_CONFLICT, '运费参考表已更新，请重新试算后确认', 409)
    raw = estimate_batch(feedback.estimate)
    option = next((o for o in raw['options'] if o['provider'] == feedback.provider), None)
    if option is None:
        raise AppError(ErrorCode.PARAM_ERROR, '所选快递不能承运本次全部包裹，请重新试算', 422)
    if option['total'] != feedback.baseline_total:
        raise AppError(ErrorCode.VERSION_CONFLICT, '试算条件或费率已变化，请重新试算后确认', 409)
    items = (await session.execute(select(QuoteItem).where(QuoteItem.quote_version_id == version.id))).scalars().all()
    covers_quote = bool(items) and feedback.estimate.sku_id is not None and all(i.sku_id == feedback.estimate.sku_id for i in items)
    covers_quote = covers_quote and sum((i.quantity for i in items), D(0)) == feedback.estimate.sku_quantity
    eligible = (feedback.reason == 'carrier_confirmed' and charge.freight_payer == 'customer'
                and charge.amount > 0 and covers_quote
                and feedback.estimate.packaging_mode in ('single', 'carton'))
    difference = charge.amount - option['total']
    reason = (f'原表试算{option["total"]:.2f}元，确认{charge.amount:.2f}元，差额{difference:+.2f}元。已记录快递确认价，用于同条件后续建议。' if eligible else
              '已留存本次差异；非快递确认价、零代收、手填包数或未覆盖整单商品，不参与自动校正。')
    quote = await session.get(Quote, version.quote_id)
    snapshot = {'charge_id': charge.id, 'quote_id': quote.id, 'context_key': context_key(feedback.estimate, feedback.provider),
                'eligible': eligible, 'reason': feedback.reason,
                'baseline_total': format(option['total'], 'f'), 'confirmed_total': format(charge.amount, 'f')}
    if feedback.reason == 'estimate_only':
        reason = '已保存本次试算条件，待快递账单核实。'
    packages = feedback.estimate.packages
    session.add(LogisticsQuote(customer_id=quote.customer_id, sku_id=feedback.estimate.sku_id if covers_quote else None,
        quantity=feedback.estimate.sku_quantity, origin=feedback.estimate.origin,
        destination=feedback.estimate.province, shipping_method=METHOD, provider=feedback.provider,
        amount=option['total'], currency='CNY', created_by=user.id, created_at=datetime.now(UTC),
        actual_weight=sum((p.weight_kg * p.package_count for p in packages), D(0)),
        chargeable_weight=sum((p['billed_weight'] * p['package_count'] for p in option['parts']), D(0)),
        volume=sum((p.length_cm*p.width_cm*p.height_cm*p.package_count / D('1000000') for p in packages if hasattr(p, 'length_cm')), D(0)),
        raw_data=_json_safe({'feedback': snapshot, 'estimate': feedback.estimate.model_dump(),
                             'source_version': feedback.source_version, 'option': option})))
    await session.flush()
    return {'recorded': True, 'eligible': eligible, 'message': reason, **snapshot}
