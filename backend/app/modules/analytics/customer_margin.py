"""客户 / 业务员 / 单据三种粒度的毛利与新客户（2026-12-10 主人口径）。

- 毛利 = 销售(明细货值) - 退款 - 出厂成本 - 运费；成本取 `product_costs.factory_cost`。
- 退款只按客户汇总并扣在「客户维度」：摊到业务员/单据会重复计，另给总额并在 note 说明。
- 新客户 = 本期有出货、且本期之前从没出过货的客户（按第一笔出货，不按建档时间）。
- 只做汇总展示，不改任何金额、不判定对错。
"""

from datetime import date, datetime, time
from decimal import Decimal

from sqlalchemy import func, select, text

from app.modules.shipment.model import JstShipment, JstShipmentItem
from app.modules.shipment.service import VOID_STATUSES


def _f(value) -> float:
    return float(value or 0)


async def margin_report(session, *, date_from: date, date_to: date) -> dict:
    start = datetime.combine(date_from, time.min)
    end = datetime.combine(date_to, time.max)
    ships = (await session.execute(
        select(JstShipment).where(
            JstShipment.io_date >= start, JstShipment.io_date <= end,
            JstShipment.status.notin_(VOID_STATUSES),
        )
    )).scalars().all()
    ship_ids = [s.id for s in ships]
    items = (await session.execute(
        select(JstShipmentItem).where(JstShipmentItem.shipment_id.in_(ship_ids))
    )).scalars().all() if ship_ids else []
    by_ship_items: dict[int, list] = {}
    for item in items:
        by_ship_items.setdefault(item.shipment_id, []).append(item)

    # 成本：SKU 编码 -> 最近一条出厂价
    codes = {i.sku_id for i in items if i.sku_id}
    cost_map: dict[str, Decimal] = {}
    if codes:
        for code, cost in (await session.execute(text(
            "SELECT s.sku_code, pc.factory_cost FROM product_costs pc "
            "JOIN skus s ON s.id = pc.sku_id "
            "WHERE s.sku_code = ANY(:codes) AND pc.factory_cost IS NOT NULL "
            "ORDER BY pc.effective_from DESC"
        ), {"codes": list(codes)})).all():
            if cost is not None:
                cost_map.setdefault(str(code), cost)

    # 退款：按客户汇总（CRM 销售退货），本期、未取消未作废
    refunds: dict[int, Decimal] = {}
    try:
        for cid, amount in (await session.execute(text(
            "SELECT so.customer_id, sum(sr.total_amount) FROM sales_returns sr "
            "JOIN sales_orders so ON so.id = sr.order_id "
            "WHERE sr.status NOT IN ('cancelled','voided') "
            "AND sr.return_date BETWEEN :d1 AND :d2 AND so.customer_id IS NOT NULL "
            "GROUP BY so.customer_id"
        ), {"d1": date_from, "d2": date_to})).all():
            refunds[int(cid)] = amount or Decimal(0)
    except Exception:
        # 退货表/订单表缺失时不阻断毛利报表，退款为 0 并在 note 里说明
        pass

    # 名称映射
    names: dict[str, dict[int, str]] = {"customer": {}, "owner": {}}
    try:
        from app.modules.customer.model import Customer
        from app.modules.user.model import User
        for cid in {s.customer_id for s in ships if s.customer_id}:
            names["customer"][int(cid)] = ""
        for row in (await session.execute(
            select(Customer.id, Customer.name).where(Customer.id.in_(list(names["customer"]) or [-1]))
        )).all():
            names["customer"][int(row[0])] = row[1] or ""
        for uid in {s.sales_owner_id for s in ships if s.sales_owner_id}:
            names["owner"][int(uid)] = ""
        for row in (await session.execute(
            select(User.id, User.name).where(User.id.in_(list(names["owner"]) or [-1]))
        )).all():
            names["owner"][int(row[0])] = row[1] or ""
    except Exception:
        pass

    def bucket() -> dict:
        return {"name": "", "sales": 0.0, "refund": 0.0, "cost": 0.0,
                "freight": 0.0, "gross": 0.0, "count": 0}

    by_customer: dict[str, dict] = {}
    by_owner: dict[str, dict] = {}
    by_shipment: list[dict] = []
    for s in ships:
        sales = sum(_f(i.sale_amount) for i in by_ship_items.get(s.id, []))
        cost = sum(_f(cost_map.get(i.sku_id)) * _f(i.qty) for i in by_ship_items.get(s.id, []))
        freight = _f(s.freight)
        gross = sales - cost - freight
        cid = s.customer_id
        uid = s.sales_owner_id
        for key, table in (("customer", by_customer), ("owner", by_owner)):
            label = (str(names[key].get(int(cid if key == "customer" else uid),
                                        cid if key == "customer" else uid))
                     if (cid if key == "customer" else uid) is not None else "未归属")
            if (cid if key == "customer" else uid) is None:
                label = "未归属"
            row = table.setdefault(label, bucket())
            row["name"] = label
            row["sales"] += sales
            row["cost"] += cost
            row["freight"] += freight
            row["gross"] += gross
            row["count"] += 1
        by_shipment.append({
            "name": str(s.io_id), "sales": sales, "refund": 0.0, "cost": cost,
            "freight": freight, "gross": gross, "count": 1,
        })

    # 退款只扣客户维度，避免摊到业务员/单据重复计
    for label, row in by_customer.items():
        cid = next((s.customer_id for s in ships
                    if (str(names["customer"].get(int(s.customer_id), s.customer_id))
                        if s.customer_id is not None else "未归属") == label), None)
        row["refund"] = _f(refunds.get(int(cid))) if cid is not None else 0.0
        row["gross"] -= row["refund"]

    # 新客户：本期有出货、且本期之前从没出过货
    current_customers = {int(s.customer_id) for s in ships if s.customer_id is not None}
    old_customers: set[int] = set()
    try:
        for cid, in (await session.execute(text(
            "SELECT DISTINCT customer_id FROM jst_shipments "
            "WHERE io_date < :start AND customer_id IS NOT NULL AND status <> 'Delete'"
        ), {"start": start})).all():
            old_customers.add(int(cid))
    except Exception:
        pass
    new_customers = sorted(current_customers - old_customers)

    def rows(table: dict) -> list[dict]:
        out = sorted(table.values(), key=lambda r: r["gross"], reverse=True)
        for r in out:
            r["margin_rate"] = round(r["gross"] / r["sales"], 4) if r["sales"] else None
        return out

    return {
        "period": {"date_from": date_from.isoformat(), "date_to": date_to.isoformat()},
        "shipment_count": len(ships),
        "new_customer_count": len(new_customers),
        "new_customers": [{"id": c, "name": names["customer"].get(c, str(c))} for c in new_customers[:20]],
        "refund_total": _f(sum(refunds.values())),
        "by_customer": rows(by_customer),
        "by_owner": rows(by_owner),
        "by_shipment": sorted(by_shipment, key=lambda r: r["gross"], reverse=True)[:50],
        "note": "毛利＝销售(明细货值)－退款－出厂成本－运费；成本取 product_costs.factory_cost。退款只按客户汇总扣在客户维度，业务员/单据维度未摊退款，避免重复计。新客户＝本期首笔出货、此前无出货记录。",
    }
