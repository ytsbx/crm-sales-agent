"""物流试算（PRD §14、02-ER §10）。

内贸口径：起运地 + 目的地 + 运输方式 → 匹配运费费率 → 算计费重 → 出费用与时效。

为什么不能只按重量算：抛货（体积大、重量轻）按重量报价会严重低估成本。
所以计费重取「实际重量」与「体积重」的较大者，费用再取「重量计价」与
「体积计价」的较大者——这正是承运商的实际做法。

体积重换算系数（每立方米折多少公斤）按行业惯例默认 167（≈6000 cm³/kg），
放在系统配置 `logistics_volumetric_ratio` 里，业务可改。
"""

from datetime import UTC, datetime
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.data_scope import scoped_owner_ids
from app.core.deps import CurrentUser
from app.core.errors import AppError, ErrorCode
from app.modules.pricing.model import LogisticsQuote, LogisticsRate
from app.modules.pricing.freight_inquiry import METHOD as INQUIRY_METHOD
from app.modules.product.model import Sku
from app.modules.settings import service as settings_service

ZERO = Decimal(0)
_THOUSAND = Decimal(1000)
_MILLION = Decimal(1000000)


def _f(value) -> Decimal | None:
    # 费率列本身 Numeric(10,4)/min_charge Numeric(10,2)，原 round(float,4) 对库刻度无损；
    # 批4 改 Decimal 透传，JSON 出口按原值渲染，不再经 float。
    return value


def _json_safe(value):
    """JSONB 落库前的类型收口：Decimal → 精确字符串（不走 float）。

    批4 把 option/measures 改成 Decimal 透传后，save_quote 把它们原样塞
    raw_data（JSONB 列）——asyncpg 用标准库 json 序列化，Decimal 直接
    TypeError → 接口 500。HTTP 出口有 DecimalJSONResponse 兜着，入库口
    没有人管，这里补上。format(v, 'f') 按十进制原值展开，与 *_exact
    字段/jsonio 出口同口径；容器递归，tuple 归一成 list。
    其余类型（str/int/bool/None）原样通过。
    """
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return value


def serialize_rate(rate: LogisticsRate) -> dict:
    return {
        "id": rate.id,
        "provider": rate.provider,
        "origin_region": rate.origin_region,
        "destination_region": rate.destination_region,
        "shipping_method": rate.shipping_method,
        "unit_price_per_kg": _f(rate.unit_price_per_kg),
        "unit_price_per_volume": _f(rate.unit_price_per_volume),
        "min_charge": _f(rate.min_charge),
        "eta_days": rate.eta_days,
        "eta_days_max": rate.eta_days_max,
        "status": rate.status,
        "remark": rate.remark,
    }


def serialize_quote(quote: LogisticsQuote) -> dict:
    raw = quote.raw_data or {}
    return {
        "id": quote.id,
        "customer_id": quote.customer_id,
        "opportunity_id": quote.opportunity_id,
        "sku_id": quote.sku_id,
        "quantity": _f(quote.quantity),
        "quantity_exact": format(quote.quantity, "f") if quote.quantity is not None else None,
        "quantity_unit": raw.get("quantity_unit"),
        "origin": quote.origin,
        "destination": quote.destination,
        "shipping_method": quote.shipping_method,
        "chargeable_weight": _f(quote.chargeable_weight),
        "actual_weight": _f(quote.actual_weight),
        "weight_missing": bool((raw.get("measures") or {}).get("weight_missing")),
        "volume": _f(quote.volume),
        "currency": quote.currency,
        "amount": _f(quote.amount),
        "amount_exact": format(quote.amount, "f"),
        "unit_price": _f(quote.unit_price),
        "eta_days": quote.eta_days,
        "provider": quote.provider,
        "created_by": quote.created_by,
        "created_at": quote.created_at.isoformat() if quote.created_at else None,
    }


# ------------------------------------------------------------------ 体积与计费重

