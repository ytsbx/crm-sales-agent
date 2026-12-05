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
from app.modules.customer.model import Contact, Customer, CustomerFollower
from app.modules.lead.followers import add_lead_followers
from app.modules.lead.model import Lead
from app.modules.user.model import User
from app.modules.wecom.model import WeComExternalContact, WeComFollowRelationship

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
    """算出每一条要降级的客户：线索归属谁、还有哪些人共同跟进。

    归属不能读 `customers.owner_id` —— 2026-11-27 起客户不再有默认负责人，
    12 月导入的 486 条这一列全是空的，直接抄会让它们变成「无主线索」掉进
    公共池，谁都能领。真正管这个客户的人记在 `customer_followers`，企微里
    谁先加的好友记在 `wecom_follow_relationships.add_time`。所以：

    - 归属人 = 企微跟进关系里 add_time 最早、且能对上唯一在职账号的那位；
    - 都对不上时退回 `customer_followers` 里最早加入的那位；
    - 跟进人 = 上面这批人 + 其余有效客户跟进人（去重、按添加时间排）。
    """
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
    customer_ids = [c.id for c in customers]

    # 有效客户跟进人（CRM 账号）
    follower_rows = (
        await session.execute(
            select(CustomerFollower.customer_id, CustomerFollower.user_id)
            .where(
                CustomerFollower.customer_id.in_(customer_ids),
                CustomerFollower.deleted_at.is_(None),
            )
            .order_by(CustomerFollower.customer_id, CustomerFollower.created_at, CustomerFollower.id)
        )
    ).all() if customer_ids else []
    followers_by_customer: dict[int, list[int]] = {}
    for customer_id, user_id in follower_rows:
        bucket = followers_by_customer.setdefault(customer_id, [])
        if user_id not in bucket:
            bucket.append(user_id)

    rows: list[dict] = []
    ext_by_customer: dict[int, str] = {}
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
        if external_userid:
            ext_by_customer[customer.id] = external_userid
        rows.append(
            {
                "customer_id": customer.id,
                "customer_name": customer.name,
                "owner_id": customer.owner_id,
                "contact_ids": [c.id for c in contacts],
                "external_userid": external_userid,
                "mobile": next((c.mobile for c in contacts if c.mobile), None),
            }
        )

    exts = sorted(set(ext_by_customer.values()))
    mirror_by_ext: dict[str, int] = {}
    rels_by_mirror: dict[int, list] = {}
    if exts:
        mirrors = (
            await session.execute(
                select(WeComExternalContact).where(
                    WeComExternalContact.external_userid.in_(exts)
                )
            )
        ).scalars().all()
        mirror_by_ext = {m.external_userid: m.id for m in mirrors}
        mirror_ids = list(mirror_by_ext.values())
        if mirror_ids:
            rels = (
                await session.execute(
                    select(WeComFollowRelationship)
                    .where(
                        WeComFollowRelationship.external_contact_id.in_(mirror_ids),
                        WeComFollowRelationship.status == "active",
                    )
                    .order_by(
                        WeComFollowRelationship.external_contact_id,
                        WeComFollowRelationship.add_time,
                        WeComFollowRelationship.id,
                    )
                )
            ).scalars().all()
            for rel in rels:
                rels_by_mirror.setdefault(rel.external_contact_id, []).append(rel)

    # 企微账号 → CRM 在职用户（只认唯一映射；一个账号对上两个人就不猜）
    users = (
        await session.execute(select(User).where(User.status == "active"))
    ).scalars().all()
    mapped: dict[str, list[int]] = {}
    for user in users:
        if user.wecom_userid:
            mapped.setdefault(user.wecom_userid, []).append(user.id)
    # 名字表直接取在职用户：人数不多，避免再拼一次大 IN。
    user_names = {
        uid: name
        for uid, name in (await session.execute(
            select(User.id, User.name).where(User.status == "active")
        )).all()
    }

    for row in rows:
        customer_followers = followers_by_customer.get(row["customer_id"], [])
        ordered: list[int] = []
        ext = row["external_userid"]
        mirror_id = mirror_by_ext.get(ext) if ext else None
        for rel in rels_by_mirror.get(mirror_id, []) if mirror_id else []:
            ids = mapped.get(rel.wecom_userid, [])
            if len(ids) == 1 and ids[0] not in ordered:
                ordered.append(ids[0])
        for user_id in customer_followers:
            if user_id not in ordered:
                ordered.append(user_id)
        owner_id = ordered[0] if ordered else row["owner_id"]
        if owner_id is not None and owner_id not in ordered:
            ordered.insert(0, owner_id)
        row["owner_id"] = owner_id
        row["owner_name"] = user_names.get(owner_id, "") if owner_id else ""
        row["follower_ids"] = ordered
        row["follower_names"] = "、".join(
            user_names.get(uid, f"#{uid}") for uid in ordered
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
            ["客户id", "客户名", "归属人id", "归属人", "跟进人数", "跟进人",
             "联系人数", "手机号", "企微userid", "跳过原因"]
        )
        for row in rows:
            writer.writerow([
                row["customer_id"],
                row["customer_name"],
                row["owner_id"] or "",
                row.get("owner_name", ""),
                len(row.get("follower_ids", [])),
                row.get("follower_names", ""),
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
            if row.get("follower_ids"):
                await add_lead_followers(
                    session,
                    lead.id,
                    row["follower_ids"],
                    source="wecom_demote",
                    created_by=operator_id,
                )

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
                    "follower_ids": row.get("follower_ids", []),
                    "deleted_at": customer.deleted_at.isoformat() if customer.deleted_at else None,
                }),
            })

            now = _now()
            # 客户都不要了，挂在它名下的「跟进人关系」也一并标删：
            # 留着就是一堆指向已删除客户的孤儿行。归属信息已经写进线索的
            # 共同跟进人，回滚时按 snapshot 里的 follower_ids 原样恢复。
            followers = (
                await session.execute(
                    select(CustomerFollower).where(
                        CustomerFollower.customer_id == customer.id,
                        CustomerFollower.deleted_at.is_(None),
                    )
                )
            ).scalars().all()
            follower_ids = [row.id for row in followers]
            snapshot = json.loads(row.get("snapshot") or "{}")
            snapshot["follower_ids"] = follower_ids
            await session.execute(text(
                f"UPDATE {table} SET snapshot = CAST(:snap AS jsonb) WHERE customer_id = :cid"
            ), {"snap": json.dumps(snapshot), "cid": customer.id})
            for follower in followers:
                follower.deleted_at = now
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
            snapshot = row.get("snapshot") or {}
            if isinstance(snapshot, str):
                snapshot = json.loads(snapshot or "{}")
            follower_ids = snapshot.get("follower_ids") or []
            if follower_ids:
                followers = (
                    await session.execute(
                        select(CustomerFollower).where(CustomerFollower.id.in_(follower_ids))
                    )
                ).scalars().all()
                for follower in followers:
                    follower.deleted_at = None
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
