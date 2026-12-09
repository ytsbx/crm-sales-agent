"""订单业务逻辑。"""

from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.core.money import line_amount
from app.modules.quote.service import _assert_money_in_range
from app.core.trade_mode import ensure_currency_allowed
from app.modules.customer.model import Customer
from app.modules.integration.model import ExternalMapping
from app.modules.order.model import (
    ORDER_STATUS_LABEL,
    SHIPMENT_STATUS_LABEL,
    OrderMilestone,
    OrderShipmentBatch,
    OrderShipmentBatchItem,
    OrderStatusHistory,
    SalesOrder,
    SalesOrderItem,
)
# 交期换算只有一份：`schedule.suggested_ship_date`（第九批 §9.8）。
# 订单详情、批次指标、交期分析三处共用它，避免同一个指标算出两个符号。
from app.modules.order.schedule import suggested_ship_date
from app.modules.order.schema import ShipmentFreightAmounts
# 业务时区的"今天"（第九批 §9.10）：批次逾期、报价有效性这些判断统一用它，
# 不再混用 `date.today()`（跟宿主机走）与 `now(UTC).date()`。
from app.core.timebase import today_business
from app.modules.payment.model import PaymentRecord, ReceivablePlan
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion
from app.modules.user.model import User


def _f(value: Decimal | None) -> Decimal | None:
    """序列化总闸：保留 Decimal 原值（float→Decimal 专项批3）。

    JSON 出口（core/jsonio）按原值渲染精确数字；数量/金额不再经 float 丢尾数。
    """
    return value


def serialize_order(
    order: SalesOrder,
    *,
    customer_name: str | None = None,
    owner_name: str | None = None,
    sales_owner_name: str | None = None,
    received_amount: Decimal | None = None,
    item_count: int = 0,
    return_offset_amount: Decimal | None = None,
) -> dict:
    received = received_amount or Decimal(0)
    total = order.total_amount or Decimal(0)
    # 未收 = 订单总额 - 客户已付 - 售后财务确认时系统自动抵扣的未付款。
    # 之前只减已付，退货结算把 800 抵掉后订单详情仍显示 800，页面就像“永远悬浮”。
    # 取消是终态：应收计划已随单作废，不再按这个公式算。
    offset = return_offset_amount or Decimal(0)
    balance = Decimal(0) if order.status == "cancelled" else total - received - offset
    unreceived = max(balance, Decimal("0.00"))
    overpayment = max(Decimal("0.00"), -balance)
    return {
        "id": order.id,
        "order_no": order.order_no,
        "jst_o_id": order.jst_o_id,
        "customer_id": order.customer_id,
        "customer_name": customer_name,
        "opportunity_id": order.opportunity_id,
        "quote_id": order.quote_id,
        "quote_version_id": order.quote_version_id,
        "owner_id": order.owner_id,
        "owner_name": owner_name,
        # 签单归属（文档 :61）：与当前负责人不同时，界面要说明"业绩算谁"
        "sales_owner_id": order.sales_owner_id,
        "sales_owner_name": sales_owner_name,
        "total_amount": _f(order.total_amount),
        **{f"{name}_exact": str(getattr(order, name)) if getattr(order, name) is not None else None
           for name in ("total_amount", "goods_amount", "logistics_amount", "other_charge_amount", "discount_amount")},
        # 金额组成（2026-10-09 运费分离）：订单页要能解释总额是怎么来的。
        # 这四个值**已经含在** `total_amount` 里，只做拆分展示，不要再相加。
        # 可空 = 历史订单没留存 → 前端写"待核实"，不回查报价拿今天的数来填。
        "goods_amount": _f(order.goods_amount) if order.goods_amount is not None else None,
        "logistics_amount": (
            _f(order.logistics_amount) if order.logistics_amount is not None else None
        ),
        "other_charge_amount": (
            _f(order.other_charge_amount) if order.other_charge_amount is not None else None
        ),
        "discount_amount": (
            _f(order.discount_amount) if order.discount_amount is not None else None
        ),
        "pricing_basis": order.pricing_basis,
        "freight_payer": order.freight_payer,
        "received_amount": _f(received),
        "received_amount_exact": str(received),
        # 取消是终态：应收计划已随单作废，订单不再有待收金额。
        # 继续按 `总额 - 已收` 算会让已取消订单在详情/列表里显示"还要收 17 万"。
        "unreceived_amount_exact": str(unreceived),
        "unreceived_amount": _f(unreceived),
        "overpayment_amount": _f(overpayment),
        "overpayment_amount_exact": str(overpayment),
        "currency": order.currency,
        "status": order.status,
        "status_label": ORDER_STATUS_LABEL.get(order.status, order.status),
        "erp_order_id": order.erp_order_id,
        "delivery_date": order.delivery_date,
        "delivery_kind": order.delivery_kind,
        "transit_days": order.transit_days,
        "plan_offsets": order.plan_offsets,
        # 建议发货日：**到货类交期要减掉运输天数**（第九批 §9.8 统一到
        # `schedule.suggested_ship_date` 算 —— 原来订单页、批次指标、交期分析
        # 各写一份，只有分析那处区分了交期类型，同一个指标能算出两个符号）。
        "shipment_date": suggested_ship_date(
            order.delivery_date, order.delivery_kind, order.transit_days
        ),
        "payment_terms": order.payment_terms,
        "remark": order.remark,
        "item_count": item_count,
        "cancelled_at": order.cancelled_at,
        "created_at": order.created_at,
    }


def serialize_item(item: SalesOrderItem, sku_code: str | None = None) -> dict:
    return {
        "id": item.id,
        "order_id": item.order_id,
        "sku_id": item.sku_id,
        "quote_item_id": item.quote_item_id,
        "source_snapshot": item.source_snapshot,
        "sku_code": sku_code,
        # 定制件（无 SKU）的溯源：不输出这两项，订单行在对客文件与页面上
        # 就只剩一个空 sku_id，"这是什么"说不清（字段存了却看不到）
        "inquiry_id": item.inquiry_id,
        "inquiry_no_snapshot": item.inquiry_no_snapshot,
        "sku_snapshot": item.sku_snapshot,
        "specification": item.specification,
        "quantity": _f(item.quantity),
        "quantity_exact": format(item.quantity, 'f') if item.quantity is not None else None,
        "unit_price": _f(item.unit_price),
        "unit_price_exact": str(item.unit_price) if item.unit_price is not None else None,
        "amount": _f(item.amount),
        "amount_exact": str(item.amount) if item.amount is not None else None,
        "remark": item.remark,
    }


async def generate_order_no(session: AsyncSession) -> str:
    """按「编号规则」取订单号（PRD §2.6）。

    原先的 `count(*)+1` 会因删除历史单而重号（order_no 有唯一约束，
    真撞上就是 500），并发也不安全。改走行锁计数器，默认格式不变。

    `generate_for` 带自愈：候选号被占用就跳过、计数器从库里最大号播种，
    避免计数器与已发布号脱节时永久卡死（详见 numbering.py）。
    """
    from app.modules.settings import numbering

    return await numbering.generate_for(
        session, "order", model=SalesOrder, column=SalesOrder.order_no
    )


async def get_order_or_404(session: AsyncSession, order_id: int) -> SalesOrder:
    order = await session.get(SalesOrder, order_id)
    if order is None:
        raise AppError(ErrorCode.NOT_FOUND, "订单不存在", 404)
    return order


