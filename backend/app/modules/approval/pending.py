"""「待我审批」的**唯一**口径（工作台数字与审批中心列表共用）。

为什么单独一个模块：工作台卡片的数字曾经是「数据范围内所有 pending 审批」
（`analytics/service.py` 里一条裸 count，2026-10-14 只补了数据范围），
而审批中心列表是「逐条判定当前用户能不能批」。两个口径必然对不上——
财务在自己的工作台看到「待我审批 3」，点进审批中心却是空的，因为那 3 张
报价还停在主管节点，根本轮不到财务会签。

这里把列表那边的判定原样搬出来复用：调用方要么拿查询自己分页，
要么用 `count_pending_for_me` 取数字，两边不可能再漂移。
"""

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.data_scope import scoped_owner_ids
from app.core.deps import CurrentUser
from app.core.draft_visibility import draft_scope, private_draft
from app.modules.approval.access import approval_denial
from app.modules.approval import sample_ship as sample_ship_service
from app.modules.approval.model import ApprovalInstance
from app.modules.pricing import service as pricing_service
from app.modules.quote.model import Quote, QuoteVersion
from app.modules.sample.model import SampleRequest
from app.modules.sample import service as sample_service


async def visible_pending_stmt(
    session: AsyncSession, user: CurrentUser, *, business_type: str | None = None,
):
    """当前用户**看得见**的待审批查询；一类都看不见时返回 `(None, False)`。

    返回 `price_can_approve` 是因为它会查一次角色定价配置，逐条判定时要复用。
    """
    is_admin = "admin" in user.roles
    can_quote = is_admin or user.has("quote:view")
    can_sample = is_admin or user.has("sample:view") or user.has("sample:manage")
    if not (can_quote or can_sample):
        return None, False

    conditions = []
    price_can_approve = False
    if can_quote:
        visible_versions = select(QuoteVersion.id).join(
            Quote, Quote.id == QuoteVersion.quote_id
        ).where(Quote.deleted_at.is_(None))
        owner_ids = await scoped_owner_ids(session, user)
        visible_versions = visible_versions.where(
            draft_scope(Quote, user.id, Quote.owner_id.in_(owner_ids) if owner_ids is not None else None),
            or_(
                ~private_draft(QuoteVersion),
                func.coalesce(
                    QuoteVersion.created_by, Quote.created_by, Quote.owner_id,
                ) == user.id,
            ),
        )
        # 旧版本已作废，批了也没有意义，只列当前版本。
        visible_versions = visible_versions.where(Quote.current_version_id == QuoteVersion.id)
        conditions.append(and_(
            ApprovalInstance.business_type == "quote_version",
            ApprovalInstance.business_id.in_(visible_versions),
        ))
        _, price_can_approve = await pricing_service.resolve_min_margin(session, user.roles)
    if can_sample:
        visible_samples = select(SampleRequest.id).where(SampleRequest.deleted_at.is_(None))
        visible_samples = await sample_service.apply_data_scope(visible_samples, user, session)
        conditions.append(and_(
            ApprovalInstance.business_type == sample_ship_service.BUSINESS_TYPE,
            ApprovalInstance.business_id.in_(visible_samples),
        ))

    stmt = (
        select(ApprovalInstance)
        .where(or_(*conditions), ApprovalInstance.status == "pending")
        .order_by(ApprovalInstance.id.desc())
    )
    if business_type:
        stmt = stmt.where(ApprovalInstance.business_type == business_type)
    return stmt, price_can_approve


async def iter_pending_for_me(
    session: AsyncSession, user: CurrentUser, *, business_type: str | None = None,
):
    """逐条产出「当前用户可以批」的待审批实例。

    判定与审批中心列表完全一致：报价走 `approval_denial`（节点角色、
    会签权限、不能批自己提交的），寄样走 `sample_ship.can_approve`。
    """
    stmt, price_can_approve = await visible_pending_stmt(
        session, user, business_type=business_type
    )
    if stmt is None:
        return
    # 待审批集合本来就只有几十条量级（每条都要按节点规则判定），
    # 一次取回再过滤，比流式接口在不同 Session 实现上的兼容性更稳。
    rows = (await session.execute(stmt)).scalars().all()
    for instance in rows:
        if instance.business_type == sample_ship_service.BUSINESS_TYPE:
            allowed = sample_ship_service.can_approve(user, instance)
        else:
            allowed = approval_denial(
                user, instance, price_can_approve=price_can_approve
            ) is None
        if allowed:
            yield instance


async def count_pending_for_me(session: AsyncSession, user: CurrentUser) -> int:
    """「待我审批」的数量：与 `iter_pending_for_me` 同源，别再另写一条 count。"""
    total = 0
    async for _ in iter_pending_for_me(session, user):
        total += 1
    return total
