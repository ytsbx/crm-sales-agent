"""成本、价格规则、客户特殊价、价格权限、运费费率。

说明：本文件里的「价格」全部是人民币（客户在国内，不做多币种）。
"""

from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Date, DateTime, ForeignKey, Index, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base, IdMixin, JSONType


class ProductCost(Base, IdMixin):
    """SKU 当前价格（按生效区间留版本）。

    2026-12-07 起，业务端只认两个价格：

    - `factory_cost`：出厂价（成本价），来自聚水潭 `cost_price`，口径是不含税总成本；
    - `sale_price`：基本售价，来自聚水潭 `sale_price`；建议零售价另存market_price。

    原来的采购 / 生产 / 包装 / 加工四项成本已经合并成单一的 `factory_cost`。
    `cost_complete` 只在迁移历史数据时区分「四项都填了」与「只填了一部分」；
    聚水潭同步过来的成本是总成本，直接标记完整。

    价格由聚水潭主数据同步，本表保留生效区间是为了让历史报价快照能解释
    “当时取的是哪一版价格”，不再允许业务端手工拆四项。
    """

    __tablename__ = "product_costs"
    __table_args__ = (Index("ix_product_costs_sku", "sku_id", "effective_from"),)

    #: 迁移期兼容：旧测试/旧脚本仍可能用四项成本构造对象。
    #: 新代码只读写 factory_cost / sale_price，不再把四项写回数据库。
    _LEGACY_COST_FIELDS = ("purchase_cost", "production_cost", "package_cost", "processing_cost")

    def __init__(self, **kwargs):
        if any(field in kwargs for field in self._LEGACY_COST_FIELDS):
            parts = [kwargs.pop(field, None) for field in self._LEGACY_COST_FIELDS]
            if "factory_cost" not in kwargs:
                if not any(part is not None for part in parts):
                    kwargs["factory_cost"] = None
                else:
                    kwargs["factory_cost"] = sum((part or Decimal(0) for part in parts), Decimal(0))
            if "cost_complete" not in kwargs:
                kwargs["cost_complete"] = all(part is not None for part in parts)
        super().__init__(**kwargs)

    sku_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("skus.id"))
    #: 出厂价（成本价），聚水潭 cost_price；NULL = 聚水潭未维护
    factory_cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    #: 基本售价（分销供货价），聚水潭 sale_price；NULL = 聚水潭未维护。
    #: 注意列名沿用历史叫法 sale_price，语义是"对客供货价"，不是零售价。
    sale_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    #: 建议零售价（市场价/吊牌价），聚水潭 market_price；2026-12-12 起同步。
    #: 与基本售价sale_price和出厂成本factory_cost分开存储。
    market_price: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    #: 历史迁移用：四项是否都填全。新同步数据为 True/False，不再由页面维护。
    cost_complete: Mapped[bool | None] = mapped_column(nullable=True)
    currency: Mapped[str] = mapped_column(String(8), default="CNY")
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: 人工"立即停用"的时刻（第十一批 11.5）。非空 = 这条成本不再参与**任何新的核价**。
    #:
    #: 为什么单独一列、而不是"把截止日写成昨天"来实现立即停用：那样库里的截止日就
    #: 不再等于操作日，事后分不清"人停用的"和"自然到昨天到期"；而且"今天才生效"的
    #: 成本会形成 `effective_from > effective_to` 的怪区间。
    #: 也**不能**反过来把取价判据改成"不含当天"——那会动到另一类正常设置的有效期。
    #: 落成时间戳而不是布尔：翻记录时能直接看出**什么时候**被停用的。
    #:
    #: 停用**不删历史、也不动已保存报价的成本快照**：历史报价记的是它当时取到的那份
    #: 成本，不随这条被停用而变。
    stopped_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    #: 缺价时页面/接口统一用这个中文名，避免各处再写一份
    COST_LABELS = {"factory_cost": "出厂价"}

    @property
    def total_cost(self) -> Decimal:
        """兼容旧核价字段名：现在总成本就是出厂价。"""
        return self.factory_cost or Decimal(0)

    @property
    def missing_components(self) -> list[str]:
        """未提供的价格项中文名（空列表 = 出厂价已维护）。"""
        return [] if self.is_complete else ["出厂价"]

    @property
    def is_complete(self) -> bool:
        if self.cost_complete is not None:
            return self.cost_complete
        return self.factory_cost is not None


class PriceRule(Base, IdMixin):
    """最低保护价 / 目标利润率，可按客户等级与数量区间细分。

    标准价和建议零售价不再存在本表：两者合并为 SKU 当前价格里的 `sale_price`，
    报价折扣直接以它作分母。
    """

    __tablename__ = "price_rules"
    __table_args__ = (Index("ix_price_rules_sku", "sku_id", "status"),)

    def __init__(self, **kwargs):
        # 迁移期兼容：旧测试/旧脚本可能还传标准价、指导价。
        # 新模型不再存储这两个值，建议零售价统一在 ProductCost.sale_price。
        kwargs.pop("standard_price", None)
        kwargs.pop("guide_price", None)
        super().__init__(**kwargs)

    sku_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("skus.id"))
    customer_level: Mapped[str | None] = mapped_column(String(8), nullable=True)  # 空 = 适用所有等级
    min_qty: Mapped[Decimal] = mapped_column(Numeric(16, 3), default=0)
    max_qty: Mapped[Decimal | None] = mapped_column(Numeric(16, 3), nullable=True)
    minimum_price: Mapped[Decimal | None] = mapped_column(Numeric(16, 4), nullable=True)
    target_margin: Mapped[Decimal | None] = mapped_column(Numeric(6, 4), nullable=True)
    currency: Mapped[str] = mapped_column(String(8), default="CNY")
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True)