async def volumetric_ratio(session: AsyncSession) -> Decimal:
    """每立方米折算多少公斤（体积重系数）。

    返回 0 表示**不启用体积重**，计费重只取实际重量。默认就是 0：
    这个系数强依赖货物形态（纸箱轻抛货 vs 嵌套周转箱差一个数量级），
    没拿到业务口径前不该替业务拍板。
    """
    return Decimal(
        str(await settings_service.get_number(session, "logistics_volumetric_ratio", "number", 0))
    )


def _volume_from_dimensions(sku: Sku) -> Decimal | None:
    """按长宽高推算单件体积（m³）。按毫米记，mm³ → m³ 除以 1e9。

    长宽高是**单件**尺寸，可以直接用（与下面的箱规体积不是一回事）。
    """
    if sku.length and sku.width and sku.height:
        # ⚠️ **不要在这里舍入**（第五批审查 P2，2026-10-12）：单件体积是**中间量**，
        # 舍入点必须在"乘完数量"之后。提前舍到 6 位会把小体积直接抹成 0：
        # 箱体积 0.0004 m³ ÷ 1000 件 = 0.0000004 → 舍成 0.000000 →
        # 整批 100000 件算成 0 m³ → 5000 元/m³ 的费率下运费 **0 元**（应为 200 元）。
        cubic_mm = sku.length * sku.width * sku.height
        return cubic_mm / Decimal("1000000000")
    return None


def sku_unit_volume(sku: Sku) -> tuple[Decimal | None, str | None, str | None]:
    """单件体积（立方米）、来源说明、以及**算不出来时的原因**。

    ⚠️ 返回值是**未舍入的中间量**（第五批审查 P2，2026-10-12）：调用方必须
    先乘数量、再按存储精度舍入，不能先舍单件 —— 小体积（如 4e-7 m³）会被抹成 0，
    整批运费跟着算成 0。

    两个来源，优先级如下：
    1. 箱规体积 ÷ 箱装数。SKU 上的 `carton_volume` 是**整箱**体积
       （种子里 0.144 m³ 对应 carton_qty=20），必须摊到单件，否则会放大 20 倍。
    2. 长宽高推算。

    ⚠️ **箱规体积有、箱装数没有时，绝不能拿整箱体积当单件用**（第十批 10.7）。
    那会按"一箱几件"的倍数放大（一箱 20 件就大 20 倍），而且**从结果里看不出来**：
    体积重、运费一起虚高，只在一句轻描淡写的来源里提了一下，不算警告。
    这种情况退回**长宽高**（那是可信的单件尺寸）；连长宽高也没有，
    就如实说"算不出体积"并把原因交出去，让用户去补箱装数 —— 不猜。
    """
    if sku.carton_volume is not None and sku.carton_volume > 0:
        if sku.carton_qty and sku.carton_qty > 0:
            # 同上：**不提前舍入**。箱体积 ÷ 箱装数常常是很小的数
            # （0.0004 ÷ 1000 = 4e-7），先舍到 6 位就变 0，整批运费一起变 0。
            per_unit = sku.carton_volume / Decimal(sku.carton_qty)
            return (
                per_unit,
                f"箱规体积 {sku.carton_volume} m³ ÷ {sku.carton_qty} 件/箱",
                None,
            )
        fallback = _volume_from_dimensions(sku)
        if fallback is not None:
            return fallback, "SKU 长宽高推算（箱规体积因缺箱装数未采用）", None
        return (
            None,
            None,
            f"该 SKU 填了箱规体积 {sku.carton_volume} m³，但没填「一箱装几件」，"
            "摊不到单件；本次不采用这个数（按体积缺失处理）——"
            "请补「一箱装几件」，或改填长宽高",
        )
    fallback = _volume_from_dimensions(sku)
    if fallback is not None:
        return fallback, "SKU 长宽高推算", None
    return None, None, None


