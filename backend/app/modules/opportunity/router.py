from app.core.retired_opportunity import readonly_legacy_opportunity
"""商机中心接口（对齐 03-API §11 / §12 / §13）。"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import idempotency
from app.core.audit import write_audit
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok, page_data, paginate
from app.modules.opportunity import service as svc
from app.modules.opportunity.model import (
    LossReason,
    Opportunity,
    OpportunityItem,
    OpportunityStage,
    OpportunityStageHistory,
)
from app.modules.opportunity.schema import (
    OpportunityCreate,
    OpportunityItemCreate,
    OpportunityItemUpdate,
    OpportunityItemsBatch,
    OpportunityUpdate,
    OpportunityConfirmWin,
    OpportunityWin,
    StageReorder,
)

router = APIRouter(tags=["Opportunity"], dependencies=[Depends(readonly_legacy_opportunity)])


# ---------------------------------------------------------------- 元数据

# --------------------------------------------- 03-API §13 阶段与失单原因维护
#
# 这两组都是"受控词表"：阶段决定流水线与漏斗口径，失单原因决定失单分析口径。
# 所以删除时都要挡两件事：
#   1. 还在被商机使用的不能删（否则历史商机会指向一个不存在的阶段/原因）；
#   2. 成交/失单这两个特殊阶段不能删（状态机依赖它们，见 change_stage/win/lose）。


@router.post("/opportunity-stages/reorder")
async def reorder_stages(
    payload: StageReorder,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    """按给定顺序重排阶段。

    只调整传入的这几个的先后，未传入的保持原相对顺序排在后面 ——
    界面拖动个别阶段时不用把整条流水线传上来。
    """
    if not payload.stage_ids:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "stage_ids 不能为空", 422)
    unique_ids = list(dict.fromkeys(payload.stage_ids))

    all_stages = (
        await session.execute(
            select(OpportunityStage).order_by(OpportunityStage.sequence.asc())
        )
    ).scalars().all()
    by_id = {row.id: row for row in all_stages}
    unknown = [sid for sid in unique_ids if sid not in by_id]
    if unknown:
        raise AppError(ErrorCode.NOT_FOUND, f"阶段不存在：{unknown}", 404)

    ordered = [by_id[sid] for sid in unique_ids] + [
        row for row in all_stages if row.id not in set(unique_ids)
    ]
    before = {row.id: row.sequence for row in all_stages}
    for index, row in enumerate(ordered, start=1):
        row.sequence = index
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="reorder",
        business_type="opportunity_stage",
        business_id=None,
        before=before,
        after={row.id: row.sequence for row in ordered},
        ip=client_ip(request),
    )
    await session.commit()
    return ok([svc.serialize_stage(row) for row in ordered], "顺序已保存")


# ---------------------------------------------------------------- 商机

@router.get("/opportunities")
async def list_opportunities(
    keyword: str | None = None,
    stage_id: int | None = None,
    status: str | None = None,
    owner_id: int | None = None,
    customer_id: int | None = None,
    search_customer_name: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("opportunity:view")),
    session: AsyncSession = Depends(get_db),
):
    stmt = await svc.apply_data_scope(
        svc.build_opportunity_stmt(
            keyword=keyword,
            stage_id=stage_id,
            status=status,
            owner_id=owner_id,
            customer_id=customer_id,
            search_customer_name=search_customer_name,
        ),
        user,
        session,
    )
    rows, total = await paginate(session, stmt, page, page_size)
    customers, owners, counts = await svc.enrichment(session, rows)
    stages = await svc.stage_map(session)
    items = [
        svc.serialize_opportunity(
            opportunity,
            stage=stages.get(opportunity.stage_id),
            customer_name=customers.get(opportunity.customer_id),
            owner_name=owners.get(opportunity.owner_id) if opportunity.owner_id else None,
            item_count=counts.get(opportunity.id, 0),
        )
        for opportunity in rows
    ]
    return ok(page_data(items, total, page, page_size))


@router.post("/opportunities")
async def create_opportunity(
    payload: OpportunityCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("opportunity:manage")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.customer import service as customer_service
    customer = await customer_service.get_visible_customer(session, user, payload.customer_id)
    # 2026-12-03 A 口径：非管理员不能靠"新建时选阶段"绕过人工闸门。
    # 新商机一律从起点阶段（通常是「新需求」）开始，后面由系统事实推进。
    if payload.stage_id is not None and "admin" not in user.roles:
        first_stage = await svc.get_first_stage(session)
        if payload.stage_id != first_stage.id:
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                f"新商机只能从「{first_stage.name}」开始，其余阶段由系统自动推进",
                422,
            )
    data = payload.model_dump(exclude={"request_key"})
    request_key = idempotency.request_key_from(request, payload.request_key)
    reservation = None
    if request_key:
        reservation = await idempotency.reserve(
            session, user_id=user.id, action="opportunity:create", request_key=request_key,
            payload=data, result_type="opportunity",
        )
        if reservation.should_replay:
            await svc.get_visible_opportunity(session, user, reservation.replay_id)
            return ok(reservation.replay_payload, "已找回此前创建的商机")

    await svc.validate_contact(session, customer_id=customer.id, contact_id=payload.primary_contact_id)
    stage = await svc.get_initial_stage(session, data.pop("stage_id"))
    # 默认负责人 = 创建人（谁做谁负责）；显式指定他人时按现有口径校验存在且在岗。
    owner_id = data.pop("owner_id", None) or user.id
    # 负责人只校验"存在且在职"（第十二批 12.8 已拍板）：有 opportunity:manage 的人
    # 可以把商机交给**任意在职同事**，不受接收人的部门/数据范围限制 —— 与"复制商机"
    # 「改派商机」用同一把尺子（那两处一直是 `assert_owner_active`）。从前这里按数据
    # 范围判定，同一个动作三个入口三个答案：新建挂管理员 403、复制/改派却 200。
    # 注意两件事照旧：① **客户可见性**仍要过（上面 `get_visible_customer`）——
    # 允许跨部门分配，不等于能对看不见的客户建商机；② **继承来的负责人**（客户的
    # 负责人）也要过同一关，免得"指定时查了、继承时把新业务交给已停用的人"。
    owner = await svc.assert_owner_active(session, owner_id)
    opportunity = Opportunity(
        **data,
        stage_id=stage.id,
        owner_id=owner_id,
        status="open",
        created_by=user.id,
    )
    session.add(opportunity)
    await session.flush()
    session.add(
        OpportunityStageHistory(
            opportunity_id=opportunity.id,
            from_stage_id=None,
            to_stage_id=stage.id,
            operator_id=user.id,
            remark="创建商机",
            entered_at=datetime.now(UTC),
        )
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="opportunity",
        business_id=opportunity.id,
        after=svc.serialize_opportunity(opportunity, stage=stage),
        ip=client_ip(request),
    )
    body = svc.serialize_opportunity(
        opportunity, stage=stage, customer_name=customer.name, owner_name=owner.name if owner else None
    )
    if reservation is not None:
        await idempotency.complete(session, reservation, result_payload=body, result_id=opportunity.id)
    await session.commit()
    return ok(body, "商机已创建")


@router.get("/opportunities/{opportunity_id}")
async def get_opportunity(
    opportunity_id: int,
    user: CurrentUser = Depends(require_permission("opportunity:view")),
    session: AsyncSession = Depends(get_db),
):
    opportunity = await svc.get_visible_opportunity(session, user, opportunity_id)
    customers, owners, counts = await svc.enrichment(session, [opportunity])
    stages = await svc.stage_map(session)
    loss_reason_name = None
    if opportunity.loss_reason_id:
        reason = await session.get(LossReason, opportunity.loss_reason_id)
        loss_reason_name = reason.name if reason else None
    return ok(
        svc.serialize_opportunity(
            opportunity,
            stage=stages.get(opportunity.stage_id),
            customer_name=customers.get(opportunity.customer_id),
            owner_name=owners.get(opportunity.owner_id) if opportunity.owner_id else None,
            item_count=counts.get(opportunity.id, 0),
            loss_reason_name=loss_reason_name,
        )
    )


@router.patch("/opportunities/{opportunity_id}")
async def update_opportunity(
    opportunity_id: int,
    payload: OpportunityUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("opportunity:manage")),
    session: AsyncSession = Depends(get_db),
):
    opportunity = await svc.get_visible_opportunity(session, user, opportunity_id)
    if "primary_contact_id" in payload.model_fields_set:
        await svc.validate_contact(session, customer_id=opportunity.customer_id,
                                   contact_id=payload.primary_contact_id)
    before = svc.serialize_opportunity(opportunity)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(opportunity, field, value)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="opportunity",
        business_id=opportunity.id,
        before=before,
        after=svc.serialize_opportunity(opportunity),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_opportunity(opportunity), "已保存")


@router.post("/opportunities/{opportunity_id}/win")
async def win_opportunity(
    opportunity_id: int,
    payload: OpportunityWin,
    request: Request,
    user: CurrentUser = Depends(require_permission("opportunity:manage")),
    session: AsyncSession = Depends(get_db),
):
    """标记成交（**旧兼容入口**）。

    第十二批 12.2：这个口子从前"不传报价版本也能成交""失单之后还能改成成交"。
    现在它**不再有自己的规则** —— 内部与 `/confirm-win` 走同一套业务服务
    （报价归属与当前版本、已发送/已接受、审批、有效期、客户确认、建单权限、转订单）。
    """
    return await _confirm_win_core(
        opportunity_id=opportunity_id,
        win_quote_version_id=payload.win_quote_version_id,
        delivery_date=None,
        remark=payload.remark,
        receivable_plan=getattr(payload, "receivable_plan", None),
        action="win",
        request=request,
        user=user,
        session=session,
    )


async def _confirm_win_core(
    *,
    opportunity_id: int,
    win_quote_version_id: int | None,
    delivery_date,
    remark: str | None,
    action: str,
    #: 收款计划（2026-10-13）：不传 = 一条「全款」。详见 OrderFromQuote。
    receivable_plan=None,
    request: Request,
    user: CurrentUser,
    session: AsyncSession,
):
    """确认成交并生成订单 —— **两个成交入口的唯一实现**（第十二批 12.2）。

    `/confirm-win`（正式）与 `/win`（旧兼容）都调这里。旧口子从前"不传报价版本
    也能成交""失单后还能改成成交"，现在统一按同一口径：报价归属与当前版本、
    已发送/已接受、审批、有效期、客户确认、建单权限、转订单。

    一个动作完成：校验成交版本 → 商机标记成交 → 版本转订单。
    幂等：商机已成交不重复改；版本已转过单直接返回已有订单（重试安全）。
    """
    from app.modules.order import service as order_svc
    from app.modules.order.model import SalesOrder
    from app.modules.quote.model import Quote, QuoteVersion
    from app.modules.quote import service as quote_svc, lifecycle as quote_lifecycle

    if not user.has("order:manage"):
        raise AppError(ErrorCode.FORBIDDEN, "确认成交并建单需要订单管理权限", 403)

    opportunity = await svc.get_visible_opportunity(session, user, opportunity_id)
    opportunity = (await session.execute(select(Opportunity).where(Opportunity.id == opportunity.id)
                   .with_for_update().execution_options(populate_existing=True))).scalar_one()
    await svc.get_visible_opportunity(session, user, opportunity_id)
    # 已失单的商机不能借任何一个成交入口"越过状态"（第十二批 12.2）：
    # 失单要有明确的重新激活流程；否则失单原因与"已成交"会同时挂在这一行上。
    if opportunity.status == "loss":
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "该商机已失单，不能直接成交；请先「重新激活」再走成交",
            422,
        )

    # ---- 1. 定位成交版本：显式指定优先，否则取该商机下已发送/已接受的最新报价 ----
    if win_quote_version_id:
        version = await session.get(QuoteVersion, win_quote_version_id)
        if version is None:
            raise AppError(ErrorCode.NOT_FOUND, "报价版本不存在", 404)
    else:
        version = (
            await session.execute(
                select(QuoteVersion)
                .join(Quote, Quote.id == QuoteVersion.quote_id)
                .where(
                    Quote.opportunity_id == opportunity.id,
                    Quote.deleted_at.is_(None),
                    Quote.status.in_(["accepted", "sent"]),
                    QuoteVersion.id == Quote.current_version_id,
                    QuoteVersion.sent_at.is_not(None),
                )
                .order_by(QuoteVersion.id.desc())
                .limit(1)
            )
        ).scalars().first()
        if version is None:
            raise AppError(
                ErrorCode.REQUIRED_FIELD_MISSING,
                "该商机下没有已发送/已接受的报价版本，无法确认成交",
            )

    version = await quote_svc.get_visible_version(session, user, version.id, for_update=True)
    quote = await quote_svc.get_visible_quote(session, user, version.quote_id)

    # ---- 2. 校验（方案 §5：成交报价属于该客户和商机，审批及有效性符合规则）----
    if quote.opportunity_id != opportunity.id or quote.customer_id != opportunity.customer_id:
        raise AppError(ErrorCode.PARAM_ERROR, "该报价版本不属于此商机/客户")
    quote_lifecycle.ensure_current_version(quote, version)
    if opportunity.status == "win" and opportunity.win_quote_version_id != version.id:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该商机已成交，不能通过重复确认改换成交版本", 422)
    if quote.status not in ("accepted", "sent"):
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"报价当前状态「{quote.status}」不可成交（需已发送或客户已接受）",
        )
    if version.approval_status != "approved":
        raise AppError(ErrorCode.APPROVAL_PENDING, "该报价版本未通过审批，不能成交", 422)
    # 有效期一律走 `quote_is_expired()`（内部取**业务日期/北京时间**）——
    # 与上面旧的「标记成交」入口共用一个判据，杜绝两处各写一段日期逻辑又慢慢漂开。
    if quote_svc.quote_is_expired(quote.valid_until):
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"报价已过有效期（{quote.valid_until}），请先刷新版本再成交",
        )

    # ---- 3. 客户确认：已发送未接受的，此动作即视为客户接受 ----
    # 注意：quotes 表没有 accepted_at 列（该列在 quote_versions 上），
    # 赋值给不存在的 ORM 属性会被 SQLAlchemy 静默丢弃
    quote_already_accepted = version.accepted_at is not None
    await quote_lifecycle.accept_version(session, quote=quote, version=version,
                                         operator_id=user.id, ip=client_ip(request))

    # ---- 4. 商机标记成交（幂等：已成交不重复改阶段）----
    already_won = opportunity.status == "win"
    if not already_won:
        stage = await svc.get_won_stage(session)
        if stage is None:
            raise AppError(ErrorCode.SYSTEM_ERROR, "未配置成交阶段", 500)
        await svc.change_stage(
            session, opportunity, to_stage=stage, operator_id=user.id,
            remark="确认成交", allow_terminal=True,
        )
        opportunity.status = "win"
        opportunity.win_quote_version_id = version.id
        await session.flush()

    # ---- 5. 转订单（版本级幂等：重试返回已有订单）----
    already_ordered = False
    try:
        order = await order_svc.create_order_from_quote(
            session,
            version=version,
            user_id=user.id,
            user=user,
            delivery_date=delivery_date,
            remark=remark,
            receivable_plan=receivable_plan,
        )
    except AppError as exc:
        if exc.code != ErrorCode.DUPLICATE_CONVERT:
            raise
        already_ordered = True
        order = (
            await session.execute(
                select(SalesOrder).where(SalesOrder.quote_version_id == version.id, SalesOrder.status != "cancelled")
            )
        ).scalars().first()
        if order is None:
            raise

    await write_audit(
        session,
        operator_id=user.id,
        action=action,
        business_type="opportunity",
        business_id=opportunity.id,
        after={
            "quote_version_id": version.id,
            "order_id": order.id,
            "already_won": already_won,
            "already_ordered": already_ordered,
        },
        ip=client_ip(request),
    )
    await session.commit()
    # 转单时 service 里写了自动跟进留痕 + 主管通知（followup 事件），这里统一投递
    from app.modules.notification import service as notification_service

    await notification_service.dispatch_after_commit(session)
    return ok(
        {
            "opportunity_id": opportunity.id,
            "quote_id": quote.id,
            "win_quote_version_id": version.id,
            "order_id": order.id,
            "order_no": order.order_no,
            "already_won": already_won,
            "already_accepted": quote_already_accepted,
            "already_ordered": already_ordered,
        },
        "已确认成交并生成订单" if not (already_won and already_ordered) else "该版本此前已成交建单，返回既有订单",
    )


@router.post("/opportunities/{opportunity_id}/confirm-win")
async def confirm_win_and_create_order(
    opportunity_id: int,
    payload: OpportunityConfirmWin,
    request: Request,
    user: CurrentUser = Depends(require_permission("opportunity:manage")),
    session: AsyncSession = Depends(get_db),
):
    """确认成交并生成订单（方案 §5 / A13）。

    实现见 `_confirm_win_core` —— 自第十二批 12.2 起与旧入口 `/win` 共用同一套。
    """
    return await _confirm_win_core(
        opportunity_id=opportunity_id,
        win_quote_version_id=payload.win_quote_version_id,
        delivery_date=payload.delivery_date,
        receivable_plan=getattr(payload, "receivable_plan", None),
        remark=payload.remark,
        action="confirm_win",
        request=request,
        user=user,
        session=session,
    )


@router.post("/opportunities/{opportunity_id}/reopen")
async def reopen_opportunity(
    opportunity_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("opportunity:manage")),
    session: AsyncSession = Depends(get_db),
):
    opportunity = await svc.get_visible_opportunity(session, user, opportunity_id, for_update=True)
    if opportunity.status != "loss":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "只有失单的商机可以重新激活")
    stage = await svc.get_first_stage(session)
    before_stage_id, before_loss_reason = opportunity.stage_id, opportunity.loss_reason_id
    opportunity.status = "open"
    opportunity.loss_reason_id = None
    opportunity.reopen_at = None
    await svc.change_stage(
        session, opportunity, to_stage=stage, operator_id=user.id, remark="失单后重新激活"
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="reopen",
        business_type="opportunity",
        business_id=opportunity.id,
        before={"status": "loss", "stage_id": before_stage_id, "loss_reason_id": before_loss_reason},
        after={"status": "open", "stage": stage.name},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_opportunity(opportunity, stage=stage), "商机已重新激活")


@router.delete("/opportunities/{opportunity_id}")
async def delete_opportunity(
    opportunity_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("opportunity:manage")),
    session: AsyncSession = Depends(get_db),
):
    opportunity = await svc.get_visible_opportunity(session, user, opportunity_id, for_update=True)
    # B20-02（用户已确认阻断）：名下还有未取消订单 / 有效报价时不许删，避免下游引用悬空
    from app.modules.order.model import SalesOrder
    from app.modules.quote.model import Quote
    active_orders = await session.scalar(select(func.count(SalesOrder.id)).where(
        SalesOrder.opportunity_id == opportunity.id, SalesOrder.status != "cancelled"))
    active_quotes = await session.scalar(select(func.count(Quote.id)).where(
        Quote.opportunity_id == opportunity.id, Quote.deleted_at.is_(None),
        Quote.status.not_in(("expired", "declined"))))
    if active_orders or active_quotes:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "该商机名下还有未取消的订单或有效报价，请先处理下游单据后再删除",
            409,
        )
    before = svc.serialize_opportunity(opportunity)
    opportunity.deleted_at = datetime.now(UTC)
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="opportunity",
        business_id=opportunity.id,
        before=before,
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "商机已删除")


# ---------------------------------------------------------------- 需求明细

@router.get("/opportunities/{opportunity_id}/items")
async def list_items(
    opportunity_id: int,
    user: CurrentUser = Depends(require_permission("opportunity:view")),
    session: AsyncSession = Depends(get_db),
):
    await svc.get_visible_opportunity(session, user, opportunity_id)
    return ok(await svc.list_items(session, opportunity_id))


@router.post("/opportunities/{opportunity_id}/items")
async def create_item(
    opportunity_id: int,
    payload: OpportunityItemCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("opportunity:manage")),
    session: AsyncSession = Depends(get_db),
):
    await svc.get_visible_opportunity(session, user, opportunity_id)
    from app.modules.product.service import ensure_skus_for_new_business

    data = payload.model_dump(exclude={"request_key"})
    request_key = idempotency.request_key_from(request, payload.request_key)
    reservation = None
    if request_key:
        reservation = await idempotency.reserve(
            session, user_id=user.id, action="opportunity:item:create", request_key=request_key,
            payload={**data, "opportunity_id": opportunity_id}, result_type="opportunity_item",
        )
        if reservation.should_replay:
            item = await svc.get_visible_item(session, user, reservation.replay_id)
            if item.opportunity_id != opportunity_id:
                raise AppError(ErrorCode.VERSION_CONFLICT, "原需求明细不属于当前商机，请重新核对", 409)
            return ok(reservation.replay_payload, "已找回此前添加的需求明细")

    await ensure_skus_for_new_business(session, [payload.sku_id])
    item = OpportunityItem(**data, opportunity_id=opportunity_id)
    session.add(item)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="create_item",
        business_type="opportunity",
        business_id=opportunity_id,
        after=svc.serialize_item(item),
        ip=client_ip(request),
    )
    # 阶段自动推进（2026-12-03 A 口径）：有了需求明细，商机才算"需求已确认"。
    await svc.advance_by_fact(
        session, opportunity_id=opportunity_id, code="need_confirm",
        operator_id=user.id, remark="录入需求明细，自动推进", ip=client_ip(request),
    )
    body = svc.serialize_item(item)
    if reservation is not None:
        await idempotency.complete(session, reservation, result_payload=body, result_id=item.id)
    await session.commit()
    return ok(body, "需求明细已添加")


@router.patch("/opportunity-items/{item_id}")
async def update_item(
    item_id: int,
    payload: OpportunityItemUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("opportunity:manage")),
    session: AsyncSession = Depends(get_db),
):
    item = await svc.get_visible_item(session, user, item_id)
    before = svc.serialize_item(item)
    changes = {
        field: value for field, value in payload.model_dump(exclude_unset=True).items()
        if getattr(item, field) != value
    }
    if not changes:
        return ok(before, "已保存")
    # get_visible_item 已锁住需求行，与报价写入的来源校验串行。
    if await svc.quoted_item_ids(session, [item.id]):
        item.archived_at = datetime.now(UTC)
        item = OpportunityItem(
            opportunity_id=item.opportunity_id,
            sku_id=item.sku_id,
            **{field: getattr(item, field) for field in (
                "quantity", "target_price", "currency", "specification", "color",
                "package_requirement", "delivery_date", "destination", "remark",
            )},
        )
        session.add(item)
    for field, value in changes.items():
        setattr(item, field, value)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update_item",
        business_type="opportunity",
        business_id=item.opportunity_id,
        before=before,
        after=svc.serialize_item(item),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_item(item), "已保存")


@router.delete("/opportunity-items/{item_id}")
async def delete_item(
    item_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("opportunity:manage")),
    session: AsyncSession = Depends(get_db),
):
    item = await svc.get_visible_item(session, user, item_id)
    before = svc.serialize_item(item)
    await svc.remove_items(session, [item])
    await write_audit(
        session,
        operator_id=user.id,
        action="delete_item",
        business_type="opportunity",
        business_id=item.opportunity_id,
        before=before,
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "需求明细已删除")


# ------------------------------------------------- 03-API §12 新增的四个接口


@router.post("/opportunities/{opportunity_id}/items/batch")
async def replace_items_batch(
    opportunity_id: int,
    payload: OpportunityItemsBatch,
    request: Request,
    user: CurrentUser = Depends(require_permission("opportunity:manage")),
    session: AsyncSession = Depends(get_db),
):
    """整批替换需求明细（界面上「保存整版」用）。

    先清空再写入，保证不出现半新半旧的明细。
    """
    await svc.get_visible_opportunity(session, user, opportunity_id, for_update=True)
    created = await svc.replace_items(
        session,
        opportunity_id=opportunity_id,
        items=[item.model_dump(exclude={"request_key"}) for item in payload.items],
    )
    if created:
        await svc.advance_by_fact(
            session, opportunity_id=opportunity_id, code="need_confirm",
            operator_id=user.id, remark="整版保存需求明细，自动推进", ip=client_ip(request),
        )
    await write_audit(
        session,
        operator_id=user.id,
        action="replace_items",
        business_type="opportunity",
        business_id=opportunity_id,
        after={"count": len(created)},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        {"count": len(created), "items": [svc.serialize_item(row) for row in created]},
        f"已保存 {len(created)} 条需求明细",
    )


# ------------------------------------------------- 03-API §11 新增的两个接口
