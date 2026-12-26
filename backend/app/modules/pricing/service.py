"""核价引擎。

输入：SKU、数量、客户（可选）、运费（可选）、目标利润率（可选）
输出：成本结构、建议零售价、建议区间、最低允许价、利润、利润率、是否需要审批

兜底规则（业务确认前先跑起来，数值可在价格中心界面直接改）：
- 无出厂价 → 按 0 处理并在结果里给出 warning，不静默骗人；
- 无建议零售价（聚水潭 sale_price）→ 建议价为空并给出 warning，不拿成本反推；
- 角色未配置价格权限时，沿用系统最低利润率，默认不加成。
"""

import hashlib
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.core.timebase import today_business
from app.modules.customer.model import Customer
from app.modules.pricing.model import (
    CustomerPriceRule,
    LogisticsRate,
    PricePermission,
    PriceRule,
    ProductCost,
)
from app.modules.product.model import Product, Sku
from app.modules.settings import service as settings_service
from app.modules.user.model import Role

ZERO = Decimal("0")


def discount_percentage(price: Decimal | None, standard_price: Decimal | None) -> Decimal:
    if price is None or standard_price is None or standard_price <= 0 or price >= standard_price:
        return ZERO
    return (Decimal(1) - price / standard_price) * 100


def _f(value: Decimal | None) -> Decimal | None:
    """序列化总闸：保留 Decimal 原值（float→Decimal 专项批4）。

    JSON 出口（core/jsonio）按原值渲染精确数字；纯比率出参在调用点显式 float（Q3）。
    """
    return value


def serialize_cost(cost: ProductCost, sku_code: str | None = None) -> dict:
    return {
        "id": cost.id,
        "sku_id": cost.sku_id,
        "sku_code": sku_code,
        "factory_cost": _f(cost.factory_cost),
        "sale_price": _f(cost.sale_price),
        #: 历史别名：业务页面曾把 sale_price 叫「建议零售价」。
        #: 2026-12-12 口径对齐后，sale_price 是**出厂价（分销供货价）**，
        #: 真正的建议零售价看 market_price。字段留着只为旧前端不炸。
        "suggested_retail_price": _f(cost.sale_price),
        #: 建议零售价 = 市场价/吊牌价（聚水潭 market_price）
        "market_price": _f(cost.market_price),
        "total_cost": _f(cost.total_cost),
        # 「未提供」（NULL）与「明确为 0」是两件事：前端据此显示"未填"而不是 0，
        # 核价据此提示成本不完整。第七批 7.4。
        "is_complete": cost.is_complete,
        "missing_components": cost.missing_components,
        "currency": cost.currency,
        "effective_from": cost.effective_from,
        "effective_to": cost.effective_to,
        # 「人工停用」与「自然到期」分开下发：前端据此显示「已停用」而不是「已过期」
        # （第十一批 11.5）。非空即已停用，值就是停用时刻。
        "stopped_at": cost.stopped_at,
        "remark": cost.remark,
        "created_at": cost.created_at,
    }


def serialize_price_rule(
    rule: PriceRule,
    sku_code: str | None = None,
    *,
    can_see_cost: bool = True,
    sku_name: str | None = None,
) -> dict:
    """价格规则。

    2026-12-08 主人确认：出厂价、建议零售价、最低保护价不再按
    `price:manage` 隐藏，所有能看价格中心的人都能看到；编辑仍走价格权限。
    保留 `can_see_cost` 参数只为兼容旧调用点，值不再影响这三个价格。
    """
    return {
        "id": rule.id,
        "sku_id": rule.sku_id,
        "sku_code": sku_code,
        # 价目表上满屏 `LL-100L-WH` 这种编码认不出是哪个产品（2026-10-10 修）
        "sku_name": sku_name,
        "customer_level": rule.customer_level,
        "min_qty": _f(rule.min_qty),
        "min_qty_exact": format(rule.min_qty, 'f') if rule.min_qty is not None else None,
        "max_qty": _f(rule.max_qty),
        "max_qty_exact": format(rule.max_qty, 'f') if rule.max_qty is not None else None,
        "minimum_price": _f(rule.minimum_price),
        "minimum_price_exact": format(rule.minimum_price, 'f') if rule.minimum_price is not None else None,
        "target_margin": float(rule.target_margin) if rule.target_margin is not None else None,
        "currency": rule.currency,
        "effective_from": rule.effective_from,
        "effective_to": rule.effective_to,
        "status": rule.status,
        "remark": rule.remark,
    }


def serialize_customer_price(rule: CustomerPriceRule, sku_code: str | None = None,
                             customer_name: str | None = None, *,
                             can_see_cost: bool = True,
                             sku_name: str | None = None) -> dict:
    """客户专属价。

    最低保护价同样对所有价格中心查看者可见（2026-12-08 主人确认）。
    `agreed_price` 是这家客户谈定的价，本来就是销售查价要用的。
    """
    return {
        "id": rule.id,
        "customer_id": rule.customer_id,
        "customer_name": customer_name,
        "sku_id": rule.sku_id,
        "sku_code": sku_code,
        "sku_name": sku_name,
        "min_qty": _f(rule.min_qty),
        "min_qty_exact": format(rule.min_qty, 'f') if rule.min_qty is not None else None,
        "max_qty": _f(rule.max_qty),
        "max_qty_exact": format(rule.max_qty, 'f') if rule.max_qty is not None else None,
        "agreed_price": _f(rule.agreed_price),
        "agreed_price_exact": format(rule.agreed_price, 'f') if rule.agreed_price is not None else None,
        "minimum_price": _f(rule.minimum_price),
        "minimum_price_exact": format(rule.minimum_price, 'f') if rule.minimum_price is not None else None,
        "currency": rule.currency,
        "effective_from": rule.effective_from,
        "effective_to": rule.effective_to,
        "remark": rule.remark,
    }


def serialize_permission(permission: PricePermission, role_name: str | None = None) -> dict:
    return {
        "id": permission.id,
        "role_id": permission.role_id,
        "role_name": role_name,
        "minimum_margin": float(permission.minimum_margin) if permission.minimum_margin is not None else None,
        "discount_limit": float(permission.discount_limit) if permission.discount_limit is not None else None,
        "can_approve": permission.can_approve,
        "status": permission.status,
        "remark": permission.remark,
    }


