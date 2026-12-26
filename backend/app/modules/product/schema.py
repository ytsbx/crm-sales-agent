"""产品与 SKU 的入参结构。"""

from decimal import Decimal
from typing import Annotated, Literal

from pydantic.fields import FieldInfo

from app.modules.product.field_rules import NUMERIC_RULES
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from app.core.patch_schema import CreateModel, PatchModel



MaterialAttributeKey = Literal['pvc_thickness', 'fabric_gsm', 'hollow_board_thickness', 'hollow_board_gsm']
MaterialAttributes = dict[MaterialAttributeKey, Annotated[float, Field(gt=0, le=999999, allow_inf_nan=False)]]


class PackingCopy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int = Field(strict=True, gt=0)
    version: str = Field(min_length=1, max_length=64)


class ProductCreate(CreateModel):
    request_key: str | None = Field(default=None, max_length=128)
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    knowledge: str | None = None
    product_category_code: str = Field(min_length=1, max_length=64, pattern=r"^\S+$")
    style_category_code: str | None = Field(default=None, max_length=64)
    #: 归属部门（产品信息卡）；空 = 未指定。
    department_id: int | None = None


class ProductUpdate(PatchModel):
    model_config = ConfigDict(extra="ignore")

    expected_fields: dict[str, str | None] | None = None

    name: str | None = None
    description: str | None = None
    knowledge: str | None = None
    # 一档回写（2026-12-09）：简称/备注/图片改了就回写聚水潭（仅已匹配身份的 SKU）
    short_name: str | None = Field(default=None, max_length=200)
    remark: str | None = None
    source_image_url: str | None = None
    status: Literal["active", "disabled"] | None = None
    product_category_code: str | None = Field(default=None, max_length=64)
    style_category_code: str | None = Field(default=None, max_length=64)
    department_id: int | None = None


def _num_field(name: str) -> FieldInfo:
    """按 `field_rules` 生成 Decimal 字段的 Field（约束只定义一处）。"""
    rule = NUMERIC_RULES[name]
    return Field(default=None, ge=rule.minimum, max_digits=rule.max_digits,
                 decimal_places=rule.decimal_places)


def _int_field(name: str) -> FieldInfo:
    """同上，整数物理量（装箱数 / 起订量）。"""
    rule = NUMERIC_RULES[name]
    return Field(default=None, ge=rule.minimum, le=10 ** rule.max_digits - 1)

def _normalize_sku_unit(value: str | None) -> str:
    """单位默认「个」；空值不再拦截，统一归一到「个」。

    报价正式发送仍会读取这个字段作为 `unit_snapshot`，所以不能存空串；
    但录入端不需要再强制用户填写。
    """
    return (value or "").strip() or "个"


def _reject_product_cost(values):
    if isinstance(values, dict) and "carton_extra_labor_cost" in values:
        raise ValueError("装箱额外人工成本请到价格中心维护")
    return values


class SkuCreate(CreateModel):
    request_key: str | None = Field(default=None, max_length=128)
    sku_code: str | None = Field(default=None, max_length=64)
    name: str | None = None
    specification: str | None = None
    source_image_url: str | None = None
    color: str | None = None
    material: str | None = None
    # 这几个是**物理量**，负数没有意义，而且会一路算进运费
    # （第十批 10.6：试算侧挡住了手填的负数，但如果 SKU 上存着负重量，照样算出负结果）。
    #
    # ⚠️ 约束**从 `field_rules.NUMERIC_RULES` 生成**（第九批问题 ④）：主数据核定那条路
    # 也用同一份，两边不会再漂移。想改范围只改 `field_rules.py` 一处。
    length: Decimal | None = _num_field("length")
    width: Decimal | None = _num_field("width")
    height: Decimal | None = _num_field("height")
    weight: Decimal | None = _num_field("weight")
    carton_qty: int | None = _int_field("carton_qty")
    carton_volume: Decimal | None = _num_field("carton_volume")
    bulk_length: Decimal | None = _num_field("bulk_length")
    bulk_width: Decimal | None = _num_field("bulk_width")
    bulk_height: Decimal | None = _num_field("bulk_height")
    bulk_gross_weight: Decimal | None = _num_field("bulk_gross_weight")
    express_length: Decimal | None = _num_field("express_length")
    express_width: Decimal | None = _num_field("express_width")
    express_height: Decimal | None = _num_field("express_height")
    express_gross_weight: Decimal | None = _num_field("express_gross_weight")
    unit_package_volume: Decimal | None = _num_field("unit_package_volume")
    carton_length: Decimal | None = _num_field("carton_length")
    carton_width: Decimal | None = _num_field("carton_width")
    carton_height: Decimal | None = _num_field("carton_height")
    carton_weight: Decimal | None = _num_field("carton_weight")
    outer_carton_code: str | None = Field(default=None, max_length=64)
    moq: int | None = _int_field("moq")
    package_type: str | None = None
    # ==== 产品信息卡 · 销售版（2026-12-12）====
    #: 标配清单：名称 + 外径/长度，不写克重。
    unit_gross_weight: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=3)
    unit_net_weight: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=3)
    material_attributes: MaterialAttributes | None = None
    standard_package: str | None = Field(default=None, max_length=500)
    #: 交期（自然日）。
    lead_time_days: int | None = Field(default=None, ge=0, le=3650)
    #: 单件成本（内部）。只有价格管理权限的人能读写，见 router 的权限校验。
    unit_cost: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=4)
    selling_point_1: str | None = Field(default=None, max_length=200)
    selling_point_2: str | None = Field(default=None, max_length=200)
    selling_point_3: str | None = Field(default=None, max_length=200)
    usage_scenario: str | None = Field(default=None, max_length=200)
    competitor_diff: str | None = None
    reviewer: str | None = Field(default=None, max_length=64)
    unit: str | None = "个"

    _validate_unit = field_validator("unit")(_normalize_sku_unit)
    _reject_cost = model_validator(mode="before")(_reject_product_cost)