async def compute_weight_and_volume(
    session: AsyncSession,
    *,
    sku: Sku,
    quantity: Decimal,
    volume_override: Decimal | None = None,
    weight_override: Decimal | None = None,
) -> dict:
    """算出实际重量、体积、体积重、计费重。"""
    warnings: list[str] = []

    unit_weight = weight_override if weight_override is not None else sku.weight
    weight_missing = unit_weight is None or unit_weight <= 0
    if weight_missing:
        warnings.append("该 SKU 缺少有效单重，请补填单重或在本次试算中指定实际单重")
        unit_weight = ZERO

    unit_volume, volume_source, volume_problem = sku_unit_volume(sku)
    if volume_override is not None:
        unit_volume, volume_source, volume_problem = volume_override, "本次指定", None
    if unit_volume is None:
        # 把"为什么算不出"如实说出来：只报一句"没维护体积"，而它其实填了箱规、
        # 只是缺箱装数，用户会去错的地方补数据（第十批 10.7）。
        warnings.append(
            volume_problem or "该 SKU 没有维护体积（箱规体积或长宽高），无法计算体积重"
        )
        unit_volume = ZERO

    # ⚠️ 这里才是**舍入点**：先把"单件 × 数量"算完，再按存储精度（4 位）舍。
    # 反过来（先舍单件、再乘数量）会把小体积抹成 0 —— 见 `sku_unit_volume` 的说明。
    actual_weight = (unit_weight * quantity).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    volume = (unit_volume * quantity).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

    ratio = await volumetric_ratio(session)
    volumetric_weight = (volume * ratio).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    volumetric_enabled = ratio > 0

    if volumetric_enabled:
        chargeable = max(actual_weight, volumetric_weight)
        basis = "体积重" if volumetric_weight > actual_weight else "实际重量"
    else:
        # 没配体积重系数：只用实际重量计费，体积重仍返回供参考
        chargeable = actual_weight
        basis = "实际重量"
        if volumetric_weight > 0:
            warnings.append(
                f"体积重 {volumetric_weight} kg 高于实际重量，但系统未配置体积重系数"
                f"（logistics_volumetric_ratio），本次仍按实际重量计费"
            )

    return {
        "actual_weight": actual_weight,
        "weight_missing": weight_missing,
        "volume": volume,
        "volumetric_weight": volumetric_weight,
        "volumetric_enabled": volumetric_enabled,
        "chargeable_weight": chargeable,
        "chargeable_basis": basis,
        "volume_source": volume_source,
        "volumetric_ratio": ratio,
        "warnings": warnings,
    }


# ------------------------------------------------------------------ 费率匹配

def rate_query() -> Select:
    return select(LogisticsRate).where(LogisticsRate.status == "active")


#: 费率在某个**具体程度**上的得分：起运地、目的地各算一分（填了才算）。
#: 分数越高 = 这条费率越"专属"；`None` 表示"不限"，不得分。
def rate_specificity(rate: LogisticsRate) -> int:
    return (1 if rate.origin_region else 0) + (1 if rate.destination_region else 0)


def _prefer_specific(
    rows: list[LogisticsRate], *, origin: str | None, destination: str | None
) -> list[LogisticsRate]:
    """**同一承运商 + 同一运输方式内，专属费率压过通用费率**（第五批审查 P2，2026-10-12）。

    从前这里把"专属"和"不限"的费率混成一个并集丢给调用方，调用方按**最低价**挑，
    于是通用的低价费率会把专属费率顶掉 —— 而且 `match_level` 仍然是 1（"精确匹配"），
    从结果里完全看不出来。复审实测：同一家承运商、同为陆运，
    通用 1 元/kg、宁波→天津专属 10 元/kg，10kg 货物选中通用那条约 10 元，
    而真正该用的专属费率是 100 元 —— 运费被算成十分之一。

    做法：按（承运商，运输方式）分组，每组**只保留该组里具体程度最高的那几条**，
    再让调用方在剩下的里面比价。跨承运商比价保持不变 ——
    便宜的通用费率仍然可以赢过另一家的专属费率，那才是正常的比价。

    ⚠️ 这里**不能**简单"按具体程度全局排序取最高的"：那样一家只有通用费率的承运商
    会被整个排掉，比价就没得比了。压制的范围限定在**同一家、同一运输方式**之内。
    """
    if not rows:
        return rows
    best: dict[tuple[str, str], int] = {}
    for rate in rows:
        key = (rate.provider, rate.shipping_method)
        score = rate_specificity(rate)
        if key not in best or score > best[key]:
            best[key] = score
    kept = [r for r in rows if rate_specificity(r) == best[(r.provider, r.shipping_method)]]
    return kept or rows


