"""合同 Word 导出的纯函数测试。

只测三件最容易出事、且不需要连数据库的东西：
1. 大写金额（合同签错一个字就是钱的问题）；
2. 占位符替换 + 明细行复制（模板改一次就可能全乱）；
3. 必填项缺口（漏报会让业务拿到一份印着 {{甲方名称}} 的合同）。
"""

from datetime import date
from decimal import Decimal

from app.modules.contract.docx_render import render_contract
from app.modules.contract.docx_service import build_context
from app.modules.contract.rmb import amount_to_chinese

CUSTOMER = {
    "name": "义乌市海豚日用品有限公司",
    "tax_no": "91330782MA2JXXXX1A",
    "address": "浙江省义乌市北苑街道春晗路 88 号",
    "legal_person": None,
}
SUBJECT = {
    "name": "天初（金华市）塑业有限公司",
    "credit_code": "91330782MA29R95H1B",
    "legal_person": "周禹",
    "phone": "18069969996",
    "address": "金华市金东区鞋塘镇金港大道 818 号",
}
ITEMS = [
    {"产品名称": "定制充气游泳圈", "产品编码": "TY-001", "规格型号": "80cm",
     "不含税单价": "12.50", "数量": "1000", "产品备注": "印 LOGO"},
    {"产品名称": "充气手臂圈", "产品编码": "TY-002", "规格型号": "25cm",
     "不含税单价": "3.20", "数量": "2000"},
]
FORM_FIELDS = {
    "税点": "8",
    "生产天数": "40",
    "溢短装比例": "5%",
    "包装要求": "内包装气泡袋，外包装三层瓦楞纸箱",
    "模具及打样费": "0",
    "仓储立方数": "12",
    # 客户开票信息一律手填（2026-12-05 口径）：客户档案里有值也不预填。
    "甲方信用代码": "91330782MA2JXXXX1A",
    "甲方联系地址": "浙江省义乌市北苑街道春晗路 88 号",
    "甲方法定代表人": "陈海",
}


def test_amount_to_chinese():
    cases = {
        "0": "零元整",
        "105": "壹佰零伍元整",
        "1000.05": "壹仟元零伍分",
        "10001": "壹万零壹元整",
        "123456789.99": "壹亿贰仟叁佰肆拾伍万陆仟柒佰捌拾玖元玖角玖分",
    }
    for raw, expected in cases.items():
        assert amount_to_chinese(Decimal(raw)) == expected


def test_missing_fields_reported():
    """只填税率时，只剩真正缺的档案项被报出来。

    2026-12-07 主人定 A 方案：生产天数、溢短装比例、包装要求、仓储立方数、
    模具及打样费在模板里是红字，业务员在 Word 里补，系统不再算缺失。
    """
    context, _, missing, _ = build_context(
        doc_no="HT-1", sign_date=date(2026, 12, 5),
        customer=CUSTOMER, subject=SUBJECT, raw_items=ITEMS, fields={"税点": "8"},
    )
    for label in ("生产天数", "溢短装比例", "包装要求", "仓储立方数", "模具及打样费"):
        assert label not in missing
    # 主体档案里有的不该报缺
    assert "乙方名称" not in missing and "乙方电话" not in missing
    # 没填的红字不能被替换成空串，否则业务员在 Word 里连提示都看不到
    for hint in (
        "【必填：默认 40 日，旺季/复杂工艺请修改】",
        "【必填：建议填写 3%–5%】",
        "【必填：请填写具体内外包装要求，示例：内包装为气泡袋，外包装为三层瓦楞纸箱】",
        "【必填：无则填 0】",
        "【必填：请填写预估立方数】",
    ):
        assert context.get(hint) is None


def test_customer_invoice_prefilled_from_archive():
    """客户档案有的开票信息就带出来，空的那项标「待填」（2026-12-07 改口径）。

    原来一律不带：理由是 87 家税号全空、带空值等于骗业务员"已经填好了"。
    但地址实际 59 家都有，一律让人重打一遍是浪费。现在按项判断：
    有值来源标「客户档案」，没值标「待填」，两种都不会误导。
    """
    context, _, missing, sources = build_context(
        doc_no="HT-2", sign_date=date(2026, 12, 5),
        customer=CUSTOMER, subject=SUBJECT, raw_items=ITEMS, fields={"税点": "8"},
    )
    assert context["甲方信用代码"] == CUSTOMER["tax_no"]
    assert context["甲方联系地址"] == CUSTOMER["address"]
    assert sources["甲方信用代码"] == "客户档案"
    assert sources["甲方联系地址"] == "客户档案"
    # 法定代表人档案里是空的：必须空着并标待填，不能装作已经填好
    assert context["甲方法定代表人"] == ""
    assert sources["甲方法定代表人"] == "待填"
    assert "甲方法定代表人" in missing
    # 名称还是要预填：选客户就定了抬头
    assert context["甲方名称"] == CUSTOMER["name"]
    assert sources["甲方名称"] == "客户档案"
    # 我方主体是 31 家真实导入的，预填但标来源，供导出前核对
    assert sources["乙方名称"] == "主体档案"
    assert sources["合同总价"] == "计算"


def test_manual_value_marks_source():
    """业务员手填的值优先，并且来源标成手填——他改过就得他负责。"""
    context, _, _, sources = build_context(
        doc_no="HT-3", sign_date=date(2026, 12, 5),
        customer=CUSTOMER, subject=SUBJECT, raw_items=ITEMS,
        fields={**FORM_FIELDS, "乙方名称": "临时借用主体有限公司"},
    )
    assert context["乙方名称"] == "临时借用主体有限公司"
    assert sources["乙方名称"] == "手填"


def test_render_fills_rows_and_amounts():
    context, rows, missing, _ = build_context(
        doc_no="HT-2026-0007", sign_date=date(2026, 12, 5),
        customer=CUSTOMER, subject=SUBJECT, raw_items=ITEMS, fields=FORM_FIELDS,
    )
    assert missing == []
    # 18900 不含税 + 8% 税 = 20412
    assert context["不含税总金额"] == "18,900.00"
    assert context["税费金额"] == "1,512.00"
    assert context["合同总价"] == "20,412.00"
    assert context["定金金额"] == "4,082.40"
    assert context["定金大写"] == "肆仟零捌拾贰元肆角"

    blob, leftover, _hints = render_contract(context, rows)
    assert blob[:2] == b"PK"  # docx 本质是 zip
    assert leftover == []
    assert len(rows) == 2


def test_quantity_zeroes_survive_preview_and_word():
    from io import BytesIO
    from docx import Document

    for qty, expected in [('10', '10'), ('20.000', '20'), ('100.000', '100'),
                          ('1010', '1010'), ('10.500', '10.5'), ('0.050', '0.05')]:
        context, rows, _, _ = build_context(
            doc_no='TEST', sign_date=date(2026, 12, 16), customer=CUSTOMER, subject=SUBJECT,
            raw_items=[{**ITEMS[0], '数量': qty, '不含税单价': '20'}], fields=FORM_FIELDS,
        )
        assert rows[0]['数量'] == context['合计数量'] == expected
        assert context['不含税总金额'] == f'{Decimal(qty) * 20:,.2f}'
        blob, _, _ = render_contract(context, rows)
        table = [r for t in Document(BytesIO(blob)).tables for r in t.rows
                 if len(r.cells) > 4 and r.cells[0].text in (ITEMS[0]['产品名称'], '不含税合计')]
        assert [r.cells[4].text for r in table] == [expected, expected]
