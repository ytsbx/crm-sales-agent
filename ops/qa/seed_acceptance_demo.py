"""本地验收用模拟数据：3 张聚水潭订单 + 4 张出库。

只写本地开发库，可重复执行（同号先清后插）。跑完后：
  - 订单中心能看到 900001/900002/900003
  - 出货台账能看到 900001 单批、900002 分两批
  - 900003 实付 620 > 应付 500，待收为零，不发送超付提醒

用法：cd backend && PYTHONPATH=. .venv/bin/python ../ops/qa/seed_acceptance_demo.py
"""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, select, text

from app.core.database import SessionLocal
from app.core.timebase import to_business
import app.modules.quote.model  # noqa: F401  注册 quote_versions，否则 jst_orders 外键解析失败
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment.model import JstShipment, JstShipmentItem
from app.modules.shipment.service import amount_check

DEMO_ORDERS = (900001, 900002, 900003)
DEMO_SKUS = (("ZKB-0011", "中空板箱 5mm（汽配线） · A"), ("CLM-0021", "PE 拉伸缠绕膜 · A"))
CUSTOMER_IDS = (11, 13, 198)
BASE = datetime(2026, 12, 15, 3, tzinfo=UTC)  # 跟着「今天」走，订单中心默认只看近 2 天


def payload(order_id, amount, paid, freight, customer_hint, qty, status="Confirmed"):
    """聚水潭订单快照里本项目实际用到的那部分字段。"""
    return {
        "items": [{"sku": DEMO_SKUS[0][0], "name": DEMO_SKUS[0][1], "quantity": str(qty),
                   "price": str(Decimal(amount - freight) / qty), "gift": False, "bundle": False}],
        "order_id": order_id, "so_id": f"SO{order_id}", "status": status,
        "shop_id": "7", "shop": "抖音-天初旗舰店", "order_type": "普通订单",
        "amount": str(amount), "paid_amount": str(paid), "freight": str(freight),
        "buyer_id": f"BUY{order_id}", "receiver_name": f"验收收货人{order_id % 100}",
        "receiver_mobile": "13800000000", "sales_staff_name": "张海涛",
        "ordered_at": (BASE - timedelta(days=2)).isoformat(), "customer_hint": customer_hint,
    }


async def main():
    async with SessionLocal() as s:
        # 用原生 SQL 清理，避免 ORM 解析全库外键（quote_versions 等表本项目未加载）
        ids = ",".join(str(i) for i in DEMO_ORDERS)
        await s.execute(text(f"delete from jst_shipment_items where shipment_id in (select id from jst_shipments where o_id in ({ids}))"))
        await s.execute(text(f"delete from jst_shipments where o_id in ({ids})"))
        await s.execute(text(f"delete from jst_orders where order_id in ({ids})"))

        shipments = [
            # 单批：一次发完
            dict(id=900011, io_id=990001, o_id=900001, cust=None, day=0, qty="10"),
            # 分批：同单两批
            dict(id=900012, io_id=990002, o_id=900002, cust=CUSTOMER_IDS[1], day=0, qty="8", attr="auto"),
            dict(id=900013, io_id=990003, o_id=900002, cust=CUSTOMER_IDS[1], day=1, qty="8", attr="auto"),
            # 超付单
            dict(id=900014, io_id=990004, o_id=900003, cust=None, day=0, qty="5"),
        ]
        orders = [
            (900001, 1200, 1200, 80, CUSTOMER_IDS[0]),
            (900002, 2000, 1000, 120, CUSTOMER_IDS[1]),
            (900003, 500, 620, 40, CUSTOMER_IDS[2]),
        ]
        for oid, amount, paid, freight, cust in orders:
            batches = [row for row in shipments if row["o_id"] == oid]
            qty = sum(Decimal(row["qty"]) for row in batches)
            snapshot = payload(oid, amount, paid, freight, cust, qty)
            for batch in batches:
                batch["price"] = Decimal(snapshot["items"][0]["price"])
                batch["freight"] = Decimal(freight) / len(batches)
                batch["paid"] = Decimal(paid) / len(batches)
            s.add(JstOrder(order_id=oid, ordered_at=BASE - timedelta(days=2),
                           online_order_no=f"SO{oid}", synced_at=BASE,
                           payload=snapshot))

        for row in shipments:
            shipped = BASE + timedelta(days=row["day"])
            goods = row["price"] * Decimal(row["qty"])
            total = goods + row["freight"]
            status, issues, _ = amount_check({
                "pay_amount": total, "freight": row["freight"],
                "items": [{"qty": row["qty"], "sale_price": row["price"], "sale_amount": goods}],
            })
            s.add(JstShipment(id=row["id"], io_id=row["io_id"], o_id=row["o_id"], so_id=f"SO{row['o_id']}",
                              shop_id="7", shop_name="抖音-天初旗舰店", status="Confirmed", io_date=shipped,
                              pay_amount=total, amount_status=status, amount_issues=issues,
                              buyer_paid_amount=row["paid"],
                              freight=row["freight"], customer_id=row["cust"],  # None = 未匹配到客户，进「待认领」队列
                              receiver_name=f"验收收货人{row['o_id'] % 100}", receiver_mobile="13800000000",
                              sales_staff_name="张海涛", creator_name="系统同步",
                              attribution_status=row.get("attr", "unattributed"),
                              attribution_basis="店铺映射（验收模拟）" if row.get("attr") else None,
                              raw={"io_id": row["io_id"], "status": "Confirmed",
                                   "created": to_business(shipped).strftime("%Y-%m-%d %H:%M:%S")}))
            s.add(JstShipmentItem(shipment_id=row["id"], ioi_id=row["id"] * 10, sku_id=DEMO_SKUS[0][0],
                                  name=DEMO_SKUS[0][1], qty=Decimal(row["qty"]),
                                  sale_price=Decimal(row["price"]),
                                  sale_amount=goods))
        await s.commit()

    async with SessionLocal() as s:
        print("订单", await s.scalar(text("select count(*) from jst_orders where order_id in (900001,900002,900003)")))
        print("出库", await s.scalar(text("select count(*) from jst_shipments where o_id in (900001,900002,900003)")))
        print("明细", await s.scalar(text("select count(*) from jst_shipment_items where shipment_id between 900011 and 900014")))


if __name__ == "__main__":
    asyncio.run(main())