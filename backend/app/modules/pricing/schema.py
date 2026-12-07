from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from app.core.patch_schema import PatchModel



class SkuPackingCostUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    carton_extra_labor_cost: Decimal | None = Field(..., ge=0, max_digits=12, decimal_places=2)
    expected_cost: Decimal | None = Field(..., ge=0, max_digits=12, decimal_places=2)


class CostCreate(BaseModel):
    """新增价格版本（管理员兜底入口；日常由聚水潭同步写入）。

    业务端只维护一个出厂价。建议零售价来自聚水潭，手工建价时允许一起填，
    但页面不再让业务拆采购 / 生产 / 包装 / 加工四项。
    """

    model_config = ConfigDict(extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def _accept_legacy_cost_fields(cls, values):
        """兼容旧客户端的四项成本入参（2026-12-07 字段收口过渡）。

        前端已经只发出厂价，但历史脚本/第三方仍可能按
        `purchase_cost + production_cost + package_cost + processing_cost`
        提交。四项都没给时才不干预；只要给了任意一项，就在入口合成
        `factory_cost`，避免旧调用方把成本悄悄写成 NULL。
        同时把旧的 `standard_price` 映射到建议零售价 `sale_price`。
        """
        if not isinstance(values, dict):
            return values
        out = dict(values)
        if out.get("factory_cost") is None:
            parts = [
                out.get("purchase_cost"),
                out.get("production_cost"),
                out.get("package_cost"),
                out.get("processing_cost"),
            ]
            if any(part is not None for part in parts):
                out["factory_cost"] = sum(
                    (Decimal(str(part)) if part is not None else Decimal(0) for part in parts),
                    Decimal(0),
                )
        if out.get("sale_price") is None and out.get("standard_price") is not None:
            out["sale_price"] = out["standard_price"]
        return out

    factory_cost: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=4)
    sale_price: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=4)
    effective_from: date
    effective_to: date | None = None
    remark: str | None = Field(default=None, max_length=255)


class CostUpdate(PatchModel):
    """改一条成本版本。

    ⚠️ 继承 `PatchModel`（第十一批 11.9 复审）：它原来直接继承 `BaseModel`，
    整类都不受"不许清空 / 长度上限"保护 —— 复审实测 `effective_from` 传 `null`
    直接 500（`product_costs` 那一列非空）。判据现在按列定义自动读。
    """

    model_config = ConfigDict(extra="ignore")

    factory_cost: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=4)
    sale_price: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=4)
    effective_from: date | None = None
    effective_to: date | None = None
    remark: str | None = Field(default=None, max_length=255)


class ExchangeRateCreate(BaseModel):
    """维护汇率（03-API §16）。

    外贸报价必须先有汇率：`resolve_exchange_rate` 找不到就报错，
    不静默按 1:1 处理（否则外币报价会悄悄算错一个数量级）。
    此前汇率表只有模型没有接口，只能改库 —— 这条链路是断的。
    """

    model_config = ConfigDict(extra="ignore")

    base_currency: str = "CNY"
    quote_currency: str
    rate: Decimal = Field(gt=0, max_digits=16, decimal_places=6)
    source: str | None = None
    effective_at: datetime | None = None