def serialize_logistics_rate(rate: LogisticsRate) -> dict:
    return {
        "id": rate.id,
        "provider": rate.provider,
        "weight_rule": rate.weight_rule,
        "volumetric_divisor": rate.volumetric_divisor,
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


async def get_effective_cost(
    session: AsyncSession, sku_id: int, on_date: date | None = None
) -> ProductCost | None:
    """取生效中的成本。成本带生效区间，改价不影响历史报价。

    ⚠️ 两件事必须同时成立（第十一批 11.5）：
    - **没被人工停用**（`stopped_at IS NULL`）：点"失效"要**当天立即**退出核价。
      从前只改 `effective_to = 今天`，而下面那条判据是"含当天"，于是点了失效
      当天照样取得到（复审实测）。
    - 落在生效区间内 —— 这条判据**一个字没改**（仍然是"含截止日当天"），
      因为另一类正常设置的有效期就是这个语义，为了一个"立即停用"去改它会把
      正常边界弄坏。
    """
    today = on_date or today_business()
    stmt = (
        select(ProductCost)
        .where(
            ProductCost.sku_id == sku_id,
            ProductCost.stopped_at.is_(None),
            ProductCost.effective_from <= today,
            or_(ProductCost.effective_to.is_(None), ProductCost.effective_to >= today),
        )
        .order_by(ProductCost.effective_from.desc(), ProductCost.id.desc())
    )
    rows = list((await session.execute(stmt)).scalars().all())
    if not rows:
        return None
    # 歧义必须显式报错，**不能静默挑一条**（第七批 P1-2）。
    #
    # 同日可以存在多条（`effective_from` 上没有唯一约束）。从前这里是
    # `order_by(...).limit(1)` + `scalar_one_or_none()`：同日两条不会报错，
    # 靠 id 排序悄悄取最新那条 —— 而**导入**那条路用的是没有排序的 `.first()`，
    # 于是"导入报告更新成功、核价却仍按另一条算"：导入改了 id 小的那条，
    # 核价读 id 大的那条，用户看到成本没变，还以为是自己填错了。
    #
    # 为什么不悄悄统一成"都取 id 最大"：两套规则一旦有一处再漂移，问题会以
    # "金额对不上"的形式复发，而且没人能一眼看出是成本版本选错。
    # 报错把选择权交回给人，并给出具体行号。
    # ⚠️ **只有"生效日相同"才是歧义**（我第一版判错了）：
    # 成本可以有多条不同生效日的记录同时处于"生效中"（都没有截止日），
    # 那是**合法**的历史版本链，排序已给出唯一答案（生效日最新、同日再比 id）。
    # 我第一版在"多条命中"时就报错，把这种正常数据也拦了 ——
    # 实测：种子里 sku=1 有 2026-01-01 与 2026-10-07 两条，全套件因此连环变红
    # （`check_approval_rules`、`check_business_time_edges` 等 9 个）。
    # 真正无法裁决的只有"同一天两条"。
    top_day = rows[0].effective_from
    same_day = [row for row in rows if row.effective_from == top_day]
    if len(same_day) > 1:
        ids = "、".join(str(row.id) for row in same_day)
        raise AppError(
            ErrorCode.DUPLICATE,
            f"该 SKU 在 {top_day.isoformat()} 有 {len(same_day)} 条成本版本"
            f"（成本编号 {ids}），无法确定用哪一条核价。"
            "请先在价格中心把多余的那条停用或删除，再重新核价",
            409,
        )
    return rows[0]


async def effective_costs_for_skus(
    session: AsyncSession, sku_ids: list[int]
) -> dict[int, ProductCost]:
    """批量取每个 SKU 当前生效的价格行，供列表展示。

    与 `sku_cost_statuses` 使用同一套生效条件：未停用、已生效、未到期。
    同一天存在多条时，取最新 id 的一条（与核价的排序口径一致）。
    """
    ids = list(dict.fromkeys(sku_ids))
    if not ids:
        return {}
    today = today_business()
    rows = (await session.execute(select(ProductCost).where(
        ProductCost.sku_id.in_(ids), ProductCost.stopped_at.is_(None),
        ProductCost.effective_from <= today,
        or_(ProductCost.effective_to.is_(None), ProductCost.effective_to >= today),
    ).order_by(ProductCost.effective_from.desc(), ProductCost.id.desc()))).scalars().all()
    result: dict[int, ProductCost] = {}
    for row in rows:
        result.setdefault(row.sku_id, row)
    return result


async def sku_cost_statuses(session: AsyncSession, sku_ids: list[int]) -> dict[int, dict]:
    """产品页的批量完整性摘要；不向产品查看者暴露任何成本金额。"""
    if not sku_ids:
        return {}
    today = today_business()
    rows = (await session.execute(select(ProductCost).where(
        ProductCost.sku_id.in_(sku_ids), ProductCost.stopped_at.is_(None),
        ProductCost.effective_from <= today,
        or_(ProductCost.effective_to.is_(None), ProductCost.effective_to >= today),
    ).order_by(ProductCost.effective_from.desc(), ProductCost.id.desc()))).scalars().all()
    groups: dict[int, list[ProductCost]] = {}
    for row in rows:
        groups.setdefault(row.sku_id, []).append(row)
    result = {}
    for sku_id in sku_ids:
        matches = groups.get(sku_id, [])
        if not matches:
            state, label = "missing", "成本未维护"
        elif sum(r.effective_from == matches[0].effective_from for r in matches) > 1:
            state, label = "conflict", "成本版本有冲突"
        elif (matches[0].currency or "CNY").upper() != "CNY":
            state, label = "invalid", "成本币种必须为人民币"
        elif not matches[0].is_complete:
            state, label = "incomplete", "成本未填完整"
        else:
            state, label = "complete", "成本已完整维护"
        result[sku_id] = {"state": state, "label": label}
    return result


async def control_price_summary(session: AsyncSession, sku_id: int) -> dict:
    """产品卡无客户上下文，仅展示当日有效的控价及适用范围。"""
    today = today_business()
    rows = (await session.execute(select(PriceRule).where(
        PriceRule.sku_id == sku_id, PriceRule.status == 'active',
        or_(PriceRule.effective_from.is_(None), PriceRule.effective_from <= today),
        or_(PriceRule.effective_to.is_(None), PriceRule.effective_to >= today),
    ).order_by(PriceRule.id))).scalars().all()
    levels = [row.customer_level for row in rows]
    conflict = len(set(levels)) != len(levels)
    state = 'conflict' if conflict else 'by_customer' if any(levels) else 'single' if rows and rows[0].minimum_price is not None else 'missing'
    return {'state': state, 'price': rows[0].minimum_price if state == 'single' else None,
            'rules': [{'id': row.id, 'customer_level': row.customer_level, 'minimum_price': row.minimum_price,
                       'effective_from': row.effective_from, 'effective_to': row.effective_to} for row in rows]}


async def find_price_rule(
    session: AsyncSession,
    *,
    sku_id: int,
    quantity: Decimal,
    customer_level: str | None,
    on_date: date | None = None,
) -> PriceRule | None:
    """按客户等级和有效期匹配控价；不按数量分档，等级专属规则优先。"""
    rules = await find_price_rules(session, sku_ids={sku_id}, customer_level=customer_level, on_date=on_date)
    return rules.get(sku_id)


async def find_price_rules(
    session: AsyncSession, *, sku_ids: set[int], customer_level: str | None, on_date: date | None = None,
) -> dict[int, PriceRule]:
    """单项核价、草稿预览、整单提交共用同一套控价匹配。"""
    if not sku_ids:
        return {}
    today = on_date or today_business()
    stmt = select(PriceRule).where(
        PriceRule.sku_id.in_(sku_ids),
        PriceRule.status == "active",
        or_(PriceRule.effective_from.is_(None), PriceRule.effective_from <= today),
        or_(PriceRule.effective_to.is_(None), PriceRule.effective_to >= today),
    )
    if customer_level:
        stmt = stmt.where(
            or_(PriceRule.customer_level == customer_level, PriceRule.customer_level.is_(None))
        )
    else:
        stmt = stmt.where(PriceRule.customer_level.is_(None))

    rows = (await session.execute(stmt.order_by(PriceRule.id))).scalars().all()
    grouped: dict[int, list[PriceRule]] = {}
    for row in rows:
        grouped.setdefault(row.sku_id, []).append(row)
    rules = {}
    for sku_id, options in grouped.items():
        matches = [row for row in options if row.customer_level == customer_level] or options
        if len(matches) > 1:
            ids = '、'.join(str(row.id) for row in matches)
            raise AppError(ErrorCode.DUPLICATE, f'商品 {sku_id} 存在控价规则冲突，多条规则同时生效（编号 {ids}）。请到价格中心→价格规则，停用重复规则或调整有效期', 409)
        rules[sku_id] = matches[0]
    return rules


async def find_customer_price(
    session: AsyncSession,
    *,
    customer_id: int,
    sku_id: int,
    quantity: Decimal,
    on_date: date | None = None,
) -> CustomerPriceRule | None:
    """匹配客户专属价。有效期过滤与等级价一致：过期/未来价不命中（方案 §4.1 A02）。"""
    rows = await find_customer_prices(
        session, customer_id=customer_id, sku_ids={sku_id}, on_date=on_date,
    )
    return rows.get(sku_id)


async def find_customer_prices(
    session: AsyncSession, *, customer_id: int, sku_ids: set[int], on_date: date | None = None,
) -> dict[int, CustomerPriceRule]:
    """按整单批量取有效客户价，仍按每个 SKU 检查冲突。"""
    if not sku_ids:
        return {}
    today = on_date or today_business()
    stmt = (
        select(CustomerPriceRule)
        .where(
            CustomerPriceRule.customer_id == customer_id,
            CustomerPriceRule.sku_id.in_(sku_ids),
            # A14：historical 是历史资料，不参与取价
            CustomerPriceRule.status == "active",
            or_(
                CustomerPriceRule.effective_from.is_(None),
                CustomerPriceRule.effective_from <= today,
            ),
            or_(
                CustomerPriceRule.effective_to.is_(None),
                CustomerPriceRule.effective_to >= today,
            ),
        )
        .order_by(CustomerPriceRule.id)
    )
    grouped: dict[int, list[CustomerPriceRule]] = {}
    for row in (await session.execute(stmt)).scalars().all():
        grouped.setdefault(row.sku_id, []).append(row)
    for sku_id, rows in grouped.items():
        if len(rows) == 1:
            continue
        ids = '、'.join(str(row.id) for row in rows)
        customer = await session.get(Customer, customer_id)
        sku = await session.get(Sku, sku_id)
        customer_label = customer.name if customer else str(customer_id)
        sku_label = sku.sku_code if sku else str(sku_id)
        raise AppError(ErrorCode.DUPLICATE, f'客户「{customer_label}」、商品「{sku_label}」有多条同时生效的特殊价（编号 {ids}）。请到价格中心→客户特殊价，停用重复规则或调整有效期后重试（规则冲突）', 409)
    return {sku_id: rows[0] for sku_id, rows in grouped.items()}


def check_effective_period(
    errs, *, effective_from: date | None, effective_to: date | None
) -> None:
    """生效区间的顺序检查（价格规则 / 客户专属价 / 成本维护共用同一份）。

    起始日晚于截止日 = 倒置区间，资料会"永远不生效" —— 静默失效比报错难查得多。
    文案与 `scripts/check_import_integrity.py` 的断言保持兼容（"不能晚于生效截止日"）。
    """
    if effective_from is not None and effective_to is not None and effective_from > effective_to:
        errs.add(
            f"生效起始日（{effective_from.isoformat()}）"
            f"不能晚于生效截止日（{effective_to.isoformat()}）"
        )


def _check_numeric_storage(errs, label: str, value: Decimal | None, *, precision: int, scale: int) -> None:
    """维护接口要拒绝数据库无法原样保存的数值。"""
    if value is None:
        return
    if not value.is_finite():
        errs.add(f"{label}必须是有限数字")
        return
    digits = list(value.as_tuple().digits)
    exponent = value.as_tuple().exponent
    # 末尾零不增加实际精度，1.23000 与 1.23 应获得同样的结果。
    while digits and digits[-1] == 0:
        digits.pop()
        exponent += 1
    if not digits:
        return
    if max(-exponent, 0) > scale:
        errs.add(f"{label}最多保留 {scale} 位小数")
    if max(len(digits) + exponent, 0) > precision - scale:
        errs.add(f"{label}整数部分最多 {precision - scale} 位")


def check_price_rule_values(
    errs,
    *,
    min_qty: Decimal | None,
    max_qty: Decimal | None,
    minimum_price: Decimal | None = None,
    agreed_price: Decimal | None = None,
    target_margin: Decimal | None = None,
    effective_from: date | None = None,
    effective_to: date | None = None,
) -> None:
    """把一条价格规则的**数值与区间**问题收进 `errs`（对象只要有 `add(str)` 即可）。

    覆盖两类规则：通用价格规则（最低保护价/利润率）与
    客户专属价（约定价 + 最低价）。传入哪些字段就校验哪些。

    为什么要收成一份（审查 2026-10-07 实测）：`POST/PATCH /price-rules`
    原先只查"区间重叠"，负最低保护价、数量下限大于上限、有效期倒置、利润率 2
    都能落库。取价与核价读的就是这些数字，脏数据会直接算错。

    ⚠️ **修改（PATCH）时必须传合并后的完整记录**，不能只传改了的那几个字段 ——
    否则"把下限改到上限之上"这种问题查不出来（单看传入的每个字段都合法）。

    文案与 `scripts/check_import_integrity.py` 的三条断言保持兼容：
    "不能为负数" / "不能大于数量上限" / "不能晚于生效截止日"。
    """
    for label, value in (
        ("数量下限", min_qty),
        ("数量上限", max_qty),
        ("最低保护价", minimum_price),
        ("约定价", agreed_price),
    ):
        _check_numeric_storage(
            errs, label, value, precision=16, scale=3 if label in ("数量下限", "数量上限") else 4
        )
        if value is not None and not value.is_finite():
            continue
        if value is not None and value < 0:
            errs.add(f"{label}不能为负数（收到 {value}）")
    if (
        min_qty is not None and min_qty.is_finite()
        and max_qty is not None and max_qty.is_finite() and min_qty > max_qty
    ):
        errs.add(f"数量下限（{min_qty}）不能大于数量上限（{max_qty}）")
    # 刻意**不**校验"最低价不得高于约定价"（2026-10-07 决定）：保护价高于约定价在业务上
    # 是合法的 —— 它表示"这个客户的价一开始就低于保护线、每单都要走审批"，
    # 而 `check_approval_rules` 正是用这个配置来构造"破保护价进审批"的场景。
    # 审查要求补的是**数值与区间**（负数 / 倒置区间 / 倒置有效期 / 利润率口径），
    # 不是把业务上能成立的组合也一并堵掉。
    _check_numeric_storage(errs, "目标利润率", target_margin, precision=6, scale=4)
    if target_margin is not None and target_margin.is_finite() and not (Decimal(0) < target_margin <= Decimal(1)):
        errs.add(
            "目标利润率是比率口径：30% 请填 0.30"
            f"（取值应大于 0 且不超过 1，收到 {target_margin}）"
        )
    check_effective_period(errs, effective_from=effective_from, effective_to=effective_to)


async def ensure_customer_in_scope_for_price(
    session: AsyncSession, *, user, customer_id: int
) -> Customer:
    """客户专属价的**唯一范围判据**：新增 / 修改 / 删除 / 列表都走它。

    口径：与客户可见性同一份判据（`customer/visibility.py`）：管理员不限；
    公海客户放行；其余要求任一有效跟进人在操作人的数据范围内。

    为什么要收成函数（审查 2026-10-07 第二轮实测）：上一轮只给**新增和修改**接了这个
    判据，删除和列表漏了 —— 于是"本人仅自己"范围的业务员拿 id 就能删掉别人客户的
    专属价（删完那个客户后续报价改用通用价，等于悄悄改价），列表还能把全公司的
    专属价连同客户名一起翻出来。**判据散着写就一定会漏，所以四处共用这一份。**
    """
    customer = await session.get(Customer, customer_id)
    if customer is None or customer.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "客户不存在或已删除", 404)
    from app.modules.customer.visibility import assert_customer_in_scope

    try:
        await assert_customer_in_scope(session, user, customer)
    except AppError:
        raise AppError(
            ErrorCode.DATA_SCOPE_DENIED,
            "该客户不在你的数据范围内，不能为它维护专属价；请联系主管处理",
            403,
        ) from None
    return customer


