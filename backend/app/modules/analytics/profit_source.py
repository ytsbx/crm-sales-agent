"""Reuse the daily 聚胜算 evidence for individual, unchanged sales."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
import re

from sqlalchemy import or_, select, func


from app.core.timebase import to_business
from app.modules.integration.model import ExternalRecord as E
from app.modules.order.jst_order_store import JstOrder as O, offline_flag, supply_flag
from app.modules.shipment.model import JstShipment as S
from app.modules.shipment.outbound_cost import closed_day, fee_codes, number, zero_cost_sale


def paid_sample_sale(ship, order):
    raw = ship.raw or {}
    if (raw.get('items') != [] or getattr(ship, 'status', None) != 'Confirmed'
            or ship.order_type != '普通订单' or order.get('status') != 'Sent'
            or order.get('shop_id') != ship.shop_id
            or any(order.get(key) for key in ('unsupported_currency', 'payment_conflict',
                   'is_split', 'original_order_id', 'is_merge', 'merged_split', 'split_receipt',
                   'service_parent_id', 'service_case_id', 'replacement_only'))
            or any(str(item.get('currency') or 'CNY').upper() not in ('CNY','RMB','人民币')
                   for item in (raw, order))):
        return None
    lines = order.get('verification_lines') or []
    if len(lines) != 1 or not isinstance(lines[0], dict):
        return None
    line = lines[0]
    qty, price = number(line.get('qty')), number(line.get('price'))
    due = number(order.get('amount'))
    if (line.get('sku') == 'GSYP' and line.get('type') == 'no_deliver' and qty and price and due
            and qty * price == due == number(line.get('amount')) == number(order.get('paid_amount'))
            == number(raw.get('pay_amount'))
            and all(x is None or number(x) == 0 for x in (order.get('freight'), raw.get('freight')))
            and (raw.get('buyer_paid_amount') is None or number(raw['buyer_paid_amount']) == due)):
        return due
    return None


def paid_sample_report(ship, p, due):
    zero = ('refund','preRefund','postRefund','refundCost','shippedQty','shippedCost','returnedQty',
            'returnedCost','salesCost','goodsCost','adjustment','manualCost','otherCost',
            'classifiedCost','freightIncome')
    return (due is not None and p.get('type') == '普通订单' and p.get('oid') == str(ship.o_id)
            and p.get('ref') and (not ship.so_id or p['ref'] == ship.so_id)
            and number(p.get('netSales')) == number(p.get('gross')) == due
            and all(number(p.get(k)) == 0 for k in zero))


def matches_shipment(ship, order, p, *, group_verified=False):
    if not isinstance(p, dict) or not isinstance(order, dict):
        return False
    kinds = set(str(ship.order_type).split(','))
    if (p.get('source') != '聚胜算订单利润' or p.get('reversal') is not False
            or p.get('freightOnly') or not ship.io_date or not p.get('ref')
            or p.get('shipmentDay') != str(to_business(ship.io_date).date())
            or p.get('oid') != str(ship.o_id) or p.get('outbound') != str(ship.io_id)
            or kinds not in ({'普通订单'}, {'普通订单', '供销Plus'})
            or kinds != set(str(p.get('type')).split(','))
            or order.get('shop_id') != ship.shop_id or (order.get('is_split') and not group_verified)
            or order.get('status') in ('Cancelled', 'SentCancelled', 'Delete', 'Merged')
            or order.get('unsupported_currency') or order.get('service_case_id')
            or any(str(r.get('currency') or 'CNY').upper() not in ('CNY','RMB','人民币')
                   for r in (ship.raw, order))):
        return False
    return True


def checked(ship, order, p, *, returned=None, codes=(), group_verified=False):
    if not matches_shipment(ship, order, p, group_verified=group_verified):
        return None

    def amount(key):
        raw = p.get(key)
        if not re.fullmatch(r'-?[0-9]{1,16}(?:\.[0-9]{1,10})?', str(raw)):
            raise ValueError
        return Decimal(str(raw))

    try:
        with localcontext() as ctx:
            ctx.prec = 40
            if p.get('paidSample'):
                due = paid_sample_sale(ship, order)
                if returned is not None or not paid_sample_report(ship, p, due):
                    return None
                result = dict(net=due, refund=Decimal(0), cost=Decimal(0), product_gross=due)
                for key in ('estimatedFreight', 'expenses', 'operatingProfit'):
                    if p.get(key) is not None:
                        result[key] = amount(key)
                if 'operatingProfit' in result and due - amount('expenses') != result['operatingProfit']:
                    return None
                return result
            quantities = [Decimal(str(i['qty'])) for i in ship.raw['items']]
            if any(not q.is_finite() or q <= 0 for q in quantities):
                return None
            qty = sum(quantities)
            net, refund, cost, gross = map(amount, ('netSales', 'refund', 'salesCost', 'gross'))
            kit = bool(returned and returned.get('company_ok'))
            delta = amount('adjustment') if returned is not None else Decimal(0)
            if returned is not None and p.get('otherIncome') is not None:
                delta += amount('otherIncome')
            # A positive-priced line with zero ERP cost can leave only packaging in the report.
            proof = ship.raw.get('_web_cost') or {}
            if (any(zero_cost_sale(i, codes if kit else ()) for i in ship.raw['items'])
                    or (proof and number(proof.get('cost')) != (amount('shippedCost') if returned is not None else cost))
                    or number(order.get('amount')) != net + refund - delta):
                return None
            if returned is not None:
                # 实发与退回分别核实，套装退回件数按售后签收数量核对。
                back = amount('returnedCost')
                if (not (kit or returned.get('eligible')) or returned.get('original_cost') != amount('shippedCost')
                        or not qty.is_finite() or qty <= 0 or qty != amount('shippedQty')
                        or not 0 < amount('returnedQty') == returned.get('received_qty')
                        or (not kit and (qty != amount('returnedQty') or net != delta)) or refund <= 0 or refund != returned.get('refund')
                        or refund != amount('postRefund') or amount('preRefund') or net < 0
                        or (not returned.get('confirmed_returns') and not 0 <= delta <= net)
                        or back <= 0 or back != amount('refundCost')
                        or amount('shippedCost') <= 0 or amount('shippedCost') - back != cost
                        or gross != net - cost or any(p.get(k) is not None and amount(k)
                                                for k in ('manualCost','otherCost','classifiedCost'))):
                    return None
                return dict(net=net, refund=refund, cost=cost, product_gross=gross, adjustment=delta)
            if (qty <= 0 or qty != amount('shippedQty') or min(net, refund, cost) < 0
                    or net - cost != gross or (net and not cost)
                    or cost != amount('shippedCost') or (p.get('manualCost') is not None and amount('manualCost'))
                    or any(amount(k) for k in ('returnedQty', 'returnedCost'))
                    or (refund and amount('preRefund') + amount('postRefund') != refund)):
                return None
            result = dict(net=net, refund=refund, cost=cost, product_gross=gross)
            for key in ('estimatedFreight', 'expenses', 'operatingProfit'):
                if p.get(key) is not None:
                    result[key] = amount(key)
            if 'operatingProfit' in result and gross - amount('expenses') != result['operatingProfit']:
                return None
            return result
    except (KeyError, TypeError, InvalidOperation, ValueError):
        return None


def refund_only(case):
    if (not isinstance(case, dict) or case.get('type') != '仅退款'
            or case.get('status') != 'Confirmed'):
        return False
    # 聚水潭仅退款也会列出原商品。只有明确零签收才可忽略这些行。
    lines = case.get('return_lines', [])
    return isinstance(lines, list) and all(
        isinstance(line, dict) and number(line.get('received')) == 0
        and (line.get('defective') is None or number(line['defective']) == 0)
        for line in lines
    )


async def verified(session, ships, *, returns=None, company_refunds=None):
    from app.modules.shipment.service import _board_ids
    candidates = {s.id: s for s in ships if s.o_id and s.status == 'Confirmed' and s.raw and closed_day(s)}
    ids = list(candidates)
    evidence = select(E.external_id, E.shop_id, E.payload, E.last_seen_at).where(
        E.system_type == 'jushuitan', E.object_type == 'shipment_profit_review',
        E.currency == 'CNY', E.dedupe_key == E.external_id,
        E.last_seen_at >= datetime.now(UTC) - timedelta(days=7))
    stmt = (select(S.id, O.payload, S.updated_at, O.synced_at).select_from(S)
            .join(O, O.order_id == S.o_id)
            .where(or_(offline_flag() == 1, supply_flag() == 1),
                   O.q_original_order_id.is_(None), O.q_service_parent_id.is_(None)))
    # Fetch service cases once per batch. A case may refer to a different SKU.
    cases = select(E.order_key, E.payload, E.last_seen_at).where(
        E.system_type == 'jushuitan', E.object_type == 'order_after_sale')
    codes = await fee_codes(session) if company_refunds or (
        returns and any(x.get('company_ok') for x in returns.values())) else ()
    results = {}
    for pos in range(0, len(ids), 1000):
        part = ids[pos:pos+1000]
        keys = [str(candidates[i].o_id) for i in part]
        saved = {(oid, shop): (payload, seen) for oid, shop, payload, seen in
                 await session.execute(evidence.where(_board_ids(session, E.external_id, keys)))}
        part = [i for i in part if (str(candidates[i].o_id), candidates[i].shop_id) in saved]
        if not part:
            continue
        oids = [candidates[i].o_id for i in part]
        keys = {str(oid) for oid in oids}
        scope = [_board_ids(session, S.o_id, oids)]
        if returns is not None:
            scope.append(S.status != 'Delete')
        blocked = set(await session.scalars(select(S.o_id).where(*scope)
                                           .group_by(S.o_id).having(func.count() > 1)))
        blocked.update(await session.scalars(select(O.q_original_order_id).where(_board_ids(session, O.q_original_order_id, oids))))
        parents = set(await session.scalars(select(O.q_service_parent_id).where(_board_ids(session, O.q_service_parent_id, keys))))
        part = [i for i in part if candidates[i].o_id not in blocked and str(candidates[i].o_id) not in parents]
        kits = {str(candidates[i].o_id) for i in part if (returns or {}).get(i, {}).get('company_ok')}
        refunds = {}
        histories = {}
        for oid, case, seen in await session.execute(cases.where(_board_ids(session, E.order_key, keys))):
            if company_refunds is not None:
                histories.setdefault(oid, []).append((case, seen))
                continue
            if returns is not None:
                from app.modules.order.jst_after_sales import performance_refund
                valid = (isinstance(case, dict)
                         and (case.get('type') == '普通退货' or oid in kits and case.get('type') == '拒收退货')
                         and case.get('status') == 'Confirmed' and case.get('goods_status') == 'SELLER_RECEIVED'
                         and performance_refund(case) is not None and not case.get('unsupported_currency')
                         and case.get('currency') in (None, 'CNY', 'RMB'))
            else:
                valid = refund_only(case)
            if oid in refunds or not valid:
                refunds[oid] = None
            else:
                refunds[oid] = (number(case.get('refund_amount')), seen)
        for sid, order, updated, synced in await session.execute(stmt.where(_board_ids(session, S.id, part))):
            ship = candidates[sid]
            payload, captured = saved[str(ship.o_id), ship.shop_id]
            if not updated or not synced or captured < max(updated, synced):
                continue
            if company_refunds is not None:
                history = histories.get(str(ship.o_id), [])
                if not history or any(seen > captured for _, seen in history):
                    continue
                proof = return_proof(ship, order, payload, [c for c, _ in history], company_refunds.get(sid))
                if proof:
                    row = checked(ship, order, payload, codes=codes, returned=proof)
                    if row:
                        row['other_income'] = Decimal(payload.get('otherIncome') or '0')
                        results[sid] = row
                continue
            if returns is not None and (sid not in returns or str(ship.o_id) not in refunds):
                continue
            row = checked(ship, order, payload, codes=codes, returned=returns[sid] if returns is not None else None)
            if not row:
                continue
            k = str(ship.o_id)
            if k in refunds:
                case = refunds[k]
                if not case or not row['refund'] or case[0] != row['refund'] or case[1] > captured:
                    continue
            results[sid] = row
    if returns is None and company_refunds is None:
        from .parcel_profit import verified_groups
        results.update(await verified_groups(session,list(candidates.values())))
        from .split_company import verified_reports
        results.update(await verified_reports(session, [s for sid,s in candidates.items() if sid not in results]))
    return results


def source_fields(row):
    return dict(source='聚胜算订单利润', **{k: str(v) for k, v in row.items()})


def return_proof(ship, order, payload, cases, refund):
    """按实收退货数量核验公司报表，允许同一订单多次退回和零元退回。"""
    from app.modules.order.split_web_payment import group_key
    from .return_cost import outbound_total

    if not isinstance(payload, dict) or not isinstance(order, dict):
        return None
    ref = payload.get('ref')
    if (not isinstance(ref, str) or not ref or not refund or refund <= 0 or order.get('is_merge') or order.get('merged_split')
            or order.get('original_order_id') or order.get('is_split')
            or not (ref == ship.so_id or ref == order.get('online_order_no')
                    or order.get('source_group') == group_key(ship.shop_id, ref))):
        return None
    total = qty = Decimal(0)
    for case in cases:
        if not isinstance(case, dict):
            return None
        if case.get('status') == 'Cancelled':
            continue
        amount = number(case.get('refund_amount'))
        if (case.get('status') != 'Confirmed' or case.get('type') not in ('普通退货', '拒收退货')
                or case.get('goods_status') != 'SELLER_RECEIVED' or case.get('unsupported_currency')
                or case.get('currency') not in (None, '', 'CNY') or amount is None or amount < 0
                or not case.get('return_lines')):
            return None
        total += amount
        for line in case['return_lines']:
            if not isinstance(line, dict):
                return None
            received = number(line.get('received'))
            if received is None or received < 0:
                return None
            qty += received
    if total != refund or qty <= 0:
        return None
    return dict(company_ok=True, confirmed_returns=True, received_qty=qty,
                original_cost=outbound_total(ship), refund=total)


async def monthly_return_reports(session, ships):
    """没有原单接口记录时，网页全退凭证、售后和发货报表须同时吻合。"""
    from app.modules.order.jst_paid import exported_supply_totals
    from app.modules.order.jst_after_sales import order_deductions
    from app.modules.payment.jst_exceptions import verified as exceptions, REFUND
    from .parcel_profit import INDEPENDENT

    by_id = {s.o_id: s for s in ships if s.o_id and closed_day(s)}
    original = set(await session.scalars(select(O.order_id).where(O.order_id.in_(by_id.keys()))))
    ids = set(by_id) - original
    if not ids:
        return {}
    proofs = await exceptions(session, ids, {}, await exported_supply_totals(session, ids))
    refunds = await order_deductions(session, list(ids))
    histories = {}
    for key, case in await session.execute(select(E.order_key, E.payload).where(
            E.system_type == 'jushuitan', E.object_type == 'order_after_sale',
            E.order_key.in_(list(map(str, ids))))):
        histories.setdefault(key, []).append(case)
    result = {}
    for record in await session.scalars(select(E).where(
            E.system_type == 'jushuitan', E.object_type == INDEPENDENT, E.currency == 'CNY',
            E.external_id == E.dedupe_key, E.external_id.in_(list(map(str, ids))))):
        oid = int(record.external_id)
        ship, p, proof = by_id[oid], record.payload or {}, proofs.get(oid, {})
        due = number(proof.get('amount'))
        if (proof.get('status') != REFUND or not due or refunds.get(oid) != due
                or record.shop_id != ship.shop_id or p.get('proofKind') != REFUND
                or p.get('ref') != proof.get('ref') or p.get('sourceOnly') is not True
                or p.get('byInternalId') is not True or p.get('channel') != '线下'
                or p.get('peerOrders') != [str(oid)] or number(p.get('jstDue')) != due
                or number(p.get('netSales')) != 0 or number(p.get('refund')) != due):
            continue
        cases = histories.get(str(oid), [])
        order = dict(shop_id=ship.shop_id, online_order_no=proof['ref'], amount=due)
        evidence = return_proof(ship, order, p, cases, due)
        if evidence and evidence['original_cost'] is None:
            # 全额退款且整批退回，聚胜算实发成本和退回成本必须相抵。
            shipped = number(p.get('shippedCost'))
            if (not shipped or shipped != number(p.get('returnedCost'))
                    or number(p.get('shippedQty')) != evidence['received_qty']
                    or any(i.get('cost_price') not in (None, '') for i in ship.raw['items'])):
                continue
            evidence['original_cost'] = shipped
        if evidence and (row := checked(ship, order, p, returned=evidence)):
            result[ship.id] = dict(row, company_return=True, reason='业务月结已全退，按发货报表核对成本')
    return result


async def verified_supply_sales(session, ships):
    """缺接口原单时，仅接受唯一出库、无售后且网页金额相符的供销发货报表。"""
    from sqlalchemy.orm import aliased
    from app.modules.order.jst_paid import exported_supply_totals
    from app.modules.order.jst_order_store import daily_fee_flag
    from .external_orders import tagged
    from .parcel_profit import INDEPENDENT, utc

    ids = [s.id for s in ships if s.o_id and s.status == 'Confirmed' and s.io_date and closed_day(s)
           and s.order_type == '普通订单,供销Plus' and s.drp_co_id_from and s.shop_id
           and not tagged(s) and '特殊单' not in (s.labels or '') and '售后' not in (s.labels or '')]
    result = {}
    other = aliased(S)
    for pos in range(0, len(ids), 500):
        part = ids[pos:pos + 500]
        stmt = select(S).where(
            S.id.in_(part), daily_fee_flag() == 0, S.q_l_id.is_not(None), S.q_l_id != '',
            ~select(other.id).where(other.status == 'Confirmed', other.id != S.id,
                or_(other.o_id == S.o_id, other.q_l_id == S.q_l_id)).correlate(S).exists())
        candidates = {str(s.o_id): s for s in await session.scalars(stmt)}
        if not candidates:
            continue
        keys = list(candidates)
        oids = list(map(int, keys))
        blocked = set(await session.scalars(select(E.order_key).where(
            E.system_type == 'jushuitan', E.object_type == 'order_after_sale', E.order_key.in_(keys))))
        for oid, parent, service in await session.execute(select(
                O.order_id, O.q_original_order_id, O.q_service_parent_id).where(or_(
                    O.order_id.in_(oids), O.q_original_order_id.in_(oids), O.q_service_parent_id.in_(keys)))):
            blocked.update(map(str, (oid, parent, service)))
        totals = await exported_supply_totals(session, set(oids))
        for record in await session.scalars(select(E).where(
                E.system_type == 'jushuitan', E.object_type == INDEPENDENT, E.currency == 'CNY',
                E.external_id == E.dedupe_key, E.external_id.in_(keys))):
            key = record.external_id
            ship, p = candidates[key], record.payload or {}
            paid, due = totals.get(ship.o_id, (None, None))
            if (key in blocked or not due or paid != due or ship.pay_amount not in (None, due)
                    or record.shop_id != ship.shop_id or not ship.updated_at
                    or utc(record.last_seen_at) < utc(ship.jst_modified or ship.updated_at)
                    or p.get('sourceOnly') is not True or p.get('originalPending') is not True
                    or p.get('channel') != '供销' or ship.so_id and ship.so_id != p.get('ref')
                    or any(number(p.get(k)) != due for k in ('jstPaid', 'jstDue', 'netSales'))
                    or any(number(p.get(k)) != 0 for k in ('refund', 'preRefund', 'postRefund',
                           'refundCost', 'manualCost', 'otherCost', 'classifiedCost', 'adjustment'))
                    or number(p.get('otherIncome', '0')) != 0):
                continue
            row = checked(ship, dict(amount=due, shop_id=ship.shop_id), p)
            if row:
                result[ship.id] = row
    return result