class PriceRuleCreate(BaseModel):
    sku_id: int
    #: 与库列 `varchar(8)` 对齐（审查 R07 同类）：从前没有长度约束，
    #: 超长会一路走到数据库撞 `value too long`，用户看到 500 而不是提示。
    customer_level: str | None = Field(default=None, max_length=8)
    #: 数量区间按 `price_rules.min_qty/max_qty` 的列精度（`Numeric(16,3)`）约束
    #: （2026-10-09 审查 R04）：从前这两个字段**没有任何约束**，填 `1.2349` 会被
    #: 数据库**静默舍成 1.235** —— 用户以为上限是 1.2349，实际是 1.235；
    #: 更麻烦的是他自己也复现不出"为什么另一条规则说区间重叠"。
    #: 与报价明细（`QuoteItemInput`）同一把尺子，写法照抄，不另创一套。
    min_qty: Decimal = Field(default=Decimal(0), ge=0, max_digits=16, decimal_places=3)
    max_qty: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=3)
    minimum_price: Decimal | None = Field(
        default=None, ge=0, max_digits=16, decimal_places=4
    )
    target_margin: Decimal | None = Field(default=None, gt=0, le=1, max_digits=6, decimal_places=4)
    effective_from: date | None = None
    effective_to: date | None = None
    #: 与库列 `varchar(255)` 对齐（审查 R07）：从前**没有长度约束**，
    #: 超长会一路走到数据库撞 `value too long`，用户看到 500 而不是提示。
    remark: str | None = Field(default=None, max_length=255)


class PriceRuleUpdate(PatchModel):
    model_config = ConfigDict(extra="ignore")

    #: 与库列 `varchar(8)` 对齐（审查 R07 同类）：从前没有长度约束，
    #: 超长会一路走到数据库撞 `value too long`，用户看到 500 而不是提示。
    customer_level: str | None = Field(default=None, max_length=8)
    #: 数量区间按 `price_rules.min_qty/max_qty` 的列精度（`Numeric(16,3)`）约束
    #: （2026-10-09 审查 R04）：从前这两个字段**没有任何约束**，填 `1.2349` 会被
    #: 数据库**静默舍成 1.235** —— 用户以为上限是 1.2349，实际是 1.235；
    #: 更麻烦的是他自己也复现不出"为什么另一条规则说区间重叠"。
    #: 与报价明细（`QuoteItemInput`）同一把尺子，写法照抄，不另创一套。
    min_qty: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=3)
    max_qty: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=3)
    minimum_price: Decimal | None = Field(
        default=None, ge=0, max_digits=16, decimal_places=4
    )
    target_margin: Decimal | None = Field(default=None, gt=0, le=1, max_digits=6, decimal_places=4)
    status: str | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    #: 与库列 `varchar(255)` 对齐（审查 R07）：从前**没有长度约束**，
    #: 超长会一路走到数据库撞 `value too long`，用户看到 500 而不是提示。
    remark: str | None = Field(default=None, max_length=255)


class CustomerPriceCreate(BaseModel):
    customer_id: int
    sku_id: int
    #: 数量区间按 `price_rules.min_qty/max_qty` 的列精度（`Numeric(16,3)`）约束
    #: （2026-10-09 审查 R04）：从前这两个字段**没有任何约束**，填 `1.2349` 会被
    #: 数据库**静默舍成 1.235** —— 用户以为上限是 1.2349，实际是 1.235；
    #: 更麻烦的是他自己也复现不出"为什么另一条规则说区间重叠"。
    #: 与报价明细（`QuoteItemInput`）同一把尺子，写法照抄，不另创一套。
    min_qty: Decimal = Field(default=Decimal(0), ge=0, max_digits=16, decimal_places=3)
    max_qty: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=3)
    agreed_price: Decimal = Field(gt=0, max_digits=16, decimal_places=4)
    minimum_price: Decimal | None = Field(
        default=None, ge=0, max_digits=16, decimal_places=4
    )
    effective_from: date | None = None
    effective_to: date | None = None
    #: 与库列 `varchar(255)` 对齐（审查 R07）：从前**没有长度约束**，
    #: 超长会一路走到数据库撞 `value too long`，用户看到 500 而不是提示。
    remark: str | None = Field(default=None, max_length=255)


    @model_validator(mode="before")
    @classmethod
    def _require_agreed_price(cls, data):
        """约定价是**必填的价钱**：显式传 null 要拒绝，不能静默当"不改"（审查 2026-10-09）。

        从前更新端点用的是 `if changes.get("agreed_price") is not None:` ——
        "显式传 null"因此被当成"这个字段不改"，接口还返回 200「已保存」，
        而价格其实**一个字没动**。前端把空格转成 null 后提交，用户看到的就是
        "保存成功但价格没变"。前端的校验会一起加，但后端不能只靠前端。

        为什么不用 `Field(gt=0)` 顺带拦 null：那样报的是 Pydantic 的英文原生提示
        （"Input should be a valid number"），不如这里直接说清"不能为空"。
        `gt=0` 仍然保留，用来拦 0 与负数（约定价是"这个客户按多少钱买"，0 元不成立）。
        """
        if isinstance(data, dict) and "agreed_price" in data and data["agreed_price"] is None:
            raise ValueError("约定价不能为空。要改就给它一个正数；不打算改这个字段就别传它")
        return data

