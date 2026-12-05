"""把「客户 + 我方主体 + 明细 + 手填项」组装成合同模板要的数据。

## 一条总原则（用户 2026-12-05 明确）

**系统拿不准的，一律让导出的人自己填，不要替业务猜。**

具体到这份合同：
- 报价单里的单价到底含不含税，系统没有这个字段 → 明细单价做成可改的，默认带报价值；
- 客户档案没有"法定代表人"，我方 31 家主体也没有法人/地址/电话 → 全部可手填；
- 手填值优先级最高，系统数据只是"预填"。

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
    "生产天数": "生产天数",
    "溢短装比例": "溢短装比例",
    "包装要求": "包装要求",
    "模具及打样费": "模具及打样费",
    "仓储立方数": "仓储立方数",
}


def _money(value: Decimal | int | str | None) -> Decimal:
    """转两位小数；空值当 0。"""
    if value in (None, ""):
        return Decimal("0.00")
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def _fmt(value: Decimal) -> str:
    """金额显示成 1,234.56。模板里是给人看的合同，不是数据库。"""
    return f"{value:,.2f}"


def build_items(raw_items: list[dict]) -> list[dict]:
    """把明细整理成模板行需要的七列，并算出每行金额。

    单价与数量都由调用方给（可能来自报价快照，也可能是业务员改过的），
    这里只负责算"单项金额 = 单价 × 数量"，不让调用方各自算一遍算出不同结果。
    """
    rows: list[dict] = []
    for item in raw_items:
        price = _money(item.get("不含税单价"))
        qty = Decimal(str(item.get("数量") or 0))
        amount = (price * qty).quantize(CENT, rounding=ROUND_HALF_UP)
        rows.append(
            {
                "产品名称": (item.get("产品名称") or "").strip(),
                "产品编码": (item.get("产品编码") or "").strip(),
                "规格型号": (item.get("规格型号") or "").strip(),
                "不含税单价": _fmt(price),
                "数量": f"{qty.normalize():f}".rstrip("0").rstrip(".") if qty else "0",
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
) -> tuple[dict[str, str], list[dict], list[str]]:
    """返回 (模板上下文, 明细行, 缺失的必填项)。

    `customer` / `subject` 是"预填值"，`fields` 是业务员在页面上填/改的值。
    合并顺序：fields 优先，其次系统数据。
    """

    def pick(key: str, prefill: str | None) -> str:
        return (fields.get(key) or "").strip() or (prefill or "").strip()

    items = build_items(raw_items)
    total_amount = sum((row["_amount"] for row in items), Decimal("0.00"))
    total_qty = sum((row["_qty"] for row in items), Decimal("0"))

    rate = Decimal(str(fields.get("税点") or "0")).quantize(Decimal("0.01"))
    tax = (total_amount * rate / 100).quantize(CENT, rounding=ROUND_HALF_UP)
    grand = (total_amount + tax).quantize(CENT, rounding=ROUND_HALF_UP)

    deposit = (grand * DEPOSIT_RATE).quantize(CENT, rounding=ROUND_HALF_UP)
    bond = (grand * BOND_RATE).quantize(CENT, rounding=ROUND_HALF_UP)
    prepay = (deposit + bond).quantize(CENT, rounding=ROUND_HALF_UP)
    rest = (grand - prepay).quantize(CENT, rounding=ROUND_HALF_UP)

    context: dict[str, str] = {
        "合同编号": doc_no,
        "甲方名称": pick("甲方名称", customer.get("name")),
        "甲方信用代码": pick("甲方信用代码", customer.get("tax_no")),
        "甲方法定代表人": pick("甲方法定代表人", customer.get("legal_person")),
        "甲方联系地址": pick("甲方联系地址", customer.get("address")),
        "乙方名称": pick("乙方名称", subject.get("name")),
        "乙方信用代码": pick("乙方信用代码", subject.get("credit_code")),
        "乙方法定代表人": pick("乙方法定代表人", subject.get("legal_person")),
        "乙方电话": pick("乙方电话", subject.get("phone")),
        "乙方地址": pick("乙方地址", subject.get("address")),
        "合计数量": f"{total_qty.normalize():f}".rstrip("0").rstrip(".") if total_qty else "0",
        "不含税总金额": _fmt(total_amount),
        "税费金额": _fmt(tax),
        "合同总价": _fmt(grand),
        "定金金额": _fmt(deposit),
        "定金大写": amount_to_chinese(deposit),
        "保证金金额": _fmt(bond),
        "保证金大写": amount_to_chinese(bond),
        "预付款合计": _fmt(prepay),
        "预付款大写": amount_to_chinese(prepay),
        "尾款金额": _fmt(rest),
        "尾款大写": amount_to_chinese(rest),
        "签订年份": str(sign_date.year),
        "签订月份": str(sign_date.month),
        "签订日期": str(sign_date.day),
        # 六项表单：值写进"红字提示"本身，替换后提示就消失了。
        "税点": f"{rate.normalize():f}",
        "生产天数": (fields.get("生产天数") or "").strip(),
        "溢短装比例": (fields.get("溢短装比例") or "").strip(),
        "包装要求": (fields.get("包装要求") or "").strip(),
        "模具及打样费": _fmt(_money(fields.get("模具及打样费"))),
        "仓储立方数": (fields.get("仓储立方数") or "").strip(),
    }

    missing = [label for label, key in REQUIRED_FIELDS.items() if not context.get(key)]

    # 红字提示 → 实际值的映射：键必须是模板里的原文，改一个字就替换不到。
    replacements = {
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
    context.update(replacements)

    clean_items = [
        {k: v for k, v in row.items() if not k.startswith("_")} for row in items
    ]
    return context, clean_items, missing