async def match_rates(
    session: AsyncSession,
    *,
    origin: str | None,
    destination: str | None,
    shipping_method: str | None,
) -> tuple[list[LogisticsRate], list[str], int]:
    """按用户给了哪些条件，逐级放宽地匹配费率，返回 (费率列表, 提示, **命中级别**)。

    匹配各级的口径（这是关键，写错了就会出现"明明有华东费率却说没匹配到"）：

    | 级别 | 含义 | 提示 |
    |---|---|---|
    | 0 | 用户什么都没给 —— 全部启用费率，**不算降级** | 无 |
    | 1 | 精确：给的条件全部命中 | 无 |
    | 2 | 丢掉「起运地」 | 有 |
    | 3 | 丢掉「目的地」，保留运输方式 | 有 |
    | 4 | 只按「目的地」 | 有 |
    | 5 | **兜底**：列出全部启用费率供对比 | 有 |

    每一级内部"某条件的匹配"定义为：费率的该字段 == 用户值，或该字段为空（表示不限）。
    这样填了目的地就会优先拿专属费率，而不会和"不限"的费率混成一个并集。

    ⚠️ **级别要单独返回，别让调用方去认提示文字**（2026-10-08 复审）：核价估算取的是
    "匹配到的方案里最便宜那条"，一旦级别 ≥ 2，最便宜那条很可能根本不属于这次要发的
    地方 —— 运费被算少、毛利被算高，而界面上一点提示都没有。调用方（`prepare` /
    `estimate_logistics`）据此决定要不要把"用的不是精确费率"如实讲出来。
    """
    warnings: list[str] = []

    def _narrow(stmt: Select, *, use_origin: bool, use_destination: bool, use_method: bool) -> Select:
        if use_origin and origin:
            stmt = stmt.where(
                (LogisticsRate.origin_region == origin) | (LogisticsRate.origin_region.is_(None))
            )
        if use_destination and destination:
            stmt = stmt.where(
                (LogisticsRate.destination_region == destination)
                | (LogisticsRate.destination_region.is_(None))
            )
        if use_method and shipping_method:
            stmt = stmt.where(LogisticsRate.shipping_method == shipping_method)
        return stmt

    async def _fetch(*, use_origin: bool, use_destination: bool, use_method: bool) -> list[LogisticsRate]:
        rows = await session.execute(
            _narrow(
                rate_query(),
                use_origin=use_origin,
                use_destination=use_destination,
                use_method=use_method,
            ).order_by(LogisticsRate.id.asc())
        )
        return list(rows.scalars().all())

    # 第 0 级：用户什么都没给 —— 就是全部，不算"降级"，不该提示
    if not any([origin, destination, shipping_method]):
        rows = await _fetch(use_origin=False, use_destination=False, use_method=False)
        return rows, warnings, 0

    # 第 1 级：能用的条件全用上
    rows = await _fetch(use_origin=True, use_destination=True, use_method=True)
    if rows:
        return _prefer_specific(rows, origin=origin, destination=destination), warnings, 1

    # 第 2 级：丢掉"起运地"（业务往往只维护目的地与运输方式）
    if origin:
        rows = await _fetch(use_origin=False, use_destination=True, use_method=True)
        if rows:
            rows = _prefer_specific(rows, origin=None, destination=destination)
            warnings.append(f"没有起运地「{origin}」的专属费率，已按目的地 + 运输方式匹配")
            return rows, warnings, 2

    # 第 3 级：丢掉"目的地"，保留运输方式。
    # 顺序很重要：**目的地比运输方式更本质**，而且丢掉运输方式等于换了承运方式
    # （用户说"走陆运"却给一条"专线"是更大的语义改变）。
    # 所以先放宽目的地，再考虑放宽运输方式。
    if shipping_method and destination:
        rows = await _fetch(use_origin=False, use_destination=False, use_method=True)
        if rows:
            rows = _prefer_specific(rows, origin=None, destination=destination)
            warnings.append(
                f"没有发往「{destination}」的费率，已放宽为只看运输方式「{shipping_method}」"
            )
            return rows, warnings, 3

    # 第 4 级：只按目的地（用户没指定运输方式，或该方式确实没有任何费率）
    if destination:
        rows = await _fetch(use_origin=False, use_destination=True, use_method=False)
        if rows:
            rows = _prefer_specific(rows, origin=None, destination=destination)
            if shipping_method:
                warnings.append(
                    f"没有运输方式「{shipping_method}」的费率，已放宽为只看目的地「{destination}」"
                )
            return rows, warnings, 4

    # 第 5 级：兜底 —— 列出全部启用费率供对比
    rows = await _fetch(use_origin=False, use_destination=False, use_method=False)
    if rows:
        warnings.append("没有匹配到目的地/运输方式的费率，已列出全部启用中的费率供对比")
    else:
        warnings.append("还没有维护任何运费费率，请先在价格中心配置")
    return rows, warnings, 5