def customer_scope_condition(owner_ids: list[int] | None):
    """列表用的范围条件 —— 与 `ensure_customer_in_scope_for_price` **同一口径**。

    `owner_ids` 为 None（管理员/财务这类全量范围）表示不加**范围**条件，
    但**软删客户照样要排除** —— "这个客户已经删了"不是范围问题，是这条专属价
    引用已经失效：管理员翻列表也不该看到它（指定客户查询那边本来就会拒）。
    第一版把软删条件写在 `if owner_ids is None: return None` **后面**，
    于是管理员这条分支整段跳过过滤，审查复现时照样能查到。
    """
    alive = Customer.deleted_at.is_(None)
    if owner_ids is None:
        return alive
    from app.modules.customer.visibility import customer_scope_clause_from

    return and_(customer_scope_clause_from(owner_ids), alive)


async def ensure_customer_price_targets(
    session: AsyncSession, *, user, customer_id: int, sku_id: int
) -> tuple[Customer, Sku]:
    """客户专属价的**引用与范围**校验：客户与 SKU 都要真实存在且未删，客户还要在数据范围内。

    为什么要单独一个函数（审查 2026-10-07 实测）：`POST /customer-price-rules`
    原先直接 `CustomerPriceRule(**payload.model_dump())` —— **一个客户权限查询都没有**。
    结果是可以给任意客户编号（已删的、别人家的）建专属价。现在所有入口共用
    同一份"客户存在 + 数据范围"判据。
    """
    sku = await session.get(Sku, sku_id)
    if sku is None or getattr(sku, "deleted_at", None) is not None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在或已删除，不能挂专属价", 404)
    customer = await ensure_customer_in_scope_for_price(
        session, user=user, customer_id=customer_id
    )
    return customer, sku


