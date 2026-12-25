"""线索业务逻辑。"""

from datetime import UTC, datetime

from sqlalchemy import Select, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.data_scope import scoped_owner_ids
from app.core.deps import CurrentUser
from app.core.errors import AppError, ErrorCode
from app.modules.lead.model import Lead, LeadAssignment, LeadFollower
from app.modules.user.model import User

STATUS_LABEL = {
    "pending": "待分配",
    "assigned": "已分配",
    "following": "跟进中",
    "converted": "已转客户",
    "invalid": "已归档",
}

#: 首页默认隐藏的终止状态：已转客户和已归档只在主动筛选时显示。
CLOSED_LEAD_STATUSES = ("converted", "invalid")


def serialize_lead(
    lead: Lead,
    *,
    owner_name: str | None = None,
    followers: list[dict] | None = None,
) -> dict:
    return {
        "id": lead.id,
        "name": lead.name,
        "company_name": lead.company_name,
        "contact_name": lead.contact_name,
        "mobile": lead.mobile,
        "email": lead.email,
        "source": lead.source,
        "source_detail": lead.source_detail,
        "country": lead.country,
        "region": lead.region,
        "status": lead.status,
        "status_label": STATUS_LABEL.get(lead.status, lead.status),
        "owner_id": lead.owner_id,
        "owner_name": owner_name,
        # 共同跟进人：企微里加过这个好友的同事。列表里展示「共同跟进 N 人」，
        # 避免非负责人打开时误以为这条线索不属于自己。
        "followers": followers or [],
        "converted_customer_id": lead.converted_customer_id,
        "converted_contact_id": lead.converted_contact_id,
        "converted_opportunity_id": lead.converted_opportunity_id,
        "external_userid": lead.external_userid,
        "suggested_company": lead.suggested_company,
        "invalid_reason": lead.invalid_reason,
        "remark": lead.remark,
        "last_followup_at": lead.last_followup_at,
        "created_at": lead.created_at,
        "updated_at": lead.updated_at,
    }


def build_lead_stmt(
    keyword: str | None = None,
    status: str | None = None,
    source: str | None = None,
    owner_id: int | None = None,
    region: str | None = None,
    unassigned: bool = False,
    include_deleted: bool = False,
    hide_closed: bool = False,
) -> Select:
    """线索列表/导出的公共查询条件。

    `include_deleted=True` 时带上回收站里的（导出用）。
    `hide_closed=True` 且未指定状态时隐藏已转客户、已归档线索，供线索中心默认首页使用。
    `email` 也参与关键字搜索：业务常拿邮箱来找人。
    """
    stmt = select(Lead)
    if not include_deleted:
        stmt = stmt.where(Lead.deleted_at.is_(None))
    if keyword:
        _kw = keyword.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{_kw}%"
        stmt = stmt.where(
            or_(
                Lead.name.ilike(like, escape="\\"),
                Lead.company_name.ilike(like, escape="\\"),
                Lead.contact_name.ilike(like, escape="\\"),
                Lead.mobile.ilike(like, escape="\\"),
                Lead.email.ilike(like, escape="\\"),
            )
        )
    if status:
        stmt = stmt.where(Lead.status == status)
    elif hide_closed:
        stmt = stmt.where(Lead.status.not_in(CLOSED_LEAD_STATUSES))
    if source:
        stmt = stmt.where(Lead.source == source)
    if region:
        stmt = stmt.where(Lead.region == region)
    # 兼容旧参数：owner_id 现在表示「跟进人里有这个人」，不再看 leads.owner_id
    if owner_id is not None:
        stmt = stmt.where(
            Lead.id.in_(
                select(LeadFollower.lead_id).where(
                    LeadFollower.user_id == owner_id,
                    LeadFollower.deleted_at.is_(None),
                )
            )
        )
    if unassigned:
        from app.modules.lead.followers import has_active_followers_clause

        stmt = stmt.where(~has_active_followers_clause())
    return stmt.order_by(Lead.id.desc())


