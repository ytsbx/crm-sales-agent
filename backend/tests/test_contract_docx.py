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
    """只填税点，其余手填项留空 → 必须一条条报出来。"""
    _, _, missing = build_context(
        doc_no="HT-1", sign_date=date(2026, 12, 5),
        customer=CUSTOMER, subject=SUBJECT, raw_items=ITEMS, fields={"税点": "8"},
    )
    for label in ("生产天数", "溢短装比例", "包装要求", "仓储立方数"):
        assert label in missing
    # 主体档案里有的不该报缺
    assert "乙方名称" not in missing and "乙方电话" not in missing


def test_render_fills_rows_and_amounts():
    context, rows, missing = build_context(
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