def _ranges_overlap(a_min, a_max, b_min, b_max) -> bool:
    """两个闭区间是否重叠；max 为 None 视为无上界。

    边界口径沿用现有匹配语义（上下限都包含）：[100,999] 与 [1000,∞) 不重叠，
    整数件数按 100至999、1000起 填写即可避免边界重复命中（方案 §4.1）。
    """
    if a_max is not None and b_min is not None and b_min > a_max:
        return False
    if b_max is not None and a_min is not None and a_min > b_max:
        return False
    return True


def _session_dialect(session: AsyncSession) -> str:
    """当前会话连的是什么库（用于跳过 PostgreSQL 专有语法）。

    与 `bizdoc/service.py` 里的同名函数同一写法：单元测试用 SQLite，
    而 advisory 锁是 PostgreSQL 专有函数。
    """
    try:
        return session.get_bind().dialect.name
    except Exception:  # noqa: BLE001
        return ""


async def lock_sku_price_rules(session: AsyncSession, sku_id: int) -> None:
    """把**同一个 SKU** 上的价格规则写入串行化（审查 R05，2026-10-09 修）。

    ## 为什么必须加

    价格规则的写路径是"**先查有没有区间冲突、再写**"。两个并发请求各自在
    自己的事务里查——都查到"没有冲突"（对方的行还没提交），于是各写一条，
    库里留下**两条区间重叠**的规则。实测复现：同时提交 `0~19` 与 `11~30`，
    两条都返回 200 并落库。

    重叠的后果不是报错，而是**取价静默二选一**：客户询价命中数量 15 时两条都
    匹配，取哪条取决于数据库返回顺序，同一个客户同一数量今天报 100、明天报 110。
    客户特殊价同理，而且更难看——同一个客户被报两个价。

    ## 为什么用 advisory 事务锁，而不是行锁

    行锁（`with_for_update`）要有一个"双方必争的行"。订单/应收那边锁的是
    `sales_orders` / `receivable_plans` 的**主行**，天然存在；而价格规则是
    **在某个 SKU 下新增/修改若干行**，没有这样一行可以锁 —— 新增时还没有行，
    两条不同的规则行彼此也锁不到。所以用按 SKU 取的事务级 advisory 锁：
    同一 SKU 的调用排队，事务结束（提交或回滚）自动释放，不需要手工解锁。

    与项目里 `order/drafts.py`、`contract/service.py`、`bizdoc/service.py`
    的写法保持一致（`sha256` 取前 8 字节 → 有符号 int64，避免负数溢出）。

    ## 锁的是"这个 SKU"，不是"这张表"

    不同 SKU 之间**互不阻塞**，各改各的；只有同一个 SKU 的并发写才排队，
    后到的那个多等先到者提交（几十毫秒级）。因此价格规则与客户特殊价**共用
    同一把 SKU 锁**：两者都会占用该 SKU 的数量区间，共用一把锁能保证判断
    依据是最新的，也不会引入第二套锁序（本项目在锁序上踩过坑，见
    `payment/service.lock_order` 的说明）。

    ## 调用时机

    **必须在读冲突之前**调用。放到写之前才拿锁等于没加：那两个请求都已经
    读完"没有冲突"了，再串行也改变不了各自已经做出的判断。
    """
    # ⚠️ 方言守卫：`pg_advisory_xact_lock` 是 PostgreSQL 专有函数，
    # SQLite（单元测试用的库）没有它，会直接报 "no such function"。
    # 项目里 `bizdoc/service.py` 的同类锁也是这么守的。
    # 非 PostgreSQL 时**静默跳过**：单元测试跑的是单线程，没有并发要防；
    # 生产一定是 PostgreSQL，锁照常生效。
    if _session_dialect(session) != "postgresql":
        return

    digest = hashlib.sha256(f"pricing-sku:{sku_id}".encode()).digest()[:8]
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": int.from_bytes(digest, "big", signed=True)},
    )


async def find_price_rule_conflict(
    session: AsyncSession,
    *,
    sku_id: int,
    customer_level: str | None,
    min_qty: Decimal,
    max_qty: Decimal | None,
    effective_from: date | None,
    effective_to: date | None,
    exclude_id: int | None = None,
) -> PriceRule | None:
    """同 SKU、同等级、有效期重叠的现有规则（方案 §4.1 冲突检查）。

    数量小、规则少，取全量在 Python 里比 NULL 参与的 SQL 比较更不容易写错。
    """
    rows = (
        await session.execute(
            select(PriceRule).where(PriceRule.sku_id == sku_id, PriceRule.status == "active")
        )
    ).scalars().all()
    for rule in rows:
        if exclude_id is not None and rule.id == exclude_id:
            continue
        # 历史资料（A14）不参与冲突检查
        if rule.status != "active":
            continue
        if (rule.customer_level or None) != (customer_level or None):
            continue
        if _ranges_overlap(
            effective_from, effective_to, rule.effective_from, rule.effective_to
        ):
            return rule
    return None


async def find_customer_price_conflict(
    session: AsyncSession,
    *,
    customer_id: int,
    sku_id: int,
    min_qty: Decimal,
    max_qty: Decimal | None,
    effective_from: date | None,
    effective_to: date | None,
    exclude_id: int | None = None,
) -> CustomerPriceRule | None:
    rows = (
        await session.execute(
            select(CustomerPriceRule).where(
                CustomerPriceRule.customer_id == customer_id,
                CustomerPriceRule.sku_id == sku_id,
                # A14：历史资料不参与冲突检查
                CustomerPriceRule.status == "active",
            )
        )
    ).scalars().all()
    for rule in rows:
        if exclude_id is not None and rule.id == exclude_id:
            continue
        if _ranges_overlap(
            effective_from, effective_to, rule.effective_from, rule.effective_to
        ):
            return rule
    return None


# 查价结果的来源标识（方案 §4.1：客户专属价 → 客户等级价 → 通用指导价 → 待定价）
SOURCE_LABELS = {
    "customer_specific": "客户特殊价",
    "level": "客户等级价",
    "general": "基本售价",
}


def customer_specific_allowed(customer) -> bool:
    """这个客户参不参与**专属价（协议价）**匹配。

    ## 判据只此一处（2026-10-14 审查修）

    专属价是**协议价**："数据范围放行只代表这个客户你能看，不代表他的协议价你能看"。
    项目已确认的口径是 **公海客户不参与专属价匹配**；2026-11-27 起客户取消默认
    负责人后，公海判据统一改为 `pool_status='public'`，不能再拿 `owner_id IS NULL`。

    这条判据原来在调用方**各写一份**（`pricing/router.py` 的查价接口、
    `quote/service.py` 的机会项带价），而另外两个出口漏了 ——
    `price_drift`（草稿"价格已更新"检测）与 `refresh_prices`（一键刷新）
    用的是默认值 `True`，于是**公海客户的报价会被写进专属价**，
    与同模块的口径自相矛盾。**实测**：客户置为公海、专属价 88.00，
    默认路径查到 `来源=customer_specific 单价=88.0`，而显式关闭时是
    `来源=level 单价=26.68`。

    现在改成"默认由本函数按客户推导"，调用方不传就自动是对的；
    要覆盖（例如管理员刻意要看协议价）可以显式传 `include_customer_specific=`。
    """
    return getattr(customer, "pool_status", "private") != "public"


