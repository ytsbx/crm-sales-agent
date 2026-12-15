"""订单中心接口（对齐 03-API §27 / §28）。"""

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import write_audit
from app.core import idempotency
from app.core.data_scope import scoped_owner_ids
from app.core.database import get_db
from app.core.deps import CurrentUser, client_ip, require_permission
from app.core.data_scope import ensure_in_scope
from app.core.errors import AppError, ErrorCode
from app.core.refs import ensure_refs
from app.core.response import ok, page_data, paginate
from app.modules.customer.model import Customer
from app.modules.erp import service as erp_service
from app.modules.erp.adapter import ErpError, ErpNotConfigured
from app.modules.erp.router import translate_erp_error as erp_translate
from app.modules.followup import service as followup_service
from app.modules.notification import service as notification_service
from app.modules.opportunity.model import Opportunity
from app.modules.order import service as svc
from app.core.timebase import today_business
from app.modules.order import milestones as milestones_svc
from app.modules.order.model import (
    ORDER_STATUS_LABEL,
    OrderMilestone,
    OrderShipmentBatch,
    OrderStatusHistory,
    SalesOrder,
    SalesOrderItem,
)
from app.modules.order.schema import (
    RepurchaseQuoteRequest,
    MilestoneScopeUpdate,
    MilestoneUpdate,
    OrderCancel,
    OrderCreate,
    OrderFromQuote,
    OrderStatusChange,
    OrderUpdate,
    ScheduleChangeCancel,
    ScheduleChangeConfirm,
    ScheduleChangeCreate,
    ShipmentBatchCreate,
    ShipmentBatchFreight,
    ShipmentBatchReschedule,
    ShipmentBatchShip,
)
from app.modules.payment.model import PaymentRecord, ReceivablePlan
from app.modules.product.model import Product, Sku
from app.modules.quote.model import Quote, QuoteVersion
from app.modules.user.model import User

router = APIRouter(tags=["Order"])


@router.get("/orders")
async def list_orders(
    keyword: str | None = None,
    status: str | None = None,
    customer_id: int | None = None,
    opportunity_id: int | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
    delivery_before: date | None = None,
    mine: bool = False,
    order_no: str | None = None,
    customer_name: str | None = None,
    product_name: str | None = None,
    model: str | None = None,
    sort: Literal["id", "newest", "oldest", "delivery"] = "id",
):
    stmt = select(SalesOrder)
    if opportunity_id is not None:
        stmt = stmt.where(SalesOrder.opportunity_id == opportunity_id)
    term = (keyword or "").strip()
    if term:
        pattern = f"%{term}%"
        matching_customers = select(Customer.id).where(
            Customer.name.ilike(pattern) | Customer.short_name.ilike(pattern)
        )
        stmt = stmt.where(
            SalesOrder.order_no.ilike(pattern) | SalesOrder.customer_id.in_(matching_customers)
        )
    # 2026-12-08 主人：订单中心四个搜索框（订单号/客户名称/产品名称/型号规格）
    # 输入即查。四个条件各自独立、可叠加；产品/型号要穿过订单明细→SKU→产品。
    order_no_term = (order_no or "").strip()
    if order_no_term:
        stmt = stmt.where(SalesOrder.order_no.ilike(f"%{order_no_term}%"))
    customer_term = (customer_name or "").strip()
    if customer_term:
        pattern = f"%{customer_term}%"
        stmt = stmt.where(
            SalesOrder.customer_id.in_(
                select(Customer.id).where(
                    Customer.name.ilike(pattern) | Customer.short_name.ilike(pattern)
                )
            )
        )
    product_term = (product_name or "").strip()
    if product_term:
        pattern = f"%{product_term}%"
        # 定制件投产前没有 SKU，名称只留在明细快照里，所以快照也要匹配
        stmt = stmt.where(
            SalesOrder.id.in_(
                select(SalesOrderItem.order_id)
                .join(Sku, Sku.id == SalesOrderItem.sku_id)
                .join(Product, Product.id == Sku.product_id)
                .where(Product.name.ilike(pattern) | Sku.name.ilike(pattern))
            )
            | SalesOrder.id.in_(
                select(SalesOrderItem.order_id).where(
                    SalesOrderItem.sku_snapshot.ilike(pattern)
                )
            )
        )
    model_term = (model or "").strip()
    if model_term:
        pattern = f"%{model_term}%"
        stmt = stmt.where(
            SalesOrder.id.in_(
                select(SalesOrderItem.order_id)
                .join(Sku, Sku.id == SalesOrderItem.sku_id)
                .where(Sku.sku_code.ilike(pattern) | Sku.specification.ilike(pattern))
            )
            | SalesOrder.id.in_(
                select(SalesOrderItem.order_id).where(
                    SalesOrderItem.specification.ilike(pattern)
                    | SalesOrderItem.sku_snapshot.ilike(pattern)
                )
            )
        )
    if status:
        stmt = stmt.where(SalesOrder.status == status)
    if customer_id:
        stmt = stmt.where(SalesOrder.customer_id == customer_id)
    if delivery_before is not None:
        stmt = stmt.where(SalesOrder.delivery_date <= delivery_before,
                          SalesOrder.status.not_in(("completed", "cancelled")))
    if mine:
        stmt = stmt.where(SalesOrder.owner_id == user.id)
    owner_ids = await scoped_owner_ids(session, user)
    if owner_ids is not None:
        stmt = stmt.where(SalesOrder.owner_id.in_(owner_ids))

    order_columns = {
        "id": (SalesOrder.id.desc(),),
        "newest": (SalesOrder.created_at.desc(), SalesOrder.id.desc()),
        "oldest": (SalesOrder.created_at.asc(), SalesOrder.id.asc()),
        "delivery": (SalesOrder.delivery_date.asc().nulls_last(), SalesOrder.id.desc()),
    }
    rows, total = await paginate(session, stmt.order_by(*order_columns[sort]), page, page_size)
    ctx = await svc.order_context(session, rows)
    items = [
        svc.serialize_order(
            order,
            customer_name=ctx["customers"].get(order.customer_id),
            owner_name=ctx["owners"].get(order.owner_id) if order.owner_id else None,
            sales_owner_name=(
                ctx["owners"].get(order.sales_owner_id) if order.sales_owner_id else None
            ),
            received_amount=ctx["received"].get(order.id, 0),
            item_count=ctx["counts"].get(order.id, 0),
            return_offset_amount=ctx["return_offsets"].get(order.id, 0),
        )
        for order in rows
    ]
    return ok(page_data(items, total, page, page_size))


@router.post("/orders")
async def create_order(
    payload: OrderCreate,
    request: Request,
    # 手工建单不需要"客户已接受报价"，却计入成交额与业绩，所以口径定为**只有主管能用**
    # （已确认）。用 order:assign 落地：它是主管级权限（主管/管理员有，业务员与财务都没有），
    # 与"代别人分配/确认订单"同一档，不新造角色常量、也不新增一份"主管"判断副本。
    user: CurrentUser = Depends(require_permission("order:assign")),
    session: AsyncSession = Depends(get_db),
):
    """手工建销售订单（03-API §27）。

    正常订单来自「报价版本转订单」（`POST /quote-versions/{id}/convert-to-order`），
    这里是线下签约/补录历史单的入口。订单总额由明细货款和向客户代收的运费计算。

    这条路径**不校验"客户已接受报价"**，因此限主管使用：否则它就是绕过客户确认、
    直接给自己敲单加业绩的后门（金额进成交额，却不生成应收）。
    """
    request_key = idempotency.request_key_from(request, payload.request_key)
    reservation = None
    if request_key:
        # 无代收运费时沿用旧请求指纹，历史重试仍可找回原订单。
        fingerprint = payload.model_dump(exclude={"request_key", "customer_freight_amount"})
        if payload.customer_freight_amount:
            fingerprint["customer_freight_amount"] = format(payload.customer_freight_amount, ".2f")
        reservation = await idempotency.reserve(
            session,
            user_id=user.id,
            action="order:create",
            request_key=request_key,
            payload=fingerprint,
            result_type="order",
        )
        if reservation.should_replay:
            body = reservation.replay_payload
            await svc.get_visible_order(session, user, body["order_id"])
            return ok(body, "订单已创建，已返回原订单")

    await ensure_refs(
        session, model=Customer, ids={"customer_id": payload.customer_id}, label="客户"
    )
    await ensure_refs(
        session, model=User, ids={"owner_id": payload.owner_id}, label="负责人"
    )
    await ensure_refs(
        session,
        model=Opportunity,
        ids={"opportunity_id": payload.opportunity_id},
        label="商机",
    )
    await ensure_refs(session, model=Quote, ids={"quote_id": payload.quote_id}, label="报价单")

    # **存在 ≠ 可见**（P1）：上面只确认了这些对象存在，没确认在当前用户的数据范围内。
    # 只查存在性的话，业务员可以拿别人的客户/商机/报价建单——建出来的单子还挂在
    # 自己身上，等于把别人的客户资源搬进自己名下。
    customer = await session.get(Customer, payload.customer_id)
    if customer is None or customer.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "客户不存在", 404)
    from app.modules.customer.visibility import (
        assert_customer_in_scope,
        assert_customer_ready_for_business,
    )

    await assert_customer_in_scope(session, user, customer)
    await assert_customer_ready_for_business(session, customer, action="下单")
    # ⚠️ 负责人也要过范围闸（2026-10-14 审查修）。同一个函数里 `customer_id` /
    # `opportunity_id` / `quote_id` 三处都有 `ensure_in_scope`，**唯独 `owner_id`
    # 只过了 `ensure_refs`**（那只判"存在且未软删"，不看数据范围）——
    # 于是 `department*` 范围的主管能把订单挂到**范围外**的人名下：订单从此对
    # 那个范围可见，而**创建者自己反而看不到**（列表走 `scoped_owner_ids`，
    # 详情走 `ensure_in_scope` 会 403）。"同一判据在 N 处只铺了 M 处"的典型。
    # `owner_id` 为空时不必判（落库会走 `owner_id or user_id`，即创建者自己）。
    if payload.owner_id is not None:
        await ensure_in_scope(session, user, owner_id=payload.owner_id, label="负责人")
    if payload.opportunity_id:
        opportunity = await session.get(Opportunity, payload.opportunity_id)
        await ensure_in_scope(session, user, owner_id=opportunity.owner_id, label="商机")
        # 归属一致性：商机必须就是这家客户的。不加这条，就能拿 A 客户的商机
        # 配 B 客户建单，事后谁也说不清这单算谁的
        if opportunity.customer_id and opportunity.customer_id != payload.customer_id:
            raise AppError(ErrorCode.PARAM_ERROR, "商机与客户不是同一家，不能混用", 422)
    if payload.quote_id:
        quote = await session.get(Quote, payload.quote_id)
        await ensure_in_scope(session, user, owner_id=quote.owner_id, label="报价单")
        if quote.customer_id and quote.customer_id != payload.customer_id:
            raise AppError(ErrorCode.PARAM_ERROR, "报价单与客户不是同一家，不能混用", 422)

    order = await svc.create_order(
        session,
        user_id=user.id,
        customer_id=payload.customer_id,
        items=payload.items,
        opportunity_id=payload.opportunity_id,
        quote_id=payload.quote_id,
        user=user,
        owner_id=payload.owner_id,
        currency=payload.currency,
        customer_freight_amount=payload.customer_freight_amount,
        delivery_date=payload.delivery_date,
        payment_terms=payload.payment_terms,
        remark=payload.remark,
        jst_o_id=payload.jst_o_id,
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="order",
        business_id=order.id,
        after=svc.serialize_order(order),
        ip=client_ip(request),
    )
    # 领导六阶段口径"过程记录"：下单自动写跟进并推送业务主管
    await followup_service.record_and_notify(
        session,
        customer_id=order.customer_id,
        owner_id=order.owner_id,
        title=f"订单已创建 {order.order_no}",
        content=f"{order.order_no} 金额 ¥{order.total_amount:,.2f}（手工建单）",
        business_type="order",
        business_id=order.id,
        order_id=order.id,
        operator_id=user.id,
        exclude_user_id=user.id,
        event_key=f"order:create:{order.id}",
    )
    body = {
        "order_id": order.id,
        "order_no": order.order_no,
        "total_amount": order.total_amount,
        "currency": order.currency,
    }
    if reservation is not None:
        await idempotency.complete(session, reservation, result_payload=body, result_id=order.id)
    await session.commit()
    await notification_service.dispatch_after_commit(session)
    return ok(body, "订单已创建")


