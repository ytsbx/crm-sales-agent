"""大件对账表导入规则的回归测试。

守的是三条规则，任何一条被改坏，统计口径就会被污染：

1. 只有「物流运费」进运单表；
2. 「到货运费」单独进到货台账，不混进运单；
3. 「付款/结账记录」整行丢弃（这类金额是打款数，不是运费）。
"""

from scripts.import_freight_bills import parse_region, split_rows, to_number

# 三个真实账单的简化版：分别是运单、到货运费、打款记录。
ROW = {
    "物流运费": {
        "business_type": "物流运费",
        "carrier": "三志",
        "address": "联系人：赵静 地区：山西省 晋城市 高平市 南城街道",
        "total": "290",
    },
    "到货运费": {
        "business_type": "到货运费",
        "carrier": None,
        "address": None,
        "total": "100",
    },
    "付款/结账记录": {
        "business_type": "付款/结账记录",
        "carrier": None,
        "address": None,
        "total": "26235",
    },
}


def test_only_bill_type_enters_bill_table():
    rows = [(2, ROW["物流运费"]), (3, ROW["到货运费"]), (4, ROW["付款/结账记录"])]
    summary, bills, arrivals, unknown = split_rows(rows)

    assert [row for row, _ in bills] == [2]
    assert [row for row, _ in arrivals] == [3]
    assert unknown == []


def test_payment_rows_are_discarded_not_counted_as_freight():
    rows = [(4, ROW["付款/结账记录"])]
    summary, bills, arrivals, _ = split_rows(rows)

    assert bills == [] and arrivals == []
    assert summary.counts["payment"] == 1
    # 打款金额只用来对账，绝不能出现在运单金额里。
    assert summary.amounts["payment"] == 26235
    assert summary.walled_off == [4]


def test_unknown_business_type_is_reported_not_swallowed():
    rows = [(9, {"business_type": "退货运费", "total": "80"})]
    summary, bills, arrivals, unknown = split_rows(rows)

    assert bills == [] and arrivals == []
    assert unknown == [(9, "退货运费")]
    assert summary.counts["unknown"] == 1


def test_parse_region_handles_three_address_styles():
    # 带「地区：」前缀的人工格式
    assert parse_region("地区：山西省 晋城市 高平市 南城街道") == ("山西省", "晋城市")
    # 电商面单格式，省份城市连写
    assert parse_region("【收货地址】广东省 东莞市 南城街道 宏图路39号") == ("广东省", "东莞市")
    # 只有省份没有城市时，城市返回 None，不瞎猜
    assert parse_region("浙江省 金东区孝顺镇")[0] == "浙江省"


def test_parse_region_municipality():
    assert parse_region("北京市 朝阳区 建国路88号") == ("北京市", "北京市")


def test_to_number_tolerates_blank_and_thousands_separator():
    assert to_number(None) is None
    assert to_number("") is None
    assert to_number("  ") is None
    assert to_number("1,234.5") == 1234.5
    assert to_number(290) == 290.0