class SkuUpdate(PatchModel):
    model_config = ConfigDict(extra="ignore")

    expected_fields: dict[str, str | None] | None = None

    sku_code: str | None = None
    name: str | None = None
    specification: str | None = None
    source_image_url: str | None = None
    color: str | None = None
    material: str | None = None
    # 同 SkuCreate：物理量不许为负（要清空请传 null，不要传 0/负数）
    length: Decimal | None = _num_field("length")
    width: Decimal | None = _num_field("width")
    height: Decimal | None = _num_field("height")
    weight: Decimal | None = _num_field("weight")
    carton_qty: int | None = _int_field("carton_qty")
    carton_volume: Decimal | None = _num_field("carton_volume")
    bulk_length: Decimal | None = _num_field("bulk_length")
    bulk_width: Decimal | None = _num_field("bulk_width")
    bulk_height: Decimal | None = _num_field("bulk_height")
    bulk_gross_weight: Decimal | None = _num_field("bulk_gross_weight")
    express_length: Decimal | None = _num_field("express_length")
    express_width: Decimal | None = _num_field("express_width")
    express_height: Decimal | None = _num_field("express_height")
    express_gross_weight: Decimal | None = _num_field("express_gross_weight")
    unit_package_volume: Decimal | None = _num_field("unit_package_volume")
    carton_length: Decimal | None = _num_field("carton_length")
    carton_width: Decimal | None = _num_field("carton_width")
    carton_height: Decimal | None = _num_field("carton_height")
    carton_weight: Decimal | None = _num_field("carton_weight")
    outer_carton_code: str | None = Field(default=None, max_length=64)
    moq: int | None = _int_field("moq")
    package_type: str | None = None
    # ==== 产品信息卡 · 销售版（2026-12-12）====
    #: 标配清单：名称 + 外径/长度，不写克重。
    unit_gross_weight: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=3)
    unit_net_weight: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=3)
    material_attributes: MaterialAttributes | None = None
    standard_package: str | None = Field(default=None, max_length=500)
    #: 交期（自然日）。
    lead_time_days: int | None = Field(default=None, ge=0, le=3650)
    #: 单件成本（内部）。只有价格管理权限的人能读写，见 router 的权限校验。
    unit_cost: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=4)
    selling_point_1: str | None = Field(default=None, max_length=200)
    selling_point_2: str | None = Field(default=None, max_length=200)
    selling_point_3: str | None = Field(default=None, max_length=200)
    usage_scenario: str | None = Field(default=None, max_length=200)
    competitor_diff: str | None = None
    reviewer: str | None = Field(default=None, max_length=64)
    unit: str | None = None

    _validate_unit = field_validator("unit")(_normalize_sku_unit)
    _reject_cost = model_validator(mode="before")(_reject_product_cost)

    status: Literal["active", "disabled"] | None = None


