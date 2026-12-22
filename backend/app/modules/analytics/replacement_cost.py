"""用聚胜算独立出库凭证复核连续免费补发的冲突成本。"""
from decimal import Decimal, InvalidOperation
from sqlalchemy import select, String
from .manual_cost import cost_evidence_filter
from app.modules.integration.model import ExternalRecord as E
from app.modules.order.jst_order_store import JstOrder as O
from app.modules.shipment.outbound_cost import number


def verified_cost(ship, report, raw_cost):
    if (not report or report.get("source") != "聚胜算订单利润" or report.get("reversal") is not False
            or report.get("outbound") != str(ship.io_id) or report.get("oid") != str(ship.o_id)
            or not report.get("ref") or not (report.get("shipmentDay") or report.get("orderedDate"))
            or set(str(report.get("type")).split(",")) != {"补发订单", "供销Plus"}
            or any(number(report.get(k)) != 0 for k in (
                "refund", "returnedCost", "returnedQty", "netSales", "manualCost",
                "otherCost", "classifiedCost", "refundCost"))):
        return None
    cost = number(report.get("salesCost"))
    if cost is None or cost != raw_cost or cost != number(report.get("shippedCost")):
        return None
    try:
        if Decimal(str(report.get("gross"))) != -cost or number(report.get("goodsCost")) != cost:
            return None
    except InvalidOperation:
        return None
    qty = number(report.get("shippedQty"))
    lines = ship.raw.get("items") or []
    if not lines or any(not number(i.get("qty")) for i in lines):
        return None
    if qty != sum(number(i["qty"]) for i in lines):
        # 漏发补寄有出库数量，聚胜算可记零实发。只有两边成本都为零才允许。
        if qty != 0 or cost != 0 or not any(t.strip().endswith("仓漏发") for t in (ship.labels or "").split(",")):
            return None
    return cost


async def resolve_conflicts(session, groups, raw_costs, costs):
    lookup = {str(s.o_id): s for group in groups for s in group}
    if not lookup:
        return
    verified, refs = {}, {}
    after = E.__table__.alias("later_case")
    changed = select(after.c.id).where(after.c.system_type == "jushuitan",
        after.c.object_type == "order_after_sale", after.c.order_key == E.external_id,
        after.c.last_seen_at > E.last_seen_at).correlate(E).exists()
    stmt = select(E.external_id, E.shop_id, E.payload, E.last_seen_at, O.synced_at).join_from(
        E, O, O.order_id.cast(String) == E.external_id).where(
        E.system_type == "jushuitan", cost_evidence_filter(),
        O.order_id.in_([s.o_id for s in lookup.values()]), E.currency == "CNY", E.external_id.in_(list(lookup)), ~changed)
    for key, shop, payload, captured, synced in await session.execute(stmt):
        ship = lookup[key]
        if shop == ship.shop_id and captured and ship.updated_at and captured >= max(ship.updated_at, synced):
            refs[ship.id] = (payload or {}).get("ref")
            verified[ship.id] = verified_cost(ship, payload, raw_costs[ship.id])
    for group in groups:
        if all(verified.get(s.id) is not None for s in group) and len({refs[s.id] for s in group}) == 1:
            costs.update({s.id: verified[s.id] for s in group})
