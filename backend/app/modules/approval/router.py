"""审批中心接口（对齐 03-API §23）。"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import and_, or_, select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core.data_scope import scoped_owner_ids
from app.core.draft_visibility import draft_scope, private_draft
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, get_current_user, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.response import ok, page_data, paginate
from app.modules.approval.model import ApprovalDefinition, ApprovalInstance, ApprovalRecord
from app.modules.approval.access import approval_denial, FINANCE_APPROVE_PERMISSION
from app.modules.approval.pending import iter_pending_for_me
from app.modules.approval.rules_engine import strip_approval_summary
from app.modules.approval import sample_ship as sample_ship_service
from app.modules.approval.schema import (
    ApprovalDefinitionCreate,
    ApprovalDefinitionUpdate,
    ApprovalTransfer,
    ApprovalWithdraw,
)
from app.modules.customer.model import Customer
from app.modules.pricing import service as pricing_service
from app.modules.quote.model import Quote, QuoteVersion
from app.modules.quote import service as quote_service
from app.modules.sample.model import SampleRequest
from app.modules.sample import service as sample_service
from app.modules.notification import service as notification_service
from app.modules.user.model import User
from app.modules.user import service as user_service

router = APIRouter(tags=["Approval"])

STATUS_LABEL = {
    "pending": "待审批",
    "approved": "已通过",
    "rejected": "已拒绝",
    "withdrawn": "已撤回",
}


async def _context(session: AsyncSession, instances: list[ApprovalInstance]) -> dict:
    version_ids = [i.business_id for i in instances if i.business_type == "quote_version"]
    versions = {
        v.id: v
        for v in (
            await session.execute(select(QuoteVersion).where(QuoteVersion.id.in_(version_ids)))
        ).scalars().all()
    } if version_ids else {}
    quote_ids = {v.quote_id for v in versions.values()}
    quotes = {
        q.id: q
        for q in (
            await session.execute(select(Quote).where(Quote.id.in_(quote_ids)))
        ).scalars().all()
    } if quote_ids else {}
    customer_ids = {q.customer_id for q in quotes.values()}
    customers = {
        int(cid): name
        for cid, name in (
            await session.execute(select(Customer.id, Customer.name).where(Customer.id.in_(customer_ids)))
        ).all()
    } if customer_ids else {}
    sample_ids = [
        i.business_id for i in instances if i.business_type == sample_ship_service.BUSINESS_TYPE
    ]
    samples = {
        s.id: s
        for s in (
            await session.execute(select(SampleRequest).where(SampleRequest.id.in_(sample_ids)))
        ).scalars().all()
    } if sample_ids else {}
    customer_ids |= {s.customer_id for s in samples.values() if s.customer_id}
    if customer_ids - set(customers):
        customers = {
            int(cid): name
            for cid, name in (
                await session.execute(select(Customer.id, Customer.name).where(Customer.id.in_(customer_ids)))
            ).all()
        }
    user_ids = {i.applicant_id for i in instances if i.applicant_id} | {
        s.owner_id for s in samples.values() if s.owner_id
    }
    users = {
        int(uid): name
        for uid, name in (
            await session.execute(select(User.id, User.name).where(User.id.in_(user_ids)))
        ).all()
    } if user_ids else {}
    return {
        "versions": versions,
        "quotes": quotes,
        "customers": customers,
        "users": users,
        "samples": samples,
    }


def _serialize(instance: ApprovalInstance, ctx: dict, *, can_approve: bool = False, can_see_cost: bool = False) -> dict:
    if instance.business_type == sample_ship_service.BUSINESS_TYPE:
        sample = ctx["samples"].get(instance.business_id)
        summary = instance.summary or {}
        return {
            "id": instance.id,
            "business_type": instance.business_type,
            "business_type_label": sample_ship_service.BUSINESS_TYPE_LABEL[instance.business_type],
            "business_id": instance.business_id,
            "status": instance.status,
            "status_label": STATUS_LABEL.get(instance.status, instance.status),
            "can_approve": bool(can_approve and instance.status == "pending" and sample is not None),
            "current_node": instance.current_node,
            "applicant_id": instance.applicant_id,
            "applicant_name": ctx["users"].get(instance.applicant_id) if instance.applicant_id else None,
            "summary": summary,
            "created_at": instance.created_at,
            "finished_at": instance.finished_at,
            "sample_id": instance.business_id,
            "sample_no": f"打样单编号 {instance.business_id}",
            "customer_name": ctx["customers"].get(sample.customer_id) if sample else None,
            "owner_name": ctx["users"].get(sample.owner_id) if sample else None,
            "recipient": summary.get("recipient"),
            "payer": summary.get("payer"),
            "payer_label": sample_ship_service.PAYER_LABEL.get(summary.get("payer")),
            "carrier": summary.get("carrier"),
            "shipping_fee": summary.get("shipping_fee"),
            "note": summary.get("note"),
            "decided_at": summary.get("decided_at"),
            "comment": summary.get("comment"),
        }
    version = ctx["versions"].get(instance.business_id)
    quote = ctx["quotes"].get(version.quote_id) if version else None
    return {
        "id": instance.id,
        "business_type": instance.business_type,
        "business_type_label": sample_ship_service.BUSINESS_TYPE_LABEL.get(
            instance.business_type, instance.business_type
        ),
        "business_id": instance.business_id,
        "status": instance.status,
        "status_label": ("已被新版取代" if (instance.summary or {}).get("closed_reason") == "superseded"
                         else STATUS_LABEL.get(instance.status, instance.status)),
        "can_approve": bool(can_approve and quote and version and quote.current_version_id == version.id),
        "current_node": instance.current_node,
        "applicant_id": instance.applicant_id,
        "applicant_name": ctx["users"].get(instance.applicant_id) if instance.applicant_id else None,
        "summary": strip_approval_summary(instance.summary, can_see_cost=can_see_cost),
        "created_at": instance.created_at,
        "finished_at": instance.finished_at,
        "quote_id": quote.id if quote else None,
        "quote_no": quote.quote_no if quote else None,
        "version_id": version.id if version else None,
        "version_no": version.version_no if version else None,
        "total_amount": version.total_amount if version else None,
        "customer_name": ctx["customers"].get(quote.customer_id) if quote else None,
    }


async def _ensure_approval_visible(
    session: AsyncSession, user: CurrentUser, instance: ApprovalInstance
) -> None:
    if instance.business_type == sample_ship_service.BUSINESS_TYPE:
        if not (
            "admin" in user.roles
            or any(role in sample_ship_service.SHIP_APPROVER_ROLES for role in user.roles)
            or user.has("sample:view")
            or user.has("sample:manage")
        ):
            raise AppError(ErrorCode.FORBIDDEN, "没有查看样品审批的权限", 403)
        await sample_service.get_visible_or_404(session, user, instance.business_id)
        return
    if instance.business_type != "quote_version":
        raise AppError(ErrorCode.NOT_FOUND, "审批关联的单据不存在", 404)
    await quote_service.get_visible_version(session, user, instance.business_id)


@router.get("/approvals")
async def list_approvals(
    status: str | None = "pending",
    mine: bool = False,
    pending_for_me: bool = False,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
    business_type: str | None = None,
):
    """审批中心列表（多类型）：报价审批 + 寄样审批。

    类型之间各自校验可见性：报价看报价数据范围，寄样看样品数据范围；
    没有其中一类权限的用户，只在列表里看到自己有权限的那类。
    """
    is_admin = "admin" in user.roles
    can_quote = is_admin or user.has("quote:view")
    can_sample = is_admin or user.has("sample:view") or user.has("sample:manage")
    if not (can_quote or can_sample):
        raise AppError(ErrorCode.FORBIDDEN, "没有查看审批的权限", 403)

    conditions = []
    price_can_approve = False
    if can_quote:
        visible_versions = select(QuoteVersion.id).join(Quote, Quote.id == QuoteVersion.quote_id).where(
            Quote.deleted_at.is_(None)
        )
        owner_ids = await scoped_owner_ids(session, user)
        visible_versions = visible_versions.where(
            draft_scope(Quote, user.id, Quote.owner_id.in_(owner_ids) if owner_ids is not None else None),
            or_(~private_draft(QuoteVersion), func.coalesce(
                QuoteVersion.created_by, Quote.created_by, Quote.owner_id,
            ) == user.id),
        )
        if pending_for_me:
            # 待我审批只列当前版本：旧版本已作废，批了也没有意义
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

    stmt = select(ApprovalInstance).where(or_(*conditions))
    if business_type:
        if business_type not in ("quote_version", sample_ship_service.BUSINESS_TYPE):
            raise AppError(ErrorCode.PARAM_ERROR, "未知的审批类型", 422)
        stmt = stmt.where(ApprovalInstance.business_type == business_type)
    if status:
        stmt = stmt.where(ApprovalInstance.status == status)
    if mine:
        stmt = stmt.where(ApprovalInstance.applicant_id == user.id)
    stmt = stmt.order_by(ApprovalInstance.id.desc())

    if pending_for_me:
        # 判定与工作台「待我审批」数字同源（approval/pending.py），
        # 否则会出现"卡片写 3、点进来空"的两套口径。
        rows, total = [], 0
        offset = (page - 1) * page_size
        async for instance in iter_pending_for_me(
            session, user, business_type=business_type
        ):
            if offset <= total < offset + page_size:
                rows.append(instance)
            total += 1
    else:
        rows, total = await paginate(session, stmt, page, page_size)

    ctx = await _context(session, rows)
    items = []
    for row in rows:
        if row.business_type == sample_ship_service.BUSINESS_TYPE:
            can_approve = sample_ship_service.can_approve(user, row)
        else:
            can_approve = row.status == "pending" and approval_denial(
                user, row, price_can_approve=price_can_approve
            ) is None
        items.append(_serialize(
            row, ctx,
            can_see_cost=user.has("price:manage"),
            can_approve=can_approve,
        ))
    return ok(page_data(items, total, page, page_size))


@router.get("/approvals/{approval_id}")
async def get_approval(
    approval_id: int,
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    instance = await session.get(ApprovalInstance, approval_id)
    if instance is None:
        raise AppError(ErrorCode.NOT_FOUND, "审批单不存在", 404)
    await _ensure_approval_visible(session, user, instance)
    if instance.business_type == sample_ship_service.BUSINESS_TYPE:
        can_approve = sample_ship_service.can_approve(user, instance)
    else:
        _, price_can_approve = await pricing_service.resolve_min_margin(session, user.roles)
        can_approve = instance.status == "pending" and approval_denial(
            user, instance, price_can_approve=price_can_approve
        ) is None
    ctx = await _context(session, [instance])
    records = (
        await session.execute(
            select(ApprovalRecord, User.name)
            .outerjoin(User, User.id == ApprovalRecord.approver_id)
            .where(ApprovalRecord.approval_instance_id == approval_id)
            .order_by(ApprovalRecord.id.asc())
        )
    ).all()
    return ok(
        {
            **_serialize(instance, ctx, can_see_cost=user.has("price:manage"),
                         can_approve=can_approve),
            "records": [
                {
                    "id": record.id,
                    "node_code": record.node_code,
                    "action": record.action,
                    "comment": record.comment,
                    "approver_name": name,
                    "created_at": record.created_at,
                }
                for record, name in records
            ],
        }
    )


async def _load_pending(session: AsyncSession, approval_id: int, user: CurrentUser) -> ApprovalInstance:
    instance = await session.get(ApprovalInstance, approval_id)
    if instance is None:
        raise AppError(ErrorCode.NOT_FOUND, "审批单不存在", 404)
    if instance.business_type == sample_ship_service.BUSINESS_TYPE:
        if not (
            "admin" in user.roles
            or any(role in sample_ship_service.SHIP_APPROVER_ROLES for role in user.roles)
            or user.has("sample:view")
            or user.has("sample:manage")
        ):
            raise AppError(ErrorCode.FORBIDDEN, "没有处理样品审批的权限", 403)
        await sample_service.get_visible_or_404(
            session, user, instance.business_id, for_update=True, allow_external_flow=True
        )
        instance = (await session.execute(
            select(ApprovalInstance).where(ApprovalInstance.id == approval_id)
            .with_for_update().execution_options(populate_existing=True)
        )).scalar_one()
        if instance.status != "pending":
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该审批单已处理")
        return instance
    if instance.business_type != "quote_version":
        raise AppError(ErrorCode.NOT_FOUND, "审批关联的单据不存在", 404)
    version = await quote_service.get_visible_version(session, user, instance.business_id, for_update=True)
    instance = (await session.execute(select(ApprovalInstance).where(ApprovalInstance.id == approval_id)
                .with_for_update().execution_options(populate_existing=True))).scalar_one()
    if instance.status != "pending":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该审批单已处理")
    quote = await quote_service.get_visible_quote(session, user, version.quote_id)
    if quote.current_version_id != version.id:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该审批属于旧报价版本，请处理当前版本的审批", 422)
    return instance


async def _assert_can_approve(session: AsyncSession, user: CurrentUser, instance: ApprovalInstance) -> None:
    await _ensure_approval_visible(session, user, instance)
    if instance.business_type == sample_ship_service.BUSINESS_TYPE:
        if not sample_ship_service.can_approve(user, instance):
            raise AppError(
                ErrorCode.FORBIDDEN,
                "只有主管或管理员可以审批寄样，且不能审批自己提交的申请",
                403,
            )
        return
    _, can_approve = await pricing_service.resolve_min_margin(session, user.roles)
    denial = approval_denial(user, instance, price_can_approve=can_approve)
    if denial is not None:
        raise AppError(ErrorCode.FORBIDDEN, denial, 403)


async def _assert_transfer_target(
    session: AsyncSession, target: User, instance: ApprovalInstance
) -> None:
    """按接收人的实际账号权限检查，校验通过前不改审批或创建通知。"""
    roles = await user_service.get_user_roles(session, target.id)
    recipient = CurrentUser(
        user=target,
        permissions=await user_service.get_user_permission_codes(session, target.id),
        roles=[role.code for role in roles],
        data_scope=user_service.resolve_data_scope(roles),
    )
    if "admin" not in recipient.roles and not recipient.has("quote:view"):
        raise AppError(
            ErrorCode.PARAM_ERROR, f"接收人「{target.name}」没有报价查看权限，不能接收审批", 422
        )
    try:
        await _ensure_approval_visible(session, recipient, instance)
    except AppError as exc:
        if exc.code != ErrorCode.DATA_SCOPE_DENIED:
            raise
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"关联报价不在接收人「{target.name}」的数据范围内，不能转交",
            422,
        ) from exc
    _, can_approve = await pricing_service.resolve_min_margin(session, recipient.roles)
    # 当前指派仍是转出人；不能用它排除拟接收人，也不能在检查前改写 summary。
    denial = approval_denial(
        recipient, instance, price_can_approve=can_approve, check_assignee=False
    )
    if denial is not None:
        raise AppError(
            ErrorCode.PARAM_ERROR, f"接收人「{target.name}」不能处理该审批：{denial}", 422
        )


async def _co_sign_recipient_ids(session: AsyncSession, instance: ApprovalInstance) -> list[int]:
    """通知只发给有独立会签权限、在岗且能处理本单的人。"""
    from app.modules.user.model import ROLE_ACTIVE, Role, Permission, user_roles, role_permissions
    candidates = (await session.execute(
        select(User).join(user_roles, user_roles.c.user_id == User.id)
        .join(Role, Role.id == user_roles.c.role_id)
        .join(role_permissions, role_permissions.c.role_id == Role.id)
        .join(Permission, Permission.id == role_permissions.c.permission_id)
        .where(Role.status == ROLE_ACTIVE, User.status == "active", Permission.code == FINANCE_APPROVE_PERMISSION)
        .distinct()
    )).scalars().all()
    result = []
    for target in candidates:
        try:
            await _assert_transfer_target(session, target, instance)
        except AppError as exc:
            if exc.http_status in (403, 404, 422):
                continue
            raise
        result.append(target.id)
    return result


@router.get("/approvals/{approval_id}/transfer-candidates")
async def transfer_candidates(
    approval_id: int,
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    # 不开放用户管理列表：仅当前有权处理本单的人可获取合格接收人的编号和姓名。
    instance = await _load_pending(session, approval_id, user)
    await _assert_can_approve(session, user, instance)
    from app.modules.user.model import ROLE_ACTIVE, Role, Permission, user_roles, role_permissions
    permission = FINANCE_APPROVE_PERMISSION if instance.current_node == "co_sign" else "quote:approve"
    candidates = (await session.execute(
        select(User).join(user_roles, user_roles.c.user_id == User.id).join(Role, Role.id == user_roles.c.role_id)
        .outerjoin(role_permissions, role_permissions.c.role_id == Role.id)
        .outerjoin(Permission, Permission.id == role_permissions.c.permission_id)
        .where(User.status == "active", Role.status == ROLE_ACTIVE,
               or_(Permission.code == permission, Role.code == "admin"))
        .distinct().order_by(User.id)
    )).scalars().all()
    result = []
    for target in candidates:
        if target.id == user.id:
            continue
        try:
            await _assert_transfer_target(session, target, instance)
        except AppError as exc:
            if exc.http_status in (403, 404, 422):
                continue
            raise
        result.append({"id": target.id, "name": target.name})
    return ok(result)


async def _decide_sample_shipment(
    session: AsyncSession,
    instance: ApprovalInstance,
    user: CurrentUser,
    request: Request,
    *,
    approved: bool,
    comment: str | None,
):
    """寄样审批的通过/驳回：更新审批实例、样品状态并留审计。"""
    comment = (comment or "").strip() or None
    if not approved and comment is None:
        raise AppError(ErrorCode.PARAM_ERROR, "请填写驳回原因", 422)
    sample = await sample_service.get_visible_or_404(
        session, user, instance.business_id, for_update=True, allow_external_flow=True
    )
    before_status = sample.status
    if approved:
        await sample_service.require_shipment_details(session, sample, (instance.summary or {}).get("shipping_lines"))
        if sample.status == "pending" and await sample_service.sample_is_custom(session, sample):
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "请先完成定制样品的天初 OA 审批，再批准寄样", 422)
    sample_ship_service.decide(instance, user, approved=approved, comment=comment)
    session.add(
        ApprovalRecord(
            approval_instance_id=instance.id,
            node_code="manager",
            approver_id=user.id,
            action="approve" if approved else "reject",
            comment=comment,
        )
    )
    if approved and sample.status == "pending":
        # 现货样品没有制作环节：批准寄样就是批准这张单
        sample.status = "approved"
        sample.approved_at = datetime.now(UTC)
        await sample_service.record_opportunity_touch(session, sample, "寄样已批准")
    summary = instance.summary or {}
    await write_audit(
        session,
        operator_id=user.id,
        action="sample_ship_approve" if approved else "sample_ship_reject",
        business_type="sample",
        business_id=sample.id,
        before={"status": before_status},
        after={
            "status": sample.status,
            "approval_id": instance.id,
            "carrier": summary.get("carrier"),
            "shipping_fee": summary.get("shipping_fee"),
            "comment": comment,
        },
        ip=client_ip(request),
    )
    await session.commit()
    ctx = await _context(session, [instance])
    message = "寄样已批准，业务员可登记寄样" if approved else "寄样申请已驳回，业务员可修改后重新提交"
    return ok(_serialize(instance, ctx, can_approve=False), message)


@router.post("/approvals/{approval_id}/approve")
async def approve(
    approval_id: int,
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    instance = await _load_pending(session, approval_id, user)
    await _assert_can_approve(session, user, instance)
    if instance.business_type == sample_ship_service.BUSINESS_TYPE:
        return await _decide_sample_shipment(
            session, instance, user, request, approved=True, comment=None
        )

    version = await session.get(QuoteVersion, instance.business_id)
    quote = await session.get(Quote, version.quote_id) if version else None
    summary = dict(instance.summary or {})

    if instance.current_node != "co_sign":
        co_sign = summary.get("co_sign")
        if co_sign and co_sign.get("status") != "approved":
            # 本级通过但还有会签节点：审批单保持 pending，切到会签人
            session.add(
                ApprovalRecord(
                    approval_instance_id=instance.id,
                    node_code=instance.current_node,
                    approver_id=user.id,
                    action="approve",
                    comment=f"本级通过，待「{co_sign.get('label', '会签')}」",
                )
            )
            instance.current_node = "co_sign"
            # 指派只属于当前节点，业务审批的转交不能限制下一阶段会签。
            summary.pop("current_assignee_id", None)
            summary.pop("current_assignee_name", None)
            summary["co_sign"] = {**co_sign, "status": "pending"}
            instance.summary = summary
            await session.flush()
            co_sign_user_ids = await _co_sign_recipient_ids(session, instance)
            for uid in co_sign_user_ids:
                if uid == instance.applicant_id:
                    continue
                await notification_service.notify(
                    session,
                    user_id=uid,
                    type_="approval",
                    title=f"报价 {summary.get('quote_no', '')} 待会签",
                    content=(
                        f"V{summary.get('version_no', '')} 已过业务审批，"
                        f"需要「{co_sign.get('label', '会签')}」确认（一票否决）"
                    ),
                    business_type="quote",
                    business_id=quote.id if quote else instance.business_id,
                )
            await write_audit(
                session,
                operator_id=user.id,
                action="approve",
                business_type="approval",
                business_id=instance.id,
                after={
                    "node": "co_sign",
                    "by": user.id,
                    "self_approved": instance.applicant_id == user.id,
                },
                ip=client_ip(request),
            )
            await session.commit()
            await notification_service.dispatch_after_commit(session)
            return ok({"current_node": "co_sign"}, f"本级已通过，进入「{co_sign.get('label', '会签')}」")

    node_code = "co_sign" if instance.current_node == "co_sign" else "manager"
    instance.status = "approved"
    instance.finished_at = datetime.now(UTC)
    instance.current_node = None
    if summary.get("co_sign"):
        summary["co_sign"] = {**summary["co_sign"], "status": "approved"}
        instance.summary = summary
    session.add(
        ApprovalRecord(
            approval_instance_id=instance.id,
            node_code=node_code,
            approver_id=user.id,
            action="approve",
        )
    )
    if version:
        version.approval_status = "approved"
        version.approved_at = datetime.now(UTC)
    if quote:
        quote.status = "approved"
    if instance.applicant_id:
        await notification_service.notify(
            session,
            user_id=instance.applicant_id,
            type_="approval",
            title="报价审批已通过",
            content=f"{quote.quote_no if quote else ''} 审批通过，现在可以发给客户了",
            business_type="quote",
            business_id=quote.id if quote else instance.business_id,
        )
    await write_audit(
        session,
        operator_id=user.id,
        action="approve",
        business_type="quote",
        business_id=quote.id if quote else instance.id,
        after={
            "approval_id": instance.id,
            "self_approved": instance.applicant_id == user.id,
        },
        ip=client_ip(request),
    )
    await session.commit()
    await notification_service.dispatch_after_commit(session)
    return ok(None, "已通过，业务员可以发送该报价")


@router.post("/approvals/{approval_id}/reject")
async def reject(
    approval_id: int,
    request: Request,
    comment: str | None = None,
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    instance = await _load_pending(session, approval_id, user)
    await _assert_can_approve(session, user, instance)
    if instance.business_type == sample_ship_service.BUSINESS_TYPE:
        return await _decide_sample_shipment(
            session, instance, user, request, approved=False, comment=comment
        )

    version = await session.get(QuoteVersion, instance.business_id)
    quote = await session.get(Quote, version.quote_id) if version else None
    # 会签节点上拒绝 = 一票否决，整单终止；记录里写清是哪个节点否的
    node_code = "co_sign" if instance.current_node == "co_sign" else "manager"
    instance.status = "rejected"
    instance.finished_at = datetime.now(UTC)
    instance.current_node = None
    session.add(
        ApprovalRecord(
            approval_instance_id=instance.id,
            node_code=node_code,
            approver_id=user.id,
            action="reject",
            comment=comment,
        )
    )
    if version:
        version.approval_status = "rejected"
    if quote:
        quote.status = "approval_rejected"
    if instance.applicant_id:
        await notification_service.notify(
            session,
            user_id=instance.applicant_id,
            type_="approval",
            title="报价审批被拒绝",
            content=(comment or "请调整价格后重新提交"),
            business_type="quote",
            business_id=quote.id if quote else instance.business_id,
        )
    await write_audit(
        session,
        operator_id=user.id,
        action="reject",
        business_type="quote",
        business_id=quote.id if quote else instance.id,
        after={
            "comment": comment,
            "self_approved": instance.applicant_id == user.id,
        },
        ip=client_ip(request),
    )
    await session.commit()
    await notification_service.dispatch_after_commit(session)
    return ok(None, "已拒绝，业务员需要调整价格后重新提交")


@router.get("/approvals/{approval_id}/records")
async def records(
    approval_id: int,
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    instance = await session.get(ApprovalInstance, approval_id)
    if instance is None:
        raise AppError(ErrorCode.NOT_FOUND, "审批单不存在", 404)
    await _ensure_approval_visible(session, user, instance)
    rows = (
        await session.execute(
            select(ApprovalRecord, User.name)
            .outerjoin(User, User.id == ApprovalRecord.approver_id)
            .where(ApprovalRecord.approval_instance_id == approval_id)
            .order_by(ApprovalRecord.id.asc())
        )
    ).all()
    return ok(
        [
            {
                "id": record.id,
                "node_code": record.node_code,
                "action": record.action,
                "comment": record.comment,
                "approver_name": name,
                "created_at": record.created_at,
            }
            for record, name in rows
        ]
    )


# ------------------------------------------------- 03-API §23 新增的接口


@router.post("/approvals/{approval_id}/transfer")
async def transfer(
    approval_id: int,
    payload: ApprovalTransfer,
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    """把待审批单转交给别人处理。

    转交的是**这一单的处理权**，不是把自己的审批权限给出去，
    所以只换 `current_node` 上的处理人记录，不碰角色与权限。
    转交后本人不再能批（除非被转回来），避免"转出去又自己批了"。
    """
    instance = await _load_pending(session, approval_id, user)
    await _assert_can_approve(session, user, instance)
    if instance.business_type == sample_ship_service.BUSINESS_TYPE:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "寄样审批不支持转交，请由主管直接批准或驳回",
            422,
        )

    target = await session.get(User, payload.to_user_id)
    if target is None:
        raise AppError(ErrorCode.NOT_FOUND, f"接收人 id={payload.to_user_id} 不存在", 404)
    if target.status != "active":
        raise AppError(
            ErrorCode.PARAM_ERROR, f"接收人「{target.name}」已停用，不能接收审批", 422
        )
    if target.id == user.id:
        raise AppError(ErrorCode.PARAM_ERROR, "不能转交给自己", 422)
    await _assert_transfer_target(session, target, instance)

    # 把处理人记进 summary：审批链上没有独立的"当前处理人"表，
    # 用 node_assignee 表达最轻量，且序列化时能直接看到。
    summary = dict(instance.summary or {})
    history = list(summary.get("transfer_history") or [])
    history.append(
        {
            "from_user_id": user.id,
            "from_name": user.name,
            "to_user_id": target.id,
            "to_name": target.name,
            "comment": payload.comment,
            "at": datetime.now(UTC).isoformat(),
        }
    )
    summary["transfer_history"] = history
    summary["current_assignee_id"] = target.id
    summary["current_assignee_name"] = target.name
    instance.summary = summary

    session.add(
        ApprovalRecord(
            approval_instance_id=instance.id,
            node_code=instance.current_node,
            approver_id=user.id,
            action="transfer",
            comment=f"转交给 {target.name}：{payload.comment or ''}".strip("："),
        )
    )
    # 接收人要收到提醒，否则转交了也没人知道
    await notification_service.notify(
        session,
        user_id=target.id,
        type_="approval",
        title="有审批单转交给你处理",
        content=f"{summary.get('quote_no') or ''} {summary.get('reason') or ''}".strip(),
        business_type="quote",
        business_id=(await session.get(QuoteVersion, instance.business_id)).quote_id,
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="transfer",
        business_type="approval",
        business_id=instance.id,
        after={"to_user_id": target.id, "comment": payload.comment},
        ip=client_ip(request),
    )
    await session.commit()
    await notification_service.dispatch_after_commit(session)
    ctx = await _context(session, [instance])
    return ok(_serialize(instance, ctx), f"已转交给「{target.name}」")


@router.post("/approvals/{approval_id}/withdraw")
async def withdraw(
    approval_id: int,
    payload: ApprovalWithdraw,
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
):
    """申请人撤回自己提交的审批（03-API §23）。

    只有申请人本人（或管理员）能撤回；撤回后报价版本回到"未提交"，
    业务员可以改价重新提交 —— 这与 `withdraw-approval` 的区别是：
    那个从报价版本侧发起，这个从审批单侧发起，两者落到同一结果。
    """
    instance = await _load_pending(session, approval_id, user)
    await _ensure_approval_visible(session, user, instance)
    if instance.applicant_id != user.id and "admin" not in user.roles:
        raise AppError(ErrorCode.FORBIDDEN, "只能撤回自己提交的审批", 403)

    if instance.business_type == sample_ship_service.BUSINESS_TYPE:
        withdrawn_from_node = instance.current_node
        instance.status = "withdrawn"
        instance.finished_at = datetime.now(UTC)
        instance.current_node = None
        session.add(
            ApprovalRecord(
                approval_instance_id=instance.id,
                node_code=withdrawn_from_node,
                approver_id=user.id,
                action="withdraw",
                comment=payload.comment or "申请人撤回",
            )
        )
        await write_audit(
            session,
            operator_id=user.id,
            action="withdraw",
            business_type="sample",
            business_id=instance.business_id,
            after={"approval_id": instance.id, "comment": payload.comment},
            ip=client_ip(request),
        )
        await session.commit()
        ctx = await _context(session, [instance])
        return ok(_serialize(instance, ctx), "已撤回寄样申请，可修改后重新提交")

    withdrawn_from_node = instance.current_node
    instance.status = "withdrawn"
    instance.finished_at = datetime.now(UTC)
    instance.current_node = None

    version = await session.get(QuoteVersion, instance.business_id)
    quote = await session.get(Quote, version.quote_id) if version else None
    if version is not None:
        version.approval_status = "not_submitted"
        version.submitted_at = None
    if quote is not None:
        quote.status = "draft"

    session.add(
        ApprovalRecord(
            approval_instance_id=instance.id,
            node_code=withdrawn_from_node,
            approver_id=user.id,
            action="withdraw",
            comment=payload.comment or "申请人撤回",
        )
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="withdraw",
        business_type="approval",
        business_id=instance.id,
        after={"comment": payload.comment},
        ip=client_ip(request),
    )
    await session.commit()
    ctx = await _context(session, [instance])
    return ok(_serialize(instance, ctx), "已撤回，报价回到草稿状态可以重新编辑")


# ---- 审批定义（03-API §23）------------------------------------------------


def _serialize_definition(row: ApprovalDefinition) -> dict:
    return {
        "id": row.id,
        "code": row.code,
        "name": row.name,
        "business_type": row.business_type,
        "status": row.status,
        "config_json": row.config_json,
        "created_at": row.created_at,
    }


@router.get("/approval-definitions")
async def list_definitions(
    business_type: str | None = None,
    _: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """审批定义列表。只读给业务看；增改要 settings:manage。"""
    stmt = select(ApprovalDefinition)
    if business_type:
        stmt = stmt.where(ApprovalDefinition.business_type == business_type)
    rows = (
        await session.execute(stmt.order_by(ApprovalDefinition.id.asc()))
    ).scalars().all()
    return ok([_serialize_definition(row) for row in rows])


@router.post("/approval-definitions")
async def create_definition(
    payload: ApprovalDefinitionCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    existing = (
        await session.execute(
            select(ApprovalDefinition).where(ApprovalDefinition.code == payload.code)
        )
    ).scalars().first()
    if existing is not None:
        raise AppError(ErrorCode.DUPLICATE, f"审批定义 {payload.code} 已存在", 409)
    row = ApprovalDefinition(**payload.model_dump())
    session.add(row)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="approval_definition",
        business_id=row.id,
        after=_serialize_definition(row),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(_serialize_definition(row), "审批定义已创建")


@router.patch("/approval-definitions/{definition_id}")
async def update_definition(
    definition_id: int,
    payload: ApprovalDefinitionUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("settings:manage")),
    session: AsyncSession = Depends(get_db),
):
    row = await session.get(ApprovalDefinition, definition_id)
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, "审批定义不存在", 404)
    before = _serialize_definition(row)
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(row, field, value)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="approval_definition",
        business_id=row.id,
        before=before,
        after=_serialize_definition(row),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(_serialize_definition(row), "已保存")
