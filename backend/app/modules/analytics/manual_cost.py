"""Use independently verified adjustments only for unchanged ordinary shipments."""
from collections import Counter
from decimal import Decimal, InvalidOperation, localcontext
from sqlalchemy import func, or_, select

from app.core.timebase import to_business
from app.modules.integration.model import ExternalRecord as E
from app.modules.order.jst_order_store import JstOrder as O
from app.modules.shipment.model import JstShipment as S
from app.modules.shipment.outbound_cost import closed_day, number
from .parcel_profit import utc
from .return_cost import outbound_total


def cost_evidence_filter():
    # 过渡期仅沿用已核实的独立成本凭证。发货凭证一旦存在，即使冲突也不再回读旧值。
    newer = E.__table__.alias('shipment_evidence')
    found = select(newer.c.id).where(
        newer.c.system_type == E.system_type, newer.c.shop_id == E.shop_id,
        newer.c.external_id == E.external_id, newer.c.object_type == 'shipment_profit_review'
    ).correlate(E).exists()
    return ((E.object_type == 'shipment_profit_review')
            | ((E.object_type == 'supply_profit_review') & ~found))


def checked_cost(p, ship, cost, net):
    if (not isinstance(p, dict) or cost is None or cost < 0 or net is None
            or p.get('oid') != str(ship.o_id) or p.get('outbound') != str(ship.io_id)
            or ship.status != 'Confirmed' or not (p.get("shipmentDay") or p.get("paidDate"))
            or set(str(p.get('type')).split(',')) != set(str(ship.order_type).split(','))
            or set(str(ship.order_type).split(',')) not in ({'普通订单'}, {'普通订单', '供销Plus'})):
        return None
    if cost == 0 and (p.get('source') != '聚胜算订单利润' or p.get('reversal') is not False
            or not closed_day(ship) or p.get('shipmentDay') != str(to_business(ship.io_date).date())
            or not p.get('ref') or (ship.so_id and p['ref'] != ship.so_id)
            or number(p.get('adjustment')) != 0
            or outbound_total(ship) != 0
            or (ship.raw.get('_web_cost') and number(ship.raw['_web_cost'].get('cost')) != 0)):
        return None
    def amount(key):
        value = Decimal(p[key])
        if not value.is_finite() or abs(value) >= 10**16 or value.as_tuple().exponent < -10:
            raise ValueError
        return value
    try:
        with localcontext() as ctx:
            ctx.prec = 40
            delta = amount('manualCost')
            adjusted = amount('salesCost')
            qty = sum(Decimal(str(i['qty'])) for i in ship.raw['items'])
            if (delta and adjusted >= 0 and cost == amount('goodsCost') == amount('shippedCost')
                    and qty > 0 and qty == amount('shippedQty') and cost + delta == adjusted
                    and net == amount('netSales') and net - adjusted == amount('gross')
                    and all(amount(k) == 0 for k in ('otherCost','classifiedCost','refundCost',
                                                     'returnedCost','returnedQty','refund'))):
                return adjusted
    except (KeyError, TypeError, InvalidOperation, ValueError):
        pass
    return None


async def adjust_costs(session, ships, costs, net, refunds, personal):
    counts = Counter(s.o_id for s in ships)
    selected = {str(s.o_id): s for s in ships if s.o_id and counts[s.o_id] == 1
                and not refunds.get(s.id) and s.id not in personal and net.get(s.id) is not None
                and (costs.get(s.id) is not None or outbound_total(s) == 0)}
    notes = {}
    keys = list(selected)
    for pos in range(0, len(keys), 1000):
        part = keys[pos:pos+1000]
        stmt = select(E.external_id, E.shop_id, E.payload, E.last_seen_at, E.object_type).where(
            E.system_type == 'jushuitan', cost_evidence_filter(),
            E.currency == 'CNY', E.external_id == E.dedupe_key, E.external_id.in_(part))
        for key, shop, payload, captured, kind in await session.execute(stmt):
            s = selected[key]
            if shop != s.shop_id or not captured or not s.updated_at or utc(captured) < utc(s.updated_at):
                continue
            original = costs.get(s.id)
            # A zero source cost can be suppressed by shipment_costs. Recover it
            # only from complete, explicit zero-cost outbound lines.
            if original is None and outbound_total(s) == 0:
                original = Decimal(0)
            value = checked_cost(payload, s, original, net.get(s.id))
            if value is None:
                continue
            order = await session.get(O, s.o_id)
            if not order or not order.synced_at or utc(order.synced_at) > utc(captured) or await session.scalar(select(E.id).where(
                    E.system_type == 'jushuitan', E.object_type == 'order_after_sale',
                    E.order_key == key).limit(1)):
                continue
            if original == 0:
                data = order.payload
                if (kind != 'shipment_profit_review' or data.get('status') != 'Sent'
                        or data.get('shop_id') != s.shop_id or number(data.get('amount')) != net[s.id]
                        or str(data.get('currency') or 'CNY').upper() not in ('CNY','RMB')
                        or any(data.get(k) for k in ('is_split','original_order_id','is_merge',
                               'merged_split','split_receipt','service_parent_id','service_case_id',
                               'payment_conflict','unsupported_currency'))
                        or (order.online_order_no and order.online_order_no != payload['ref'])):
                    continue
                confirmed = await session.scalar(select(func.count()).select_from(S).where(
                    S.status == 'Confirmed', S.o_id == s.o_id))
                related = await session.scalar(select(O.order_id).where(or_(
                    O.q_original_order_id == s.o_id, O.q_service_parent_id == key)).limit(1))
                if confirmed != 1 or related is not None:
                    continue
            costs[s.id] = value
            notes[s.id] = dict(original=str(original), adjustment=payload['manualCost'], adjusted=str(value))
    return notes