def quote_rate(
    rate: LogisticsRate,
    *,
    chargeable_weight: Decimal,
    volume: Decimal,
    min_charge_override: Decimal | None = None,
) -> dict:
    """按一条费率算出费用。

    费用取「重量计价」与「体积计价」的较大者：
    承运商不会两个都收，但会按对己方更有利的那个收。
    """
    by_weight = (chargeable_weight * rate.unit_price_per_kg).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    by_volume = ZERO
    if rate.unit_price_per_volume:
        by_volume = (volume * rate.unit_price_per_volume).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    amount = max(by_weight, by_volume)
    minimum = min_charge_override if min_charge_override is not None else rate.min_charge
    below_minimum = False
    if minimum and amount < minimum:
        amount = minimum
        below_minimum = True

    eta = rate.eta_days
    eta_max = rate.eta_days_max
    eta_text = None
    if eta is not None and eta_max is not None and eta_max != eta:
        eta_text = f"{eta}-{eta_max} 天"
    elif eta is not None:
        eta_text = f"约 {eta} 天"

    return {
        "provider": rate.provider,
        "rate_id": rate.id,
        "shipping_method": rate.shipping_method,
        "origin_region": rate.origin_region,
        "destination_region": rate.destination_region,
        "amount": amount,
        "amount_exact": format(amount, "f"),
        "currency": "CNY",
        "by_weight_amount": by_weight,
        "by_weight_amount_exact": format(by_weight, "f"),
        "by_volume_amount": by_volume,
        "by_volume_amount_exact": format(by_volume, "f"),
        "pricing_basis": "体积" if by_volume > by_weight else "重量",
        "above_minimum": not below_minimum,
        "min_charge": _f(minimum),
        "eta_days": eta,
        "eta_days_max": eta_max,
        "eta_text": eta_text,
        "unit_price_per_kg": _f(rate.unit_price_per_kg),
        "unit_price_per_volume": _f(rate.unit_price_per_volume),
    }