class CustomerPriceUpdate(BaseModel):
    """改客户特殊价（03-API §15 PATCH /customer-price-rules/{id}）。

    不允许改 `customer_id` / `sku_id`：那等于换一条规则，
    删除重建比原地改更清楚（历史审计也读得懂）。
    """

    model_config = ConfigDict(extra="ignore")

    #: 数量区间按 `price_rules.min_qty/max_qty` 的列精度（`Numeric(16,3)`）约束
    #: （2026-10-09 审查 R04）：从前这两个字段**没有任何约束**，填 `1.2349` 会被
    #: 数据库**静默舍成 1.235** —— 用户以为上限是 1.2349，实际是 1.235；
    #: 更麻烦的是他自己也复现不出"为什么另一条规则说区间重叠"。
    #: 与报价明细（`QuoteItemInput`）同一把尺子，写法照抄，不另创一套。
    min_qty: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=3)
    max_qty: Decimal | None = Field(default=None, ge=0, max_digits=16, decimal_places=3)
    agreed_price: Decimal | None = Field(default=None, gt=0, max_digits=16, decimal_places=4)
    minimum_price: Decimal | None = Field(
        default=None, ge=0, max_digits=16, decimal_places=4
    )
    effective_from: date | None = None
    effective_to: date | None = None
    #: 与库列 `varchar(255)` 对齐（审查 R07）：从前**没有长度约束**，
    #: 超长会一路走到数据库撞 `value too long`，用户看到 500 而不是提示。
    remark: str | None = Field(default=None, max_length=255)


    @model_validator(mode="before")
    @classmethod
    def _require_agreed_price(cls, data):
        """约定价是**必填的价钱**：显式传 null 要拒绝，不能静默当"不改"（审查 2026-10-09）。

        从前更新端点用的是 `if changes.get("agreed_price") is not None:` ——
        "显式传 null"因此被当成"这个字段不改"，接口还返回 200「已保存」，
        而价格其实**一个字没动**。前端把空格转成 null 后提交，用户看到的就是
        "保存成功但价格没变"。前端的校验会一起加，但后端不能只靠前端。

        为什么不用 `Field(gt=0)` 顺带拦 null：那样报的是 Pydantic 的英文原生提示
        （"Input should be a valid number"），不如这里直接说清"不能为空"。
        `gt=0` 仍然保留，用来拦 0 与负数（约定价是"这个客户按多少钱买"，0 元不成立）。
        """
        if isinstance(data, dict) and "agreed_price" in data and data["agreed_price"] is None:
            raise ValueError("约定价不能为空。要改就给它一个正数；不打算改这个字段就别传它")
        return data

class PricePermissionUpdate(BaseModel):
    minimum_margin: Decimal = Field(default=Decimal("0.15"), ge=0, le=1, max_digits=6, decimal_places=4)
    discount_limit: Decimal | None = Field(default=None, ge=0, le=1, max_digits=6, decimal_places=4)
    can_approve: bool = False
    remark: str | None = None


class PricePermissionCreate(PricePermissionUpdate):
    """新增价格权限（03-API §16 的 POST 写法）。

    比 Update 多一个 role_id —— 一个角色只有一条价格权限，
    所以"新增"遇到已存在的会被拒，让调用方改用 PUT。
    """

    role_id: int


