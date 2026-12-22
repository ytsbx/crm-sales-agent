"""外部系统订单只核查成本完整性，金额沿用现有出库、售后和补发归集。"""
from collections import defaultdict
from sqlalchemy import select
from app.modules.order.jst_order_store import JstOrder, original_order_id


def tagged(ship):
    return any(t.strip().rstrip("❗!") == "外部系统订单"
               for t in (getattr(ship, "labels", None) or "").split(","))


async def external_rows(session, ships, net, costs, reports, receipts):
    ids = {s.o_id for s in ships if s.o_id and tagged(s) and s.status == "Confirmed"}
    if not ids:
        return []
    roots = dict((await session.execute(select(JstOrder.order_id, original_order_id())
                 .where(JstOrder.order_id.in_(ids)))).all())
    return summarize(ships, roots, net, costs, reports, receipts)


def summarize(ships, roots, net, costs, reports, receipts):
    groups = defaultdict(list)
    for s in ships:
        if s.o_id and tagged(s) and s.status == "Confirmed":
            groups[roots.get(s.o_id) or s.o_id].append(s)
    rows = []
    for root, group in groups.items():
        keys = {s.id for s in group}
        values = [net[k] for k in keys if net.get(k) is not None]
        income = sum(values) if len(values) == 1 else None
        cost = None if any(costs.get(k) is None for k in keys) else sum(costs[k] for k in keys)
        # 仅完整可见的整组才判断成本冲回。补发已归集时保留原结果。
        received = receipts.get(root)
        incomplete = received is not None and keys != received
        review = bool(received and not incomplete and income is not None and income > 0 and cost == 0)
        if review:
            for k in keys:
                costs[k] = None
                reports.pop(k, None)
        rows.append(dict(root=str(root), orders=sorted({str(s.o_id) for s in group}),
                         net=None if income is None else format(income, "f"),
                         cost=None if review or incomplete or cost is None else format(cost, "f"),
                         review=review))
    return sorted(rows, key=lambda row: (not row["review"], row["root"]))
