"""产品与 SKU。

约定（对齐总设计文档 §11）：
- Product 是销售侧的产品资料，SKU 是可报价、可报价的最小单位；
- 完整 BOM 由 ERP/MES 维护，CRM 不重复建设，只存销售需要的规格与包装信息。

## 第八批 §8.14：SKU 权威字段的来源与确认

上面这些列是**当前值**，但它们回答不了验收要问的三件事：
这个值是从哪来的？什么时候变的？正式报价用的是哪一版确认过的主数据？

所以本节以下三张表把"值的来历"独立记下来（与当前值并存，不互相覆盖）：

    sku_identity_sources   这条 SKU 在各个外部系统/店铺里的身份（编码 + 名称）
    sku_field_authorities  每个关键字段的来源、外部身份、更新时间、确认版本
    sku_master_versions    人工确认过的版本快照（正式报价回溯用）

**刻意不做的事**：任何外部来源都**不自动写回** `Sku` 的列。来源未核实时
一律显示"待核实"，权威归属为空表示"还没拍板"（不默认任一系统为主）；
外部数据与本地值不一致时进差异队列，由带权限、带审计的确认动作决定谁生效。
"""

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base, IdMixin, JSONType, TimestampMixin


class Product(Base, IdMixin, TimestampMixin):
    __tablename__ = "products"
    __table_args__ = (Index("ix_products_name", "name"),)

    name: Mapped[str] = mapped_column(String(200))
    # 一档回写字段（2026-12-09 主人拍板）：简称/备注本地原先没有列，
    # 补两列才能"在产品中心改、回写聚水潭"。只作展示与回写，不参与同步覆盖判定。
    short_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    jst_style_code: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    # 聚水潭父级款名只作为“改名检测基线”：本地 name 是业务名称，同步不得覆盖。
    # 没有它就无法区分“聚水潭刚改名”和“本地一直叫另一个名字”。
    jst_style_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # 数据字典 code：产品大类 / 款式分类。显示名走 dictionary_items，
    # 这里存 code 是为了字典改名后历史产品不用批量改值。
    product_category_code: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    style_category_code: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    source_image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 字段级“人工维护”标记：{字段名: {by, at}}。聚水潭同步遇到这些字段只挂待确认，
    #: 不直接覆盖；管理员在待确认里选“采用聚水潭”后删除对应键。
    manual_fields: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    knowledge: Mapped[str | None] = mapped_column(Text, nullable=True)  # 产品知识，供 Agent 检索
    #: 归属部门（产品信息卡「归属部门」列）。空 = 还没指定，列表按「未指定」展示。
    #: 不用部门名称字符串：部门改名后历史产品不用批量改值。
    department_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("departments.id"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), default="active")
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def jst_style_image_url(self) -> str | None:
        # 历史 source_image_url 可能是 SKU 图片，款式主图单独记录来源。
        return (self.manual_fields or {}).get("jst_style_image_url")

    @jst_style_image_url.setter
    def jst_style_image_url(self, url: str | None) -> None:
        metadata = dict(self.manual_fields or {})
        if url is None:
            metadata.pop("jst_style_image_url", None)
        else:
            metadata["jst_style_image_url"] = url
        self.manual_fields = metadata


