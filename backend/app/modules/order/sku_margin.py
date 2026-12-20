"""出库时的商品行毛利率，不分摊后续退款和整单费用。"""
from decimal import ROUND_HALF_UP, Decimal

from app.modules.shipment.outbound_cost import number, zero_cost_sale


def line_index(batch):
    raw = batch.raw or {}
    if batch.status != "Confirmed" or str(raw.get("currency") or "").upper() not in ("", "CNY", "RMB"):
        return {}
    lines = {}
    for line in raw.get("items") or []:
        key = str(line.get("ioi_id") or "")
        if key:
            lines[key] = None if key in lines else line
    return lines


def sku_margin(item, lines, verified_total=None, codes=()):
    line = lines.get(str(item.ioi_id))
    from app.modules.shipment.outbound_cost import daily_fee_item
    if line and daily_fee_item(line, codes):
        return "不计毛利"
    if (not line or not item.sku_id or str(line.get("sku_id")) != item.sku_id
            or not item.qty or number(line.get("qty")) != item.qty
            or not item.sale_amount or number(line.get("sale_amount")) != item.sale_amount
            or item.line_ok is False):
        return None
    cost = number(line.get("cost_price"))
    total = cost * item.qty if cost or (cost == 0 and line.get("_verified_zero_cost") is True) else None
    if total is None and len(lines) == 1 and not line.get("combine_sku_id"):
        total = number(verified_total)
    if total is None or (not total and line.get("_verified_zero_cost") is not True):
        return "成本待核实"
    rate = (item.sale_amount - total) * 100 / item.sale_amount
    return f"{rate.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%"


def has_zero_cost_sale(batch, codes=()):
    """免费赠品不影响其他商品的毛利。"""
    return any(zero_cost_sale(i, codes) for i in (batch.raw or {}).get("items") or [])
