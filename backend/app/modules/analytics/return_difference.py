"""退货编码差异仅用于考核和复核，不用出厂参考成本结算公司毛利。"""
from collections import Counter, defaultdict
from decimal import Decimal

from sqlalchemy import select

from app.modules.order.jst_after_sales import performance_refund
from app.modules.product.model import Sku
from app.modules.pricing.service import effective_costs_for_skus
from app.modules.shipment.model import JstShipment
from app.modules.shipment.outbound_cost import closed_day, number


def difference(ship, cases, cost, *, company=False):
    sent, received = Counter(), Counter()
    prices = {}
    for item in (ship.raw or {}).get("items") or []:
        sku, qty = item.get("sku_id"), number(item.get("qty"))
        if not sku or not qty:
            return
        sent[sku] += qty
        prices.setdefault(sku, set()).add(number(item.get("cost_price")))
    valid = len(cases) == 1 and closed_day(ship) and cost is not None
    bundle = False
    for oid, case in cases:
        valid = (valid and ship.o_id == oid and case.get("goods_status") == "SELLER_RECEIVED"
                 and performance_refund(case) is not None)
        for line in case.get("return_lines") or []:
            bundle |= bool(line.get("bundle"))
            sku, qty = line.get("sku"), number(line.get("received"))
            if not sku or qty is None or qty < 0 or line.get("defective") not in (None, "") and number(line["defective"]) != 0:
                valid = False
            if sku and qty:
                received[sku] += qty
    missing, extra = sent - received, received - sent
    mismatch = bool(missing and extra and (extra.keys() - sent.keys()))
    # 套装编码、包装数量可能变化。公司单独核对报表，不推断 SKU 等价。
    company_ok = bool(company and bundle and valid and received and cost > 0)
    if not mismatch and not company_ok:
        return
    pair = mismatch and len(missing) == len(extra) == 1 and sum(missing.values()) == sum(extra.values())
    out_cost = None
    if pair:
        sku, qty = next(iter(missing.items()))
        if len(prices[sku]) == 1 and (price := next(iter(prices[sku]))):
            out_cost = qty * price
        elif len(sent) == 1 and qty == sent[sku]:
            out_cost = cost
    return dict(company_ok=company_ok, mismatch=mismatch, shop=ship.shop_id, created=(ship.raw or {}).get("created"),
                sent_items=ship.raw["items"], order_id=str(ship.o_id), io_id=str(ship.io_id),
                sent=missing, received=extra, sent_cost=out_cost,
                received_qty=sum(received.values()), original_cost=cost, eligible=bool(valid and pair),
                refund=performance_refund(cases[0][1]))


def substitution(row, deleted):
    """同单已取消出库与有效出库同价等量替换，只提示证据，不推断实物。"""
    if len(deleted) != 1 or len(row["sent_items"]) != 1 or len(row["received"]) != 1:
        return None
    prior = deleted[0]
    raw = prior.raw or {}
    items = raw.get("items") or []
    if (prior.shop_id != row["shop"] or not raw.get("created") or not row["created"]
            or raw["created"] >= row["created"] or len(items) != 1
            or raw.get("currency") not in (None, "", "CNY", "RMB")):
        return None
    old, new = items[0], row["sent_items"][0]
    price = number(new.get("sale_price"))
    if (price and number(old.get("qty")) and price == number(old.get("sale_price"))
            and number(old.get("qty")) == number(new.get("qty")) == row["received"].get(old.get("sku_id"))
            and new.get("sku_id") in row["sent"]):
        return str(prior.io_id)
    return None


async def render_differences(session, rows, user, owners):
    if not rows:
        return []
    deleted = defaultdict(list)
    for batch in await session.scalars(select(JstShipment).where(
            JstShipment.o_id.in_([int(row["order_id"]) for row in rows]),
            JstShipment.status == "Delete")):
        if owners is None or batch.sales_owner_id in owners:
            deleted[str(batch.o_id)].append(batch)
    prices = {}
    if "price:manage" in getattr(user, "permissions", ()):
        codes = {sku for r in rows for sku in r["received"]}
        sku_codes = dict((await session.execute(select(Sku.id, Sku.sku_code)
                                                .where(Sku.sku_code.in_(codes)))).all())
        current = await effective_costs_for_skus(session, list(sku_codes))
        prices = {sku_codes[key]: row.factory_cost for key, row in current.items()
                  if row.currency == "CNY" and row.cost_complete is not False}

    def display(items):
        return "、".join(f"{sku} × {qty:f}" for sku, qty in items.items())

    def money(value):
        return format(value, "f") if value is not None else None

    result = []
    for row in rows:
        estimate = Decimal(0)
        for sku, qty in row["received"].items():
            if not number(prices.get(sku)):
                estimate = None
                break
            estimate += prices[sku] * qty
        sent = row["sent_cost"]
        delta = sent - estimate if sent is not None and estimate is not None else None
        result.append(dict(replaced_io_id=substitution(row, deleted[row["order_id"]]),
                           order_id=row["order_id"], io_id=row["io_id"],
                           sent=display(row["sent"]), received=display(row["received"]),
                           sent_cost=money(sent), reference_cost=money(estimate),
                           reference_difference=money(delta), reversed_cost=money(row["reversed_cost"])))
    return result