class Sku(Base, IdMixin, TimestampMixin):
    __tablename__ = "skus"
    __table_args__ = (
        Index("ix_skus_product", "product_id"),
        Index("ix_skus_code", "sku_code", unique=True),
    )

    product_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("products.id"))
    sku_code: Mapped[str] = mapped_column(String(64))
    jst_id: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    jst_enabled: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    jst_bundle_code: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    source_image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 字段级“人工维护”标记；聚水潭同步只跳过被标记的字段，其余字段照常覆盖。
    manual_fields: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    specification: Mapped[str | None] = mapped_column(String(200), nullable=True)
    jst_remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    color: Mapped[str | None] = mapped_column(String(64), nullable=True)
    material: Mapped[str | None] = mapped_column(String(64), nullable=True)
    length: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    width: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    height: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    weight: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    carton_qty: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    carton_volume: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    bulk_length: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    bulk_width: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    bulk_height: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    bulk_gross_weight: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    express_length: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    express_width: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    express_height: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    express_gross_weight: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    unit_package_volume: Mapped[Decimal | None] = mapped_column(Numeric(12, 4), nullable=True)
    carton_length: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    carton_width: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    carton_height: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    carton_weight: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    carton_extra_labor_cost: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    outer_carton_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    moq: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    package_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    unit: Mapped[str | None] = mapped_column(String(16), default="件")
    # ==== 产品信息卡 · 销售版（2026-12-12）====
    # 这一组是「产品身份卡」模板里业务员要填的销售资料，聚水潭没有来源，
    # 只由人在 CRM 里维护；不参与聚水潭同步覆盖判定。
    #: 标配清单：名称 + 外径/长度，不写克重。
    unit_gross_weight: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    unit_net_weight: Mapped[Decimal | None] = mapped_column(Numeric(12, 3), nullable=True)
    material_attributes: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    standard_package: Mapped[str | None] = mapped_column(String(500), nullable=True)
    #: 交期（自然日，下单到出货）。
    lead_time_days: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: 单件成本（内部口径）。只对有价格管理权限的人返回，业务员看不到。
    unit_cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 4), nullable=True)
    #: 三条卖点，一条一个决策理由，不堆形容词。
    selling_point_1: Mapped[str | None] = mapped_column(String(200), nullable=True)
    selling_point_2: Mapped[str | None] = mapped_column(String(200), nullable=True)
    selling_point_3: Mapped[str | None] = mapped_column(String(200), nullable=True)
    #: 适用场景：客户在什么场合用。
    usage_scenario: Mapped[str | None] = mapped_column(String(200), nullable=True)
    #: 对标竞品/差异点：比谁好、好在哪。
    competitor_diff: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 审核人：谁核对过这一行资料。
    reviewer: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="active")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def crm_code(self) -> str | None:
        # sku_code stays the unique source key for inventory, price sync and history.
        return (self.manual_fields or {}).get("crm_code", self.sku_code)

    @classmethod
    def available_for_sale(cls):
        return cls.in_catalog() & (cls.status == "active") & (
            cls.jst_enabled.is_(None) | (cls.jst_enabled == 1)
        )

    @classmethod
    def in_catalog(cls):
        """Keep missing identities for references and later sync, outside live catalogues."""
        return cls.deleted_at.is_(None) & (cls.status != "jst_missing")


# ==================================================================== §8.14