class LogisticsRateCreate(BaseModel):
    provider: str
    origin_region: str | None = None
    destination_region: str | None = None
    shipping_method: str = "陆运"
    weight_rule: Literal["actual", "max_actual_volume"] | None = None
    volumetric_divisor: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    unit_price_per_kg: Decimal = Field(default=Decimal(1), ge=0, max_digits=10, decimal_places=4)
    """按重量计费的单价（元/kg）。"""
    unit_price_per_volume: Decimal | None = Field(
        default=None, ge=0, max_digits=10, decimal_places=4
    )
    """按体积计费的单价（元/m³）；为空表示这家不按体积计费。"""
    min_charge: Decimal = Field(default=Decimal(0), ge=0, max_digits=10, decimal_places=2)
    eta_days: int | None = Field(default=None, ge=0)
    eta_days_max: int | None = Field(default=None, ge=0)
    remark: str | None = None


class LogisticsRateUpdate(PatchModel):
    """运费费率的**部分更新**（价格中心「运费费率」的「改」）。

    为什么是"部分更新"而不是让调用方传整行：这一页最常见的就是"只改一个单价"或
    "把目的地收窄"，要求整行传全，改错的风险更大（把没打算动的字段一起写回去）。

    **哪些不许被清空**（`provider` / `shipping_method` / `unit_price_per_kg` /
    `min_charge` / `status`）由 `core/patch_schema` 按 `logistics_rates` 的**列定义**
    自动管 —— 那几列非空，显式传 `null` 从前会一路走到数据库才报 500。

    **哪些允许清空**：两个地区字段、`unit_price_per_volume`、两个时效、`remark`。
    尤其地区字段：**留空 = 不限**（匹配时视作通配），而写「全国」是一个**具体取值**——
    两者在核价匹配里行为不同，别混。
    """

    provider: str | None = None
    origin_region: str | None = None
    destination_region: str | None = None
    shipping_method: str | None = None
    weight_rule: Literal["actual", "max_actual_volume"] | None = None
    volumetric_divisor: Decimal | None = Field(default=None, gt=0, max_digits=10, decimal_places=2)
    unit_price_per_kg: Decimal | None = Field(
        default=None, ge=0, max_digits=10, decimal_places=4
    )
    unit_price_per_volume: Decimal | None = Field(
        default=None, ge=0, max_digits=10, decimal_places=4
    )
    min_charge: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    eta_days: int | None = Field(default=None, ge=0)
    eta_days_max: int | None = Field(default=None, ge=0)
    status: Literal["active", "inactive"] | None = None
    remark: str | None = None


class PricingRequest(BaseModel):
    sku_id: int
    # 数量必须为正：此前没有约束，quantity=0 会一路算出 0 元的"建议价"，
    # 界面上看起来像正常的核价结果，实际是无意义数据。
    quantity: Decimal = Field(default=Decimal(1), gt=0, max_digits=16, decimal_places=3)
    customer_id: int | None = None
    logistics_cost: Decimal | None = Field(
        default=None, ge=0, max_digits=16, decimal_places=4
    )
    target_margin: Decimal | None = Field(
        default=None, gt=0, le=1, max_digits=6, decimal_places=4
    )
    """利润要求（比率口径）。与 target_profit_amount 二选一，同时给时以比率优先。"""
    target_profit_amount: Decimal | None = Field(
        default=None, ge=0, max_digits=16, decimal_places=2
    )
    """利润要求（绝对金额口径，单件）：PRD §13「利润要求」允许按金额提要求。"""
    quoted_price: Decimal | None = Field(
        default=None, gt=0, max_digits=16, decimal_places=4
    )
    """quoted_price 有值时，接口会顺带判断这个报价是否需要审批。"""

    # PRD §13 核价输入：客户等级 / 国家 / 包装 / 物流方式 / 付款方式
    customer_level: str | None = None
    """显式指定客户等级；不给则按 customer.level 推。"""
    country: str | None = None
    """目的地国家/地区（内贸一般是省份或「全国」）。"""
    package_type: str | None = None
    """包装方式。"""
    shipping_method: str | None = None
    """物流方式（陆运/快递/空运…），用于筛运费费率。"""
    payment_terms: str | None = None
    """付款方式/账期，仅作记录与返回，不参与算价（资金成本口径待财务确认）。"""

    # 外贸口径（可选）：不填就是内贸，全人民币、无退税
    currency: str = "CNY"
    exchange_rate: Decimal | None = Field(
        default=None, gt=0, max_digits=16, decimal_places=6
    )
    tax_refund_rate: Decimal | None = None


