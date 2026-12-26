"""Read an isolated order-detail export. Never allocate an order total to SKUs."""
from collections import Counter, defaultdict
from decimal import Decimal

from openpyxl import load_workbook

from app.modules.shipment.outbound_cost import number

FIELDS = ("内部订单号", "店铺编号", "应付金额", "币种", "商品编码", "数量", "商品金额", "成本价")


async def eligible_cny_orders(session, expected):
    """Reuse the order reader's domestic-currency decision for blank ERP export cells."""
    from sqlalchemy import select
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.order.jst_paid import exported_supply_totals
    snapshots = dict((await session.execute(select(JstOrder.order_id, JstOrder.payload).where(
        JstOrder.order_id.in_(expected)))).all())
    valid = {oid for oid, data in snapshots.items() if data and data.get("unsupported_currency") is False
            and data.get("currency") in (None, "", "CNY", "RMB")
            and number(data.get("amount")) == expected[oid][2]}
    # Only missing originals can use the independent CNY receipt. Never infer
    # the payable amount from the payment or override a conflicting snapshot.
    receipts = await exported_supply_totals(session, expected.keys() - snapshots.keys())
    # An explicit zero is evidence only when paid is also zero. Never infer missing amounts.
    valid.update(oid for oid, (paid, due) in receipts.items()
                 if due is not None and due == expected[oid][2] and (due > 0 or due == paid == 0))
    return valid


def export_totals(path, expected, records, *, cny_orders=(), reasons=None):
    """Only accept complete single-shipment orders whose entire SKU breakdown agrees."""
    by_io = {int(row["io_id"]): row for row in records}
    lines = defaultdict(list)
    if reasons is None:
        reasons = {}
    book = load_workbook(path, read_only=True, data_only=False)
    try:
        sheets = 0
        for sheet in book.worksheets:
            rows = sheet.iter_rows(values_only=True)
            header = next(rows, ())
            if not all(header.count(k) == 1 for k in FIELDS):
                continue
            sheets += 1
            cols = [header.index(k) for k in FIELDS]
            for row in rows:
                if not any(x is not None for x in row):
                    continue
                oid, shop, due, currency, sku, qty, amount, cost = [row[i] for i in cols]
                if not str(oid).isascii() or not str(oid).isdecimal() or int(oid) not in expected:
                    raise ValueError("成本导出订单范围异常")
                api_currency = str(by_io[expected[int(oid)][0]].get("currency") or "").strip().upper()
                unit = str(currency or "").strip().upper()
                if api_currency not in ("", "CNY", "RMB", "人民币") or unit not in ("", "CNY", "RMB", "人民币"):
                    raise ValueError("成本导出仅支持人民币")
                if not unit and not api_currency and int(oid) not in cny_orders:
                    # No currency evidence. Exclude the entire order from this export.
                    reasons[int(oid)] = "缺币种凭证"
                    lines[int(oid)].append((None,) * 6)
                    continue
                if cost is None or not str(cost).strip():
                    reasons.setdefault(int(oid), "成本空白")
                elif number(cost) is None:
                    reasons.setdefault(int(oid), "成本格式异常")
                elif number(amount) and not number(cost):
                    reasons.setdefault(int(oid), "销售成本为零")
                lines[int(oid)].append((str(shop), number(due), str(sku), number(qty),
                                        number(amount), number(cost)))
        if sheets != 1:
            raise ValueError("未找到唯一的成本明细表")
    finally:
        book.close()
    result = {}
    for oid, parts in lines.items():
        io, _, due = expected[oid]
        ship = by_io[io]
        items = ship.get("items") or []
        if (int(ship["o_id"]) != oid or not items
                or not due or any(not i.get("sku_id") for i in items)):
            continue
        # No allocation of a parent price. Accept only fully expanded, unique
        # component rows, with the same quantities and amounts on both sides.
        parents = {str(i["combine_sku_id"]) for i in items if i.get("combine_sku_id")}
        if parents:
            codes = {str(i["sku_id"]) for i in items}
            if len(codes) != len(items) or parents & (codes | {p[2] for p in parts}):
                reasons.setdefault(oid, "套装明细无法唯一对应")
                continue
        if any(shop != str(ship["shop_id"]) or value != due or not qty or amount is None
               or cost is None or (amount and not cost) for shop, value, _, qty, amount, cost in parts):
            continue
        source = Counter((str(i["sku_id"]), number(i["qty"]), number(i["sale_amount"]))
                         for i in items if i.get("sku_id"))
        if len(source) != len(items) or source != Counter(p[2:5] for p in parts):
            continue
        prices = {p[2:5]: p[-1] for p in parts}
        if any(number(i.get("cost_price")) and number(i["cost_price"]) !=
               prices[str(i["sku_id"]), number(i["qty"]), number(i["sale_amount"])] for i in items):
            continue
        result[oid] = sum((qty * cost for _, _, _, qty, _, cost in parts), Decimal(0))
    for oid in expected.keys() - result.keys():
        reasons.setdefault(oid, "明细不匹配" if oid in lines else "导出缺单")
    return result