class SkuIdentitySource(Base, IdMixin, TimestampMixin):
    """SKU 在某个外部系统/店铺里的**身份**（编码 + 名称）。

    为什么身份要单独一张表、而不是给 `skus` 加一列 `external_code`：
    §8.14 的验收明确要求"三系统同名不同码不自动合并"、"改码不破坏历史报价"。
    加一列外部编码意味着**一个 SKU 只能记住一个外部身份**，遇到"简道云叫 A、
    聚水潭叫 B"就必须改写这一列 —— 改完历史就对不上了。这里每个
    (系统, 店铺, 外部编码) 一行，可以同时挂到同一个 `sku_id` 上。

    改码怎么处理：**老行不删**，标成 `renamed` 并记 `superseded_by_code` 指向新码。
    这样"用老编码来查"仍然能找到同一个 SKU，历史报价/历史单据的编码快照不会失效。

    `sku_id` 允许为空 = 还没匹配到本地 SKU（待确认）。这时外部字段值先存在
    `source_payload` 里，等本地 SKU 补齐后重放（replay）即可落成字段权威行。
    """

    __tablename__ = "sku_identity_sources"
    __table_args__ = (
        UniqueConstraint(
            "system_type", "shop_id", "external_code", name="uq_sku_identity_sources_code"
        ),
        Index("ix_sku_identity_sources_sku", "sku_id"),
        Index("ix_sku_identity_sources_name", "system_type", "external_name"),
    )

    #: 空 = 待匹配（本地还没有对应 SKU）。有外键是为了"删了 SKU 不留悬空身份"，
    #: 生产库的约束与历史数据清洗要点见交接回报。
    sku_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("skus.id"), nullable=True
    )
    system_type: Mapped[str] = mapped_column(String(32))
    shop_id: Mapped[str] = mapped_column(String(64), default="*")
    external_code: Mapped[str] = mapped_column(String(64))
    external_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    #: pending / matched / renamed / stopped / conflict
    match_status: Mapped[str] = mapped_column(String(16), default="pending")
    #: 凭什么匹配上的：external_code=编码同名 / name_unique=名称唯一命中 / manual=人工指定
    match_basis: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: 改码后的新编码。老行保留并指向它，所以按老码也能反查到同一个 SKU。
    superseded_by_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 还没匹配上时，来源给的字段值先存这里（可重放）。
    source_payload: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    source_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class SkuFieldAuthority(Base, IdMixin, TimestampMixin):
    """SKU 某个关键字段的**来源、更新时间、外部身份与人工确认版本**（§8.14 核心）。

    一个 (SKU, 字段) 一行。三组信息刻意分开保存：

      · `source_*`      —— 当前来源是谁、来源里这条 SKU 叫什么、那边什么时候改的、
        这个来源**核没核实过**。没核实就是"待核实"，不给它任何可信度。
      · `authority`     —— 这个字段**归谁说了算**。空 = 还没拍板。§8.14 明确
        "不默认任一系统为主"，所以这里绝不给默认值；只有人显式登记才会填，
        并记 `authority_set_by/at`。
      · `confirmed_*`   —— 人工确认过的值与版本号。正式报价要用的就是它
        （见 `sku_master_versions`），而不是 `skus` 表上的当前值 —— 当前值
        可能刚被本地编辑改过、还没经过确认。

    `status` 的取值：unverified（待核实）/ pending_confirmation（有待确认差异）/
    confirmed（已确认）/ conflict（来源之间冲突，需人工裁定）。
    """

    __tablename__ = "sku_field_authorities"
    __table_args__ = (
        UniqueConstraint("sku_id", "field_name", name="uq_sku_field_authorities_field"),
        Index("ix_sku_field_authorities_status", "status"),
    )

    sku_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("skus.id"))
    field_name: Mapped[str] = mapped_column(String(64))
    source_system: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: 来源是否已核实。默认 False —— 这一轮拿不到任何真实来源资料，
    #: 所以对外一律显示"待核实"，而不是"来自简道云（可信）"。
    source_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    #: 该来源里这条 SKU 的身份（编码）。同一 SKU 在不同系统里编码可以不同。
    external_identity: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    source_value: Mapped[Any | None] = mapped_column(JSONType, nullable=True)
    #: 字段权威归属（CRM / JUSHUITAN / JIANDAOYUN / MANUAL）。空 = 未拍板。
    authority: Mapped[str | None] = mapped_column(String(32), nullable=True)
    authority_set_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    authority_set_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: 人工确认的版本号（0 = 从没确认过）。与 `sku_master_versions.version_no` 对应。
    confirmed_version: Mapped[int] = mapped_column(BigInteger, default=0)
    confirmed_value: Mapped[Any | None] = mapped_column(JSONType, nullable=True)
    confirmed_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), default="unverified")


class SkuMasterVersion(Base, IdMixin, TimestampMixin):
    """人工确认过的一版 SKU 主数据**快照**（§8.14 验收："正式报价能回溯用哪一版"）。

    为什么快照而不是只留版本号：报价一旦发出，事后有人改了 SKU 资料，
    就必须能回答"当时用的是哪一版、谁确认的、依据哪条差异"。只留一个自增号
    回答不了 —— 数字不会告诉你当时的值。
    """

    __tablename__ = "sku_master_versions"
    __table_args__ = (
        UniqueConstraint("sku_id", "version_no", name="uq_sku_master_versions_no"),
    )

    sku_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("skus.id"))
    version_no: Mapped[int] = mapped_column(BigInteger)
    #: 这一版确认后的完整字段值（只含字段权威表里有确认值的字段）。
    values: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    #: 每个字段的来源与确认版本（"这版里 unit 来自哪、v几确认的"）。
    source_summary: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    confirmed_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: 由哪条差异确认产生的（可点回差异与原始证据）。
    diff_key: Mapped[str | None] = mapped_column(String(200), nullable=True)