class PricePermissionCheck(PricingRequest):
    """询价权限校验（03-API §18 POST /pricing/check-permission）。

    比 calculate 多一个硬要求：必须给出 `quoted_price` ——
    不问"这个价能不能报"，光核算价没意义。
    """

    # ⚠️ 约束必须与普通核价的 `quoted_price` **逐项一致**（第七批 P2-10）：
    # 原先是裸的 `Field(gt=0)`，少了 max_digits/decimal_places。
    # 实测：`{"quoted_price": "1e1000"}`（**字符串**形态）能过校验 ——
    # Pydantic 允许 Decimal 从字符串构造，`finite_number` 不拦 `Decimal('1E+1000')`，
    # 于是它一路算到 JSON 序列化才炸：`ValueError: Out of range float values are
    # not JSON compliant: inf` → **500**。加上位数限制后，入口直接 422。
    # （浮点形态 `1e1000` 本来就变成 inf、会被 finite_number 拦掉，
    #  漏的正是字符串这条。）
    quoted_price: Decimal = Field(gt=0, max_digits=16, decimal_places=4)


class PricingSimulation(BaseModel):
    """报价模拟（03-API §18 POST /pricing/simulate）。

    给定一个基准询价条件，再给一组候选报价，一次算出每个候选的利润、
    利润率、是否需要审批 —— 谈判前要能一眼看出"降到这个价还赚不赚、
    会不会触发审批"。

    `candidates`（候选成交价）与 `margins`（候选利润率）二选一，
    同时给时以 `candidates` 为准。
    """

    base: PricingRequest
    # `list[Decimal]` 上的字段级约束管不到**每个元素**（Pydantic v2 不支持
    # 逐项 max_digits），所以这里用校验器逐项过一遍 —— 与 `quoted_price`
    # 同一套限制（第七批 P2-10）。实测漏法：`{"candidates": ["1e1000"]}`
    # → 算成 inf → JSON 序列化 500。
    candidates: list[Decimal] = Field(default_factory=list, max_length=50)
    margins: list[Decimal] = Field(default_factory=list, max_length=50)

    @field_validator("candidates", "margins")
    @classmethod
    def _each_amount_must_fit_money(cls, values: list[Decimal]) -> list[Decimal]:
        for value in values:
            if value is None:
                continue
            if not value.is_finite():
                raise ValueError("候选价/利润率必须是有限数值")
            digits = len(value.as_tuple().digits)
            exponent = value.as_tuple().exponent
            # 与 Numeric(16,4) 对齐：整数位 + 小数位不超过 16，小数不超过 4 位。
            # 负 exponent 才是小数位（Decimal('1E+30') 的 exponent 是 +30）。
            integer_digits = max(digits + exponent, 0) if exponent < 0 else digits + exponent
            fraction_digits = -exponent if exponent < 0 else 0
            if integer_digits + fraction_digits > 16 or fraction_digits > 4:
                raise ValueError(
                    f"金额最多 16 位（含 4 位小数），收到 {value} —— "
                    "请检查是不是多打了几个 0"
                )
        return values
