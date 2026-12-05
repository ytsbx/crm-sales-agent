"""线索跟进人的读写与可见性判定。

2026-12-05 主人口径：线索中心不再有「负责人」，只保留「跟进人」。
`leads.owner_id` 列还在（避免动表、兼容历史数据），但业务上不再写入、
不再展示、不再用于筛选或统计；一条线索归谁，只看 `lead_followers`。

可见性规则：
- 管理员 / data_scope=all：全部可见；
- 普通用户：只看自己参与的线索（`lead_followers` 里有自己）；
- 一条跟进人都没有的线索：只有持有 `lead:assign` 的主管/管理员可见，
  避免没人认领的线索堆到每个业务员列表里。
"""

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.lead.model import Lead, LeadFollower
from app.modules.user.model import User


def has_active_followers_clause():
    """相关子查询：这条线索至少有一个有效跟进人。"""
    return exists(
        select(LeadFollower.id).where(
            LeadFollower.lead_id == Lead.id,
            LeadFollower.deleted_at.is_(None),
        )
    )


def lead_scope_clause(owner_ids: list[int] | None, *, include_unassigned: bool = False):
    """列表过滤条件：`owner_ids=None` 表示不做范围限制（管理员）。

    普通用户按「我在跟进人名单里」判断；`include_unassigned=True`（主管）
    额外能看到一条跟进人都没有的线索。
    """
    if owner_ids is None:
        return None
    mine = or_(
        Lead.id.in_(
            select(LeadFollower.lead_id).where(
                LeadFollower.user_id.in_(owner_ids),
                LeadFollower.deleted_at.is_(None),
            )
        ),
        # 过渡兜底：迁移前遗留的 owner_id 仍按旧口径可见。
        # 新数据 owner_id 恒为 NULL，这条不会生效。
        Lead.owner_id.in_(owner_ids),
    )
    if include_unassigned:
        return or_(mine, ~has_active_followers_clause())
    return mine


async def active_follower_ids(
    session: AsyncSession, lead_id: int, *, for_update: bool = False
) -> list[int]:
    stmt = select(LeadFollower.user_id).where(
        LeadFollower.lead_id == lead_id,
        LeadFollower.deleted_at.is_(None),
    )
    if for_update:
        stmt = stmt.with_for_update()
    return list((await session.execute(stmt)).scalars().all())


