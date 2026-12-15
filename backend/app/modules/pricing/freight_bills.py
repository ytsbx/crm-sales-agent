"""Only complete, independently billed shipments can calibrate the saved estimate."""
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import func, select

from app.modules.order.jst_freight import matches, tracking
from app.modules.order.jst_order_store import JstOrder, grouped_outbound
from app.modules.order.jst_quotes import quantities
from app.modules.quote.model import QuoteItem
from app.modules.shipment.model import JstFreightBill, JstShipment, JstShipmentItem


def same_route(bill, payload, provider):
    route = bill.route or {}
    name = provider.removeprefix(payload.origin)
    destination = route.get('系统收货省市区', '')
    city = payload.city.strip().removesuffix('市')
    province = payload.province
    if not city or not destination.startswith(province):
        return False
    remainder = destination.removeprefix(province).removeprefix('省')
    return (payload.origin in route.get('发货仓', '')
            and name in route.get('账单物流公司', '')
            and (remainder.startswith(city + '市') or remainder == city
                 or city == province and destination.startswith(city + '市')))


async def verified_totals(session, rows, payload):
    from .freight_feedback import context_key, catalog
    supported = {c["name"] for c in catalog()["carriers"] if c["origin"] == payload.origin}
    keys = {r.provider: context_key(payload, r.provider) for r, _, _ in rows
            if r.sku_id == payload.sku_id and r.origin == payload.origin and r.provider in supported}
    candidates = {}
    for record, charge, _ in rows:
        feedback = (record.raw_data or {}).get('feedback', {})
        if (record.sku_id == payload.sku_id and record.provider in keys
                and feedback.get('context_key') == keys[record.provider]
                and feedback.get('reason') in ('carrier_confirmed', 'estimate_only')):
            candidates.setdefault(charge.quote_version_id, record)
    if not candidates:
        return {}
    orders = defaultdict(list)
    for order in (await session.scalars(select(JstOrder).where(
            JstOrder.quote_version_id.in_(list(candidates))))).all():
        orders[order.quote_version_id].append(order)
    roots = {v[0].order_id: v[0] for v in orders.values() if len(v) == 1}
    if not roots:
        return {}
    quoted = defaultdict(list)
    for item in (await session.scalars(select(QuoteItem).where(
            QuoteItem.quote_version_id.in_(list(candidates))))).all():
        quoted[item.quote_version_id].append(item)
    groups = defaultdict(list)
    for root, batch in (await session.execute(grouped_outbound(list(roots)))).all():
        groups[root].append(batch)
    batches = [b for group in groups.values() for b in group]
    if not batches:
        return {}
    bills = {r.io_id: r for r in (await session.scalars(select(JstFreightBill).where(
        JstFreightBill.io_id.in_([b.io_id for b in batches])))).all()}
    key = func.trim(JstShipment.raw['l_id'].as_string())
    shared = set((await session.scalars(select(key).where(
        key.in_([tracking(b) for b in batches]), JstShipment.status == 'Confirmed'
    ).group_by(key).having(func.count() > 1))).all())
    items = defaultdict(list)
    for item in (await session.scalars(select(JstShipmentItem).where(
            JstShipmentItem.shipment_id.in_([b.id for b in batches])))).all():
        items[item.shipment_id].append(item)
    totals = {}
    for root, group in groups.items():
        order = roots[root]
        record = candidates[order.quote_version_id]
        lines = quoted[order.quote_version_id]
        if (order.quote_customer_id != record.customer_id or order.payload.get('unsupported_currency')
                or order.payload.get('service_parent_id') or order.payload.get('status') in ('Delete','Cancelled','SentCancelled')
                or len(group) != sum(p.package_count for p in payload.packages)
                or any(i.sku_id != payload.sku_id for i in lines)):
            continue
        expected = quantities((i.sku_code_snapshot, i.quantity) for i in lines)
        actual = quantities((i.sku_id, i.qty) for b in group for i in items[b.id])
        if (not expected or actual != expected or sum(expected.values()) != payload.sku_quantity
                or any(not items[b.id] for b in group)):
            continue
        cost = Decimal(0)
        for b in group:
            bill = bills.get(b.io_id)
            if (not bill or not matches(b, bill) or tracking(b) in shared
                    or b.customer_id != record.customer_id or not bill.amount or bill.amount < 0
                    or not same_route(bill, payload, record.provider)):
                break
            cost += bill.amount
        else:
            totals[record.id] = cost
    return totals