async def prepare(
    session: AsyncSession,
    *,
    sku_id: int,
    quantity: Decimal,
    origin: str | None = None,
    destination: str | None = None,
    shipping_method: str | None = None,
    volume_override: Decimal | None = None,
    weight_override: Decimal | None = None,
    enforce_quantity_unit: bool = True,
    packaging_mode: str | None = None,
) -> dict:
    """试算前的公共准备：校验 SKU、算计费重、匹配费率、出方案列表。

    返回值里除了 `options` / `warnings`（度量 + 匹配合在一起，给页面展示），
    另有 `match_warnings`（**只含匹配环节的**）与 `match_level`（命中级别，见
    `match_rates`）—— 核价估算要凭它判断"这次用的到底是不是精确匹配的费率"。
    """
    sku = await session.get(Sku, sku_id)
    if sku is None or sku.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
    # 数量、以及两个"本次指定"的覆盖值都是**物理量**：负的会一路传下去，
    # 展示出负的重量/体积，费用被最低收费托底（或算成 0）—— 看起来"算得出方案"，
    # 实际是垃圾数据。数量早就有这道闸门，两个覆盖值是漏的（第十批 10.6）。
    # 试算与多方案对比都走这里，所以一处就够。
    if quantity <= 0:
        raise AppError(ErrorCode.PARAM_ERROR, "数量必须大于 0", 422)
    quantity_unit = (sku.unit or "").strip() or None
    if enforce_quantity_unit:
        if quantity > Decimal("9999999999999.999"):
            raise AppError(ErrorCode.PARAM_ERROR, "数量过大，整数部分最多填写 13 位", 422)
        if quantity_unit == "件" and quantity != quantity.to_integral_value():
            raise AppError(ErrorCode.PARAM_ERROR, "按件计量的商品，数量必须填写正整数", 422)
        stored_quantity = quantity.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        if quantity != stored_quantity:
            raise AppError(ErrorCode.PARAM_ERROR, "数量最多保留三位小数", 422)
        quantity = stored_quantity
    if weight_override is not None and weight_override <= 0:
        raise AppError(ErrorCode.PARAM_ERROR, "单件重量必须大于 0", 422)
    if volume_override is not None and volume_override <= 0:
        raise AppError(ErrorCode.PARAM_ERROR, "单件体积必须大于 0", 422)

    if packaging_mode is not None:
        from app.modules.pricing.packaging import package_measures
        from app.modules.product.packing_links import view
        measures = package_measures(await view(session, sku) if packaging_mode != "express" else sku, quantity, packaging_mode,
                                    weight_override=weight_override, volume_override=volume_override)
    else:
        measures = await compute_weight_and_volume(
            session,
            sku=sku,
            quantity=quantity,
            volume_override=volume_override,
            weight_override=weight_override,
        )
    rates, warnings, match_level = await match_rates(
        session,
        origin=origin,
        destination=destination,
        shipping_method=shipping_method,
    )

    if packaging_mode is None and measures["weight_missing"]:
        eligible_rates = [
            rate for rate in rates
            if (measures["volumetric_weight"] > 0 and rate.unit_price_per_kg > 0)
            or (measures["volume"] > 0 and rate.unit_price_per_volume and rate.unit_price_per_volume > 0)
        ]
        if eligible_rates:
            measures["warnings"].append("以下运费仅按体积估算，补齐单重后费用可能变化")
        elif rates:
            measures["warnings"].append("可用费率无法按现有体积数据计费，补齐单重后可再试算")
        rates = eligible_rates

    if packaging_mode is None:
        options = [
            quote_rate(
                rate,
                chargeable_weight=measures["chargeable_weight"],
                volume=measures["volume"],
            )
            for rate in rates
        ]
    else:
        from app.modules.pricing.packaging import channel_measures
        options = []
        for rate in rates:
            try:
                rated_measures = channel_measures(measures, rate)
            except ValueError as error:
                warnings.append(f"{rate.provider}：{error}")
                continue
            option = quote_rate(rate, chargeable_weight=rated_measures['chargeable_weight'], volume=rated_measures['volume'])
            option['measures'] = rated_measures
            options.append(option)
    options.sort(key=lambda option: Decimal(option["amount_exact"]))

    return {
        "sku": {
            "id": sku.id,
            "sku_code": sku.sku_code,
            "name": sku.name,
            "specification": sku.specification,
            "unit": quantity_unit,
            "package_type": sku.package_type,
        },
        "quantity": _f(quantity),
        "quantity_exact": format(quantity, "f"),
        "origin": origin,
        "destination": destination,
        "shipping_method": shipping_method,
        "measures": measures,
        "options": options,
        "warnings": measures["warnings"] + warnings,
        # 【匹配环节单独一份】核价估算要**区别对待**这两类提示（2026-10-08 复审）：
        # 度量类说的是"数据缺失、算不出"，匹配类说的是"用的不是你要的那条费率"。
        # 合成一个数组分不开，所以这里再给一份 + 命中级别，调用方不必去认提示文字。
        "match_warnings": warnings,
        "match_level": match_level,
    }


