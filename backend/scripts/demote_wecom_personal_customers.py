"""把「企微来源的个人客户」降级为线索（存量一次性迁移，可回滚）。

## 为什么要这一步

2026-12-05 之前，企微每加一个好友就在客户中心建一个「个人客户」，线上
2,936 家客户是微信通讯录。新口径是：好友先进线索中心，由添加人补公司信息，
客户中心按公司建档案。存量这批人已经不成立了，要整体降级。

## 这批人的业务链是空的

上线前核对过：这 2,936 条在 sales_orders / quotes / opportunities /
sample_requests / followups / tasks / biz_docs 里全部 0 条 —— 降级不会
让任何单子失去客户。脚本执行前会再查一次，发现有关联业务就整批中止
（`--allow-linked` 才继续，正常不该用）。

## 一个客户被存了两遍

企微导入时同一个人既建了客户档案、又在客户下建了一条同名联系人。
降级时客户档案撤掉、人已经在线索里，所以**联系人一并软删**；企微镜像行
（wecom_external_contacts）清掉客户/联系人指向，状态置 `leaded`，
下次同步既不重复生成线索，也不会再冒到「待处理」里。

## 用法

    # 1) 只读预演，出 CSV（默认，不写库）
    python scripts/demote_wecom_personal_customers.py --csv /tmp/wecom_demote.csv

    # 2) 真正执行（会先建备份表）
    python scripts/demote_wecom_personal_customers.py --execute --operator-id 5

    # 3) 回滚某一批
    python scripts/demote_wecom_personal_customers.py --rollback 20261205_101500

回滚只还原"降级"这个动作本身：客户/联系人 deleted_at 清空、企微镜像指向
复原、这一批生成的线索硬删。之后客户中心又会出现这批个人客户 —— 回滚是
给"发现口径不对"用的，不是日常操作。
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select, text

from app.core.database import SessionLocal
from app.modules.customer.model import Contact, Customer
from app.modules.lead.model import Lead
from app.modules.wecom.model import WeComExternalContact

SOURCE = "企业微信"
CUSTOMER_TYPE = "个人"
#: 这 7 张表里只要有一条引用，就说明这个"个人客户"已经参与过业务，不能悄悄降级。
LINKED_TABLES = (
    "sales_orders",
    "quotes",
    "opportunities",
    "sample_requests",
    "followups",
    "tasks",
    "biz_docs",
)


def _now() -> datetime:
    return datetime.now(UTC)


async def _linked_counts(session, customer_ids: list[int]) -> dict[str, int]:
    """这批客户在业务表里的引用数；用来判断"降级会不会切断业务"。"""
    if not customer_ids:
        return {}
    counts: dict[str, int] = {}
    for table in LINKED_TABLES:
        exists = await session.scalar(
            text("SELECT to_regclass(:t)"), {"t": f"public.{table}"}
        )
        if not exists:
            continue
        value = await session.scalar(
            text(f"SELECT count(*) FROM {table} WHERE customer_id = ANY(:ids)"),
            {"ids": customer_ids},
        )
        counts[table] = int(value or 0)
    return counts


async def _plan(session) -> list[dict]:
    customers = (
        await session.execute(
            select(Customer)
            .where(
                Customer.deleted_at.is_(None),
                Customer.customer_type == CUSTOMER_TYPE,
                Customer.source == SOURCE,
            )
            .order_by(Customer.id)
        )
    ).scalars().all()
    rows: list[dict] = []
    for customer in customers:
        contacts = (
            await session.execute(
                select(Contact)
                .where(Contact.customer_id == customer.id, Contact.deleted_at.is_(None))
                .order_by(Contact.is_primary.desc(), Contact.id)
            )
        ).scalars().all()
        external_userid = next(
            (c.external_userid for c in contacts if c.external_userid), None
        )
        mobile = next((c.mobile for c in contacts if c.mobile), None)
        rows.append(
            {
                "customer_id": customer.id,
                "customer_name": customer.name,
                "owner_id": customer.owner_id,
                "contact_ids": [c.id for c in contacts],
                "external_userid": external_userid,
                "mobile": mobile,
            }
        )
    return rows


async def _existing_lead_map(session, external_userids: list[str]) -> dict[str, int]:
    if not external_userids:
        return {}
    rows = (
        await session.execute(
            select(Lead.external_userid, Lead.id).where(
                Lead.external_userid.in_(external_userids)
            )
        )
    ).all()
    return {ext: lead_id for ext, lead_id in rows if ext}


async def _actionable(session, rows: list[dict]) -> list[dict]:
    leads = await _existing_lead_map(
        session, [r["external_userid"] for r in rows if r["external_userid"]]
    )
    for row in rows:
        ext = row["external_userid"]
        if not ext:
            row["skip"] = "没有企微 external_userid，无法保证幂等"
        elif ext in leads:
            row["skip"] = f"已有线索 id={leads[ext]}"
        else:
            row["skip"] = ""
    return [row for row in rows if not row["skip"]]


def _write_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            ["客户id", "客户名", "归属人id", "联系人数", "手机号", "企微userid", "跳过原因"]
        )
        for row in rows:
            writer.writerow([
                row["customer_id"],
                row["customer_name"],
                row["owner_id"] or "",
                len(row["contact_ids"]),
                row["mobile"] or "",
                row["external_userid"] or "",
                row["skip"],
            ])


async def _backup_table_name(batch: str) -> str:
    return f"zz_wecom_demote_backup_{batch}"


async def execute(rows: list[dict], operator_id: int | None) -> str:
    batch = _now().strftime("%Y%m%d_%H%M%S")
    table = await _backup_table_name(batch)
    async with SessionLocal() as session:
        await session.execute(text(
            f"CREATE TABLE {table} ("
            " customer_id bigint PRIMARY KEY,"
            " lead_id bigint,"
            " contact_ids jsonb NOT NULL DEFAULT '[]'::jsonb,"
            " mirrors jsonb NOT NULL DEFAULT '[]'::jsonb,"
            " snapshot jsonb NOT NULL DEFAULT '{}'::jsonb)"
        ))
        for row in rows:
            customer = await session.get(Customer, row["customer_id"])
            contact_ids = row["contact_ids"]
            contacts = (
                await session.execute(select(Contact).where(Contact.id.in_(contact_ids)))
            ).scalars().all() if contact_ids else []
            mirrors = []
            if row["external_userid"]:
                mirrors = (
                    await session.execute(
                        select(WeComExternalContact).where(
                            WeComExternalContact.external_userid == row["external_userid"]
                        )
                    )
                ).scalars().all()
            lead = Lead(
                name=row["customer_name"][:200],
                contact_name=(row["customer_name"] or "")[:64],
                mobile=row["mobile"],
                source=SOURCE,
                source_detail="企微存量个人客户降级",
                status="assigned" if row["owner_id"] else "pending",
                owner_id=row["owner_id"],
                created_by=operator_id,
                external_userid=row["external_userid"],
                wecom_contact_id=mirrors[0].id if mirrors else None,
                remark="企业微信存量个人客户降级而来；补全公司信息后转客户，个人买家可转个人客户。",
            )
            session.add(lead)
            await session.flush()

            # 备份：回滚要知道这一批改了什么
            await session.execute(text(
                f"INSERT INTO {table} (customer_id, lead_id, contact_ids, mirrors, snapshot)"
                " VALUES (:cid, :lid, CAST(:contacts AS jsonb), CAST(:mirrors AS jsonb), CAST(:snap AS jsonb))"
            ), {
                "cid": customer.id,
                "lid": lead.id,
                "contacts": json.dumps(contact_ids),
                "mirrors": json.dumps([
                    {"id": m.id, "crm_customer_id": m.crm_customer_id,
                     "crm_contact_id": m.crm_contact_id,
                     "normalize_status": m.normalize_status}
                    for m in mirrors
                ]),
                "snap": json.dumps({
                    "name": customer.name,
                    "owner_id": customer.owner_id,
                    "deleted_at": customer.deleted_at.isoformat() if customer.deleted_at else None,
                }),
            })

            now = _now()
            for mirror in mirrors:
                mirror.crm_customer_id = None
                mirror.crm_contact_id = None
                mirror.normalize_status = "leaded"
            for contact in contacts:
                contact.deleted_at = now
            customer.deleted_at = now
        await session.commit()
    return batch


async def rollback(batch: str) -> tuple[int, int]:
    table = await _backup_table_name(batch)
    async with SessionLocal() as session:
        exists = await session.scalar(text("SELECT to_regclass(:t)"), {"t": f"public.{table}"})
        if not exists:
            raise SystemExit(f"找不到备份表 {table}")
        rows = (await session.execute(text(f"SELECT * FROM {table}"))).mappings().all()
        for row in rows:
            lead_id = row["lead_id"]
            if lead_id:
                lead = await session.get(Lead, lead_id)
                if lead is not None:
                    await session.delete(lead)
            customer = await session.get(Customer, row["customer_id"])
            if customer is not None:
                customer.deleted_at = None
            contact_ids = row["contact_ids"] or []
            if contact_ids:
                contacts = (
                    await session.execute(select(Contact).where(Contact.id.in_(contact_ids)))
                ).scalars().all()
                for contact in contacts:
                    contact.deleted_at = None
            for mirror_row in row["mirrors"] or []:
                mirror = await session.get(WeComExternalContact, mirror_row["id"])
                if mirror is not None:
                    mirror.crm_customer_id = mirror_row["crm_customer_id"]
                    mirror.crm_contact_id = mirror_row["crm_contact_id"]
                    mirror.normalize_status = mirror_row["normalize_status"]
        await session.commit()
    return len(rows), len(rows)


async def main() -> None:
    parser = argparse.ArgumentParser(description="企微个人客户存量降级为线索")
    parser.add_argument("--csv", default="/tmp/wecom_demote_preview.csv")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--rollback", default="")
    parser.add_argument("--operator-id", type=int, default=None)
    parser.add_argument("--allow-linked", action="store_true")
    args = parser.parse_args()

    if args.rollback:
        restored, _ = await rollback(args.rollback)
        print(f"已回滚批次 {args.rollback}：{restored} 条")
        return

    async with SessionLocal() as session:
        rows = await _plan(session)
        linked = await _linked_counts(session, [r["customer_id"] for r in rows])
        todo = await _actionable(session, rows)

    _write_csv(rows, Path(args.csv))
    print(f"命中 {len(rows)} 个企微个人客户；可降级 {len(todo)} 条；清单写到 {args.csv}")
    if linked and any(linked.values()):
        print("⚠️ 有客户已关联业务数据：", json.dumps(linked, ensure_ascii=False))
        if not args.allow_linked:
            print("已中止。请先人工核对这些客户，确需继续再加 --allow-linked。")
            return
    else:
        print("业务引用检查：7 张业务表均 0 条，降级不会切断业务链")

    if not args.execute:
        print("这是预演（只读）。确认无误后加 --execute 执行。")
        return

    batch = await execute(todo, args.operator_id)
    print(f"已执行，批次 {batch}；备份表 zz_wecom_demote_backup_{batch}")


if __name__ == "__main__":
    asyncio.run(main())