class PackingChanges(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bulk_length: Decimal | None = _num_field("bulk_length")
    bulk_width: Decimal | None = _num_field("bulk_width")
    bulk_height: Decimal | None = _num_field("bulk_height")
    carton_length: Decimal | None = _num_field("carton_length")
    carton_width: Decimal | None = _num_field("carton_width")
    carton_height: Decimal | None = _num_field("carton_height")
    carton_qty: int | None = _int_field("carton_qty")


class PackingBatch(BaseModel):
    """省略确认信息只预览。确认时空列表表示仅当前商品。"""
    model_config = ConfigDict(extra="forbid")
    changes: PackingChanges
    expected_fields: dict[str, str | None]
    baseline: str | None = Field(default=None, min_length=64, max_length=64)
    targets: list[PackingCopy] | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def validate_scope(self):
        if not self.expected_fields or set(self.expected_fields) != self.changes.model_fields_set:
            raise ValueError("请重新打开包装编辑窗口并核对原值")
        if (self.targets is None) != (self.baseline is None):
            raise ValueError("请重新核对本次修改范围")
        return self


class SkuStandaloneCreate(SkuCreate):
    """扁平路径新增 SKU（03-API §15 `POST /skus`）。

    嵌套路径（`/products/{id}/skus`）的产品 id 在 URL 上，扁平路径没有，
    所以这里必填。
    """

    product_id: int


# ---------------------------------------------------------------- §8.14 主数据权威


class SkuIngestRequest(BaseModel):
    """接收一条**外部来源**的 SKU 数据（简道云 / 聚水潭 / 企业桥接）。

    真实取数还没接通（交接说明 §0.3 第 5 条），所以这个入口由**桥接方**喂数据；
    它只登记"来源值 + 差异"，**不会**改写本地 SKU。
    """

    system_type: str = Field(min_length=1, max_length=32)
    external_code: str = Field(min_length=1, max_length=64)
    external_name: str | None = Field(default=None, max_length=200)
    shop_id: str | None = Field(default=None, max_length=64)
    source_updated_at: str | None = None
    #: 只接受 `master.MASTER_FIELDS` 里的字段名；其余字段名一律 422（不静默丢弃）。
    fields: dict[str, object] = Field(default_factory=dict)


class SkuRenameRequest(BaseModel):
    """来源改码。老身份行保留成历史，老编码仍能反查到同一个 SKU。"""

    new_external_code: str = Field(min_length=1, max_length=64)


class SkuStopRequest(BaseModel):
    note: str | None = Field(default=None, max_length=500)


class SkuAuthorityRequest(BaseModel):
    """登记某个字段的权威归属。`authority` 留空 = 撤回归属（未拍板）。"""

    sku_id: int
    field_name: str = Field(min_length=1, max_length=64)
    authority: str | None = Field(default=None, max_length=32)


class SkuLocalConfirmRequest(BaseModel):
    """**本地直接确认**主数据（不依赖差异记录）。

    为什么要有它：本地自建的 SKU 既没有确认记录、也没有差异记录，
    于是正式报价永久被拦（审查 2026-10-10 实测的 P1 流程阻断）。

    `fields` 留空即默认名称/规格/单位（正式报价对客要印的那三个）。
    `note` 是留痕用的说明。
    """

    sku_id: int
    #: 留空 = QUOTE_DISPLAY_FIELDS（名称/规格/单位）
    fields: list[str] | None = Field(default=None, max_length=16)
    note: str | None = Field(default=None, max_length=500)


class SkuMasterDiffConfirmRequest(BaseModel):
    """核定一条 SKU 主数据差异。

    `resolution` 由后端按差异类型白名单校验：同名不同码只允许"保留本地/人工裁定"，
    改码与停用只允许各自的专用结论。
    """

    resolution: str = Field(min_length=1, max_length=32)
    note: str | None = Field(default=None, max_length=1000)


class CategoryTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int = Field(gt=0)
    product_category_code: str | None
    style_category_code: str | None


class CategoryBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    products: list[CategoryTarget] = Field(min_length=1, max_length=200)
    product_category_code: str | None = Field(None, min_length=1, max_length=64)
    style_category_code: str | None = Field(None, min_length=1, max_length=64)


class SkuDeletion(BaseModel):
    confirmed: Literal[True]
    codes: dict[Annotated[int, Field(gt=0)], Annotated[str, Field(min_length=1, max_length=64)]] = Field(min_length=1, max_length=500)


class SkuCodeChange(SkuDeletion):
    operation: Literal["clear"]