# ------------------------------------------------------------------ 留痕

async def _assert_saved_source_visible(
    session: AsyncSession,
    user: CurrentUser,
    *,
    customer_id: int | None,
    opportunity_id: int | None,
) -> int | None:
    """落库前校验"这条试算记在谁名下"。

    试算本来就可以不带客户（纯比价），所以两个都不给就直接过。但**给了就要过得去**：
    客户要存在、没被删、且在本人数据范围内；商机要存在、没被删，还要跟客户对得上。

    从前这两件事一件都没做（`save_quote` 把传进来的 id 原样写库）。
    三种后果都是**实测出来的**，不是推的（见 `check_tenth_round_logistics.py`）：

    - 能把自己的试算挂到**别人的客户**上：接口 200、真落了库，那位同事按客户
      筛试算时会看见一条不是他算的记录；
    - 能挂到一个**根本不存在的客户编号**上：接口直接 **500** —— 客户 id 上有外键
      （`logistics_quotes_customer_id_fkey`），数据库这一关确实挡住了，可用户看到的
      是"服务器内部错误"，而不是"这个客户不存在"；
    - 商机与客户**不对号**、商机**已删**、客户**已删**，也都能照常落下去，
      留下一行自相矛盾、或指向一个已经删掉的对象的记录。

    判范围统一走**客户**口径（`get_visible_customer`），与报价、需求、商机一致 ——
    列表和详情早就这么判了，只有保存这一处漏着，两边口径本来就不该不一样。
    """
    if customer_id is None and opportunity_id is None:
        return None

    from app.modules.customer import service as customer_service

    if customer_id is not None:
        await customer_service.get_visible_customer(session, user, customer_id)
    if opportunity_id is not None:
        from app.modules.opportunity.model import Opportunity

        opportunity = await session.get(Opportunity, opportunity_id)
        if opportunity is None or opportunity.deleted_at is not None:
            raise AppError(ErrorCode.NOT_FOUND, "商机不存在", 404)
        if customer_id is not None and opportunity.customer_id != customer_id:
            raise AppError(ErrorCode.PARAM_ERROR, "所选商机不属于该客户", 422)
        # 商机没有独立的范围口径，按它挂的那个客户判
        await customer_service.get_visible_customer(
            session, user, opportunity.customer_id
        )
        # 商机本身已经带出客户。必须把它归一化到试算记录上，否则只传
        # opportunity_id 的记录会以 customer_id=NULL 落库，列表/详情会把它
        # 当成“无客户临时试算”而对所有人可见。
        if customer_id is None:
            customer_id = opportunity.customer_id

    return customer_id