async def get_visible_order(
    session: AsyncSession, user, order_id: int, *, for_update: bool = False
) -> SalesOrder:
    """取订单并校验数据范围（列表按 owner_id 过滤，详情此前没校验）。

    `for_update`：写入口要串行化。取消订单与登记发货是两条会互相否定的路径
    （第一批返修 §3.5：「同一时刻不能既取消又发货成功」）——两边都先锁整单，
    否则并发下两个请求各读到"还没变"的状态、双双通过各自的检查、双双提交。
    与 sample / contract 模块的 `get_visible_or_404(..., for_update=True)` 同一写法。
    """
    from app.core.data_scope import ensure_in_scope

    if for_update:
        order = (
            await session.execute(
                select(SalesOrder).where(SalesOrder.id == order_id)
                .with_for_update().execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if order is None:
            raise AppError(ErrorCode.NOT_FOUND, "订单不存在", 404)
    else:
        order = await get_order_or_404(session, order_id)
    await ensure_in_scope(session, user, owner_id=order.owner_id, label="订单")
    return order


async def received_amount(session: AsyncSession, order_id: int) -> Decimal:
    """已收金额只统计财务已确认的回款。"""
    total = (
        await session.execute(
            select(func.coalesce(func.sum(PaymentRecord.received_amount), 0)).where(
                PaymentRecord.order_id == order_id,
                PaymentRecord.status == "confirmed",
            )
        )
    ).scalar_one()
    return Decimal(total)


async def active_order_for_quote(session: AsyncSession, quote_id: int) -> SalesOrder | None:
    stmt = select(SalesOrder).where(
        SalesOrder.quote_id == quote_id, SalesOrder.status != "cancelled",
    ).order_by(SalesOrder.id).limit(1)
    return (await session.execute(stmt)).scalar_one_or_none()


async def quote_order_reference(session: AsyncSession, user, order: SalesOrder) -> dict | None:
    from app.core.data_scope import ensure_in_scope

    if "admin" not in user.roles and not user.has("order:view"):
        return None
    try:
        await ensure_in_scope(session, user, owner_id=order.owner_id, label="订单")
    except AppError as error:
        if error.code != ErrorCode.DATA_SCOPE_DENIED:
            raise
        return None
    return {"id": order.id, "order_no": order.order_no}


async def ensure_no_active_order_for_quote(session: AsyncSession, quote_id: int, *, user=None) -> None:
    order = await active_order_for_quote(session, quote_id)
    if order is not None:
        reference = await quote_order_reference(session, user, order) if user is not None else None
        number = f"（{reference['order_no']}）" if reference else ""
        raise AppError(ErrorCode.DUPLICATE_CONVERT, f"这张报价已生成有效订单{number}，请在原订单中处理", 409)


async def check_quote_conversion(
    session: AsyncSession, *, quote: Quote, version: QuoteVersion, user=None,
) -> tuple[str, list[QuoteItem]]:
    """Read the requirements shared by diagnosis and the locked write path."""
    from app.modules.quote.lifecycle import ensure_current_version

    await ensure_no_active_order_for_quote(session, quote.id, user=user)
    existing = (
        await session.execute(
            select(SalesOrder).where(SalesOrder.quote_version_id == version.id)
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.status == "cancelled":
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "此版本的订单已取消，请新建报价版本并让客户重新确认后再下单", 422)
        reference = await quote_order_reference(session, user, existing) if user is not None else None
        number = f"（{reference['order_no']}）" if reference else ""
        raise AppError(ErrorCode.DUPLICATE_CONVERT, f"该报价版本已经转过订单{number}", 409)

    ensure_current_version(quote, version)
    currency = await ensure_currency_allowed(session, version.currency, label="报价币种")
    customer = await session.get(Customer, quote.customer_id)
    if customer is None or customer.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "报价关联客户不存在或已删除，不能正式下单", 404)
    if version.approval_status != "approved":
        raise AppError(ErrorCode.APPROVAL_PENDING, "报价未通过审批，不能转订单", 422)
    from app.modules.quote.service import ensure_items_cost_complete
    await ensure_items_cost_complete(session, version_id=version.id)
    if quote.status != "accepted" or version.accepted_at is None or version.sent_at is None or version.declined_at is not None:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "只有客户已接受的当前报价版本才能正式下单", 422)
    # 已失效报价不能转单（方案 A13：有效性校验；此前的口子允许过期报价转单）。
    # "今天"取**业务时区**的今天（第九批 §9.10）：按 UTC 算的话，北京时间
    # 凌晨 0—8 点会把"昨天已经过期"的报价当成还有效。
    today = today_business()
    if quote.valid_until and quote.valid_until < today:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"报价已过有效期（{quote.valid_until}），请刷新版本后再转订单",
            422,
        )

    items = (
        await session.execute(
            select(QuoteItem).where(QuoteItem.quote_version_id == version.id)
        )
    ).scalars().all()
    goods_amount = sum((line_amount(item.quantity, item.quoted_price) for item in items), Decimal(0))
    if goods_amount != version.subtotal_amount:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "报价货款与逐行金额合计不一致，请新建版本重新核对金额并取得客户确认后再下单",
            422,
        )

    return currency, list(items)


