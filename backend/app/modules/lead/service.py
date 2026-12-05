"""线索业务逻辑。"""

from datetime import UTC, datetime

from sqlalchemy import Select, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.data_scope import scoped_owner_ids
from app.core.deps import CurrentUser
from app.core.errors import AppError, ErrorCode
from app.modules.lead.model import Lead, LeadAssignment
from app.modules.user.model import User

STATUS_LABEL = {
    "pending": "待分配",
    "assigned": "已分配",
    "following": "跟进中",
    "converted": "已转客户",
    "invalid": "无效",
}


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
) -> Select:
    """线索列表/导出的公共查询条件。

    `include_deleted=True` 时带上回收站里的（导出用）。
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
    if source:
        stmt = stmt.where(Lead.source == source)
    if region:
        stmt = stmt.where(Lead.region == region)
    if owner_id is not None:
        stmt = stmt.where(Lead.owner_id == owner_id)
    if unassigned:
        stmt = stmt.where(Lead.owner_id.is_(None))
    return stmt.order_by(Lead.id.desc())


async def apply_data_scope(
    stmt: Select, user: CurrentUser, session: AsyncSession
) -> Select:
    """线索池里的未分配线索大家都能看到，已分配的按数据范围过滤。

    `department_and_sub` 取本部门及所有下级部门，见 app/core/data_scope.py。

    2026-12-05：已分配线索不再只看负责人 —— 企微一个好友常被多位同事加过，
    只按 `owner_id` 过滤会让其余加过的人在列表里看不到。改按「负责人或
    跟进人（`lead_followers`）」判断，与详情接口同一口径。
    """
    from app.modules.lead.followers import lead_scope_clause

    owner_ids = await scoped_owner_ids(session, user)
    clause = lead_scope_clause(owner_ids)
    return stmt if clause is None else stmt.where(clause)


async def get_lead_or_404(session: AsyncSession, lead_id: int) -> Lead:
    lead = await session.get(Lead, lead_id)
    if lead is None or lead.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "线索不存在", 404)
    return lead


async def assert_lead_visible(session: AsyncSession, user, lead: Lead) -> None:
    """校验线索在当前用户的数据范围内（不含取数）。

    恢复回收站线索这类"已经有对象、只需校验"的场景用这个，
    避免为了校验再查一次库。口径与列表一致：无主线索放行；有主线索看
    负责人或跟进人是否落在数据范围内。
    """
    from app.core.errors import AppError, ErrorCode
    from app.modules.lead.followers import is_lead_visible_to

    owner_ids = await scoped_owner_ids(session, user)
    if await is_lead_visible_to(session, lead, owner_ids):
        return
    raise AppError(ErrorCode.DATA_SCOPE_DENIED, "该线索不在你的数据范围内", 403)


async def get_visible_lead(session: AsyncSession, user, lead_id: int) -> Lead:
    """取线索并校验数据范围。

    线索池里没有负责人的线索（owner_id 为空）对所有有权限的人可见 ——
    那正是"待分配"的意义；有负责人的则必须在范围内。
    """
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
    """分配线索。`to_user_id=None` 表示释放回线索池。

    这里必须校验目标用户存在且在职：此前不校验，传一个不存在的 id 也会照分，
    线索会挂到一个乌有人身上、分配历史里还留下这个无效 id，事后无法判断
    到底是"分给了离职的人"还是"传错了参数"。
    客户转移（`customer/service.py`）早有这道校验，线索这条链路一直漏着。
    """
    if to_user_id is not None:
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
    lead.owner_id = to_user_id
    if to_user_id is None:
        lead.status = "pending" if lead.status != "converted" else lead.status
    elif lead.status in ("pending", "assigned"):
        lead.status = "assigned"


def mark_discarded(lead: Lead, *, reason: str) -> None:
    lead.status = "invalid"
    lead.invalid_reason = reason
    lead.deleted_at = datetime.now(UTC)


#: 可领取的线索状态。**只认 `pending`（待分配）**：
#: 线索没有独立的 pool_status，"没有负责人"就表示待分配（见 model 的说明）。
#: 但光看 `owner_id is None` 不够 —— 已转客户的线索（`converted`）与已废弃的
#: （`invalid`）也可能因为没有负责人而"看起来可领"，实际上一领就把
#: "这条线索已经变成客户了"这个事实盖掉。
LEAD_CLAIMABLE_STATUS = "pending"


async def claim_lead(
    session: AsyncSession,
    user: CurrentUser,
    lead_id: int,
    *,
    reason: str = "线索池领取",
) -> tuple[Lead, bool]:
    """领取线索池里的线索，返回 `(线索, 本次是否真的领取了)`。

    两条领取路径（线索中心与公海页面）都走这里。加锁与幂等的理由同
    `customer/service.claim_customer`：并发领取不能两个人都成功，
    重试也不能在分配历史里留下两条。
    """
    row = (
        await session.execute(
            select(Lead)
            .where(Lead.id == lead_id, Lead.deleted_at.is_(None))
            .with_for_update()
            # 本项目 session 是 expire_on_commit=False：不加这个，同一请求里
            # 先读过的旧对象会顶掉库里那一行，锁就白加了
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "线索不存在", 404)

    # 线索池里没有负责人的线索对所有人可见（allow_unowned），有负责人的要在范围内
    await assert_lead_visible(session, user, row)

    if row.owner_id is not None and row.owner_id == user.id:
        return row, False  # 已经是自己的：幂等返回
    if row.owner_id is not None:
        owner = await session.get(User, row.owner_id)
        who = owner.name if owner else f"id={row.owner_id}"
        raise AppError(
            ErrorCode.VERSION_CONFLICT,
            f"该线索刚被「{who}」领取，你不能再领了；请刷新后另选",
            409,
        )
    if row.status != LEAD_CLAIMABLE_STATUS:
        # 已转客户 / 已废弃的线索即使没有负责人也不许领
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"该线索当前是「{STATUS_LABEL.get(row.status, row.status)}」，不能领取",
        )

    await assign_lead(session, row, to_user_id=user.id, operator_id=user.id, reason=reason)
    return row, True
