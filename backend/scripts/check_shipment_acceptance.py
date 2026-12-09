"""出货台账一期隔离验收：真实桥接只读页 → run_sync 落账 → 认领/指认闭环。

跑法（隔离 PG 库，先建库+迁移+种子）：
    DATABASE_URL=postgresql+asyncpg://crm:***@127.0.0.1:5432/crm_iso_shipment_20261209 \
    PYTHONPATH=. .venv/bin/python scripts/check_shipment_acceptance.py \
        ../ops/evidence/shipment-ledger-20261209/acceptance/pages-20261209.json

只读聚水潭（页文件由 rag 桥接只读拉取），写只落隔离库；不碰生产。
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.core.database import SessionLocal
from app.core.security import hash_password
from app.modules.user.model import Role, User, user_roles
from app.modules.customer.model import Customer
from app.modules.shipment.model import JstSalesLink, JstShipment
from app.modules.shipment.service import amount_check, confirm_sales_link, run_sync

TZ = ZoneInfo("Asia/Shanghai")
# 聚水潭用户管理截图里的真实姓名（与天初 OA 同源）；隔离库补建员工供认亲
REAL_NAMES = ["刘帅帅", "陈奇", "刘倩倩", "李佳雯", "周渲诺", "王硕", "徐欣妤", "刘玉婷", "汪冰颖"]


async def main() -> None:
    pages_path = Path(sys.argv[1])
    windows = json.loads(pages_path.read_text())
    index = {w["label"]: w["pages"] for w in windows}

    async def reader(req):
        pages = index.get(req["label"], [])
        hit = next((p for p in pages if p["page"] == req["page_index"]), None)
        if hit is None:
            return {"page": req["page_index"], "has_next": False, "records": []}
        return {"page": req["page_index"], "has_next": hit["has_next"], "records": hit["records"]}

    async with SessionLocal() as session:
        # 补真实姓名员工（角色沿用张三的业务员角色）
        sales_role = (await session.execute(select(Role).where(Role.code == "salesperson"))).scalar_one()
        for i, name in enumerate(REAL_NAMES):
            exists = (await session.execute(select(User).where(User.name == name))).scalar_one_or_none()
            if not exists:
                u = User(username=f"jst_{i}", name=name,
                         password_hash=hash_password("123456"), status="active")
                session.add(u)
                await session.flush()
                await session.execute(user_roles.insert().values(user_id=u.id, role_id=sales_role.id))
        await session.commit()

        now = datetime(2026, 12, 9, 6, 0, tzinfo=TZ)
        summary = await run_sync(session, reader=reader, now=now)
        print("首轮同步:", json.dumps(summary, ensure_ascii=False))

        rows = (await session.execute(select(JstShipment))).scalars().all()
        by_attr: dict = {}
        by_amount: dict = {}
        for r in rows:
            by_attr[r.attribution_status] = by_attr.get(r.attribution_status, 0) + 1
            by_amount[r.amount_status] = by_amount.get(r.amount_status, 0) + 1
        print("归属分布:", by_attr, "金额分布:", by_amount)

        # 金额关复算：落库的 verified 行必须两道等式都平
        bad = []
        for r in rows:
            if r.amount_status == "verified":
                status, issues, _ = amount_check(r.raw)
                if status != "verified":
                    bad.append(r.io_id)
        assert not bad, f"verified 行复算不平: {bad[:5]}"

        links = (await session.execute(select(JstSalesLink))).scalars().all()
        auto = [l for l in links if l.user_id]
        pending = [l for l in links if not l.user_id]
        print(f"业务员字典: 自动认亲 {len(auto)} 待指认 {len(pending)}",
              [(l.jst_name, l.source) for l in pending][:8])

        # 自动归属演示：给两个"业务员已认亲"的买家挂对照，重跑应翻自动
        from app.modules.shipment.service import upsert_buyer_link
        customers = (await session.execute(select(Customer).limit(2))).scalars().all()
        seen: dict = {}
        for r in rows:
            if r.sales_owner_id and r.buyer_id and r.buyer_id not in seen:
                seen[r.buyer_id] = r
        picked = list(seen.values())[:2]
        for r, cust in zip(picked, customers):
            await upsert_buyer_link(session, shop_id=str(r.shop_id), buyer_id=r.buyer_id,
                                    customer_id=cust.id, buyer_name=r.shop_name, operator_id=1)
        await session.commit()
        auto_summary = await run_sync(session, reader=reader, now=now)
        rows = (await session.execute(select(JstShipment))).scalars().all()
        by_attr = {}
        for r in rows:
            by_attr[r.attribution_status] = by_attr.get(r.attribution_status, 0) + 1
        print("挂对照后重跑:", json.dumps(auto_summary, ensure_ascii=False), "归属:", by_attr)

        # 认领闭环：挑一张未归属且有买家的单
        target = next((r for r in rows if r.attribution_status == "unattributed" and r.buyer_id), None)
        claim_info = None
        if target:
            customer = (await session.execute(select(Customer).limit(1))).scalar_one()
            from app.modules.shipment.service import claim_shipment
            res = await claim_shipment(session, shipment_id=target.id, customer_id=customer.id,
                                       sales_owner_id=None, operator_id=1)
            claim_info = {"io_id": target.io_id, "customer": customer.name, "backfilled": res["backfilled"]}
            print("认领:", claim_info)

        # 指认闭环：挑一条待指认人名
        confirm_info = None
        if pending:
            link = pending[0]
            user = (await session.execute(select(User).where(User.name == REAL_NAMES[0]))).scalar_one()
            res = await confirm_sales_link(session, jst_name=link.jst_name, user_id=user.id, operator_id=1)
            confirm_info = {"jst_name": link.jst_name, "to": user.name, "backfilled": res["backfilled"]}
            print("指认:", confirm_info)

        # 幂等：再跑一轮不应新增
        again = await run_sync(session, reader=reader, now=now)
        print("二轮同步(应全 unchanged):", json.dumps(again, ensure_ascii=False))
        assert again["inserted"] == 0, again

        total = (await session.execute(select(func.count()).select_from(JstShipment))).scalar_one()
        evidence = {
            "source": str(pages_path), "first": summary, "auto_round": auto_summary, "second": again,
            "attribution": by_attr, "amount": by_amount,
            "sales_links_auto": len(auto), "sales_links_pending": len(pending),
            "claim": claim_info, "confirm": confirm_info, "total_orders": total,
        }
        out = pages_path.parent / "sync-result.json"
        out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
        print("证据落盘:", out)


if __name__ == "__main__":
    asyncio.run(main())