async def lookup_applicable_price(
    session: AsyncSession,
    *,
    customer,
    sku_id: int,
    quantity: Decimal,
    on_date: date | None = None,
    include_customer_specific: bool | None = None,
    snapshot_out: dict[str, Decimal | None] | None = None,
) -> dict:
    """统一查价（方案 §4：只回答「卖多少、依据是什么」）。

    2026-12-07 起价格来源只有两层：

    1. 客户专属价（协议价）优先；
    2. 其余客户一律取聚水潭 `sale_price`（建议零售价）。

    标准价不再单独维护，折扣分母就是这里的建议零售价；最低保护价只用于审批，
    不参与对客报价。聚水潭没维护 `sale_price` 时返回 `pending`，不再拿成本反推价。
    """
    if snapshot_out is not None:
        snapshot_out["unit_price"] = None
    if include_customer_specific is None:
        include_customer_specific = customer_specific_allowed(customer)
    # 停用/删除的 SKU 不给有效价（issue #7 实测：停用后查价仍返回
    # `status=ok` + 有效适用价，销售照拿它去报价）。
    from app.modules.product.bundles import bundle_auto_price_issue
    from app.modules.product.service import require_available_sku

    sku = await require_available_sku(session, sku_id)
    bundle_issue = await bundle_auto_price_issue(session, sku)
    if bundle_issue:
        return {
            "status": "pending",
            "source": None,
            "source_label": None,
            "unit_price": None,
            "fallback_note": bundle_issue,
        }

    cost = await get_effective_cost(session, sku_id, on_date)
    suggested = cost.sale_price if cost is not None else None
    rule = await find_price_rule(
        session,
        sku_id=sku_id,
        quantity=quantity,
        customer_level=(customer.level or "").strip() or None,
        on_date=on_date,
    )
    minimum_price = rule.minimum_price if rule is not None else None

    customer_price = (
        await find_customer_price(
            session, customer_id=customer.id, sku_id=sku_id, quantity=quantity, on_date=on_date
        )
        if include_customer_specific
        else None
    )
    if customer_price is not None:
        if snapshot_out is not None:
            snapshot_out["unit_price"] = customer_price.agreed_price
        return {
            "status": "ok",
            "source": "customer_specific",
            "source_label": SOURCE_LABELS["customer_specific"],
            "unit_price": _f(customer_price.agreed_price),
            "unit_price_exact": format(customer_price.agreed_price, 'f') if customer_price.agreed_price is not None else None,
            "standard_price": _f(customer_price.agreed_price),
            "standard_price_exact": format(customer_price.agreed_price, 'f') if customer_price.agreed_price is not None else None,
            "minimum_price": _f(customer_price.minimum_price),
            "minimum_price_exact": format(customer_price.minimum_price, 'f') if customer_price.minimum_price is not None else None,
            "currency": customer_price.currency,
            "rule_id": customer_price.id,
            "effective_from": customer_price.effective_from,
            "effective_to": customer_price.effective_to,
            "fallback_note": None,
        }

    if suggested is not None:
        if snapshot_out is not None:
            snapshot_out["unit_price"] = suggested
        return {
            "status": "ok",
            "source": "general",
            "source_label": SOURCE_LABELS["general"],
            "unit_price": _f(suggested),
            "unit_price_exact": format(suggested, 'f'),
            # 建议零售价同时充当标准价/折扣分母，避免再维护第二个数
            "standard_price": _f(suggested),
            "standard_price_exact": format(suggested, 'f'),
            "minimum_price": _f(minimum_price),
            "minimum_price_exact": format(minimum_price, 'f') if minimum_price is not None else None,
            "currency": "CNY",
            "rule_id": rule.id if rule is not None else None,
            "effective_from": rule.effective_from if rule is not None else None,
            "effective_to": rule.effective_to if rule is not None else None,
            "fallback_note": None,
        }

    return {
        "status": "pending",
        "source": None,
        "source_label": None,
        "unit_price": None,
        "fallback_note": "聚水潭未维护建议零售价（sale_price）",
    }


async def resolve_discount_limit(session: AsyncSession, role_codes: list[str]) -> Decimal | None:
    """取当前用户角色中最严格的折扣上限（%）；没配置返回 None（不参与判定）。

    discount_limit 此前只在价格权限页能配、计算从不读——配置形同虚设。
    语义与最低利润率一致：按角色取，多个角色取最严格的一个。
    """
    if not role_codes:
        return None
    rows = (
        await session.execute(
            select(PricePermission.discount_limit)
            .join(Role, Role.id == PricePermission.role_id)
            .where(
                Role.code.in_(role_codes),
                PricePermission.status == "active",
                PricePermission.discount_limit.isnot(None),
            )
        )
    ).scalars().all()
    return min(rows) if rows else None


async def resolve_min_margin(session: AsyncSession, role_codes: list[str]) -> tuple[Decimal, bool]:
    """取当前用户角色中**最严格**的最低利润率，以及他是否有审批权。

    角色没配价格权限时，退回系统配置里的 default_min_margin（默认 0）。
    """
    fallback = Decimal(
        str(await settings_service.get_number(session, "default_min_margin", "ratio", 0))
    )
    if not role_codes:
        return fallback, False
    rows = (
        await session.execute(
            select(PricePermission, Role.code)
            .join(Role, Role.id == PricePermission.role_id)
            .where(Role.code.in_(role_codes), PricePermission.status == "active")
        )
    ).all()
    if not rows:
        return fallback, False
    # 多角色取**最严**（最高要求）：折扣上限已是最严，利润率取最松会让
    # "多挂一个宽松角色"变成放权（B02-05，2026-11-25 主人拍板）。
    margin = max((perm.minimum_margin for perm, _ in rows), default=fallback)
    can_approve = any(perm.can_approve for perm, _ in rows)
    return margin, can_approve


async def estimate_logistics(
    session: AsyncSession,
    *,
    sku: Sku,
    quantity: Decimal,
    destination_region: str | None = None,
    shipping_method: str | None = None,
) -> tuple[Decimal | None, str | None]:
    """按物流模块估算**单件**运费（与物流试算同一份实现，不维护第二套算法）。

    计费重取「实际重量 / 体积重」较大者（抛货不再低估运费），费用取
    「重量计价 / 体积计价」较大者，最低收费按数量摊到单件——核价全程按
    「单价」计算，运费必须是单件口径，否则利润完全失真。

    缺少单重时可以按有效体积与费率估算。缺少两者时请手工填写。
    取费率时在匹配到的方案里选**最便宜**的一条（估算口径），并在备注里
    说明计价方式与时效。
    """
    from app.modules.pricing import logistics as logistics_calc

    # 没维护单重但**有体积数据**的 SKU（典型抛货）仍可按体积计价——
    # 在此直接退出会让体积功能对这类 SKU 失效；单重与体积都缺才请手工填写
    if (sku.weight is None or sku.weight <= 0) and logistics_calc.sku_unit_volume(sku)[0] is None:
        return None, "该 SKU 没有维护单重与体积数据，无法自动估算运费，请手工填写"

    try:
        prepared = await logistics_calc.prepare(
            session,
            sku_id=sku.id,
            quantity=quantity,
            destination=destination_region,
            shipping_method=shipping_method,
            enforce_quantity_unit=False,
        )
    except AppError as exc:
        return None, f"运费自动估算失败：{exc.message}"

    options = prepared["options"]
    if not options:
        if prepared["measures"].get("weight_missing"):
            return None, "该 SKU 缺少有效单重，也没有可按体积计费的方案，请补填单重或手工填写运费"
        return None, "请在物流试算查看快递参考价，或填写承运商确认的运费"

    chosen = options[0]  # prepare 已按金额升序排列，估算取最便宜方案
    notes: list[str] = []
    for warning in prepared["warnings"]:
        if "体积" in warning or "单重" in warning:
            notes.append(warning)

    # ⚠️ **匹配被放宽过就必须说出来**（2026-10-08 复审）。
    #
    # 估算取的是"匹配到的方案里最便宜的那条"。只要匹配降过级（第 2~5 级：目的地
    # 或运输方式被放宽、甚至列出全部启用费率），**最便宜那条很可能根本不属于这次
    # 要发的地方** —— 运费被算少、毛利被算高，本来该触发低价审批的报价就不触发了。
    # 这是往漏钱的方向错，而从前界面上一点提示都没有（匹配环节的提示被这里丢掉了）。
    #
    # 认的是 `match_level` 这个**级别数字**，不是提示文字：文案改了也不会失效。
    match_level = int(prepared.get("match_level") or 0)
    if match_level >= 2:
        notes.extend(prepared.get("match_warnings") or [])
        if match_level >= 5:
            notes.append("这条运费来自兜底匹配，可能不准，请手工核对")

    notes.append(
        f"已按{chosen['pricing_basis']}计价（{chosen['provider']} {chosen['shipping_method']}，"
        f"{chosen['eta_text'] or '时效未配'}）"
    )
    if not chosen["above_minimum"]:
        notes.append("触发最低收费，已按数量摊入单件")

    unit = (Decimal(chosen["amount_exact"]) / quantity).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return unit, "；".join(notes)


