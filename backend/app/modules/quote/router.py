"""报价中心接口（对齐 03-API §20 ~ §22）。"""

import asyncio
import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.approval.rules_engine import strip_approval_summary
from app.core.audit import write_audit
from app.core.data_scope import scoped_owner_ids
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.draft_visibility import draft_scope
from app.core.errors import AppError, ErrorCode
from app.core.money import line_amount
from app.core.response import ok, page_data, paginate
from app.modules.customer import service as customer_service
from app.modules.customer.model import Customer
from app.modules.opportunity.model import Opportunity
from app.modules.opportunity.model import OpportunityItem
from app.modules.order import service as order_service
from app.modules.order.model import SalesOrder
from app.modules.followup import service as followup_service
from app.modules.notification import service as notification_service
from app.modules.quote import service as svc
from app.modules.quote import jst_order_submit
from app.modules.quote import lifecycle, sandbox_order
from app.modules.quote.tax import invoice_note
from app.modules.quote.model import (
    QUOTE_STATUS_LABEL,
    Quote,
    QuoteCharge,
    QuoteItem,
    QuoteSendLog,
    QuoteVersion,
)
from app.modules.quote.pdf import render_quote_pdf
from app.modules.settings import service as settings_service
from app.modules.quote.schema import (
    DeclinedRequest,
    QuoteChargeInput,
    QuoteInvoiceInput,
    QuoteChargeUpdate,
    QuoteClone,
    QuoteCreate,
    CustomQuoteLine,
    QuoteArchive,
    QuoteBatchDelete,
    SandboxOrderConfirm,
    QuoteExpire,
    QuoteItemInput,
    QuoteItemUpdate,
    QuoteUpdate,
    QuoteVersionUpdate,
    QuoteVoid,
    SendRequest,
    SubmitApprovalRequest,
)
from app.modules.user.model import User
from app.modules.user.service import get_user_roles_and_permissions, resolve_data_scope
from app.core.timebase import to_business

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Quote"])


def _with_master_warnings(payload: dict, warnings: set[str]) -> dict:
    """把"哪些 SKU 的主数据还没确认"放进**响应体**。

    为什么不能只拼在 message 里（审查 2026-10-07 实测）：前端统一客户端
    （`shared/api/client.ts` 的 `unwrap`）只把 `body.data` 交给页面，
    `message` 根本到不了界面，提示等于没写 —— 原来那个"起订量提醒"也是这样白写的。
    草稿阶段不阻断，但要让用户在明细页看得见"这几条的主数据还没确认"。
    """
    if not warnings:
        return payload
    return {**payload, "master_warnings": sorted(warnings)}


async def _ensure_inquiry_visible(
    session: AsyncSession, user: CurrentUser, inquiry_id: int | None, *, quote_id: int,
) -> None:
    """定制明细引用的需求必须在该用户数据范围内。

    此前 `_build_custom_item_snapshot` 只判"需求存在"，拿别人的需求 id 也能挂进
    自己的报价（需求标题/编号会落进快照、流到对客文件）——与"拿别人的 id 访问"
    同一形态，入口处先挡。
    """
    if inquiry_id is None:
        return
    from app.modules.inquiry import service as inquiry_service

    inquiry = await inquiry_service.get_visible_or_404(session, user, inquiry_id)
    await inquiry_service.lock_quote_source(session, inquiry, quote_id=quote_id, viewer_id=user.id)


async def _ensure_opportunity_item_same_customer(
    session: AsyncSession, opportunity_item_id: int | None, *, quote: Quote,
    existing_refs: frozenset[int] = frozenset(),
) -> None:
    """商机需求只能挂进同一客户的报价。

    此前 SKU 明细入口只校验定制需求（inquiry_id），`opportunity_item_id`
    直接原样落库；于是 B 的报价可以挂 A 客户商机下的需求，留下跨客户引用。
    单条追加与整版替换共用这一处判据。
    """
    if opportunity_item_id is None:
        return
    if opportunity_item_id not in existing_refs:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "商机流程已停用，不能新增商机需求关联；请直接选择商品或定制需求", 410)
    row = (await session.execute(
        select(Opportunity.customer_id, OpportunityItem.archived_at)
        .join(OpportunityItem, OpportunityItem.opportunity_id == Opportunity.id)
        .where(
            OpportunityItem.id == opportunity_item_id,
            Opportunity.deleted_at.is_(None),
        ).with_for_update(of=OpportunityItem)
    )).one_or_none()
    if row is None and opportunity_item_id in existing_refs:
        # 某些旧报价的原需求在启用归档前已删除，允许继续保留旧引用。
        return
    if row is None or (row.archived_at is not None and opportunity_item_id not in existing_refs):
        raise AppError(
            ErrorCode.NOT_FOUND, f"商机需求 id={opportunity_item_id} 不存在", 404
        )
    if row.customer_id != quote.customer_id:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "该商机需求属于别的客户，不能挂进这张报价。请选择本客户的商机需求。",
            422,
        )


CHARGE_LABEL = {
    "logistics": "物流",
    "packaging": "包装",
    "tax": "税费",
    "discount": "优惠",
    "service": "服务费",
    "other": "其他",
}


async def _quote_context(session: AsyncSession, quotes: list[Quote]) -> dict:
    customer_ids = {q.customer_id for q in quotes}
    owner_ids = {q.owner_id for q in quotes if q.owner_id}
    version_ids = {q.current_version_id for q in quotes if q.current_version_id}
    opp_ids = {q.opportunity_id for q in quotes if q.opportunity_id}

    from app.modules.customer.model import Customer

    customers = {
        int(cid): name
        for cid, name in (
            await session.execute(select(Customer.id, Customer.name).where(Customer.id.in_(customer_ids)))
        ).all()
    } if customer_ids else {}
    owners = {
        int(uid): name
        for uid, name in (
            await session.execute(select(User.id, User.name).where(User.id.in_(owner_ids)))
        ).all()
    } if owner_ids else {}
    versions = {
        v.id: v
        for v in (
            await session.execute(select(QuoteVersion).where(QuoteVersion.id.in_(version_ids)))
        ).scalars().all()
    } if version_ids else {}
    titles = {
        int(oid): title
        for oid, title in (
            await session.execute(select(Opportunity.id, Opportunity.title).where(Opportunity.id.in_(opp_ids)))
        ).all()
    } if opp_ids else {}
    return {"customers": customers, "owners": owners, "versions": versions, "titles": titles}