async def create_order_from_quote(
    session: AsyncSession,
    *,
    version: QuoteVersion,
    user_id: int,
    user=None,
    delivery_date: date | None = None,
    remark: str | None = None,
    owner_id: int | None = None,
    receivable_plan=None,
) -> SalesOrder:
    """已接受的报价只保留一张有效订单。取消后重新确认新版才能补单。"""
    parent = await session.get(Quote, version.quote_id)
    if parent and parent.opportunity_id:
        from app.modules.opportunity.model import Opportunity
        await session.execute(select(Opportunity).where(Opportunity.id == parent.opportunity_id).with_for_update())
    quote = (await session.execute(select(Quote).where(Quote.id == version.quote_id)
             .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
    if quote is None or quote.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "报价单不存在或已删除", 404)
    version = (await session.execute(select(QuoteVersion).where(QuoteVersion.id == version.id)
               .with_for_update().execution_options(populate_existing=True))).scalar_one()
    # 转单持有报价锁时复用只读前置校验。
    currency, items = await check_quote_conversion(session, quote=quote, version=version, user=user)

    # 交期回退（模块⑤）：请求没带交期时，取该商机需求明细里最早的非空交期——
    # 销售在需求明细里填过一遍的交期，不该让跟单再手填一遍；
    # 同时这也是应收到期日和跟单里程碑倒推的起点（此前没交期就瞎猜 30 天）
    effective_delivery = delivery_date
    if effective_delivery is None and quote.opportunity_id:
        from app.modules.opportunity.model import OpportunityItem

        effective_delivery = (
            await session.execute(
                select(OpportunityItem.delivery_date)
                .where(
                    OpportunityItem.opportunity_id == quote.opportunity_id,
                    OpportunityItem.archived_at.is_(None),
                    OpportunityItem.delivery_date.is_not(None),
                )
                .order_by(OpportunityItem.delivery_date.asc())
                .limit(1)
            )
        ).scalar_one_or_none()

    from app.modules.quote.service import is_logistics_charge, quote_charge_freight_payer, version_charges

    freight_charges = [charge for charge in await version_charges(session, version.id) if is_logistics_charge(charge)]
    freight_payer = (
        quote_charge_freight_payer(freight_charges[0])
        if len(freight_charges) == 1 and freight_charges[0].amount == version.logistics_amount
        else None
    )
    order = SalesOrder(
        order_no=await generate_order_no(session),
        customer_id=quote.customer_id,
        opportunity_id=quote.opportunity_id,
        quote_id=quote.id,
        quote_version_id=version.id,
        owner_id=owner_id or user_id,
        # 签单归属此刻写死（文档 :61）：往后交接或手工改负责人，业绩都算这一个人
        sales_owner_id=quote.owner_id,
        total_amount=version.total_amount,
        # 总额组成快照（2026-10-09 运费分离）：订单页要能解释总额是怎么来的，
        # 而报价之后可能还会改 —— 所以在这里**冻结**一份，订单读自己的快照。
        # 这四个值都已含在 total_amount 里（拆分展示用，不再相加）。
        goods_amount=version.subtotal_amount,
        logistics_amount=version.logistics_amount,
        freight_payer=freight_payer,
        other_charge_amount=version.other_charge_amount,
        discount_amount=version.discount_amount,
        #: 口径随单冻结：历史订单为 NULL（当时是旧口径）。
        pricing_basis=version.pricing_basis,
        currency=currency,
        status="pending",
        delivery_date=effective_delivery,
        payment_terms=version.payment_terms,
        remark=remark or version.remark,
        created_by=user_id,
    )
    session.add(order)
    try:
        await session.flush()
    except IntegrityError:
        # 并发转单兜底：quote_version_id 唯一索引。串行重试已由上方 existing 检查
        # 返回 40903；两个请求同时点到这里若不接住会漏到全局兜底变成 500
        await session.rollback()
        raise AppError(
            ErrorCode.DUPLICATE_CONVERT,
            "该报价版本已转过订单（或正在并发转单），请刷新后重试",
            409,
        )

    for item in items:
        session.add(
            SalesOrderItem(
                order_id=order.id,
                sku_id=item.sku_id,
                # 定制件（无 SKU）：把需求编号一起带过来，订单行才能溯源；
                # sku_snapshot 取"名称或需求编号"，让对客文件上说得清这是什么
                quote_item_id=item.id,
                source_snapshot={"quote_item_id": item.id, "sku_id": item.sku_id, "inquiry_id": item.inquiry_id,
                    "name": item.sku_name_snapshot or item.sku_code_snapshot or item.inquiry_no_snapshot,
                    "spec": item.spec_snapshot, "quantity": str(item.quantity), "unit_price": str(item.quoted_price), "remark": item.remark},
                inquiry_id=item.inquiry_id,
                inquiry_no_snapshot=item.inquiry_no_snapshot,
                sku_snapshot=(
                    item.sku_name_snapshot
                    or item.sku_code_snapshot
                    or item.inquiry_no_snapshot
                ),
                specification=item.spec_snapshot,
                quantity=item.quantity,
                unit_price=item.quoted_price,
                amount=line_amount(item.quantity, item.quoted_price),
                remark=item.remark,
            )
        )
    session.add(
        OrderStatusHistory(
            order_id=order.id,
            old_status=None,
            new_status="pending",
            source="WEB",
            operator_id=user_id,
            remark="由报价版本转订单",
            created_at=datetime.now(UTC),
        )
    )
    # 订单→应收（方案 §6）：转单即生成应收计划，避免"建单靠记性建应收"。
    #
    # 2026-10-13 起支持在转单时**直接选收款方式**（主人：改动三）：
    #   · 不传 `receivable_plan` → 一条「全款」（沿用老行为，向后兼容）；
    #   · 传了 → 按比例分多期，名称/到期日按下标对齐，缺的回落。
    # 金额算法与 `POST /orders/{id}/receivables/generate` **同一口径**：
    # 前期四舍五入到分、**末期补差额**，所以各期之和严格等于订单总额。
    default_due = effective_delivery or (today_business() + timedelta(days=30))
    total_amount = version.total_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if receivable_plan is None or not getattr(receivable_plan, "ratios", None):
        session.add(
            ReceivablePlan(
                order_id=order.id,
                plan_name="全款",
                due_date=default_due,
                amount=total_amount,
                currency=currency,
                status="pending",
                remark="转单自动生成，可在订单详情调整或拆分",
                created_at=datetime.now(UTC),
            )
        )
    else:
        ratios = [Decimal(str(r)) for r in receivable_plan.ratios]
        due_dates = list(receivable_plan.due_dates or [])
        names = list(receivable_plan.names or [])
        # 金额拆法与"有没有非正数期"的校验**复用后建应收计划那一处**
        # （第九批问题 ①）。这里原来自己算了一遍、**漏了非正数校验**：
        # 实测 0.03 元分 5×20% 会生成 `0.01、0.01、0.01、0.01、−0.01`，
        # 负数额的应收会让财务核销与催收都对不上。
        # 抛错时整个转单事务回滚（本函数由路由的事务包裹）。
        from app.modules.payment import service as payment_service

        amounts = payment_service.split_amounts(total_amount, ratios)
        for index in range(len(ratios)):
            session.add(
                ReceivablePlan(
                    order_id=order.id,
                    plan_name=(names[index] if index < len(names) and str(names[index]).strip()
                               else f"第 {index + 1} 期"),
                    due_date=(due_dates[index] if index < len(due_dates) else default_due),
                    amount=amounts[index],
                    currency=currency,
                    status="pending",
                    remark="转单时按收款方式生成，可在订单详情调整",
                    created_at=datetime.now(UTC),
                )
            )
    # 领导六阶段口径"过程记录"：转单即下单事实，自动留痕 + 推业务主管
    # （confirm-win 与 convert-to-order 两条路都汇到这里）
    from app.modules.followup import service as followup_service

    await followup_service.record_and_notify(
        session,
        customer_id=quote.customer_id,
        owner_id=order.owner_id,
        title=f"订单已创建 {order.order_no}",
        content=f"{order.order_no} 金额 ¥{version.total_amount:,.2f}（由报价转单）",
        business_type="order",
        business_id=order.id,
        order_id=order.id,
        quote_id=quote.id,
        operator_id=user_id,
        exclude_user_id=user_id,
        event_key=f"order:create:{order.id}",
    )
    await session.flush()
    return order


#: `sales_order_items.quantity` 的列精度是 `Numeric(16,3)` —— 计算前先按它归一
QUANTITY_SCALE = Decimal("0.001")


def normalized_quantity(quantity: Decimal | None) -> Decimal:
    """把数量按**库列精度**（三位小数）归一后再参与计价（审查 B2-02）。

    为什么需要：`create_order` 从前拿**入参原值**算货款，而落库时数据库按
    `Numeric(16,3)` 又舍了一次 —— 两个数对不上。实测：
      - 数量 `1.23456`、单价 `150` → 落库数量 `1.235`，货款却算成 `185.18`；
        "落库数量 × 单价" 应为 `185.25`。同一张单两个数，对账时必然扯皮。
      - 数量 `0.0001` → 落库 `0.000`（零数量），货款却是 `0.02`。

    入参侧已经拦住超过三位小数的数量（`OrderItemInput.decimal_places=3`），
    这里的归一是**第二道保险**，同时保证"算货款用的数量"与"落库的数量"
    逐位一致（与报价模块 `quote.service.normalized_quantity` 同一写法）。
    """
    if quantity is None:
        return Decimal("0")
    return Decimal(quantity).quantize(QUANTITY_SCALE, rounding=ROUND_HALF_UP)


async def create_order(
    session: AsyncSession,
    *,
    user_id: int,
    customer_id: int,
    items: list,
    opportunity_id: int | None = None,
    quote_id: int | None = None,
    user=None,
    owner_id: int | None = None,
    currency: str = "CNY",
    customer_freight_amount: Decimal = Decimal("0"),
    delivery_date: date | None = None,
    payment_terms: str | None = None,
    remark: str | None = None,
    jst_o_id: str | None = None,
) -> SalesOrder:
    """手工建销售订单（03-API §27 POST /orders）。

    总金额等于明细货款加向客户代收的运费。
    明细的 `unit_price` 直接落库（不比价、不套价格规则）：
    线下签约的成交价就是谈定的数字，系统不该替业务改。
    """
    # 业务口径闸（2026-10-08）：口径是「只做国内」时，手工建单也只能是人民币。
    # 只判**调用方传进来的**这个参数；从报价转订单那条路走的是 `version.currency`
    # （继承），不经过这里 —— 源头在报价那一侧已经拦住了。
    currency = await ensure_currency_allowed(session, currency, label="订单币种")

    if quote_id is not None:
        from app.modules.quote.model import Quote

        quote = (await session.execute(select(Quote).where(Quote.id == quote_id)
                 .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if quote is None or quote.deleted_at is not None:
            raise AppError(ErrorCode.NOT_FOUND, "报价单不存在或已删除", 404)
        await ensure_no_active_order_for_quote(session, quote_id, user=user)
        if (await session.execute(select(SalesOrder.id).where(SalesOrder.quote_id == quote_id)
                                  .limit(1))).scalar_one_or_none() is not None:
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "原订单已取消，请在报价中新建版本并让客户重新确认后再下单", 422)

    goods_amount = Decimal(0)
    rows: list[SalesOrderItem] = []
    from app.modules.product.service import require_sku_for_new_business

    for entry in items:
        # 停用/删除的 SKU 不能手工建单（issue #7：从前只判 `deleted_at`）
        sku = await require_sku_for_new_business(session, entry.sku_id)
        # 先归一再看金额：货款必须等于"**落库的那个数量** × 单价"，
        # 否则接口报的金额与库里能算出来的金额对不上（审查 B2-02）。
        quantity = normalized_quantity(entry.quantity)
        amount = line_amount(quantity, entry.unit_price)
        # 金额范围（第九批问题 ⑧）：数量与单价各自有 `max_digits` 约束，
        # 但**乘出来的金额**可能越界，落库时是 `numeric field overflow` → 500。
        # 复用报价侧那一个助手（它连报错文案都已经写好），别在这里再手写一份 ——
        # 两份判据必然漂移，而"同一判据铺 N 处只改 M 处"正是本项目最高频的病程。
        _assert_money_in_range(amount, label=f"明细 {sku.sku_code or sku.name} 的金额")
        goods_amount += amount
        rows.append(
            SalesOrderItem(
                order_id=0,  # flush 后回填
                sku_id=sku.id,
                sku_snapshot=sku.name or sku.sku_code,
                specification=entry.specification or sku.specification,
                quantity=quantity,
                unit_price=entry.unit_price,
                amount=amount,
                remark=entry.remark,
            )
        )

    total = goods_amount + customer_freight_amount
    _assert_money_in_range(total, label="订单总额")
    order = SalesOrder(
        order_no=await generate_order_no(session),
        customer_id=customer_id,
        opportunity_id=opportunity_id,
        quote_id=quote_id,
        quote_version_id=None,
        owner_id=owner_id or user_id,
        # 签单归属此刻写死（文档 :61）：往后交接或手工改负责人，业绩都算这一个人
        sales_owner_id=owner_id or user_id,
        total_amount=total,
        goods_amount=goods_amount,
        logistics_amount=customer_freight_amount,
        freight_payer="customer" if customer_freight_amount > 0 else None,
        other_charge_amount=Decimal(0),
        discount_amount=Decimal(0),
        currency=currency,
        status="pending",
        delivery_date=delivery_date,
        payment_terms=payment_terms,
        remark=remark,
        jst_o_id=jst_o_id,
        created_by=user_id,
    )
    session.add(order)
    await session.flush()
    for row in rows:
        row.order_id = order.id
        session.add(row)
    session.add(
        OrderStatusHistory(
            order_id=order.id,
            old_status=None,
            new_status="pending",
            source="WEB",
            operator_id=user_id,
            remark="手工创建订单",
            created_at=datetime.now(UTC),
        )
    )
    await session.flush()
    return order


async def change_status(
    session: AsyncSession,
    order: SalesOrder,
    *,
    new_status: str,
    operator_id: int | None,
    source: str = "WEB",
    remark: str | None = None,
    allow_cancel: bool = False,
    allow_restore: bool = False,
) -> None:
    if new_status not in ORDER_STATUS_LABEL:
        raise AppError(ErrorCode.PARAM_ERROR, f"未知的订单状态：{new_status}")
    # 取消订单不是普通履约状态切换：它还要校验已确认回款、驳回待确认回款、
    # 取消应收节点和未发货批次。ERP 回调/刷新以及普通状态接口只能走这里的
    # 履约状态闸门，不能借 `status=cancelled` 绕过这些财务副作用。
    if new_status == "cancelled" and not allow_cancel:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "取消订单必须走专用取消流程，以同步处理回款、应收计划和发货批次",
            422,
        )
    if order.status == new_status:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "订单已经是该状态")
    if order.status == "cancelled" and not allow_restore:
        # allow_restore 只给「恢复已取消订单」专用入口：恢复同样要处理
        # 回款/批次的前置条件，不能借普通状态接口绕过。
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已取消的订单不能再变更状态")
    if new_status == "delivered" and source == "WEB":
        overview = await order_shipments(session, order)
        summary = overview["summary"]
        if Decimal(summary["shipped_exact"]) <= 0:
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                "请先在「发货批次」登记实际发货数量，再标记整单已签收。",
                422,
            )
        if not summary["all_shipped"]:
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                "整单还有未发数量。请先在「发货批次」登记剩余数量，"
                "客户收齐后再标记整单已签收。",
                422,
            )
    if source == "WEB" and order.status == "delivered" and new_status in (
        "pending", "in_production", "shipped",
    ):
        remark = (remark or "").strip()
        if not remark:
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "将「已签收」订单改回较早的状态时，必须填写更正原因。", 422)
        if len(remark) > 255:
            raise AppError(ErrorCode.PARAM_ERROR, "更正原因最多填写 255 字。", 422)
    if new_status == "completed":
        # 「已完成」必须有**履约依据**：实发数量要盖住订单数量（issue #10）。
        #
        # ⚠️ 从前这里是 `if overview["batches"]:` —— **没建批次就整段跳过**，
        # 于是"待生产、没有任何发货批次"的订单可以直接改成已完成
        # （实测库内 status=completed 而 shipped=0、remaining=1）。
        # 判据不能依赖"有没有建过批次"，否则绕过方式就是"什么都不建"。
        overview = await order_shipments(session, order)
        summary = overview["summary"]
        ordered = Decimal(summary["ordered_exact"])
        # 履约凭据里不许有**未来日期**（第三批审查 P2，2026-10-12）：
        # 登记那一关已经不许填未来发货日，但历史数据（或别的写入口）可能已经留下，
        # 这里再挡一道，否则"未来才发出去的货"能当成完成的依据。
        future = [
            row for row in overview["batches"]
            if row.get("actual_ship_date") is not None
            and row["actual_ship_date"] > today_business()
        ]
        if future:
            detail = "、".join(
                f"第 {row['batch_no']} 批（{row['actual_ship_date']}）" for row in future
            )
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                f"有发货批次的实发日期在未来（{detail}），不能作为履约凭据，"
                "订单不能标记完成。请先把这些批次的实发日期改回真实发生的那天。",
            )
        if ordered > 0 and not summary["all_shipped"]:
            if not overview["batches"]:
                raise AppError(
                    ErrorCode.STATUS_NOT_ALLOWED,
                    f"这张订单还没有任何发货记录（订 {ordered}、实发 0），"
                    "不能标记完成 —— 请先在「发货」里登记发货批次。"
                    "确属历史补录的，请走补录入口并在备注里写明依据。",
                )
            detail = "；".join(
                f"{row['sku']} 还差 {row['remaining']}"
                for row in overview["items"]
                if Decimal(row["remaining_exact"]) > 0
            )
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                f"整单还有未发量，不能标记完成（{detail}）——"
                "请先登记发货批次或调整批次计划",
            )
        # 2026-11-27 口径：订单完成 = 交付完成 + 财务已确认全部回款。
        # 放在共用服务层，而不是只放在网页路由里：ERP 刷新/回调也走这里，
        # 否则 ERP 把"已签收但未收款"的单回传成完成，会绕过财务确认。
        from app.modules.payment import service as payment_service

        finance = await payment_service.order_finance_summary(session, order.id)
        unreceived = Decimal(str(finance.get("unreceived_amount_exact") or "0"))
        if unreceived > 0:
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                f"这张订单还有未收款 {unreceived} 元，财务确认全部回款后才能标记完成。"
                "请到「回款记录」确认待确认的回款。",
                422,
            )
    # 「已完成」是**履约事实的结论**，回退等于推翻它 —— 必须留理由（issue #10：
    # 从前已完成改成"生产中"也一路放行，看板上的完成率可以被手工改来改去）。
    # 这里只要求"说清为什么"，不额外发明审批流：理由进 `order_status_history`，
    # 谁、什么时候、为什么都能查。
    if order.status == "completed" and new_status != "completed":
        if not (remark or "").strip():
            raise AppError(
                ErrorCode.STATUS_NOT_ALLOWED,
                f"「已完成」的订单回退为「{ORDER_STATUS_LABEL.get(new_status, new_status)}」"
                "属于纠错动作，必须填写理由（会记入状态变更留痕）",
            )
    session.add(
        OrderStatusHistory(
            order_id=order.id,
            old_status=order.status,
            new_status=new_status,
            source=source,
            operator_id=operator_id,
            remark=remark,
            created_at=datetime.now(UTC),
        )
    )
    order.status = new_status
    if new_status == "cancelled":
        order.cancelled_at = datetime.now(UTC)


