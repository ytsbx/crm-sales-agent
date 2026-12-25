"""MES 待确认队列与逐原行份额拆分。

D11 方案 B 的本地持久化：
- 一个聚水潭未出库正式单只对应一条 `MesOrderPlan`（同一订单只建一笔有效待发）；
- 每条报价原行对应一条 `MesOrderShare`，分别保存外仓、工厂、待分配份额，
  以及工厂份额内的现货/需生产拆分；
- 份额审批通过后才允许生成并推送 MES 报文，报文原文与摘要一并留存。

本表只服务 CRM 侧发单前核对，不修改聚水潭快照、报价明细或 MES 仓库。
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base, IdMixin, JSONType, TimestampMixin

PLAN_PENDING = "pending"
PLAN_SUBMITTED = "submitted"
PLAN_APPROVED = "approved"
PLAN_PUSHED = "pushed"
PLAN_NOT_REQUIRED = "not_required"

PLAN_STATUS_LABELS = {
    PLAN_PENDING: "待确认",
    PLAN_SUBMITTED: "待审批",
    PLAN_APPROVED: "已通过",
    PLAN_PUSHED: "已推送",
    PLAN_NOT_REQUIRED: "无需生产",
}


class MesOrderPlan(Base, IdMixin, TimestampMixin):
    """一张 CRM 已核实正式单的 MES 待确认/待发计划。"""

    __tablename__ = "mes_order_plans"
    __table_args__ = (
        UniqueConstraint("jst_order_id", name="uq_mes_order_plans_jst_order"),
        Index("ix_mes_order_plans_status", "status"),
        Index("ix_mes_order_plans_order_no", "order_no"),
    )

    jst_order_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    quote_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    quote_version_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    order_no: Mapped[str] = mapped_column(String(64), nullable=False)
    #: pending / submitted / approved / pushed / not_required
    status: Mapped[str] = mapped_column(String(24), default=PLAN_PENDING, nullable=False)
    receiving_factory: Mapped[str] = mapped_column(String(128), nullable=False)
    promised_date: Mapped[date | None] = mapped_column(Date, nullable=True)

    submitted_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approved_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_remark: Mapped[str | None] = mapped_column(Text, nullable=True)

    #: 审批通过时生成并冻结的 MES 原协议正文；重试发送同一份字节，不重新组装。
    request_payload: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    request_bytes: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    request_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MesOrderShare(Base, IdMixin):
    """原行份额：外仓 + 工厂 + 待分配 = 有效应交量；工厂现货 + 需生产 = 工厂份额。"""

    __tablename__ = "mes_order_shares"
    __table_args__ = (
        UniqueConstraint("plan_id", "quote_item_id", name="uq_mes_order_shares_plan_item"),
        UniqueConstraint("plan_id", "line_no", name="uq_mes_order_shares_plan_line"),
        Index("ix_mes_order_shares_plan", "plan_id"),
    )

    plan_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("mes_order_plans.id"), nullable=False)
    #: 对应 quote_items.id，保留原行身份，不按同款 SKU 合并。
    quote_item_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    line_no: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sku_code: Mapped[str] = mapped_column(String(64), nullable=False)
    sku_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    unit: Mapped[str] = mapped_column(String(16), nullable=False)
    effective_qty: Mapped[Decimal] = mapped_column(Numeric(16, 4), nullable=False)
    external_qty: Mapped[Decimal] = mapped_column(Numeric(16, 4), default=0, nullable=False)
    factory_qty: Mapped[Decimal] = mapped_column(Numeric(16, 4), default=0, nullable=False)
    unassigned_qty: Mapped[Decimal] = mapped_column(Numeric(16, 4), default=0, nullable=False)
    factory_stock_qty: Mapped[Decimal] = mapped_column(Numeric(16, 4), default=0, nullable=False)
    factory_production_qty: Mapped[Decimal] = mapped_column(
        Numeric(16, 4), default=0, nullable=False
    )