"""把「客户 + 我方主体 + 明细 + 手填项」组装成合同模板要的数据。

## 一条总原则（用户 2026-12-05 明确）

**系统拿不准的，一律让导出的人自己填，不要替业务猜。**

具体到这份合同：
- 报价单里的单价到底含不含税，系统没有这个字段 → 明细单价做成可改的，默认带报价值；
- 客户档案没有"法定代表人"，我方 31 家主体也没有法人/地址/电话 → 全部可手填；
- 手填值优先级最高，系统数据只是"预填"。

## 客户开票信息一律不预填（用户 2026-12-05 追加）

实测 87 家客户里**填了税号的 0 家**，地址 59 家有、28 家空。
所以甲方信用代码、联系地址、法定代表人**不从客户档案带**，
全部由业务员手填 —— 带一个空值或旧地址进去，比让他从头打字更危险，
因为他会以为"系统已经填好了"。

反过来，我方主体是从 31 家真实档案导入的，可以预填，
但每一项都要在返回里标出来源（`sources`），让业务员导出前过目一眼。

所以这里不做任何"猜测性补全"：带不到就留空，交给导出前的校验把缺口列出来。
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.modules.contract.rmb import amount_to_chinese

CENT = Decimal("0.01")

#: 定金 / 保证金 / 尾款比例，与模板正文写死的 20% / 10% / 30% 对应。
#: 这三个数**不能改代码里的比例而不同时改模板文字**，否则算出来的金额和条款对不上。
DEPOSIT_RATE = Decimal("0.20")
BOND_RATE = Decimal("0.10")
PREPAY_RATE = DEPOSIT_RATE + BOND_RATE

#: 必填项：中文名 → 在 context 里的键。缺一条就不让导出。
REQUIRED_FIELDS = {
    "合同编号": "合同编号",
    "甲方名称": "甲方名称",
    "甲方信用代码": "甲方信用代码",
    "甲方法定代表人": "甲方法定代表人",
    "甲方联系地址": "甲方联系地址",
    "乙方名称": "乙方名称",
    "乙方信用代码": "乙方信用代码",
    "乙方法定代表人": "乙方法定代表人",
    "乙方电话": "乙方电话",
    "乙方地址": "乙方地址",
    "税点": "税点",
}
# 2026-12-07 主人定 A 方案：生产天数、溢短装比例、包装要求、模具及打样费、
# 仓储立方数这五项在模板里本来就是红色【必填：…】，业务员导出后在 Word 里补。
# 系统只管蓝色变量，所以不再要求它们，也不再判缺失。


def _money(value: Decimal | int | str | None) -> Decimal:
    """转两位小数；空值当 0。"""
    if value in (None, ""):
        return Decimal("0.00")
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def _fmt(value: Decimal) -> str:
    """金额显示成 1,234.56。模板里是给人看的合同，不是数据库。"""
    return f"{value:,.2f}"


def _format_quantity(value: Decimal) -> str:
    """只清理小数位的尾零，保留整数位。"""
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def build_items(raw_items: list[dict]) -> list[dict]:
    """把明细整理成模板行需要的七列，并算出每行金额。

    单价与数量都由调用方给（可能来自报价快照，也可能是业务员改过的），
    这里只负责算"单项金额 = 单价 × 数量"，不让调用方各自算一遍算出不同结果。
    """
    rows: list[dict] = []
    for item in raw_items:
        price = Decimal(str(item.get("不含税单价") or 0))
        qty = Decimal(str(item.get("数量") or 0))
        amount = (price * qty).quantize(CENT, rounding=ROUND_HALF_UP)
        rows.append(
            {
                "产品名称": (item.get("产品名称") or "").strip(),
                "产品编码": (item.get("产品编码") or "").strip(),
                "规格型号": (item.get("规格型号") or "").strip(),
                "不含税单价": format(price, "f"),
                "数量": _format_quantity(qty),
                "单项金额": _fmt(amount),
                "产品备注": (item.get("产品备注") or "").strip(),
                "_amount": amount,
                "_qty": qty,
            }
        )
    return rows


def build_context(
    *,
    doc_no: str,
    sign_date: date,
    customer: dict,
    subject: dict,
    raw_items: list[dict],
    fields: dict[str, str],
) -> tuple[dict[str, str], list[dict], list[str], dict[str, str]]:
    """返回 (模板上下文, 明细行, 缺失的必填项, 每项来源)。

    `customer` / `subject` 是"预填值"，`fields` 是业务员在页面上填/改的值。
    合并顺序：fields 优先，其次系统数据。

    `sources` 给前端做"导出前过目"：每个变量标 客户档案 / 主体档案 / 手填 / 计算 / 待填，
    业务员扫一眼就知道哪些是系统填的、哪些得自己负责。
    """

    def pick(key: str, prefill: str | None, source_label: str) -> tuple[str, str]:
        """fields 有值就是手填（哪怕改回原值也算他确认过）；否则用系统预填。"""
        manual = (fields.get(key) or "").strip()
        if manual:
            return manual, "手填"
        auto = (prefill or "").strip()
        if auto:
            return auto, source_label
        return "", "待填"

    items = build_items(raw_items)
    total_amount = sum((row["_amount"] for row in items), Decimal("0.00"))
    total_qty = sum((row["_qty"] for row in items), Decimal("0"))

    rate = Decimal(str((fields.get("税点") or "").strip() or "0")).quantize(Decimal("0.01"))
    tax = (total_amount * rate / 100).quantize(CENT, rounding=ROUND_HALF_UP)
    grand = (total_amount + tax).quantize(CENT, rounding=ROUND_HALF_UP)

    deposit = (grand * DEPOSIT_RATE).quantize(CENT, rounding=ROUND_HALF_UP)
    bond = (grand * BOND_RATE).quantize(CENT, rounding=ROUND_HALF_UP)
    prepay = (deposit + bond).quantize(CENT, rounding=ROUND_HALF_UP)
    rest = (grand - prepay).quantize(CENT, rounding=ROUND_HALF_UP)

    context: dict[str, str] = {}
    sources: dict[str, str] = {}

    def put(key: str, prefill: str | None, source_label: str) -> None:
        value, src = pick(key, prefill, source_label)
        context[key] = value
        sources[key] = src

    def calc(key: str, value: str) -> None:
        context[key] = value
        sources[key] = "计算"

    # —— 甲方：名称/税号/法人/地址都从客户档案带，缺的标「待填」——
    # 2026-12-07 改：原来除名称外一律手填，等于让业务员把已有的 59 家地址重打一遍。
    put("甲方名称", customer.get("name"), "客户档案")
    put("甲方信用代码", customer.get("tax_no"), "客户档案")
    put("甲方法定代表人", customer.get("legal_person"), "客户档案")
    put("甲方联系地址", customer.get("address"), "客户档案")
    # —— 乙方：31 家主体是真实导入的，可以预填，但要标出来源给人核对 ——
    put("乙方名称", subject.get("name"), "主体档案")
    put("乙方信用代码", subject.get("credit_code"), "主体档案")
    put("乙方法定代表人", subject.get("legal_person"), "主体档案")
    put("乙方电话", subject.get("phone"), "主体档案")
    put("乙方地址", subject.get("address"), "主体档案")

    if fields.get("开票类型") in ("none", "normal", "special"):
        from app.modules.quote.tax import LABELS
        context["开票类型"] = LABELS[fields["开票类型"]]
        sources["开票类型"] = "开票设置"
    context["合同编号"] = doc_no
    sources["合同编号"] = "手填"
    calc(
        "合计数量",
        _format_quantity(total_qty),
    )
    calc("不含税总金额", _fmt(total_amount))
    calc("税费金额", _fmt(tax))
    calc("合同总价", _fmt(grand))
    calc("定金金额", _fmt(deposit))
    calc("定金大写", amount_to_chinese(deposit))
    calc("保证金金额", _fmt(bond))
    calc("保证金大写", amount_to_chinese(bond))
    calc("预付款合计", _fmt(prepay))
    calc("预付款大写", amount_to_chinese(prepay))
    calc("尾款金额", _fmt(rest))
    calc("尾款大写", amount_to_chinese(rest))
    calc("签订年份", str(sign_date.year))
    calc("签订月份", str(sign_date.month))
    calc("签订日期", str(sign_date.day))

    # 六项表单：值写进"红字提示"本身，替换后提示就消失了。
    put("税点", f"{rate.normalize():f}" if fields.get("税点") else None, "开票设置" if fields.get("开票类型") else "手填")
    put("生产天数", None, "手填")
    put("溢短装比例", None, "手填")
    put("包装要求", None, "手填")
    put("模具及打样费", None, "手填")
    put("仓储立方数", None, "手填")
    if context["模具及打样费"]:
        context["模具及打样费"] = _fmt(_money(context["模具及打样费"]))

    missing = [label for label, key in REQUIRED_FIELDS.items() if not context.get(key)]

    # 红字提示 → 实际值的映射：键必须是模板里的原文，改一个字就替换不到。
    # 只有真有值才替换红字；没填的保留原来的【必填：…】提示，
    # 让业务员在 Word 里照着补（五项已从表单撤下，见 REQUIRED_FIELDS 上方说明）。
    candidates = {
        # 只替换专票那一处（模板默认按专票 8% 写）。普票那处留着红字，
        # 业务员真要走普票时在 Word 里填 —— 两处都填同一个税点，会印出
        # "专票 8%、普票 8%"两个都成立，反而要人多删一行。
        "【必填：8】": context["税点"],
        "【必填：默认 40 日，旺季/复杂工艺请修改】": context["生产天数"],
        "【必填：建议填写 3%–5%】": context["溢短装比例"],
        "【必填：请填写具体内外包装要求，示例：内包装为气泡袋，外包装为三层瓦楞纸箱】": context["包装要求"],
        "【必填：无则填 0】": context["模具及打样费"],
        "【必填：请填写预估立方数】": context["仓储立方数"],
    }
    replacements = {key: value for key, value in candidates.items() if value}
    if fields.get("开票类型") == "normal":
        replacements.pop("【必填：8】", None)
        replacements["【必填：__】"] = context["税点"]
    context.update(replacements)

    clean_items = [
        {k: v for k, v in row.items() if not k.startswith("_")} for row in items
    ]
    return context, clean_items, missing, sources