# ---------------------------------------------------------------- 发货批次（§3.5/场景13）


def _d(value) -> Decimal:
    return Decimal(str(value or 0))


def _sku_label(item: SalesOrderItem) -> str:
    # 定制件没有 sku_id：优先用快照，其次需求编号，最后才退回编号占位
    return (
        item.sku_snapshot
        or item.inquiry_no_snapshot
        or (f"SKU编号 {item.sku_id}" if item.sku_id else f"明细编号 {item.id}")
    )


async def _lock_order_row(session: AsyncSession, order_id: int) -> None:
    """锁住订单行 —— 排批次 / 取消批次 / 实发共用同一把锁（第九批 §9.6）。

    **必须带 `populate_existing=True`**：本项目的 session 是
    `expire_on_commit=False`，SQLAlchemy 默认**不用查询结果覆盖已加载对象**。
    少了这一行，行锁确实锁住了库里的行，但拿回来的属性还是内存里的旧值 ——
    "已经被别人改过"判不出来，等于没锁（并发断言会"时红时绿"）。

    锁顺序固定为「先订单、后批次」，四个入口都按这个顺序拿锁，才不会互相咬住。
    """
    await session.execute(
        select(SalesOrder)
        .where(SalesOrder.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def _reload_order(session: AsyncSession, order_id: int) -> SalesOrder:
    """等锁之后**重新读**订单：等待锁之前读到的状态与余额一律不用。"""
    return (
        await session.execute(
            select(SalesOrder)
            .where(SalesOrder.id == order_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def order_shipments(session: AsyncSession, order: SalesOrder) -> dict:
    """批次列表 + 按订单明细的计划/实发/未发量（场景13 的"未发量均正确"）。"""
    items = (
        await session.execute(
            select(SalesOrderItem).where(SalesOrderItem.order_id == order.id)
        )
    ).scalars().all()
    batches = (
        await session.execute(
            select(OrderShipmentBatch)
            .where(
                OrderShipmentBatch.order_id == order.id,
                OrderShipmentBatch.status != "cancelled",
            )
            .order_by(OrderShipmentBatch.batch_no)
        )
    ).scalars().all()
    batch_ids = [batch.id for batch in batches]
    batch_items = (
        await session.execute(
            select(OrderShipmentBatchItem).where(
                OrderShipmentBatchItem.batch_id.in_(batch_ids)
            )
        )
    ).scalars().all() if batch_ids else []

    # 聚合：ordered 固定；planned/shipped 跨批次累加（已取消批次不计）
    agg: dict[int, dict] = {
        item.id: {
            "order_item_id": item.id,
            "sku": _sku_label(item),
            "specification": item.specification,
            "ordered": _d(item.quantity),
            "planned": Decimal(0),
            "shipped": Decimal(0),
        }
        for item in items
    }
    batch_status_by_id = {batch.id: batch.status for batch in batches}
    for row in batch_items:
        entry = agg.get(row.order_item_id)
        if entry is None:
            continue
        if batch_status_by_id.get(row.batch_id) == "shipped":
            # 已发货结束的批次**按实发量占用**（第九批 §9.5）。
            #
            # 原来一律按 `planned_qty` 占用：订购 10、本批计划 10、实际只发 6 时，
            # 系统仍认为 10 件全被占着 →「未发量 4、未计划量 0」，
            # 剩余 4 件永远排不进新批次；而整单完成的闸门又看"未发量 > 0"，
            # 于是这单**既完不成、也补不了**，卡成死锁。
            #
            # 释放的只是"占用额度"：每个批次明细里**原始的 planned_qty 原样保留**
            # （"原计划 10、实际发 6"是事实，不美化、不改历史）。
            entry["planned"] += _d(row.shipped_qty)
            entry["shipped"] += _d(row.shipped_qty)
        else:
            entry["planned"] += _d(row.planned_qty)
    for entry in agg.values():
        # 库内数量是 Numeric(16,3)。先转 float 再相减会吞掉 0.001 尾数，
        # 导致剩余货排不进批次，甚至未发完便能标记完成。
        entry["remaining"] = max(entry["ordered"] - entry["shipped"], Decimal(0))
        entry["unplanned"] = max(entry["ordered"] - entry["planned"], Decimal(0))
        for field in ("ordered", "planned", "shipped", "remaining", "unplanned"):
            entry[field + "_exact"] = format(entry[field], "f")
            entry[field] = _f(entry[field])

    batch_by_id = {batch.id: batch for batch in batches}
    # "今天"取业务时区（第九批 §9.10）：下面算"未发批次已经逾期几天"要用它，
    # 按 UTC 算会在北京时间凌晨差一天。
    _today = today_business()
    serialized_batches = []
    for batch in batches:
        rows = [
            {
                "order_item_id": row.order_item_id,
                "sku": (agg[row.order_item_id]["sku"] if row.order_item_id in agg else row.sku_snapshot),
                "planned_qty": _f(row.planned_qty),
                "planned_qty_exact": format(_d(row.planned_qty), "f"),
                "shipped_qty": _f(row.shipped_qty),
                "shipped_qty_exact": format(_d(row.shipped_qty), "f"),
            }
            for row in batch_items
            if row.batch_id == batch.id
        ]
        # 批次偏差（场景13「受影响节点、批次数量、实际状态和未发量」）：
        # 已发的按"实际 − 计划"算实际偏差；未发的按"今天 − 计划"算已逾期天数。
        # 判据落在这里而不是前端：同一套偏差要同时供页面、风险单和提醒使用，
        # 三处各算一遍必然漂移。
        if batch.planned_date is None:
            deviation_days = None
        elif batch.status == "shipped" and batch.actual_ship_date is not None:
            deviation_days = (batch.actual_ship_date - batch.planned_date).days
        else:
            deviation_days = (_today - batch.planned_date).days
        serialized_batches.append({
            "id": batch.id,
            "batch_no": batch.batch_no,
            "status": batch.status,
            "status_label": SHIPMENT_STATUS_LABEL.get(batch.status, batch.status),
            "planned_date": batch.planned_date,
            "actual_ship_date": batch.actual_ship_date,
            "logistics_company": batch.logistics_company,
            "tracking_no": batch.tracking_no,
            "company_freight_amount": (
                format(batch.company_freight_amount, ".2f")
                if batch.company_freight_amount is not None else None
            ),
            "customer_freight_amount": (
                format(batch.customer_freight_amount, ".2f")
                if batch.customer_freight_amount is not None else None
            ),
            "deviation_days": deviation_days,
            #: 已发且晚于计划 = 真的晚；未发且已过期 = 已经拖了几天
            "late": bool(deviation_days is not None and deviation_days > 0),
            "overdue_reason": batch.overdue_reason,
            "remark": batch.remark,
            "items": rows,
        })

    # 整单是否发完：**逐明细按数量判**（不是数"还有几个批次没发"）。
    # §9.8 复审的坑：订购 10、已发 6、剩 4 件**根本没排新批次**时
    # `pending_batch_count` 是 0 —— 拿它当"发完了"会提前下最终结论。
    settled = bool(agg) and all(
        Decimal(v["ordered_exact"]) - Decimal(v["shipped_exact"]) <= 0 for v in agg.values()
    )

    # 「最后一批 vs 交期」的两个输入（第九批 §9.8）：
    # 建议发货日 = 客户交期换算（到货类减运输天数）；发货日取**实际最晚**那个。
    suggested_ship = suggested_ship_date(
        order.delivery_date, order.delivery_kind, order.transit_days
    )
    shipped_dates = [
        batch["actual_ship_date"]
        for batch in serialized_batches
        if batch["actual_ship_date"] is not None
    ]
    last_shipped_on = max(shipped_dates) if shipped_dates else None
    pending_batch_count = sum(
        1 for batch in serialized_batches if batch["status"] != "shipped"
    )

    return {
        "items": list(agg.values()),
        "batches": serialized_batches,
        "batch_by_id": batch_by_id,
        "summary": {
            "ordered": _f(sum(Decimal(v["ordered_exact"]) for v in agg.values())),
            "ordered_exact": format(sum((Decimal(v["ordered_exact"]) for v in agg.values()), Decimal(0)), "f"),
            "planned": _f(sum(Decimal(v["planned_exact"]) for v in agg.values())),
            "planned_exact": format(sum((Decimal(v["planned_exact"]) for v in agg.values()), Decimal(0)), "f"),
            "shipped": _f(sum(Decimal(v["shipped_exact"]) for v in agg.values())),
            "shipped_exact": format(sum((Decimal(v["shipped_exact"]) for v in agg.values()), Decimal(0)), "f"),
            "remaining": _f(sum(Decimal(v["remaining_exact"]) for v in agg.values())),
            "remaining_exact": format(sum((Decimal(v["remaining_exact"]) for v in agg.values()), Decimal(0)), "f"),
            "all_shipped": settled,
            # 分批口径的汇总：场景13 要能回答"是不是分批拖了交期"
            "batch_count": len(serialized_batches),
            "late_batch_count": sum(1 for b in serialized_batches if b["late"]),
            "max_deviation_days": max(
                (b["deviation_days"] for b in serialized_batches
                 if b["deviation_days"] is not None),
                default=None,
            ),
            # 最后一批（按**实际最晚发货日**）相对**建议发货日**晚了几天
            # —— 分批单最关心的那个数（第九批 §9.8）。两处修正：
            #
            # ① 原来拿"实际发货日 − 客户交期"直接相减，而客户交期可能是**到货日**
            #    —— 两个含义不同的日期相减是错的。客户要 10-20 到货、运输 7 天
            #    → 应 10-13 发货；实际 10-17 发，应体现"晚 4 天"，
            #    原来算出 -3（看着像提前发了）。现在与交期分析共用同一份换算。
            # ② "最后一批"按实际最晚发货日取（业务 2026-10-07 拍板）：
            #    编号大不等于发得晚，第 2 批晚于第 3 批发出时按编号会得出反的结论。
            # ③ **只有整单发完才给这个"最终结论"**（§9.8 复审）：订购 10、已发 6、
            #    剩 4 件而后面又没排新批次时，原来照样算出 "-2 天"，读起来像
            #    "这单晚了 2 天" —— 其实它根本没发完。未发完保持空值，
            #    进度由 `all_shipped` / `remaining` 说明（前端据此显示"未完成 · 还剩 N"）。
            "last_batch_vs_delivery_days": (
                (last_shipped_on - suggested_ship).days
                if settled and last_shipped_on and suggested_ship
                else None
            ),
            #: 这个偏差比的是**发货**，不是到货。系统里没有"实际到货日"这个
            #: 事实字段，所以不能声称知道实际到货延迟 —— 名字和这里都写清楚。
            "last_batch_vs_delivery_basis": "shipping",
            #: 客户交期换算出来的建议发货日（前端可拿它解释"还剩几天"）
            "suggested_ship_date": suggested_ship,
            #: 还没发完的批次数 —— 它们不参与上面的偏差，单独标出来
            "pending_batch_count": pending_batch_count,
        },
    }


async def create_shipment_batch(
    session: AsyncSession,
    order: SalesOrder,
    *,
    payload,  # ShipmentBatchCreate
    user_id: int,
) -> OrderShipmentBatch:
    """建批次。计划量不得超过该明细未计划量（订购 − 已计划），防重复排产。

    第九批 §9.6：这里原来**没有锁**（而发货登记有）。两个并发请求能同时读到
    "订购 10、未计划 10"，各排 8 件 → 总计划 16，两个批次的 `batch_no` 还都是 1。
    现在与 `ship_shipment_batch` 统一口径：**先锁订单行、刷新已加载对象，
    等锁之后再读余额与订单状态**（等待锁之前读到的值一律不用）。
    """
    await _lock_order_row(session, order.id)
    order = await _reload_order(session, order.id)
    if order.status == "cancelled":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已取消的订单不能再排发货批次")

    items = {
        item.id: item
        for item in (
            await session.execute(
                select(SalesOrderItem).where(SalesOrderItem.order_id == order.id)
            )
        ).scalars().all()
    }
    overview = await order_shipments(session, order)
    unplanned = {row["order_item_id"]: Decimal(row["unplanned_exact"]) for row in overview["items"]}

    # 先把整张计划**全部校验完**再落库（第九批 §9.7）：中途报错时不留半张批次。
    for row in payload.items:
        if row.order_item_id not in items:
            raise AppError(ErrorCode.NOT_FOUND, f"订单明细 {row.order_item_id} 不存在", 404)
        if _d(row.planned_qty) > unplanned.get(row.order_item_id, Decimal(0)):
            raise AppError(
                ErrorCode.PARAM_ERROR,
                f"{_sku_label(items[row.order_item_id])}：计划发货 "
                f"{row.planned_qty} 超过还可安排的 "
                f"{unplanned.get(row.order_item_id, Decimal(0))}",
            )

    # 取号看**全部批次（含已取消）**（第九批 §9.6）：只看未取消批次时，
    # 取消掉编号最大的那一批之后，新批次会复用该编号，与它对应的动态跟单节点
    # （按 `batch_no` 命名）错配。
    max_batch_no = (
        await session.execute(
            select(func.max(OrderShipmentBatch.batch_no)).where(
                OrderShipmentBatch.order_id == order.id
            )
        )
    ).scalar_one() or 0
    batch_no = int(max_batch_no) + 1

    batch = OrderShipmentBatch(
        order_id=order.id,
        batch_no=batch_no,
        planned_date=payload.planned_date,
        overdue_reason=payload.overdue_reason,
        remark=payload.remark,
        created_by=user_id,
        created_at=datetime.now(UTC),
    )
    try:
        # SAVEPOINT 包住插入：`(order_id, batch_no)` 的唯一约束是**兜底**，
        # 极端并发下撞上时也要给出可理解的业务错误，而不是一个 500。
        async with session.begin_nested():
            session.add(batch)
            await session.flush()
            for row in payload.items:
                item = items[row.order_item_id]
                session.add(
                    OrderShipmentBatchItem(
                        batch_id=batch.id,
                        order_item_id=row.order_item_id,
                        sku_snapshot=_sku_label(item),
                        planned_qty=_d(row.planned_qty),
                        shipped_qty=Decimal(0),
                    )
                )
            await session.flush()
    except IntegrityError as error:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "该订单的批次号刚刚被占用（可能有人同时在排批次），请刷新后重试",
            409,
        ) from error
    # 第 2 批起按批次动态生成跟单节点（口径 2026-10-04）：首批对应「首批发货」，
    # 后续每批一个独立节点，"分批导致的延期"才统计得出来。
    from app.modules.order import milestones as milestones_svc

    await milestones_svc.ensure_batch_node(
        session, order.id, batch_no, payload.planned_date, created_by=user_id
    )
    return batch


async def reschedule_shipment_batch(
    session: AsyncSession,
    order: SalesOrder,
    batch: OrderShipmentBatch,
    *,
    planned_date,
) -> OrderShipmentBatch:
    """改「计划中」批次的计划发货日（交期变更后人工校准）。

    只动**计划**，不动任何实际日期：已发货/已取消的批次拒绝（那是事实，
    要改请走取消重建）。锁顺序与排批次/实发一致（先订单、后批次），
    等锁后重读状态 —— 否则"看到待发、实际已发"的并发窗口里，
    会把一个已经发出去的批次的计划日改掉。

    批次节点是批次这份事实的投影：同步节点计划日，但不覆盖已登记实际日期的节点。
    """
    await _lock_order_row(session, order.id)
    order = await _reload_order(session, order.id)
    if order.status in ("cancelled", "completed"):
        # 与交期变更同一口径（B04-05）：已完成/已取消订单的履约事实不再改写。
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "订单已完成或已取消，不能调整批次计划日；"
            "如确实需要纠正，请先取消订单并重建（取消需填写理由）",
            422,
        )
    batch = (
        await session.execute(
            select(OrderShipmentBatch)
            .where(OrderShipmentBatch.id == batch.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if batch.order_id != order.id:
        raise AppError(ErrorCode.NOT_FOUND, "批次不属于该订单", 404)
    if batch.status == "shipped":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该批次已登记发货，计划日不能再改")
    if batch.status == "cancelled":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该批次已取消，不能再改计划日")

    batch.planned_date = planned_date
    from app.modules.order import milestones as milestones_svc

    node = (
        await session.execute(
            select(OrderMilestone).where(
                OrderMilestone.order_id == order.id,
                OrderMilestone.node == milestones_svc.batch_node_key(batch.batch_no),
            )
        )
    ).scalar_one_or_none()
    if node is not None and node.actual_date is None:
        node.planned_date = planned_date
    await session.flush()
    return batch


def record_order_freight_payer(order: SalesOrder, freight: ShipmentFreightAmounts) -> None:
    if freight.company_freight_amount is not None:
        payer = "company"
    elif freight.customer_freight_amount is not None:
        payer = "customer"
    else:
        return
    if order.freight_payer and order.freight_payer != payer:
        label = "公司承担" if order.freight_payer == "company" else "客户承担"
        raise AppError(ErrorCode.PARAM_ERROR, f"这笔订单已登记为{label}运费，请按订单承担方登记实际金额", 422)
    order.freight_payer = payer


def ensure_shipment_batch_pending(batch: OrderShipmentBatch) -> None:
    if batch.status == "shipped":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该批次已登记发货")
    if batch.status == "cancelled":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该批次已取消")


async def ship_shipment_batch(
    session: AsyncSession,
    order: SalesOrder,
    batch: OrderShipmentBatch,
    *,
    payload,  # ShipmentBatchShip
    operator_id: int | None,
) -> None:
    """登记实发：批次置 shipped、写实际日期与物流，推进订单状态到"已发货"。"""
    if batch.order_id != order.id:
        raise AppError(ErrorCode.NOT_FOUND, "批次不属于该订单", 404)
    # 统一锁顺序：**先锁订单、再锁批次**（与排批次 / 取消批次共用同一把锁），
    # 等待锁之后重新读数量余额与订单状态。
    await _lock_order_row(session, order.id)
    order = await _reload_order(session, order.id)
    batch = (await session.execute(
        select(OrderShipmentBatch).where(OrderShipmentBatch.id == batch.id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one()
    ensure_shipment_batch_pending(batch)

    # ---- 实际发货日不得晚于**业务今天**（第三批审查 P2，2026-10-12）----
    #
    # 从前这一行是直接写的（`batch.actual_ship_date = payload.actual_ship_date or 今天`），
    # 于是填一个"十天以后"的日期：批次立刻算已发货、整单随后能标已完成 ——
    # 一个还没发生的日期被当成履约证据，发货统计与交付准时率全跟着它走。
    #
    # 校验必须放在**改数量与改状态之前**：否则拦下来时 `shipped_qty` 已经被写过，
    # 留下一半的脏数量（与第九批 §9.7 同一个道理）。
    ship_date = payload.actual_ship_date or today_business()
    if ship_date > today_business():
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"实际发货日（{ship_date}）不能晚于今天（{today_business()}）："
            "还没发生的日期不是发货事实。要提前排产请填「计划发货日」；"
            "确已发货、只是日期填错了，请按真实发生的那天补录。",
            422,
        )

    batch_items = (
        await session.execute(
            select(OrderShipmentBatchItem).where(
                OrderShipmentBatchItem.batch_id == batch.id
            )
        )
    ).scalars().all()
    if not batch_items:
        raise AppError(ErrorCode.PARAM_ERROR, "批次没有明细，先补计划量")

    ship_inputs = (
        {row.order_item_id: _d(row.shipped_qty) for row in payload.items}
        if payload.items is not None
        else None
    )
    # 明确提供实发明细时必须覆盖整个批次，避免漏传一行就被记成按计划发货。
    if ship_inputs is not None:
        unknown = sorted(set(ship_inputs) - {row.order_item_id for row in batch_items})
        if unknown:
            raise AppError(
                ErrorCode.PARAM_ERROR,
                f"明细 {unknown[0]} 不属于本批次，请刷新页面后重新选择",
                422,
            )
        missing = next((row for row in batch_items if row.order_item_id not in ship_inputs), None)
        if missing is not None:
            label = missing.sku_snapshot or f"订单明细 {missing.order_item_id}"
            raise AppError(
                ErrorCode.PARAM_ERROR,
                f"「{label}」缺少实发数量。请填齐本批实发数量，未发货请填 0",
                422,
            )

    overview = await order_shipments(session, order)
    shipped_before = {
        row["order_item_id"]: Decimal(row["shipped_exact"]) for row in overview["items"]
    }
    ordered = {
        row["order_item_id"]: Decimal(row["ordered_exact"]) for row in overview["items"]
    }

    # **先把整批算完并校验，再落数量**（第九批 §9.7）：原来是边算边写，
    # 中途报错时前面的明细已经改过 `shipped_qty`，留下一半的脏数量。
    resolved: dict[int, Decimal] = {}
    for row in batch_items:
        qty = (
            ship_inputs[row.order_item_id]
            if ship_inputs is not None
            else _d(row.planned_qty)
        )
        if qty < 0:
            raise AppError(ErrorCode.PARAM_ERROR, "实发量不能为负")
        total = shipped_before.get(row.order_item_id, Decimal(0)) + qty
        if total > ordered.get(row.order_item_id, Decimal(0)):
            raise AppError(
                ErrorCode.PARAM_ERROR,
                f"{row.sku_snapshot or row.order_item_id}：累计实发 {total} "
                f"超过订购量 {ordered.get(row.order_item_id, Decimal(0))}",
            )
        resolved[row.order_item_id] = qty

    # 一张批次登记后必须代表真实发货；整批都是 0 只会制造一个“已发货”
    # 状态和实际数量全为零的假事实。允许多明细批次中某一行明确为 0，
    # 但至少要有一行实际发出正数。
    if not any(qty > 0 for qty in resolved.values()):
        raise AppError(ErrorCode.PARAM_ERROR, "整批实发量不能为 0，请填写实际发货数量", 422)

    record_order_freight_payer(order, payload)
    for row in batch_items:
        row.shipped_qty = resolved[row.order_item_id]

    batch.status = "shipped"
    # 用上面校验过的那个日期（不再在这里重新算一遍：两处各算一次必然会漂）
    batch.actual_ship_date = ship_date
    batch.logistics_company = payload.logistics_company
    batch.tracking_no = payload.tracking_no
    batch.company_freight_amount = payload.company_freight_amount
    batch.customer_freight_amount = payload.customer_freight_amount
    # 逾期原因是"归因"，不是装饰：晚发了就把为什么晚记在这一批上，
    # 否则事后只能看到"晚了 5 天"，说不出是不是因为分批
    if payload.overdue_reason:
        batch.overdue_reason = payload.overdue_reason
    if payload.remark:
        batch.remark = payload.remark
    await session.flush()

    # 动态批次节点：实发时把实际日登记上（首批仍是人工登记，不动固定节点）
    from app.modules.order import milestones as milestones_svc

    await milestones_svc.mark_batch_shipped(
        session, order.id, batch.batch_no, batch.actual_ship_date
    )

    # 首批/任一批实发只推进到"已发货"；completed 由 change_status 的未发量闸门把关
    if order.status in ("pending", "in_production"):
        await change_status(
            session,
            order,
            new_status="shipped",
            operator_id=operator_id,
            source="WEB",
            remark=f"第 {batch.batch_no} 批发货（{batch.tracking_no or '无单号'}）",
        )

    from app.modules.followup.service import record_and_notify

    quantities = "；".join(
        f"{row.sku_snapshot or row.order_item_id}：{row.shipped_qty}" for row in batch_items
    )
    await record_and_notify(
        session, customer_id=order.customer_id, operator_id=operator_id, owner_id=order.owner_id,
        title="登记实际发货",
        content=f"订单 {order.order_no} 第 {batch.batch_no} 批已实发，"
                f"实发日期 {batch.actual_ship_date}；本批数量：{quantities}",
        business_type="order", business_id=order.id, order_id=order.id,
        event_key=f"order:batch_ship:{batch.id}",
    )


async def cancel_shipment_batch(
    session: AsyncSession, batch: OrderShipmentBatch
) -> None:
    """取消一个还没发货的批次。

    第九批 §9.6：这里原来**没有加锁**，和排批次 / 实发并发时会读到过期状态。
    现在按统一顺序拿锁（先订单、后批次），再判状态。
    """
    await _lock_order_row(session, batch.order_id)
    batch = (
        await session.execute(
            select(OrderShipmentBatch)
            .where(OrderShipmentBatch.id == batch.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if batch.status == "shipped":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "已发货的批次不能取消，请走退换流程")
    if batch.status == "cancelled":
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该批次已取消")
    batch.status = "cancelled"
    # 批次取消 → 撤掉它的动态节点，否则会凭空冒出个逾期的"第 N 批发货"
    from app.modules.order import milestones as milestones_svc

    await milestones_svc.drop_batch_node(session, batch.order_id, batch.batch_no)
    await session.flush()


async def record_external_order_id(
    session: AsyncSession, *, order_id: int, external_id: str, system_type: str = "MES"
) -> None:
    session.add(
        ExternalMapping(
            system_type=system_type,
            business_type="order",
            internal_id=order_id,
            external_id=external_id,
            last_sync_at=datetime.now(UTC),
        )
    )


async def order_context(session: AsyncSession, orders: list[SalesOrder]) -> dict:
    customer_ids = {o.customer_id for o in orders}
    # 当前负责人与签单归属都要解析姓名：两者不同时界面要说明"业绩算谁"
    owner_ids = {o.owner_id for o in orders if o.owner_id}
    owner_ids |= {o.sales_owner_id for o in orders if o.sales_owner_id}
    order_ids = [o.id for o in orders]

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
    received: dict[int, Decimal] = {}
    return_offsets: dict[int, Decimal] = {}
    counts: dict[int, int] = {}
    if order_ids:
        received = {
            int(oid): Decimal(total or 0)
            for oid, total in (
                await session.execute(
                    select(PaymentRecord.order_id, func.coalesce(func.sum(PaymentRecord.received_amount), 0))
                    .where(PaymentRecord.order_id.in_(order_ids), PaymentRecord.status == "confirmed")
                    .group_by(PaymentRecord.order_id)
                )
            ).all()
        }
        # 售后退款里系统自动抵扣的未付款：订单详情的“客户未付款余额”必须减掉，
        # 否则结算后汇总已经 0、详情还挂着旧数，用户会以为没生效。
        from app.modules.returns.model import SalesReturn
        from app.modules.returns.service import SETTLED_RETURN_STATUSES

        return_offsets = {
            int(oid): Decimal(total or 0)
            for oid, total in (
                await session.execute(
                    select(SalesReturn.order_id, func.coalesce(func.sum(SalesReturn.offset_amount), 0))
                    .where(
                        SalesReturn.order_id.in_(order_ids),
                        SalesReturn.status.in_(SETTLED_RETURN_STATUSES),
                    )
                    .group_by(SalesReturn.order_id)
                )
            ).all()
        }
        counts = {
            int(oid): int(count)
            for oid, count in (
                await session.execute(
                    select(SalesOrderItem.order_id, func.count(SalesOrderItem.id))
                    .where(SalesOrderItem.order_id.in_(order_ids))
                    .group_by(SalesOrderItem.order_id)
                )
            ).all()
        }
    return {
        "customers": customers,
        "owners": owners,
        "received": received,
        "return_offsets": return_offsets,
        "counts": counts,
    }


async def plan_summary(session: AsyncSession, plan: ReceivablePlan) -> dict:
    from app.modules.payment import service as payment_service

    return await payment_service.serialize_plan(session, plan)