async def calculate_price(
    session: AsyncSession,
    *,
    sku_id: int,
    quantity: Decimal,
    customer_id: int | None = None,
    logistics_cost: Decimal | None = None,
    target_margin: Decimal | None = None,
    target_profit_amount: Decimal | None = None,
    quoted_price: Decimal | None = None,
    role_codes: list[str] | None = None,
    currency: str = "CNY",
    exchange_rate: Decimal | None = None,
    tax_refund_rate: Decimal | None = None,
    # PRD §13 要求的其余输入项
    customer_level: str | None = None,
    country: str | None = None,
    package_type: str | None = None,
    shipping_method: str | None = None,
    payment_terms: str | None = None,
    logistics_in_base_cost: bool = False,
    snapshot_out: dict[str, Decimal | None] | None = None,
) -> dict:
    """核价。

    内贸口径：全人民币，无退税。
    外币死行拆除（主人 2026-11-24 确认无外币老单、也不会存在外币）：
    非 CNY 入口显式拒绝，不再"给外币静默算人民币数字"。

    PRD §13 的两类底价在这里**分开返回**，不再合并：
    - `protection_price`：最低保护价，来自价格规则/客户特殊价，是「公司规定不能低于」；
    - `minimum_price`：当前用户授权底价，是「以你的权限不能低于」。
    审批判定两个都要看（PRD §16「低于业务员授权价」「低于保护价」是两条触发条件）。

    **运费与产品价格分离（2026-10-09 业务口径，别改回去）**：
    产品单价**不含运费**，运费单独列出、按实际金额**代收代付**（公司不赚不赔）。
    所以 `base_cost`（产品建议价/授权底价/利润/利润率的基础）**只含商品成本**，
    运费**不进**这个基数。

    为什么这样定：公司把货款和运费一起向客户收，再把运费付给承运商，运费上
    不存在差额、加价或补贴；产品核价与利润率本来就不该被运费抬高或压低。

    推论（都是刻意的，不是漏算）：
    - 改运费金额**不会**改变产品建议价、产品利润、产品底价；
    - 核价**不需要**先配运费费率，缺费率也不阻碍产品核价；
    - `logistics_in_base_cost=True` 只为**历史版本**保留：老版本的 `base_cost`
      里是含运费的，回看/重算老版本时必须按老口径，否则等于改写已发出去的报价。
      调用方从这里传入口径，见 `quote/service.build_item_snapshot`。
    """
    # 外币显式拒绝（死行拆除配套）：项目规矩非人民币明确拒绝
    if currency.upper() != "CNY":
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"报价币种是 {currency}：本系统只支持人民币，外币折算已拆除",
            422,
        )
    # 停用/删除的 SKU 不接新业务（issue #7：从前只判 `deleted_at`，
    # 停用之后查价照样返回 status=ok 与有效适用价，"停售"对销售完全失效）。
    from app.modules.product.bundles import bundle_auto_price_issue
    from app.modules.product.service import require_available_sku

    sku = await require_available_sku(session, sku_id)
    bundle_issue = await bundle_auto_price_issue(session, sku)
    if bundle_issue and quoted_price is None:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, bundle_issue, 409)

    warnings: list[str] = [bundle_issue] if bundle_issue else []
    customer = await session.get(Customer, customer_id) if customer_id else None
    # 显式传入的等级优先，否则按客户档案推
    resolved_level = customer_level or (customer.level if customer else None)

    cost = await get_effective_cost(session, sku_id)
    has_cost = cost is not None
    # 成本"可不可信"（第七批 P1-1）：不只是"有没有成本行"，还要看四项填全没有。
    #
    # `goods_cost` 把 NULL 当 0 合计 —— 只填采购 10、其余三项为空时，它是一个
    # 看上去完全正常的正数。拿它**反推价格**（保护价/授权底价/绝对底价/
    # 成本+利润的试算价）会得出偏低的底线，低于保护价的报价因此被自动放行。
    #
    # 所以：金额照常显示（价格中心要看得到"现在维护的是多少"、缺哪几项），
    # 但**凡是"由成本反推出来的价格"一律不给**，并如实说明原因。
    cost_trustworthy = has_cost and bool(cost.is_complete)
    if cost is None:
        # A06/D5：没有成本就谈不上利润——宁可"利润不可计算"，
        # 也不能拿 0 成本算出 100% 的假毛利
        warnings.append(
            "该 SKU 无生效成本：利润不可计算，利润类审批判定停用；"
            "可按已维护售价保存草稿，但补齐成本前不能正式提交、发送、对客导出或转订单"
        )
    factory_cost = (cost.factory_cost if cost else None)
    goods_cost = factory_cost or ZERO
    suggested_retail_price = cost.sale_price if cost else None
    # 成本不完整（部分列未提供，NULL 而不是 0）时必须说出来：合计把 NULL 当 0，
    # 算出来的毛利率看起来正常，实际是"少算了成本"的高估。第七批 7.4。
    missing_cost_items = cost.missing_components if cost else []
    if missing_cost_items:
        warnings.append(
            "该 SKU 没有可用的出厂价（聚水潭 cost_price 未维护）："
            "利润不可计算，凡是由成本反推的价格一律不给；"
            "可按已维护的建议零售价保存草稿，但补齐出厂价前不能正式提交、发送、对客导出或转订单"
        )
    if has_cost and cost is not None and cost.sale_price is None:
        warnings.append(
            "该 SKU 未维护建议零售价（聚水潭 sale_price）："
            "报价不会自动带出建议价，请由业务员手工填写"
        )

    if package_type and package_type != (sku.package_type or None):
        # 指定了与 SKU 默认不同的包装：目前没有分包装的成本表，
        # 只能明确告诉用户「按 SKU 默认包装算的」，避免静默用错口径
        warnings.append(
            f"已指定包装「{package_type}」，但系统尚未维护分包装成本，"
            f"成本仍按 SKU 默认包装（{sku.package_type or '未填'}）计算"
        )

    rule = await find_price_rule(
        session, sku_id=sku_id, quantity=quantity, customer_level=resolved_level
    )
    # 价格规则现在只承载最低保护价与目标利润率；建议零售价统一由
    # SKU 当前价格的 sale_price（聚水潭）提供，不再按客户等级维护第二份指导价。
    if rule is None:
        warnings.append("该 SKU 没有匹配的价格规则")
    customer_rule = (
        await find_customer_price(
            session, customer_id=customer_id, sku_id=sku_id, quantity=quantity
        )
        if customer_id
        else None
    )

    # ⚠️ 逐级判 `is not None`，**不能用 `or` 串**（2026-10-14 审查修）：
    # `0 or X` 得到的是 X —— 于是"把目标利润率显式设成 0"会被静默换成规则值或
    # 系统默认值，用户看到的价格与预期不符却没有任何提示。
    # `margin >= 1` 只挡上界；**下界（0、负数）从来没有守卫**，而系统设置
    # `default_target_margin` 是自由文本写进来的（`settings/service.py::
    # validate_setting_value` 只校验两个"天数"键），负数真能落到这里。
    # 本函数的契约是 `(0, 1)`，就照契约把下界也挡住 —— 与接口入参的
    # `Field(gt=0, le=1)`（`pricing/schema.py:86/116/284`）同一把尺子。
    margin = target_margin
    if margin is None and rule is not None:
        margin = rule.target_margin
    if margin is None:
        margin = Decimal(
            str(
                await settings_service.get_number(
                    session, "default_target_margin", "ratio", 0.30
                )
            )
        )
    if margin >= 1:
        raise AppError(ErrorCode.PARAM_ERROR, "目标利润率必须小于 100%")
    if margin <= 0:
        raise AppError(ErrorCode.PARAM_ERROR, "目标利润率必须大于 0")

    # 物流试算在新口径下**不影响产品核价**（运费不进 base_cost、不进利润），
    # 但它仍然是**参考估算**，要在核价结果里如实给出（`cost.logistics_cost`）——
    # 业务员可能拿它去填报价的运费，所以"这次用的不是精确匹配的费率"这句提示
    # 必须保留（`check_logistics_rate_admin` 守的就是它：估算算少了没人看得出来）。
    # 口径（2026-10-09）：物流试算保留为**可选参考**，正式报价的运费由业务员按
    # 承运商确认的金额填写；无费率、无固定承运商时照样能核价与报价。
    if logistics_cost is None:
        logistics_cost, logistics_warning = await estimate_logistics(
            session,
            sku=sku,
            quantity=quantity,
            destination_region=country,
            shipping_method=shipping_method,
        )
        if logistics_warning:
            warnings.append(logistics_warning)
    logistics = logistics_cost or ZERO

    # 产品核价基础 = **出厂价**（聚水潭 cost_price，不含税总成本）。
    # 运费按代收代付处理，不进产品定价基数 —— 见本函数 docstring 的
    # 「运费与产品价格分离」。老版本回看时才用 logistics_in_base_cost=True。
    base_cost = goods_cost + logistics if logistics_in_base_cost else goods_cost
    # 标准价不再独立维护：折扣分母直接用建议零售价（聚水潭 sale_price）。
    # 没有 sale_price 时宁可为空，也不拿成本反推一个“看起来像标准价”的数，
    # 否则业务会把它当成聚水潭主数据去报价。
    standard_price = suggested_retail_price
    recommended = customer_rule.agreed_price if customer_rule else None
    if recommended is None:
        recommended = suggested_retail_price
    amount_target = target_profit_amount if target_margin is None else None

    # 已维护的协议价或建议零售价优先。只有缺少适用售价时，才以达标价作为建议价。
    target_profit_price: Decimal | None = None
    profit_target_met: bool | None = None
    if amount_target is not None:
        if not cost_trustworthy:
            warnings.append("按单件利润试算需要完整的生效成本，请先维护成本")
        else:
            target_profit_price = base_cost + amount_target
            if recommended is None:
                recommended = target_profit_price
                warnings.append("该 SKU 无已维护售价，建议价按单件成本加目标利润试算")
            profit_target_met = recommended >= target_profit_price
            if not profit_target_met:
                warnings.append("当前适用价达不到目标单件利润，请查看达标试算价")
    if bundle_issue:
        recommended = None
    elif recommended is None:
        warnings.append("暂无可用建议价，请先在聚水潭维护 sale_price，或由业务员手工填写拟报价")

    min_margin, can_approve = await resolve_min_margin(session, role_codes or [])
    # 授权底价由利润率反推——没有成本就没有授权底价（利润类判定同步停用）
    floor_from_margin = (
        base_cost / (Decimal(1) - min_margin)
        if cost_trustworthy and min_margin < 1
        else None
    )

    # 公司口径的保护价（价格规则 / 客户特殊价），与"我的授权底价"分开
    protection_candidates = [
        value
        for value in [
            rule.minimum_price if rule else None,
            customer_rule.minimum_price if customer_rule else None,
        ]
        if value is not None
    ]
    protection_price = max(protection_candidates) if protection_candidates else None

    # 当前用户的授权底价 = max(利润率反推价, 保护价)；两者都拿不到时为 None
    floor_values = [
        value
        for value in [floor_from_margin, protection_price]
        if value is not None
    ]
    floor_price = max(floor_values) if floor_values else None

    # ---- 绝对底价（D7 判定层 C 步）----
    # 由生效成本推出来（成本 / 成本×(1+X)），系统设置里开关与比例。
    # 与保护价的区别：保护价低过 → 触发审批（可被批准）；绝对底价低过 → 硬拒绝。
    hard_floor_mode = await settings_service.get_text(session, "hard_floor", "mode", "off")
    hard_floor_price = None
    if cost_trustworthy and hard_floor_mode in ("cost", "cost_markup"):
        markup = Decimal(
            str(await settings_service.get_number(session, "hard_floor", "markup_ratio", 0.0))
        )
        hard_floor_price = (
            base_cost if hard_floor_mode == "cost" else base_cost * (Decimal(1) + markup)
        )

    range_ratio = Decimal(
        str(await settings_service.get_number(session, "price_range_ratio", "ratio", 0.04))
    )
    recommended_range = (
        [
            recommended * (Decimal(1) - range_ratio),
            recommended * (Decimal(1) + range_ratio),
        ]
        if recommended is not None
        else [None, None]
    )

    # ---- 外贸口径死行拆除（主人 2026-11-24 确认无外币老单、也不会存在外币）----
    # 原"折成计价币种"分支与缺汇率 warning 不可达，已删；CNY 直通路径与字段形状保留。
    fx = exchange_rate
    cost_for_profit = base_cost
    #: 底价的**人民币原值**。报价明细的 minimum_price_snapshot 必须存人民币
    #: （前端那个格子写的是 ¥，审批与整单加权底价也都在人民币口径下比）。
    floor_price_cny = floor_price

    def metrics(price: Decimal | None) -> tuple[Decimal | None, Decimal | None]:
        if price is None or not has_cost:
            # A06：无成本不给"利润"，让界面显示不可计算
            return None, None
        profit = price - cost_for_profit
        rate = profit / price if price else ZERO
        return profit, rate

    recommended_profit, recommended_rate = metrics(recommended)
    check_price = quoted_price if quoted_price is not None else recommended
    profit, profit_rate = metrics(check_price)

    # ---- 出口退税（可选）：内贸退税额恒为 0 ----
    refund_rate = tax_refund_rate
    # ⚠️ **国内请求不许有退税**（第七批 P2-6）。
    #
    # 出口退税是"出口才有"的收益，而本系统只做境内人民币业务。原来这里只在
    # `refund_rate is None` 时才去读设置里的默认退税率，**显式传进来的非零退税率
    # 一律照用** —— 审查实测：CNY、成本 10、报价 100，传退税率 30%，
    # 系统凭空造出 3 元退税，把利润从 90 抬到 93，还给出了 `profit_with_refund`。
    #
    # 主人口径：没有外币、不做汇率、更不存在"国内业务的出口退税"。
    # 与其靠"默认值是 0"，不如在国内路径上直接拒绝非零值 ——
    # 默认值可以被配置改掉，而这个判断不会。
    if refund_rate:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "国内业务（人民币）不存在出口退税，不能传入退税率；"
            "请去掉退税率后重新核价",
            422,
        )
    # 外币默认退税率读取死行已拆除（无外币数据）；国内非零退税率拒绝守卫保留。
    refund_rate = refund_rate or ZERO

    # 退税：简化按「商品成本 × 退税率」估算（生产企业免抵退更复杂，待财务给准确口径）
    tax_refund_cny = (goods_cost * refund_rate).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) if refund_rate else ZERO
    tax_refund = tax_refund_cny  # 外币折算半截死行拆除
    profit_with_refund = (profit + tax_refund) if profit is not None else None
    profit_rate_with_refund = (
        (profit_with_refund / check_price) if profit_with_refund is not None and check_price else None
    )

    # PRD §16 的四条独立触发条件：低于保护价 / 低于本人授权价 / 折扣超权限 / 利润不足
    # 无成本时利润类三条（授权价/负利润/利润率）无从判定，自动停用（A06/D5）
    # ⚠️ `check_price` 可能是 None：没传报价金额、又没有任何价格规则与成本时，
    # 它就是 None（这个接口的 `quoted_price` 是**可选**的）。所以每条比较都要先判它。
    # 2026-10-08 顺带修：第 950 行那条折扣判定漏了这道判空，于是"没成本 + 没价格规则
    # + 有运费费率"时 `check_price < standard_price` 直接抛 TypeError → **500**
    # （标价由运费算出、非空，正好把这一路引到崩溃）。带报价金额的老用例覆盖不到。
    below_protection = (
        protection_price is not None
        and check_price is not None
        and check_price < protection_price
    )
    below_authorized = bool(
        has_cost
        and check_price is not None
        and floor_from_margin is not None
        and check_price < floor_from_margin - Decimal("0.0001")
    )
    below_profit = bool(has_cost and profit_with_refund is not None and profit_with_refund < ZERO)
    below_margin = bool(
        has_cost
        and profit_rate_with_refund is not None
        and profit_rate_with_refund < min_margin - Decimal("0.000001")
    )

    # 折扣上限（price_permissions.discount_limit，此前只存不用）：
    # 折扣 = 1 - 报价/标准价；角色配了上限且折扣超出 → 需审批。
    # 没配上限（None）不参与判定——与最低利润率的"配了才生效"同口径。
    discount_pct = discount_percentage(check_price, standard_price)
    role_discount_limit = await resolve_discount_limit(session, role_codes or [])
    # 库里存的是 0-1 比例（0.3 = 最多让 30%），与百分数口径换算后比较
    discount_exceeded = (
        role_discount_limit is not None
        and discount_pct > Decimal(str(role_discount_limit)) * 100
    )

    # 有价格行但出厂价缺失必须人工审批，不能视为“零成本”。
    # 无价格记录继续按 A06/D5 处理；显式 0 属于完整成本。
    cost_incomplete = has_cost and not cost.is_complete
    cost_floor_unreliable = cost_incomplete
    special_price_exempt = bool(customer_rule is not None and check_price is not None and check_price >= customer_rule.agreed_price)
    approval_required = bool(
        not special_price_exempt and (
            below_protection
            or below_authorized
            or below_profit
            or below_margin
            or discount_exceeded
            or cost_floor_unreliable
        )
    )
    if special_price_exempt:
        warnings.append("报价不低于当前有效客户特殊价，免价格审批；成本、运费及绝对底价校验仍适用")

    # 绝对底价触发器：不算进 approval_required（它根本不是"需审批"，是"不可批"），
    # 提交审批/核价权限检查会单独立拿这个标志做硬拒绝（D7）。
    # 外币缺汇率混口径守卫死行已拆除（无外币数据）；CNY 硬底价判定保留。
    below_hard_floor = bool(
        hard_floor_price is not None
        and check_price is not None
        and check_price < hard_floor_price - Decimal("0.0001")
    )
    if quoted_price is not None and below_hard_floor:
        warnings.append(
            "该报价低于公司绝对底价：任何审批都无法通过，提交会被直接拒绝——"
            "如业务确需该价格，请联系价格管理员调整价格档位（留审计），"
            "或改走样品 / 清库存等特殊通道"
        )

    if quoted_price is not None and approval_required:
        reason = []
        if below_protection:
            reason.append(f"低于最低保护价 ¥{protection_price:.2f}")
        if below_authorized:
            reason.append(
                f"低于你权限内的最低允许价 ¥{floor_price:.2f}"
                f"（授权利润率 {min_margin * 100:.0f}%）"
            )
        if below_profit:
            reason.append("单件利润为负")
        if below_margin:
            reason.append(f"利润率 {profit_rate * 100:.2f}% 低于授权 {min_margin * 100:.0f}%")
        if discount_exceeded:
            reason.append(
                f"折扣 {discount_pct:.1f}% 超过角色上限 {role_discount_limit * 100:.0f}%"
            )
        warnings.append("该报价需要审批：" + "，".join(reason))

    # 内部报价落库直接接收原始定点值，避免经过下面的 HTTP 浮点序列化。
    # 不把这些值放进公开响应，继续由调用方原有权限裁剪响应。
    if snapshot_out is not None:
        snapshot_out.update({
            "goods_cost": goods_cost,
            "package_cost": ZERO,
            "logistics_cost": logistics,
            "standard_price": standard_price,
            "recommended_price": recommended,
            "minimum_price_cny": floor_price_cny,
            "cost_in_quote_currency": cost_for_profit,
            "tax_refund": tax_refund,
        })

    return {
        "sku": {
            "id": sku.id,
            "sku_code": sku.sku_code,
            "name": sku.name,
            "specification": sku.specification,
            "unit": sku.unit,
            "moq": sku.moq,
        },
        "quantity": _f(quantity),
        "has_cost": has_cost,
        "customer_id": customer_id,
        "customer_name": customer.name if customer else None,
        "customer_level": resolved_level,
        # PRD §13 的输入项回显，便于界面上让用户看清"这次是按什么算的"
        "inputs": {
            "country": country,
            "package_type": package_type,
            "shipping_method": shipping_method,
            "payment_terms": payment_terms,
            "target_margin": _f(target_margin),
            "target_profit_amount": _f(target_profit_amount),
            #: 达到目标利润所需的**试算价**（成本 + 目标利润）。None = 没要求或算不出
            "target_profit_price": _f(target_profit_price),
            #: 当前适用价是否达到了这次的利润目标。None = 不可判定（无成本/无适用价）
            "profit_target_met": profit_target_met,
        },
        "cost": {
            "factory_cost": _f(factory_cost),
            "sale_price": _f(suggested_retail_price),
            #: 建议零售价与标准价共用同一个数，保留这个别名给旧前端/Agent 平滑读取
            "suggested_retail_price": _f(suggested_retail_price),
            "goods_cost": _f(goods_cost),
            "logistics_cost": _f(logistics),
            "base_cost": _f(base_cost),
            #: 本次核价是否把运费算进了 base_cost。新口径恒为 False；
            #: 只有回看历史版本才会是 True。给前端如实标注用，别拿它当开关。
            "logistics_in_base_cost": logistics_in_base_cost,
            #: 出厂价是否可用（聚水潭 cost_price 已维护）。
            #: 报价快照要把这个判断一起存下来，审批侧才不至于拿虚高毛利去免审。
            #: 无价格记录时给 False（本来就谈不上完整，且下游已有"无成本"分支）。
            "cost_complete": bool(cost.is_complete) if cost else False,
            "cost_missing_items": list(cost.missing_components) if cost else [],
            "source": "聚水潭 cost_price / sale_price（生效中）" if cost else "无价格记录",
        },
        "price_rule": serialize_price_rule(rule, sku.sku_code) if rule else None,
        "customer_price_rule": serialize_customer_price(customer_rule, sku.sku_code) if customer_rule else None,
        "target_margin": _f(margin),
        "standard_price": _f(standard_price),
        "recommended_price": _f(recommended),
        "recommended_range": [_f(recommended_range[0]), _f(recommended_range[1])],
        # 三个底价分开给：保护价是公司口径，minimum_price 是你权限内的口径，
        # hard_floor_price 是不可审批的绝对底线（D7）；数值对无 price:manage 者脱敏
        "protection_price": _f(protection_price),
        "minimum_price": _f(floor_price),
        # 人民币口径的授权底价：给报价明细落快照用（界面显示用上面的 minimum_price，
        # 那个已经折成计价币种）。两个都必须有，别只留一个。
        "minimum_price_cny": _f(floor_price_cny),
        "hard_floor_price": _f(hard_floor_price),
        "authorized_min_margin": _f(min_margin),
        "can_approve": can_approve,
        # 没传报价时 check_price 只是建议价的别名，回显出去等于把成本推算价原样给出去
        "quoted_price": _f(check_price) if quoted_price is not None else None,
        "currency": currency.upper(),
        "exchange_rate": _f(fx),
        "cost_in_quote_currency": _f(cost_for_profit),
        "tax_refund_rate": _f(refund_rate),
        "tax_refund": _f(tax_refund),
        "profit_with_refund": _f(profit_with_refund),
        "profit_rate_with_refund": _f(profit_rate_with_refund),
        "profit": _f(profit),
        "profit_rate": _f(profit_rate),
        "recommended_profit": _f(recommended_profit),
        "recommended_profit_rate": _f(recommended_rate),
        "approval_required": approval_required,
        "special_price_exempt": special_price_exempt,
        "approval_triggers": {
            "below_protection_price": below_protection,
            "below_authorized_price": below_authorized,
            "negative_profit": below_profit,
            "below_authorized_margin": below_margin,
            "below_hard_floor": below_hard_floor,
        },
        "warnings": warnings,
    }


async def price_summary(session: AsyncSession, sku_id: int) -> dict:
    """SKU 价格概览：生效成本 + 全部价格规则，供价格中心页面展示。"""
    sku = await session.get(Sku, sku_id)
    if sku is None or sku.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "SKU 不存在", 404)
    product = await session.get(Product, sku.product_id)
    cost = await get_effective_cost(session, sku_id)
    rules = (
        await session.execute(
            select(PriceRule).where(PriceRule.sku_id == sku_id).order_by(PriceRule.id.asc())
        )
    ).scalars().all()
    return {
        "sku": {
            "id": sku.id,
            "sku_code": sku.sku_code,
            "specification": sku.specification,
            "product_name": product.name if product else None,
        },
        "cost": serialize_cost(cost, sku.sku_code) if cost else None,
        "price_rules": [serialize_price_rule(rule, sku.sku_code) for rule in rules],
    }


__all__ = [
    "calculate_price",
    "estimate_logistics",
    "find_customer_price",
    "find_price_rule",
    "get_effective_cost",
    "price_summary",
    "resolve_min_margin",
    "serialize_cost",
    "serialize_customer_price",
    "serialize_logistics_rate",
    "serialize_permission",
    "serialize_price_rule",
]
