from decimal import Decimal
from types import SimpleNamespace
import pytest
from app.modules.analytics.replacement_cost import verified_cost


@pytest.mark.parametrize("changes,expected", [
    ({}, Decimal(0)), ({"ref": ""}, None), ({"oid": "2"}, None),
    ({"outbound": "109"}, None), ({"manualCost": "0.22"}, None),
    ({"refund": "1"}, None), ({"reversal": True}, None), ({"gross": "1"}, None),
    ({"salesCost": "0.22"}, None), ({"shippedQty": "2"}, None),
    ({"type": "普通订单,供销Plus"}, None),
])
def test_zero_missing_warehouse(changes, expected):
    ship = SimpleNamespace(o_id=1, io_id=101, labels="供应商补发,山东仓漏发", raw={"items":[{"qty":1}]})
    report = dict.fromkeys("refund returnedCost returnedQty netSales manualCost otherCost classifiedCost refundCost salesCost shippedCost goodsCost gross shippedQty".split(), "0")
    report.update(source="聚胜算订单利润", reversal=False, outbound="101", oid="1", ref="T",
                  orderedDate="2026-11-05", type="补发订单,供销Plus")
    report.update(changes)
    assert verified_cost(ship, report, Decimal(0)) == expected
    ship.labels = "错发"
    assert verified_cost(ship, report, Decimal(0)) is None
    if not changes:
        report.update(shippedQty="1", salesCost="0.22", goodsCost="0.22", shippedCost="0.22", gross="-0.22")
        assert verified_cost(ship, report, Decimal("0.22")) == Decimal("0.22")
        assert verified_cost(ship, report, Decimal("0.23")) is None
