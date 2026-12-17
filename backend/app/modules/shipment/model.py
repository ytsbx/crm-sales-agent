"""出货台账四张表：主表 / 明细 / 买家对照 / 分销商对照。

设计口径（2026-12-09 主人确认清单 8-14）：
- 一张出库单一条，聚水潭出库单号 io_id 唯一防重；
- 原始报文留快照（raw），作废/撤销只改 status 不删行；
- 金额三态：verified 已核 / pending 待核 / anomaly 异常，后两者不进合计；
- 归属三态：auto 对照表自动挂 / claimed 人工认领 / unattributed 未归属；
- 认领一次，同买家（店铺+买家编号）或同分销商前后所有未归属单自动挂。
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Computed, Text, Date, JSON, BigInteger, DateTime, ForeignKey, Index, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base, IdMixin, TimestampMixin

#: 金额状态：已核 / 待核（缺金额）/ 异常（算不平）
AMOUNT_VERIFIED = "verified"
AMOUNT_PENDING = "pending"
AMOUNT_ANOMALY = "anomaly"
#: 供销源单整单无价＝未结算（正常业务态，不跑核实、不进合计），与"该有价却缺"的待核分开
AMOUNT_NO_PRICE = "no_price"
AMOUNT_STATUSES = (AMOUNT_VERIFIED, AMOUNT_PENDING, AMOUNT_ANOMALY, AMOUNT_NO_PRICE)

#: 归属状态：对照表自动 / 人工认领 / 未归属
ATTR_AUTO = "auto"
ATTR_CLAIMED = "claimed"
ATTR_UNATTRIBUTED = "unattributed"
ATTR_STATUSES = (ATTR_AUTO, ATTR_CLAIMED, ATTR_UNATTRIBUTED)


class JstShipment(Base, IdMixin, TimestampMixin):
    """出货主表：一张聚水潭销售出库单一条。"""

    __tablename__ = "jst_shipments"

    io_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    o_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    so_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    shop_id: Mapped[str] = mapped_column(String(32), index=True)
    shop_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    #: 出库时间（聚水潭 io_date：创建即默认、取消不清除），榜单按它归日
    io_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    #: WaitConfirm/Confirmed/Delete/Cancelled/OuterConfirming/Archive
    status: Mapped[str] = mapped_column(String(32), default="Confirmed")
    order_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    drp_co_id_from: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    labels: Mapped[str | None] = mapped_column(String(512), nullable=True)
    buyer_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # 平台加密买家 ID 实测超 128 字符（2026-12-09 真实只读验收抓到），留 512
    shop_buyer_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    receiver_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    receiver_mobile: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pay_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    buyer_paid_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    freight: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    free_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    amount_status: Mapped[str] = mapped_column(String(16), default=AMOUNT_PENDING, index=True)
    #: 金额关发现的问题清单（人话），异常/待核时给处理人看
    amount_issues: Mapped[list | None] = mapped_column(JSON, nullable=True)
    #: 单上原文业务员（聚水潭 order_staff_name），只信它，不猜录单人
    sales_staff_name: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    sales_owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True, index=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("customers.id"), nullable=True, index=True)
    attribution_status: Mapped[str] = mapped_column(String(16), default=ATTR_UNATTRIBUTED, index=True)
    #: 客户挂上的依据：buyer_link / drp_link / claim
    attribution_basis: Mapped[str | None] = mapped_column(String(32), nullable=True)
    claimed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: 聚水潭原始报文快照（作废争议时翻原单）
    raw: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 仅用于检索。数据库随原始快照同步更新，业务写入仍只保存原文。
    q_created: Mapped[str | None] = mapped_column(
        Text, Computed("raw ->> 'created'", persisted=True), deferred=True, index=True)
    q_l_id: Mapped[str | None] = mapped_column(
        Text, Computed("raw ->> 'l_id'", persisted=True), deferred=True, index=True)
    q_currency: Mapped[str | None] = mapped_column(
        Text, Computed("raw ->> 'currency'", persisted=True), deferred=True)
    raw_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    jst_modified: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    jst_ts: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    creator_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    collected_count: Mapped[int] = mapped_column(default=1)

    __table_args__ = (
        Index("ix_jst_shipments_buyer_key", "shop_id", "buyer_id"),
    )


class JstShipmentItem(Base, IdMixin):
    """出货明细：一张单里的每种货一行，价格核对核到行。"""

    __tablename__ = "jst_shipment_items"

    shipment_id: Mapped[int] = mapped_column(ForeignKey("jst_shipments.id"), index=True)
    ioi_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    sku_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    name: Mapped[str | None] = mapped_column(String(256), nullable=True)
    qty: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    sale_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    sale_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    #: 这张单当时聚水潭给的基础售价（sale_base_price）快照，不是成本；用于单价核对
    base_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    buyer_paid_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4), nullable=True)
    #: 行级单价×数量是否算得平；None=缺输入没法核
    line_ok: Mapped[bool | None] = mapped_column(nullable=True)


class JstBuyerLink(Base, IdMixin, TimestampMixin):
    """买家对照：买家编号 → CRM 客户。认领一次，跨店自动挂（2026-12-11）。

    买家号是聚水潭全局买家档案，同一采购方在多家店下单仍是同一个号；
    shop_id 只记首次确认来源，不参与匹配。
    """

    __tablename__ = "jst_buyer_links"

    shop_id: Mapped[str] = mapped_column(String(32))
    buyer_id: Mapped[str] = mapped_column(String(64))
    buyer_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    confirmed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("buyer_id", name="uq_jst_buyer_links_buyer"),
    )


class JstDrpLink(Base, IdMixin, TimestampMixin):
    """分销商对照：聚水潭分销商公司编号 → CRM 客户（自动建档或人工绑定）。"""

    __tablename__ = "jst_drp_links"

    drp_co_id: Mapped[str] = mapped_column(String(32), unique=True)
    drp_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    confirmed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class JstDrpPartner(Base, IdMixin, TimestampMixin):
    """分销商名字字典：聚水潭「我的分销商」列表（drp_co_id → 名字）。

    分销商名字本应按订单 drp_from 带出；但淘宝/拼多多的奇门分销单在订单接口
    查不到（接口盲区），只能靠分销商列表兜底。客户档案通过 JstDrpLink 关联。
    """

    __tablename__ = "jst_drp_partners"

    drp_co_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    salesman: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    modified: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class JstSalesLink(Base, IdMixin, TimestampMixin):
    """聚水潭单上业务员名 → CRM 员工 的映射字典（2026-12-09 主人拍板）。

    依据仍是单上写的人（不是店名兜底）。同步时认亲成功自动登记一行；
    认不出的名字登记 user_id=NULL 的待确认行，人在界面指一次员工后，
    同名历史单的业务员回填、往后新单直接按字典归属。
    人工确认过的映射不被自动认亲覆盖。
    """

    __tablename__ = "jst_sales_links"
    __table_args__ = (UniqueConstraint("jst_name", name="uq_jst_sales_links_name"),)

    jst_name: Mapped[str] = mapped_column(String(128))
    user_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=True, index=True)
    #: auto=同步认亲自动登记 / manual=人工指定
    source: Mapped[str] = mapped_column(String(16), default="auto")
    confirmed_by: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class JstFreightBill(Base):
    """已核对的聚水潭账单，一个出库单最多使用一条，金额为空表示未采用。"""
    __tablename__ = "jst_freight_bills"

    io_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    o_id: Mapped[int] = mapped_column(BigInteger)
    route: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    shipped_on: Mapped[date] = mapped_column(Date, index=True)
    tracking: Mapped[str] = mapped_column(String(128), index=True)
    shop_id: Mapped[str] = mapped_column(String(32))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
