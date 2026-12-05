"""线索跟进人的读写与可见性判定。

约定：
- 一条线索可以有多名有效跟进人（`lead_followers.deleted_at IS NULL`）；
- `leads.owner_id` 仍是「添加人/主责人」，用于展示和分配；
- 可见性 = 负责人、跟进人、或未分配线索（线索池），三者满足其一即可。
"""

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.lead.model import Lead, LeadFollower
from app.modules.user.model import User


def lead_scope_clause(owner_ids: list[int] | None):
    """列表过滤条件：None 表示不做范围限制。

    未分配线索（owner_id 为空）对所有能查看线索的人可见 —— 那是线索池；
    已分配线索按「负责人或跟进人」是否落在数据范围内判断。
    """
    if owner_ids is None:
        return None
    return or_(
        Lead.owner_id.in_(owner_ids),
        Lead.owner_id.is_(None),
        Lead.id.in_(
            select(LeadFollower.lead_id).where(
                LeadFollower.user_id.in_(owner_ids),
                LeadFollower.deleted_at.is_(None),
            )
        ),
    )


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


async def is_lead_visible_to(
    session: AsyncSession, lead: Lead, owner_ids: list[int] | None
) -> bool:
    """单条线索是否在当前用户范围内（与列表同一口径）。"""
    if owner_ids is None:
        return True
    if lead.owner_id is None:
        return True
    if int(lead.owner_id) in owner_ids:
        return True
    return (
        await session.execute(
            select(LeadFollower.id)
            .where(
                LeadFollower.lead_id == lead.id,
                LeadFollower.user_id.in_(owner_ids),
                LeadFollower.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).first() is not None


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


def follower_ids_of(
    lead_followers: dict[int, list[dict]], lead_id: int
) -> list[int]:
    """从批量结果里取某个线索的跟进人 id。"""
    return [item["user_id"] for item in lead_followers.get(lead_id, [])]