async def save_quote(
    session: AsyncSession,
    *,
    user: CurrentUser,
    prepared: dict,
    option: dict,
    customer_id: int | None = None,
    opportunity_id: int | None = None,
) -> LogisticsQuote:
    """把选中的方案落成一条物流试算记录（02-ER §10）。"""
    customer_id = await _assert_saved_source_visible(
        session, user, customer_id=customer_id, opportunity_id=opportunity_id
    )
    measures = option.get("measures", prepared["measures"])
    quote = LogisticsQuote(
        customer_id=customer_id,
        opportunity_id=opportunity_id,
        sku_id=prepared["sku"]["id"],
        quantity=Decimal(prepared["quantity_exact"]),
        origin=prepared["origin"],
        destination=prepared["destination"],
        shipping_method=option["shipping_method"],
        chargeable_weight=Decimal(str(measures["chargeable_weight"])),
        actual_weight=Decimal(str(measures["actual_weight"])),
        volume=Decimal(str(measures["volume"])),
        currency=option["currency"],
        amount=Decimal(option["amount_exact"]),
        unit_price=(
            Decimal(str(option["unit_price_per_kg"]))
            if option.get("unit_price_per_kg") is not None
            else None
        ),
        eta_days=option.get("eta_days"),
        provider=option.get("provider"),
        # raw_data 是 JSONB：整个 dict 过 _json_safe，Decimal 一律转精确字符串。
        # 原 measures 那句 {_f(v) ...} 是恒等透传（_f 只回传），对 JSONB 没有
        # 实际收口作用，合并进 _json_safe 一并处理。
        raw_data=_json_safe(
            {
                "quantity_unit": prepared["sku"]["unit"],
                "option": option,
                "measures": measures,
                "warnings": prepared["warnings"],
            }
        ),
        created_by=user.id,
        created_at=datetime.now(UTC),
    )
    session.add(quote)
    await session.flush()
    return quote


async def list_quotes(
    session: AsyncSession,
    user: CurrentUser,
    *,
    customer_id: int | None = None,
    opportunity_id: int | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[LogisticsQuote], int]:
    from app.core.response import paginate

    stmt = select(LogisticsQuote).where(LogisticsQuote.shipping_method != INQUIRY_METHOD)
    if customer_id:
        stmt = stmt.where(LogisticsQuote.customer_id == customer_id)
    if opportunity_id:
        stmt = stmt.where(LogisticsQuote.opportunity_id == opportunity_id)
    # 数据范围：试算记录带 customer_id，按客户可见性收紧；历史上只带
    # opportunity_id 的行也必须按商机所属客户收紧，不能因为 customer_id=NULL
    # 被当作临时试算放给所有人。管理员同样排除已软删的客户/商机，避免列表与
    # 详情接口一边还能翻到、一边却返回“不存在”的口径分裂。
    from app.modules.customer.model import Customer
    from app.modules.opportunity.model import Opportunity

    owner_ids = await scoped_owner_ids(session, user)
    customer_scope = [Customer.deleted_at.is_(None)]
    if owner_ids is not None:
        from app.modules.customer.visibility import customer_scope_clause_from

        customer_scope.append(customer_scope_clause_from(owner_ids))
    visible_customers = select(Customer.id).where(*customer_scope)
    visible_opportunities = select(Opportunity.id).where(
        Opportunity.customer_id.in_(visible_customers),
        Opportunity.deleted_at.is_(None),
    )
    stmt = stmt.where(
        (LogisticsQuote.customer_id.is_(None) | LogisticsQuote.customer_id.in_(visible_customers))
        & (LogisticsQuote.opportunity_id.is_(None) | LogisticsQuote.opportunity_id.in_(visible_opportunities))
    )
    stmt = stmt.order_by(LogisticsQuote.id.desc())
    return await paginate(session, stmt, page, page_size)


async def get_quote_or_404(session: AsyncSession, quote_id: int) -> LogisticsQuote:
    quote = await session.get(LogisticsQuote, quote_id)
    if quote is None or quote.shipping_method == INQUIRY_METHOD:
        raise AppError(ErrorCode.NOT_FOUND, "物流试算记录不存在", 404)
    return quote


__all__ = [
    "compute_weight_and_volume",
    "get_quote_or_404",
    "list_quotes",
    "match_rates",
    "prepare",
    "quote_rate",
    "save_quote",
    "serialize_quote",
    "serialize_rate",
    "sku_unit_volume",
    "volumetric_ratio",
]
