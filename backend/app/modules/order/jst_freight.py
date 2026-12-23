"""Carrier bills are expenses. Never mutate the buyer freight or receivables."""
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select, func

from app.core.timebase import to_business
from app.modules.shipment.model import JstShipment, JstFreightBill
from app.modules.quote.model import QuoteItem, QuoteVersion
from .jst_quotes import quantities, _number


def tracking(batch):
    return str((batch.raw or {}).get('l_id') or '').strip()


def matches(batch, bill):
    return (batch.status == 'Confirmed' and batch.o_id == bill.o_id
            and batch.shop_id == bill.shop_id and tracking(batch) == bill.tracking
            and bill.tracking not in ('', '-', '0'))


async def ingest(session, rows, *, captured_at, currency):
    if currency != 'CNY':
        raise ValueError('运费账单仅支持人民币')
    if not rows or len({row[0] for row in rows}) != len(rows):
        raise ValueError('空账单或重复出库单')
    occurrences = Counter(r[2] for r in rows)
    stats = dict(matched=0, unmatched=0, pending=0, stale=0)
    for offset in range(0, len(rows), 500):
        chunk = rows[offset:offset+500]
        ids = [r[0] for r in chunk]
        batches = {b.io_id: b for b in (await session.scalars(select(JstShipment).where(
            JstShipment.io_id.in_(ids)).order_by(JstShipment.io_id).with_for_update())).all()}
        existing = {b.io_id: b for b in (await session.scalars(select(JstFreightBill).where(
            JstFreightBill.io_id.in_(ids)).with_for_update())).all()}
        for io, order, number, shop, day, amount, *metadata in chunk:
            route = metadata[0] if metadata else None
            if amount is not None and (not amount.is_finite() or amount < 0 or amount >= 10**14):
                raise ValueError('无效账单金额')
            batch, old = batches.get(io), existing.get(io)
            if old and to_business(old.checked_at) >= to_business(captured_at):
                stats['stale'] += 1
                continue
            candidate = JstFreightBill(io_id=io, o_id=order, tracking=number, shop_id=shop,
                                       amount=amount, route=route, shipped_on=day, checked_at=captured_at)
            if not batch or not matches(batch, candidate) or occurrences[number] > 1:
                if old:
                    old.checked_at, old.amount = captured_at, None
                stats['unmatched'] += 1
                continue
            if str((batch.raw or {}).get('currency') or 'CNY').upper() not in ('CNY', 'RMB'):
                raise ValueError('出库单仅支持人民币')
            if old:
                old.o_id, old.tracking, old.shop_id = order, number, shop
                old.route = route
                old.amount, old.checked_at, old.shipped_on = amount, captured_at, day
            else:
                session.add(candidate)
            stats['pending' if amount is None else 'matched'] += 1
    await session.flush()
    return stats


def money(value):
    # Keep every significant decimal from the freight report, including sub-cent fees.
    whole, _, fraction = format(value, "f").partition(".")
    return whole + "." + fraction.rstrip("0").ljust(2, "0")


async def summary(session, order, batches, shipments, *, has_service):
    bills = {b.io_id: b for b in (await session.scalars(select(JstFreightBill).where(
        JstFreightBill.io_id.in_([s.io_id for s in batches])))).all()}
    numbers = {tracking(b) for b in batches}
    key = func.trim(JstShipment.q_l_id)
    shared = await session.scalar(select(key).where(
        key.in_(numbers), JstShipment.status == 'Confirmed'
    ).group_by(key).having(func.count() > 1).limit(1))
    if shared is not None or len(numbers) != len(batches):
        return {'state': '运单待核对'}
    from . import freight_evidence, distribution_evidence
    result = {'state': '待快递账单'}
    cost = None
    if batches and all((bill := bills.get(b.io_id)) and matches(b, bill)
                       and bill.amount is not None for b in batches):
        cost = sum(bills[b.io_id].amount for b in batches)
        result.update(state='已出库运费', expense=money(cost))
    elif len(batches) == 1 and (batches[0].raw or {}).get("logistics_company") == "无需物流":
        result["state"] = "待月底对账"
    p = order.payload if order else {}
    if (not batches or has_service or p.get('unsupported_currency') or p.get('currency') not in (None,'RMB','CNY')
            or p.get('status') in ('Cancelled', 'Delete', 'SentCancelled', 'Merged')):
        return result
    reports = await freight_evidence.lookup(session, batches)
    proof = {}
    single = order and len(batches) == 1 and batches[0].o_id == order.order_id
    if single:
        proof = (await distribution_evidence.lookup(session, [order.order_id])).get(order.order_id, {})
    fee, estimate, source = freight_evidence.amounts(
        p, {} if p.get('is_split') else proof, [reports.get(b.io_id, {}) for b in batches])
    if (single and estimate is None and cost is None
            and freight_evidence.privacy_zero_candidate(batches[0], p, reports.get(batches[0].io_id, {}), proof)):
        estimate, source = Decimal(0), "隐私面单暂按0元"
    if p.get("is_split"):
        verified = await freight_evidence.verified_splits(session, {order.order_id: batches}, {order.order_id: p})
        if order.order_id not in verified:
            estimate = None
    if estimate is not None:
        result.update(estimated=money(estimate), estimate_source=source)
    if fee is not None:
        result.update(income=money(fee))
    total = _number(p.get('amount'))
    if not order or total is None:
        return result
    shipped = quantities((i['sku'], i['qty']) for b in shipments for i in b['items'])
    if not shipped or shipped != quantities((i.get('sku'), i.get('quantity')) for i in p.get('items') or []):
        return result
    if fee is not None and cost is not None:
        result.update(difference=money(fee-cost))
    if not order.quote_version_id:
        return result
    version = await session.get(QuoteVersion, order.quote_version_id)
    if not version or version.currency != 'CNY' or version.other_charge_amount or version.invoice_tax_amount:
        return result
    lines = (await session.scalars(select(QuoteItem).where(QuoteItem.quote_version_id == version.id))).all()
    if quantities((i.sku_code_snapshot, i.quantity) for i in lines) != shipped:
        return result
    from app.modules.quote.service import item_cost_is_complete
    if any(not item_cost_is_complete(i) or i.cost_present_snapshot is False or i.cost_snapshot < 0
           for i in lines):
        return result
    product_cost = sum(i.cost_snapshot * i.quantity for i in lines)
    if estimate is not None:
        result.update(estimated_profit=money(total-product_cost-estimate))
    if cost is not None:
        result.update(profit=money(total-product_cost-cost))
    return result