async def apply_data_scope(
    stmt: Select, user: CurrentUser, session: AsyncSession
) -> Select:
    """按跟进人过滤：只看自己参与的线索。

    2026-12-05 起线索中心不再有负责人，可见性只认 `lead_followers`：
    - 管理员 / data_scope=all：全部可见；
    - 普通用户：跟进人名单里有自己才可见；
    - 一条跟进人都没有的线索：只有持有 `lead:assign` 的主管/管理员可见。
    """
    from app.modules.lead.followers import lead_scope_clause

    owner_ids = await scoped_owner_ids(session, user)
    clause = lead_scope_clause(owner_ids, include_unassigned=user.has("lead:assign"))
    return stmt if clause is None else stmt.where(clause)


async def get_lead_or_404(session: AsyncSession, lead_id: int) -> Lead:
    lead = await session.get(Lead, lead_id)
    if lead is None or lead.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "线索不存在", 404)
    return lead


async def assert_lead_visible(session: AsyncSession, user, lead: Lead) -> None:
    """校验线索在当前用户的数据范围内（不含取数）。

    口径与列表一致：看跟进人名单里有没有自己；没有跟进人的线索只有
    `lead:assign` 主管/管理员可见。
    """
    from app.core.errors import AppError, ErrorCode
    from app.modules.lead.followers import is_lead_visible_to

    owner_ids = await scoped_owner_ids(session, user)
    if await is_lead_visible_to(
        session, lead, owner_ids, include_unassigned=user.has("lead:assign")
    ):
        return
    raise AppError(ErrorCode.DATA_SCOPE_DENIED, "该线索不在你的数据范围内", 403)


async def get_visible_lead(session: AsyncSession, user, lead_id: int) -> Lead:
    """取线索并校验数据范围（只看跟进人，口径见 `apply_data_scope`）。"""
    lead = await get_lead_or_404(session, lead_id)
    await assert_lead_visible(session, user, lead)
    return lead


async def lock_lead(
    session: AsyncSession, user, lead_id: int, *, include_deleted: bool = False
) -> Lead:
    """取线索**行锁** + 校验可见性（转化等"先判状态、再写一堆东西"的场景第一步）。

    为什么必须先锁：转化是「先看这条线索转过没有 → 没有就建客户/联系人/商机 →
    最后把线索标成已转化」。不加锁的话，两个人同时点转化**都会读到"还没转化"**，
    然后各建一套 —— 幂等判断形同虚设，库里多出一个客户和一条线索指向它的记录。

    `populate_existing=True` 不能少：本项目 session 是 `expire_on_commit=False`，
    SQLAlchemy 默认**不用查询结果覆盖已加载对象**。调用方（路由层）若在同一个
    会话里先读过这条线索，少了它拿回来的就是内存里的旧值（`status` 还是转化前的），
    行锁等于白加。写法与 `claim_lead` 完全一致 —— 锁线索只有这一处出口。
    """
    stmt = select(Lead).where(Lead.id == lead_id)
    if not include_deleted:
        stmt = stmt.where(Lead.deleted_at.is_(None))
    row = (
        await session.execute(stmt.with_for_update().execution_options(populate_existing=True))
    ).scalars().first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "线索不存在", 404)
    await assert_lead_visible(session, user, row)
    return row


async def resolve_owner(
    session: AsyncSession, username: str | None, default_user_id: int
) -> int:
    """空登录名默认当前人；显式登录名必须存在且在岗，不能静默改归属。"""
    if not username or not username.strip():
        return default_user_id
    username = username.strip()
    row = (await session.execute(select(User).where(User.username == username))).scalar_one_or_none()
    if row is None:
        raise AppError(ErrorCode.PARAM_ERROR, f"负责人登录名「{username}」不存在", 422)
    if row.status != "active":
        raise AppError(ErrorCode.PARAM_ERROR, f"负责人登录名「{username}」已停用，不能接收线索", 422)
    return row.id


async def owner_names(session: AsyncSession, owner_ids: list[int]) -> dict[int, str]:
    ids = [oid for oid in owner_ids if oid]
    if not ids:
        return {}
    rows = (await session.execute(select(User.id, User.name).where(User.id.in_(ids)))).all()
    return {int(uid): name for uid, name in rows}