@router.get("/quotes")
async def list_quotes(
    keyword: str | None = None,
    status: str | None = None,
    scope: Literal["active", "history"] | None = None,
    quote_type: Literal["ordinary", "distribution"] | None = None,
    opportunity_id: int | None = None,
    customer_id: int | None = None,
    owner_id: int | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    stmt = select(Quote).where(Quote.deleted_at.is_(None), ~svc.archive_removed())
    if keyword:
        # 单号或客户名都能搜（规则沙盒按客户挑单就是走这里）
        stmt = stmt.where(
            or_(
                Quote.quote_no.ilike(f"%{keyword.strip()}%"),
                Quote.customer_id.in_(
                    select(Customer.id).where(Customer.name.ilike(f"%{keyword.strip()}%"))
                ),
            )
        )
    if status:
        stmt = stmt.where(Quote.status == status)
    archived = func.coalesce(Quote.archived, Quote.status == "declined")
    # 默认不传 scope 时保持旧行为（客户详情、规则面板等调用仍能看到全部状态）。
    if scope == "active":
        stmt = stmt.where(~archived)
    elif scope == "history":
        stmt = stmt.where(archived)
    if quote_type is not None:
        distribution = select(QuoteVersion.id).where(
            QuoteVersion.id == Quote.current_version_id,
            QuoteVersion.quote_id == Quote.id,
            QuoteVersion.distribution_pricing.is_(True),
        ).exists()
        stmt = stmt.where(distribution if quote_type == "distribution" else ~distribution)
    if opportunity_id:
        stmt = stmt.where(Quote.opportunity_id == opportunity_id)
    if customer_id:
        stmt = stmt.where(Quote.customer_id == customer_id)
    if owner_id:
        stmt = stmt.where(Quote.owner_id == owner_id)
    owner_ids = await scoped_owner_ids(session, user)
    stmt = stmt.where(draft_scope(Quote, user.id, Quote.owner_id.in_(owner_ids) if owner_ids is not None else None))

    rows, total = await paginate(session, stmt.order_by(Quote.id.desc()), page, page_size)
    ctx = await _quote_context(session, rows)
    # 仅查询本页当前版本的商品摘要，不加载成本和历史版本。
    profiles = {}
    if rows and user.has("customer:view"):
        from app.modules.customer.service import apply_data_scope
        stmt = select(Customer.id, Customer.address).where(
            Customer.id.in_({q.customer_id for q in rows}), Customer.deleted_at.is_(None)
        )
        profiles = {r.id: r for r in (await session.execute(await apply_data_scope(stmt, user, session))).all()}
    products = {}
    freight = {}
    freight_rows = {}
    versions = list(ctx["versions"])
    if versions:
        lines = select(
            QuoteItem.quote_version_id, QuoteItem.sku_name_snapshot,
            QuoteItem.inquiry_no_snapshot, QuoteItem.sku_code_snapshot,
            QuoteItem.quantity, QuoteItem.unit_snapshot,
        ).where(QuoteItem.quote_version_id.in_(versions)).order_by(QuoteItem.id)
        for vid, name, inquiry, code, qty, unit in (await session.execute(lines)).all():
            quantity = format(qty, "f").rstrip("0").rstrip(".") if qty.as_tuple().exponent < 0 else str(qty)
            products.setdefault(vid, []).append(f"{name or inquiry or code or '定制产品'} × {quantity}{unit or ''}")
        charges = select(QuoteCharge).where(QuoteCharge.quote_version_id.in_(versions))
        for charge in (await session.execute(charges)).scalars():
            if not svc.is_logistics_charge(charge):
                continue
            payer = svc.quote_charge_freight_payer(charge)
            if charge.currency != "CNY":
                raise AppError(ErrorCode.PARAM_ERROR, "报价运费仅支持人民币", 422)
            amount = charge.company_freight if payer == "company" else charge.amount if payer == "customer" else None
            freight_rows.setdefault(charge.quote_version_id, []).append(charge)
            freight.setdefault(charge.quote_version_id, []).append({
                "payer": payer, "amount": format(amount, ".2f") if amount is not None else None,
            })
    items = [
        svc.serialize_quote(
            quote,
            version=ctx["versions"].get(quote.current_version_id),
            customer_name=ctx["customers"].get(quote.customer_id),
            owner_name=ctx["owners"].get(quote.owner_id) if quote.owner_id else None,
            opportunity_title=ctx["titles"].get(quote.opportunity_id) if quote.opportunity_id else None,
        )
        for quote in rows
    ]
    jst_orders = await jst_order_submit.order_progress(
        session, {quote.id: quote.current_version_id for quote in rows if quote.current_version_id is not None},
    )
    eligible = await (_deletable_archive_ids if scope == "history" else _deletable_draft_ids)(session, user, rows)
    for item, quote in zip(items, rows):
        item["deletable"] = quote.id in eligible
        item["submitted_jst_order_id"], item["order_progress"] = jst_orders.get(quote.id, (None, None))
        if not item["distribution_pricing"] and _can_preview_sandbox_order(quote, user):
            item["sandbox_order_enabled"] = True
        item["archive_reason"] = (quote.archive_reason or "客户已拒绝") if quote.in_archive else None
        profile = profiles.get(quote.customer_id)
        if profile:
            item["customer_address"] = profile.address
        item["product_summary"] = products.get(quote.current_version_id, [])
        item["estimated_freight"] = freight.get(quote.current_version_id, [])
        if not item["distribution_pricing"]:
            item["order_freight_reason"] = svc.order_freight_reason(freight_rows.get(quote.current_version_id, []))
    return ok(page_data(items, total, page, page_size))


@router.post("/quotes")
async def create_quote(
    payload: QuoteCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """为客户创建报价 V1，可直接选现货或从定制需求准备明细。

    生成逻辑在 `svc.create_quote`，与 Agent 工具 `create_quote_draft` 共用同一份实现。

    **请求幂等（第八批 8.15）**：带同一把 `request_key`（body 字段或
    `X-Request-Key` 头）时，弱网重试只建一条报价并回放第一次的响应；
    同键不同内容报冲突。**没有键就照旧创建**，但响应里说明这次没有幂等保护——
    不假装重试是安全的。注意：同客户两次真实需求必须用**不同的键**，
    服务端不会按"内容相同"否定合法的新报价。
    """
    from app.core import idempotency

    data = payload.model_dump()
    if not payload.distribution_pricing:
        data.pop("distribution_pricing", None)  # 保持旧客户端的幂等请求摘要
    if payload.stock_lines and payload.stock_line:
        raise AppError(ErrorCode.PARAM_ERROR, "不能重复提交商品明细", 422)
    if payload.stock_lines is None:
        data.pop("stock_lines")
    if payload.stock_line and payload.stock_line.quoted_price is None:
        data["stock_line"].pop("quoted_price")
    if payload.stock_line is None:
        data.pop("stock_line")
    request_key = idempotency.request_key_from(request, data.pop("request_key", None))

    reservation = None
    if request_key:
        reservation = await idempotency.reserve(
            session,
            user_id=user.id,
            action="quote:create",
            request_key=request_key,
            payload=data,
            result_type="quote",
        )
        if reservation.should_replay:
            # 回放前重查**当前**可见性（2026-10-07 修）：这份报价可能已经移交给别人、
            # 或者被软删了。原来直接返回缓存 —— 报价早就不是你的了，凭旧请求键照样读走。
            # 口径：**幂等保护的是"不重复创建"，不是"永久授权"**。
            if reservation.replay_id is not None:
                try:
                    await svc.get_visible_quote(session, user, reservation.replay_id)
                except AppError:
                    raise AppError(
                        ErrorCode.DATA_SCOPE_DENIED,
                        "这条记录已不在你的可见范围内（可能已移交或删除），无法回放原结果",
                        403,
                    ) from None
            return ok(
                reservation.replay_payload,
                "这次提交此前已成功生成过报价，已返回原报价（没有重复创建）",
            )

    try:
        opportunity = None
        # 客户/联系人存在性由 svc.create_quote 统一校验（Agent 工具同路）。
        # §8.14：主数据未确认只提示、不阻断（字段权威业务尚未拍板）
        if opportunity is None and payload.customer_id is None:
            raise AppError(ErrorCode.PARAM_ERROR, "请选择报价客户", 422)
        if opportunity is not None and payload.stock_line is not None:
            raise AppError(ErrorCode.PARAM_ERROR, "现货快捷报价请直接选择客户", 422)
        if payload.owner_id is not None:
            target_customer_id = payload.customer_id or (
                opportunity.customer_id if opportunity is not None else None
            )
            if target_customer_id is not None:
                await _require_quote_recipient(
                    session, payload.owner_id, target_customer_id
                )
        unconfirmed_master: set[str] = set()
        created = await svc.create_quote(
            session,
            user=user,
            opportunity=opportunity,
            enforce_opportunity=False,
            customer_id=payload.customer_id,
            contact_id=payload.contact_id,
            owner_id=payload.owner_id,
            currency=payload.currency,
            exchange_rate=payload.exchange_rate,
            valid_until=payload.valid_until,
            payment_terms=payload.payment_terms,
            distribution_pricing=payload.distribution_pricing,
            delivery_terms=payload.delivery_terms,
            remark=payload.remark,
            unconfirmed_out=unconfirmed_master,
        )
        quote = created["_quote"]
        version = created["_version"]
        lines = payload.stock_lines or ([payload.stock_line] if payload.stock_line else [])
        inquiry_ids = {line.inquiry_id for line in lines if isinstance(line, CustomQuoteLine)}
        if inquiry_ids and payload.distribution_pricing:
            raise AppError(ErrorCode.PARAM_ERROR, "分销报价请使用有商品编码的现货", 422)
        await _lock_quote_inquiries(session, user, quote.id, inquiry_ids)
        for line in lines:
            custom = isinstance(line, CustomQuoteLine)
            sku_id = None if custom else line.sku_id
            item = await svc.build_item_snapshot(
                session, version=version, sku_id=sku_id, quantity=line.quantity,
                inquiry_id=line.inquiry_id if custom else None, unit_cost=line.unit_cost if custom else None,
                customer_id=quote.customer_id, quoted_price=line.quoted_price, logistics_cost=None,
                opportunity_item_id=None, spec_snapshot=line.spec_snapshot if custom else None, remark=None,
                role_codes=user.roles, unconfirmed_out=unconfirmed_master,
            )
            session.add(item)
            hint = await svc.moq_warning(session, sku_id, line.quantity)
            if hint:
                created["warnings"].append(hint)
        if lines:
            await session.flush()
            await svc.recalc_version(session, version)
        await customer_service.touch_progress(session, quote.customer_id)

        await write_audit(
            session,
            operator_id=user.id,
            action="create",
            business_type="quote",
            business_id=quote.id,
            after=svc.serialize_quote(quote, version=version),
            ip=client_ip(request),
        )
        body = {
            "quote_id": quote.id,
            "version_id": version.id,
            "currency": version.currency,
            "exchange_rate_snapshot": created["exchange_rate_snapshot"],
            "warnings": created["warnings"],
            # §8.14：草稿里哪些 SKU 的主数据还没确认。必须放进**响应体** ——
            # 前端统一客户端只把 data 交给页面，拼在 message 里的提示根本到不了界面
            # （审查 2026-10-07 实测；原来那个"起订量提醒"也是同样白写）。
            "master_warnings": sorted(unconfirmed_master),
        }
        if reservation is not None:
            await idempotency.complete(
                session, reservation, result_payload=body, result_id=quote.id
            )
        await session.commit()
    except Exception:
        # 失败就释放占位：用户改完表单会带同一把键重试，改完的内容必然不同，
        # 不释放会把"改错重填"误判成"同键不同内容"冲突（与客户创建同口径）。
        if reservation is not None:
            await idempotency.release(session, reservation)
        raise

    message = "报价单已生成"
    if unconfirmed_master:
        message += (
            "；主数据提醒："
            + "；".join(sorted(unconfirmed_master))
            + "（本次按本地值报价，确认后请重新生成明细）"
        )
    if request_key:
        return ok(body, message)
    return ok(body, message + "（本次未带请求键，弱网重试可能产生重复报价）")


def _can_preview_sandbox_order(quote: Quote, user: CurrentUser) -> bool:
    return (
        "admin" in user.roles
        and not quote.in_archive
        and sandbox_order.enabled(quote)
    )


@router.get("/quotes/{quote_id}")
async def get_quote(
    quote_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    quote = await svc.get_visible_quote(session, user, quote_id)
    ctx = await _quote_context(session, [quote])
    return ok(
        svc.serialize_quote(
            quote,
            version=ctx["versions"].get(quote.current_version_id),
            customer_name=ctx["customers"].get(quote.customer_id),
            owner_name=ctx["owners"].get(quote.owner_id) if quote.owner_id else None,
            opportunity_title=ctx["titles"].get(quote.opportunity_id) if quote.opportunity_id else None,
        )
    )


@router.get("/quotes/{quote_id}/versions")
async def list_versions(
    quote_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    await svc.get_visible_quote(session, user, quote_id)
    from app.core.draft_visibility import draft_reader, private_draft

    rows = (
        await session.execute(
            select(QuoteVersion)
            .where(QuoteVersion.quote_id == quote_id, or_(
                ~private_draft(QuoteVersion),
                # 未提交的版本不再只给创建人看：这张单的负责人、跟进人也算自己人，
                # 否则他们看到的是「单是草稿、可选版本却是已审批」（2026-12-07 主人选 A）。
                draft_reader(QuoteVersion, user.id),
            ))
            .order_by(QuoteVersion.version_no.desc())
        )
    ).scalars().all()
    return ok([svc.serialize_version(version) for version in rows])


# --------------------------------------------- 03-API §20 补齐的报价单级接口


async def _require_quote_recipient(session: AsyncSession, owner_id: int, customer_id: int) -> None:
    owner = await session.get(User, owner_id)
    if owner is None:
        raise AppError(ErrorCode.NOT_FOUND, f"负责人 id={owner_id} 不存在", 404)
    if owner.status != "active":
        raise AppError(ErrorCode.PARAM_ERROR, f"负责人「{owner.name}」已停用", 422)
    roles, permissions = await get_user_roles_and_permissions(session, owner.id)
    recipient = CurrentUser(owner, permissions, [role.code for role in roles], resolve_data_scope(roles))
    message = "接手人目前无权查看该客户。请选择可查看该客户的同事，或通过「转交客户」交接。"
    if "admin" not in recipient.roles and not recipient.has("customer:view"):
        raise AppError(ErrorCode.FORBIDDEN, message, 403)
    customer = await customer_service.get_customer_or_404(session, customer_id)
    try:
        await customer_service.assert_customer_visible(session, recipient, customer)
    except AppError as error:
        if error.code != ErrorCode.DATA_SCOPE_DENIED:
            raise
        raise AppError(ErrorCode.DATA_SCOPE_DENIED, message, 403) from error


@router.patch("/quotes/{quote_id}")
async def update_quote(
    quote_id: int,
    payload: QuoteUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """改报价单本身。

    只允许改"单据级"字段（联系人/负责人/有效期/备注）。
    金额、明细、费用属于**版本**，必须走版本接口 ——
    否则会出现"单据金额变了但版本快照没变"，历史报价再也对不上。
    """
    quote = await svc.get_visible_quote(session, user, quote_id, for_update=True)
    before = svc.serialize_quote(quote)
    data = payload.model_dump(exclude_unset=True)
    if data.get("contact_id") is not None:
        await svc.require_quote_customer_contact(session, quote.customer_id, data["contact_id"])
    owner_id = data.get("owner_id")
    if owner_id is not None and owner_id != quote.owner_id:
        await _require_quote_recipient(session, owner_id, quote.customer_id)
    if "valid_until" in data:
        # §8.7：有效期是**对客字段**，主单与当前版本的快照必须一起动 ——
        # 否则主单显示 12-01、对客文件还是 11-01，而发送与过期判断又在用主单，
        # 三方口径互不一致（审查 2026-10-07 复验的第二种写法）。
        # 可编辑的草稿版同步；已提交审批/已发送的版本按既定锁定规则**拒绝** ——
        # 不允许借"改一下主单"把已经对外的历史口径改掉。
        current_version = (
            await svc.get_visible_version(session, user, quote.current_version_id, for_update=True)
            if quote.current_version_id
            else None
        )
        if current_version is not None:
            await svc.ensure_version_editable(current_version)
            current_version.valid_until_snapshot = data["valid_until"]
    for field, value in data.items():
        setattr(quote, field, value)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="quote",
        business_id=quote.id,
        before=before,
        after=svc.serialize_quote(quote),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_quote(quote), "已保存")


@router.post("/quotes/archive")
async def archive_quotes(payload: QuoteArchive, request: Request,
                         user: CurrentUser = Depends(require_permission("quote:manage")),
                         session: AsyncSession = Depends(get_db)):
    reason = (payload.reason or "").strip()
    if not payload.restore and not reason:
        raise AppError(ErrorCode.PARAM_ERROR, "请选择或填写归档原因", 422)
    rows = [await svc.get_visible_quote(session, user, qid, for_update=True)
            for qid in sorted(set(payload.ids))]
    for quote in rows:
        if quote.in_archive != payload.restore:
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "归档状态已变化，请刷新列表", 409)
    for quote in rows:
        before = {"archived": quote.in_archive, "reason": quote.archive_reason}
        quote.archived = not payload.restore
        quote.archive_reason = None if payload.restore else reason
        await write_audit(session, operator_id=user.id, action="restore" if payload.restore else "archive",
                          business_type="quote", business_id=quote.id, before=before,
                          after={"archived": quote.archived, "reason": quote.archive_reason}, ip=client_ip(request))
    await session.commit()
    return ok(None)


def _has_customer_evidence():
    return or_(QuoteVersion.sent_at.is_not(None), QuoteVersion.accepted_at.is_not(None),
               QuoteVersion.declined_at.is_not(None))


async def _deletable_draft_ids(session, user, rows):
    from app.modules.order.jst_order_store import JstOrder

    candidates = [row.id for row in rows if row.status == "draft" and not row.in_archive
                  and ("admin" in user.roles or row.owner_id == user.id)]
    if not candidates or not user.has("quote:manage"):
        return set()
    versions = select(QuoteVersion.id).where(QuoteVersion.quote_id == Quote.id).correlate(Quote)
    return set((await session.scalars(select(Quote.id).where(
        Quote.id.in_(candidates),
        ~select(QuoteVersion.id).where(QuoteVersion.quote_id == Quote.id, _has_customer_evidence()).exists(),
        ~select(SalesOrder.id).where(or_(
            SalesOrder.quote_id == Quote.id, SalesOrder.quote_version_id.in_(versions),
        )).exists(),
        ~select(JstOrder.order_id).where(JstOrder.quote_version_id.in_(versions)).exists(),
    ))).all())


async def _deletable_archive_ids(session, user, rows):
    from app.core.audit import AuditLog
    from app.modules.order.jst_order_store import JstOrder
    from .jst_order_submit import CANCELLED, CANCEL_STATUSES, RESERVED, REVIEW, VERIFIED

    ids = {row.id for row in rows if row.in_archive}
    if not ids or "admin" not in user.roles or not user.has("quote:manage"):
        return set()
    versions = select(QuoteVersion.id).where(QuoteVersion.quote_id == Quote.id).correlate(Quote)
    # 所有版本均需核对。状态缺失、提交待回查均按未取消处理。
    eligible = set((await session.scalars(select(Quote.id).where(
        Quote.id.in_(ids), ~svc.archive_removed(),
        ~select(SalesOrder.id).where(
            or_(SalesOrder.quote_id == Quote.id, SalesOrder.quote_version_id.in_(versions)),
            func.coalesce(SalesOrder.status, "") != "cancelled",
        ).exists(),
        ~select(JstOrder.order_id).where(
            JstOrder.quote_version_id.in_(versions),
            func.coalesce(JstOrder.q_status, "").not_in(CANCEL_STATUSES),
        ).exists(),
    ))).all())
    # 聚水潭订单同步前也可能已有提交回执。每次重下都有独立提交编号。
    events = await session.execute(select(AuditLog.business_id, AuditLog.action, AuditLog.after_data).where(
        AuditLog.business_type == "quote", AuditLog.business_id.in_(eligible),
        AuditLog.action.in_((RESERVED, REVIEW, VERIFIED, CANCELLED)),
    ).order_by(AuditLog.id.desc()))
    seen = set()
    for qid, action, data in events:
        ref = (data or {}).get("so_id")
        if not ref or ((qid, ref) not in seen and (action != CANCELLED or not data.get("order_id"))):
            eligible.discard(qid)
        seen.add((qid, ref))
    return eligible


@router.post("/quotes/archive-delete")
async def delete_archived_quotes(
    payload: QuoteBatchDelete, request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    if "admin" not in user.roles:
        raise AppError(ErrorCode.FORBIDDEN, "仅管理员可删除归档报价", 403)
    rows = [await svc.get_visible_quote(session, user, qid, for_update=True)
            for qid in sorted(set(payload.ids))]
    eligible = await _deletable_archive_ids(session, user, rows)
    for row in rows:
        if row.id not in eligible:
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED,
                           f"{row.quote_no} 未归档或仍有未取消、待核实的订单，未执行删除", 409)
    for row in rows:
        row.archived = True
        await write_audit(session, operator_id=user.id, action="archive_delete", business_type="quote",
                          business_id=row.id, before=svc.serialize_quote(row),
                          after={"quote_no": row.quote_no, "removed": True}, ip=client_ip(request))
    await session.commit()
    return ok({"deleted_count": len(rows)})


@router.post("/quotes/batch-delete")
async def batch_delete_quotes(
    payload: QuoteBatchDelete,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    # Validate the whole selection under locks before writing any deletion.
    rows = [await svc.get_visible_quote(session, user, qid, for_update=True)
            for qid in sorted(set(payload.ids))]
    for row in rows:
        try:
            await _check_quote_deletion(session, user, row)
        except AppError as exc:
            raise AppError(exc.code, f"{row.quote_no} 无法删除，{exc.message}", exc.http_status) from exc
    for row in rows:
        await _soft_delete_quote(session, user, row, request)
    await session.commit()
    return ok({"deleted_count": len(rows)})


@router.delete("/quotes/{quote_id}")
async def delete_quote(
    quote_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """删除报价单（软删）。

    已转订单的报价不能删：订单与报价是追溯关系，删了报价会让订单
    失去来源。其余情况软删，历史版本与审计都保留。
    """
    quote = await svc.get_visible_quote(session, user, quote_id, for_update=True)
    await _check_quote_deletion(session, user, quote)
    await _soft_delete_quote(session, user, quote, request)
    await session.commit()
    return ok(None, "报价单已删除")


async def _check_quote_deletion(session, user, quote):
    order_id = (
        await session.execute(
            select(SalesOrder.id).where(SalesOrder.quote_id == quote.id)
        )
    ).scalars().first()
    if order_id is not None:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"该报价已转成订单（id={order_id}），不能删除",
        )
    # 2026-11-25 主人拍板：已发送/已接受/已作废只能作废保留，不能删除
    if quote.status in ("sent", "accepted", "declined", "voided"):
        message = (
            "客户已拒绝的报价不能删除（需要保留对客证据）"
            if quote.status == "declined"
            else "已发送、已接受或已作废的报价不能删除（需要保留对客证据）；"
            "如需终止，请使用「作废报价」并填写原因"
        )
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, message, 422)
    # 仅看当前状态会被“新建版本”绕过：V1 已发送/已被客户接受或拒绝，
    # 新建 V2 会把 quote.status 改回 draft，再删整单就会把 V1 的对客证据一起藏掉。
    # 删除前必须把该报价的所有版本翻一遍，任意一版有对客时间戳都拒绝。
    version_with_customer_evidence = (
        await session.execute(
            select(QuoteVersion.id)
            .where(
                QuoteVersion.quote_id == quote.id,
                _has_customer_evidence(),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if version_with_customer_evidence is not None:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "该报价的历史版本已发送、被客户接受或拒绝，不能删除（需要保留对客证据）",
            422,
        )
    if quote.status != "draft" or quote.in_archive:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "仅可删除未归档的草稿", 422)
    if "admin" not in user.roles and quote.owner_id != user.id:
        raise AppError(ErrorCode.DATA_SCOPE_DENIED, "仅可删除自己负责的草稿", 403)
    from app.modules.order.jst_order_store import JstOrder
    versions = select(QuoteVersion.id).where(QuoteVersion.quote_id == quote.id)
    if (await session.scalar(select(JstOrder.order_id).where(JstOrder.quote_version_id.in_(versions)).limit(1)) is not None
            or await session.scalar(select(SalesOrder.id).where(SalesOrder.quote_version_id.in_(versions)).limit(1)) is not None):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该报价已关联订单，不能删除", 422)


async def _soft_delete_quote(session, user, quote, request):
    before = svc.serialize_quote(quote)
    quote.deleted_at = datetime.now(UTC)
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="quote",
        business_id=quote.id,
        before=before,
        ip=client_ip(request),
    )


@router.post("/quotes/{quote_id}/void")
async def void_quote(
    quote_id: int,
    payload: QuoteVoid,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """作废已发送/已接受的报价（保留记录，不能删除）。

    草稿等内部状态直接删除即可；已转订单的报价不能作废（订单依赖它作追溯来源）。
    """
    reason = (payload.reason or "").strip()
    if not reason:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "请填写作废原因", 422)
    quote = await svc.get_visible_quote(session, user, quote_id, for_update=True)
    await svc.ensure_quote_voidable(session, quote)
    before = svc.serialize_quote(quote)
    quote.status = "voided"
    await write_audit(
        session,
        operator_id=user.id,
        action="void",
        business_type="quote",
        business_id=quote.id,
        before=before,
        after={"status": "voided", "reason": reason},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_quote(quote), "报价已作废（记录保留）")


@router.get("/quotes/{quote_id}/followups")
async def quote_followups(
    quote_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """该报价单相关的跟进记录（03-API §20）。

    "报了价之后客户有没有回音" —— 跟进记录里 `quote_id` 指向这一单的那些。
    """
    from app.modules.followup.model import FollowUp

    await svc.get_visible_quote(session, user, quote_id)
    stmt = (
        select(FollowUp)
        .where(FollowUp.quote_id == quote_id)
        .order_by(FollowUp.id.desc())
    )
    rows, total = await paginate(session, stmt, page, page_size)
    return ok(
        page_data(
            [
                {
                    "id": row.id,
                    "customer_id": row.customer_id,
                    "contact_id": row.contact_id,
                    "followup_type": row.followup_type,
                    "content": row.content,
                    "customer_feedback": row.customer_feedback,
                    "next_action": row.next_action,
                    "task_due_at": row.planned_at,
                    "exemption_reason": row.exemption_reason,
                    "next_task_id": row.next_task_id,
                    "owner_id": row.owner_id,
                    "created_at": row.created_at,
                }
                for row in rows
            ],
            total,
            page,
            page_size,
        )
    )


@router.get("/quotes/{quote_id}/send-logs")
async def quote_send_logs(
    quote_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """整张报价单的发送记录（03-API §20）。

    与 `/quote-versions/{id}/send-logs` 的区别：那个只看一版，
    这个跨所有版本 —— "这张报价到底发过几次、发给谁"要看这个。
    """
    await svc.get_visible_quote(session, user, quote_id)
    rows = (
        await session.execute(
            select(QuoteSendLog, QuoteVersion.version_no)
            .join(QuoteVersion, QuoteVersion.id == QuoteSendLog.quote_version_id)
            .where(QuoteVersion.quote_id == quote_id)
            .order_by(QuoteSendLog.id.desc())
        )
    ).all()
    return ok(
        [
            {
                "id": log.id,
                "version_id": log.quote_version_id,
                "version_no": version_no,
                "channel": log.channel,
                "receiver": log.receiver,
                "status": log.status,
                "sent_at": log.sent_at,
                "error_message": log.error_message,
            }
            for log, version_no in rows
        ]
    )


@router.get("/quotes/{quote_id}/approval-history")
async def quote_approval_history(
    quote_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """整张报价单的审批历史（03-API §20）。

    按版本聚合，每版给审批实例 + 处理记录 —— "这单被谁卡过、为什么"
    一次看全，不用逐版点进去。
    """
    await svc.get_visible_quote(session, user, quote_id)
    versions = (
        await session.execute(
            select(QuoteVersion)
            .where(QuoteVersion.quote_id == quote_id)
            .order_by(QuoteVersion.version_no.asc())
        )
    ).scalars().all()

    history = []
    for version in versions:
        instance = await svc.latest_approval(session, version.id)
        if instance is None:
            continue
        records = await svc.approval_records(session, instance.id)
        history.append(
            {
                "version_id": version.id,
                "version_no": version.version_no,
                "approval_status": version.approval_status,
                "submitted_at": version.submitted_at,
                "approved_at": version.approved_at,
                "instance": {
                    "id": instance.id,
                    "status": instance.status,
                    "current_node": instance.current_node,
                    "summary": strip_approval_summary(instance.summary, can_see_cost=_can_see_cost(user)),
                    "created_at": instance.created_at,
                    "finished_at": instance.finished_at,
                    "records": records,
                },
            }
        )
    return ok(history)


def _can_see_cost(user: CurrentUser) -> bool:
    """这份报价能不能看到**公司内部成本口径**的字段（含由它推出的利润/底价）。

    判据与查价/核价/价格中心完全一致：`price:manage`。
    从前报价详情、明细列表、PDF 导出都无条件返回成本，而查价那边已经隐藏 ——
    同一个用户、同一条数据，两个入口两种口径（issue #5）。
    """
    return user.has("price:manage")


@router.post("/quotes/{quote_id}/clone")
async def clone_quote(
    quote_id: int,
    payload: QuoteClone,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """复制报价单（03-API §20）。

    复制的是**报价内容**，不是它的审批结论：新报价是草稿、
    版本状态重置为未提交、不带发送记录。审批通过/已发送是上一单的事实。
    """
    source = await svc.get_visible_quote(session, user, quote_id)
    target_customer_id = payload.customer_id or source.customer_id
    target_owner_id = payload.owner_id if payload.owner_id is not None else user.id
    if payload.customer_id is not None:
        if await session.get(Customer, payload.customer_id) is None:
            raise AppError(ErrorCode.NOT_FOUND, f"客户 id={payload.customer_id} 不存在", 404)
    if payload.owner_id is not None:
        await _require_quote_recipient(session, payload.owner_id, target_customer_id)

    # 币种沿用源报价当前版本的快照；汇率不复制（汇率是时点数据，
    # 复制一个旧汇率会让新报价按过期汇率算，比让它重新解析更危险）。
    source_version = (
        await session.get(QuoteVersion, source.current_version_id)
        if source.current_version_id
        else None
    )
    source_currency = source_version.currency if source_version else "CNY"
    source_items = await svc.version_items(session, source_version.id) if payload.copy_items and source_version else []
    if any(item.inquiry_id is not None for item in source_items):
        raise AppError(ErrorCode.DUPLICATE_CONVERT, "来源报价已包含定制询价，请在原报价中新建版本", 409)

    from app.modules.product.service import cleared_code_ids
    if await cleared_code_ids(session, (item.sku_id for item in source_items)):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "原报价包含已删除的商品编码，请重新选择商品", 409)

    if target_owner_id is not None and (payload.owner_id is not None or target_customer_id != source.customer_id):
        if target_customer_id != source.customer_id:
            await customer_service.get_visible_customer(session, user, target_customer_id)
        await _require_quote_recipient(session, target_owner_id, target_customer_id)
    # §8.14：主数据未确认只提示、不阻断
    unconfirmed_master: set[str] = set()
    created = await svc.create_quote(
        session,
        user=user,
        opportunity=None,
        enforce_opportunity=False,
        customer_id=payload.customer_id or source.customer_id,
        contact_id=payload.contact_id if payload.contact_id is not None else source.contact_id,
        currency=source_currency,
        exchange_rate=None,
        owner_id=target_owner_id,
        valid_until=payload.valid_until or source.valid_until,
        payment_terms=source_version.payment_terms if source_version else None,
        delivery_terms=source_version.delivery_terms if source_version else None,
        remark=payload.remark or f"由报价 {source.quote_no} 复制",
        unconfirmed_out=unconfirmed_master,
    )
    new_quote = created["_quote"]
    new_quote.opportunity_id = None
    new_quote.owner_id = target_owner_id

    copied_items = 0
    if payload.copy_items and source.current_version_id:
        new_version = created["_version"]
        for item in source_items:
            session.add(
                QuoteItem(
                    quote_version_id=new_version.id,
                    opportunity_item_id=None,
                    sku_id=item.sku_id,
                    # 复制必须与 create_version 完全对齐，少一个字段就是一条断链：
                    # 这里曾漏 inquiry_id/inquiry_no_snapshot（定制件失去溯源）、
                    # price_source/customer_level_snapshot（漂移检测把系统价当人工价）、
                    # tax_refund_snapshot/profit_with_refund_snapshot（外币单复制后
                    # 退税利润丢失）。2026-09-30 复核补齐。
                    inquiry_id=item.inquiry_id,
                    inquiry_no_snapshot=item.inquiry_no_snapshot,
                    sku_code_snapshot=item.sku_code_snapshot,
                    sku_name_snapshot=item.sku_name_snapshot,
                    spec_snapshot=item.spec_snapshot,
                    # 单位快照同样要复制（§8.7）：少一个字段就是一条断链
                    unit_snapshot=item.unit_snapshot,
                    # §8.14：主数据版本号也要复制 —— 明细内容原样搬过来，追溯口径不变
                    master_version_no=item.master_version_no,
                    quantity=item.quantity,
                    cost_snapshot=item.cost_snapshot,
                    cost_complete_snapshot=item.cost_complete_snapshot,
                    cost_present_snapshot=item.cost_present_snapshot,
                    package_cost_snapshot=item.package_cost_snapshot,
                    logistics_cost_snapshot=item.logistics_cost_snapshot,
                    standard_price_snapshot=item.standard_price_snapshot,
                    recommended_price_snapshot=item.recommended_price_snapshot,
                    minimum_price_snapshot=item.minimum_price_snapshot,
                    quoted_price=item.quoted_price,
                    profit_snapshot=item.profit_snapshot,
                    profit_rate_snapshot=item.profit_rate_snapshot,
                    price_source=item.price_source,
                    customer_level_snapshot=item.customer_level_snapshot,
                    tax_refund_snapshot=item.tax_refund_snapshot,
                    profit_with_refund_snapshot=item.profit_with_refund_snapshot,
                    approval_required=item.approval_required,
                    approval_reason=item.approval_reason,
                    remark=item.remark,
                )
            )
            copied_items += 1
        # 保留已有费用行，缺省运费不补零。
        await session.flush()
        await svc.copy_version_charges(
            session, source_id=source.current_version_id, target_version=new_version
        )
        await session.flush()
        # 复制过来的快照是**按源报价口径**算的，而复制出的是新报价（当前口径）。
        # 不重算就会照抄旧利润（审查实测：单价 100、成本 80，复制后利润仍是 15，
        # 正确应为 20）。与 `service.create_version` 用**同一个**函数，
        # 保证"建立新版"与"复制报价"两个入口口径一致 —— 上一版我只接了前者，
        # 漏了这里（审查 2026-10-09 第二次指出）。
        for copied in await svc.version_items(session, new_version.id):
            await svc.apply_current_basis_to_item(
                session, copied, new_version, user=user
            )
        await session.flush()
        await svc.recalc_version(session, new_version)

    await write_audit(
        session,
        operator_id=user.id,
        action="clone",
        business_type="quote",
        business_id=new_quote.id,
        before={"source_quote_id": source.id},
        after={"copied_items": copied_items},
        ip=client_ip(request),
    )
    await session.commit()
    clone_message = f"已从 {source.quote_no} 复制出 {new_quote.quote_no}"
    if unconfirmed_master:
        clone_message += (
            "；主数据提醒："
            + "；".join(sorted(unconfirmed_master))
            + "（本次按本地值报价）"
        )
    return ok(
        _with_master_warnings(
            {
                "quote_id": new_quote.id,
                "quote_no": new_quote.quote_no,
                "version_id": created["_version"].id,
                "copied_items": copied_items,
                "source_quote_id": source.id,
            },
            unconfirmed_master,
        ),
        clone_message,
    )


# ---------------------------------------------------------------- 价格刷新（A09 后半）

@router.get("/quote-versions/{version_id}/price-drift")
async def price_drift(
    version_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """草稿版本"价格已有更新"检测（方案 §5/A09）。

    只读：逐明细按当前条件重查适用价，与快照拟报价比对。
    """
    version = await svc.get_visible_version(session, user, version_id)
    return ok(await svc.price_drift(session, version=version))


@router.get("/quote-versions/{version_id}/master-refresh-preview")
async def master_refresh_preview(
    version_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """Preview updates from the saved product catalog without changing the quote."""
    from app.modules.product import master as master_svc

    version = await svc.get_visible_version(session, user, version_id)
    items = await svc.version_items(session, version.id)
    preview = await master_svc.quote_master_refresh_preview(
        session, version=version, items=items
    )
    sent = version.sent_at is not None
    submitted = version.approval_status in ("pending", "approved")
    preview["sent"] = sent
    preview["refreshable"] = not (sent or submitted)
    if sent:
        preview["blocked_reason"] = (
            "这一版已经发给客户了，内容是对客承诺，不能刷新 —— "
            "请「新建版本」后再刷新"
        )
    elif submitted:
        preview["blocked_reason"] = (
            "这一版已提交审批，不能直接刷新 —— 请「新建版本」后再刷新"
        )
    return ok(preview)


@router.post("/quote-versions/{version_id}/link-master")
async def link_master(
    version_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """Update an editable quote from the saved product catalog."""
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    sent = version.sent_at is not None
    submitted = version.approval_status in ("pending", "approved")
    if sent or submitted:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "这一版已经发给客户或已提交审批，内容不能改 —— 请「新建版本」后再刷新商品资料",
            422,
        )
    result = await svc.link_master_only(session, version=version)
    await write_audit(
        session,
        operator_id=user.id,
        action="quote_link_master",
        business_type="quote",
        business_id=version.quote_id,
        after=result,
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, result["message"])


@router.post("/quote-versions/{version_id}/cost-refresh")
async def cost_refresh(
    version_id: int, request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    await svc.ensure_version_editable(version)
    result = await svc.refresh_cost_snapshots(session, version=version, user=user)
    await write_audit(session, operator_id=user.id, action="cost_refresh",
                      business_type="quote", business_id=version.quote_id,
                      after={"version_id": version.id, **result}, ip=client_ip(request))
    await session.commit()
    return ok(result, "草稿成本已更新，报价单价未改变")


@router.post("/quote-versions/{version_id}/price-refresh")
async def price_refresh(
    version_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """把系统带价的明细刷新到当前适用价（仅草稿可刷；手工价明细不覆盖）。"""
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    await svc.ensure_version_editable(version)
    quote = await svc.get_visible_quote(session, user, version.quote_id)

    result = await svc.refresh_prices(session, version=version, user=user)
    await write_audit(
        session,
        operator_id=user.id,
        action="price_refresh",
        business_type="quote",
        business_id=quote.id,
        after=result,
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, f"已刷新 {result['refreshed']} 条明细（手工价 {result['skipped']} 条未动）")


@router.get("/quotes/{quote_id}/version-comparison")
async def compare_versions(
    quote_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """报价多方案对比（What-if）：逐版本汇总 + 与上一版的差异明细。"""
    quote = await svc.get_visible_quote(session, user, quote_id)
    payload = await svc.version_comparison(session, quote_id, viewer_id=user.id,
                                           fallback_creator=quote.created_by or quote.owner_id)
    # 成本与毛利只给价格管理员（第七批 P1-4）：本接口只要求 quote:view，
    # 不裁剪的话普通销售能直接读到完整成本、单位成本、利润与毛利率，
    # 与核价接口的脱敏口径不一致。
    if not user.has("price:manage"):
        svc.strip_comparison_cost(payload)
    return ok(payload)


@router.post("/quotes/{quote_id}/versions")
async def create_version(
    quote_id: int,
    request: Request,
    confirm: bool = False,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """新建版本：复制上一版全部明细与费用，旧版本原样保留、不可覆盖。

    复制逻辑在 `svc.create_version`，与 Agent 工具 `create_quote_version` 共用。

    ⚠️ **必须先确认**（审查 2026-10-10）：这个按钮点一下不只是"多一份草稿"，
    它还会**切换当前版本、把报价状态改回草稿、并自动结束旧版还在走的审批流程**，
    而系统里**没有**"撤销新版本、恢复上述状态"的入口。所以不带 `confirm=True`
    时这里直接拒，并把"点了会怎样"讲清楚 —— 前端拿它当确认弹窗的正文。
    """
    quote = await svc.get_visible_quote(session, user, quote_id)
    if not confirm:
        from app.core.confirmation import confirmation_message

        await order_service.ensure_no_active_order_for_quote(session, quote.id, user=user)
        await svc.ensure_no_live_jst_submission(session, quote.id)
        # ⚠️ 下面这段查库**只是为了把提示写具体**（"基于 V2 创建 V3""会结束 V2 的待审批"）。
        # 它查不动时**不该**把用户挡在门外：确认这件事情本身照样要做，
        # 只是文案退回通用版。从前这里直接冒泡 → 500「服务器内部错误」，
        # 用户点了按钮只看到一句"稍后重试"，而这个动作其实完全没执行。
        #
        # 顺带把完整栈记进后端日志：CI 只 `tail -n 80 /tmp/backend.log`，
        # 冒泡的 traceback 会被后面别的套件输出挤掉，等于没有现场（为此白查了好几轮）。
        try:
            latest = await svc.latest_version(session, quote_id=quote.id)
            pending = await svc.versions_with_pending_approval(session, quote_id=quote.id)
        except Exception:  # noqa: BLE001
            logger.exception("组装新建版本确认文案失败，退回通用文案 quote_id=%s", quote_id)
            raise AppError(
                ErrorCode.CONFIRM_REQUIRED,
                confirmation_message(
                    action="新建报价版本",
                    detail=(
                        "会复制最新版、切换为当前草稿、把报价状态改回草稿，"
                        "并结束旧版还在走的审批；历史资料保留，但**没有撤销入口**"
                    ),
                ),
                422,
            )
        if latest is None:
            raise AppError(ErrorCode.NOT_FOUND, "报价单没有版本", 404)
        # ⚠️ **不要把最新版排除掉**：`close_superseded_approvals` 会结束
        # 除新版本之外**所有**版本的待审批 —— 包括正在跑审批的最新版自己
        # （"V2 审批中，我又做了 V3"正是最常见的场景）。
        # 排除最新版的话，最该被点名的那一版反而不会出现在提示里（我踩过）。
        parts = [
            f"将基于当前最新版 V{latest.version_no} 创建 V{latest.version_no + 1}，"
            "并切换为当前草稿",
            "报价状态会改回草稿",
        ]
        if pending:
            parts.append(
                "旧版 V"
                + "、V".join(str(no) for _id, no in pending)
                + " 的待审批流程将结束"
            )
        parts.append("历史资料保留，但**没有撤销入口**")
        raise AppError(
            ErrorCode.CONFIRM_REQUIRED,
            confirmation_message(action="新建报价版本", detail="；".join(parts)),
            422,
        )

    from app.core import idempotency

    request_key = idempotency.request_key_from(request)
    reservation = None
    if request_key:
        reservation = await idempotency.reserve(
            session,
            user_id=user.id,
            action="quote:create_version",
            request_key=request_key,
            payload={"quote_id": quote_id},
            result_type="quote_version",
        )
        if reservation.should_replay:
            return ok(reservation.replay_payload, "已找回上次创建的报价版本")

    version = await svc.create_version(session, quote=quote, user=user)

    await write_audit(
        session,
        operator_id=user.id,
        action="create_version",
        business_type="quote",
        business_id=quote.id,
        after={"version_no": version.version_no},
        ip=client_ip(request),
    )
    body = svc.serialize_version(version)
    if reservation is not None:
        await idempotency.complete(session, reservation, result_payload=body, result_id=version.id)
    await session.commit()
    return ok(body, f"已创建 V{version.version_no}")


@router.get("/quote-versions/{version_id}")
async def get_version(
    version_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    version = await svc.get_visible_version(session, user, version_id)
    items = await svc.version_items(session, version_id)
    charges = await svc.version_charges(session, version_id)
    instance = await svc.latest_approval(session, version_id)
    records = await svc.approval_records(session, instance.id) if instance else []
    company_freight = sum(
        (charge.company_freight for charge in charges
         if svc.is_logistics_charge(charge) and charge.freight_payer == "company"
         and charge.company_freight is not None), Decimal(0)
    )
    includes_freight = svc.version_logistics_in_base_cost(version)
    product_cost = sum(
        (svc.item_unit_product_cost(i, includes_freight=includes_freight) * i.quantity for i in items),
        Decimal(0),
    )
    included_tax = (version.invoice_tax_amount or Decimal(0)) if version.price_includes_tax else Decimal(0)
    total_profit = version.subtotal_amount - included_tax - company_freight - product_cost
    quote = await session.get(Quote, version.quote_id)
    ctx = await _quote_context(session, [quote]) if quote else None
    cost_problems = svc.item_cost_problems(items)
    order = await order_service.active_order_for_quote(session, version.quote_id)
    cancelled_order_id = None if order is not None else (await session.execute(
        select(SalesOrder.id).where(SalesOrder.quote_version_id == version_id, SalesOrder.status == "cancelled")
    )).scalar_one_or_none()
    jst_orders = await jst_order_submit.order_progress(session, {version.quote_id: version_id})
    cancellations = await jst_order_submit.cancelled_orders(session, version.quote_id, version_id)
    body = {
        "cancelled_jst_orders": cancellations,
        "cancelled_jst_order_id": cancellations[0]["order_id"] if cancellations else None,
        "submitted_jst_order_id": jst_orders.get(version.quote_id, (None, None))[0],
        "order_progress": jst_orders.get(version.quote_id, (None, None))[1],
        "has_active_order": order is not None,
        "has_order_history": (
            order is not None or cancelled_order_id is not None
            or await svc.linked_order_id(session, version.quote_id) is not None
        ),
        "active_order": await order_service.quote_order_reference(session, user, order) if order is not None else None,
        "version_order_cancelled": cancelled_order_id is not None,
        # ⚠️ 整单利润**也要按权限裁剪**（2026-10-14 审查修，实测泄露）。
        #
        # 同一份响应里逐条明细走 `serialize_item(can_see_cost=_can_see_cost(user))`，
        # 无 `price:manage` 时 `_COST_ONLY_ITEM_FIELDS` 把 `profit_snapshot` /
        # `minimum_price_snapshot` 全置 None；但这里把**整单** `Σ(单件利润×数量)`
        # 无条件下发 —— 实测：张三（无 `price:manage`）看自己建的报价，
        # 明细 `profit_snapshot=None`，而 `version.total_profit=48000`，
        # 配上同样可见的 `subtotal_amount=60000` 就能直接反推成本 12000。
        # 这正是 `_COST_ONLY_ITEM_FIELDS` 的注释要防的"只隐成本等于没隐"。
        # 同模块另两个出口本来就有这道闸：`strip_comparison_cost`（版本对比）
        # 与 `serialize_item`（明细），只有这里漏了。
        "version": svc.serialize_version(
            version, total_profit if _can_see_cost(user) and not cost_problems else None
        ),
            # 金额汇总由**后端**算好给前端（2026-10-09）：货款 / 运费 / 其他费用 /
            # 优惠 / 应付合计。页面、对客文件、订单共用这一份公式，
            # 不让前端再实现一套（两套公式迟早对不上，而这里对不上就是钱对不上）。
            "summary": svc.amount_summary(version),
            "quote": (
                {
                    **svc.serialize_quote(
                        quote,
                        version=version,
                        customer_name=ctx["customers"].get(quote.customer_id),
                        owner_name=ctx["owners"].get(quote.owner_id) if quote.owner_id else None,
                        opportunity_title=(
                            ctx["titles"].get(quote.opportunity_id) if quote.opportunity_id else None
                        ),
                    ),
                    "sandbox_order_enabled": not version.distribution_pricing and _can_preview_sandbox_order(quote, user),
                }
                if quote
                else None
            ),
            "items": [
                {**svc.serialize_item(item, can_see_cost=_can_see_cost(user)), **_invoice_item_fields(version, item)}
                for item in items
            ],
            "charges": [
                {**svc.serialize_charge(charge, internal=True), "type_label": CHARGE_LABEL.get(charge.charge_type)}
                for charge in charges
            ],
            "approval": (
                {
                    "id": instance.id,
                    "status": instance.status,
                    "current_node": instance.current_node,
                    "applicant_id": instance.applicant_id,
                    "summary": strip_approval_summary(instance.summary, can_see_cost=_can_see_cost(user)),
                    "created_at": instance.created_at,
                    "finished_at": instance.finished_at,
                    "records": records,
                }
                if instance
                else None
            ),
    }
    # 详情持续提示报价明细缺少的商品字段。
    master_problems = [] if version.sent_at is not None else await svc.master_confirmation_problems(
        session, version_id=version_id
    )
    # 缺运费只影响正式下单，不能拦住价格审批。
    if not version.distribution_pricing:
        body["order_freight_reason"] = svc.order_freight_reason(charges)
    body["freight_unconfirmed_reason"] = svc.quote_freight_unconfirmed_reason(charges, version)
    body["freight_info"] = svc.internal_freight_info(charges)
    body["cost_problems"] = cost_problems
    if (
        quote and quote.status == "draft" and quote.current_version_id == version.id
        and version.approval_status == "not_submitted" and not version.distribution_pricing
        and items and not cost_problems and user.has("quote:manage")
    ):
        # 按当前操作者和整单优惠重判。底价沿用成本查看权限。
        try:
            assessment = await svc.assess_quote_prices(
                session, quote=quote, version=version, items=items, user_roles=user.roles,
            )
        except AppError as exc:
            body["price_review"] = {"blocked_reason": exc.message}
        else:
            body["price_review"] = {"requires_approval": bool(assessment.offending)}
            for row in body["items"]:
                required = row["id"] in assessment.item_reasons
                row["approval_required"] = required
                row["approval_reason"] = "超出当前价格权限" if required else None
                floor = assessment.floors.get(row["id"])
                if floor is not None and _can_see_cost(user):
                    row["review_floor"] = format(floor, "f")
    return ok(_with_master_warnings(body, set(master_problems)))


@router.patch("/quote-versions/{version_id}")
async def update_version(
    version_id: int,
    payload: QuoteVersionUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    await svc.ensure_version_editable(version)
    data = payload.model_dump(exclude_unset=True)
    if data.get("distribution_pricing", version.distribution_pricing):
        if not version.distribution_pricing:
            svc.ensure_distribution_freight(await svc.version_charges(session, version_id))
        data["delivery_terms"] = svc.DISTRIBUTION_TERMS
    elif version.distribution_pricing:
        charges = await svc.version_charges(session, version_id)
        company = any(svc.is_logistics_charge(c) and c.freight_payer == "company" for c in charges)
        data["delivery_terms"] = svc.COMPANY_DELIVERY_TERMS if company else settings_service.DEFAULT_DELIVERY_TERMS
    valid_until = data.pop("valid_until", None)
    for field, value in data.items():
        setattr(version, field, value)
    if valid_until is not None:
        quote = await svc.get_visible_quote(session, user, version.quote_id)
        # §8.7 复审（第三轮）修的两个毛病：
        #
        # ① **本版快照也要跟着改**。原来只写主单，于是"主单 2027-01-01、
        #    版本快照与 PDF/BizDoc 还是 2026-12-01" —— 业务判断（发送/过期读主单）
        #    和印给客户的文件对不上。快照是这一版对客有效期的唯一依据。
        # ② **只有当前版本才动主单**。主单的 `valid_until` 语义是"当前版本的
        #    对客有效期"；编辑一个**历史草稿版**时若顺手改主单，等于把另一个
        #    版本（以及正在生效的那一版）的有效期改掉了。
        if quote.current_version_id == version.id:
            quote.valid_until = valid_until
        version.valid_until_snapshot = valid_until
        data["valid_until_snapshot"] = valid_until.isoformat()
    await write_audit(
        session,
        operator_id=user.id,
        action="update_version",
        business_type="quote",
        business_id=version.quote_id,
        after=data,
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_version(version), "已保存")


@router.post("/quote-versions/{version_id}/items/batch")
async def set_items(
    version_id: int,
    items: list[QuoteItemInput],
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """整版替换明细：报价明细按 SKU 逐条计算并落快照。"""
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    await svc.ensure_version_editable(version)
    quote = await svc.get_visible_quote(session, user, version.quote_id)

    # 先把归属校验完，再删旧明细：被拒的整版替换不能把原明细清掉。
    existing = await svc.version_items(session, version_id)
    existing_refs = frozenset(item.opportunity_item_id for item in existing if item.opportunity_item_id is not None)
    for source_id in sorted({item.opportunity_item_id for item in items if item.opportunity_item_id is not None}):
        await _ensure_opportunity_item_same_customer(session, source_id, quote=quote, existing_refs=existing_refs)
    await _lock_quote_inquiries(session, user, quote.id, {item.inquiry_id for item in items if item.inquiry_id is not None})
    for item in existing:
        await session.delete(item)
    await session.flush()

    moq_warnings: list[str] = []
    # §8.14：这几条 SKU 的关键字段主数据还没人工确认 —— 只提示，不阻断报价
    unconfirmed_master: set[str] = set()
    for payload in items:
        item = await svc.build_item_snapshot(
            session,
            version=version,
            sku_id=payload.sku_id,
            quantity=payload.quantity,
            customer_id=quote.customer_id,
            quoted_price=payload.quoted_price,
            logistics_cost=payload.logistics_cost,
            opportunity_item_id=payload.opportunity_item_id,
            spec_snapshot=payload.spec_snapshot,
            remark=payload.remark,
            role_codes=user.roles,
            # 定制项（场景09）：无 SKU 时按需求编号 + 人工核价成本落快照
            inquiry_id=payload.inquiry_id,
            item_name=payload.item_name,
            unit_cost=payload.unit_cost,
            unconfirmed_out=unconfirmed_master,
        )
        session.add(item)
        hint = await svc.moq_warning(session, payload.sku_id, payload.quantity)
        if hint:
            moq_warnings.append(hint)
    await session.flush()
    await svc.recalc_version(session, version)
    await write_audit(
        session,
        operator_id=user.id,
        action="set_items",
        business_type="quote",
        business_id=quote.id,
        after={"count": len(items)},
        ip=client_ip(request),
    )
    await session.commit()
    message = "报价明细已保存"
    if moq_warnings:
        message += "；注意：" + "；".join(moq_warnings)
    if unconfirmed_master:
        message += (
            "；主数据提醒："
            + "；".join(sorted(unconfirmed_master))
            + "（本次按本地值报价，确认后请重新生成明细）"
        )
    return ok(
        _with_master_warnings(svc.serialize_version(version), unconfirmed_master), message
    )


async def get_item_opportunity_source(
    item_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.opportunity import service as opportunity_service

    if "admin" not in user.roles and not user.has("opportunity:view"):
        raise AppError(ErrorCode.FORBIDDEN, "需要商机查看权限", 403)
    item = await session.get(QuoteItem, item_id)
    if item is None:
        raise AppError(ErrorCode.NOT_FOUND, "报价明细不存在", 404)
    version = await svc.get_visible_version(session, user, item.quote_version_id)
    quote = await svc.get_visible_quote(session, user, version.quote_id)
    source = await session.get(OpportunityItem, item.opportunity_item_id) if item.opportunity_item_id else None
    if source is None:
        raise AppError(ErrorCode.NOT_FOUND, "原商机需求已无法查到", 404)
    opportunity = await opportunity_service.get_visible_opportunity(session, user, source.opportunity_id)
    if opportunity.customer_id != quote.customer_id:
        raise AppError(ErrorCode.NOT_FOUND, "原商机需求已无法查到", 404)
    return ok({
        "opportunity_title": opportunity.title,
        "archived": source.archived_at is not None,
        "specification": source.specification,
        "quantity": format(source.quantity, "f"),
        "target_price": format(source.target_price, "f") if source.target_price is not None else None,
        "delivery_date": source.delivery_date,
        "package_requirement": source.package_requirement,
        "color": source.color,
        "destination": source.destination,
        "remark": source.remark,
    })


@router.patch("/quote-items/{item_id}")
async def update_item(
    item_id: int,
    payload: QuoteItemUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    probe = await session.get(QuoteItem, item_id)
    if probe is None:
        raise AppError(ErrorCode.NOT_FOUND, "报价明细不存在", 404)
    version = await svc.get_visible_version(session, user, probe.quote_version_id, for_update=True)
    await svc.ensure_version_editable(version)
    quote = await svc.get_visible_quote(session, user, version.quote_id)
    # 锁内**强制重读**这条明细（第二轮审查 P1，2026-10-12）：上面那次读发生在锁之前，
    # 等待锁的这段时间里并发的另一个请求可能已经改过它；沿用旧对象会让下面的
    # 校验、快照重建和重算全部基于过期值。
    item = await svc.reload_locked_child(
        session, QuoteItem, item_id, version_id=version.id, label="报价明细"
    )

    data = payload.model_dump(exclude_unset=True)
    quantity = data.get("quantity", item.quantity)
    price = data.get("quoted_price", item.quoted_price)
    old_price = item.quoted_price
    # B01-10：审计 before 要能复算——数量/成本/运费旧值在一切改动之前留底
    old_quantity = item.quantity
    old_cost = item.cost_snapshot
    old_logistics = item.logistics_cost_snapshot
    manual_price_changed = "quoted_price" in data and price != item.quoted_price
    logistics = data.get("logistics_cost")
    if logistics is not None:
        item.logistics_cost_snapshot = logistics

    # 只有**会影响价格/成本**的字段变了才重建快照（2026-10-09 缺陷③）。
    #
    # 从前这里无条件重建，于是"只改一句备注"也会把成本、底价、利润、建议价
    # 全部按**当前主数据与当前口径**重算一遍 —— 审查实测：产品价格、数量、成本
    # 一个字没动，利润却从 15 变成 20（因为旧快照是旧口径算的、重建按新口径算）。
    # 报价明细的快照是**发出时的凭证**，不该被一次备注修改改写。
    #
    # 判据：`QuoteItemUpdate` 里只有 quantity / quoted_price / unit_cost /
    # logistics_cost 四个字段影响价格与成本；remark 不影响。
    # `exclude_unset` 保证"没传"与"传了同值"都不会误判成变化。
    affects_pricing = any(
        key in data for key in ("quantity", "quoted_price", "unit_cost", "logistics_cost")
    )
    if not affects_pricing:
        if "remark" in data:
            item.remark = data["remark"]
        await session.flush()
        await write_audit(
            session,
            operator_id=user.id,
            action="update_item",
            business_type="quote",
            business_id=quote.id,
            before={
                "item_id": item.id, "quantity": old_quantity, "quoted_price": old_price,
                "unit_cost": old_cost, "logistics_cost": old_logistics, "remark_only": True,
            },
            after={
                "item_id": item.id, "quantity": item.quantity, "quoted_price": item.quoted_price,
                "unit_cost": item.cost_snapshot, "logistics_cost": item.logistics_cost_snapshot,
            },
            ip=client_ip(request),
        )
        await session.commit()
        return ok({**svc.serialize_item(item, can_see_cost=_can_see_cost(user)), **_invoice_item_fields(version, item)}, "已保存（只改了备注，价格与成本快照未重算）")

    # 草稿允许商品资料缺项，保存后明确提示。
    unconfirmed_master: set[str] = set()
    rebuilt = await svc.build_item_snapshot(
        session,
        version=version,
        sku_id=item.sku_id,
        quantity=quantity,
        customer_id=quote.customer_id,
        quoted_price=price,
        logistics_cost=item.logistics_cost_snapshot,
        opportunity_item_id=item.opportunity_item_id,
        spec_snapshot=item.spec_snapshot,
        remark=data.get("remark", item.remark),
        role_codes=user.roles,
        # 定制行必须把需求编号带下去：重算走的是"sku_id 为空 → 定制分支"，
        # 少了 inquiry_id 就会报"明细必须关联 SKU 或定制需求编号"，
        # 于是新做的定制报价只能一次填死、改不动（真踩过）。
        inquiry_id=item.inquiry_id,
        item_name=item.sku_name_snapshot,
        # 没传新成本就沿用原快照（人民币口径），不能丢
        unit_cost=(
            data.get("unit_cost", item.cost_snapshot) if item.sku_id is None else None
        ),
        unconfirmed_out=unconfirmed_master,
    )
    for field in (
        "quantity",
        "quoted_price",
        "cost_snapshot",
        "cost_complete_snapshot",
        "cost_present_snapshot",
        "logistics_cost_snapshot",
        "standard_price_snapshot",
        "recommended_price_snapshot",
        "minimum_price_snapshot",
        "profit_snapshot",
        "profit_rate_snapshot",
        "approval_required",
        "approval_reason",
        "remark",
        # 单位快照（§8.7）：改一条明细会重建快照，落下它才不会让改完的行显示"待核实"
        "unit_snapshot",
        # §8.14：重建会重新经过主数据解析，版本号跟着重建后的口径走
        "master_version_no",
    ):
        setattr(item, field, getattr(rebuilt, field))
    if manual_price_changed and item.sku_id is not None:
        item.price_source = None
    await session.flush()
    await svc.recalc_version(session, version)
    await write_audit(
        session,
        operator_id=user.id,
        action="update_item",
        business_type="quote",
        business_id=quote.id,
        before={
            "item_id": item.id, "quantity": old_quantity, "quoted_price": old_price,
            "unit_cost": old_cost, "logistics_cost": old_logistics,
        },
        after={
            "item_id": item.id, "quantity": item.quantity, "quoted_price": item.quoted_price,
            "unit_cost": item.cost_snapshot, "logistics_cost": item.logistics_cost_snapshot,
        },
        ip=client_ip(request),
    )
    await session.commit()
    message = "已保存"
    if unconfirmed_master:
        message += (
            "；主数据提醒："
            + "；".join(sorted(unconfirmed_master))
            + "（本次按本地值报价）"
        )
    return ok(
        _with_master_warnings({**svc.serialize_item(item, can_see_cost=_can_see_cost(user)), **_invoice_item_fields(version, item)}, unconfirmed_master), message
    )


@router.delete("/quote-items/{item_id}")
async def delete_item(
    item_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    probe = await session.get(QuoteItem, item_id)
    if probe is None:
        raise AppError(ErrorCode.NOT_FOUND, "报价明细不存在", 404)
    version = await svc.get_visible_version(session, user, probe.quote_version_id, for_update=True)
    await svc.ensure_version_editable(version)
    # 同上：审计里的 `before` 必须是**锁内的真实值**，否则留痕记的是别人改之前的数字
    item = await svc.reload_locked_child(
        session, QuoteItem, item_id, version_id=version.id, label="报价明细"
    )
    before = svc.serialize_item(item)
    await session.delete(item)
    await session.flush()
    await svc.recalc_version(session, version)
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="quote_item",
        business_id=item_id,
        before=before,
        after={"quote_version_id": version.id, "total_amount": version.total_amount},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "已删除")


@router.post("/quote-versions/{version_id}/charges")
async def add_charge(
    version_id: int,
    payload: QuoteChargeInput,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    # ⚠️ 锁版之后**只放行运费**（主人 2026-10-12 拍板，方案 A+B）：
    # 从前这里一律拒绝，于是"报批时还没问准运费"的单子被死锁
    # （审批不校验运费 → 通过 → 版本锁死 → 发送时才发现缺运费 → 撤回也救不了）。
    # 判据与理由见 `svc.ensure_charge_change_allowed` —— 先把费用对象造出来、
    # 再拿它当"改之后"的样子去校验，这样分类判断只有一份。
    if payload.charge_type == 'tax':
        raise AppError(ErrorCode.PARAM_ERROR, '请通过开票设置选择票种和税点，税额自动计算', 422)
    charge = QuoteCharge(
        quote_version_id=version_id,
        charge_type=payload.charge_type,
        description=payload.description,
        amount=payload.amount,
        is_discount=payload.is_discount,
        freight_payer=payload.freight_payer,
        company_freight=payload.company_freight,
    )
    # 折扣在库里的形态恒为负数（recalc_version 直接代数相加）。用户填正数时
    # 自动取负——不强制的话，"折扣 500"会静默把总额加 500。
    if charge.is_discount and charge.amount > 0:
        charge.amount = -charge.amount
    # 物流费用：通过接口填进来就是一次**显式确认**（含明确确认的零运费）。
    # 不这么做的话，"amount=0" 就分不清是"没填"还是"确实是零运费"，
    # 而正式发送必须要求后者才算已确认。
    if version.distribution_pricing:
        svc.ensure_distribution_freight([charge])
    svc.mark_logistics_confirmed(charge)
    # 校验要在 `mark_logistics_confirmed` **之后**：`is_logistics_charge` 看的是
    # 最终的 is_discount 与分类码，顺序反了会把折扣行误判成运费。
    await svc.ensure_no_live_jst_submission(session, version.quote_id)
    await svc.ensure_charge_change_allowed(version, before=None, after=charge)
    # 一个版本只能有一条运费：多条会被 `recalc_version` **静默累加**进总额
    # （演示库里那张"订单 501 / 报价 581"就是这么来的，见
    # `svc.ensure_single_logistics_charge` 的说明）。
    #
    # ⚠️ 必须在 `session.add` **之前**调：add 之后再查询会触发 autoflush，
    # 刚建的这条会出现在结果里，闸门把自己挡住 —— 每次新增都误判"已经有一条"。
    if svc.is_logistics_charge(charge):
        await svc.ensure_single_logistics_charge(
            session, version_id=version.id, keep_id=None
        )
    session.add(charge)
    await session.flush()
    await svc.recalc_version(session, version)
    feedback_receipt = None
    if payload.freight_feedback is not None:
        from app.modules.pricing.freight_feedback import record_feedback
        feedback_receipt = await record_feedback(session, user, version, charge, payload.freight_feedback)
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="quote_charge",
        business_id=charge.id,
        after={
            **svc.serialize_charge(charge, internal=True),
            "total_amount": version.total_amount,
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok({**svc.serialize_charge(charge, internal=True), **({'freight_feedback': feedback_receipt} if feedback_receipt else {})}, "附加费用已添加")


@router.delete("/quote-charges/{charge_id}")
async def delete_charge(
    charge_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    probe = await session.get(QuoteCharge, charge_id)
    if probe is None:
        raise AppError(ErrorCode.NOT_FOUND, "附加费用不存在", 404)
    version = await svc.get_visible_version(session, user, probe.quote_version_id, for_update=True)
    # 同 add_charge：不调 `ensure_version_editable`，改由下面那道闸判（见它的说明）
    charge = await svc.reload_locked_child(
        session, QuoteCharge, charge_id, version_id=version.id, label="附加费用"
    )
    if version.invoice_type is not None and charge.charge_type == 'tax':
        raise AppError(ErrorCode.PARAM_ERROR, '税费由开票设置生成，如不需要请改为不开票', 422)
    # 锁版之后**删掉运费**是放行的（补错了要能撤），删别的费用照样拒绝。
    await svc.ensure_no_live_jst_submission(session, version.quote_id)
    await svc.ensure_charge_change_allowed(version, before=charge, after=None)
    before = svc.serialize_charge(charge, internal=True)
    await session.delete(charge)
    await session.flush()
    await svc.recalc_version(session, version)
    await write_audit(
        session,
        operator_id=user.id,
        action="delete",
        business_type="quote_charge",
        business_id=charge_id,
        before=before,
        after={"quote_version_id": version.id, "total_amount": version.total_amount},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "已删除")


@router.post("/quote-versions/{version_id}/submit-approval")
async def submit_approval(
    version_id: int,
    payload: SubmitApprovalRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    quote = await svc.get_visible_quote(session, user, version.quote_id)
    lifecycle.ensure_current_version(quote, version)
    if version.sent_at is not None:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该版本已经发送，不能再次提交审批")
    before_approval = version.approval_status
    instance, required = await svc.submit_for_approval(
        session,
        quote=quote,
        version=version,
        applicant_id=user.id,
        user_roles=user.roles,
        reason=payload.reason,
        # 硬拒文案的底价数字只给价格管理员（底价=成本推算，销售可见即泄成本）
        can_see_floor=user.has("price:manage"),
    )
    if required and instance is not None and instance.status == "pending":
        await notification_service.notify_approvers(
            session,
            permission_code="quote:approve",
            title=f"待审批报价 {quote.quote_no}",
            content=f"V{version.version_no} 报价 ¥{version.total_amount:,.2f}，{payload.reason or '超出业务员价格权限'}",
            business_type="quote",
            business_id=quote.id,
            exclude_user_id=user.id,
        )
    await write_audit(
        session,
        operator_id=user.id,
        action="submit_approval",
        business_type="quote",
        business_id=quote.id,
        before={"approval_status": before_approval},
        after={"approval_required": required, "approval_status": version.approval_status},
        ip=client_ip(request),
    )
    # 直接下单也经此处验价，免审确认不能被记成待审批。
    action_label = "提交审批" if version.approval_status == "pending" else "确认"
    await followup_service.record_and_notify(
        session,
        customer_id=quote.customer_id,
        owner_id=quote.owner_id,
        title=f"报价已{action_label} {quote.quote_no}",
        content=(
            f"{quote.quote_no} V{version.version_no} 已{action_label}，"
            f"金额 ¥{version.total_amount or 0:,.2f}"
        ),
        business_type="quote",
        business_id=quote.id,
        quote_id=quote.id,
        operator_id=user.id,
        exclude_user_id=user.id,
        # 撤销后重提是新的真实事件（新审批实例新 key）；重放由状态机挡在前面
        event_key=f"quote:submit:{version.id}:{instance.id if instance else 'auto'}",
    )
    await session.commit()
    await notification_service.dispatch_after_commit(session)
    if required and instance is not None and (instance.summary or {}).get("auto_passed"):
        rule_name = (instance.summary or {}).get("rule_trace", {}).get("rule_name")
        message = f"命中免审规则「{rule_name}」，报价已自动通过"
    elif required:
        message = "已提交审批"
    else:
        message = "未超出权限，报价已通过"
    return ok(
        {
            "approval_required": required,
            "approval_id": instance.id if instance else None,
            "auto_passed": bool(instance and (instance.summary or {}).get("auto_passed")),
            "version": svc.serialize_version(version),
        },
        message,
    )


@router.post("/quote-versions/{version_id}/withdraw-approval")
async def withdraw_approval(
    version_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    lifecycle.ensure_current_version(await svc.get_visible_quote(session, user, version.quote_id), version)
    if version.approval_status != "pending":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "当前没有待审批的申请")
    instance = await svc.latest_approval(session, version_id)
    withdrawn_instance_id = None
    if instance:
        instance.status = "withdrawn"
        instance.finished_at = datetime.now(UTC)
        withdrawn_instance_id = instance.id
        from app.modules.approval.model import ApprovalRecord

        session.add(
            ApprovalRecord(
                approval_instance_id=instance.id,
                node_code="withdraw",
                approver_id=user.id,
                action="withdraw",
            )
        )
    version.approval_status = "not_submitted"
    version.approval_required = False
    version.submitted_at = None
    quote = await svc.get_visible_quote(session, user, version.quote_id)
    quote.status = "draft"
    await session.flush()
    # 撤回是审批流里的关键动作，必须留痕：否则"谁在什么时候把审批撤了"查不到
    await write_audit(
        session,
        operator_id=user.id,
        action="withdraw_approval",
        business_type="quote_version",
        business_id=version.id,
        before={"approval_status": "pending", "approval_instance_id": withdrawn_instance_id},
        after={"approval_status": "not_submitted"},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "已撤回审批")


@router.post("/quote-versions/{version_id}/mark-sent")
async def mark_sent(
    version_id: int,
    payload: SendRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    quote = await svc.get_visible_quote(session, user, version.quote_id)
    changed = await lifecycle.mark_version_sent(session, quote=quote, version=version,
                                                operator_id=user.id, payload=payload, ip=client_ip(request))
    await session.commit()
    await notification_service.dispatch_after_commit(session)
    return ok(svc.serialize_version(version), "已标记为已发送" if changed else "该次发送已记录")


@router.get("/quote-versions/{version_id}/send-logs")
async def send_logs(
    version_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    # 先校验这一版报价在自己的数据范围内 —— 发送记录里有收件人，
    # 不校验的话能直接看到别人把报价发给了谁（实测确认过）。
    await svc.get_visible_version(session, user, version_id)
    rows = (
        await session.execute(
            select(QuoteSendLog)
            .where(QuoteSendLog.quote_version_id == version_id)
            .order_by(QuoteSendLog.id.desc())
        )
    ).scalars().all()
    return ok(
        [
            {
                "id": row.id,
                "channel": row.channel,
                "receiver": row.receiver,
                "status": row.status,
                "sent_at": row.sent_at,
            }
            for row in rows
        ]
    )


@router.post("/quote-versions/{version_id}/accept")
async def accept_quote(
    version_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    quote = await svc.get_visible_quote(session, user, version.quote_id)
    await lifecycle.accept_version(session, quote=quote, version=version,
                                   operator_id=user.id, ip=client_ip(request))
    await session.commit()
    await notification_service.dispatch_after_commit(session)
    return ok(svc.serialize_version(version), "已记录客户接受")


@router.post("/quote-versions/{version_id}/reject")
async def reject_quote(
    version_id: int,
    payload: DeclinedRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    quote = await svc.get_visible_quote(session, user, version.quote_id)
    await lifecycle.decline_version(session, quote=quote, version=version,
                                    operator_id=user.id, reason=payload.reason, ip=client_ip(request))
    await session.commit()
    await notification_service.dispatch_after_commit(session)
    return ok(svc.serialize_version(version), "已记录客户拒绝")


@router.get("/quote-versions/{version_id}/pdf")
async def download_pdf(
    version_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """生成并下载报价单 PDF。数据全部取快照，不回查当前价格。"""
    version = await svc.get_visible_version(session, user, version_id)
    await svc.ensure_version_pdf_exportable(session, version)
    quote = await svc.get_visible_quote(session, user, version.quote_id)
    ctx = await _quote_context(session, [quote])
    items = await svc.version_items(session, version_id)
    charges = await svc.version_charges(session, version_id)

    data = {
        "company_name": await settings_service.get_text(session, "company_name", "text", ""),
        "quote_no": quote.quote_no,
        "version_no": version.version_no,
        "customer_name": version.customer_name_snapshot or "待核实",
        "opportunity_title": ctx["titles"].get(quote.opportunity_id) if quote.opportunity_id else None,
        "owner_name": ctx["owners"].get(quote.owner_id) if quote.owner_id else user.name,
        "quote_date": to_business(version.created_at).strftime("%Y-%m-%d"),
        # §8.7：对客口径一律取**这一版冻结的快照**，不回查当前客户资料 / 主单。
        # 原来这里读的是 `ctx["customers"]`（当前客户名）和 `quote.valid_until`
        # （主单当前有效期），于是同一个 V1：BizDoc 印的是旧名、PDF 印的是新名。
        # 历史版本没留存 → 显示"待核实"，不拿今天的资料冒充当时发出去的那一份。
        "valid_until": (
            version.valid_until_snapshot.isoformat()
            if version.valid_until_snapshot
            else "待核实"
        ),
        "status_label": QUOTE_STATUS_LABEL.get(quote.status, quote.status),
        "items": [
            {
                **svc.serialize_item(item, can_see_cost=_can_see_cost(user)),
                **_invoice_item_fields(version, item),
                "quantity": item.quantity,
                # 对客 PDF 的数量要带单位（个/箱/件）；单位已随版本快照冻结。
                "unit": item.unit_snapshot,
                "quoted_price": item.quoted_price,
                "amount": line_amount(item.quantity, item.quoted_price),
            }
            for item in items
        ],
        "charges": [
            {**svc.serialize_charge(charge), "amount": charge.amount,
             "type_label": CHARGE_LABEL.get(charge.charge_type)}
            for charge in charges
        ],
        # 渲染器在进程内调用，保留Decimal，避免合法大额经过float后丢分。
        "subtotal_amount": version.subtotal_amount,
        "charge_amount": version.charge_amount,
        "discount_amount": version.discount_amount,
        "total_amount": version.total_amount,
        # 金额拆分（2026-10-09 运费分离）：对客 PDF 要把运费**单独列一行具体金额**，
        # 不能混在"附加费用"里让客户自己猜。同时给出统一汇总块，
        # 保证 PDF、页面、订单、应收四处口径一致。
        "summary": {
            **svc.amount_summary(version),
            "logistics_amount": version.logistics_amount,
            "other_charge_amount": version.other_charge_amount,
        },
        #: 产品单价的对外口径说明：运费分离后必须在客户看得到的文件上说清楚，
        #: 否则客户按"含运费"的旧口径理解，会以为运费已经包在单价里。
        #:
        #: ⚠️ 只在本版**确实是**"单价不含运费"口径时才写（2026-10-09 修）。
        #: 从前这里无条件写死，等于给历史版本硬加一句它当时并不成立的说明 ——
        #: 审查实测出同一份 Excel 同时出现"交付条件：含运费，送货上门"与
        #: "以上产品单价均不含运费"，自相矛盾，等于改写了已发文件的口径。
        #: 口径判据只有 `version_logistics_in_base_cost` 一份（统一后恒为 False，
        #: 即新口径；这里仍写成分支，将来若加回"运费进价"的计价方式不会再错）。
        "unit_price_note": (
            None if svc.version_logistics_in_base_cost(version)
            else ("以上产品单价已含基础运费" if getattr(version, "distribution_pricing", False) else "以上产品单价均不含运费") + ("；" + invoice_note(version) if version.invoice_type else "")
        ),
        "payment_terms": version.payment_terms,
        "delivery_terms": version.delivery_terms,
        "remark": version.remark,
    }
    # reportlab 渲染是同步 CPU 密集操作，直接在事件循环里跑会把
    # 所有并发请求卡住几百毫秒——必须丢线程池
    pdf_bytes = await asyncio.to_thread(render_quote_pdf, data)
    filename = f"{quote.quote_no}-V{version.version_no}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


__all__ = ["date", "QuoteItem"]


# --------------------------- 03-API §21 §22 补齐：版本与明细的读取/复制/失效
#
# 文档里的路径与既有实现有出入：
#   `POST /quote-versions/{id}/generate-pdf` 实现为 `GET /quote-versions/{id}/pdf`（保留 GET，
#     PDF 下载用 GET 更自然，且前端已在用）
#   `POST /quote-versions/{id}/copy` 等价于 `POST /quotes/{id}/versions`（复制上一版）
# 这些只加别名不重复实现；下面补的是**功能确实缺**的部分：
#   版本明细/费用列表、单条费用修改、重算、标记失效、发邮件、版本时间线。


@router.get("/quote-versions/{version_id}/items")
async def list_version_items(
    version_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """某一版的明细列表（03-API §22）。

    详情接口已经带 items，但这个单独入口是给"只刷新明细表格"用的，
    避免为了拿几行明细把整版（含审批记录）都重新查一遍。
    """
    version = await svc.get_visible_version(session, user, version_id)
    items = await svc.version_items(session, version_id)
    return ok(
        [{**svc.serialize_item(item, can_see_cost=_can_see_cost(user)), **_invoice_item_fields(version, item)} for item in items]
    )


@router.post("/quote-versions/{version_id}/items")
async def add_version_item(
    version_id: int,
    payload: QuoteItemInput,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """追加一条明细（03-API §22）。

    与 `/items/batch` 的区别：batch 是整版替换（界面保存整版用），
    这个是单条追加 —— 逐条录需求时用得上。
    """
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    await svc.ensure_version_editable(version)
    quote = await svc.get_visible_quote(session, user, version.quote_id)
    await _ensure_inquiry_visible(session, user, payload.inquiry_id, quote_id=quote.id)
    await _ensure_opportunity_item_same_customer(session, payload.opportunity_item_id, quote=quote)
    # §8.14：主数据未确认只提示、不阻断
    unconfirmed_master: set[str] = set()
    item = await svc.build_item_snapshot(
        session,
        version=version,
        sku_id=payload.sku_id,
        quantity=payload.quantity,
        customer_id=quote.customer_id,
        quoted_price=payload.quoted_price,
        logistics_cost=payload.logistics_cost,
        opportunity_item_id=payload.opportunity_item_id,
        spec_snapshot=payload.spec_snapshot,
        remark=payload.remark,
        role_codes=user.roles,
        # 定制项（场景09）：无 SKU 时按需求编号 + 人工核价成本落快照
        inquiry_id=payload.inquiry_id,
        item_name=payload.item_name,
        unit_cost=payload.unit_cost,
        unconfirmed_out=unconfirmed_master,
    )
    session.add(item)
    await session.flush()
    await svc.recalc_version(session, version)
    await write_audit(
        session,
        operator_id=user.id,
        action="add_item",
        business_type="quote",
        business_id=quote.id,
        after=svc.serialize_item(item),
        ip=client_ip(request),
    )
    await session.commit()
    moq_hint = await svc.moq_warning(session, payload.sku_id, payload.quantity)
    message = "明细已添加"
    if moq_hint:
        message += f"；注意：{moq_hint}"
    if unconfirmed_master:
        message += (
            "；主数据提醒："
            + "；".join(sorted(unconfirmed_master))
            + "（本次按本地值报价）"
        )
    return ok(
        _with_master_warnings({**svc.serialize_item(item, can_see_cost=_can_see_cost(user)), **_invoice_item_fields(version, item)}, unconfirmed_master), message
    )


@router.get("/quote-versions/{version_id}/charges")
async def list_version_charges(
    version_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """某一版的附加费用列表（03-API §22）。"""
    await svc.get_visible_version(session, user, version_id)
    charges = await svc.version_charges(session, version_id)
    return ok(
        [
            {**svc.serialize_charge(charge, internal=True), "type_label": CHARGE_LABEL.get(charge.charge_type)}
            for charge in charges
        ]
    )


@router.patch("/quote-charges/{charge_id}")
async def update_charge(
    charge_id: int,
    payload: QuoteChargeUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """改一条附加费用（03-API §22）。

    金额变了必须重算版本汇总 —— 否则"合计金额"与附加费用对不上，
    报价单上两个数字自相矛盾。已发送的版本不允许改（与明细同一规则）。

    ⚠️ 锁内必须**重读**这条费用（第二轮审查 P1，2026-10-12）：端点先按 id 读一次
    才知道它属于哪个版本，那一读在锁之前。等锁期间并发请求可能已把这条 +100 的
    其他费用改成 −100 的优惠；沿用旧对象重算会把合计算成"货款 + 旧值"
    （实测：货款 1000、优惠 −100 → 合计 1100，正确 900）。
    """
    probe = await session.get(QuoteCharge, charge_id)
    if probe is None:
        raise AppError(ErrorCode.NOT_FOUND, "附加费用不存在", 404)
    version = await svc.get_visible_version(session, user, probe.quote_version_id, for_update=True)
    await svc.ensure_no_live_jst_submission(session, version.quote_id)
    # 同 add_charge：不调 `ensure_version_editable`（它一律拒绝），改由下面那道闸判
    charge = await svc.reload_locked_child(
        session, QuoteCharge, charge_id, version_id=version.id, label="附加费用"
    )

    if version.invoice_type is not None and (charge.charge_type == 'tax' or payload.charge_type == 'tax'):
        raise AppError(ErrorCode.PARAM_ERROR, '税额按开票设置自动计算，请修改票种或税点', 422)
    if payload.charge_type == 'tax' and charge.charge_type != 'tax':
        raise AppError(ErrorCode.PARAM_ERROR, '请通过开票设置填写税点', 422)
    before = svc.serialize_charge(charge, internal=True)
    # 「改之前」是不是运费：**必须在赋值之前**取下来。
    # 校验要看前后两边（把运费改成服务费同样要拒），而赋值之后就拿不到旧分类了。
    was_logistics = svc.is_logistics_charge(charge)
    for field, value in payload.model_dump(exclude_unset=True, exclude={'freight_feedback'}).items():
        setattr(charge, field, value)
    # 与 add_charge 同一规则：折扣在库里恒为负数，改完再归一一次
    if charge.is_discount and charge.amount > 0:
        charge.amount = -charge.amount
    # 保存即重新确认一次运费（含"从物流改成别的分类"→ 清空确认时刻）。
    # 顺序不能挪到折扣归一之前：`is_logistics_charge` 要看最终的 is_discount。
    if version.distribution_pricing:
        svc.ensure_distribution_freight([charge])
    svc.mark_logistics_confirmed(charge)
    # 锁版之后只有"前后都是运费"的改动放行（含改金额、改说明）。
    # ⚠️ `before` 用**改之前的快照**，不能传 `charge` 本身（2026-10-14 审查修）。
    # 上面那个 `setattr` 循环已经把 `charge` 改成新样子了，再把它当 before 传进去，
    # 第一道校验就恒真、成了**死判据** —— 表面上"改前改后都看了"，实际只看了一边
    # （`was_logistics` 为真才传，而传的对象又恰好还是 logistics，永远为真）。
    # 现在传上面取好的 before 快照，after 也给快照，两边口径一致。
    await svc.ensure_charge_change_allowed(
        version, before=before, after=svc.serialize_charge(charge, internal=True)
    )
    # 只有"原本不是运费、现在改成运费"才可能把条数顶成 2 —— 在一条运费上改金额或
    # 改说明不算（`keep_id` 把这条自己排除掉了）。判据与新增共用同一个 helper，
    # 不在这里另写一遍"数一数有几条"。
    if svc.is_logistics_charge(charge) and not was_logistics:
        await svc.ensure_single_logistics_charge(
            session, version_id=version.id, keep_id=charge.id
        )
    await session.flush()
    await svc.recalc_version(session, version)
    feedback_receipt = None
    if payload.freight_feedback is not None:
        from app.modules.pricing.freight_feedback import record_feedback
        feedback_receipt = await record_feedback(session, user, version, charge, payload.freight_feedback)
    await write_audit(
        session,
        operator_id=user.id,
        action="update_charge",
        business_type="quote",
        business_id=version.quote_id,
        before=before,
        after=svc.serialize_charge(charge, internal=True),
        ip=client_ip(request),
    )
    await session.commit()
    return ok({**svc.serialize_charge(charge, internal=True), **({'freight_feedback': feedback_receipt} if feedback_receipt else {})}, "已保存并重算合计")


@router.post("/quote-versions/{version_id}/recalculate")
async def recalculate_version(
    version_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """重算版本汇总（03-API §21）。

    正常情况下每次改动都会自动重算，这个接口是**兜底与排查用**：
    发现合计对不上时手动跑一次，并返回重算前后对比。
    已发送的版本也会重算（只算金额、不改报价内容），
    因为"算错了"本身就该能被纠正。
    """
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    before = {
        "subtotal_amount": version.subtotal_amount,
        "charge_amount": version.charge_amount,
        "discount_amount": version.discount_amount,
        "total_amount": version.total_amount,
    }
    await svc.recalc_version(session, version)
    await session.flush()
    after = {
        "subtotal_amount": version.subtotal_amount,
        "charge_amount": version.charge_amount,
        "discount_amount": version.discount_amount,
        "total_amount": version.total_amount,
    }
    await write_audit(
        session,
        operator_id=user.id,
        action="recalculate",
        business_type="quote",
        business_id=version.quote_id,
        before=before,
        after=after,
        ip=client_ip(request),
    )
    await session.commit()
    changed = before != after
    return ok(
        {"before": before, "after": after, "changed": changed},
        "重算完成：合计有变化" if changed else "重算完成：合计本来就对",
    )


@router.post("/quote-versions/{version_id}/copy")
async def copy_version(
    version_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """复制这一版为新版本（03-API §21）。

    与 `POST /quotes/{id}/versions` 是同一件事（都是"复制当前版"），
    区别是这个的入参是**被复制的版本 id**，语义更明确；
    前端从某个具体版本点"复制"时用这个更自然。
    """
    version = await svc.get_visible_version(session, user, version_id)
    quote = await svc.get_visible_quote(session, user, version.quote_id)
    # 以"被复制的这一版"为准整版照抄；不传 source 就会变成复制最新版。
    created = await svc.create_version(
        session, quote=quote, user=user, source_version_id=version_id
    )

    await write_audit(
        session,
        operator_id=user.id,
        action="copy_version",
        business_type="quote",
        business_id=quote.id,
        before={"source_version_id": version_id},
        after={"new_version_id": created.id, "version_no": created.version_no},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        {
            "version_id": created.id,
            "version_no": created.version_no,
            "source_version_id": version_id,
        },
        f"已从 V{version.version_no} 复制出 V{created.version_no}",
    )


@router.post("/quote-versions/{version_id}/expire")
async def expire_version(
    version_id: int,
    payload: QuoteExpire,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """把报价标记为已失效（03-API §21）。

    状态机里一直有 `expired` 但**全库没有任何地方写它** ——
    过了有效期没人处理，列表里永远停在"已发送"，看起来像还有效。
    这里补上入口：已发送/已通过的报价才能失效，失效后不能再转订单。
    """
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    quote = await svc.get_visible_quote(session, user, version.quote_id)
    lifecycle.ensure_current_version(quote, version)
    await svc.ensure_no_live_jst_submission(session, quote.id)
    if quote.status == "expired":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该报价已经是失效状态")
    if quote.status not in ("sent", "approved"):
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"只有已发送或已通过的报价才能标记失效（当前：{QUOTE_STATUS_LABEL.get(quote.status, quote.status)}）",
        )

    before_status = quote.status
    quote.status = "expired"
    await write_audit(
        session,
        operator_id=user.id,
        action="expire",
        business_type="quote",
        business_id=quote.id,
        before={"status": before_status},
        after={"status": "expired", "reason": payload.reason},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        {"quote_id": quote.id, "status": quote.status, "version_id": version.id},
        "已标记为失效",
    )


@router.post("/quote-versions/{version_id}/generate-pdf")
async def generate_pdf_alias(
    version_id: int,
    user: CurrentUser = Depends(require_permission("quote:view")),
    session: AsyncSession = Depends(get_db),
):
    """生成报价 PDF（03-API §21 的 POST 写法）。

    实现与 `GET /quote-versions/{id}/pdf` 是同一份 `render_quote_pdf`；
    两个路径并存是因为文档要求 POST、而下载用 GET 更自然，
    前端已在用 GET。这里不重复实现，只转发。
    """
    return await download_pdf(version_id=version_id, user=user, session=session)


@router.post("/quote-versions/{version_id}/send-email")
async def send_email(
    version_id: int,
    payload: SendRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """发送报价邮件（03-API §21）。

    **系统里没有邮件服务**（SMTP 未配置），所以这里不假装发送成功：
    只登记未投递记录，不写正式发送事实、不自动推进商机。
    实际对客发送后须使用 mark-sent 确认。
    """
    version = await svc.get_visible_version(session, user, version_id)
    quote = await svc.get_visible_quote(session, user, version.quote_id)
    # A12：审批闸门必须完整——只挡 pending 会让 not_submitted/rejected 的版本
    # 直接"发出去"，绕过 mark-sent 的 42203 前置
    if version.approval_status == "pending":
        raise AppError(ErrorCode.APPROVAL_PENDING, "该版本正在审批中，通过前不能发送")
    if version.approval_status != "approved":
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "该版本未通过审批（未提交或被驳回），不能发送",
            422,
        )
    if not payload.receiver:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "收件人必填", 422)
    await svc.ensure_items_cost_complete(session, version_id=version.id)

    now = datetime.now(UTC)
    session.add(
        QuoteSendLog(
            quote_version_id=version.id,
            channel=payload.channel or "邮件",
            receiver=payload.receiver,
            sent_by=user.id,
            status="logged",
            sent_at=now,
            error_message="尚未配置邮件服务，本次只登记发送记录（未实际投递）",
        )
    )
    # A12：未实际投递就不得把版本记成"已发送"——这里只是登记发送记录，
    # 状态流转仍走「标记已发送」（人工确认已实际送达后）。
    # 接 SMTP 后由投递结果驱动这一步。
    await write_audit(
        session,
        operator_id=user.id,
        action="send_email",
        business_type="quote",
        business_id=quote.id,
        after={"receiver": payload.receiver, "delivered": False},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        {
            "version_id": version.id,
            "receiver": payload.receiver,
            "delivered": False,
            "reason": "尚未配置邮件服务，已登记发送记录",
        },
        "已登记发送记录（邮件服务未配置，未实际投递）",
    )


@router.put('/quote-versions/{version_id}/invoice')
async def set_quote_invoice(version_id: int, payload: QuoteInvoiceInput, request: Request,
    user: CurrentUser = Depends(require_permission('quote:manage')), session: AsyncSession = Depends(get_db)):
    from .tax import tax_values
    version = await svc.get_visible_version(session, user, version_id, for_update=True)
    await svc.ensure_version_editable(version)
    if version.currency != 'CNY':
        raise AppError(ErrorCode.PARAM_ERROR, '仅支持人民币报价', 422)
    if payload.invoice_type == 'none' and payload.tax_rate != 0:
        raise AppError(ErrorCode.PARAM_ERROR, '不开票时税点必须为0', 422)
    taxes = [c for c in await svc.version_charges(session, version_id) if c.charge_type == 'tax']
    if version.invoice_type is None and taxes and not payload.replace_manual_tax:
        raise AppError(ErrorCode.PARAM_ERROR, '已有手填税费，请确认替换为按税点计算', 422)
    before = tax_values(version)
    if version.price_includes_tax and 'price_includes_tax' not in payload.model_fields_set:
        raise AppError(ErrorCode.PARAM_ERROR, '请刷新页面并确认商品单价是否含税', 422)
    if payload.price_includes_tax and payload.invoice_type == 'none':
        raise AppError(ErrorCode.PARAM_ERROR, '请先选择开票类型', 422)
    for charge in taxes:
        await session.delete(charge)
    version.price_includes_tax = payload.price_includes_tax
    version.invoice_type = payload.invoice_type
    version.invoice_tax_rate = payload.tax_rate
    await session.flush()
    await svc.recalc_version(session, version)
    await write_audit(session, operator_id=user.id, action='set_invoice', business_type='quote',
        business_id=version.quote_id, before=before,
        after={**tax_values(version), 'total_amount': version.total_amount}, ip=client_ip(request))
    await session.commit()
    return ok(svc.serialize_version(version), '开票设置已保存，税额已自动计算')


def _invoice_item_fields(version, item):
    from .tax import inclusive_price
    if version.price_includes_tax:
        from .tax import net_unit_price
        return {'net_unit_price_exact': format(net_unit_price(item.quoted_price, version.invoice_tax_rate), 'f')}
    if version.invoice_type is None:
        return {}
    return {'tax_inclusive_unit_price_exact': format(inclusive_price(item.quoted_price, version.invoice_tax_rate), 'f')}

@router.get("/quotes/{quote_id}/versions/{version_id}/sandbox-order")
async def sandbox_order_preview(quote_id: int, version_id: int,
                                user: CurrentUser = Depends(require_permission("quote:manage")),
                                session: AsyncSession = Depends(get_db)):
    if "admin" not in user.roles:
        raise AppError(ErrorCode.DATA_SCOPE_DENIED, "仅管理员可操作测试订单", 403)
    return ok(await sandbox_order.preview(session, user, quote_id, version_id))


@router.post("/quotes/{quote_id}/versions/{version_id}/sandbox-order")
async def sandbox_order_confirm(quote_id: int, version_id: int, payload: SandboxOrderConfirm,
                                user: CurrentUser = Depends(require_permission("quote:manage")),
                                session: AsyncSession = Depends(get_db)):
    if "admin" not in user.roles:
        raise AppError(ErrorCode.DATA_SCOPE_DENIED, "仅管理员可操作测试订单", 403)
    return ok(await sandbox_order.submit(session, user, quote_id, version_id, payload.fingerprint, payload.payment_mode))


@router.get("/quotes/{quote_id}/versions/{version_id}/jst-order-submission")
async def jst_order_submission_preview(quote_id: int, version_id: int,
                                       user: CurrentUser = Depends(require_permission("quote:manage")),
                                       session: AsyncSession = Depends(get_db)):
    return ok(await jst_order_submit.preview(session, user, quote_id, version_id))


@router.post("/quotes/{quote_id}/versions/{version_id}/jst-order-submission")
async def jst_order_submission_confirm(quote_id: int, version_id: int,
                                       payload: jst_order_submit.ConfirmOrder,
                                       user: CurrentUser = Depends(require_permission("quote:manage")),
                                       session: AsyncSession = Depends(get_db)):
    return ok(await jst_order_submit.submit(session, user, quote_id, version_id, payload))

@router.post("/quotes/{quote_id}/versions/{version_id}/jst-order-submission/recheck")
async def jst_order_submission_recheck(quote_id: int, version_id: int,
                                       user: CurrentUser = Depends(require_permission("quote:manage")),
                                       session: AsyncSession = Depends(get_db)):
    data = await jst_order_submit.preview(session, user, quote_id, version_id)
    record = data["record"]
    jst_order_submit.require(record and record["version_id"] == version_id, "这个报价版本没有待回查的订单")
    if record.get("order_id"):
        return ok(await jst_order_submit.recheck_warehouse(record))
    return ok(await jst_order_submit.reconcile(session, user.id, quote_id, record))


@router.get("/quote-fulfillment-skus")
async def fulfillment_skus(keyword: str = Query(min_length=1, max_length=100),
                           user: CurrentUser = Depends(require_permission("quote:manage")),
                           session: AsyncSession = Depends(get_db),
                           reference_kind: Literal["basic", "combo"] | None = None):
    from app.modules.product.model import Sku, Product
    from app.modules.product.service import SKU_AVAILABLE_STATUSES, choice_image_columns, reference_images

    term = keyword.strip()
    if not term:
        return ok([])
    stmt = select(Sku, Product.name, *choice_image_columns()).join(Product, Product.id == Sku.product_id).where(
        Sku.deleted_at.is_(None), Product.deleted_at.is_(None), Sku.jst_enabled == 1,
        Sku.status.in_(SKU_AVAILABLE_STATUSES), Product.status.in_(SKU_AVAILABLE_STATUSES),
        or_(Sku.jst_id.is_not(None), Sku.jst_bundle_code.is_not(None)),
        or_(Sku.sku_code.icontains(term, autoescape=True), Sku.name.icontains(term, autoescape=True),
            Product.name.icontains(term, autoescape=True))
    ).order_by((Sku.sku_code == term).desc(), Sku.sku_code).limit(30)
    if reference_kind:
        source = Sku.jst_id if reference_kind == "basic" else Sku.jst_bundle_code
        stmt = stmt.where(source.is_not(None), source != "")
    return ok([dict(id=s.id, code=s.sku_code, name=s.name or name, spec=s.specification,
                    source_image_url=s.source_image_url, reference_images=reference_images(style, photo))
               for s, name, style, photo in (await session.execute(stmt)).all() if s.crm_code])


@router.post("/quotes/{quote_id}/versions/{version_id}/items/{item_id}/fulfillment-sku")
async def select_fulfillment(quote_id: int, version_id: int, item_id: int,
                             payload: jst_order_submit.FulfillmentSelection,
                             user: CurrentUser = Depends(require_permission("quote:manage")),
                             session: AsyncSession = Depends(get_db)):
    await jst_order_submit.bind_fulfillment(session, user, quote_id, version_id, item_id, payload)
    return ok({"sku_code": payload.sku_code})


async def _lock_quote_inquiries(session, user, quote_id, inquiry_ids):
    if inquiry_ids:
        from app.modules.inquiry.model import CustomInquiry

        ordered_ids = (await session.execute(select(CustomInquiry.id).where(CustomInquiry.id.in_(inquiry_ids))
                       .order_by(func.coalesce(CustomInquiry.root_id, CustomInquiry.id), CustomInquiry.id))).scalars().all()
        if len(ordered_ids) != len(inquiry_ids):
            raise AppError(ErrorCode.NOT_FOUND, "部分定制询价不存在", 404)
        for inquiry_id in ordered_ids:
            await _ensure_inquiry_visible(session, user, inquiry_id, quote_id=quote_id)