async def has_active_followers(session: AsyncSession, lead_id: int) -> bool:
    row = (
        await session.execute(
            select(LeadFollower.id)
            .where(
                LeadFollower.lead_id == lead_id,
                LeadFollower.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).first()
    return row is not None


async def is_lead_visible_to(
    session: AsyncSession,
    lead: Lead,
    owner_ids: list[int] | None,
    *,
    include_unassigned: bool = False,
) -> bool:
    """单条线索是否在当前用户范围内（与列表同一口径）。"""
    if owner_ids is None:
        return True
    if lead.owner_id is not None and int(lead.owner_id) in owner_ids:
        return True
    if (
        await session.execute(
            select(LeadFollower.id)
            .where(
                LeadFollower.lead_id == lead.id,
                LeadFollower.user_id.in_(owner_ids),
                LeadFollower.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).first() is not None:
        return True
    if include_unassigned and not await has_active_followers(session, lead.id):
        return True
    return False


async def followers_map(
    session: AsyncSession, lead_ids: list[int]
) -> dict[int, list[dict]]:
    """批量取有效跟进人（含姓名），供列表/详情序列化。"""
    if not lead_ids:
        return {}
    rows = (
        await session.execute(
            select(
                LeadFollower.lead_id,
                LeadFollower.user_id,
                LeadFollower.source,
                LeadFollower.created_at,
                User.name,
            )
            .join(User, User.id == LeadFollower.user_id)
            .where(
                LeadFollower.lead_id.in_(lead_ids),
                LeadFollower.deleted_at.is_(None),
            )
            .order_by(LeadFollower.lead_id, LeadFollower.created_at, LeadFollower.id)
        )
    ).all()
    result: dict[int, list[dict]] = {}
    for lead_id, user_id, source, created_at, name in rows:
        result.setdefault(lead_id, []).append(
            {
                "user_id": user_id,
                "name": name,
                "source": source,
                "created_at": created_at,
            }
        )
    return result


async def add_lead_followers(
    session: AsyncSession,
    lead_id: int,
    user_ids,
    *,
    source: str,
    created_by: int | None = None,
) -> list[int]:
    """幂等加入跟进人：已有效的不重复；软删过的恢复为有效。返回新增/恢复的 id。"""
    targets = {int(uid) for uid in user_ids if uid}
    if not targets:
        return []
    rows = (
        await session.execute(
            select(LeadFollower).where(
                LeadFollower.lead_id == lead_id,
                LeadFollower.user_id.in_(targets),
            )
        )
    ).scalars().all()
    by_user = {row.user_id: row for row in rows}
    changed: list[int] = []
    for user_id in sorted(targets):
        row = by_user.get(user_id)
        if row is None:
            session.add(
                LeadFollower(
                    lead_id=lead_id,
                    user_id=user_id,
                    source=source,
                    created_by=created_by,
                    deleted_at=None,
                )
            )
            changed.append(user_id)
        elif row.deleted_at is not None:
            row.deleted_at = None
            changed.append(user_id)
    await session.flush()
    return changed


async def remove_lead_follower(
    session: AsyncSession, lead_id: int, user_id: int
) -> bool:
    """把某人移出跟进人（软删）。返回是否确有变化。"""
    row = (
        await session.execute(
            select(LeadFollower)
            .where(
                LeadFollower.lead_id == lead_id,
                LeadFollower.user_id == user_id,
                LeadFollower.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalars().first()
    if row is None:
        return False
    from datetime import UTC, datetime

    row.deleted_at = datetime.now(UTC)
    await session.flush()
    return True


async def remove_all_lead_followers(session: AsyncSession, lead_id: int) -> int:
    """清空跟进人（用于退回线索池）。返回移除数量。"""
    rows = (
        await session.execute(
            select(LeadFollower)
            .where(
                LeadFollower.lead_id == lead_id,
                LeadFollower.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalars().all()
    from datetime import UTC, datetime

    now = datetime.now(UTC)
    for row in rows:
        row.deleted_at = now
    if rows:
        await session.flush()
    return len(rows)


def follower_ids_of(
    lead_followers: dict[int, list[dict]], lead_id: int
) -> list[int]:
    """从批量结果里取某个线索的跟进人 id。"""
    return [item["user_id"] for item in lead_followers.get(lead_id, [])]


async def offboard_user_from_leads(
    session: AsyncSession,
    user_id: int,
    *,
    operator_id: int | None,
    reason: str,
) -> tuple[int, int]:
    """员工停用/离职：把他从所有未结束线索的跟进人里移出。

    返回 `(移出的跟进关系数, 因此退回公海的线索数)`。
    还有别的跟进人的线索不动；移空了才回公海（status=pending）。
    已转化/已废弃的线索保留历史，不动。
    """
    from datetime import UTC, datetime

    from app.core.audit import write_audit

    rows = (
        await session.execute(
            select(LeadFollower, Lead)
            .join(Lead, Lead.id == LeadFollower.lead_id)
            .where(
                LeadFollower.user_id == user_id,
                LeadFollower.deleted_at.is_(None),
                Lead.deleted_at.is_(None),
                Lead.status.in_(("pending", "assigned", "following")),
            )
        )
    ).all()
    if not rows:
        return 0, 0

    now = datetime.now(UTC)
    lead_ids: set[int] = set()
    for follower, lead in rows:
        follower.deleted_at = now
        lead_ids.add(lead.id)
    await session.flush()

    pooled = 0
    for lead_id in lead_ids:
        remaining = (
            await session.execute(
                select(LeadFollower.id)
                .where(
                    LeadFollower.lead_id == lead_id,
                    LeadFollower.deleted_at.is_(None),
                )
                .limit(1)
            )
        ).first()
        if remaining is None:
            lead = await session.get(Lead, lead_id)
            if lead is not None and lead.status in ("pending", "assigned", "following"):
                lead.status = "pending"
                pooled += 1
        await write_audit(
            session,
            operator_id=operator_id,
            action="remove_follower",
            business_type="lead",
            business_id=lead_id,
            before={"follower_id": user_id, "reason": reason},
            after={"removed": True},
        )

    await session.flush()
    return len(rows), pooled