async def reconcile_window(session, rows, start, end, captured_at):
    """Only call with a complete, validated report. Never clear on empty responses."""
    if not rows or any(not start <= r[4] <= end for r in rows):
        raise ValueError('账单为空或超出范围，保留原数据')
    result = await ingest(session, rows, captured_at=captured_at, currency='CNY')
    visible = {r[0] for r in rows}
    result['withdrawn'] = 0
    previous = await session.scalars(select(JstFreightBill).where(
        JstFreightBill.shipped_on.between(start, end),
        JstFreightBill.checked_at < captured_at,
    ).with_for_update())
    for bill in previous.all():
        if bill.io_id not in visible:
            # A complete newer report supersedes even an unadopted row.
            # A delayed older report must not turn it into an expense.
            if bill.amount is not None:
                result['withdrawn'] += 1
            bill.amount, bill.checked_at = None, captured_at
    return result


BILL_DAYS = (1,2,3,4,5,6,7,8,9,10,15,25)


def bill_windows(start, today):
    """上月优先，按计划运行日轮查历史月。跨年或新增月份时不重置轮次。"""
    last = today.replace(day=1) - timedelta(days=1)
    if last < start:
        return
    yield max(start, last.replace(day=1)), last
    if today.day not in BILL_DAYS:
        return
    older = (last.year-start.year)*12 + last.month-start.month
    if not older:
        return
    # 每月增加一个历史月。模拟已排定的轮次，不依赖是否曾匹配到账单。
    cursor = 0
    for size in range(1, older):
        cursor = (cursor + len(BILL_DAYS)) % size
    offset = (cursor + BILL_DAYS.index(today.day)) % older
    year, month = divmod(start.month-1 + offset, 12)
    first = date(start.year+year,month+1,1)
    stop = (first + timedelta(days=32)).replace(day=1)
    yield max(start,first), stop-timedelta(days=1)


async def sync_freight_bills(reader=None):
    from app.core.config import settings
    from app.core.timebase import today_business
    for lower, upper in bill_windows(date.fromisoformat(settings.jst_freight_start), today_business()):
        await _sync_window(lower, upper, reader)


async def sync_previous_month(reader=None):
    """单月核对入口，定时采集使用 sync_freight_bills。"""
    from app.core.config import settings
    from app.core.timebase import today_business
    window = next(bill_windows(date.fromisoformat(settings.jst_freight_start),today_business()),None)
    if window:
        await _sync_window(*window, reader)


async def _sync_window(lower, upper, reader):
    import asyncio
    import logging
    from datetime import UTC, datetime
    from app.core.config import settings
    from app.core.database import SessionLocal
    if reader is None:
        from scripts.jst_freight_report import read_report as reader

    captured = datetime.now(UTC)
    response = await asyncio.to_thread(reader, settings.jst_freight_browser, lower, upper)
    rows, report = response if isinstance(response, tuple) else (response, [])
    if not rows:
        logging.getLogger(__name__).warning('运费账单 %s 至 %s 为空，保留原数据', lower, upper)
        return
    async with SessionLocal.begin() as session:
        stats = await reconcile_window(session, rows, lower, upper, captured)
    if report:
        # A malformed optional column must not roll back adopted expenses.
        from .freight_evidence import store
        expected = {r[2]:r[0] for r in rows}
        try:
            async with SessionLocal.begin() as session:
                stats['report'] = await store(session, report, expected, lower, upper, captured)
        except Exception as exc:
            logging.getLogger(__name__).warning('账单已保存，附带运费报表未保存 %s', type(exc).__name__)
    logging.getLogger(__name__).info('运费账单 %s 至 %s %s', lower, upper, stats)
