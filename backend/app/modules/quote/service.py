"""报价业务逻辑：编号、明细快照、金额汇总、审批判定。"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import json_safe
from app.core.textfit import fit_column
from .version_lines import sku_groups, unmatched_reason
from app.core.draft_visibility import draft_reader, ensure_draft_access, private_draft
from app.core.errors import AppError, ErrorCode
from app.core.money import line_amount, exact_decimal_text
from app.core.timebase import today_business
from app.core.trade_mode import CNY, ensure_currency_allowed
from app.modules.approval.model import ApprovalDefinition, ApprovalInstance, ApprovalRecord
from app.modules.customer.model import Contact, Customer
from app.modules.opportunity.model import Opportunity, OpportunityItem
from app.modules.pricing import service as pricing_service
from app.modules.pricing.model import ExchangeRate
from app.modules.product import master as master_service
from app.modules.product.model import Product, Sku
from app.modules.quote.model import (
    PRICING_BASIS_ACTUAL_PASS_THROUGH,
    PRICING_BASIS_LABEL,
    QUOTE_STATUS_LABEL,
    Quote,
    QuoteCharge,
    QuoteItem,
    QuoteVersion,
)
from app.modules.settings import service as settings_service
from app.modules.user.model import User

ZERO = Decimal("0")

#: 运费的**费用分类码**。向客户收取的运费就是这一条 `QuoteCharge`
#: （2026-10-09 口径：不另建一套运费金额，避免两套金额都被加进总额）。
CHARGE_TYPE_LOGISTICS = "logistics"

#: 明细数量的列精度（`quote_items.quantity` 是 `Numeric(16, 3)`）。
QUANTITY_SCALE = Decimal("0.001")


def normalized_quantity(quantity: Decimal | None) -> Decimal:
    """把数量按**库列精度**（三位小数）归一后再参与计算（N01，2026-10-09 修）。

    为什么需要：`recalc_version` 的版本合计与 `serialize_item` 的明细金额，
    从前算的**不是同一个数** —— 合计拿 Python 内存里未落库的原值，
    明细拿读回来（已被列精度舍入过）的值。于是"数量 1.23456、单价 150"
    会出现明细 185.25、合计 185.18：同一张单两个数。

    入参侧已经拦住超过三位小数的数量（`QuoteItemInput.decimal_places=3`），
    这里再归一一次是**第二道保险**：任何绕过 schema 的写入路径（脚本、导入、
    将来新增的入口）都不会再造成"两个数对不上"。

    用 `ROUND_HALF_UP` 与 PostgreSQL 的 `numeric` 舍入保持一致，
    避免 Python 默认的银行家舍入（ROUND_HALF_EVEN）造成新的错位。
    """
    if quantity is None:
        return ZERO
    return Decimal(quantity).quantize(QUANTITY_SCALE, rounding=ROUND_HALF_UP)


def is_logistics_charge(charge: "QuoteCharge | dict | None") -> bool:
    """这条费用是不是"向客户收取的运费"。

    ⚠️ 只认分类码，**不按说明文字里含"运费"去识别**（口径明确要求）：
    说明是自由文本，写成"宁波到苏州运费"或"物流费"都不该改变金额归属，
    反过来把一句别的费用写成含"运费"的字样也不该被算成运费。
    折扣行永远不算运费（`is_discount=True` 走折扣那一档，折扣在库里是负数）。

    入参既接受 ORM 对象，也接受 `serialize_charge` 出来的**快照 dict**
    （2026-10-14 加）：改费用时"改之前"的样子只有快照还留着 ——
    原来把**同一个已被 setattr 改过**的对象当 before 传进来，判据形同虚设。
    """
    if charge is None:
        return False
    if isinstance(charge, dict):
        return bool(
            not charge.get("is_discount")
            and (charge.get("charge_type") or "").strip().lower() == CHARGE_TYPE_LOGISTICS
        )
    return (
        not charge.is_discount
        and (charge.charge_type or "").strip().lower() == CHARGE_TYPE_LOGISTICS
    )


async def ensure_charge_change_allowed(
    version: QuoteVersion, *, before: "QuoteCharge | dict | None", after: "QuoteCharge | dict | None"
) -> None:
    """改附加费用的闸：锁版之后**只放行运费**（主人 2026-10-12 拍板，方案 A+B）。

    ## 要解决的那个死胡同

    运费是在「附加费用」里加的，而这个入口**只在草稿开放**；正式发送又硬性要求
    运费已确认。于是"报批时还没问准运费"的单子被两道闸夹住：

        提交审批 →（审批**不校验运费**）→ 通过 → 版本锁死 → 发送时才发现缺运费
        → 撤回也救不了（撤回只对「审批中」有效）

    唯一的出路是"新建版本 + 补运费 + 重走一遍审批"，而新建版本会把
    `approval_status` 重置成 `not_submitted` —— 一次重批就这么来的。

    ## 为什么锁版之后可以放行运费（判据，别顺手放宽）

    - **运费是代收代付**，不进产品价与利润：新报价口径下 `item_unit_product_cost`
      取 `includes_freight=False`，底价与利润率判定**只用商品成本**；
    - 审批分档用的是 `total_amount`（含运费），而**批的时候运费还是 0**
      （这正是卡住的原因），所以档位本来就是按"不含运费"定的 ——
      事后补运费**不会**追溯改变已定的档位，**不需要重审**（已确认口径）；
    - 补完之后旧版仍能走「标记已发送 → 客户接受 → 转订单」，
      所以这一放行真的能把死胡同解开，而不是让人再绕一圈。

    ⚠️ **只放行运费**：折扣/税费/服务费在锁版后仍然一律拒绝。那些属于"批过的
    总额能被事后改动"，会让审批白做 —— 它们没有"代收代付、不进产品价"这个性质。
    判据必须同时看**改之前**和**改之后**：把一条运费改成"服务费"同样被拒。
    ⚠️ **`before` 必须是"改之前"的样子**（2026-10-14 审查修）。
    调用方原来把**同一个已经被 `setattr` 改过**的对象当 before 传进来，
    于是第一道校验恒真、成了死判据 —— 表面上"两边都看了"，实际只看了一边。
    现在允许传 `serialize_charge` 的快照 dict，调用方在赋值前取一份即可。

    ## 和"标记已发送"的先后

    已发送（`sent_at` 有值）时，改动意味着"客户手里那份文件和你系统里的不一致"，
    所以放行成功后**必须重新登记一次发送**（把 `sent_at` 清掉），否则台账上是
    "发过一版、内容是旧的"。前端会说明这一点。
    """
    if version.accepted_at is not None:
        raise AppError(
            ErrorCode.QUOTE_VERSION_LOCKED,
            "客户已接受这版报价。要调整费用，请新建报价版本并请客户重新确认。",
            422,
        )
    # ⚠️ **没锁版就直接放行**（`ensure_version_editable` 的判据，保持一处口径）：
    # 草稿态什么都能改，这道闸只管锁版之后的例外。少了这一句会把草稿也拦下 ——
    # 我第一版就漏了，实测"草稿态加折扣"被拒（消息还是"已提交审批或已发送"，
    # 而那个版本其实是 `not_submitted`，排查时很误导）。
    if not (version.approval_status in ("pending", "approved") or version.sent_at is not None):
        return
    if not (before is None or is_logistics_charge(before)):
        raise AppError(
            ErrorCode.QUOTE_VERSION_LOCKED,
            "该版本已提交审批或已发送，只有「物流」类附加费用可以补填或修改"
            "（运费代收代付、不进产品价，补齐不需要重新审批）；"
            "其他费用与优惠要改动请新建版本。",
            422,
        )
    if not (after is None or is_logistics_charge(after)):
        raise AppError(
            ErrorCode.QUOTE_VERSION_LOCKED,
            "该版本已提交审批或已发送，附加费用不能再改成别的分类（只有运费能补填）——"
            "改分类等于把批过的总额换成另一种费用，那是一笔新的钱，请新建版本。",
            422,
        )
    # ⚠️ **两条校验都过了才动状态**（这一行必须在两个 `raise` 之后）。
    #
    # 我第一版把清空写在校验**之前**，于是**一次被拒绝的改动也会把 `sent_at` 清掉** ——
    # 函数虽然抛了异常，但对象上的改动已经落在会话里，随后照样 flush 进库。
    # 实测后果：一个"想改服务费、被正确拒绝"的请求，把这条报价变成"没发送过"，
    # 前端从"登记再次发送"退回"标记已发送"，而客户手里明明有那份文件。
    # **校验失败时不许留下任何副作用** —— 顺序就是这条规则本身。
    if version.sent_at is not None:
        # 见 docstring 最后一段：客户手里那份文件已经印了旧的运费，
        # 改完必须重新登记发送，不能留着"已发送"的状态。
        version.sent_at = None


async def ensure_single_logistics_charge(
    session: AsyncSession, *, version_id: int, keep_id: int | None
) -> None:
    """一个版本**最多一条运费** —— 多出来的那条会被静默累加进总额，必须在写入前拦住。

    ## 为什么要这道闸（2026-10-14 从演示库的一张真单据上查出来的）

    报价 V3 先被随手填了一条 **1 元**运费（没写说明），隔天要录真实运费时，
    那一版已经审批通过 —— 界面上只有「补填运费」一个入口（没有"改"、也看不到"删"），
    于是业务员**又加了一条 80 元**。汇总公式把**所有** `logistics` 条目相加
    （见 `recalc_version`），版本总额于是变成 货款 500 + 1 + 80 = 581，
    而实际运费只有 80 —— 多算 1 元；两条还并排躺在「附加费用」里，看不出哪条是废的。
    更早转出的订单冻住的是 1 元那一版，于是「订单 501 / 报价 581」两个数一起出现。

    这不是"改错了"，是**没有一道闸阻止重复录入**、界面又只给了"加"这一个动作。

    ## 判据（只留这一份，别在路由里各写一遍）

    同一版本里，**非折扣**的 `logistics` 条目最多一条。要改金额请改那一条
    （`PATCH /quote-charges/{id}`），不要再新增。

    - `keep_id`：**正在变更的那一条**（新增传 `None`）—— 它自己不算"已经有一条"。
      这样"改运费"不会被自己挡住；而库里历史遗留的两条（演示库那单就是），
      仍然可以逐条改掉、删掉，修复路径不会被这道闸堵死。
    - 认的是**分类码**，与 `is_logistics_charge` 同一口径：说明文字里写"运费"不算数。
    - SQL 里做同样的归一（`lower(trim(...))`）：`charge_type` 可空，NULL 不参与匹配。
    """
    stmt = (
        select(QuoteCharge.id, QuoteCharge.amount, QuoteCharge.description)
        .where(QuoteCharge.quote_version_id == version_id)
        .where(QuoteCharge.is_discount.is_(False))
        .where(func.lower(func.trim(QuoteCharge.charge_type)) == CHARGE_TYPE_LOGISTICS)
    )
    if keep_id is not None:
        stmt = stmt.where(QuoteCharge.id != keep_id)
    rows = (await session.execute(stmt)).all()
    if not rows:
        return
    existing = rows[0]
    where = f"（说明：{existing.description}）" if existing.description else ""
    raise AppError(
        ErrorCode.DUPLICATE,
        f"这个报价版本已经有一条运费 ¥{existing.amount:.2f}{where}。"
        "一个版本只能有一条运费 —— 请直接改那一条，不要再新增。"
        "多条运费会各自累加进总额，看起来像「多收了一笔」。",
        409,
    )


DISTRIBUTION_TERMS = "商品单价已含基础运费，偏远地区附加运费另计。"
DISTRIBUTION_CONFLICT = "分销单价已含基础运费，请先删除单列的客户运费，再核对每款商品的含运单价"


def has_customer_freight(charges):
    return any(is_logistics_charge(c) and (c.amount != ZERO or c.freight_payer == "customer")
               for c in charges)


def ensure_distribution_freight(charges):
    if has_customer_freight(charges):
        raise AppError(ErrorCode.PARAM_ERROR, DISTRIBUTION_CONFLICT, 422)


COMPANY_DELIVERY_TERMS = "运费由本公司承担，客户无需另付运费。"


def mark_logistics_confirmed(charge: QuoteCharge, *, at: datetime | None = None) -> None:
    """把这条费用标成"运费已由业务确认"；不是物流费用则清空确认时刻。

    报价送审可暂不填运费，显式保存的金额记作已确认。
    金额列本身分不出"没填"和"明确是零运费"（都是 0），所以另记一个确认时刻。

    - 是物流费用 → 打上确认时刻。**每次经接口保存都重新打一次**：改的是
      "已确认的实际运费"这个事实本身，拿改动前的时刻去背书改动后的金额是错的。
    - 不是物流费用（含折扣、或从物流改成了别的分类）→ 清空。留着旧的确认时刻
      会让一条**已经不是运费**的费用继续被当成"已确认的运费"，进而把正式发送放过去。
    """
    if not is_logistics_charge(charge) or charge.freight_payer != "company":
        charge.company_freight = None
    if is_logistics_charge(charge):
        if charge.freight_payer == "company" and charge.amount != ZERO:
            raise AppError(ErrorCode.PARAM_ERROR, "公司承担运费时，向客户计收运费应为 0", 422)
        if charge.freight_payer == "customer" and not (charge.amount and charge.amount > ZERO):
            raise AppError(ErrorCode.PARAM_ERROR, "客户承担运费时，请填写向客户代收的金额", 422)
        charge.logistics_confirmed_at = at or datetime.now(UTC)
    else:
        charge.freight_payer = None
        charge.logistics_confirmed_at = None


def quote_is_expired(valid_until, *, today=None) -> bool:
    """A quote is expired only after its inclusive valid-through date.

    §9.10 复审：默认的"今天"取**业务日期**（北京时间），原来取 UTC 日期 ——
    北京时间 10-07 01:00 时 UTC 还停在 10-06，于是"有效期到 10-06"的报价
    被判成"没过期"，正式发送照放（那 8 小时里操作与展示各说各话）。
    """
    if valid_until is None:
        return False
    return valid_until < (today or today_business())


def _f(value: Decimal | None) -> Decimal | None:
    """序列化总闸：保留 Decimal 原值（float→Decimal 专项批2）。

    从前转 float，16 位边界在出口丢一分；现在 JSON 出口（core/jsonio）按
    原值渲染精确数字，这里原样透传。纯比率字段（利润率等）按 Q3 口径在
    各自位置显式 float，不参与金额链。
    """
    return value


#: 报价明细里**属于公司内部成本口径**的字段：无 `price:manage` 的操作人不该拿到。
#:
#: 为什么连**利润**也要一起隐（issue #5）：报价 100、利润 80 就能反推出成本 20 ——
#: 只隐成本等于没隐。底价快照同理（它是由成本推出来的）。
#: 查价接口早已按 `price:manage` 隐藏成本，这里是让**所有读出口**与它同一口径。
_COST_ONLY_ITEM_FIELDS = (
    "cost_snapshot",
    "package_cost_snapshot",
    "logistics_cost_snapshot",
    "standard_price_snapshot",
    "recommended_price_snapshot",
    "minimum_price_snapshot",
    "profit_snapshot",
    "profit_rate_snapshot",
)

#: `approval_reason` 里出现这些词，说明它**带了底价/成本推导出来的数字**，无 `price:manage`
#: 时必须整句换成"报价超出价格权限，需要审批"。
#
# ⚠️ 2026-10-14 审查修：这里原来只有 ("最低允许价", "利润率", "毛利率")，
# 而**同一个函数里写出来的文案还有两种说法**：
#   - 定制项那条写的是「低于**最低保护价** ¥120.00（成本 ¥…×(1+…))」—— 不含上面任一词，
#     于是**底价与成本原样下发**给只有 `quote:view` 的销售；
#     实测：`定制项报价 ¥100.00（折人民币）低于最低保护价 ¥120.00（含定制项保护价）`
#     在 hide=True 时**没有**被脱敏。
#   - 普通那条 `报价 … 低于最低允许价 ¥…，利润率 …%` 之所以看着"没事"，是因为它
#     **恰好**还含"利润率"三个字撞上了 —— 判据并没真正生效，改一个字就会漏。
# 所以判据不能靠"记得把这几个词抄全"，而是**把底价类说法都列进来**。
# 判据只有这一处；将来新增文案若带 ¥ 数字，都应含下列任一词（或在 `check_output_criteria`
# 里被点名）。
_FLOOR_TERMS = (
    "最低允许价",
    "最低保护价",
    "保护价",
    "成本价",
    "利润率",
    "毛利率",
)

#: `price_source` 取这个值时，说明这条明细的成本是**业务员自己填的人工核价成本**
#: （定制项，`_build_custom_item_snapshot` 落的就是它）——那是操作人自己的输入，
#: 不是公司内部成本，隐了就没法编辑定制项。主人 2026-10-10 拍板：这一种不隐。
_SELF_ENTERED_COST_SOURCE = "custom_manual"


def serialize_item(item: QuoteItem, *, can_see_cost: bool = True) -> dict:
    """一条报价明细。

    `can_see_cost=False`（无 `price:manage`）时，**公司内部成本口径**的字段置空，
    包含由成本推出的利润/底价（否则能反推成本）。
    例外：`price_source='custom_manual'` 的人工核价成本是操作人自己的输入，照常返回。
    """
    # 无权限时默认全隐；`custom_manual` 只**放行成本本身**（业务员自己的输入），
    # 利润/底价不跟着放行 —— 它们由成本推出，放行等于把成本又泄回去。
    hide = not can_see_cost
    own_cost_only = hide and (item.price_source or "") == _SELF_ENTERED_COST_SOURCE
    data = {
        "id": item.id,
        "quote_version_id": item.quote_version_id,
        "opportunity_item_id": item.opportunity_item_id,
        "sku_id": item.sku_id,
        "sku_code": item.sku_code_snapshot,
        "fulfillment_sku_id": item.fulfillment_sku_id,
        "fulfillment_sku_code": item.fulfillment_sku_code,
        "sku_name": item.sku_name_snapshot,
        # 定制项（场景09）：sku_id 为空时靠这两栏说明"对着哪条需求报的价"
        "inquiry_id": item.inquiry_id,
        "inquiry_no": item.inquiry_no_snapshot,
        "is_custom": item.sku_id is None,
        "specification": item.spec_snapshot,
        "quantity": _f(item.quantity),
        "quantity_exact": format(item.quantity, "f"),
        "cost_snapshot": _f(item.cost_snapshot),
        "cost_snapshot_exact": str(item.cost_snapshot) if item.cost_snapshot is not None else None,
        "package_cost_snapshot": _f(item.package_cost_snapshot),
        "package_cost_snapshot_exact": str(item.package_cost_snapshot) if item.package_cost_snapshot is not None else None,
        "logistics_cost_snapshot": _f(item.logistics_cost_snapshot),
        "logistics_cost_snapshot_exact": str(item.logistics_cost_snapshot) if item.logistics_cost_snapshot is not None else None,
        "standard_price_snapshot": _f(item.standard_price_snapshot),
        "standard_price_snapshot_exact": str(item.standard_price_snapshot) if item.standard_price_snapshot is not None else None,
        "recommended_price_snapshot": _f(item.recommended_price_snapshot),
        "recommended_price_snapshot_exact": str(item.recommended_price_snapshot) if item.recommended_price_snapshot is not None else None,
        "minimum_price_snapshot": _f(item.minimum_price_snapshot),
        "minimum_price_snapshot_exact": str(item.minimum_price_snapshot) if item.minimum_price_snapshot is not None else None,
        "price_source": item.price_source,
        "customer_level_snapshot": item.customer_level_snapshot,
        # §8.14：这条明细按哪一版 SKU 主数据算的（空＝当时还没有确认记录）
        "master_version_no": item.master_version_no,
        "quoted_price": _f(item.quoted_price),
        "quoted_price_exact": str(item.quoted_price) if item.quoted_price is not None else None,
        "amount": _f(line_amount(item.quantity, item.quoted_price)),
        "amount_exact": str(line_amount(item.quantity, item.quoted_price)),
        "profit_snapshot": _f(item.profit_snapshot),
        "profit_snapshot_exact": str(item.profit_snapshot) if item.profit_snapshot is not None else None,
        "profit_rate_snapshot": (
            float(item.profit_rate_snapshot) if item.profit_rate_snapshot is not None else None
        ),  # 纯比率输出保留 float（Q3）；前端对其做 *100/toFixed
        "approval_required": item.approval_required,
        "approval_reason": (
            "报价超出价格权限，需要审批" if hide and item.approval_reason
            and any(term in item.approval_reason for term in _FLOOR_TERMS)
            else item.approval_reason
        ),
        "remark": item.remark,
    }
    if hide:
        for field in _COST_ONLY_ITEM_FIELDS:
            if own_cost_only and field == "cost_snapshot":
                continue  # 业务员自己填的人工核价成本：照常回填，否则定制项没法编辑
            data[field] = None
            # 精确字符串键与数值键同口径隐掉，否则成为反推成本的新泄漏口
            if f"{field}_exact" in data:
                data[f"{field}_exact"] = None
        if own_cost_only:
            # 包装/运费成本不是他的输入（系统按 SKU 算的），一并隐掉，
            # 免得从"成本 120 里含包装 5"这种拆分再反推内部口径
            data["package_cost_snapshot"] = None
            data["logistics_cost_snapshot"] = None
            data["package_cost_snapshot_exact"] = None
            data["logistics_cost_snapshot_exact"] = None
    return data


def quote_charge_freight_payer(charge: QuoteCharge) -> str | None:
    if not is_logistics_charge(charge) or charge.logistics_confirmed_at is None:
        return None
    if charge.freight_payer:
        return charge.freight_payer
    # 沿用旧报价表单的口径：已确认零运费代表公司承担。
    if charge.amount is None or charge.amount < ZERO:
        return None
    return "customer" if charge.amount > ZERO else "company"


def order_freight_reason(charges: list[QuoteCharge]) -> str | None:
    """正式下单前必须有明确运费。报价审批仍允许先送审、后补运费。"""
    logistics = [c for c in charges if is_logistics_charge(c)]
    if not logistics:
        return "下单前请选择运费承担方并填写运费"
    for charge in logistics:
        payer = quote_charge_freight_payer(charge)
        if payer == "customer":
            if charge.amount is None or charge.amount <= ZERO:
                return "请填写客户承担的运费金额"
        elif payer == "company":
            if charge.amount != ZERO:
                return "公司承担运费时，向客户计收运费应为 0"
            if charge.company_freight is None or charge.company_freight < ZERO:
                return "请填写公司承担的运费，无运费请填 0"
        else:
            return "下单前请确认运费承担方和金额"
    return None


def internal_freight_info(charges: list[QuoteCharge]) -> dict:
    """仅用于内部报价和下单预览，客户另付金额仍使用原有报价计算结果。"""
    rows = [(quote_charge_freight_payer(c), c) for c in charges if is_logistics_charge(c)]
    payers = {payer for payer, _ in rows}
    estimates = [c.company_freight for payer, c in rows if payer == "company"]
    label = {
        frozenset(["customer"]): "客户承担",
        frozenset(["company"]): "公司承担",
        frozenset(["customer", "company"]): "公司和客户分别承担",
    }.get(frozenset(payers), "待确认" if rows else "未填写")
    return {
        "payer": label,
        "has_company": bool(estimates),
        "company_estimate": format(sum(estimates, Decimal(0)), ".2f")
        if estimates and None not in estimates else None,
    }


def serialize_charge(charge: QuoteCharge, *, internal: bool = False) -> dict:
    is_logistics = is_logistics_charge(charge)
    data = {
        "id": charge.id,
        "charge_type": charge.charge_type,
        "description": charge.description,
        "amount": _f(charge.amount),
        "amount_exact": str(charge.amount) if charge.amount is not None else None,
        "is_discount": charge.is_discount,
        "sort_no": charge.sort_no,
        "is_logistics": is_logistics,
        # 运费是否已被业务确认（金额为 0 不等于"已确认零运费"）：
        # 前端据此把"未填写"和"确认零运费"显示成两种状态。
        "logistics_confirmed_at": (
            charge.logistics_confirmed_at.isoformat()
            if charge.logistics_confirmed_at
            else None
        ),
    }
    if internal and is_logistics and charge.freight_payer == "company" and charge.company_freight is not None:
        data["company_freight"] = format(charge.company_freight, ".2f")
    payer = quote_charge_freight_payer(charge)
    if payer:
        data["freight_payer_code"] = payer
        data["freight_payer"] = "客户承担" if payer == "customer" else "公司承担"
    return data


def amount_summary(version: QuoteVersion) -> dict:
    """金额汇总的**唯一一份公式**（页面、对客文件、订单共用，别在前端再算一遍）。

    口径（2026-10-09 运费分离）：

        产品货款   = Σ(产品单价 × 数量)          → `subtotal_amount`
        运费       = 物流费用条目合计             → `logistics_amount`
        其他费用   = 非物流、非折扣的费用合计      → `other_charge_amount`
        优惠       = 折扣（**库里是负数**，保持这个约定）
        应付合计   = 货款 + 运费 + 其他费用 + 优惠  → `total_amount`

    ⚠️ `total_amount` **已经含**运费与其他费用，任何人都不许再把它加上一遍。
    `charge_amount == logistics_amount + other_charge_amount` 是恒等式：
    拆的是同一笔钱，不是又加了一笔。
    """
    from .tax import tax_values
    return {
        **tax_values(version),
        "goods_amount": _f(version.subtotal_amount),
        "goods_amount_exact": format(version.subtotal_amount or ZERO, "f"),
        "logistics_amount_exact": format(version.logistics_amount or ZERO, "f"),
        "other_charge_amount_exact": format(version.other_charge_amount or ZERO, "f"),
        "discount_amount_exact": format(version.discount_amount or ZERO, "f"),
        "net_charge_amount_exact": format((version.charge_amount or ZERO) + (version.discount_amount or ZERO), "f"),
        "logistics_amount": _f(version.logistics_amount),
        "other_charge_amount": _f(version.other_charge_amount),
        "charge_amount": _f(version.charge_amount),
        "discount_amount": _f(version.discount_amount),
        "total_amount": _f(version.total_amount),
        "currency": version.currency,
        # 单一口径（2026-10-09 统一）：一律"产品价不含运费、运费代收代付"。
        # 从前这里 `or PRICING_BASIS_LEGACY` 兜底，会把口径未知的行**当成含运费**，
        # 与统一后的实际算法相反 —— 改为按新口径兜底，兜底值只影响标签、不影响取数。
        "pricing_basis": version.pricing_basis or PRICING_BASIS_ACTUAL_PASS_THROUGH,
        "pricing_basis_label": "单价含基础运费" if version.distribution_pricing else PRICING_BASIS_LABEL.get(
            version.pricing_basis or PRICING_BASIS_ACTUAL_PASS_THROUGH, ""
        ),
    }


def serialize_version(version: QuoteVersion, items_total_profit: Decimal | None = None) -> dict:
    from .tax import tax_values
    return {
        **tax_values(version),
        "id": version.id,
        "quote_id": version.quote_id,
        "version_no": version.version_no,
        "subtotal_amount": _f(version.subtotal_amount),
        "charge_amount": _f(version.charge_amount),
        "discount_amount": _f(version.discount_amount),
        "total_amount": _f(version.total_amount),
        "total_amount_exact": str(version.total_amount) if version.total_amount is not None else None,
        # 金额拆分（2026-10-09 运费分离）：运费从"附加费用"里单列出来。
        # ⚠️ 这三列都**已经含在** `total_amount` 里了，前端只能拿来分项展示，
        # 不要再加到总额上。恒等式：charge_amount == logistics + other_charge。
        "logistics_amount": _f(version.logistics_amount),
        "other_charge_amount": _f(version.other_charge_amount),
        # 本版的产品核价口径。**单一口径**（2026-10-09 统一）：
        # actual_pass_through = 产品价不含运费、运费原额代收代付。不再有 legacy 分支。
        "pricing_basis": version.pricing_basis or PRICING_BASIS_ACTUAL_PASS_THROUGH,
        "pricing_basis_label": "单价含基础运费" if version.distribution_pricing else PRICING_BASIS_LABEL.get(
            version.pricing_basis or PRICING_BASIS_ACTUAL_PASS_THROUGH, ""
        ),
        "currency": version.currency,
        # §8.7：**本版**对客有效期的快照（PDF / BizDoc 读的是它，不是主单）。
        # 单独输出是必要的：主单的 `valid_until` 与它快照是两个字段，
        # 页面上要能看出"版本入口改了有效期之后，快照跟着走了没有"。
        "valid_until_snapshot": version.valid_until_snapshot,
        "payment_terms": version.payment_terms,
        "distribution_pricing": bool(version.distribution_pricing),
        "delivery_terms": version.delivery_terms,
        "remark": version.remark,
        "approval_status": version.approval_status,
        "approval_required": version.approval_required,
        "created_at": version.created_at,
        "submitted_at": version.submitted_at,
        "approved_at": version.approved_at,
        "sent_at": version.sent_at,
        "accepted_at": version.accepted_at,
        "declined_at": version.declined_at,
        "total_profit": _f(items_total_profit),
    }


def serialize_quote(
    quote: Quote,
    *,
    version: QuoteVersion | None = None,
    customer_name: str | None = None,
    owner_name: str | None = None,
    opportunity_title: str | None = None,
) -> dict:
    return {
        "id": quote.id,
        "quote_no": quote.quote_no,
        "opportunity_id": quote.opportunity_id,
        "opportunity_title": opportunity_title,
        "customer_id": quote.customer_id,
        "customer_name": customer_name,
        "contact_id": quote.contact_id,
        "owner_id": quote.owner_id,
        "owner_name": owner_name,
        "status": quote.status,
        "status_label": QUOTE_STATUS_LABEL.get(quote.status, quote.status),
        "current_version_id": quote.current_version_id,
        "distribution_pricing": bool(version and version.distribution_pricing),
        "current_version_no": version.version_no if version else None,
        "current_version_amount": _f(version.total_amount) if version else None,
        "current_version_amount_exact": str(version.total_amount) if version and version.total_amount is not None else None,
        # 币种跟着金额一起给（第九批 §9.9）：前端不能假设是人民币。
        # 没有当前版本时给 null，由前端提示"币种待核实"。
        "currency": version.currency if version else None,
        "approval_status": version.approval_status if version else None,
        "approval_required": version.approval_required if version else False,
        "valid_until": quote.valid_until,
        "created_at": quote.created_at,
        "updated_at": quote.updated_at,
    }


async def generate_quote_no(session: AsyncSession) -> str:
    """按「编号规则」取报价单号（PRD §2.6）。

    原来的实现是 `count(*)+1`：删掉历史单会重号，并发还会撞。
    现在走 `settings/numbering.py` 的行锁计数器，默认格式与原来一致
    （`Q` + YYYYMMDD + 4 位流水），但保证唯一且并发安全。

    `generate_for` 会自动带上"号已被占用就跳过 + 从库里最大号播种"，
    计数器与已发布号脱节时能自愈（详见 numbering.py 的说明）。
    """
    from app.modules.settings import numbering

    return await numbering.generate_for(session, "quote", model=Quote, column=Quote.quote_no)


async def get_quote_or_404(session: AsyncSession, quote_id: int) -> Quote:
    quote = await session.get(Quote, quote_id)
    if quote is None or quote.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, "报价单不存在", 404)
    return quote


def archive_removed():
    # 保留原报价及版本供订单追溯，删除事件只移除列表入口并禁止再次操作。
    from app.core.audit import AuditLog
    return select(AuditLog.id).where(
        AuditLog.business_type == "quote", AuditLog.business_id == Quote.id,
        AuditLog.action == "archive_delete",
    ).correlate(Quote).exists()


async def get_visible_quote(
    session: AsyncSession, user, quote_id: int, *, for_update: bool = False
) -> Quote:
    """取报价并校验数据范围（列表按 owner_id 过滤，详情此前没校验）。"""
    from app.core.data_scope import ensure_in_scope

    if for_update:
        # 统一按商机 → 报价 → 版本加锁，与确认成交入口保持一致。
        # 正式发送会推进商机，反向加锁会与确认成交形成死锁。
        initial = await get_quote_or_404(session, quote_id)
        if not await ensure_draft_access(session, Quote, initial.id, user.id):
            await ensure_in_scope(session, user, owner_id=initial.owner_id, label="报价单")
        if initial.opportunity_id:
            await session.execute(select(Opportunity).where(
                Opportunity.id == initial.opportunity_id
            ).with_for_update())
        quote = (await session.execute(select(Quote).where(Quote.id == quote_id)
                 .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if quote is not None and quote.in_archive and await session.scalar(
            select(Quote.id).where(Quote.id == quote_id, archive_removed())
        ):
            raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该归档报价已删除，仅可追溯", 409)
        if quote is None or quote.deleted_at is not None:
            raise AppError(ErrorCode.NOT_FOUND, "报价单不存在", 404)
    else:
        quote = await get_quote_or_404(session, quote_id)
    if not await ensure_draft_access(session, Quote, quote.id, user.id):
        await ensure_in_scope(session, user, owner_id=quote.owner_id, label="报价单")
    return quote


async def get_version_or_404(session: AsyncSession, version_id: int) -> QuoteVersion:
    version = await session.get(QuoteVersion, version_id)
    if version is None:
        raise AppError(ErrorCode.NOT_FOUND, "报价版本不存在", 404)
    return version


async def get_visible_version(
    session: AsyncSession, user, version_id: int, *, for_update: bool = False
) -> QuoteVersion:
    """取报价版本并校验其所属报价在数据范围内（版本自己没有负责人）。"""
    version = await get_version_or_404(session, version_id)
    quote = await get_visible_quote(session, user, version.quote_id, for_update=for_update)
    if for_update:
        # 先锁单据再锁版本；锁等待结束后重读，不能按等待前的状态执行。
        version = (await session.execute(select(QuoteVersion).where(QuoteVersion.id == version_id)
                   .with_for_update().execution_options(populate_existing=True))).scalar_one()
    creator_id = version.created_by or quote.created_by or quote.owner_id
    if version.approval_status == "not_submitted" and version.sent_at is None and creator_id != user.id:
        # 2026-12-07 主人选 A：未提交版本的可见范围跟着报价单走（负责人、跟进人也算自己人），
        # 这里必须用同一套判定，否则列表里能看到、点进去却 404。
        allowed = await session.scalar(
            select(draft_reader(QuoteVersion, user.id)).where(QuoteVersion.id == version_id)
        )
        if not allowed:
            raise AppError(ErrorCode.NOT_FOUND, "报价版本不存在", 404)
    return version


async def ensure_version_editable(version: QuoteVersion) -> None:
    """已发送或已审批通过的版本不可原地修改（总设计文档 §5.8）。"""
    if version.approval_status in ("pending", "approved") or version.sent_at is not None:
        raise AppError(
            ErrorCode.QUOTE_VERSION_LOCKED,
            "该版本已提交审批或已发送，请新建版本再修改",
            422,
        )


async def reload_locked_child(
    session: AsyncSession,
    model,
    row_id: int,
    *,
    version_id: int,
    label: str,
):
    """抢到版本锁之后，**强制重读**这一条子行（明细 / 附加费用）。

    为什么要单独一个函数（第二轮审查 P1，2026-10-12）：

    端点必须按 id 读一次子行才知道它属于哪个版本，而那一读发生在**锁之前**
    （锁的粒度是"报价单 + 版本"）。两次读之间另一个会话完全可能已经改掉这条子行
    —— 典型场景是一条 +100 的费用被并发的第一个请求改成了 −100 的优惠，
    第二个请求只改说明、沿用自己手里的旧对象重算，于是

        货款 1000 + 旧值 100 = 1100（正确应为 900）

    会话是 `expire_on_commit=False` 的，锁后普通重查会命中身份映射里的旧实例，
    什么也刷新不了；`recalc_version` 的 SELECT 也一样拿旧值（同样不刷新）。
    所以**必须** `populate_existing=True`。

    子行在等待锁期间被删掉、或不再属于这一版时按"不存在"处理（404），
    不能让调用方拿着一条已经不属于这里的记录继续写。
    """
    row = (
        await session.execute(
            select(model)
            .where(model.id == row_id)
            .execution_options(populate_existing=True)
        )
    ).scalars().first()
    if row is None or getattr(row, "quote_version_id", None) != version_id:
        raise AppError(ErrorCode.NOT_FOUND, f"{label}不存在", 404)
    return row


async def resolve_exchange_rate(
    session: AsyncSession, currency: str | None
) -> tuple[Decimal | None, str | None]:
    """取该币种对本币（CNY）的**当前已生效**汇率，用于报价版本快照（02-ER §11）。

    内贸（CNY/空）不需要汇率，直接返回 (None, None)。
    找不到汇率时返回 (None, 说明)，由调用方决定是报错还是提示——
    不静默按 1:1 处理，否则外贸报价会悄悄算错一个数量级。

    ⚠️ **必须排除未来才生效的汇率**（第十一批 11.4）：汇率是时点数据，维护时
    允许"提前录一条 2030 年生效的"。原实现只按 `effective_at` 倒序取最新一条，
    于是那条 2030 年的会被**今天的报价**用上（实测：今天生效 7、2030 年 99，
    报价快照存的是 99），而且来源会显示成那条未来记录 —— 报价当场就错了。
    正确口径：在**报价时刻已经生效**的记录里取最新一条。
    """
    code = (currency or "CNY").upper()
    if code == "CNY":
        return None, None
    now = datetime.now(UTC)
    row = (
        await session.execute(
            select(ExchangeRate)
            .where(
                ExchangeRate.quote_currency == code,
                ExchangeRate.base_currency == "CNY",
                ExchangeRate.effective_at <= now,
            )
            .order_by(ExchangeRate.effective_at.desc(), ExchangeRate.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if row is None:
        # 区分"一条都没有"与"只有未来才生效的"：后者要让人知道是**时间**没到，
        # 而不是"没维护"——否则会去重复录一条，或者以为系统坏了。
        pending = (
            await session.execute(
                select(ExchangeRate.effective_at)
                .where(
                    ExchangeRate.quote_currency == code,
                    ExchangeRate.base_currency == "CNY",
                    ExchangeRate.effective_at > now,
                )
                .order_by(ExchangeRate.effective_at.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if pending is not None:
            return (
                None,
                f"币种 {code} 只有一条 {pending:%Y-%m-%d %H:%M} 才生效的汇率，"
                "现在还没有生效的汇率；请维护一条当前生效的，或等它生效后再报价",
            )
        # ⚠️ 这句从前是"请先在价格中心维护汇率后再报外币价" ——
        # 而价格中心**没有汇率页**（后端有接口、前端 0 引用），等于把用户
        # 指到一个不存在的界面。主人 2026-10-12 定稿：汇率不做、外币一律拒绝，
        # 所以这里如实说"本系统不做外币"，并给出走得通的出路。
        return None, (
            f"币种 {code} 没有汇率记录，而本系统**不做外币业务**"
            f"（没有汇率维护入口，也不打算做）。请把币种改回人民币（CNY）"
            f"重新报价；这一版如果本来就是人民币，请检查是不是被误改成了 {code}。"
        )
    return row.rate, row.source or "手工维护"


async def apply_exchange_rate_snapshot(
    session: AsyncSession, version: QuoteVersion, *, currency: str | None, explicit_rate: Decimal | None
) -> str | None:
    """把币种与汇率快照写进报价版本，返回提示信息（无则 None）。"""
    code = (currency or version.currency or "CNY").upper()
    version.currency = code
    if code == "CNY":
        # 内贸：汇率快照留空，语义清晰
        version.exchange_rate_snapshot = None
        version.exchange_rate_source = None
        version.exchange_rate_time = None
        return None
    if explicit_rate is not None:
        version.exchange_rate_snapshot = explicit_rate
        version.exchange_rate_source = "手工指定"
        version.exchange_rate_time = datetime.now(UTC)
        return None
    rate, source = await resolve_exchange_rate(session, code)
    if rate is None:
        return source
    version.exchange_rate_snapshot = rate
    version.exchange_rate_source = source
    version.exchange_rate_time = datetime.now(UTC)
    return None


def convert_cny_to(
    value: Decimal | None, *, to_currency: str | None
) -> tuple[Decimal | None, str | None]:
    """把**人民币**金额折成目标币种，返回 (金额, 警告)。

    汇率表约定：`rate` 表示「1 单位目标币种 = rate 元人民币」，所以人民币 → 外币是除。

    只支持人民币：外币折算死行已拆除（主人 2026-11-24 确认本部署无外币老单、
    也不会存在外币），非 CNY 目标显式拒绝（项目规矩：非人民币明确拒绝），
    不再静默算一个看着像真的数。
    """
    target = (to_currency or "CNY").upper()
    if value is None or target == "CNY":
        return value, None
    raise AppError(
        ErrorCode.STATUS_NOT_ALLOWED,
        f"报价币种是 {target}：本系统只支持人民币，外币折算已拆除",
        400,
    )


async def require_quote_customer_contact(
    session: AsyncSession, customer_id: int, contact_id: int,
) -> Contact:
    contact = await session.get(Contact, contact_id)
    if contact is None:
        raise AppError(ErrorCode.NOT_FOUND, "所选联系人不存在，请刷新后重试", 404)
    if contact.customer_id != customer_id:
        raise AppError(ErrorCode.PARAM_ERROR, "所选联系人不属于这家客户，请重新选择", 422)
    return contact


async def create_quote(
    session: AsyncSession,
    *,
    user,
    opportunity: Opportunity | None = None,
    customer_id: int | None = None,
    contact_id: int | None = None,
    owner_id: int | None = None,
    currency: str = "CNY",
    exchange_rate: Decimal | None = None,
    valid_until=None,
    payment_terms: str | None = None,
    distribution_pricing: bool = False,
    delivery_terms: str | None = None,
    remark: str | None = None,
    enforce_opportunity: bool = False,
    unconfirmed_out: set[str] | None = None,
) -> dict:
    """按客户生成报价草稿及 V1 版本；明细由现货选品或定制需求添加。

    这段逻辑原本写在路由里；抽到 service 是为了让 Agent 工具
    （`create_quote_draft`）和 HTTP 接口共用同一套实现，
    否则两处各写一遍，改价规则时必然漂移。
    调用方负责审计与 commit。
    """
    # 业务口径闸（2026-10-08）：口径是「只做国内」时，报价币种只能是人民币。
    # 放在最前面：这一步不看任何数据、只读一个配置，最便宜，也避免"先建了壳
    # 才发现币种不允许"（报价建壳、明细、快照都在后面）。
    # 复制报价走 `source_currency`（从源版本继承）也会经过这里 —— 那是刻意的：
    # 口径变了之后，历史外币报价不该再复制出新的外币报价。
    currency = await ensure_currency_allowed(session, currency, label="报价币种")

    if opportunity is not None:
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "商机流程已停用，请选择客户创建报价", 410)

    # 客户/联系人必须存在。放在 service 而不是路由：Agent 工具
    # （`create_quote_draft`）直接调这里，绕开路由校验；漏了就会撞 FK
    # 约束报 500，而不是可读的 40401。
    from app.modules.customer import service as customer_service
    # 接住客户对象：创建版本时要把「当时的客户抬头」钉进版本快照（审查 2026-10-07）。
    customer = await customer_service.get_visible_customer(session, user, customer_id)
    channels = await customer_service.channel_flags(session, customer.id)
    if distribution_pricing and not channels["distribution"]:
        raise AppError(ErrorCode.PARAM_ERROR, "请先关联聚水潭分销商，再新建分销报价", 422)
    if not distribution_pricing and not channels["ordinary"]:
        raise AppError(ErrorCode.PARAM_ERROR, "该客户仅有分销业务，请从客户档案新建分销报价", 422)
    resolved_contact_id = contact_id or (
        opportunity.primary_contact_id if opportunity else None
    )
    contact = None
    #: 报价**之前**就该攒的提醒（`item_warnings` 要到明细循环那里才建，所以分开攒，
    #: 最后一起返回）。
    early_warnings: list[str] = []
    if resolved_contact_id is not None:
        contact = await require_quote_customer_contact(session, customer_id, resolved_contact_id)
        # 已删除的联系人：**放行但显性提醒**（主人 2026-10-09 拍板的口径）。
        #
        # 为什么不硬拦：联系人不只由人手工选，还会从**定制需求**自动带过来
        # （`inquiry.contact_id`）。如果那个人离职后被删，硬拦会让"从这条需求建报价"
        # 这条**正常业务**直接卡死，出路只有把已删联系人重新加回来（留假数据）。
        # 而报价后面本来就要人工过一遍（填明细、改价、提交审批），多一条提醒不增加负担。
        #
        # 与"主数据未确认"同一口径：**默认放行 + 如实提示**，不静默。
        # 界面已经会逐条弹 `warnings`（`QuoteListPage` 的 onSuccess）。
        if contact.deleted_at is not None:
            early_warnings.append(
                f"联系人「{contact.name}」已被删除，请确认是否仍要发给这位；"
                f"如已换人，请在报价上改选该客户的有效联系人"
            )
    contact_id = resolved_contact_id

    # 报价有效期与默认条款从系统配置读，不写死在代码里
    valid_days = int(
        await settings_service.get_number(session, "quote_valid_days", "days", 30)
    )
    default_payment = await settings_service.get_text(
        session, "default_payment_terms", "text", "款到发货"
    )
    default_delivery = await settings_service.get_text(
        session,
        "default_delivery_terms",
        "text",
        # 代码回退值**直接取自配置默认值**，不手写第二遍：
        # 从前这里是同一句话的副本，改口径时极易漏掉一处（种子脚本就漏过，
        # 见 `settings_service.DEFAULT_DELIVERY_TERMS` 的说明）。
        settings_service.DEFAULT_SETTINGS["default_delivery_terms"]["text"],
    )

    quote = Quote(
        quote_no=await generate_quote_no(session),
        opportunity_id=None,
        customer_id=customer_id,
        contact_id=contact_id or (opportunity.primary_contact_id if opportunity else None),
        owner_id=owner_id or user.id,
        status="draft",
        valid_until=valid_until
        or (today_business() + timedelta(days=valid_days)),
        created_by=user.id,
    )
    session.add(quote)
    await session.flush()

    version = QuoteVersion(
        quote_id=quote.id,
        version_no=1,
        # 新报价一律用新口径：产品单价不含运费，运费按实际金额代收代付。
        # 显式写出来而不是靠列默认值 —— 口径是业务决定，该在代码里看得见。
        pricing_basis=PRICING_BASIS_ACTUAL_PASS_THROUGH,
        payment_terms=payment_terms or default_payment,
        distribution_pricing=distribution_pricing,
        delivery_terms=DISTRIBUTION_TERMS if distribution_pricing else delivery_terms or default_delivery,
        # 抬头与有效期在这里**定格**（审查 2026-10-07 修）：出对客文件时不再实时读
        # `customers.name` / `contacts.name` / `quotes.valid_until`，否则客户改名、
        # 主单有效期改动之后，同一版本重出会印成"今天的样子"，与当初发给客户的那份对不上。
        customer_name_snapshot=customer.name if customer else None,
        contact_name_snapshot=contact.name if contact else None,
        valid_until_snapshot=quote.valid_until,
        remark=remark,
        approval_status="not_submitted",
        created_by=user.id,
        created_at=datetime.now(UTC),
    )
    session.add(version)
    await session.flush()
    quote.current_version_id = version.id

    # 汇率快照必须在生成明细之前落定：明细要按这个汇率核价（02-ER §11）
    rate_warning = await apply_exchange_rate_snapshot(
        session, version, currency=currency, explicit_rate=exchange_rate
    )
    if rate_warning:
        raise AppError(ErrorCode.PARAM_ERROR, rate_warning, 422)

    item_warnings: list[str] = []
    await session.flush()

    return {
        "quote_id": quote.id,
        "quote_no": quote.quote_no,
        "version_id": version.id,
        "currency": version.currency,
        # 外币死行拆除（主人确认无外币数据）：CNY 版本汇率快照恒 None，float 转换半截删除
        "exchange_rate_snapshot": None,
        "item_count": len(await version_items(session, version.id)),
        "total_amount": version.total_amount,
        # 先攒的（联系人已删除等）+ 明细循环里攒的，一起交出去
        "warnings": early_warnings + item_warnings,
        # ORM 对象单独挂在下划线键下给路由用。
        # **不能混在要写审计/JSON 的字段里**：Agent 工具的返回值会直接进
        # audit_logs 的 JSON 列，带 ORM 对象会 "not JSON serializable"。
        "_quote": quote,
        "_version": version,
    }


async def linked_order_id(session: AsyncSession, quote_id: int) -> int | None:
    from app.modules.order.model import SalesOrder

    return (
        await session.execute(select(SalesOrder.id).where(SalesOrder.quote_id == quote_id))
    ).scalars().first()


async def ensure_no_live_jst_submission(session: AsyncSession, quote_id: int) -> None:
    """持报价锁的写操作不能改动已提交或等待回查的聚水潭订单依据。"""
    from .jst_order_submit import CANCELLED, latest_submission

    action, _ = await latest_submission(session, quote_id)
    if action and action != CANCELLED:
        raise AppError(ErrorCode.QUOTE_VERSION_LOCKED, "报价已提交聚水潭，请先核对原订单", 409)


async def ensure_quote_voidable(session: AsyncSession, quote: Quote) -> None:
    """Shared rule for the write endpoint and read-only diagnosis."""
    if quote.status not in ("sent", "accepted"):
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "只有已发送或已接受的报价可以作废；草稿请直接删除",
            422,
        )
    await ensure_no_live_jst_submission(session, quote.id)
    order_id = await linked_order_id(session, quote.id)
    if order_id is not None:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "该报价已转成订单，不能作废。已取消的订单也保留关联记录",
            422,
        )


async def create_version(
    session: AsyncSession, *, quote: Quote, user, source_version_id: int | None = None
) -> QuoteVersion:
    """在已有报价单上新建版本：复制上一版明细与费用，旧版本原样保留。

    `source_version_id` 为空时取最新版（"再来一版"的默认语义）；
    显式传入时以该版本为准（`POST /quote-versions/{id}/copy` 要用，
    否则复制历史版本会变成"最新版明细 + 目标版明细"的叠加）。

    同样抽到 service 供 Agent 工具复用。
    """
    quote = await get_visible_quote(session, user, quote.id, for_update=True)
    from app.modules.order.service import ensure_no_active_order_for_quote

    await ensure_no_active_order_for_quote(session, quote.id, user=user)
    await ensure_no_live_jst_submission(session, quote.id)
    latest = (
        await session.execute(
            select(QuoteVersion)
            .where(QuoteVersion.quote_id == quote.id)
            .order_by(QuoteVersion.version_no.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest is None:
        raise AppError(ErrorCode.NOT_FOUND, "报价单没有版本", 404)

    source = latest
    if source_version_id is not None and source_version_id != latest.id:
        candidate = await session.get(QuoteVersion, source_version_id)
        if candidate is None or candidate.quote_id != quote.id:
            raise AppError(
                ErrorCode.NOT_FOUND, f"报价版本 {source_version_id} 不存在", 404
            )
        source = candidate

    # 新版本的抬头与有效期**按创建这一刻**定格（不是照抄上一版）：
    # 客户改了名，现在发出去的新版本就该印新名字，而上一版继续保留它当时的名字。
    customer = await session.get(Customer, quote.customer_id)
    contact = await session.get(Contact, quote.contact_id) if quote.contact_id else None
    version = QuoteVersion(
        quote_id=quote.id,
        version_no=latest.version_no + 1,
        # 建立新版一律切到新口径（2026-10-09）。这里是**刻意的转换点**：
        # 历史版本的单价里可能含运费，但那些版本留在 legacy 上不动；
        # 新版本是重新核过价的，所以按新口径来。复制旧明细时若旧单价含义
        # 无法确认，由调用方提示人工核实（`version_logistics_in_base_cost` 管口径，
        # 不替业务判断历史金额的含义）。
        pricing_basis=PRICING_BASIS_ACTUAL_PASS_THROUGH,
        # ⚠️ **新版本一律人民币**，哪怕源版本是历史外币单（主人 2026-10-12 口径：
        # 「汇率不要管，完全不用做，谁用外币直接拒绝」）。
        #
        # 从前这里是 `source.currency`：历史 USD 单点「新建版本」时，
        # 系统会拿 USD 去找汇率，找不到就抛
        # 「币种 USD 没有维护汇率，请先在价格中心维护汇率后再报外币价」——
        # 而价格中心**没有汇率页**（`GET/POST /exchange-rates` 前端 0 引用），
        # 那句指路指向一个不存在的界面。实测：**新建版本是历史外币单唯一的出路**，
        # 于是这条路被一句错话堵死。
        #
        # 落成人民币才是对的：口径已定"不做外币"，新版本来就该按人民币重新报价；
        # 历史那份外币原件一个字不动，照旧看得到。
        currency=CNY,
        payment_terms=source.payment_terms,
        distribution_pricing=source.distribution_pricing,
        delivery_terms=source.delivery_terms,
        customer_name_snapshot=customer.name if customer else None,
        contact_name_snapshot=contact.name if contact else None,
        valid_until_snapshot=quote.valid_until,
        remark=source.remark,
        approval_status="not_submitted",
        created_by=user.id,
        created_at=datetime.now(UTC),
    )
    session.add(version)
    try:
        await session.flush()
    except IntegrityError as exc:
        # 并发"再来一版"两个请求同时读到同一个 latest，各自 +1 撞唯一约束。
        # 数据库约束是兜底（此前没有约束会静默产生两条同号版本）：
        # 回滚并让客户端拿 409 重试，第二个请求刷新后取到新号。
        await session.rollback()
        raise AppError(
            ErrorCode.VERSION_CONFLICT,
            "报价版本并发创建冲突，请刷新后重试",
            409,
        ) from exc

    for item in await version_items(session, source.id):
        session.add(
            QuoteItem(
                quote_version_id=version.id,
                opportunity_item_id=item.opportunity_item_id,
                sku_id=item.sku_id,
                # 定制件溯源 + 价格来源 + 客户等级快照：漏了就断链——
                # 尤其 price_source 丢成 None 会让漂移检测把"系统带价"当成"人工定价"，
                # 价格维护后系统价变了也不报警（2026-09-30 复核补回）。
                inquiry_id=item.inquiry_id,
                inquiry_no_snapshot=item.inquiry_no_snapshot,
                sku_code_snapshot=item.sku_code_snapshot,
                sku_name_snapshot=item.sku_name_snapshot,
                spec_snapshot=item.spec_snapshot,
                # 单位快照跟着复制：漏了它，新版本一建出来就对客文件显示"待核实"
                unit_snapshot=item.unit_snapshot,
                # §8.14：主数据版本号一并带过去 —— 新版本复制自上一版，
                # 明细没重新取值，追溯口径就该还是原来那一版
                master_version_no=item.master_version_no,
                quantity=item.quantity,
                cost_snapshot=item.cost_snapshot,
                cost_complete_snapshot=item.cost_complete_snapshot,
                cost_present_snapshot=item.cost_present_snapshot,
                package_cost_snapshot=item.package_cost_snapshot,
                logistics_cost_snapshot=item.logistics_cost_snapshot,
                standard_price_snapshot=item.standard_price_snapshot,
                recommended_price_snapshot=item.recommended_price_snapshot,
                minimum_price_snapshot=item.minimum_price_snapshot,
                quoted_price=item.quoted_price,
                profit_snapshot=item.profit_snapshot,
                profit_rate_snapshot=item.profit_rate_snapshot,
                price_source=item.price_source,
                customer_level_snapshot=item.customer_level_snapshot,
                tax_refund_snapshot=item.tax_refund_snapshot,
                profit_with_refund_snapshot=item.profit_with_refund_snapshot,
                approval_required=item.approval_required,
                approval_reason=item.approval_reason,
                remark=item.remark,
            )
        )
    await copy_version_charges(session, source_id=source.id, target_version=version)
    await session.flush()

    # ---- 币种与汇率快照必须**先**落定，再重算利润（第二轮审查 P2，2026-10-12）----
    #
    # 从前这个 `apply_exchange_rate_snapshot` 排在最后（recalc 之后），于是复制出来的
    # 外币版本在重算利润时 `version.exchange_rate_snapshot` 还是空的：
    # `apply_current_basis_to_item` 拿不到汇率，把外币单价当人民币算 ——
    # 人民币成本 70、售价 USD 20、汇率 7 的正确利润是 USD 10（50%），
    # 实际却算出 −50 / −250%。快照一旦写错，后面所有展示与审批判定都跟着错。
    #
    # 顺序：先确定币种 + 汇率（拿不到汇率就直接 422，事务回滚不留半成品）
    # → 再重算受口径影响的派生列 → 最后重算汇总。售价与来源版本一个字不动。
    rate_warning = await apply_exchange_rate_snapshot(
        session, version, currency=CNY, explicit_rate=None
    )
    if rate_warning:
        raise AppError(ErrorCode.PARAM_ERROR, rate_warning, 422)

    # 复制过来的明细快照是**按源版本口径**算的，而新版本已经切到当前口径
    # （2026-10-09 统一后只有一套）。不重算就会留下"口径标着 A、数字是 B"的自相
    # 矛盾数据（审查实测：显示利润 15、按新口径应为 20）。只重算受口径影响的四列，
    # 售价与价格来源不动 —— 详见 `apply_current_basis_to_item` 的说明。
    for copied in await version_items(session, version.id):
        await apply_current_basis_to_item(session, copied, version, user=user)
    await session.flush()
    await recalc_version(session, version)
    quote.current_version_id = version.id
    quote.status = "draft"
    quote.archived = quote.archive_reason = None
    await close_superseded_approvals(session, quote=quote, new_version=version, user=user)
    return version


async def close_superseded_approvals(session: AsyncSession, *, quote: Quote,
                                     new_version: QuoteVersion, user) -> None:
    """新版本取代旧方案：结束旧版待审，保留审批历史，不改已完成结论。"""
    from app.modules.approval.model import ApprovalInstance, ApprovalRecord
    from app.core.audit import write_audit

    old_versions = list((await session.execute(select(QuoteVersion).where(
        QuoteVersion.quote_id == quote.id, QuoteVersion.id != new_version.id
    ).with_for_update())).scalars())
    old_map = {row.id: row for row in old_versions}
    instances = list((await session.execute(select(ApprovalInstance).where(
        ApprovalInstance.business_type == "quote_version",
        ApprovalInstance.business_id.in_(old_map), ApprovalInstance.status == "pending",
    ).with_for_update().execution_options(populate_existing=True))).scalars())
    for instance in instances:
        old = old_map[instance.business_id]
        reason = f"建立 V{new_version.version_no}，自动结束 V{old.version_no} 的待审批流程"
        instance.status = "withdrawn"
        instance.finished_at = datetime.now(UTC)
        instance.current_node = None
        instance.summary = {**(instance.summary or {}), "closed_reason": "superseded",
                            "superseded_by_version_id": new_version.id, "close_note": reason}
        if (instance.summary or {}).get("co_sign"):
            instance.summary = {**instance.summary, "co_sign": {**instance.summary["co_sign"], "status": "withdrawn"}}
        old.approval_status = "not_submitted"
        session.add(ApprovalRecord(approval_instance_id=instance.id, node_code="superseded",
                                  approver_id=user.id, action="withdraw", comment=reason))
        await write_audit(session, operator_id=user.id, action="supersede_approval",
                          business_type="quote", business_id=quote.id,
                          after={"approval_instance_id": instance.id, "old_version_id": old.id,
                                 "new_version_id": new_version.id, "reason": reason})


def _registered_spec(inquiry, spec_snapshot, unit_cost):
    """报价、编辑与旧稿送审均按询价登记的单价校验，不重写历史成本。"""
    extra = inquiry.extra or {}
    prices = extra.get("factory_prices") or []
    if not prices and extra.get("factory_price") is not None:
        prices = [{"spec": "", "price": extra["factory_price"]}]
    if not prices:
        raise AppError(ErrorCode.PARAM_ERROR, "请先在「定制需求」登记出厂价，再创建报价", 422)
    if len(prices) == 1 and not spec_snapshot:
        spec_snapshot = prices[0]["spec"] or None
    selected = next((p for p in prices if p["spec"] == spec_snapshot or
                     (len(prices) == 1 and not p["spec"])), None)
    if not selected or unit_cost is None or Decimal(selected["price"]) != Decimal(str(unit_cost)):
        raise AppError(ErrorCode.PARAM_ERROR, "请核对工厂报价，重新选择对应规格和出厂单价", 422)
    if Decimal(selected["price"]) <= 0:
        raise AppError(ErrorCode.PARAM_ERROR, "请先在「定制需求」登记大于 0 元的出厂价", 422)

    return spec_snapshot


async def _check_registered_costs(session, items):
    from app.modules.inquiry.model import CustomInquiry

    custom = [item for item in items if item.inquiry_id]
    if not custom:
        return
    rows = await session.scalars(select(CustomInquiry).where(
        CustomInquiry.id.in_({item.inquiry_id for item in custom}), CustomInquiry.deleted_at.is_(None)))
    inquiries = {row.id: row for row in rows}
    for item in custom:
        if item.inquiry_id not in inquiries:
            raise AppError(ErrorCode.PARAM_ERROR, "关联询价不存在，请重新选择定制需求", 422)
        _registered_spec(inquiries[item.inquiry_id], item.spec_snapshot, item.cost_snapshot)


async def _build_custom_item_snapshot(
    session: AsyncSession,
    *,
    version: QuoteVersion,
    role_codes: list[str],
    inquiry_id: int | None,
    item_name: str | None,
    quantity: Decimal,
    quoted_price: Decimal | None,
    unit_cost: Decimal | None,
    logistics_cost: Decimal | None,
    spec_snapshot: str | None,
    remark: str | None,
    opportunity_item_id: int | None,
) -> QuoteItem:
    """定制项明细（文档场景09）：尚无正式 SKU 时按需求编号报价。

    为什么三个都必填、缺一就拒：
    1. **需求**（inquiry_id）：没有 SKU 又没有需求，这条明细无源可溯，
       对客文件上连"这是什么"都说不清；
    2. **报价**（quoted_price）：没有 SKU 就没有价格规则可查，只能人工定；
    3. **成本**（unit_cost）：成本未知时若按 0 记，会算出 100% 毛利、
       低价审批也永远不会触发——与 A06「无成本不造假」相反。宁可让人填。

    最低保护价按系统已配置的最低毛利率推（成本 ×(1+default_min_margin)），
    不另创一套定制价政策：定制项与现货项因此走同一个低价审批判定。

    **币种口径（2026-09-30 修正，别改回去）**：成本与运费按**人民币**录入，
    落成 `cost_snapshot` / `logistics_cost_snapshot` / `minimum_price_snapshot`；
    只有报价 `quoted_price` 按报价版本币种。2026-11-24（e7aeb4a3）起非 CNY
    **显式拒收**（主人口径「有人用外币就给他报错」），不再折算。
    原文案说"成本按报价币种填"，但审批判定、前端标签（¥）与整单加权底价三处
    都按人民币读同一批快照——于是美元单上 7 美元成本被当成 7 人民币，与 50 人民币的
    报价一比永远不触发低价审批与绝对底价，还显示虚高毛利。**静默放行，最危险的那种错。**
    """
    from app.modules.inquiry.model import CustomInquiry

    # 非 CNY 显式拒收（e7aeb4a3 的收口在定制行漏了这一路）：定制行显式
    # unit_cost 不过 calculate_price，那个入口的拒收拦不到这里 —— 不拦就会
    # 算出「10 美元 − 300 人民币」的假利润（check_custom_no_sku 3c 实证）。
    # 与 convert_cny_to / calculate_price 入口 / 审批档位同款错误。
    currency_code = (version.currency or "CNY").upper()
    if currency_code != "CNY":
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"报价币种是 {currency_code}：本系统只支持人民币，外币折算已拆除",
            400,
        )

    if not inquiry_id:
        raise AppError(
            ErrorCode.PARAM_ERROR, "明细必须关联 SKU 或定制需求编号", 422
        )
    inquiry = await session.get(CustomInquiry, inquiry_id)
    if inquiry is None or inquiry.deleted_at is not None:
        raise AppError(ErrorCode.NOT_FOUND, f"定制需求 id={inquiry_id} 不存在", 404)
    # 需求与报价**必须是同一个客户**（2026-10-12 主人提问核实）。
    #
    # 核实结果：此前**没有任何一处**判这件事 —— 这里只判"需求存在"，
    # 路由层的 `_ensure_inquiry_visible` 只判"需求在我数据范围内"。
    # 于是同一个人手里的两个客户可以互相挂（A 的需求挂进 B 的报价），
    # 实测接口返回 0，并把需求编号/标题落进**快照**、跟着对客文件流出去。
    #
    # 判据落在**这里**（而不是各路由各判一次）是因为这是唯一的创建入口：
    # 单条追加与整版替换两条路都经过它；而编辑明细走 `QuoteItemUpdate`，
    # 那个入参里**根本没有 inquiry_id**（改不了挂哪条需求），
    # 所以"建的时候判"就等于"全生命周期判"，也不会把历史脏数据变成改不动的死行。
    #
    # 顺带把"需求自己没挂客户"（customer_id 为空）也挡了：那种需求挂给谁都不算对。
    version_customer_id = await session.scalar(
        select(Quote.customer_id).where(Quote.id == version.quote_id)
    )
    if inquiry.customer_id != version_customer_id:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"定制需求「{inquiry.inquiry_no or inquiry.id}」属于别的客户，不能挂进这张报价。"
            "请选择本客户的需求；如果确实要给这个客户做，请先为该客户建一条定制需求。",
            422,
        )
    if quoted_price is None:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"定制项「{inquiry.title}」请人工填写报价（无系统适用价可查）",
            422,
        )
    from app.modules.inquiry.service import require_price_approval
    await require_price_approval(session, inquiry)
    spec_snapshot = _registered_spec(inquiry, spec_snapshot, unit_cost)

    # 该函数也会被报价模块内部路径直接调用，不能只依赖 HTTP schema。
    # 负成本会制造虚假高毛利，非正报价会把版本总额做成零/负数；
    # 超出列精度则会在落库时被静默舍入，导致明细与版本合计不一致。
    from pydantic import ValidationError

    from app.modules.quote.schema import QuoteItemInput

    try:
        validated = QuoteItemInput(
            quantity=quantity, quoted_price=quoted_price,
            unit_cost=unit_cost, logistics_cost=logistics_cost,
        )
    except ValidationError:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "定制项数量和报价必须大于 0，成本和运费不能小于 0；"
            "数量最多 3 位小数，单价最多 4 位小数，且不能超出系统可保存范围",
            422,
        ) from None
    quantity = validated.quantity
    price = validated.quoted_price
    cost = validated.unit_cost  # 人民币：与 SKU 路径、审批判定同一口径
    freight = validated.logistics_cost or ZERO  # 人民币
    # 这一版的口径：新报价的运费不进成本基数；历史版本沿用含运费的老口径。
    basis_includes_freight = version_logistics_in_base_cost(version)
    # ⚠️ 最低利润率必须与 SKU 路径、与审核引擎**同一个来源**（2026-10-09 与主人确认）。
    #
    # 从前这里读的是系统配置 `default_min_margin`，而"建立新版 / 复制报价"的重算
    # 读的是**操作人角色权限**（`resolve_min_margin`）—— 同一个管理员、同一张定制
    # 报价，换条路径就换一套算法：新建时底价 92（配置 15%），建新版变成 80（角色 0%）。
    # 后果是**价格权限表里配的 0% 对新建报价不起作用、对建新版反而起作用**，
    # 界面上看起来配好了、实际只在部分路径生效 —— 这不是设计选择，是漏改。
    #
    # "角色没配价格权限时退回系统配置"这层兜底在 `resolve_min_margin` 里已经有了，
    # 未配置的角色采用系统默认值。
    min_ratio, _can_approve = await pricing_service.resolve_min_margin(
        session, role_codes or []
    )
    # 保护价基础 = **商品成本**，不含运费（2026-10-09「产品价格与运费分离」）。
    # 定制项的成本是人工填的"商品成本"，运费同样由客户全额承担、公司代收代付，
    # 所以运费既不能抬高成本推高底价，也不能被当成利润。与 SKU 路径同一口径。
    basis_cost = (cost + freight) if basis_includes_freight else cost
    # ⚠️ 用**引擎那个公式**（成本 ÷ (1 − 最低利润率)），不是 成本 × (1 + 率)
    # （2026-10-09 与主人确认"按角色权限统一"时一并纠正）。
    #
    # 乘法表达不出"最低利润率"这个下限：成本 80、率 15% 时它只给 92，
    # 而 92 的利润率是 12/92 = **13.04%**，根本不到 15%；
    # 除法给 94.12，利润率正好 15%。所以乘法那条**不是"另一种口径"，是算错**。
    # 同一笔业务换条路径就换个数（新建 92 / 新版 94.12），根子就在这里。
    minimum_price = (
        (basis_cost / (Decimal(1) - min_ratio)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if min_ratio < 1
        else basis_cost.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    )  # 人民币
    _assert_floor_in_range(minimum_price)
    # 利润必须与报价同币种：外币单要先把人民币成本折过去再减，
    # 否则会算出"50 美元 − 350 人民币"这种假数字（与定价服务 cost_in_quote_currency 同口径）
    cost_in_quote = basis_cost
    profit = price - cost_in_quote
    profit_rate = (profit / price) if price else ZERO
    # 比最低保护价同样要同币种：保护价是人民币，先把报价折过去
    price_cny = price
    below_floor = price_cny < minimum_price

    # 需求被报价引用即视为已转下游（只在待评估/开发中时翻转，
    # 不覆盖人工做的归档决定）
    if inquiry.status in ("open", "developing"):
        inquiry.status = "converted"

    return QuoteItem(
        quote_version_id=version.id,
        opportunity_item_id=opportunity_item_id,
        sku_id=None,
        inquiry_id=inquiry.id,
        inquiry_no_snapshot=inquiry.inquiry_no,
        # 快照占住 SKU 的位置：对客文件上要能看出这是哪条定制需求
        sku_code_snapshot=inquiry.inquiry_no or f"XQ{inquiry.id:04d}",
        sku_name_snapshot=item_name or inquiry.title,
        # ⚠️ 必须收进 `String(200)`（2026-10-14 审查修，PG 上必现 500）。
        # `custom_inquiries.description` 是 **Text 且入参无长度上限**
        # （需求描述本来就是一整段自由文本），而 `quote_items.spec_snapshot`
        # 只有 `String(200)` —— 实测一段 360 字的描述直接写进去会撞
        # `value too long for type character varying(200)`，被全局兜底成
        # **500「服务器内部错误」**，用户既不知道是哪一行也不知道该改什么；
        # 而这不是"用户往报价里填超长"，是**从需求带过来的**，用户无从规避。
        # （SQLite 单测不校验 varchar 长度，所以 CI 不会红。）
        # 截断留 `…`（看得出来被截过），与合同标题同一处理手法。
        spec_snapshot=fit_column(spec_snapshot or inquiry.description, 200),
        quantity=quantity,
        cost_snapshot=cost,
        cost_present_snapshot=True,
        cost_complete_snapshot=True,
        package_cost_snapshot=ZERO,
        logistics_cost_snapshot=freight,
        standard_price_snapshot=None,
        recommended_price_snapshot=price,
        minimum_price_snapshot=minimum_price,
        # 定制项没有 SKU，也就没有系统单位可冻结（§8.7）：留空，
        # 对客文件上显示"待核实"，不拿别的 SKU 的单位凑一个数字上去
        unit_snapshot=None,
        price_source="custom_manual",
        customer_level_snapshot=None,
        quoted_price=price,
        profit_snapshot=profit,
        profit_rate_snapshot=_stored_profit_rate(profit_rate),
        tax_refund_snapshot=ZERO,
        profit_with_refund_snapshot=profit,
        approval_required=below_floor,
        approval_reason=(
            f"定制项报价 ¥{price_cny:.2f}（折人民币）低于最低保护价 ¥{minimum_price:.2f}"
            f"（成本 ¥{cost}×(1+{min_ratio})），需审批"
            if below_floor
            else None
        ),
        remark=remark,
    )


def version_logistics_in_base_cost(version: QuoteVersion) -> bool:
    """这一版的产品核价，运费要不要算进基础成本。

    **2026-10-09 统一口径后恒为 `False`** —— 所有报价一律"产品单价不含运费、
    运费按已确认的实际金额由公司代收代付"。从前这里按 `pricing_basis` 分两条路
    （`legacy` 含运费 / `actual_pass_through` 不含），审查实测出四条缺陷，根因都是
    "两套口径并存"：审批毛利率把"单价之和"与"整单运费"混着减、建新版时口径切了
    快照照抄、对客文案不知道该不该写"不含运费"。

    保留这个函数（而不是把调用点全删成常量）有两个原因：
    ① 调用点集中在 8 处，留一个语义明确的名字比散落的 `False` 好读；
    ② 将来若真要把"运费进产品价"作为**另一种可选计价方式**加回来，
       改这一处即可，调用点不用动。

    参数保留是为了调用点签名不变；`version` 现在不参与判断。
    """
    return False


#: 金额列统一是 `Numeric(16,2)`：整数位 14、小数 2 位。
#: 超过它 PostgreSQL 直接抛 `numeric field overflow` → 500（第九批问题 ⑧）。
#: 逐行金额与整单合计**都要查**：数量与单价各自合法，乘出来仍可能越界
#: （`100000000 × 1000000 = 1e14` 就出界了）。
MONEY_MAX = Decimal("99999999999999.99")


def _assert_money_in_range(amount: Decimal, *, label: str) -> None:
    """金额（逐行或合计）必须能存进 `Numeric(16,2)`，否则给**明确参数错误**。

    不查的后果是数据库报错冒成 500，用户只看到"服务器内部错误"，
    既不知道是哪一行、也不知道该改什么。
    """
    if amount is not None and abs(amount) > MONEY_MAX:
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"{label} 超出可保存范围（最大 {MONEY_MAX}，当前 {amount}）："
            "请检查数量与单价是不是多打了几位",
            422,
        )


def _assert_floor_in_range(value: Decimal | None) -> None:
    """派生底价也必须能存入单价快照 Numeric(16,4)。"""
    if value is not None and abs(value.quantize(Decimal("0.0001"))) >= Decimal("1000000000000"):
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "底价超出可保存范围，请检查成本和价格权限配置",
            422,
        )


def _stored_profit_rate(value: Decimal) -> Decimal:
    """校验最终六位快照能存入 Numeric(10,6)，避免写库时溢出。"""
    rounded = value.quantize(Decimal("0.000001"))
    if abs(rounded) >= Decimal("10000"):
        raise AppError(
            ErrorCode.PARAM_ERROR,
            "亏损率超出可保存范围，请调整售价或成本",
            422,
        )
    return rounded


def item_cost_is_incomplete(item: QuoteItem) -> bool:
    """有成本依据但缺项必须人工审批；金额为零也不能代表没有记录。

    成本完整性为 NULL 的历史快照继续走旧判据。已标记不完整、但未保存
    是否有记录的过渡快照不能凭零金额免审；重建后才能明确区分无记录。
    """
    if item.cost_present_snapshot is False:
        return False
    if item.cost_present_snapshot is True:
        return item.cost_complete_snapshot is False
    return item.cost_complete_snapshot is False


def item_cost_is_complete(item: QuoteItem) -> bool:
    """这条明细的成本快照**可不可信**（第七批 P1-1）。

    审批的毛利判据必须问这一句，而不是只看金额：

    - `cost_complete_snapshot is False` → 不完整。生成快照时产品成本四项里有
      NULL，`goods_cost` 把 NULL 当 0 合计 —— "只填了采购 10、其余没填"
      会算出正常的成本 10 与虚高的毛利率，正是审查实测那条免审放行。
    - `True` → 四项填全（显式 0 也算填），照常算毛利。
    - `None` → **历史明细**（本列 2026-10-13 上线前生成）。刻意回退到
      "成本 ≤ 0 才算缺失"的老判据：老单当时四项填没填全已无法回溯，
      若一律当不完整，等于把历史上所有老报价的毛利免审全部作废。
    """
    if item.cost_complete_snapshot is None:
        return (item.cost_snapshot or ZERO) > 0
    return bool(item.cost_complete_snapshot)


def item_unit_product_cost(item: QuoteItem, *, includes_freight: bool) -> Decimal:
    """一条明细的**单件产品核价成本**（审批判定、整单利润、摘要共用这一份）。

    口径（2026-10-09「产品价格与运费分离」）：

    - `includes_freight=False`（新报价）：只算 `cost_snapshot`（商品成本）。
      运费由客户全额承担、公司代收代付，**不进产品利润**——拿它当成本会
      把"运费收得多"变成"利润被吃掉"，进而误触低价审批；反过来也不能靠
      高运费收入去抵消产品低价（口径明确禁止）。
    - `includes_freight=True`（历史版本）：`cost_snapshot + logistics_cost_snapshot`。
      老版本的 `logistics_cost_snapshot` 是"单件运费"、当时确实参与了产品定价，
      回看/重算老版本必须沿用，否则会得出与当时不同的低价比对结论。

    调用方一律用 `version_logistics_in_base_cost(version)` 传这个开关，
    **不要在这个函数里自己去读 version** —— 审批引擎拿到的是明细列表 +
    一个显式的 fx，它没有版本对象。
    """
    cost = item.cost_snapshot or ZERO
    if includes_freight:
        cost = cost + (item.logistics_cost_snapshot or ZERO)
    return cost


async def apply_current_basis_to_item(
    session: AsyncSession,
    item: QuoteItem,
    version: QuoteVersion,
    *,
    user,
) -> None:
    """把**受核价口径影响**的派生快照按当前口径重算一遍（2026-10-09 缺陷③）。

    为什么需要：建立新版 / 复制报价 / 改明细，这几条路都会沿用源明细的快照值。
    口径切换时若照抄，会留下"口径标着 A、数字是 B"的自相矛盾数据
    （审查实测：显示利润 15、按新口径应为 20）。

    **只动受口径影响的四列**，其余快照（售价、标准价、建议价、价格来源、
    客户等级、主数据版本号……）原样保留 —— 刻意**不**重跑 `calculate_price`：
    它按**当前**价格规则与客户等级取值，复制一张旧报价时会顺手把售价改掉，
    那是另一种数据损坏。

    ## 底价必须沿用核价引擎的公式（2026-10-09 审查 P1 修）

    我上一版把底价写成 `成本 × (1 + 最低利润率)`，**两处都错**：

    1. **公式反了**：引擎用的是 `成本 ÷ (1 − 最低利润率)`
       （`pricing/service.py` 的 `floor_from_margin`），不是乘 `(1 + 率)`；
    2. **丢了公司保护价**：引擎的底价是
       `max(利润率反推价, 保护价)`，而保护价来自价格规则/客户特殊价的
       `minimum_price`。我上一版完全没考虑它。

    后果不是"数字难看"，而是**降低审批门槛**：审查实测产品成本 80、公司保护价 99、
    拟报价 95 —— 原版本底价 99 会触发审批，我那个错误公式算出 92，
    于是"不需要审批、直接通过"。低价就这么被放过去了。

    所以这里**照抄引擎的取数与公式**（`resolve_min_margin` / `find_price_rule` /
    `find_customer_price` 全部复用，不另写一套）：
    底价 = `max(成本 ÷ (1 − 最低利润率), 保护价)`，人民币、两位小数。

    ## 已知局限（与上面那个 bug 不是一回事）

    保护价取的是**当前生效**的规则，不是快照当时那一版。规则后来被改过时，
    这里会得到"按今天的规则"的底价。选择这样做，而不是"用现价重跑整条核价"，
    是因为前者只动底价、不改售价；后者会连带改掉已经报给客户的单价。
    """
    import logging as _lg
    _lg.getLogger("probe").warning("RECALC item=%s sku=%s prev_floor=%s", item.id, item.sku_id, item.minimum_price_snapshot)
    price = item.quoted_price or ZERO
    basis_cost = item_unit_product_cost(
        item, includes_freight=version_logistics_in_base_cost(version)
    )
    # 最低利润率也走引擎那一个函数：它按**操作人的角色价格权限**取最宽松值，
    # 角色没配时退回 default_min_margin —— 自己读设置会与核价结果不一致。
    min_margin, _can_approve = await pricing_service.resolve_min_margin(
        session, getattr(user, "roles", None) or []
    )

    # ---- 底价：**逐步照抄核价引擎的取数与公式** ----
    #
    # 引擎（`pricing_service.calculate_price`）的算法是：
    #   resolved_level = 客户等级（客户没等级时为空）
    #   rule = find_price_rule(customer_level=resolved_level)
    #   若命中的等级规则**没有指导价** → 回退取一般规则（customer_level=None）
    #   protection_price = max(rule.minimum_price, customer_rule.minimum_price)
    #   floor_from_margin = 成本 ÷ (1 − 最低利润率)
    #   floor_price = max(floor_from_margin, protection_price)
    #
    # ⚠️ 我上一版只写了 `find_price_rule(customer_level=None)` —— 那取的是**一般规则**，
    # 而保护价通常挂在**等级规则**上，于是保护价永远取不到、底价掉到利润率反推价
    # （实测：成本 80、保护价 99、拟报价 95 —— 原版本底价 99，新版算出 80，
    #  审批门槛被降低）。所以这里连"等级规则没指导价才回退一般规则"这一步也要照做。
    floor_from_margin = (
        basis_cost / (Decimal(1) - min_margin)
        if item_cost_is_complete(item) and min_margin < 1 else None
    )
    protection_candidates: list[Decimal] = []
    if item.sku_id is not None:
        quantity = item.quantity or ZERO
        quote_row = await session.get(Quote, version.quote_id)
        customer_id = quote_row.customer_id if quote_row else None
        customer = await session.get(Customer, customer_id) if customer_id else None
        resolved_level = customer.level if customer else None

        rule = await pricing_service.find_price_rule(
            session,
            sku_id=item.sku_id,
            quantity=quantity,
            customer_level=resolved_level,
        )
        if (
            resolved_level
            and rule is not None
            and rule.customer_level == resolved_level
            and rule.minimum_price is None
        ):
            # 等级规则只维护了目标利润率、没维护保护价时，回退通用规则的保护价；
            # 建议零售价统一来自聚水潭，不再参与这里的取规则。
            general_rule = await pricing_service.find_price_rule(
                session,
                sku_id=item.sku_id,
                quantity=quantity,
                customer_level=None,
            )
            if general_rule is not None:
                rule = general_rule
        customer_rule = (
            await pricing_service.find_customer_price(
                session,
                customer_id=customer_id,
                sku_id=item.sku_id,
                quantity=quantity,
            )
            if customer_id
            else None
        )
        protection_candidates = [
            value
            for value in [
                rule.minimum_price if rule else None,
                customer_rule.minimum_price if customer_rule else None,
            ]
            if value is not None
        ]
    protection_price = max(protection_candidates) if protection_candidates else None
    floors = [v for v in (floor_from_margin, protection_price) if v is not None]
    fresh_floor = max(floors).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if floors else None
    _assert_floor_in_range(fresh_floor)

    # ---- 「只紧不松」：底价不得低于这条明细**原来那一版**（2026-10-09 与主人确认）----
    #
    # 保护价写在价格规则里，运营随时会改；而报价里冻住的那一份是**当年**的值。
    # 两者不一致时取哪个，是个真实取舍（口径已与主人对齐：**只紧不松**）：
    #
    #   情形 A：保护价从 99 降到 92
    #     · 只按今天的规则算 → 底价跟着降到 92 → 原来要审批的 95 元报价
    #       **变成免审批直接过** —— 这就是主人要我修的那类"降低审批门槛"；
    #     · 取 max(今天, 当年) → 仍是 99 → 门槛守住。
    #   情形 B：保护价从 99 涨到 105
    #     · max 取 105 → 门槛变严，守公司当前底线（这是应该的）。
    #
    # 所以这里用 `max(按今天算的, 原来那一版)`：**底价只会升或持平，绝不会降**。
    # 代价：保护价降过之后，老报价仍按老底价卡着 —— 但它当初就是按那个底价批的，
    # 这样反而自洽（"我批过的东西不该悄悄变便宜"）。
    #
    # 为什么拿 `item.minimum_price_snapshot` 当"当年那份"就够：
    # 它本身已经是当年的 `max(成本反推, 保护价)`，所以再取一次 max 等价于
    # `max(今天成本反推, 今天保护价, 当年成本反推, 当年保护价)` —— 语义正确且少查一次规则。
    # 老数据该列为 NULL 时不参与比较（只按今天的算），不会凭空把底价抬起来。
    previous_floor = item.minimum_price_snapshot
    if previous_floor is not None and (
        fresh_floor is None or previous_floor > fresh_floor
    ):
        item.minimum_price_snapshot = previous_floor
    else:
        item.minimum_price_snapshot = fresh_floor

    # ---- 利润：与报价同币种（人民币成本折过去再减）----
    cost_in_quote = basis_cost
    profit = price - cost_in_quote
    item.profit_snapshot = profit
    item.profit_rate_snapshot = _stored_profit_rate(
        (profit / price) if price else ZERO
    )
    item.profit_with_refund_snapshot = profit + (item.tax_refund_snapshot or ZERO)


async def build_item_snapshot(
    session: AsyncSession,
    *,
    version: QuoteVersion,
    sku_id: int | None,
    quantity: Decimal,
    customer_id: int,
    quoted_price: Decimal | None,
    logistics_cost: Decimal | None,
    opportunity_item_id: int | None,
    spec_snapshot: str | None,
    remark: str | None,
    role_codes: list[str],
    package_type: str | None = None,
    country: str | None = None,
    price_source: str | None = None,
    customer_level_snapshot: str | None = None,
    inquiry_id: int | None = None,
    item_name: str | None = None,
    unit_cost: Decimal | None = None,
    unconfirmed_out: set[str] | None = None,
) -> QuoteItem:
    """生成一条报价明细：成本、标准价、最低价、利润全部落成快照。

    `sku_id` 为空即定制项（场景09）：转 `_build_custom_item_snapshot`，
    那条路径不需要价格规则，靠人工核价的成本与报价。

    成本口径（与 02-ER §11 的分层保持一致，别改坏）：
      cost_snapshot            = 商品成本（采购+生产+包装+加工）
      package_cost_snapshot    = 包装成本（是商品成本的组成部分，用于展示拆解，不重复计入）
      logistics_cost_snapshot  = 单件运费（独立一层，**旧口径**的产物）

    **产品核价成本怎么取，看这一版的口径**（2026-10-09「产品价格与运费分离」）：
      - 新口径 `actual_pass_through`：= `cost_snapshot`（商品成本），运费不参与
        产品定价与产品利润 —— 运费由客户全额承担、公司原额代收代付，不赚不赔；
      - 旧口径 `legacy`：= `cost_snapshot + logistics_cost_snapshot`（当时运费
        确实进了产品价，回看老版本必须沿用）。统一走 `item_unit_product_cost`。

    所以 `logistics_cost_snapshot` 在新口径下**仍然照常落库**（保留这层信息、
    也供历史口径回看），只是不再参与产品定价与利润计算。历史快照不批量清零。

    汇率与退税：按报价版本上快照的币种/汇率核价，并把结果一并落成快照，
    否则外贸报价会静默按人民币口径算（此前汇率快照字段一直没被写入）。

    对客商品资料取产品中心当前保存的值，随报价明细一起留档。
    """
    if version.distribution_pricing and quoted_price is None:
        raise AppError(ErrorCode.PARAM_ERROR, "请逐款填写含基础运费的分销单价", 422)
    if sku_id is None:
        return await _build_custom_item_snapshot(
            session,
            version=version,
            role_codes=role_codes,
            inquiry_id=inquiry_id,
            item_name=item_name,
            quantity=quantity,
            quoted_price=quoted_price,
            unit_cost=unit_cost,
            logistics_cost=logistics_cost,
            spec_snapshot=spec_snapshot,
            remark=remark,
            opportunity_item_id=opportunity_item_id,
        )
    # 停用/删除的 SKU 不能进报价明细（issue #7：从前只判 `deleted_at`，
    # 停用后仍能加进新报价）。
    from app.modules.product.service import require_available_sku

    sku = await require_available_sku(session, sku_id)
    product = await session.get(Product, sku.product_id)

    display = master_service.saved_quote_fields(sku, product)
    if spec_snapshot:
        display["specification"] = spec_snapshot
    missing = master_service.missing_quote_fields(display)
    if unconfirmed_out is not None and missing:
        unconfirmed_out.add(f"{sku.sku_code}：缺{'、'.join(missing)}，请在产品中心补齐商品资料")

    snapshot_values: dict[str, Decimal | None] = {}
    result = await pricing_service.calculate_price(
        session,
        sku_id=sku_id,
        quantity=quantity,
        customer_id=customer_id,
        logistics_cost=logistics_cost,
        quoted_price=quoted_price,
        role_codes=role_codes,
        currency=version.currency or "CNY",
        exchange_rate=version.exchange_rate_snapshot,
        # A07：商机需求里的包装要求与目的地要传进核价，物流匹配才有依据
        package_type=package_type,
        country=country,
        # 运费是否进产品核价基数 —— 由**这一版的口径**决定，不由全局开关决定。
        # 新报价 False（运费代收代付，不抬高产品价与利润）；历史版本 True（老口径）。
        logistics_in_base_cost=version_logistics_in_base_cost(version),
        snapshot_out=snapshot_values,
    )
    if quoted_price is not None:
        if Decimal(str(quoted_price)) <= 0:
            raise AppError(ErrorCode.PARAM_ERROR, "拟报价单价必须大于 0", 422)
        price = Decimal(str(quoted_price))
    elif result["recommended_price"] is not None:
        # 未传拟报价时只允许采用已维护的客户专属价或聚水潭建议零售价；
        # 成本反推值仅供内部试算，不得自动写成对客报价。
        price = snapshot_values["recommended_price"]
    else:
        # A06/D5：缺少已批准销售价时，不能把成本推算建议变成正式报价。
        raise AppError(
            ErrorCode.PARAM_ERROR,
            f"SKU {sku.sku_code} 无适用售价；成本试算不能作为正式报价，"
            "请先在聚水潭维护 sale_price，或手工填写拟报价",
            422,
        )
    # 利润必须与报价同币种，否则会拿美元价减人民币成本（曾算出 -452% 的利润率）。
    # cost_snapshot 等成本类快照仍按本币存：审批判定在人民币口径下做，
    # minimum_price_snapshot 也是人民币，混币种比较会得出错误结论。
    cost_in_quote_currency = snapshot_values["cost_in_quote_currency"]
    profit = price - cost_in_quote_currency
    profit_rate = (profit / price) if price else ZERO

    tax_refund = snapshot_values["tax_refund"] or ZERO
    profit_with_refund = profit + tax_refund
    minimum_price = snapshot_values["minimum_price_cny"]
    _assert_floor_in_range(minimum_price)

    return QuoteItem(
        quote_version_id=version.id,
        opportunity_item_id=opportunity_item_id,
        sku_id=sku_id,
        sku_code_snapshot=sku.sku_code,
        sku_name_snapshot=display["name"],
        spec_snapshot=display["specification"],
        unit_snapshot=display["unit"],
        quantity=quantity,
        cost_snapshot=snapshot_values["goods_cost"],
        # 完整性随快照一起存（第七批 P1-1）：审批读的是快照，不是活成本行；
        # 不落这一列，"只填了一项成本"在审批侧就无法与"成本完整"区分。
        cost_complete_snapshot=result["cost"].get("cost_complete"),
        cost_present_snapshot=result["has_cost"],
        package_cost_snapshot=snapshot_values["package_cost"],
        logistics_cost_snapshot=snapshot_values["logistics_cost"] or ZERO,
        standard_price_snapshot=snapshot_values["standard_price"],
        recommended_price_snapshot=snapshot_values["recommended_price"],
        # 存**人民币**口径（result["minimum_price"] 在外币单上已折成计价币种，
        # 拿它落快照会让审批把 3.6 美元的保护价当成 3.6 人民币去比）
        minimum_price_snapshot=minimum_price,
        price_source=price_source,
        customer_level_snapshot=customer_level_snapshot,
        quoted_price=price,
        profit_snapshot=profit,
        profit_rate_snapshot=_stored_profit_rate(profit_rate),
        tax_refund_snapshot=tax_refund,
        profit_with_refund_snapshot=profit_with_refund,
        approval_required=bool(result["approval_required"]),
        approval_reason="；".join(w for w in result["warnings"] if "审批" in w) or None,
        remark=remark,
    )


async def recalc_version(session: AsyncSession, version: QuoteVersion) -> None:
    """重算版本金额：货款、运费、其他费用、折扣、总额（以及运费确认状态）。

    总额公式**没有变**（与订单侧同一口径）：

        应付合计 = 货款 + 附加费用 + 折扣
                 = 货款 + (运费 + 其他费用) + 折扣

    这里额外落两个**拆分**列（`logistics_amount` / `other_charge_amount`），
    只是为了让页面和文件能把运费从"附加费用"里单列出来。

    ⚠️ 三条恒等式，改这个函数时不要破坏：
      1. `charge_amount == logistics_amount + other_charge_amount`
         （拆的是同一笔钱，不是又加了一笔）；
      2. `total_amount` 里**已经含**运费 —— 任何地方都不要再把 `logistics_amount`
         加到 `total_amount` 上，那是重复计费；
      3. 运费与折扣互斥：`is_discount=True` 的费用无论分类码是什么都进折扣，
         不参与运费汇总（折扣在库里是负数，保持这个约定）。
    """
    items = (
        await session.execute(
            select(QuoteItem)
            .where(QuoteItem.quote_version_id == version.id)
            # 汇总必须按**库里的事实**算（第二轮审查 P1，2026-10-12）：
            # 会话不刷新身份映射，普通重查会拿旧对象算合计（实测把 −100 的优惠
            # 当 +100 算，货款 1000 得出 1100）。调用方都在 recalc 之前 flush，
            # 所以这里强制重读不会丢掉未落库的改动。
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    # 数量按库列精度归一再求和：与 `serialize_item` 的明细金额取**同一个数**，
    # 否则同一张单会出现"明细 185.25、合计 185.18"（N01）。
    # 逐行金额先各自查范围（第九批问题 ⑧）：数量与单价**各自**都有
    # `max_digits=16` 约束，但乘出来的金额可能越界。
    line_amounts = [line_amount(item.quantity, item.quoted_price) for item in items]
    for item, amount in zip(items, line_amounts):
        _assert_money_in_range(
            amount,
            label=f"明细 {item.sku_code_snapshot or item.sku_name_snapshot or item.id} 的金额",
        )
    subtotal = sum(line_amounts, ZERO)
    _assert_money_in_range(subtotal, label="货款合计")
    charges = (
        await session.execute(
            select(QuoteCharge)
            .where(QuoteCharge.quote_version_id == version.id)
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    if version.invoice_type is not None:
        if version.currency != 'CNY':
            raise AppError(ErrorCode.PARAM_ERROR, '仅支持人民币报价', 422)
        from .tax import goods_tax, LABELS, net_unit_price
        rate = version.invoice_tax_rate or ZERO
        tax = goods_tax(subtotal, rate, included=version.price_includes_tax)
        extra_tax = ZERO if version.price_includes_tax else tax
        for item in items:
            price = net_unit_price(item.quoted_price, rate) if version.price_includes_tax else item.quoted_price
            profit = price - item_unit_product_cost(item, includes_freight=version_logistics_in_base_cost(version))
            item.profit_snapshot = profit
            item.profit_rate_snapshot = _stored_profit_rate(profit / price if price else ZERO)
            item.profit_with_refund_snapshot = profit + (item.tax_refund_snapshot or ZERO)
        _assert_money_in_range(tax, label="税费")
        tax_rows = [c for c in charges if c.charge_type == 'tax']
        if len(tax_rows) > 1 or any(c.is_discount for c in tax_rows):
            raise AppError(ErrorCode.PARAM_ERROR, '税费记录异常，请先核对开票设置', 422)
        if tax_rows:
            tax_rows[0].amount = extra_tax
            tax_rows[0].description = f'{LABELS[version.invoice_type]} · 税点{rate:f}%'
        elif version.invoice_type != 'none' and not version.price_includes_tax:
            charge = QuoteCharge(quote_version_id=version.id, charge_type='tax',
                description=f'{LABELS[version.invoice_type]} · 税点{rate:f}%', amount=extra_tax,
                currency='CNY', is_discount=False)
            session.add(charge)
            charges.append(charge)
        version.invoice_tax_amount = tax
    discount = sum((charge.amount for charge in charges if charge.is_discount), ZERO)
    # 运费只按**分类码**认，不按说明文字里含"运费"去猜（口径明确要求：
    # 一句写错的说明不该改变金额归属）。
    logistics = sum(
        (charge.amount for charge in charges if is_logistics_charge(charge)), ZERO
    )
    other_charge = sum(
        (
            charge.amount
            for charge in charges
            if not charge.is_discount and not is_logistics_charge(charge)
        ),
        ZERO,
    )
    charge_amount = logistics + other_charge
    # 总额可被折扣抵消，但各合计仍须独立存入 Numeric(16,2)。
    for amount, label in (
        (charge_amount, "附加费用合计"),
        (logistics, "运费合计"),
        (other_charge, "其他费用合计"),
        (discount, "优惠合计"),
    ):
        _assert_money_in_range(amount, label=label)
    version.subtotal_amount = subtotal.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    version.charge_amount = charge_amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    # 只切换系统预置条款，保留业务员与客户另行约定的内容。
    if version.distribution_pricing:
        ensure_distribution_freight(charges)
        version.delivery_terms = DISTRIBUTION_TERMS
    elif version.delivery_terms in (settings_service.DEFAULT_DELIVERY_TERMS, COMPANY_DELIVERY_TERMS):
        company_paid = any(is_logistics_charge(c) and c.freight_payer == "company" for c in charges)
        version.delivery_terms = COMPANY_DELIVERY_TERMS if company_paid else settings_service.DEFAULT_DELIVERY_TERMS
    version.logistics_amount = logistics.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    version.other_charge_amount = other_charge.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    version.discount_amount = discount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    # 统一定点舍入（方案 §5）：与订单侧 amount 口径一致，避免出现 3 位小数的总额
    _assert_money_in_range(subtotal + charge_amount + discount, label="订单总额")
    version.total_amount = (subtotal + charge_amount + discount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def quote_freight_unconfirmed_reason(charges: list[QuoteCharge], version: QuoteVersion | None = None) -> str | None:
    """报价阶段只拦截已有费用中的冲突或未确认金额，正式下单另查承担方和金额。"""
    if getattr(version, "distribution_pricing", False):
        return DISTRIBUTION_CONFLICT if has_customer_freight(charges) else None
    logistics = [c for c in charges if is_logistics_charge(c)]
    unconfirmed = [c for c in logistics if c.logistics_confirmed_at is None]
    if unconfirmed:
        names = "、".join(
            (c.description or f"物流费用编号 {c.id}") for c in unconfirmed
        )
        return f"请在「金额汇总」确认运费（{names}）或删除该费用"
    return None


async def moq_warning(session: AsyncSession, sku_id: int | None, quantity: Decimal) -> str | None:
    """MOQ 提示（方案 §4.1）：数量低于起订量给提示不拦截——拦截与否由业务拍板。"""
    if sku_id is None:  # 定制项没有 SKU，也就没有起订量可谈
        return None
    sku = await session.get(Sku, sku_id)
    if sku is not None and sku.moq and quantity < sku.moq:
        return f"SKU {sku.sku_code}：数量 {quantity} 低于起订量 {sku.moq}，请与生产确认能否接单"
    return None


async def master_confirmation_problems(session: AsyncSession, *, version_id: int) -> list[str]:
    """Check saved quote-line contents without looking up the current catalog."""
    rows = (await session.execute(
        select(QuoteItem.sku_id, QuoteItem.sku_code_snapshot,
               QuoteItem.sku_name_snapshot, QuoteItem.unit_snapshot)
        .where(QuoteItem.quote_version_id == version_id, QuoteItem.sku_id.is_not(None))
    )).all()
    problems = []
    for sku_id, code, name, unit in rows:
        missing = master_service.missing_quote_fields({"name": name, "unit": unit})
        if missing:
            problems.append(f"{code or f'SKU编号 {sku_id}'}：缺{'、'.join(missing)}")
    return problems


def item_cost_problems(items: list[QuoteItem]) -> list[dict]:
    """只返回完整性和定位信息，不返回成本金额。历史未知快照不能冒充完整。"""
    problems = []
    for item in items:
        if item.cost_complete_snapshot is True and item.cost_present_snapshot is not False:
            continue
        label = item.sku_code_snapshot or item.sku_name_snapshot or f"明细 {item.id}"
        reason = (
            "成本未维护" if item.cost_present_snapshot is False
            else "成本未填完整" if item.cost_complete_snapshot is False
            else "历史成本完整性未确认"
        )
        problems.append({"item_id": item.id, "sku_id": item.sku_id,
                         "label": label, "reason": reason})
    return problems


async def ensure_items_cost_complete(session: AsyncSession, *, version_id: int, check_inquiry_approval: bool = True) -> None:
    items = await version_items(session, version_id)
    from app.modules.oa.business_gates import require_inquiry_items_approved
    if check_inquiry_approval:
        await require_inquiry_items_approved(session, items)
    problems = item_cost_problems(items)
    if not items:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "报价没有明细，不能正式报价", 422)
    if problems:
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            "成本尚未完整确认，只能保存草稿，不能提交、发送、对客导出或转订单："
            + "；".join(f"{p['label']}：{p['reason']}" for p in problems)
            + "。请在价格中心补齐成本（确实没有的费用明确填0），再回报价更新草稿明细；"
              "已锁定版本请新建版本核对，历史快照不会自动改写。",
            422,
        )


async def ensure_items_master_confirmed(session: AsyncSession, *, version_id: int) -> None:
    """Require the customer-facing name on saved SKU lines."""
    problems = await master_confirmation_problems(session, version_id=version_id)
    if not problems:
        return
    raise AppError(
        ErrorCode.STATUS_NOT_ALLOWED,
        "以下明细的商品资料不完整，不能正式报价："
        + "；".join(problems)
        + "。请在产品中心补齐资料，再刷新报价明细。已锁定的报价请新建版本。",
        422,
    )


async def ensure_freight_confirmed(session: AsyncSession, *, version_id: int) -> None:
    """报价审批和导出只校验已录入的运费。正式下单使用 order_freight_reason。"""
    charges = await version_charges(session, version_id)
    reason = quote_freight_unconfirmed_reason(charges, await session.get(QuoteVersion, version_id))
    if reason is None:
        return
    raise AppError(ErrorCode.STATUS_NOT_ALLOWED, f"{reason}。", 422)


async def ensure_version_pdf_exportable(session: AsyncSession, version: QuoteVersion) -> None:
    """PDF 下载与只读诊断共用业务检查；不渲染文件或写业务事实。"""
    from app.core.trade_mode import reject_foreign_currency

    reject_foreign_currency(version.currency, label="该报价单")
    if version.approval_status != "approved":
        raise AppError(ErrorCode.APPROVAL_PENDING, "报价未通过审批，不能生成正式报价 PDF", 422)
    await ensure_items_cost_complete(session, version_id=version.id)
    if version.sent_at is None:
        await ensure_items_master_confirmed(session, version_id=version.id)
    await ensure_freight_confirmed(session, version_id=version.id)


async def version_charges(session: AsyncSession, version_id: int) -> list[QuoteCharge]:
    """这一版的所有附加费用（含折扣行），按排序号与 id 稳定排序。"""
    return list(
        (
            await session.execute(
                select(QuoteCharge)
                .where(QuoteCharge.quote_version_id == version_id)
                .order_by(QuoteCharge.sort_no.asc(), QuoteCharge.id.asc())
            )
        ).scalars().all()
    )


async def copy_version_charges(
    session: AsyncSession, *, source_id: int, target_version: QuoteVersion
) -> int:
    """把源版本的费用行整份抄到目标版本，返回复制条数。

    新建版本与复制报价均保留已有费用，不为缺省运费增加占位行。

    运费的**确认时刻一并带过来**：源版本的运费是业务按承运商确认过的实际金额
    （口径：客户全额承担、公司原额代收代付），这个事实对同一笔生意的新版本
    仍然成立。金额对金额、口径对口径地照抄，不重新猜。
    要改金额就改，`mark_logistics_confirmed` 会重新打确认时刻。

    ⚠️ 折扣原样带过来（库里是负数），与 `recalc_version` 的代数相加约定一致；
    这里**不重新归一符号**，否则一个已经是负数的折扣会被翻成正数、把总额加上去。
    """
    source = await session.get(QuoteVersion, source_id)
    target_version.invoice_type = source.invoice_type
    target_version.price_includes_tax = source.price_includes_tax
    target_version.invoice_tax_rate = source.invoice_tax_rate
    target_version.invoice_tax_amount = source.invoice_tax_amount
    copied = 0
    for charge in await version_charges(session, source_id):
        session.add(
            QuoteCharge(
                quote_version_id=target_version.id,
                charge_type=charge.charge_type,
                description=charge.description,
                amount=charge.amount,
                currency=charge.currency,
                is_discount=charge.is_discount,
                sort_no=charge.sort_no,
                logistics_confirmed_at=charge.logistics_confirmed_at,
                freight_payer=charge.freight_payer,
                company_freight=charge.company_freight,
            )
        )
        copied += 1
    return copied


async def version_items(session: AsyncSession, version_id: int) -> list[QuoteItem]:
    return list(
        (
            await session.execute(
                select(QuoteItem)
                .where(QuoteItem.quote_version_id == version_id)
                .order_by(QuoteItem.id.asc())
            )
        ).scalars().all()
    )


async def price_drift(
    session: AsyncSession, *, version: QuoteVersion
) -> dict:
    """A09 后半：草稿版本的"价格已有更新"检测。

    逐明细按当前条件重查适用价，与快照拟报价比对：
    - `price_source` 非空的明细（系统带价）价格或来源变了 → drift；
    - `price_source` 为空的明细（销售手工价）只提示参考，不算强制漂移，
      刷新时也**不会**覆盖它们（方案 §5：手工调整不得被无提示覆盖）。
    """
    if version.distribution_pricing:
        return {"any_drift": False, "items": []}
    quote = await session.get(Quote, version.quote_id)
    items = await version_items(session, version.id)
    customer = await session.get(Customer, quote.customer_id) if quote else None
    rows: list[dict] = []
    any_drift = False
    for item in items:
        # 定制项（场景09）没有 SKU，查不到适用价也不该被刷新覆盖：
        # 它们走的是人工核价，硬套价格规则只会报错或算出没意义的值
        if item.sku_id is None:
            rows.append(
                {
                    "item_id": item.id,
                    "sku_code": item.sku_code_snapshot,
                    "quoted_price": _f(item.quoted_price),
                    "current_applicable": None,
                    "source": "定制人工核价",
                    "hand_priced": True,
                    "drift": False,
                }
            )
            continue
        lookup_values: dict[str, Decimal | None] = {}
        lookup = (
            await pricing_service.lookup_applicable_price(
                session, customer=customer, sku_id=item.sku_id, quantity=item.quantity,
                snapshot_out=lookup_values,
            )
            if customer is not None
            else {"status": "pending", "unit_price": None, "source": None}
        )
        current = None
        if lookup["status"] == "ok" and lookup["unit_price"] is not None:
            current, _ = convert_cny_to(
                lookup_values["unit_price"],
                to_currency=version.currency,
            )
        hand_priced = item.price_source is None
        drift = bool(
            not hand_priced
            and current is not None
            and abs(current - item.quoted_price) > Decimal("0.01")
        )
        if drift:
            any_drift = True
        rows.append(
            {
                "item_id": item.id,
                "sku_code": item.sku_code_snapshot,
                "quoted_price": _f(item.quoted_price),
                "current_applicable": _f(current) if current is not None else None,
                "source": lookup.get("source_label"),
                "hand_priced": hand_priced,
                "drift": drift,
            }
        )
    return {"any_drift": any_drift, "items": rows}


async def refresh_prices(
    session: AsyncSession, *, version: QuoteVersion, user
) -> dict:
    """把系统带价的明细刷新到当前适用价；手工价明细原样保留。"""
    quote = await session.get(Quote, version.quote_id)
    items = await version_items(session, version.id)
    if version.distribution_pricing:
        return {"refreshed": 0, "skipped": len(items)}
    customer = await session.get(Customer, quote.customer_id)
    refreshed = 0
    skipped = 0
    for item in items:
        # 定制项（场景09）没有 SKU：人工核价，不参与系统带价刷新
        if item.sku_id is None:
            skipped += 1
            continue
        if item.price_source is None:
            skipped += 1
            continue
        lookup_values: dict[str, Decimal | None] = {}
        lookup = await pricing_service.lookup_applicable_price(
            session, customer=customer, sku_id=item.sku_id, quantity=item.quantity,
            snapshot_out=lookup_values,
        )
        if lookup["status"] != "ok" or lookup["unit_price"] is None:
            skipped += 1
            continue
        new_price, _ = convert_cny_to(
            lookup_values["unit_price"],
            to_currency=version.currency,
        )
        rebuilt = await build_item_snapshot(
            session,
            version=version,
            sku_id=item.sku_id,
            quantity=item.quantity,
            customer_id=quote.customer_id,
            quoted_price=new_price,
            logistics_cost=None,
            opportunity_item_id=item.opportunity_item_id,
            spec_snapshot=None,
            remark=item.remark,
            role_codes=user.roles,
            price_source=lookup["source"],
            customer_level_snapshot=(customer.level or "").strip() or None if customer else None,
        )
        for field in (
            "quantity", "quoted_price", "cost_snapshot", "cost_complete_snapshot",
            "cost_present_snapshot", "logistics_cost_snapshot",
            "standard_price_snapshot", "recommended_price_snapshot", "minimum_price_snapshot",
            "profit_snapshot", "profit_rate_snapshot", "price_source",
            "customer_level_snapshot", "approval_required", "approval_reason",
        ):
            setattr(item, field, getattr(rebuilt, field))
        refreshed += 1
    await session.flush()
    await recalc_version(session, version)
    return {"refreshed": refreshed, "skipped": skipped}


async def refresh_cost_snapshots(session: AsyncSession, *, version: QuoteVersion, user) -> dict:
    """显式更新草稿成本，保留成交单价、数量及对客主数据快照。"""
    await ensure_version_editable(version)
    quote = await session.get(Quote, version.quote_id)
    items = await version_items(session, version.id)
    refreshed = 0
    for item in items:
        if item.sku_id is None:
            continue
        rebuilt = await build_item_snapshot(
            session, version=version, sku_id=item.sku_id, quantity=item.quantity,
            customer_id=quote.customer_id, quoted_price=item.quoted_price,
            logistics_cost=item.logistics_cost_snapshot,
            opportunity_item_id=item.opportunity_item_id,
            spec_snapshot=item.spec_snapshot, remark=item.remark, role_codes=user.roles,
        )
        for field in ("cost_snapshot", "package_cost_snapshot", "cost_complete_snapshot",
                      "cost_present_snapshot", "minimum_price_snapshot", "profit_snapshot",
                      "profit_rate_snapshot", "approval_required", "approval_reason"):
            setattr(item, field, getattr(rebuilt, field))
        refreshed += 1
    await session.flush()
    await recalc_version(session, version)
    return {"refreshed": refreshed}


@dataclass
class QuotePriceAssessment:
    min_margin: Decimal
    offending: list[dict]
    item_reasons: dict[int, str]
    floors: dict[int, Decimal]


async def assess_quote_prices(
    session: AsyncSession,
    *,
    quote: Quote,
    version: QuoteVersion,
    items: list[QuoteItem],
    user_roles: list[str],
    can_see_floor: bool = False,
) -> QuotePriceAssessment:
    """草稿预览与正式提交共用价格判定。只读，超权限后由提交入口按规则路由。"""
    min_margin, _ = await pricing_service.resolve_min_margin(session, user_roles)
    discount_limit = await pricing_service.resolve_discount_limit(session, user_roles)
    discount_limit_pct = (
        Decimal(str(discount_limit)) * 100 if discount_limit is not None else None
    )
    currency_code = (version.currency or "CNY").upper()
    # 外币死行拆除（主人确认无外币数据）：非 CNY 显式拒绝，档位金额直取人民币原值
    if currency_code != "CNY":
        raise AppError(
            ErrorCode.STATUS_NOT_ALLOWED,
            f"版本币种是 {currency_code}：本系统只支持人民币，外币折算已拆除",
            400,
        )
    from .tax import goods_tax, net_unit_price
    included_tax = (version.invoice_tax_amount or ZERO) if version.price_includes_tax else ZERO
    # 按优惠后的商品净额核价，税费、代收运费和其他附加费用不能掩盖让价。
    cost_includes_freight = version_logistics_in_base_cost(version)
    goods_net = version.subtotal_amount - included_tax + (version.discount_amount or ZERO)

    def assessed_price(item):
        if version.price_includes_tax:
            return net_unit_price(item.quoted_price, version.invoice_tax_rate or ZERO)
        return item.quoted_price

    # ---- 绝对底价（D7 判定层）：命中即 422 硬拒，不生成任何可批的审批单 ----
    # 必须排在审批规则引擎（免审/极速通道）之前：auto_pass 不能把低于硬底的价放过去，
    # 否则"任何人都不能通过"就是空话。保护价走"生成审批单让人批"，这里走"直接拒绝"，
    # 两者严格分开。合法出口写在报错文案里：调价留审计 / 样品 / 清库存特殊通道。
    hard_mode = await settings_service.get_text(session, "hard_floor", "mode", "off")
    if hard_mode in ("cost", "cost_markup"):
        markup = Decimal(
            str(await settings_service.get_number(session, "hard_floor", "markup_ratio", 0.0))
        )
        factor = (Decimal(1) + markup) if hard_mode == "cost_markup" else Decimal(1)
        eps = Decimal("0.0001")
        hard_hits: list[str] = []
        weighted_floor_total = ZERO
        total_qty = ZERO
        for item in items:
            item_cost = item_unit_product_cost(item, includes_freight=cost_includes_freight)
            if item_cost <= 0:
                # 无成本记录：硬底无从计算，由保护价/利润判定兜住（A06 同口径）
                continue
            price_cny = assessed_price(item)
            floor_cny = item_cost * factor
            if price_cny < floor_cny - eps:
                # 脱敏纪律：底价由成本推出（mode=cost 时就是成本本身），
                # 只对价格管理员带数字，销售只看到"低于绝对底价"这一结论
                hard_hits.append(
                    f"明细 {item.sku_code_snapshot}：折人民币 ¥{price_cny:.2f}"
                    + (
                        f" 低于绝对底价 ¥{floor_cny:.2f}" if can_see_floor else " 低于公司绝对底价"
                    )
                )
            weighted_floor_total += floor_cny * item.quantity
            total_qty += item.quantity
        # 整单优惠摊到单价后的加权均价同样不得低于加权硬底
        if not hard_hits and total_qty:
            revenue_cny = goods_net
            # 零/负产品收入也必须硬拒；代收运费不能抵消优惠后的产品亏损。
            if revenue_cny is not None:
                avg_price = revenue_cny / total_qty
                avg_floor = weighted_floor_total / total_qty
                if avg_price < avg_floor - eps:
                    hard_hits.append(
                        f"整单（优惠摊后加权均价 ¥{avg_price:.2f}）"
                        + (
                            f"低于加权绝对底价 ¥{avg_floor:.2f}" if can_see_floor
                            else "低于公司加权绝对底价"
                        )
                    )
        if hard_hits:
            raise AppError(
                ErrorCode.PRICE_BELOW_HARD_FLOOR,
                "报价低于公司绝对底价，任何审批都无法通过，已拒绝提交（"
                + "；".join(hard_hits)
                + "）。合法出口：请价格管理员调整价格档位并留审计，"
                "或改走样品 / 清库存等特殊通道",
                422,
            )

    # 只豁免不低于当前有效约定价的明细。整单额外优惠会使约定价失效。
    sku_ids = {item.sku_id for item in items if item.sku_id is not None}
    agreements = await pricing_service.find_customer_prices(
        session, customer_id=quote.customer_id, sku_ids=sku_ids,
    )
    special_exempt = set()
    if (version.discount_amount or ZERO) >= ZERO:
        for item in items:
            agreement = agreements.get(item.sku_id)
            if agreement is not None and assessed_price(item) >= agreement.agreed_price:
                special_exempt.add(item.id)
    regular_items = [item for item in items if item.id not in special_exempt]
    # 混合报价只对普通行拆税。先汇总含税货款再拆一次，避免四位未税单价乘大数量放大误差。
    regular_net = goods_net
    if special_exempt and regular_items:
        regular_net = sum((line_amount(i.quantity, i.quoted_price) for i in regular_items), ZERO)
        if version.price_includes_tax:
            regular_net -= goods_tax(regular_net, version.invoice_tax_rate or ZERO, included=True)

    # 保护价可能在草稿建立后上调。保留更严的旧快照，显式重新核价才更新快照。
    customer = await session.get(Customer, quote.customer_id) if sku_ids else None
    rules = await pricing_service.find_price_rules(
        session, sku_ids={i.sku_id for i in regular_items if i.sku_id is not None},
        customer_level=customer.level if customer else None,
    )
    floors: dict[int, Decimal] = {}
    for item in regular_items:
        rule = rules.get(item.sku_id)
        agreement = agreements.get(item.sku_id)
        cost = item_unit_product_cost(item, includes_freight=cost_includes_freight)
        role_floor = cost / (1 - min_margin) if 0 < min_margin < 1 else cost
        floors[item.id] = max(
            role_floor,
            item.minimum_price_snapshot or ZERO,
            (rule.minimum_price or ZERO) if rule else ZERO,
            (agreement.minimum_price or ZERO) if agreement else ZERO,
        )

    offending: list[dict] = []
    item_reasons: dict[int, str] = {}
    for item in items:
        if item.id in special_exempt:
            continue
        base_cost = item_unit_product_cost(item, includes_freight=cost_includes_freight)
        price = assessed_price(item)
        price_cny = price
        # ⚠️ **成本不完整、且这条明细没有保护价可依据 → 必须审批**
        # （第七批 P1-1 的最后一块）。
        #
        # 这一段是"提交审批时按快照**重判**一遍"——它会覆盖核价时得出的
        # `item.approval_required`。核价引擎那边已经把"成本不完整"算进去了，
        # 但**这里重判时没看完整性**，于是又被改回 False：实测
        # "只填采购成本 10 + 报价 100"提交后仍然是
        # `approval_required=False 未超出权限，报价已通过`。
        #
        # 有记录但缺项必须人工审批（包含合计为零）；无记录继续走保护价判据。
        if item_cost_is_incomplete(item):
            item_reasons[item.id] = (
                "该明细的成本不完整（成本记录里有未填写的项），"
                "按残缺成本算出的毛利不可信，"
                "需要人工审批；补齐成本四项后自动恢复"
            )
            offending.append(
                {
                    "sku_code": item.sku_code_snapshot,
                    "quoted_price": price,
                    "quoted_price_cny": price_cny,
                    "minimum_price": None,
                    "profit_rate": None,
                }
            )
            continue
        if base_cost <= 0:
            # A06/D5：成本快照为 0 说明"没有成本记录"而不是"成本为零"。
            # 利润类判定（授权底价/负利润/利润率）全部无从谈起，停用；
            # 保护价是绝对口径，仍然生效。
            floor = floors[item.id]
            if price_cny < floor:
                item_reasons[item.id] = (
                    f"报价 ¥{price_cny:.2f}（折人民币）低于最低保护价 ¥{floor:.2f}"
                    f"（该明细无成本记录，利润未评估）"
                )
                offending.append(
                    {
                        "sku_code": item.sku_code_snapshot,
                        "quoted_price": price,
                        "quoted_price_cny": price_cny,
                        "minimum_price": floor,
                        "profit_rate": None,
                    }
                )
            continue
        profit = price_cny - base_cost
        profit_rate = (profit / price_cny) if price_cny else ZERO
        floor = floors[item.id]
        if price_cny < floor or profit_rate < min_margin - Decimal("0.000001"):
            item_reasons[item.id] = (
                f"报价 ¥{exact_decimal_text(price_cny)} 低于最低允许价 ¥{exact_decimal_text(floor)}"
                if price_cny < floor else
                f"利润率 {exact_decimal_text(profit_rate * 100)}% 低于授权要求 {exact_decimal_text(min_margin * 100)}%"
            )
            offending.append(
                {
                    "sku_code": item.sku_code_snapshot,
                    "quoted_price": price,
                    "quoted_price_cny": price_cny,
                    "minimum_price": floor,
                    "profit_rate": float(profit_rate),  # 纯比率保留 float（Q3）
                }
            )

    # 成本缺失时折扣限制仍有效；所有明细都按申请人的当前角色重新判定。
    if discount_limit_pct is not None:
        for item in regular_items:
            discount_pct = pricing_service.discount_percentage(
                assessed_price(item), item.standard_price_snapshot
            )
            if discount_pct <= discount_limit_pct:
                continue
            discount_reason = (
                f"折扣 {discount_pct:.2f}% 超过角色上限 {discount_limit_pct:.2f}%"
            )
            item_reasons[item.id] = "；".join(
                part for part in (item_reasons.get(item.id), discount_reason) if part
            )
            offending.append({"sku_code": item.sku_code_snapshot, "reason": discount_reason})
        # 整单优惠也不得绕过折扣限制。没有标准价的定制项不假定标准价。
        if regular_items and all(item.standard_price_snapshot is not None and item.standard_price_snapshot > 0 for item in regular_items):
            standard_total = sum(
                (line_amount(item.quantity, item.standard_price_snapshot) for item in regular_items), ZERO
            )
            discount_pct = pricing_service.discount_percentage(regular_net, standard_total)
            if discount_pct > discount_limit_pct:
                offending.append({"sku_code": "整单（优惠后）", "reason":
                    f"整单折扣 {discount_pct:.2f}% 超过角色上限 {discount_limit_pct:.2f}%"})
        elif version.discount_amount < 0:
            offending.append({"sku_code": "整单（优惠后）", "reason":
                "包含无标准价明细，无法核对整单优惠是否超出角色折扣上限，需审批"})

    # ---- 整单金额必须为正（2026-10-10 修 issue #3）----
    #
    # ⚠️ 从前这里是 `if revenue and revenue > 0:` —— **总额为 0 或负数时整段跳过**，
    # 于是整单优惠把应付打到 -66.29 元也照样 `approval_required=False` 直接批准
    # （实测：明细 28.71、成本 20，优惠 95/100/150 → 总额 -66.29/-71.29/-121.29，
    # 三次全部 `code=0 未超出权限，报价已通过`）。
    # 业务上不存在"客户倒收钱"的报价，所以它跟"低于绝对底价"是同一类：
    # **任何审批都不该放过**，因此在这里硬拒（422），不生成可批的审批单。
    # 与下面硬底价那段同一个范式，出口文案也照它的写法给。
    _total_for_check = (
        version.total_amount
    ) or ZERO
    if _total_for_check <= 0:
        raise AppError(
            ErrorCode.PRICE_BELOW_HARD_FLOOR,
            f"报价整单金额为 ¥{_total_for_check:.2f}，为零或负数，任何审批都无法通过，"
            "已拒绝提交。请检查明细金额与整单优惠是否把总额打到了 0 以下；"
            "合法出口：免费样品 / 清库存等特殊业务请走各自通道（另立零元单据），"
            "不要在正常报价上用优惠把总额抵消掉。",
            422,
        )

    # A10（方案 §7.1）：整单有效金额判定。
    # 逐项全过 ≠ 整体能过：整单优惠（is_discount 附加费）摊下来后，
    # 整单利润率/加权均价可能已跌破授权——不能逐项检查后就直接放行。
    #
    # 运费分离口径（2026-10-09）：**收入与成本两边必须同时排除代收代付的运费**。
    #   - 收入侧：应收总额里含运费，但那笔钱是替客户转交给承运商的，不是公司的收入；
    #   - 成本侧：运费也不进产品成本。
    # 只排除一边会算出一个假的利润率 —— 只排收入 → 利润率被压得极低（误触审批）；
    # 只排成本 → 利润率被抬得极高（该拦的拦不住）。两边都不排 → 靠运费收入
    # 抵消产品低价，正是口径明确禁止的。
    #
    if regular_items:
        # 存在无成本明细时，整单利润率等于"拿 0 成本算出来的"，不可信——
        # 利润率维度跳过（D5），加权保护价是绝对口径仍生效
        any_missing_cost = any(
            item_unit_product_cost(item, includes_freight=cost_includes_freight) <= 0
            for item in regular_items
        )
        revenue_cny = regular_net
        cost_total = sum(
            (
                item_unit_product_cost(item, includes_freight=cost_includes_freight)
                * item.quantity
                for item in regular_items
            ),
            ZERO,
        )
        whole_margin = ((revenue_cny - cost_total) / revenue_cny) if revenue_cny else ZERO
        # 逐行按货款相同的精度汇总，整单差一分钱也要核对，不能用单价容差乘以件数。
        floor_total = sum((line_amount(i.quantity, floors[i.id]) for i in regular_items), ZERO)
        weighted_floor_hit = revenue_cny < floor_total
        if (
            not any_missing_cost and min_margin > ZERO
            and whole_margin < min_margin - Decimal("0.000001")
        ) or weighted_floor_hit:
            reason = (
                f"整单有效金额 ¥{revenue_cny:.2f}（含整单优惠）利润率 {exact_decimal_text(whole_margin * 100)}%"
                f"（授权 {min_margin * 100:.0f}%）"
            )
            if weighted_floor_hit:
                reason += "，优惠后货款低于整单核价底线"
            offending.append(
                {
                    "sku_code": "整单（优惠后）",
                    "quoted_price_cny": revenue_cny,
                    "profit_rate": float(whole_margin),
                    "reason": reason,
                }
            )

    return QuotePriceAssessment(min_margin, offending, item_reasons, floors)


async def submit_for_approval(
    session: AsyncSession,
    *,
    quote: Quote,
    version: QuoteVersion,
    applicant_id: int,
    user_roles: list[str],
    reason: str | None = None,
    can_see_floor: bool = False,
) -> tuple[ApprovalInstance | None, bool]:
    """提交审批。若没有任何明细超出权限，则直接通过，不进审批流。

    是否需要审批以**申请人的价格权限**重新判定，而不是信前端传来的标志位。
    """
    if version.approval_status in ("pending", "approved"):
        raise AppError(ErrorCode.STATUS_NOT_ALLOWED, "该版本已提交或已通过，无需重复提交")

    items = await version_items(session, version.id)
    if not items:
        raise AppError(ErrorCode.REQUIRED_FIELD_MISSING, "报价单没有任何明细，不能提交")
    await ensure_items_cost_complete(session, version_id=version.id)
    await _check_registered_costs(session, items)
    # 价格审批时可暂不填运费，已录入的费用须有效。
    await ensure_freight_confirmed(session, version_id=version.id)

    assessment = await assess_quote_prices(
        session, quote=quote, version=version, items=items,
        user_roles=user_roles, can_see_floor=can_see_floor,
    )
    for item in items:
        item.approval_reason = assessment.item_reasons.get(item.id)
        item.approval_required = item.id in assessment.item_reasons
    offending = assessment.offending
    min_margin = assessment.min_margin
    currency_code = (version.currency or "CNY").upper()
    tier_amount = total_amount_cny = version.total_amount or ZERO
    version.submitted_at = datetime.now(UTC)
    version.approval_required = bool(offending)

    if not offending:
        version.approval_status = "approved"
        version.approved_at = datetime.now(UTC)
        quote.status = "approved"
        return None, False

    definition = (
        await session.execute(
            select(ApprovalDefinition).where(ApprovalDefinition.code == "quote_low_price")
        )
    ).scalar_one_or_none()
    if definition is None:
        definition = ApprovalDefinition(
            code="quote_low_price",
            name="报价低价审批",
            business_type="quote_version",
            status="active",
        )
        session.add(definition)
        await session.flush()

    # ---- 审批规则引擎（设计稿 `_6` 的国内业务版）----
    # 走到这里说明有明细超权限。规则在金额分档**之前**求值，第一条命中的生效：
    #   auto_pass       → 提交即通过（留一条闭环审批单与规则痕迹）
    #   express         → 跳过高层级，一律第一级（主管）审
    #   exception_route → 正常分档 + 末尾追加会签节点
    # 没有规则命中 → 原金额分档逻辑不变。
    from app.modules.approval import rules_engine

    decision = await rules_engine.route(
        session, quote=quote, version=version, items=items
    )
    rule_trace: dict | None = None
    co_sign: dict | None = None
    force_first_level = False
    if decision is not None:
        rule_trace = decision.trace()
        rule_trace["effect"] = rules_engine.effect_summary(decision.kind, decision.action)
        incomplete_cost = any(item_cost_is_incomplete(i) for i in items)
        if decision.kind == "auto_pass" and incomplete_cost:
            rule_trace["blocked_reason"] = "成本记录缺项，必须人工审批"
            rule_trace["effect"] = "免审未执行：成本记录缺项，转人工审批"
        if decision.kind == "auto_pass" and not incomplete_cost:
            version.approval_status = "approved"
            version.approved_at = datetime.now(UTC)
            quote.status = "approved"
            instance = ApprovalInstance(
                definition_id=definition.id,
                business_type="quote_version",
                business_id=version.id,
                applicant_id=applicant_id,
                status="approved",
                current_node=None,
                finished_at=datetime.now(UTC),
                # JSONB 留痕：Decimal 按原值字符串存（批1 口径），可精确复算。
                summary=json_safe({
                    "quote_no": quote.quote_no,
                    "version_no": version.version_no,
                    "reason": reason,
                    "offending": offending,
                    # 免审留痕同样按人民币口径（与下面那条审批单同一份取数）
                    "total_amount": total_amount_cny,
                    "original_amount": version.total_amount or Decimal(0),
                    "currency": currency_code,
                    "exchange_rate": None,  # 外币死行拆除：CNY 恒 None，字段形状保留
                    "auto_passed": True,
                    "rule_trace": rule_trace,
                }),
            )
            session.add(instance)
            await session.flush()
            session.add(
                ApprovalRecord(
                    approval_instance_id=instance.id,
                    node_code="rule_engine",
                    approver_id=applicant_id,
                    action="auto_pass",
                    comment=f"命中免审规则「{decision.rule_name}」：{rule_trace['effect']}",
                )
            )
            return instance, True
        if decision.kind == "express":
            force_first_level = True
        elif decision.kind == "exception_route":
            co_sign = {
                "permission_code": "quote:finance_approve",
                "label": decision.action.get("add_node_label") or "财务会签",
                "veto": bool(decision.action.get("veto", True)),
                "status": "pending",
            }

    # 审批分级：按报价总额决定走到哪一级，并记录这一级谁有权批（快照，避免中途改配置影响在途审批）
    # ⚠️ 分档用的人民币金额来自上面 `total_amount_cny`（外币按下单版本快照汇率折算）：
    # 拿原币数字比档位，USD 10000 会落进"≤50000"的主管档（第二轮审查 P2，2026-10-12）。
    levels = await settings_service.get_list(session, "approval_levels")
    amount = total_amount_cny
    node = None
    if force_first_level and levels:
        node = levels[0]  # 极速通道：一律落到第一级（主管）
    else:
        for level in levels:
            max_amount = level.get("max_amount")
            cap = "" if max_amount is None else str(max_amount).strip()
            if not cap or tier_amount <= Decimal(cap):
                node = level
                break
    if node is None and levels:
        node = levels[-1]
    node_code = str((node or {}).get("node") or "manager")
    node_label = str((node or {}).get("label") or "主管")
    node_roles = list((node or {}).get("role_codes") or [])

    summary = {
        "quote_no": quote.quote_no,
        "version_no": version.version_no,
        "reason": reason,
        "offending": offending,
        "authorized_min_margin": float(min_margin),
        # 分档金额（人民币）与原币金额分开留痕：审批人要能看出"客户那张单上是多少钱"，
        # 也要能复算"为什么走到这一级"（第二轮审查 P2，2026-10-12）
        "total_amount": amount,
        "tier_amount_cny": amount,
        "original_amount": version.total_amount or Decimal(0),
        "currency": currency_code,
        "exchange_rate": None,  # 外币死行拆除：CNY 恒 None，字段形状保留
        "node_label": node_label,
        "node_role_codes": node_roles,
    }
    if rule_trace:
        summary["rule_trace"] = rule_trace
    if co_sign:
        summary["co_sign"] = co_sign

    instance = ApprovalInstance(
        definition_id=definition.id,
        business_type="quote_version",
        business_id=version.id,
        applicant_id=applicant_id,
        status="pending",
        current_node=node_code,
        # JSONB 留痕：Decimal 按原值字符串存（批1 口径），可精确复算。
        summary=json_safe(summary),
    )
    session.add(instance)
    await session.flush()
    session.add(
        ApprovalRecord(
            approval_instance_id=instance.id,
            node_code="submit",
            approver_id=applicant_id,
            action="submit",
            comment=reason,
        )
    )
    version.approval_status = "pending"
    quote.status = "pending_approval"
    return instance, True


async def latest_approval(session: AsyncSession, version_id: int) -> ApprovalInstance | None:
    return (
        await session.execute(
            select(ApprovalInstance)
            .where(
                ApprovalInstance.business_type == "quote_version",
                ApprovalInstance.business_id == version_id,
            )
            .order_by(ApprovalInstance.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def approval_records(session: AsyncSession, instance_id: int) -> list[dict]:
    rows = (
        await session.execute(
            select(ApprovalRecord, User.name)
            .outerjoin(User, User.id == ApprovalRecord.approver_id)
            .where(ApprovalRecord.approval_instance_id == instance_id)
            .order_by(ApprovalRecord.id.asc())
        )
    ).all()
    return [
        {
            "id": record.id,
            "action": record.action,
            "node_code": record.node_code,
            "comment": record.comment,
            "approver_id": record.approver_id,
            "approver_name": name,
            "created_at": record.created_at,
        }
        for record, name in rows
    ]


async def customer_name(session: AsyncSession, customer_id: int) -> str | None:
    customer = await session.get(Customer, customer_id)
    return customer.name if customer else None


async def opportunity_items(session: AsyncSession, opportunity_id: int) -> list[OpportunityItem]:
    return list(
        (
            await session.execute(
                select(OpportunityItem)
                .where(OpportunityItem.opportunity_id == opportunity_id, OpportunityItem.archived_at.is_(None))
                .order_by(OpportunityItem.id.asc())
                .with_for_update()
            )
        ).scalars().all()
    )


#: 版本对比里**由成本派生**的字段（第七批 P1-4）。没有 `price:manage` 的人
#: 拿到它们就等于拿到了成本：`unit_cost` 直接是单位成本；`margin` 配合报价
#: 也能反推；`unit_floor` / `unit_standard` 在无价格规则时正是"成本 ÷ (1−利润率)"。
_COMPARISON_COST_FIELDS = (
    "cost_total",
    "profit_total",
    "margin",
    "avg_cost",
    "unit_cost",
    "unit_profit",
    "unit_floor",
    "unit_standard",
)


def strip_comparison_cost(payload: dict) -> dict:
    """把版本对比里的成本派生字段清空（**就地**改，返回同一个 dict）。

    版本汇总按 `serialize_item(can_see_cost=False)` 的口径隐藏成本与毛利。
    用户于2026-10-28明确决定：`diffs` 中的毛利/毛利率差额维持可见，
    即使它们可能用于推算成本；本函数不对这些差额执行脱敏。
    """
    for row in payload.get("versions", []):
        for key in _COMPARISON_COST_FIELDS:
            if key in row:
                row[key] = None
    return payload


async def version_comparison(session: AsyncSession, quote_id: int, *,
                             viewer_id: int | None = None, fallback_creator: int | None = None,
                             version_numbers: tuple[int, int] | None = None,
                             latest_pair: bool = False) -> dict:
    """报价多方案对比（PRD §15.2 + UI 设计稿 What-if A/B/C）。

    逐版本汇总「数量 / SKU 数 / 报价总额 / 成本 / 毛利 / 综合毛利率 / 均价」，
    并与**上一版**做逐项差异，让业务看清"改了什么导致利润变化"。
    全部基于版本内已落库的快照字段，不重算、不读当前价——历史版本必须可复现。

    ⚠️ **成本类的字段由调用方按权限裁剪**（第七批 P1-4）：本函数照常算全，
    路由层对没有 `price:manage` 的人调 `strip_comparison_cost`。
    从前这个接口只要求 `quote:view`，普通销售能直接读到完整成本、单位成本、
    利润与毛利率 —— 与核价接口的脱敏口径不一致，等于留了条后门。
    """
    stmt = select(QuoteVersion).where(QuoteVersion.quote_id == quote_id)
    if viewer_id is not None:
        stmt = stmt.where(or_(
            ~private_draft(QuoteVersion), draft_reader(QuoteVersion, viewer_id),
        ))
    if version_numbers is not None:
        stmt = stmt.where(QuoteVersion.version_no.in_(version_numbers))
    if latest_pair:
        stmt = stmt.order_by(QuoteVersion.version_no.desc()).limit(2)
    else:
        stmt = stmt.order_by(QuoteVersion.version_no.asc())
    versions = sorted((await session.execute(stmt)).scalars().all(), key=lambda v: v.version_no)
    if not versions:
        return {"versions": [], "diffs": [], "latest_version_id": None}

    version_ids = [v.id for v in versions]
    items = list(
        (
            await session.execute(
                select(QuoteItem)
                .where(QuoteItem.quote_version_id.in_(version_ids))
                .order_by(QuoteItem.id.asc())
            )
        ).scalars().all()
    )
    charges = list(
        (
            await session.execute(
                select(QuoteCharge)
                .where(QuoteCharge.quote_version_id.in_(version_ids))
                .order_by(QuoteCharge.sort_no.asc(), QuoteCharge.id.asc())
            )
        ).scalars().all()
    )

    items_by_version: dict[int, list[QuoteItem]] = {}
    for item in items:
        items_by_version.setdefault(item.quote_version_id, []).append(item)
    charges_by_version: dict[int, list[QuoteCharge]] = {}
    for charge in charges:
        charges_by_version.setdefault(charge.quote_version_id, []).append(charge)

    rows: list[dict] = []
    for version in versions:
        v_items = items_by_version.get(version.id, [])
        v_charges = charges_by_version.get(version.id, [])
        quantity = sum((item.quantity for item in v_items), ZERO)
        # 单件产品核价成本：口径**逐版**取（新旧版本可以并存，见 `item_unit_product_cost`）。
        # 新口径只算商品成本（运费代收代付，不进产品利润）；老版本仍含单件运费，
        # 这样汇总毛利才与明细的 `profit_snapshot` 对得上 —— 两边的口径必须同源。
        v_includes_freight = version_logistics_in_base_cost(version)
        cost_total = sum(
            (
                item_unit_product_cost(item, includes_freight=v_includes_freight)
                * item.quantity
                for item in v_items
            ),
            ZERO,
        )
        amount_total = sum((line_amount(item.quantity, item.quoted_price) for item in v_items), ZERO)
        included_tax = (version.invoice_tax_amount or ZERO) if version.price_includes_tax else ZERO
        net_amount = amount_total - included_tax
        profit_total = net_amount - cost_total if version.price_includes_tax else sum(
            (item.profit_snapshot * item.quantity
             + line_amount(item.quantity, item.quoted_price) - item.quoted_price * item.quantity
             for item in v_items), ZERO,
        )
        margin = (profit_total / net_amount) if net_amount else ZERO
        skus = {item.sku_id for item in v_items}
        rows.append(
            {
                "version_id": version.id,
                "version_no": version.version_no,
                "approval_status": version.approval_status,
                "currency": version.currency,
                "item_count": len(v_items),
                "sku_count": len(skus),
                "quantity": _f(quantity),
                "amount_total": _f(amount_total),
                "amount_total_exact": str(amount_total),
                "charge_amount": _f(version.charge_amount),
                "discount_amount": _f(version.discount_amount),
                "total_amount": _f(version.total_amount),
                "cost_total": _f(cost_total),
                "profit_total": _f(profit_total),
                "margin": float(margin) if margin is not None else None,  # 纯比率保留 float（Q3）
                "avg_price": _f(amount_total / quantity) if quantity else None,
                "avg_cost": _f(cost_total / quantity) if quantity else None,
                # 单件口径单独给一份，前端做滑杆测算时直接用，避免各自算错成本
                "unit_cost": _f(cost_total / quantity) if quantity else None,
                "unit_price": _f(amount_total / quantity) if quantity else None,
                "unit_profit": _f(profit_total / quantity) if quantity else None,
                # 整版加权的价格基准线：单 SKU 的建议价/最低价跟"整版均价"没法直接比，
                # 加权之后滑杆上的价格就能和它们逐条对照。
                "unit_floor": (
                    _f(
                        sum(
                            ((item.minimum_price_snapshot or ZERO) * item.quantity for item in v_items),
                            ZERO,
                        )
                        / quantity
                    )
                    if quantity
                    else None
                ),
                "unit_standard": (
                    _f(
                        sum(
                            (
                                (item.standard_price_snapshot or ZERO) * item.quantity
                                for item in v_items
                            ),
                            ZERO,
                        )
                        / quantity
                    )
                    if quantity
                    else None
                ),
                "unit_recommended": (
                    _f(
                        sum(
                            (
                                (item.recommended_price_snapshot or ZERO) * item.quantity
                                for item in v_items
                            ),
                            ZERO,
                        )
                        / quantity
                    )
                    if quantity
                    else None
                ),
                "approval_required": any(item.approval_required for item in v_items),
                "created_at": version.created_at,
                "sent_at": version.sent_at,
                "accepted_at": version.accepted_at,
                "trade_terms": version.trade_terms,
                "payment_terms": version.payment_terms,
                "delivery_terms": version.delivery_terms,
                "valid_until": version.valid_until_snapshot,
                "logistics_amount": _f(version.logistics_amount),
                "other_charge_amount": _f(version.other_charge_amount),
                "charges": [serialize_charge(charge) for charge in v_charges],
            }
        )

        # 缺项会让整版成本和利润失真。历史快照沿用原判据，完整的零成本仍有效。
        if not v_items or not all(
            item.cost_present_snapshot is not False and item_cost_is_complete(item)
            for item in v_items
        ):
            rows[-1].update(dict.fromkeys(_COMPARISON_COST_FIELDS))

    diffs: list[dict] = []
    for previous, current, previous_version, current_version in zip(
        rows, rows[1:], versions, versions[1:], strict=False
    ):
        groups = sku_groups(items_by_version.get(previous["version_id"], []),
                            items_by_version.get(current["version_id"], []))
        changes: list[dict] = []
        ambiguous = set()
        for sku, (left, right) in groups.items():
            if len(left) > 1 or len(right) > 1:
                ambiguous.add(sku)
                item = (right or left)[0]
                changes.append({
                    "sku_id": sku, "sku_name": item.sku_name_snapshot or item.sku_code_snapshot,
                    "field": "unmatched", "reason": unmatched_reason(left, right),
                    "before": None, "after": None,
                })

        def index_items(version_id):
            result, occurrences = {}, {}
            for item in items_by_version.get(version_id, []):
                if item.sku_id is not None and not item.inquiry_id:
                    if item.sku_id in ambiguous:
                        continue
                    identity = ("sku", item.sku_id)
                elif item.inquiry_id is not None:
                    identity = ("custom", item.inquiry_id)
                elif item.opportunity_item_id is not None:
                    identity = ("opportunity_item", item.opportunity_item_id)
                else:
                    identity = ("unlinked_custom", item.id)
                nth = occurrences.get(identity, 0)
                occurrences[identity] = nth + 1
                result[(*identity, nth)] = item
            return result
        prev_items = index_items(previous["version_id"])
        curr_items = index_items(current["version_id"])
        for identity in sorted(set(prev_items) | set(curr_items)):
            before = prev_items.get(identity)
            after = curr_items.get(identity)
            sku_id = (after or before).sku_id
            if before is None:
                changes.append(
                    {
                        "sku_id": sku_id,
                        "sku_name": after.sku_name_snapshot if after else None,
                        "field": "added",
                        "before": None,
                        "after": _f(after.quoted_price) if after else None,
                        "before_exact": None,
                        "after_exact": str(after.quoted_price) if after.quoted_price is not None else None,
                    }
                )
                continue
            if after is None:
                changes.append(
                    {
                        "sku_id": sku_id,
                        "sku_name": before.sku_name_snapshot,
                        "field": "removed",
                        "before": _f(before.quoted_price),
                        "after": None,
                        "before_exact": str(before.quoted_price) if before.quoted_price is not None else None,
                        "after_exact": None,
                    }
                )
                continue
            if before.quantity != after.quantity:
                changes.append(
                    {
                        "sku_id": sku_id,
                        "sku_name": after.sku_name_snapshot,
                        "field": "quantity",
                        "before": _f(before.quantity),
                        "after": _f(after.quantity),
                        "before_exact": str(before.quantity) if before.quantity is not None else None,
                        "after_exact": str(after.quantity) if after.quantity is not None else None,
                    }
                )
            if before.quoted_price != after.quoted_price:
                changes.append(
                    {
                        "sku_id": sku_id,
                        "sku_name": after.sku_name_snapshot,
                        "field": "quoted_price",
                        "before": _f(before.quoted_price),
                        "after": _f(after.quoted_price),
                        "before_exact": str(before.quoted_price) if before.quoted_price is not None else None,
                        "after_exact": str(after.quoted_price) if after.quoted_price is not None else None,
                    }
                )
        if previous_version.charge_amount != current_version.charge_amount:
            changes.append(
                {
                    "sku_id": None,
                    "sku_name": None,
                    "field": "charge_amount",
                    "before": previous["charge_amount"],
                    "after": current["charge_amount"],
                    "before_exact": (
                        str(previous_version.charge_amount)
                        if previous_version.charge_amount is not None else None
                    ),
                    "after_exact": (
                        str(current_version.charge_amount)
                        if current_version.charge_amount is not None else None
                    ),
                }
            )
        if previous_version.discount_amount != current_version.discount_amount:
            changes.append(
                {
                    "sku_id": None,
                    "sku_name": None,
                    "field": "discount_amount",
                    "before": previous["discount_amount"],
                    "after": current["discount_amount"],
                    "before_exact": (
                        str(previous_version.discount_amount)
                        if previous_version.discount_amount is not None else None
                    ),
                    "after_exact": (
                        str(current_version.discount_amount)
                        if current_version.discount_amount is not None else None
                    ),
                }
            )
        amount_delta = (
            Decimal(current["amount_total_exact"]) - Decimal(previous["amount_total_exact"])
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        profit_delta = margin_delta = None
        if current["profit_total"] is not None and previous["profit_total"] is not None:
            profit_delta = (current["profit_total"] - previous["profit_total"]).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            margin_delta = round(current["margin"] - previous["margin"], 6)
        diffs.append(
            {
                "from_version_no": previous["version_no"],
                "to_version_no": current["version_no"],
                "amount_delta": _f(amount_delta),
                "amount_delta_exact": str(amount_delta),
                "profit_delta": _f(profit_delta),
                "profit_delta_exact": str(profit_delta) if profit_delta is not None else None,
                "margin_delta": margin_delta,
                "changes": changes,
            }
        )

    return {
        "versions": rows,
        "diffs": diffs,
        "latest_version_id": versions[-1].id,
    }


async def notify_expired_quotes(session: AsyncSession) -> int:
    """报价有效期届满且未成单 → 给负责人建待办（文档 §3.4）。

    条件：有正式发送/客户接受事实 + 已过有效期 + 没有非取消订单引用它。
    "同一报价只提醒一次"按标题查*任何状态*的任务（完成/忽略过就不再建），
    否则销售每天都会收到同一条到期提醒。由每日自动任务调用（不新增调度项）。
    """
    from app.modules.order.model import SalesOrder
    from app.modules.task.model import Task
    from app.modules.task.scanning import lock_task_scan
    from app.modules.customer.service import refresh_next_followup_at

    await lock_task_scan(session)
    # 过期扫描的"今天"也按业务日期（§9.10 复审）：UTC 日期在北京时间凌晨会差一天，
    # 提醒、展示、发送拦截三处必须同一个"今天"。
    today = today_business()
    ordered = select(SalesOrder.quote_id).where(
        SalesOrder.quote_id.is_not(None), SalesOrder.status != "cancelled"
    )
    rows = (
        await session.execute(
            select(Quote)
            .join(Customer, Customer.id == Quote.customer_id)
            .where(
                Quote.deleted_at.is_(None),
                Quote.valid_until.is_not(None),
                Quote.valid_until < today,
                Quote.status.in_(("sent", "accepted", "expired")),
                or_(Quote.status.in_(("sent", "accepted")),
                    select(QuoteVersion.id).where(QuoteVersion.quote_id == Quote.id,
                                                  QuoteVersion.sent_at.is_not(None)).exists()),
                Customer.deleted_at.is_(None),
                Quote.id.not_in(ordered),
            )
        )
    ).all()

    created = 0
    for (quote,) in rows:
        # 派给**这张报价的负责人**（单据负责人，默认创建人）；客户没有默认负责人。
        owner_id = quote.owner_id
        if owner_id is None:
            import logging

            logging.getLogger("crm.quote").warning(
                "报价 %s 已过期但无人可派（报价没有负责人），跳过建待办", quote.id
            )
            continue
        title = f"报价 {quote.quote_no} 已过有效期（{quote.valid_until}），请跟进续期或催单"
        existing = (
            await session.execute(select(Task.id).where(Task.title == title).limit(1))
        ).scalar_one_or_none()
        if existing is not None:
            continue
        session.add(
            Task(
                title=title,
                task_type="followup",
                customer_id=quote.customer_id,
                # 带上 quote_id：待办能指回是哪张报价（task 表早有这一列，此前漏传）
                quote_id=quote.id,
                owner_id=owner_id,
                priority="high",
                status="pending",
                due_at=datetime.now(UTC),
                source="system",
                source_rule_id=None,
            )
        )
        created += 1
    await session.flush()
    for customer_id in sorted({quote.customer_id for (quote,) in rows}):
        await refresh_next_followup_at(session, customer_id)
    return created


async def link_master_only(session: AsyncSession, *, version: QuoteVersion) -> dict:
    """Update editable quote lines from saved product data, without repricing."""
    await ensure_version_editable(version)
    items = await version_items(session, version.id)
    saved = await master_service.saved_quote_fields_by_sku(
        session, {item.sku_id for item in items if item.sku_id is not None}
    )
    linked = already = 0
    missing = []
    for item in items:
        if item.sku_id is None:
            continue
        values = saved.get(item.sku_id)
        labels = master_service.missing_quote_fields(values) if values is not None else ["商品档案已不可用"]
        if labels:
            missing.append({"item_id": item.id, "sku_code": item.sku_code_snapshot or f"SKU编号 {item.sku_id}",
                            "missing_labels": labels})
            continue
        before = master_service.quote_item_display_fields(item)
        if all((value or "") == (values[key] or "") for key, value in before.items()):
            already += 1
            continue
        item.sku_name_snapshot = values["name"]
        item.spec_snapshot = values["specification"]
        item.unit_snapshot = values["unit"]
        item.master_version_no = None
        linked += 1
    await session.flush()
    return {
        "linked": linked, "already_linked": already, "missing": missing, "missing_count": len(missing),
        "message": (f"已更新 {linked} 条明细的商品资料"
                    + (f"，{len(missing)} 条需先到产品中心补齐资料" if missing else "")
                    + "。报价单价保持原值。"),
    }


async def latest_version(session: AsyncSession, *, quote_id: int) -> QuoteVersion | None:
    """这份报价单的最新一版（"再来一版"默认复制它）。"""
    return (
        await session.execute(
            select(QuoteVersion)
            .where(QuoteVersion.quote_id == quote_id)
            .order_by(QuoteVersion.version_no.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def versions_with_pending_approval(
    session: AsyncSession, *, quote_id: int, exclude_version_id: int | None = None
) -> list[tuple[int, int]]:
    """这份报价单上**还在待审批**的版本，返回 `[(version_id, version_no), ...]`。

    给"新建版本"的确认弹窗用：新建版本会 `close_superseded_approvals` ——
    把旧版还在走的审批流程**自动结束**，而系统里没有撤销入口。
    用户点之前必须知道"会结束哪几版的审批"，所以这里如实列出来。
    """
    from app.modules.approval.model import ApprovalInstance

    # 用**子查询**而不是 JOIN：只是想问"哪些版本有 pending 实例"，
    # 子查询更直白，也少一层跨模块的联结条件（CI 上这个端点曾 500，
    # 换掉 JOIN 是让这段更简单、更不容易在别的方言/数据状态下出意外）。
    pending_version_ids = (
        select(ApprovalInstance.business_id)
        .where(
            ApprovalInstance.business_type == "quote_version",
            ApprovalInstance.status == "pending",
        )
        .scalar_subquery()
    )
    stmt = (
        select(QuoteVersion.id, QuoteVersion.version_no)
        .where(
            QuoteVersion.quote_id == quote_id,
            QuoteVersion.id.in_(pending_version_ids),
        )
        .order_by(QuoteVersion.version_no)
    )
    if exclude_version_id is not None:
        stmt = stmt.where(QuoteVersion.id != exclude_version_id)
    return [(int(vid), int(no)) for vid, no in (await session.execute(stmt)).all()]