class SkuBundleComponent(Base, IdMixin):
    """聚水潭销售套装组成，只保存来源编码和数量，不在CRM复制生产BOM。"""
    __tablename__ = "sku_bundle_components"
    __table_args__ = (Index("uq_sku_bundle_component", "bundle_sku_id", "component_code", unique=True),
                      Index("ix_bundle_component_code", "component_code", "bundle_sku_id"))

    bundle_sku_id: Mapped[int] = mapped_column(ForeignKey("skus.id"))
    component_code: Mapped[str] = mapped_column(String(64))
    quantity: Mapped[Decimal] = mapped_column(Numeric(12, 3))


class SkuWarehouseStock(Base, IdMixin):
    __tablename__ = "sku_warehouse_stocks"
    __table_args__ = (UniqueConstraint("sku_id", "warehouse_code", name="uq_sku_warehouse_stock"),)
    sku_id: Mapped[int] = mapped_column(ForeignKey("skus.id"))
    warehouse_code: Mapped[str] = mapped_column(String(32))
    qty: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    order_lock: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    pick_lock: Mapped[Decimal | None] = mapped_column(Numeric(18, 3), nullable=True)
    source_modified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ProductNameChange(Base, IdMixin, TimestampMixin):
    """聚水潭资料待确认：只登记字段差异，管理员拍板后才改本地值。

    为什么单独一张表，而不直接复用 SKU 主数据差异：
    聚水潭会改产品图、产品名、SKU 图、SKU 名、编码、启停、重量等字段，
    但“产品资料”这一层没有 SKU 字段权威表；而且这里的处理只需要二选一
    （采用来源 / 保留本地），比通用字段差异轻。
    """
    __tablename__ = "product_name_changes"
    __table_args__ = (
        # 同一个对象的同一个字段同一时间只允许一条待确认；否则同步每跑一次就多一条。
        Index(
            "uq_product_name_change_pending",
            "entity_type", "entity_id", "field_name",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
        Index("ix_product_name_change_product", "product_id", "status"),
    )

    entity_type: Mapped[str] = mapped_column(String(16))  # product / sku
    entity_id: Mapped[int] = mapped_column(BigInteger)
    product_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("products.id"), nullable=False)
    #: 字段名（name / weight / source_image_url / sku_code / jst_enabled …）。
    #: 名称待确认是它的第一个场景，所以表名保留历史名字，行为已扩展为“资料待确认”。
    field_name: Mapped[str] = mapped_column(String(64), default="name")
    local_name: Mapped[str] = mapped_column(String(200))
    external_name: Mapped[str] = mapped_column(String(200))
    #: 结构化值；名称字段同时保留 local_name/external_name 兼容旧前端与旧数据。
    local_value: Mapped[Any | None] = mapped_column(JSONType, nullable=True)
    external_value: Mapped[Any | None] = mapped_column(JSONType, nullable=True)
    source: Mapped[str] = mapped_column(String(16), default="JST")
    status: Mapped[str] = mapped_column(String(16), default="pending")
    # 已发过通知的时间；外部名称再次变化时清空，允许重新提醒。
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    resolution: Mapped[str | None] = mapped_column(String(32), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)


class JstWritebackJob(Base, IdMixin, TimestampMixin):
    """商品资料回写聚水潭的出箱（2026-12-09 主人拍板一档）。

    只存"人改过、且该 SKU 已匹配聚水潭身份"的字段差量；一行 = 一个 SKU 的一次
    上传意图。payload 里只有改过的字段（官方规则：不传不动、传空清空），
    所以重发不会把没改的字段冲掉。

    防回环：入箱只发生在人工 PATCH 入口；聚水潭→CRM 的同步路径不入箱。
    回写成功后同步再拉回同值，本地无变化 → 不会再入箱。
    """

    __tablename__ = "jst_writeback_jobs"
    __table_args__ = (Index("ix_jst_writeback_jobs_status", "status"),)

    product_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("products.id"))
    sku_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("skus.id"))
    #: 聚水潭身份：sku_id + i_id 缺任一都不入箱（否则官方会当新建商品）。
    jst_sku_id: Mapped[str] = mapped_column(String(64))
    jst_i_id: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSONType)
    #: pending / success / failed（ attempts 用完即 failed，人工重试才复活）
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(BigInteger, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SkuInterest(Base):
    """Product-center visits. No keywords or customer data."""
    __tablename__ = "sku_interests"
    __table_args__ = (Index("ix_sku_interests_seen", "seen_at"),)

    sku_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("skus.id"), primary_key=True)
    employee_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
