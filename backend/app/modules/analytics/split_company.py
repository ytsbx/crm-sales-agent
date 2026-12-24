"""Use the shipment-date company report for independently paid distribution returns."""
from decimal import Decimal, InvalidOperation, localcontext

from sqlalchemy import select

from app.core.timebase import to_business
from app.modules.integration.model import ExternalRecord as E
from app.modules.order.jst_after_sales import order_deductions
from app.modules.order.split_web_payment import group_key, verified_dues
from .parcel_profit import INDEPENDENT
from .external_orders import tagged


def checked_report(ship, data, proof, refund):
    due, group = proof
    ref = data.get("ref")
    if (not isinstance(ref, str) or not ref or group_key(ship.shop_id, ref) != group
            or data.get("source") != "聚胜算订单利润" or data.get("sourceOnly") is not True
            or data.get("channel") != "供销" or data.get("reversal") is not False
            or data.get("type") != ship.order_type or data.get("oid") != str(ship.o_id)
            or data.get("outbound") != str(ship.io_id) or not refund
            or data.get("shipmentDay") != str(to_business(ship.io_date).date())):
        return None
    try:
        with localcontext() as ctx:
            ctx.prec = 40
            def amount(key):
                value = Decimal(str(data[key]))
                if not value.is_finite():
                    raise ValueError
                return value
            result = {key: amount(field) for key, field in (
                ("net","netSales"), ("refund","refund"), ("cost","salesCost"),
                ("product_gross","gross"), ("adjustment","adjustment"))}
            checks = data["checks"]
            if (not isinstance(checks, dict) or not {"grossDelta", "refundDelta", "costDelta"} <= checks.keys()
                    or any(Decimal(str(v)) != 0 for v in checks.values())
                    or amount("jstPaid") != due or amount("jstDue") != due
                    or result["refund"] != refund or refund > due
                    or result["net"] + refund - result["adjustment"] != due
                    or result["net"] - result["cost"] != result["product_gross"]
                    or amount("shippedCost") - amount("returnedCost") != result["cost"]
                    or amount("shippedCost") <= 0 or amount("returnedCost") < 0
                    or result["cost"] < 0 or amount("shippedQty") <= 0
                    or amount("shippedQty") != sum(Decimal(str(i["qty"])) for i in ship.raw["items"])):
                return None
            for key in ("estimatedFreight","expenses","operatingProfit"):
                if data.get(key) is not None:
                    result[key] = amount(key)
            if "operatingProfit" in result and result["product_gross"] - amount("expenses") != result["operatingProfit"]:
                return None
            return result
    except (InvalidOperation, KeyError, ValueError, TypeError):
        return None


async def verified_reports(session, ships):
    selected = {str(s.o_id):s for s in ships if s.order_type == "普通订单,供销Plus"
                and s.o_id and not tagged(s) and "特殊单" not in (s.labels or "")}
    if not selected:
        return {}
    if len(selected) > 3000:
        rows = list(selected.values())
        result = {}
        for pos in range(0, len(rows), 3000):
            result.update(await verified_reports(session, rows[pos:pos+3000]))
        return result
    records = await session.execute(select(E.external_id, E.shop_id, E.payload).where(
        E.system_type == "jushuitan", E.object_type == INDEPENDENT, E.currency == "CNY",
        E.dedupe_key == E.external_id, E.external_id.in_(selected.keys())))
    reports = {selected[k].o_id: p for k, shop, p in records if selected[k].shop_id == shop}
    if not reports:
        return {}
    dues = await verified_dues(session, [s for s in selected.values() if s.o_id in reports])
    refunds = await order_deductions(session, list(dues))
    result = {}
    for oid, proof in dues.items():
        ship = selected[str(oid)]
        row = checked_report(ship, reports[oid], proof, refunds.get(oid))
        if row:
            result[ship.id] = row
    return result
