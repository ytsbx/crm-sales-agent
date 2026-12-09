"""销售订单、订单明细与履约状态历史。

关于 ERP/MES：文档要求 CRM 推订单、拉履约状态，但对方系统尚未就绪。
这一版把 `erp_order_id`、状态历史、`external_mappings` 都留好，
接口接通前状态由人工维护，接通后由 Adapter 回写，CRM 侧结构不用改。
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base, IdMixin, JSONType, TimestampMixin

SHIPMENT_STATUS_LABEL = {
    "planned": "待发货",
    "shipped": "已发货",
    "cancelled": "已取消",
}

ORDER_STATUS_LABEL = {
    "pending": "待生产",
    "in_production": "生产中",
    "shipped": "已发货",
    "delivered": "已签收",
    "completed": "已完成",
    "cancelled": "已取消",
}


class SalesOrder(Base, IdMixin, TimestampMixin):
    __tablename__ = "sales_orders"
    __table_args__ = (
        Index("ix_sales_orders_customer", "customer_id"),
        # 同一报价版本只能转一次订单（幂等）
        Index("ix_sales_orders_quote_version", "quote_version_id", unique=True),
        Index("ix_sales_orders_sales_owner", "sales_owner_id"),
    )

    order_no: Mapped[str] = mapped_column(String(32), unique=True)
    customer_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("customers.id"))
    opportunity_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    quote_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    quote_version_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    owner_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 签单负责人 = 业绩归属（文档 :61「交接后保留历史业绩归属」/ §3.8）。
    # 创建订单时写死，**离职交接与手工改负责人都不动它**。
    #
    # 为什么必须和 owner_id 分两列：owner_id 是"当前负责人"，管数据范围与
    # 跟进责任（谁看得到这单、谁去催款），它会随交接和手工调整而变；业绩若
    # 跟着它走，销售离职后他谈下来的单子收的钱就记到接手人名下了。反过来
    # 交接如果不动 owner_id，接手人又看不到这些订单、等于没人跟进。
    # 两列并存才同时满足"有人接"和"历史业绩不改写"。
    sales_owner_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 聚水潭内部订单号 o_id（2026-12-09 主人拍板二期第 1 步"接号"）。
    # 人工填或将来订单写回自动带；出货台账按它把出库单挂回本订单，
    # 并在面单业务员空着时按本单 sales_owner_id 兜底归属（路 B）。
    jst_o_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    total_amount: Mapped[Decimal] = mapped_column(Numeric(16, 2), default=0)
    #: 总额**组成**快照（2026-10-09「产品价格与运费分离」）。
    #:
    #: 订单页要能解释"这个总额是怎么来的"，不能只给一个数：
    #:     应付合计 = 产品货款 + 运费 + 其他费用 + 优惠
    #: 这四个值与 `total_amount` 在同一时刻从报价版本冻结下来，
    #: **之后报价怎么改都不影响本单**（订单读自己的快照，不回查报价）。
    #:
    #: ⚠️ 它们都已经含在 `total_amount` 里，展示时只做拆分，不要再相加一次。
    #: 可空：历史订单没有留存，展示时明确写"待核实"，不拿今天的数据回填冒充。
    goods_amount: Mapped[Decimal | None] = mapped_column(
        Numeric(16, 2), nullable=True, comment="产品货款（Σ 产品单价×数量）"
    )
    logistics_amount: Mapped[Decimal | None] = mapped_column(
        Numeric(16, 2), nullable=True, comment="运费（代收代付，已含在 total_amount 里）"
    )
    # 报价转单时保留承担方。无依据的旧单在首次登记实际运费时记录。
    freight_payer: Mapped[str | None] = mapped_column(String(8), nullable=True)
    other_charge_amount: Mapped[Decimal | None] = mapped_column(
        Numeric(16, 2), nullable=True, comment="其他附加费用（非运费、非折扣，已含在 total_amount 里）"
    )
    discount_amount: Mapped[Decimal | None] = mapped_column(
        Numeric(16, 2), nullable=True, comment="优惠（负数，与报价/库内约定一致）"
    )
    #: 转单时报价版本用的产品核价口径，随单冻结（历史订单为 NULL = 当时是旧口径）。
    pricing_basis: Mapped[str | None] = mapped_column(
        String(32), nullable=True, comment="转单时报价版本的产品核价口径；NULL=历史订单（含运费的老口径）"
    )
    currency: Mapped[str] = mapped_column(String(8), default="CNY")
    status: Mapped[str] = mapped_column(String(24), default="pending")
    erp_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    delivery_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    delivery_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    transit_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    plan_offsets: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    payment_terms: Mapped[str | None] = mapped_column(String(128), nullable=True)
    remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SalesOrderItem(Base, IdMixin):
    __tablename__ = "sales_order_items"
    __table_args__ = (Index("ix_sales_order_items_order", "order_id"),)

    order_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("sales_orders.id"))
    #: 定制件在投产前没有 SKU（场景09）：**必须允许为空**，靠下面的需求编号溯源。
    #: 此前非空 → 定制报价转到订单这一步必然违反约束，定制主路径断在最后一环。
    sku_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("skus.id"), nullable=True
    )
    #: 定制件的需求溯源（与 quote_items 同构：编号快照 + 外键）
    inquiry_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    inquiry_no_snapshot: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sku_snapshot: Mapped[str | None] = mapped_column(String(200), nullable=True)
    quote_item_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    source_snapshot: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    specification: Mapped[str | None] = mapped_column(String(200), nullable=True)
    quantity: Mapped[Decimal] = mapped_column(Numeric(16, 3), default=0)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(16, 4), default=0)
    amount: Mapped[Decimal] = mapped_column(Numeric(16, 2), default=0)
    remark: Mapped[str | None] = mapped_column(Text, nullable=True)


class OrderShipmentBatch(Base, IdMixin):
    """发货批次（文档 §3.5/场景13）：分批发货的计划与事实。

    计划（planned_date/各明细 planned_qty）与实际（actual_ship_date/shipped_qty、
    物流单号）分开记——跟单的承诺和事实不能混在一个字段里。
    首批发货只推进订单到"已发货"；整单 completed 的闸门在 change_status。
    """

    __tablename__ = "order_shipment_batches"
    __table_args__ = (
        Index("ix_order_shipment_batches_order", "order_id"),
        CheckConstraint(
            "company_freight_amount IS NULL OR customer_freight_amount IS NULL",
            name="ck_shipment_one_freight_payer",
        ),
        # 第九批 §9.6：同一订单的批次号必须唯一。
        # 应用层已经做了两件事（排批次与实发统一锁订单行；取号看全部批次、
        # 含已取消），这条约束是**兜底**：万一并发还是漏过应用层的锁，
        # 也应该在库里撞住，而不是写出两个"第 1 批"。
        UniqueConstraint("order_id", "batch_no", name="uq_shipment_batch_no"),
    )

    order_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("sales_orders.id"))
    batch_no: Mapped[int] = mapped_column(BigInteger, default=1)  # 第几批，从 1 起
    status: Mapped[str] = mapped_column(String(16), default="planned")  # planned/shipped/cancelled
    planned_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    actual_ship_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    company_freight_amount: Mapped[Decimal | None] = mapped_column(Numeric(16, 2), nullable=True)
    customer_freight_amount: Mapped[Decimal | None] = mapped_column(Numeric(16, 2), nullable=True)
    logistics_company: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tracking_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 逾期原因：把"第 2 批晚了几天"归因到"因为分批/因为生产/因为客户改期"。
    #: 数据只能算出"晚了几天"，算不出"为什么"——归因必须有人填。
    overdue_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 批次逾期提醒的"推过了"凭证（与里程碑同一套做法：每批只推一次）
    overdue_notified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class OrderShipmentBatchItem(Base, IdMixin):
    """批次明细：本批对哪个订单明细发多少。剩余量 = 订购量 − 各已发批次合计。"""

    __tablename__ = "order_shipment_batch_items"
    __table_args__ = (
        Index("ix_order_shipment_batch_items_batch", "batch_id"),
        UniqueConstraint("batch_id", "order_item_id", name="uq_shipment_batch_item"),
    )

    batch_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("order_shipment_batches.id"))
    order_item_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("sales_order_items.id"))
    sku_snapshot: Mapped[str | None] = mapped_column(String(200), nullable=True)
    planned_qty: Mapped[Decimal] = mapped_column(Numeric(16, 3), default=0)
    shipped_qty: Mapped[Decimal] = mapped_column(Numeric(16, 3), default=0)


class OrderStatusHistory(Base, IdMixin):
    __tablename__ = "order_status_history"
    __table_args__ = (Index("ix_order_status_history_order", "order_id"),)

    order_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("sales_orders.id"))
    old_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    new_status: Mapped[str] = mapped_column(String(24))
    source: Mapped[str] = mapped_column(String(16), default="WEB")  # WEB/ERP/AGENT
    operator_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class OrderMilestone(Base, IdMixin):
    """跟单里程碑（领导模块⑤）：从客户交期倒推的关键节点，跟单人工登记实际日期。"""

    __tablename__ = "order_milestones"
    __table_args__ = (
        Index("ix_order_milestones_order", "order_id"),
        # 并发首次打开同一订单的跟单 Tab 会同时初始化：唯一约束封死重复行
        UniqueConstraint("order_id", "node", name="uq_order_milestones_order_node"),
    )

    order_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("sales_orders.id", ondelete="CASCADE"))
    node: Mapped[str] = mapped_column(String(32))
    planned_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    actual_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    # ---- 文档（方案 :103）要求节点记录「计划日、实际日、责任人、来源证据、逾期原因和状态」----
    # 前三项原先只有计划日/实际日，责任人、来源证据、逾期原因三项没落地：
    # 没有"责任人"就不知道该催谁；没有"来源证据"事后无法回看当初凭什么这么排；
    # 没有"逾期原因"就只能说"晚了 5 天"，说不出"为什么晚"——**归因全靠人填**，
    # 系统不猜（猜测出来的归因比没有归因更危险，会被当成事实引用）。
    owner_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    evidence: Mapped[str | None] = mapped_column(Text, nullable=True)
    overdue_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 逾期提醒只在第一次逾期时推一次，这个时间戳就是"推过了"的凭证
    skip_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    skipped_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    skipped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    overdue_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class OrderScheduleChange(Base, IdMixin):
    """交期变更单（方案 :105）。

    原文：「客户改交期、样品未通过或生产延期时，**展示受影响节点及批次**，
    责任人确认调整并**保留修改前后版本**。」

    三件事各自都有落点：
    - 展示受影响面 → `affected` 里存节点与批次的"旧计划日 → 新计划日"；
    - 责任人确认 → `owner_id`(该找谁确认) / `confirmed_by` / `confirmed_at`，
      未确认前不改任何计划日期，因此"确认"是一个真实动作而不是装饰；
    - 保留前后版本 → `affected` 在确认时**不回写**，它就是那一版调整的存档，
      订单交期再改一次会生成新的一张变更单，旧的那张永远留着当时的对比。
    """

    __tablename__ = "order_schedule_changes"
    __table_args__ = (
        Index("ix_order_schedule_changes_order", "order_id"),
        # 同一订单同时只允许一张待确认的变更单；已确认的历史单可以有多张
        Index(
            "uq_schedule_change_pending_per_order",
            "order_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    order_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("sales_orders.id"))
    old_delivery_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    new_delivery_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: {"nodes": [...], "batches": [...]}，每项含 before/after 计划日
    affected: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    #: 该为此变更负责确认的人（默认订单负责人）
    owner_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    confirmed_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    confirm_remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 作废（发起人改主意 / 交期又变回来了）。**必须有这条出口**：
    #: 库上有"一单只能有一张 pending"的部分唯一索引，没有作废路径的话，
    #: 一张没人确认的变更单会永久堵死这个订单之后所有的交期变更。
    cancel_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancelled_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class OrderDraft(Base, IdMixin, TimestampMixin):
    """准备资料，不属于 SalesOrder，不能进入生产、应收或成交统计。"""
    __tablename__ = 'order_drafts'
    __table_args__ = (Index('ix_order_drafts_owner', 'owner_id'),)
    customer_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('customers.id'))
    opportunity_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    owner_id: Mapped[int] = mapped_column(BigInteger)
    source_context: Mapped[dict] = mapped_column(JSONType)
    status: Mapped[str] = mapped_column(String(16), default='draft', server_default='draft')
    currency: Mapped[str] = mapped_column(String(8), default='CNY', server_default='CNY')
    delivery_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    payment_terms: Mapped[str | None] = mapped_column(Text, nullable=True)
    remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    order_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey('sales_orders.id'), nullable=True)
    request_key: Mapped[str] = mapped_column(String(36), unique=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(default=1, server_default='1')
    created_by: Mapped[int] = mapped_column(BigInteger)


class OrderDraftItem(Base, IdMixin):
    __tablename__ = 'order_draft_items'
    __table_args__ = (Index('ix_order_draft_items_draft', 'draft_id'),)
    draft_id: Mapped[int] = mapped_column(BigInteger, ForeignKey('order_drafts.id'))
    source_snapshot: Mapped[dict] = mapped_column(JSONType)
    name: Mapped[str] = mapped_column(String(200))
    quantity: Mapped[Decimal] = mapped_column(Numeric(16,3))
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(16,4), nullable=True)
    specification: Mapped[str | None] = mapped_column(Text, nullable=True)
    remark: Mapped[str | None] = mapped_column(Text, nullable=True)


class JstOrderWritebackJob(Base, IdMixin, TimestampMixin):
    """订单写回聚水潭的出箱（二期第 2 步，2026-12-09 主人拍板）。

    一行 = 一次写回意图：kind=create 建单 / kind=cancel 未发货同步作废。
    payload 是上传报文快照（官方 orders.upload 数组里的一个元素），重发同报文
    按 shop_id+so_id 判更新；cancel 用整单 refund_status=success 语义。
    成功后 create 箱把对面返回的 o_id 记回 jst_o_id 并自动填订单接号。
    """

    __tablename__ = "jst_order_writeback_jobs"
    __table_args__ = (Index("ix_jst_order_writeback_jobs_status", "status"),
                      Index("ix_jst_order_writeback_jobs_order", "order_id"))

    kind: Mapped[str] = mapped_column(String(8), default="create")
    order_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("sales_orders.id"))
    shop_id: Mapped[str] = mapped_column(String(32))
    shop_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payload: Mapped[dict] = mapped_column(JSONType)
    #: pending / success / failed（attempts 用完即 failed，人工重试才复活）
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(BigInteger, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: create 成功后对面返回的内部订单号
    jst_o_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
