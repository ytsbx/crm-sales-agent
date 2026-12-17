"""客户贡献只复用当前用户可见的出库业绩，不按买家昵称合并。"""
from collections import defaultdict
from decimal import Decimal


def customer_contribution(customers, visible, ships, net, first):
    purchases = defaultdict(set)
    unknown = set()
    for ship in ships:
        if ship.customer_id not in visible or net.get(ship.id, 0) <= 0:
            continue
        if not ship.o_id:
            unknown.add(ship.customer_id)
            continue
        # 有原单的拆单共用首批，线下仅有出库时按聚水潭订单号去重。
        key = (("first", first[ship.o_id]) if ship.o_id in first else ("order", ship.o_id))
        purchases[ship.customer_id].add(key)

    total = Decimal(0)
    complete = True
    rows = []
    other = {"unassigned": Decimal(0), "restricted": Decimal(0)}
    for cid, item in customers.items():
        sales, refund = item["sales"], item["refund"]
        value = None if sales is None else sales - refund
        if value is None:
            complete = False
        else:
            total += value
        if cid not in visible:
            bucket = "unassigned" if cid is None else "restricted"
            current = other[bucket]
            other[bucket] = current + value if current is not None and value is not None else None
            continue
        rows.append(dict(customer_id=cid, name=visible[cid], net_sales=value, gross=item["gross"],
                         refund=refund, refund_rate=round(refund / sales, 6) if sales and sales > 0 else None,
                         period_repeats=None if cid in unknown or value is None else max(0, len(purchases[cid])-1)))
    rows.sort(key=lambda r: (r["net_sales"] is None, -(r["net_sales"] or 0), r["customer_id"]))
    for row in rows:
        row["share"] = round(row["net_sales"] / total, 6) if complete and total > 0 else None
    def display(values):
        return {k: format(v, "f") if isinstance(v, Decimal) else v for k, v in values.items()}

    return {**display({"total": total if complete else None, **other}), "rows": [display(r) for r in rows]}