class CustomerPriceRule(Base, IdMixin):
    """客户特殊价：一客一价，优先级高于通用价格规则。"""

    __tablename__ = "customer_price_rules"
    __table_args__ = (Index("ix_customer_price_rules_customer", "customer_id", "sku_id"),)

    customer_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("customers.id"))
    sku_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("skus.id"))
    min_qty: Mapped[Decimal] = mapped_column(Numeric(16, 3), default=0)
    max_qty: Mapped[Decimal | None] = mapped_column(Numeric(16, 3), nullable=True)
    agreed_price: Mapped[Decimal] = mapped_column(Numeric(16, 4))
    minimum_price: Mapped[Decimal | None] = mapped_column(Numeric(16, 4), nullable=True)
    currency: Mapped[str] = mapped_column(String(8), default="CNY")
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    # A14：active=当前售价（参与匹配）；historical=历史资料（不参与匹配与冲突检查）
    status: Mapped[str] = mapped_column(String(16), default="active")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True)


class PricePermission(Base, IdMixin):
    """价格权限：按角色控制最低利润率与最大折扣。

    这是「价格权限与业务权限分离」的落点（05-TECH §23）。
    """

    __tablename__ = "price_permissions"
    __table_args__ = (Index("ix_price_permissions_role", "role_id"),)

    role_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("roles.id"))
    minimum_margin: Mapped[Decimal] = mapped_column(Numeric(6, 4), default=Decimal("0.15"))
    discount_limit: Mapped[Decimal | None] = mapped_column(Numeric(6, 4), nullable=True)
    can_approve: Mapped[bool] = mapped_column(default=False)
    status: Mapped[str] = mapped_column(String(16), default="active")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True)


class LogisticsRate(Base, IdMixin):
    """国内运费费率表。

    文档要求「物流试算」，但接哪家物流商 API 属于待确认事项（澄清清单 3-11），
    所以先落一张本地费率表：按公斤单价 / 体积单价 + 最低收费，能算、能改、能替换成 API。

    体积单价与时效区间是为 PRD §14「计费重 / 预计时效 / 方案列表」补的：
    只按重量算，抛货（体积大重量轻）会被严重低估。
    """

    __tablename__ = "logistics_rates"

    provider: Mapped[str] = mapped_column(String(64))
    destination_region: Mapped[str | None] = mapped_column(String(64), nullable=True)
    origin_region: Mapped[str | None] = mapped_column(String(64), nullable=True)
    shipping_method: Mapped[str] = mapped_column(String(32), default="陆运")
    weight_rule: Mapped[str | None] = mapped_column(String(24), nullable=True)
    volumetric_divisor: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    unit_price_per_kg: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=1)
    # 按体积计费时的单价（元/立方米）；为空表示这家不按体积计费
    unit_price_per_volume: Mapped[Decimal | None] = mapped_column(Numeric(10, 4), nullable=True)
    min_charge: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=0)
    eta_days: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    eta_days_max: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active")
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True)


class LogisticsQuote(Base, IdMixin):
    """物流试算结果留痕（02-ER §10 logistics_quotes）。

    为什么要落库而不是纯计算：报价一旦发给客户，事后要能回答
    「当时这个运费是按哪家、什么费率、多重体积算出来的」。
    """

    __tablename__ = "logistics_quotes"
    __table_args__ = (
        Index("ix_logistics_quotes_customer", "customer_id"),
        Index("ix_logistics_quotes_opportunity", "opportunity_id"),
    )

    customer_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("customers.id"), nullable=True
    )
    opportunity_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sku_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("skus.id"), nullable=True)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(16, 3), nullable=True)
    origin: Mapped[str | None] = mapped_column(String(64), nullable=True)
    destination: Mapped[str | None] = mapped_column(String(64), nullable=True)
    shipping_method: Mapped[str] = mapped_column(String(32), default="陆运")
    # 计费重：取「实际重量」与「体积重」的较大者（PRD §14 要求输出）
    chargeable_weight: Mapped[Decimal] = mapped_column(Numeric(16, 4), default=0)
    actual_weight: Mapped[Decimal] = mapped_column(Numeric(16, 4), default=0)
    volume: Mapped[Decimal] = mapped_column(Numeric(16, 4), default=0)
    currency: Mapped[str] = mapped_column(String(8), default="CNY")
    amount: Mapped[Decimal] = mapped_column(Numeric(16, 2), default=0)
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(16, 4), nullable=True)
    eta_days: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    raw_data: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


class ExchangeRate(Base, IdMixin):
    """汇率。

    内贸场景用不到它，也不会看到它；只有外贸报价才需要。
    一条记录 = 一个币种对本币的汇率 + 来源 + 生效时间。
    报价版本会把当时用的汇率快照下来，事后汇率怎么变都不影响历史报价。
    """

    __tablename__ = "exchange_rates"
    __table_args__ = (Index("ix_exchange_rates_pair", "base_currency", "quote_currency"),)

    base_currency: Mapped[str] = mapped_column(String(8), default="CNY")
    quote_currency: Mapped[str] = mapped_column(String(8), default="USD")
    rate: Mapped[Decimal] = mapped_column(Numeric(16, 6))
    source: Mapped[str | None] = mapped_column(String(64), nullable=True)
    effective_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    remark: Mapped[str | None] = mapped_column(String(255), nullable=True)