def record_assignment(
    session: AsyncSession,
    *,
    lead: Lead,
    to_user_id: int | None,
    operator_id: int,
    reason: str | None,
) -> None:
    session.add(
        LeadAssignment(
            lead_id=lead.id,
            from_user_id=lead.owner_id,
            to_user_id=to_user_id,
            reason=reason,
            operator_id=operator_id,
        )
    )


async def assign_lead(
    session: AsyncSession,
    lead: Lead,
    *,
    to_user_id: int | None,
    operator_id: int,
    reason: str | None,
) -> None:
    """把某人加入线索跟进人（2026-12-05 起不再设置负责人）。

    `to_user_id=None` 表示清空全部跟进人、退回线索池；单个人退出走
    `remove_follower`，不要用 None 误伤其他同事。
    """
    from app.modules.lead.followers import add_lead_followers, remove_all_lead_followers

    if to_user_id is None:
        await remove_all_lead_followers(session, lead.id)
        lead.owner_id = None
        if lead.status in ("pending", "assigned", "following"):
            lead.status = "pending"
        return

    target = await session.get(User, to_user_id)
    if target is None:
        raise AppError(ErrorCode.NOT_FOUND, f"接收人 id={to_user_id} 不存在", 404)
    if target.status != "active":
        raise AppError(
            ErrorCode.PARAM_ERROR, f"接收人「{target.name}」已停用，不能接收线索", 422
        )

    record_assignment(
        session, lead=lead, to_user_id=to_user_id, operator_id=operator_id, reason=reason
    )
    await add_lead_followers(
        session, lead.id, [to_user_id], source="manual_assign", created_by=operator_id
    )
    lead.owner_id = None
    if lead.status in ("pending", "assigned"):
        lead.status = "following"


async def remove_follower(
    session: AsyncSession, lead: Lead, user_id: int, *, operator_id: int
) -> bool:
    """把某人移出跟进人；移空了就回待分配。"""
    from app.modules.lead.followers import (
        has_active_followers,
        remove_lead_follower,
    )

    changed = await remove_lead_follower(session, lead.id, user_id)
    if changed and lead.status in ("pending", "assigned", "following"):
        lead.status = "following" if await has_active_followers(session, lead.id) else "pending"
    return changed


def mark_discarded(lead: Lead, *, reason: str) -> None:
    lead.status = "invalid"
    lead.invalid_reason = reason
    lead.deleted_at = datetime.now(UTC)


#: 可领取的线索状态。**只认 `pending`（待分配）**：
#: 线索没有独立的 pool_status，"没有负责人"就表示待分配（见 model 的说明）。
#: 但光看 `owner_id is None` 不够 —— 已转客户的线索（`converted`）与已归档的
#: （`invalid`）也可能因为没有负责人而"看起来可领"，实际上一领就把
#: "这条线索已经变成客户了"这个事实盖掉。
LEAD_CLAIMABLE_STATUS = "pending"


async def claim_lead(
    session: AsyncSession,
    user: CurrentUser,
    lead_id: int,
    *,
    reason: str = "参与跟进",
) -> tuple[Lead, bool]:
    """加入线索跟进人，返回 `(线索, 本次是否真的加入)`。

    不再有"被别人领走了"的冲突：一条线索可以多人跟进，领取/参与只是
    把自己加进名单。已转客户或已归档的线索仍然不能领取。
    """
    from app.modules.lead.followers import add_lead_followers, active_follower_ids

    row = (
        await session.execute(
            select(Lead)
            .where(Lead.id == lead_id, Lead.deleted_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "线索不存在", 404)

    await assert_lead_visible(session, user, row)

    if user.id in await active_follower_ids(session, row.id):
        return row, False

    if row.status in ("converted", "invalid"):
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"该线索当前是「{STATUS_LABEL.get(row.status, row.status)}」，不能领取",
        )

    await add_lead_followers(
        session, row.id, [user.id], source="claim", created_by=user.id
    )
    row.owner_id = None
    if row.status in ("pending", "assigned"):
        row.status = "following"
    return row, True
