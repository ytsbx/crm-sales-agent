"""Use independently verified adjustments only for unchanged ordinary shipments."""
from collections import Counter
from decimal import Decimal, InvalidOperation, localcontext
from sqlalchemy import select

from app.modules.integration.model import ExternalRecord as E
from app.modules.order.jst_order_store import JstOrder as O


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
    if (not isinstance(p, dict) or cost is None or cost <= 0 or net is None
            or p.get('oid') != str(ship.o_id) or p.get('outbound') != str(ship.io_id)
            or ship.status != 'Confirmed' or not (p.get("shipmentDay") or p.get("paidDate"))
            or set(str(p.get('type')).split(',')) != set(str(ship.order_type).split(','))
            or set(str(ship.order_type).split(',')) not in ({'普通订单'}, {'普通订单', '供销Plus'})):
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
                and not refunds.get(s.id) and s.id not in personal and costs.get(s.id)}
    notes = {}
    keys = list(selected)
    for pos in range(0, len(keys), 1000):
        part = keys[pos:pos+1000]
        stmt = select(E.external_id, E.shop_id, E.payload, E.last_seen_at).where(
            E.system_type == 'jushuitan', cost_evidence_filter(),
            E.currency == 'CNY', E.external_id.in_(part))
        for key, shop, payload, captured in await session.execute(stmt):
            s = selected[key]
            if shop != s.shop_id or not captured or not s.updated_at or captured < s.updated_at:
                continue
            original = costs[s.id]
            value = checked_cost(payload, s, original, net.get(s.id))
            if value is None:
                continue
            synced = await session.scalar(select(O.synced_at).where(O.order_id == s.o_id))
            if not synced or synced > captured or await session.scalar(select(E.id).where(
                    E.system_type == 'jushuitan', E.object_type == 'order_after_sale',
                    E.order_key == key).limit(1)):
                continue
            costs[s.id] = value
            notes[s.id] = dict(original=str(original), adjustment=payload['manualCost'], adjusted=str(value))
    return notes