@router.post("/orders/{order_id}/refresh-status")
async def refresh_status(
    order_id: int,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """拉取 ERP 履约状态并回写（03-API §27）。

    与 `GET /integrations/erp/orders/{id}/status` 是同一件事，
    这里给订单详情页一个"就地刷新"的入口。
    """
    order = await svc.get_visible_order(session, user, order_id)
    try:
        result = await erp_service.refresh_status(session, order=order, operator_id=user.id)
    except (ErpNotConfigured, ErpError) as error:
        await session.rollback()
        raise erp_translate(error) from error
    await session.commit()
    return ok(result, "状态已同步" if result["changed"] else "状态没有变化")


@router.post("/quote-versions/{version_id}/convert-to-order")
async def convert_to_order(
    version_id: int,
    payload: OrderFromQuote,
    request: Request,
    confirm: bool = False,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    version = await session.get(QuoteVersion, version_id)
    if version is None:
        raise AppError(ErrorCode.NOT_FOUND, "报价版本不存在", 404)
    # 转单也要过数据范围（P1）：只判断"版本存在"的话，业务员能拿别人的报价
    # 转出自己的订单——订单转出来就挂在自己名下，等于把别人的成交搬走
    quote = await session.get(Quote, version.quote_id)
    if quote is not None:
        await ensure_in_scope(session, user, owner_id=quote.owner_id, label="报价单")
    if payload.owner_id is not None:
        await ensure_in_scope(session, user, owner_id=payload.owner_id, label="负责人")

    # ⚠️ **必须先确认**（审查 2026-10-10）：这个按钮点一下会**生成一张正式订单、
    # 复制全部明细、并生成一条"全款"应收**（金额 = 该版总额）。订单是正式履约依据，
    # 事后要改得走订单自己的流程（取消/改明细），所以先让用户看清来源版本与金额。
    if not confirm:
        from app.core.confirmation import confirmation_message

        if quote is not None:
            await svc.ensure_no_active_order_for_quote(session, quote.id, user=user)
        customer_name = None
        if quote is not None:
            customer = await session.get(Customer, quote.customer_id)
            customer_name = customer.name if customer else None
        # 收款计划：不传 = 一条「全款」；传了 = 按期数说清（主人 2026-10-13：
        # 转单时能直接选收款方式，所以确认文案必须跟着说清"会建几条应收什么钱"）
        plan = payload.receivable_plan
        if plan is None or not plan.ratios:
            plan_text = f"将生成一条「全款」应收 ¥{version.total_amount}"
        else:
            names = plan.names or []
            parts = []
            for index, ratio in enumerate(plan.ratios):
                label = names[index] if index < len(names) and str(names[index]).strip() else f"第 {index + 1} 期"
                parts.append(f"{label} {round(ratio * 100, 2)}%")
            plan_text = f"将按你选的分期生成 {len(plan.ratios)} 条应收：{'、'.join(parts)}"
        detail = "；".join(
            [
                f"来源：{quote.quote_no if quote else ''} V{version.version_no}"
                + (f"（客户 {customer_name}）" if customer_name else ""),
                f"订单金额 ¥{version.total_amount}",
                plan_text,
                "订单是正式履约依据，生成后要改需走订单自己的流程",
            ]
        )
        raise AppError(
            ErrorCode.CONFIRM_REQUIRED,
            confirmation_message(action="转销售订单", detail=detail),
            422,
        )

    order = await svc.create_order_from_quote(
        session,
        version=version,
        user_id=user.id,
        user=user,
        delivery_date=payload.delivery_date,
        remark=payload.remark,
        owner_id=payload.owner_id,
        receivable_plan=payload.receivable_plan,
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="create",
        business_type="order",
        business_id=order.id,
        after=svc.serialize_order(order),
        ip=client_ip(request),
    )
    await session.commit()
    await notification_service.dispatch_after_commit(session)
    return ok({"order_id": order.id, "order_no": order.order_no}, "已生成销售订单")


@router.get("/orders/jst")
async def list_jst_orders(
    date_from: date,
    date_to: date,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    online_no: str | None = Query(None, min_length=1, max_length=100),
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
    mine: bool = False,
    sort: Literal["newest", "oldest"] = "newest",
    include_cancelled: bool = True,
):
    """按首批已确认出库时间列出聚水潭订单。"""
    from app.modules.order.jst_order_store import fill_distributor_names, grouped_outbound, read_orders, shipment_order_fields
    from app.modules.shipment.model import JstSalesLink, JstShipmentItem
    from app.modules.shipment.service import order_link_map, resolve_customer
    from app.modules.user.model import User

    if date_from > date_to or date_to == date.max:
        raise AppError(ErrorCode.PARAM_ERROR, "请选择有效的首批出库日期区间", 422)
    # 打开订单中心时顺手补一次聚水潭最新状态；后台跑，不拖慢本次列表
    from app.modules.order.jst_order_sync import maybe_refresh_in_background
    maybe_refresh_in_background()
    owner_ids = await scoped_owner_ids(session, user)
    visible_ids = owner_ids
    if mine:
        visible_ids = [user.id] if owner_ids is None or user.id in owner_ids else []
    result = await read_orders(
        session, date_from, date_to, page, online_no, owner_ids=visible_ids, sort=sort,
        include_cancelled=include_cancelled, page_size=page_size, shipped_only=True,
    )
    rows = [row for row in result["items"] if row["origin"] == "jst"]
    order_ids = [int(row["order_id"]) for row in rows]
    batches = (await session.execute(grouped_outbound(
        order_ids, owner_ids=visible_ids, include_cancelled=include_cancelled,
    ))).all() if order_ids else []
    linked = await order_link_map(session, {*order_ids, *(batch.o_id for _, batch in batches)})
    if owner_ids is not None and linked:
        allowed_crm_ids = set((await session.execute(
            select(SalesOrder.id).where(
                SalesOrder.id.in_(crm_id for crm_id, _ in linked.values()), SalesOrder.owner_id.in_(owner_ids),
            ),
        )).scalars())
        linked = {key: value for key, value in linked.items() if value[0] in allowed_crm_ids}
    shipments, customer_ids, sales_ids, confirmed_goods, first_batches = {}, {}, {}, {}, {}
    receiver_hints: dict[str, dict[tuple[str, str], dict[str, str]]] = {}
    staff_hints = {}
    if batches:
        batch_roots = {}
        child_links = {}
        for root, batch in batches:
            key = str(root)
            batch_roots[batch.id] = key
            if str(batch.o_id) in linked:
                child_links.setdefault(key, set()).add(linked[str(batch.o_id)])
            first_batches.setdefault(key, batch)
            if (batch.sales_staff_name or "").strip():
                staff_hints.setdefault(key, set()).add(batch.sales_staff_name.strip())
            shipments.setdefault(key, []).append(
                {"id": batch.id, "outbound_no": str(batch.io_id), "status": batch.status,
                 "internal_order_no": str(batch.o_id),
                 "customer_id": batch.customer_id, "attribution_status": batch.attribution_status},
            )
            name = (batch.receiver_name or "").strip()
            mobile = (batch.receiver_mobile or "").strip()
            tail = mobile[-4:] if len(mobile) == 11 and mobile.isascii() and mobile.isdecimal() else ""
            if name or tail:
                receiver_hints.setdefault(key, {})[(name, tail)] = {"name": name, "phone_tail": tail}
            if batch.customer_id is not None:
                customer_ids.setdefault(key, set()).add(batch.customer_id)
            if batch.sales_owner_id is not None:
                sales_ids.setdefault(key, set()).add(batch.sales_owner_id)

        for key, links in child_links.items():
            if len(links) == 1:
                linked.setdefault(key, next(iter(links)))
        stmt = (
            select(JstShipmentItem.shipment_id, JstShipmentItem.sku_id, JstShipmentItem.name, func.sum(JstShipmentItem.qty))
            .where(JstShipmentItem.shipment_id.in_(batch_roots),
                   JstShipmentItem.qty.is_not(None), JstShipmentItem.sku_id.is_not(None))
            .group_by(JstShipmentItem.shipment_id, JstShipmentItem.sku_id, JstShipmentItem.name)
            .order_by(JstShipmentItem.sku_id, JstShipmentItem.name)
        )
        for batch_id, sku, name, quantity in (await session.execute(stmt)).all():
            items = confirmed_goods.setdefault(batch_roots[batch_id], {})
            items[sku, name] = items.get((sku, name), 0) + quantity

    from app.modules.order.jst_paid import exported_supply_totals, needs_supply_export

    batches_by_root = {}
    for root, batch in batches:
        batches_by_root.setdefault(str(root), []).append(batch)
    export_ids = set()
    for row in rows:
        root = int(row["order_id"])
        slips = batches_by_root.get(str(root), [])
        if visible_ids is not None and any(slip.o_id != root for slip in slips):
            continue  # 切勿从导出恢复权限范围外的拆单金额
        if needs_supply_export(row if row["has_order_snapshot"] else {}, slips):
            export_ids.add(root)
    exports = await exported_supply_totals(session, export_ids)
    for row in rows:
        order_id = row["order_id"]
        if not row["has_order_snapshot"] and order_id in first_batches:
            row.update(shipment_order_fields(first_batches[order_id]))
        totals = exports.get(int(order_id))
        if totals:
            if row.get("amount") is None and totals[1] is not None:
                row["amount"] = str(totals[1])
            if row.get("paid_amount") is None:
                row["paid_amount"] = str(totals[0])
    await fill_distributor_names(session, rows)
    for row in rows:
        order_id = row["order_id"]
        crm_id, crm_no = linked.get(order_id, (None, None))
        buyer_id = row.pop("buyer_id", None)
        row.pop("original_order_id", None)
        row.pop("split_checked", None)
        row.pop("is_split", None)
        shop_id = row.pop("shop_id", None)
        distributor_id = row.pop("distributor_id", None)
        staff_name = row.pop("sales_staff_name", None)
        row.pop("labels", None)
        customers, salespeople = customer_ids.get(order_id, set()), sales_ids.get(order_id, set())
        if not customers and (buyer_id or distributor_id):
            customer_id, _ = await resolve_customer(session, {
                "buyer_id": buyer_id, "shop_id": shop_id, "drp_co_id_from": distributor_id,
                "order_type": row.get("order_type"),
            })
            if customer_id is not None:
                customers = {customer_id}
        hints = staff_hints.get(order_id, set()).copy()
        if (staff_name or "").strip():
            hints.add(staff_name.strip())
        if not salespeople and len(hints) == 1 and row.get("channel") == "线下批发":
            row["unmatched_staff_name"] = next(iter(hints))
        if not salespeople and staff_name:
            user_id = await session.scalar(
                select(JstSalesLink.user_id).where(JstSalesLink.jst_name == staff_name),
            )
            if user_id is not None:
                salespeople = {user_id}
        customer = await session.get(Customer, next(iter(customers))) if len(customers) == 1 else None
        salesperson = await session.get(User, next(iter(salespeople))) if len(salespeople) == 1 else None
        row.update(
            crm_order_id=crm_id, crm_order_no=crm_no, shipments=shipments.get(order_id, []),
            confirmed_goods=[{"sku": sku, "name": name, "quantity": format(quantity.normalize(), "f")}
                             for (sku, name), quantity in confirmed_goods.get(order_id, {}).items()],
            receiver_hints=(
                [] if row.get("channel") == "供销分销" else list(receiver_hints.get(order_id, {}).values())
            ),
            distributor_id=str(distributor_id) if row.get("channel") == "供销分销" and distributor_id else None,
            customer_name=customer.name if customer and customer.deleted_at is None else None,
            salesperson_name=salesperson.name if salesperson else None,
        )
    return ok(result)


@router.get("/orders/jst/{jst_order_id}")
async def get_jst_order_detail(
    jst_order_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    """聚水潭订单详情页：订单头 + 下单明细 + 每批出库（快递、金额、商品）。

    2026-12-11 主人：订单号点进去要独立页面，出库信息一次看全，不再挤在列表弹窗里。
    """
    from app.core.timebase import to_business
    from app.modules.order.jst_after_sales import after_sales_for_order
    from app.modules.order.jst_repeat import repeat_info
    from app.modules.order.jst_order_read import assigned_orders_stmt
    from app.modules.order.jst_order_store import JstOrder, fill_distributor_names, grouped_outbound, original_order_id, shipment_order_fields
    from app.modules.order.jst_paid import exported_supply_totals, needs_supply_export
    from app.modules.order.jst_overpayment import payment_warning
    from app.modules.shipment.model import JstShipment, JstShipmentItem
    from app.modules.shipment.service import order_link_map
    from app.modules.user.model import User

    def qty_text(value):
        return format(value.normalize(), "f") if value is not None else None

    def money_text(value):
        return str(value) if value is not None else None

    owner_ids = await scoped_owner_ids(session, user)
    root = await session.scalar(select(original_order_id()).where(JstOrder.order_id == jst_order_id))
    if root is not None and owner_ids is not None:
        allowed = await session.scalar(
            select(JstShipment.id).where(
                JstShipment.o_id == jst_order_id,
                JstShipment.o_id.in_(assigned_orders_stmt(owner_ids)),
            ).limit(1),
        )
        if allowed is None:
            raise AppError(ErrorCode.NOT_FOUND, "找不到该订单", 404)

    root = root or jst_order_id
    batches = [batch for _, batch in (await session.execute(grouped_outbound(
        [root], owner_ids=owner_ids,
    ))).all()]

    if not batches:
        raise AppError(ErrorCode.NOT_FOUND, "找不到有已确认出库的订单", 404)

    order = await session.get(JstOrder, root)
    snapshot_restricted = owner_ids is not None and any(batch.o_id != root for batch in batches)
    if snapshot_restricted:
        order = None
    payload = dict(order.payload or {}) if order else shipment_order_fields(batches[0])
    await fill_distributor_names(session, [payload])
    paid_amount = payload.get("paid_amount")
    if not snapshot_restricted and needs_supply_export(payload if order else {}, batches):
        totals = (await exported_supply_totals(session, {root})).get(root)
        if totals:
            if paid_amount is None:
                paid_amount = money_text(totals[0])
            if payload.get("amount") is None:
                payload = {**payload, "amount": money_text(totals[1])}

    items_map: dict[int, list[dict]] = {}
    if batches:
        item_rows = (await session.execute(
            select(JstShipmentItem)
            .where(JstShipmentItem.shipment_id.in_([batch.id for batch in batches]))
            .order_by(JstShipmentItem.id),
        )).scalars().all()
        for item in item_rows:
            items_map.setdefault(item.shipment_id, []).append({
                "sku": item.sku_id, "name": item.name, "qty": qty_text(item.qty),
                "sale_price": money_text(item.sale_price), "sale_amount": money_text(item.sale_amount),
                "base_price": money_text(item.base_price),
            })

    shipments = []
    for batch in batches:
        raw = batch.raw if isinstance(batch.raw, dict) else {}
        mobile = (batch.receiver_mobile or "").strip()
        shipments.append({
            "id": batch.id, "outbound_no": str(batch.io_id), "status": batch.status,
            "internal_order_no": str(batch.o_id),
            "io_date": to_business(batch.io_date).strftime("%Y-%m-%d %H:%M") if batch.io_date else None,
            "express_company": raw.get("logistics_company"), "express_no": raw.get("l_id"),
            "receiver_name": batch.receiver_name,
            "receiver_tail": mobile[-4:] if len(mobile) == 11 and mobile.isascii() and mobile.isdecimal() else "",
            "pay_amount": money_text(batch.pay_amount), "buyer_paid_amount": money_text(batch.buyer_paid_amount),
            "freight": money_text(batch.freight),
            "items": items_map.get(batch.id, []),
        })

    customer_ids = {b.customer_id for b in batches if b.customer_id is not None}
    sales_ids = {b.sales_owner_id for b in batches if b.sales_owner_id is not None}
    customer_name = None
    if len(customer_ids) == 1:
        customer = await session.get(Customer, next(iter(customer_ids)))
        if customer is not None and customer.deleted_at is None:
            customer_name = customer.name
    salesperson_name = None
    if len(sales_ids) == 1:
        salesperson = await session.get(User, next(iter(sales_ids)))
        salesperson_name = salesperson.name if salesperson else None
    physical_ids = {batch.o_id for batch in batches}
    linked = set((await order_link_map(session, physical_ids | ({root} if owner_ids is None else set()))).values())
    crm_id, crm_no = next(iter(linked)) if len(linked) == 1 else (None, None)
    case_order_ids = physical_ids | ({root} if owner_ids is None else set())
    from app.modules.order.jst_after_sales import service_orders
    service_parent, replacements = await service_orders(session, case_order_ids, owner_ids)
    after_sales = {}
    for order_id in sorted(case_order_ids):
        for case in await after_sales_for_order(session, order_id, unsupported_currency=bool(payload.get("unsupported_currency"))):
            after_sales.setdefault(case["case_id"], case)

    from app.core.config import settings
    freight_result = None
    if settings.jst_freight_start and user.has("price:manage") and not snapshot_restricted:
        from app.modules.order.jst_freight import summary
        freight_result = await summary(
            session, order, batches, shipments,
            has_service=bool(after_sales or replacements or service_parent),
        )
    return ok({
        "freight_result": freight_result,
        "order_id": str(root),
        "payment_warning": payment_warning({**payload, "paid_amount": paid_amount}) if order else None,
        "has_order_snapshot": order is not None,
        "order_snapshot_restricted": snapshot_restricted,
        "repeat": await repeat_info(session, order, batches[0].customer_id, owner_ids)
        if customer_name and all(b.customer_id for b in batches) else None,
        "online_order_no": order.online_order_no if order else payload.get("online_order_no"),
        "ordered_at": to_business(order.ordered_at).strftime("%Y-%m-%d %H:%M:%S") if order else None,
        "first_shipped_at": to_business(batches[0].io_date).strftime("%Y-%m-%d %H:%M:%S"),
        "shop": payload.get("shop"), "status": payload.get("status"),
        "channel": payload.get("channel"), "order_type": payload.get("order_type"),
        "amount": payload.get("amount"), "paid_amount": paid_amount,
        "paid_at": payload.get("paid_at"),
        "after_sales": list(after_sales.values()),
        "service_parent": service_parent, "replacements": replacements,
        "distributor_name": payload.get("distributor_name"),
        "sales_staff_name": payload.get("sales_staff_name"),
        "customer_name": customer_name, "salesperson_name": salesperson_name,
        "crm_order_id": crm_id, "crm_order_no": crm_no,
        "items": payload.get("items") or [],
        "shipments": shipments,
    })


@router.get("/orders/jst/{jst_order_id}/shipments/{shipment_id}")
async def get_jst_order_shipment(
    jst_order_id: int,
    shipment_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.order.jst_order_read import assigned_orders_stmt
    from app.modules.order.jst_order_store import JstOrder, confirmed_outbound_filters, original_order_id, shipment_order_key
    from app.modules.shipment.model import JstShipment, JstShipmentItem

    root = await session.scalar(select(original_order_id()).where(JstOrder.order_id == jst_order_id))
    key = shipment_order_key()
    visible = (select(JstShipment.id).outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
               .where(JstShipment.id == shipment_id, key == (root or jst_order_id), *confirmed_outbound_filters()))
    owner_ids = await scoped_owner_ids(session, user)
    if owner_ids is not None:
        allowed = assigned_orders_stmt(owner_ids)
        visible = visible.where(JstShipment.o_id.in_(allowed))
        if root is not None:
            visible = visible.where(literal(jst_order_id).in_(allowed))
    if await session.scalar(visible) is None:
        raise AppError(ErrorCode.NOT_FOUND, "找不到该订单的出库批次", 404)
    items = (await session.execute(
        select(JstShipmentItem.ioi_id, JstShipmentItem.sku_id, JstShipmentItem.name, JstShipmentItem.qty)
        .where(JstShipmentItem.shipment_id == shipment_id).order_by(JstShipmentItem.id),
    )).mappings().all()
    return ok({"items": [dict(item) for item in items]})


@router.get("/orders/{order_id}")
async def get_order(
    order_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    order = await svc.get_visible_order(session, user, order_id)
    ctx = await svc.order_context(session, [order])
    return ok(
        svc.serialize_order(
            order,
            customer_name=ctx["customers"].get(order.customer_id),
            owner_name=ctx["owners"].get(order.owner_id) if order.owner_id else None,
            sales_owner_name=(
                ctx["owners"].get(order.sales_owner_id) if order.sales_owner_id else None
            ),
            received_amount=ctx["received"].get(order.id, 0),
            item_count=ctx["counts"].get(order.id, 0),
            return_offset_amount=ctx["return_offsets"].get(order.id, 0),
        )
    )


@router.patch("/orders/{order_id}")
async def update_order(
    order_id: int,
    payload: OrderUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    before = svc.serialize_order(order)

    data = payload.model_dump(exclude_unset=True)
    # 交期**不允许在这里直接改**（P1）：这条路径不会重排跟单节点与发货批次，
    # 改完交期与计划日就静默脱节——页面上看着改了，实际计划还按老交期排，
    # 逾期提醒也跟着错。要走「交期变更单」：先预览受影响面、再由责任人确认。
    if "delivery_date" in data and data["delivery_date"] != order.delivery_date:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "改交期请走「交期变更」：先预览受影响的节点与批次，再由责任人确认，"
            "系统会在确认时一并重排计划日期。直接改交期不会重排计划，"
            "会造成交期与计划日脱节",
            422,
        )
    # 改的是「当前负责人」（谁跟进、谁看得见），**不动 sales_owner_id**：
    # 签单归属创建时写死，换人跟进不改变这张单的业绩算谁的（文档 :61）。
    #
    # ⚠️ 这里必须用 `"owner_id" in data` 而不是 `data.get("owner_id") is not None`
    # （审查 B2-01）。原来的写法只看"值非空"，于是：
    #   - `{"owner_id": null}` 直接**跳过整个权限分支**，
    #   - 而下面那个 `for field, value in data.items(): setattr(...)` 是无差别写入，
    #     照样把 `owner_id` 置成 NULL —— **等于用"清空"绕过了 order:assign**。
    # 实测：只有 order:manage 的账号改成别人 → 403（对），但传 null → 200 且负责人被清空。
    if "owner_id" in data:
        if data["owner_id"] is None:
            # 订单**不允许没有负责人**：负责人是"谁跟进、谁看得见"的依据，
            # 清空之后原负责人自己都查不到这张单，等于把单据丢进黑洞。
            # 不打算换人就别传这个字段。
            raise AppError(
                ErrorCode.PARAM_ERROR,
                "订单必须有人负责，不能清空；要换人请传新的 owner_id",
                422,
            )
        # 转移负责人需要**独立授权**（P1）：这是归属类动作，能把单子划到任何人名下。
        # 日常 order:manage 不该自带这个能力——否则"能改单"就等于"能抢单"。
        if not user.has("order:assign"):
            raise AppError(
                ErrorCode.FORBIDDEN, "转移订单负责人需要「转移订单负责人」权限", 403
            )
        owner = await session.get(User, data["owner_id"])
        if owner is None:
            raise AppError(ErrorCode.NOT_FOUND, f"负责人 id={data['owner_id']} 不存在", 404)
        if owner.status != "active":
            raise AppError(
                ErrorCode.PARAM_ERROR, f"负责人「{owner.name}」已停用，不能接收订单", 422
            )
        # B04-04：目标必须落在操作者的数据范围内（与创建订单、打样转交同一判据）。
        # 原来的"存在 + 在职"只挡住了不存在的 id，主管可以把单子转到外部门，
        # 转完连自己都按范围看不到了。
        await ensure_in_scope(session, user, owner_id=data["owner_id"], label="负责人")

    for field, value in data.items():
        setattr(order, field, value)
    # 兜底：任何路径都不许把已有订单的负责人留空（数据库列可空，靠代码守住）
    if order.owner_id is None:
        raise AppError(
            ErrorCode.PARAM_ERROR, "订单必须有人负责，不能清空负责人", 422
        )
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="order",
        business_id=order.id,
        before=before,
        after=svc.serialize_order(order),
        ip=client_ip(request),
    )
    await session.commit()
    return ok(svc.serialize_order(order), "已保存")


@router.get("/orders/{order_id}/items")
async def list_order_items(
    order_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    await svc.get_visible_order(session, user, order_id)
    rows = (
        await session.execute(
            select(SalesOrderItem, Sku.sku_code)
            .outerjoin(Sku, Sku.id == SalesOrderItem.sku_id)
            .where(SalesOrderItem.order_id == order_id)
            .order_by(SalesOrderItem.id.asc())
        )
    ).all()
    return ok([svc.serialize_item(item, code) for item, code in rows])


@router.get("/orders/{order_id}/milestones")
async def list_milestones(
    order_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    """跟单里程碑（领导模块⑤）：首次访问建立六个空计划节点；计划必须经责任人确认。

    ⚠️ 建完节点要**立刻按财务事实同步一次**（第三批审查 P1，2026-10-12）：
    先确认回款、后首次打开这一页时，节点是这次才建出来的，而回款确认那一刻
    还没有节点可同步 —— 不在这里补一次，两个收款节点会永远空着。

    ⚠️ **取订单必须带锁**（第三批复审遗留 P1，2026-10-12 真库复现）：
    这个 GET 会**写库**（建节点 + 按财务事实同步），而它读的"应收合计 / 已确认收款"
    是财务那边随时会改的事实。不加锁就是典型的"读旧汇总、写覆盖"：

        T1 页面 GET   : 读订单(不加锁) → 建节点 → 汇总 = 应收100/已收100
        T2 财务改应收 : 取订单锁 → 应收改 200 → 节点转 partial → 提交
        T1 页面 GET   : 拿旧汇总判定"已收齐" → 把「收款」节点写成完成 → 提交
        终态：应收 200、已收 100，**收款节点却是完成** —— 钱没到齐却说收齐了

    最后一句尤其危险：订单页会显示"款已收齐"，看的人据此**不再催款**。
    财务那条路（`get_visible_plan(for_update=True)`）本来就按"订单 → 节点"取锁，
    所以 GET 只要取同一把订单锁就能排进同一条队列；**锁序也一致**（都是先订单）。
    复现与修复的验证：`scripts/check_milestone_lock_race.py`（真库两会话）。
    """
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    rows = await milestones_svc.ensure_initialized(
        session, order.id, order.delivery_date, created_by=user.id
    )
    await milestones_svc.sync_payment_milestones(
        session, order.id, operator_id=user.id
    )
    await session.commit()  # 初始化行要落库，否则下次访问会重复初始化
    # 说明：同步改的就是上面这批行对象（会话是 expire_on_commit=False，
    # 提交后属性仍在内存里，值与库一致），所以下面直接序列化它们，不用再查一遍。
    today = today_business()
    # 责任人姓名随节点一起返回：前端下拉已改成按需搜索，不能再用「前 100 个用户」
    # 去反查姓名，否则第 101 位以后的责任人在表里显示成横杠。
    owner_ids = {r.owner_id for r in rows if r.owner_id}
    owner_names: dict[int, str] = {}
    if owner_ids:
        owner_names = {
            uid: name
            for uid, name in (
                await session.execute(select(User.id, User.name).where(User.id.in_(owner_ids)))
            ).all()
        }
    scope = milestones_svc.effective_scope(order)
    items = [
        {
            "id": r.id,
            "node": r.node,
            "label": milestones_svc.node_label(r.node),
            "planned_date": r.planned_date,
            "actual_date": r.actual_date,
            "status": milestones_svc.row_status(r, today),
            "status_label": milestones_svc.STATUS_LABELS[
                milestones_svc.row_status(r, today)
            ],
            # 方案 :103：责任人 / 来源证据 / 逾期原因
            "owner_id": r.owner_id,
            "owner_name": owner_names.get(r.owner_id) if r.owner_id else None,
            "evidence": r.evidence,
            "overdue_reason": r.overdue_reason,
            "remark": r.remark,
            "skip_reason": r.skip_reason, "skipped_by": r.skipped_by, "skipped_at": r.skipped_at,
        }
        for r in rows
        if (
            r.node not in milestones_svc.NODE_LABELS
            or r.node in scope
            or r.actual_date is not None
            or r.skipped_at is not None
        )
    ]
    return ok(items)


@router.patch("/orders/{order_id}/milestone-scope")
async def update_milestone_scope(
    order_id: int,
    payload: MilestoneScopeUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """保存本单适用的跟单节点；未勾选节点退出倒排、影响面和提醒。"""
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    before = milestones_svc.scope_payload(order)
    nodes = await milestones_svc.set_scope(
        session, order, payload.nodes, operator_id=user.id
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="update_milestone_scope",
        business_type="order",
        business_id=order.id,
        before={"nodes": before},
        after={"nodes": nodes},
        ip=client_ip(request),
    )
    await session.commit()
    return ok({"nodes": nodes}, "节点范围已保存")


@router.patch("/orders/{order_id}/milestones/{milestone_id}")
async def update_milestone(
    order_id: int,
    milestone_id: int,
    payload: MilestoneUpdate,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """登记实际日期 / 调整计划日期 / 备注（exclude_unset：不传的字段不动）。"""
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    from app.modules.order.schedule import lock_order
    await lock_order(session, order)
    row = (await session.execute(select(OrderMilestone).where(OrderMilestone.id == milestone_id)
           .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if row is None or row.order_id != order.id:
        raise AppError(ErrorCode.NOT_FOUND, "里程碑不存在", 404)
    data = payload.model_dump(exclude_unset=True)
    if "owner_id" in data and data["owner_id"] is not None:
        owner = await session.get(User, data["owner_id"])
        if owner is None:
            raise AppError(ErrorCode.NOT_FOUND, f"责任人 id={data['owner_id']} 不存在", 404)
        if owner.status != "active":
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                f"责任人「{owner.name}」已停用，请选择在职责任人",
                422,
            )
    # 动态批次节点（「第 N 批发货」）的计划日/实际日是**批次那一份事实的投影**，
    # 只能由批次的创建、交期变更、发货登记来改。这里放开就会两边各存一份日期：
    # 之后按期平移各走各的，越差越远；还会出现"节点显示已发货、批次仍待发"。
    if row.node.startswith(milestones_svc.BATCH_NODE_PREFIX):
        blocked = [field for field in ("planned_date", "actual_date") if field in data]
        if blocked:
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                "「第 N 批发货」节点的计划日/实际日跟随对应批次，"
                "请在批次上调整计划或登记发货，不要单独改这个节点",
                422,
            )
    # 固定节点里也有几个是**真实事实的投影**（issue #11 实测的反例：
    # 手填「首批发货」「收款」的实际日，节点显示完成，而同一张单实发 0、到账 0）。
    # 与动态批次节点同一条道理：一件事只能有一个来源。计划日仍可调。
    if row.node in milestones_svc.DERIVED_NODES and "actual_date" in data:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"「{milestones_svc.node_label(row.node)}」的实际日期不能直接填 —— "
            f"{milestones_svc.DERIVED_NODES[row.node]}。"
            "（计划日期仍可调整；确属历史补录请在备注里写明依据）",
            422,
        )
    # 没有系统事实可派生的节点（签约、产前样）只能人工登记，
    # 但登记后要**标明是人工声明**，不能与已验证事实混成同一类。
    if (
        row.node in milestones_svc.MANUAL_NODES
        and data.get("actual_date") is not None
        and "evidence" not in data
    ):
        data["evidence"] = milestones_svc.MANUAL_EVIDENCE_TAG
    before = {
        "node": row.node,
        "planned_date": str(row.planned_date),
        "actual_date": str(row.actual_date),
        "owner_id": row.owner_id,
        "evidence": row.evidence,
        "overdue_reason": row.overdue_reason,
        "remark": row.remark,
        "skipped_at": str(row.skipped_at),
        "skip_reason": row.skip_reason,
        "skipped_by": row.skipped_by,
    }
    skipped = data.pop("skipped", None)
    if skipped is True:
        if row.actual_date or data.get("actual_date"):
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已实际完成的节点不能标为不适用", 422)
        reason = (data.get("skip_reason") or "").strip()
        if not reason:
            raise AppError(ErrorCode.PARAM_ERROR, "跳过节点必须填写原因", 422)
        data["skip_reason"] = reason
        row.skip_reason = reason
        row.skipped_by = user.id
        row.skipped_at = datetime.now(UTC)
    elif skipped is False:
        row.skip_reason = None
        row.skipped_by = None
        row.skipped_at = None
        data.pop("skip_reason", None)
    elif "skip_reason" in data:
        raise AppError(ErrorCode.PARAM_ERROR, "修改跳过原因时请同时提交 skipped=true", 422)
    if row.skipped_at and data.get("actual_date"):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "请先恢复适用，再登记实际完成日期", 422)
    for field, value in data.items():
        setattr(row, field, value)
    await session.flush()
    await write_audit(
        session,
        operator_id=user.id,
        action="update",
        business_type="order_milestone",
        # 审计统一记订单 id（replan 也是订单 id）：按订单查"跟单改动史"才查得全
        business_id=order.id,
        before=before,
        after={
            "node": row.node,
            "planned_date": str(row.planned_date),
            "actual_date": str(row.actual_date),
            "owner_id": row.owner_id,
            "evidence": row.evidence,
            "overdue_reason": row.overdue_reason,
            "remark": row.remark,
            "skipped_at": str(row.skipped_at),
            "skip_reason": row.skip_reason,
            "skipped_by": row.skipped_by,
        },
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        {
            "id": row.id,
            "node": row.node,
            "label": milestones_svc.node_label(row.node),
            "planned_date": row.planned_date,
            "actual_date": row.actual_date,
            "status": milestones_svc.row_status(row, today_business()),
            "status_label": milestones_svc.STATUS_LABELS[
                milestones_svc.row_status(row, today_business())
            ],
            "owner_id": row.owner_id,
            "evidence": row.evidence,
            "overdue_reason": row.overdue_reason,
            "remark": row.remark,
            "skip_reason": row.skip_reason, "skipped_by": row.skipped_by, "skipped_at": row.skipped_at,
        },
        "里程碑已更新",
    )


@router.post("/orders/{order_id}/schedule-changes/preview")
async def preview_schedule_change(
    order_id: int,
    payload: ScheduleChangeCreate,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    """改交期前先看"会动到谁"（方案 :105「展示受影响节点及批次」）。只算不改。"""
    from app.modules.order import schedule as schedule_svc

    order = await svc.get_visible_order(session, user, order_id)
    return ok(await schedule_svc.preview(session, order, payload.new_delivery_date,
        delivery_kind=payload.delivery_kind, transit_days=payload.transit_days, plan_offsets=payload.plan_offsets))


@router.post("/orders/{order_id}/schedule-changes")
async def create_schedule_change(
    order_id: int,
    payload: ScheduleChangeCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """生成交期变更单（待责任人确认）。**未确认前不动任何计划日期。**"""
    from app.modules.order import schedule as schedule_svc

    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    row = await schedule_svc.create_change(
        session, order, user=user,
        new_delivery_date=payload.new_delivery_date, reason=payload.reason,
        delivery_kind=payload.delivery_kind, transit_days=payload.transit_days, plan_offsets=payload.plan_offsets,
    )
    await write_audit(
        session, operator_id=user.id, action="create_schedule_change",
        business_type="order", business_id=order.id,
        after={"change_id": row.id, "new_delivery_date": str(row.new_delivery_date)},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        schedule_svc.serialize_change(row, names={user.id: user.name}),
        "已生成交期变更单，待责任人确认后才重排计划",
    )


@router.get("/orders/{order_id}/schedule-changes")
async def list_schedule_changes(
    order_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    """变更历史：每张单都留着当时的前后版本对比。"""
    from app.modules.order import schedule as schedule_svc
    from app.modules.order.model import OrderScheduleChange

    order = await svc.get_visible_order(session, user, order_id)
    rows = list(
        (
            await session.execute(
                select(OrderScheduleChange)
                .where(OrderScheduleChange.order_id == order.id)
                .order_by(OrderScheduleChange.id.desc())
            )
        ).scalars().all()
    )
    # 交期记录要显示"谁确认的"，不能把用户表主键直接端给前端。
    user_ids = {r.owner_id for r in rows if r.owner_id} | {
        r.confirmed_by for r in rows if r.confirmed_by
    }
    names: dict[int, str] = {}
    if user_ids:
        name_rows = await session.execute(
            select(User.id, User.name).where(User.id.in_(user_ids))
        )
        names = dict(name_rows.all())
    return ok([schedule_svc.serialize_change(r, names=names) for r in rows])


@router.post("/orders/{order_id}/schedule-changes/{change_id}/confirm")
async def confirm_schedule_change(
    order_id: int,
    change_id: int,
    payload: ScheduleChangeConfirm,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """责任人确认：这一刻才真正改交期、重排节点与批次计划日。"""
    from app.modules.order import schedule as schedule_svc
    from app.modules.order.model import OrderScheduleChange

    # ⚠️ **先锁订单行、再判可见性与资格**（第十批审查 ⑤，2026-10-13）。
    #
    # 原来这里是无锁读（`get_visible_order` 不取锁）+ 无锁 `session.get(变更单)`：
    # 旧负责人先过权限检查、随后在订单锁上等待；主管用真实接口转移负责人并提交；
    # 旧请求拿到锁后**不再重查范围**，照样确认成功并改掉交期。
    #
    # 与里程碑那条同一手法（`GET /milestones` 用 `for_update=True`）：
    # 锁住并**刷新**订单，后面的"还在我的范围内吗 / 我还是责任人吗"都基于锁内最新事实。
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    row = (
        await session.execute(
            select(OrderScheduleChange)
            .where(OrderScheduleChange.id == change_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if row is None or row.order_id != order.id:
        raise AppError(ErrorCode.NOT_FOUND, "交期变更单不存在", 404)
    # 「责任人确认」要真的是责任人：只查 order:manage + 可见性的话，
    # 任何能改订单的同事都能替别人确认，这个动作就成了摆设。
    # 例外是主管（order:assign 是归属类独立授权）：交接/离职后需要有人收口。
    #
    # ⚠️ 这段必须在**锁内**读：`order` 此刻已刷新，且 `row` 也是锁内最新值，
    # 否则"转移之后旧负责人仍能确认"这个洞就还在。
    if row.owner_id and user.id != row.owner_id and not user.has("order:assign"):
        raise AppError(
            ErrorCode.FORBIDDEN,
            "该交期变更单应由责任人确认（当前记录的责任人不是您）；"
            "若已交接，请让有「转移订单负责人」权限的主管确认",
            403,
        )
    row = await schedule_svc.confirm_change(
        session, order, row, user=user, remark=payload.remark
    )
    applied = (row.affected or {}).get("applied", {})
    await followup_service.record_and_notify(
        session, customer_id=order.customer_id, operator_id=user.id, owner_id=order.owner_id,
        title="确认交期变更",
        content=f"订单 {order.order_no} 交期变更编号 {row.id} 已确认："
                f"客户要求日期 {applied.get('old_delivery_date') or '未设置'} → {row.new_delivery_date}"
                f"；类型：{'到货日' if order.delivery_kind == 'arrival' else '发货日'}"
                f"；运输 {order.transit_days} 天；计划发货日 {applied.get('new_shipment_date')}"
                + (f"；原因：{row.reason}" if row.reason else ""),
        business_type="order", business_id=order.id, order_id=order.id,
        event_key=f"order:schedule_confirm:{row.id}",
    )
    await write_audit(
        session, operator_id=user.id, action="confirm_schedule_change",
        business_type="order", business_id=order.id,
        after={"change_id": row.id, "delivery_date": str(order.delivery_date)},
        ip=client_ip(request),
    )
    await session.commit()
    await notification_service.dispatch_after_commit(session)
    return ok(
        schedule_svc.serialize_change(row, names={user.id: user.name}),
        "已确认，节点与批次计划日已重排",
    )


@router.post("/orders/{order_id}/schedule-changes/{change_id}/cancel")
async def cancel_schedule_change(
    order_id: int,
    change_id: int,
    payload: ScheduleChangeCancel,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """作废待确认的交期变更单。

    没有这条出口，库级"一单只允许一张 pending"的部分唯一索引会把该订单之后的
    交期变更**永久堵死**。权限与确认一致：责任人本人，或有 order:assign 的主管。
    """
    from app.modules.order import schedule as schedule_svc
    from app.modules.order.model import OrderScheduleChange

    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    row = await session.get(OrderScheduleChange, change_id)
    if row is None or row.order_id != order.id:
        raise AppError(ErrorCode.NOT_FOUND, "交期变更单不存在", 404)
    if row.owner_id and user.id != row.owner_id and not user.has("order:assign"):
        raise AppError(
            ErrorCode.FORBIDDEN,
            "该交期变更单应由责任人处理；若已交接，请让有「转移订单负责人」权限的主管处理",
            403,
        )
    row = await schedule_svc.cancel_change(
        session, order, row, user=user, reason=payload.reason
    )
    await write_audit(
        session, operator_id=user.id, action="cancel_schedule_change",
        business_type="order", business_id=order.id,
        after={"change_id": row.id, "reason": row.cancel_reason},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        schedule_svc.serialize_change(row, names={user.id: user.name}),
        "已作废，该订单可以重新发起交期变更",
    )


@router.post("/orders/{order_id}/milestones/replan")
async def replan_milestones(
    order_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """旧重排入口已停用，统一使用预览及责任人确认。"""
    await svc.get_visible_order(session, user, order_id)
    raise AppError(ErrorCode.STATUS_NOT_ALLOWED,
                   "请使用交期与计划预览，生成待确认记录后由责任人确认生效", 422)


@router.get("/orders/{order_id}/status-history")
async def status_history(
    order_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    # 先校验订单在数据范围内（实测确认此前能直接读别人的履约变更历史）
    await svc.get_visible_order(session, user, order_id)
    rows = (
        await session.execute(
            select(OrderStatusHistory, User.name)
            .outerjoin(User, User.id == OrderStatusHistory.operator_id)
            .where(OrderStatusHistory.order_id == order_id)
            .order_by(OrderStatusHistory.id.asc())
        )
    ).all()
    return ok(
        [
            {
                "id": row.id,
                "old_status": row.old_status,
                "old_status_label": ORDER_STATUS_LABEL.get(row.old_status or "", row.old_status),
                "new_status": row.new_status,
                "new_status_label": ORDER_STATUS_LABEL.get(row.new_status, row.new_status),
                "source": row.source,
                "operator_name": name,
                "remark": row.remark,
                "created_at": row.created_at,
            }
            for row, name in rows
        ]
    )


@router.post("/orders/{order_id}/restore")
async def restore_order(
    order_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """恢复已取消的订单（不重建、保留原编号与关联）。

    只恢复订单本身的状态；取消时连带处理的待确认回款、应收计划与未发货批次
    保持已取消，按需重新登记/生成——系统不替人"复活"财务与履约单据。
    已发生发货或已有已确认回款的取消单不能恢复（那些是既成事实）。
    """
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    if order.status != "cancelled":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "只有已取消的订单可以恢复", 422)
    shipped = (
        await session.execute(
            select(func.count())
            .select_from(OrderShipmentBatch)
            .where(
                OrderShipmentBatch.order_id == order.id,
                OrderShipmentBatch.status == "shipped",
            )
        )
    ).scalar_one()
    if shipped:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "该订单已有发货记录，不能恢复；请重新建单",
            422,
        )
    confirmed = (
        await session.execute(
            select(func.count())
            .select_from(PaymentRecord)
            .where(
                PaymentRecord.order_id == order.id,
                PaymentRecord.status == "confirmed",
            )
        )
    ).scalar_one()
    if confirmed:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "该订单已有已确认回款，不能恢复；请先由财务处理回款",
            422,
        )
    previous = (
        await session.execute(
            select(OrderStatusHistory.old_status)
            .where(
                OrderStatusHistory.order_id == order.id,
                OrderStatusHistory.new_status == "cancelled",
            )
            .order_by(OrderStatusHistory.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    restore_to = previous if previous in ("pending", "in_production") else "pending"
    before = svc.serialize_order(order)
    await svc.change_status(
        session,
        order,
        new_status=restore_to,
        operator_id=user.id,
        remark="恢复已取消订单",
        allow_restore=True,
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="restore",
        business_type="order",
        business_id=order.id,
        before=before,
        after=svc.serialize_order(order),
        ip=client_ip(request),
    )
    await session.commit()
    label = ORDER_STATUS_LABEL.get(restore_to, restore_to)
    return ok(
        svc.serialize_order(order),
        f"订单已恢复为「{label}」；原应收计划与发货批次仍为已取消，请按需重新生成或重排",
    )


@router.post("/orders/{order_id}/status")
async def change_status(
    order_id: int,
    payload: OrderStatusChange,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """更新订单的**履约**状态（待生产 / 生产中 / 已发货 / 已签收 / 已完成）。

    ⚠️ **不接受 `cancelled`**（2026-10-06 收口）：把状态改成"已取消"看起来只是
    改一个字段，但取消订单要连带处理钱和账 —— 专用接口 `POST /orders/{id}/cancel`
    会做四件事：已确认回款直接拒绝取消、待确认回款随单驳回、未回清的应收计划
    置为 `cancelled` 以停止催收、未发货批次随单取消。

    之前前端把这个下拉里也放了"已取消"，等于告诉用户"这也是一种状态"，
    点下去却只改了状态位：订单显示已取消，**催收和逾期提醒照旧发**，
    已收到钱的订单也能取消。所以这里从服务端也堵一道 —— 换个入口也绕不过去，
    规则只认一个出口。
    """
    if payload.status == "cancelled":
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "取消订单会连带作废应收计划、驳回待确认回款，请走「取消订单」"
            "（POST /orders/{id}/cancel），不要用更新履约状态代替",
            422,
        )
    # 状态切换先锁整单：与"登记发货"并发时，两边都必须串行化，
    # 否则同一时刻可能既取消成功又发货成功（第一批返修 §3.5）。
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    if payload.status == "shipped" and order.status not in ("shipped", "cancelled"):
        shipments = await svc.order_shipments(session, order)
        if Decimal(shipments["summary"]["shipped_exact"]) <= 0:
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                f"请先在「发货批次」登记实际发货数量，再将订单标为{ORDER_STATUS_LABEL[payload.status]}。",
                422,
            )
    before_status = order.status
    finance_after: dict | None = None
    if payload.status == "completed":
        from app.modules.payment import service as payment_service

        # 真正的完成闸门在 `order.service.change_status`（ERP 回调也共用）；
        # 这里只取一份财务快照写审计，不重复判一次。
        finance_after = await payment_service.order_finance_summary(session, order.id)
    await svc.change_status(
        session, order, new_status=payload.status, operator_id=user.id, remark=payload.remark
    )
    audit_after = {"status": payload.status}
    if before_status == "delivered" and payload.status in ("pending", "in_production", "shipped"):
        audit_after["remark"] = (payload.remark or "").strip()
    if finance_after is not None:
        audit_after.update({
            "remark": (payload.remark or "").strip() or None,
            "unreceived_amount": finance_after.get("unreceived_amount_exact"),
        })
    await write_audit(
        session,
        operator_id=user.id,
        action="change_status",
        business_type="order",
        business_id=order.id,
        before={"status": before_status},
        after=audit_after,
        ip=client_ip(request),
    )
    await session.commit()
    # 文案带上订单号：这句话是全局浮层，用户切到别的页面还会挂几秒，
    # 只写"已更新为「已发货」"根本对不上是哪个订单。
    return ok(
        svc.serialize_order(order),
        f"{order.order_no} 的履约状态已更新为「{ORDER_STATUS_LABEL.get(payload.status)}」",
    )


@router.post("/orders/{order_id}/cancel")
async def cancel_order(
    order_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
    payload: OrderCancel | None = None,
):
    """取消订单（方案 §5：取消规则显式化，默认口径如下——要改先改这里）。

    1. 已有**已确认**回款 → 拒绝取消：钱不能随订单静默作废，先人工处理回款；
    2. 待确认回款 → 随订单一并驳回（登记原因）；
    3. 未回清的应收计划 → 状态置 `cancelled`，不再派催收/逾期提醒；
    4. 商机成交状态**不自动回退**：成交是已发生的商业事实，撤销成交走
       `POST /opportunities/{id}/lose`（先失单再重建）由人工评估——
       这条默认口径如与业务不符，改这里并在方案 §8 补一条 D 决策。
    """
    # 取消是不可逆的终态动作，先锁整单：与"登记发货"并发时只能有一个成功
    # （第一批返修 §3.5：「同一时刻不能既取消又发货成功」）。
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    before_status = order.status

    from app.modules.payment.model import PaymentRecord, ReceivablePlan

    plans = (
        await session.execute(
            select(ReceivablePlan).where(ReceivablePlan.order_id == order.id)
        )
    ).scalars().all()
    plan_ids = [plan.id for plan in plans]
    # B04-19：审计要能复算"取消时这单的应收与待确认回款分别是什么"，
    # 必须在下面改状态**之前**留快照。
    plan_snapshot = [
        {"id": plan.id, "amount": plan.amount, "status": plan.status,
         "due_date": plan.due_date.isoformat() if plan.due_date else None}
        for plan in plans
    ]

    # 以订单 id 为准统计回款。`receivable_plan_id` 是可空的：历史上存在未挂
    # 应收节点的回款，而确认入口也仍允许这类记录完成确认。只按 plan_ids
    # 查会漏掉它们，导致“已有已确认回款”的订单被取消，账上留下订单已取消、
    # 钱却已确认的矛盾状态。
    confirmed = (
        await session.execute(
            select(func.count())
            .select_from(PaymentRecord)
            .where(
                PaymentRecord.order_id == order.id,
                PaymentRecord.status == "confirmed",
            )
        )
    ).scalar_one()
    if confirmed:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"该订单有 {confirmed} 笔已确认回款，不能直接取消；请财务先在「回款记录」作废已确认回款，再取消订单",
            422,
        )

    # 已签合同 = 已经对外生效的履约依据（第七批 P1-3）。
    #
    # 取消订单**完全不动合同**：合同不会跟着作废、也不会被删除，于是"订单已取消、
    # 合同仍已签署"会一直挂在台账上。审查用受控交错复现了这个终态：签署先读到
    # 订单有效，取消后提交，签署再落库 —— 签署时间甚至晚于取消时间。
    #
    # 两层修法缺一不可：
    #   ① 本闸：已签合同 → 直接拒绝取消（这一层管"签完之后"）；
    #   ② 签署路径锁订单行（`contract/service._ensure_signable_source`）——
    #      那一层管"正在签"：取消必须在签署事务结束后才能拿到订单锁。
    # 只在签署侧加锁、不在取消侧加闸，会得到"锁等到了、签也签完了、取消照做"，
    # 终态依旧是订单取消 + 合同已签（我按这条顺序实测过，确实还复现）。
    from app.modules.contract.model import ContractDocument

    signed_contracts = (
        await session.execute(
            select(func.count())
            .select_from(ContractDocument)
            .where(
                ContractDocument.order_id == order.id,
                ContractDocument.status == "signed",
            )
        )
    ).scalar_one()
    if signed_contracts:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"该订单有 {signed_contracts} 份已签署的合同，不能直接取消："
            "合同是对外生效的履约依据，取消订单不会让它失效。"
            "请先在合同台账把这些合同作废（说明原因）或另出补充协议，再取消订单",
            422,
        )

    # 待确认回款随订单驳回
    pending_payments = (
        await session.execute(
            select(PaymentRecord).where(
                PaymentRecord.order_id == order.id,
                PaymentRecord.status == "pending",
            )
        )
    ).scalars().all()
    pending_payment_snapshot = [
        {"id": payment.id, "amount": payment.received_amount,
         "receivable_plan_id": payment.receivable_plan_id}
        for payment in pending_payments
    ]
    if pending_payments:
        for payment in pending_payments:
            payment.status = "rejected"
            # 凭证说明是原登记事实，取消原因另写审计；拼接会超过 String(255)
            # 并使合法的 255 字凭证在取消时撞库，也会覆盖原始财务说明。
            await write_audit(
                session, operator_id=user.id, action="reject", business_type="payment",
                business_id=payment.id, before={"status": "pending"},
                after={"status": "rejected", "comment": "订单取消，随单驳回"},
                ip=client_ip(request),
            )
    if plan_ids:
        # 未回清的应收计划置为已取消
        for plan in plans:
            if plan.status != "paid":
                plan.status = "cancelled"

    await svc.change_status(
        session,
        order,
        new_status="cancelled",
        operator_id=user.id,
        allow_cancel=True,
        remark=(payload.reason.strip() if payload and payload.reason else None),
    )
    # 未发货的批次随单取消；已发货批次是既成事实，保留原状
    planned_batches = (
        await session.execute(
            select(OrderShipmentBatch).where(
                OrderShipmentBatch.order_id == order.id,
                OrderShipmentBatch.status == "planned",
            )
        )
    ).scalars().all()
    for batch in planned_batches:
        batch.status = "cancelled"
    from app.modules.order.model import OrderScheduleChange

    pending_changes = (await session.execute(
        select(OrderScheduleChange).where(
            OrderScheduleChange.order_id == order.id, OrderScheduleChange.status == "pending"
        ).order_by(OrderScheduleChange.id).with_for_update()
        .execution_options(populate_existing=True)
    )).scalars().all()
    for change in pending_changes:
        change.status = "cancelled"
        change.cancel_reason = "订单取消，随单作废未生效的交期变更"
        change.cancelled_by = user.id
        change.cancelled_at = datetime.now(UTC)
        await write_audit(
            session, operator_id=user.id, action="cancel_schedule_change", business_type="order",
            business_id=order.id, before={"change_id": change.id, "status": "pending"},
            after={"change_id": change.id, "status": "cancelled", "reason": change.cancel_reason},
            ip=client_ip(request),
        )
    await write_audit(
        session,
        operator_id=user.id,
        action="cancel",
        business_type="order",
        business_id=order.id,
        before={"status": before_status},
        after={
            "status": "cancelled",
            "reason": payload.reason.strip() if payload and payload.reason else None,
            "order_total_amount": order.total_amount,
            "rejected_pending_payments": len(pending_payments),
            "rejected_pending_payment_rows": pending_payment_snapshot,
            "cancelled_receivable_plans": sum(1 for p in plans if p.status == "cancelled"),
            "receivable_plans": plan_snapshot,
            "opportunity_id": order.opportunity_id,
            "note": "商机成交状态未自动回退，如需撤销请人工评估",
        },
        ip=client_ip(request),
    )
    await session.commit()
    # 文案里原来写着"**回款未受影响**"—— 那句话是错的，而且把缺陷说成了设计意图：
    # 实际语义是「**已在途/已确认的回款不动**」（不删记录、不回退状态），
    # 但取消之后**不能再新登记、也不能再确认**（C5-01，2026-10-10 修）。
    # 两件事必须分开说，否则下一轮审查还会把它当"设计如此"放过。
    return ok(
        svc.serialize_order(order),
        "订单已取消（应收计划已同步取消；已有的回款记录保留，"
        "但不能再新登记或确认回款）",
    )


@router.post("/orders/{order_id}/sync-erp")
async def sync_erp(
    order_id: int,
    request: Request,
    confirm: bool = False,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """推送到 ERP/MES（订单详情页的「推送 ERP」按钮走这里）。

    原来这里只写一条 skipped 日志、返回"对方系统未接入"。现在接到真正的
    `erp` 模块：配置齐了就真推，没配就返回 50203 并说明缺哪个变量，
    两种情况都**不会**把订单标成已推送。
    实现见 `app/modules/erp/service.py`，调用方无感。

    ⚠️ **必须先确认**（审查 2026-10-10）：这是**写进外部系统**的动作，
    配置齐全时会真的在对方系统建单，本系统这边撤回不了。
    所以先让用户核对订单号、客户与金额。
    """
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    # 确认判据与文案**三个推单入口共用一份**（第二轮审查 P2，2026-10-12）：
    # 这里原来是就地写的一段，另两个入口（`/integrations/erp/orders` 与其 sync）
    # 完全没检查，知道路径就能绕过确认直接写进外部系统。
    await erp_service.ensure_push_confirmed(session, order=order, confirm=confirm)
    try:
        result = await erp_service.push_order(session, order=order, operator_id=user.id)
    except (ErpNotConfigured, ErpError) as error:
        await session.rollback()
        raise erp_translate(error) from error
    await write_audit(
        session,
        operator_id=user.id,
        action="sync_erp",
        business_type="order",
        business_id=order.id,
        after={"pushed": result["pushed"], "erp_order_id": result.get("erp_order_id")},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, result["message"])


@router.post("/orders/{order_id}/repurchase")
async def repurchase(
    order_id: int,
    payload: RepurchaseQuoteRequest,
    request: Request,
    user: CurrentUser = Depends(require_permission("quote:manage")),
    session: AsyncSession = Depends(get_db),
):
    """历史订单返单：按当前适用价格建立客户报价草稿，不创建商机。"""
    from app.modules.quote import service as quote_service
    from app.modules.quote.model import QuoteItem
    from app.core.trade_mode import ensure_currency_allowed
    order = await svc.get_visible_order(session, user, order_id)
    await ensure_currency_allowed(session, order.currency, label="原订单币种")
    reservation = await idempotency.reserve(
        session, user_id=user.id, action="order:repurchase", request_key=payload.request_key,
        payload={"order_id": order.id}, result_type="quote",
    )
    if reservation.should_replay:
        await quote_service.get_visible_quote(session, user, reservation.replay_id)
        return reservation.replay_payload
    items = (await session.execute(select(SalesOrderItem).where(
        SalesOrderItem.order_id == order.id).order_by(SalesOrderItem.id))).scalars().all()
    if not items:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "原订单没有可返单明细", 422)
    from app.modules.product.service import ensure_skus_for_new_business
    await ensure_skus_for_new_business(session, [item.sku_id for item in items if item.sku_id is not None])
    created = await quote_service.create_quote(
        session, user=user, customer_id=order.customer_id,
        remark=f"由订单 {order.order_no} 返单；价格按当前有效规则重新核对，运费须重新确认",
    )
    quote, version = created["_quote"], created["_version"]
    for source in items:
        original = await session.get(QuoteItem, source.quote_item_id) if source.quote_item_id else None
        if source.sku_id is None and (source.inquiry_id is None or original is None or original.inquiry_id != source.inquiry_id or original.quote_version_id != order.quote_version_id):
            raise AppError(ErrorCode.PARAM_ERROR, "原订单定制明细缺少完整需求与核价来源，请从定制需求重新发起报价", 422)
        item = await quote_service.build_item_snapshot(
            session, version=version, customer_id=order.customer_id, sku_id=source.sku_id,
            quantity=source.quantity, quoted_price=None if source.sku_id is not None else source.unit_price,
            logistics_cost=None, opportunity_item_id=None, spec_snapshot=source.specification,
            remark=source.remark, role_codes=list(user.roles), inquiry_id=source.inquiry_id,
            item_name=source.sku_snapshot, unit_cost=original.cost_snapshot if original is not None and source.sku_id is None else None,
        )
        session.add(item)
    await session.flush()
    await quote_service.recalc_version(session, version)
    result = ok({"quote_id": quote.id, "quote_no": quote.quote_no, "version_id": version.id}, "返单报价草稿已创建，请核对价格与运费并取得客户确认")
    await write_audit(session, operator_id=user.id, action="repurchase", business_type="order",
                      business_id=order.id, after={"quote_id": quote.id, "quote_no": quote.quote_no}, ip=client_ip(request))
    await idempotency.complete(session, reservation, result_payload=result, result_id=quote.id)
    await session.commit()
    return result


@router.get("/orders/{order_id}/receivables")
async def list_receivables(
    order_id: int,
    user: CurrentUser = Depends(require_permission("payment:view")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.payment import service as payment_service

    await svc.get_visible_order(session, user, order_id)
    rows = (
        await session.execute(
            select(ReceivablePlan)
            .where(ReceivablePlan.order_id == order_id)
            .order_by(ReceivablePlan.due_date.asc())
        )
    ).scalars().all()
    return ok([await payment_service.serialize_plan(session, plan) for plan in rows])


@router.get("/orders/{order_id}/payments")
async def list_order_payments(
    order_id: int,
    user: CurrentUser = Depends(require_permission("payment:view")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.payment import service as payment_service

    await svc.get_visible_order(session, user, order_id)
    rows = (
        await session.execute(
            select(PaymentRecord)
            .where(PaymentRecord.order_id == order_id)
            .order_by(PaymentRecord.received_date.desc())
        )
    ).scalars().all()
    return ok([await payment_service.serialize_payment(session, row) for row in rows])


# ---- 发货批次（§3.5/场景13：分批发货，首批不结束整单）----


@router.get("/orders/{order_id}/shipments")
async def list_shipments(
    order_id: int,
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    """批次与未发量：跟单看承诺/事实分开的数字。"""
    order = await svc.get_visible_order(session, user, order_id)
    return ok(await svc.order_shipments(session, order))


@router.post("/orders/{order_id}/shipments")
async def create_shipment(
    order_id: int,
    payload: ShipmentBatchCreate,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    # 先验证当前权限/归属，已保存的请求结果不构成永久访问授权。
    request_key = idempotency.request_key_from(request, payload.request_key)
    reservation = None
    if request_key:
        reservation = await idempotency.reserve(
            session, user_id=user.id, action="order:create_shipment",
            request_key=request_key,
            payload={"order_id": order_id, **payload.model_dump(exclude={"request_key"})},
            result_type="shipment_batch",
        )
        if reservation.should_replay:
            return ok(reservation.replay_payload, "发货批次已排（本次为重复提交，已返回原批次）")
    if order.status == "cancelled":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已取消的订单不能再排发货批次")
    batch = await svc.create_shipment_batch(session, order, payload=payload, user_id=user.id)
    await write_audit(
        session,
        operator_id=user.id,
        action="create_shipment_batch",
        business_type="order",
        business_id=order.id,
        after={"batch_id": batch.id, "batch_no": batch.batch_no,
               "items": [{"order_item_id": i.order_item_id, "planned_qty": str(i.planned_qty)} for i in payload.items]},
        ip=client_ip(request),
    )
    body = {"batch_id": batch.id, "batch_no": batch.batch_no}
    if reservation is not None:
        await idempotency.complete(session, reservation, result_payload=body, result_id=batch.id)
    # 占位、批次、审计和结果同一事务；提交前失败整体回滚，提交后回执丢失仍可回放。
    await session.commit()
    return ok(body, "发货批次已排")


@router.post("/orders/{order_id}/shipments/{batch_id}/ship")
async def ship_batch(
    order_id: int,
    batch_id: int,
    payload: ShipmentBatchShip,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """登记实发。只推进订单到"已发货"——整单完成由未发量闸门把关（场景13）。"""
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    batch = await session.get(OrderShipmentBatch, batch_id)
    if batch is None:
        raise AppError(ErrorCode.NOT_FOUND, "发货批次不存在", 404)
    await svc.ship_shipment_batch(session, order, batch, payload=payload, operator_id=user.id)
    await write_audit(
        session,
        operator_id=user.id,
        action="ship_batch",
        business_type="order",
        business_id=order.id,
        after={"batch_id": batch.id, "batch_no": batch.batch_no,
               "actual_ship_date": str(batch.actual_ship_date),
               "tracking_no": batch.tracking_no,
               **_shipment_freight_audit(batch)},
        ip=client_ip(request),
    )
    await session.commit()
    await notification_service.dispatch_after_commit(session)
    overview = await svc.order_shipments(session, order)
    return ok(
        {"order_status": order.status, "summary": overview["summary"]},
        f"第 {batch.batch_no} 批已登记发货",
    )


def _shipment_freight_audit(batch: OrderShipmentBatch) -> dict:
    if batch.customer_freight_amount is not None:
        return {"customer_freight_amount": format(batch.customer_freight_amount, ".2f")}
    if batch.company_freight_amount is not None:
        return {"company_freight_amount": format(batch.company_freight_amount, ".2f")}
    return {}


@router.patch("/orders/{order_id}/shipments/{batch_id}/freight")
async def record_shipment_freight(
    order_id: int,
    batch_id: int,
    payload: ShipmentBatchFreight,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """首次填写已发货批次的运费。同承担方同金额重试沿用原记录。"""
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    batch = (
        await session.execute(
            select(OrderShipmentBatch)
            .where(OrderShipmentBatch.order_id == order.id, OrderShipmentBatch.id == batch_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if batch is None:
        raise AppError(ErrorCode.NOT_FOUND, "发货批次不存在", 404)
    if batch.status != "shipped" or order.status == "cancelled":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "只有有效订单的已发货批次可以填写运费", 422)

    registered = _shipment_freight_audit(batch)
    if registered:
        if (batch.company_freight_amount, batch.customer_freight_amount) == (
            payload.company_freight_amount, payload.customer_freight_amount,
        ):
            return ok(registered, "该批次运费已登记")
        raise AppError(ErrorCode.VERSION_CONFLICT, "该批次运费已登记，请刷新查看承担方和金额", 409)

    svc.record_order_freight_payer(order, payload)
    batch.company_freight_amount = payload.company_freight_amount
    batch.customer_freight_amount = payload.customer_freight_amount
    result = _shipment_freight_audit(batch)
    await write_audit(
        session,
        operator_id=user.id,
        action="record_shipment_freight",
        business_type="order",
        business_id=order.id,
        before={"batch_id": batch.id, "batch_no": batch.batch_no, "company_freight_amount": None},
        after={"batch_id": batch.id, "batch_no": batch.batch_no, **result},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(result, "运费已登记")


@router.patch("/orders/{order_id}/shipments/{batch_id}")
async def reschedule_shipment(
    order_id: int,
    batch_id: int,
    payload: ShipmentBatchReschedule,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    """改「计划中」批次的计划发货日：交期变更后由计划员人工校准。

    交期变更不会替人猜批次该挪几天（预览里用 `batches_to_confirm` 点名），
    这里就是那条"去调整"的落点。只改计划、必须填原因、前后版本进审计。
    """
    reason = payload.reason.strip()
    if not reason:
        raise AppError(ErrorCode.PARAM_ERROR, "请填写调整计划日的原因", 422)
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    batch = await session.get(OrderShipmentBatch, batch_id)
    if batch is None or batch.order_id != order.id:
        raise AppError(ErrorCode.NOT_FOUND, "发货批次不存在", 404)
    before = batch.planned_date
    await svc.reschedule_shipment_batch(
        session, order, batch, planned_date=payload.planned_date
    )
    await write_audit(
        session,
        operator_id=user.id,
        action="reschedule_shipment_batch",
        business_type="order",
        business_id=order.id,
        before={"batch_id": batch.id, "batch_no": batch.batch_no,
                "planned_date": before.isoformat() if before else None},
        after={"batch_id": batch.id, "batch_no": batch.batch_no,
               "planned_date": payload.planned_date.isoformat(), "reason": reason},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(
        {"batch_id": batch.id, "batch_no": batch.batch_no,
         "planned_date": payload.planned_date.isoformat()},
        f"第 {batch.batch_no} 批计划发货日已改为 {payload.planned_date.isoformat()}",
    )


@router.delete("/orders/{order_id}/shipments/{batch_id}")
async def delete_shipment(
    order_id: int,
    batch_id: int,
    request: Request,
    user: CurrentUser = Depends(require_permission("order:manage")),
    session: AsyncSession = Depends(get_db),
):
    order = await svc.get_visible_order(session, user, order_id, for_update=True)
    batch = await session.get(OrderShipmentBatch, batch_id)
    if batch is None or batch.order_id != order.id:
        raise AppError(ErrorCode.NOT_FOUND, "发货批次不存在", 404)
    await svc.cancel_shipment_batch(session, batch)
    await write_audit(
        session,
        operator_id=user.id,
        action="cancel_shipment_batch",
        business_type="order",
        business_id=order.id,
        after={"batch_id": batch.id, "batch_no": batch.batch_no},
        ip=client_ip(request),
    )
    await session.commit()
    return ok(None, "批次已取消")


@router.get("/orders/jst/{root}/quote-link", dependencies=[Depends(require_permission("quote:view"))])
async def jst_quote_link(root: int, user: CurrentUser = Depends(require_permission("order:view")),
                         session: AsyncSession = Depends(get_db)):
    from app.modules.order.jst_quotes import resolve
    return ok(await resolve(session, root, user=user))


@router.post("/orders/jst/{root}/quote-link/{version_id}", dependencies=[
    Depends(require_permission("quote:view")), Depends(require_permission("order:view")),
])
async def confirm_jst_quote_link(root: int, version_id: int,
                                 user: CurrentUser = Depends(require_permission("order:manage")),
                                 session: AsyncSession = Depends(get_db)):
    from app.modules.order.jst_quotes import resolve, unavailable
    result = await resolve(session, root, user=user, confirm=version_id)
    if not result['linked']:
        unavailable()
    await session.commit()
    return ok(result)


@router.get("/quote-versions/{version_id}/jst-orders", dependencies=[Depends(require_permission("quote:view"))])
async def quote_jst_orders(version_id: int, user: CurrentUser = Depends(require_permission("order:view")),
                           session: AsyncSession = Depends(get_db)):
    from app.modules.order.jst_quotes import linked_orders
    return ok(await linked_orders(session, version_id, user))


@router.get("/orders/insights/purchases")
async def purchase_indicators(
    ids: str | None = Query(None, max_length=4500),
    user: CurrentUser = Depends(require_permission("order:view")),
    session: AsyncSession = Depends(get_db),
):
    from app.modules.order.jst_repeat import order_indicators
    keys = None
    if ids is not None:
        parts = ids.split(',')
        if len(parts) > 200 or any(not x.isascii() or not x.isdigit() or len(x) > 19
                                   or int(x) >= 2**63 for x in parts):
            raise AppError(ErrorCode.PARAM_ERROR, '订单编号无效', 422)
        keys = {int(x) for x in parts}
    return ok(await order_indicators(session, user, await scoped_owner_ids(session, user), keys))
