from decimal import Decimal

import pytest

from app.modules.quote.tax import goods_tax


@pytest.mark.parametrize("goods,rate,included,expected", [
    ("110", "10", True, "10.00"),
    ("10000", "10", True, "909.09"),
    ("0.01", "100", True, "0.01"),
    ("106.35", "6.35", True, "6.35"),
    ("100", "0", True, "0.00"),
    ("110", "10", False, "11.00"),
])
def test_goods_tax(goods, rate, included, expected):
    assert goods_tax(Decimal(goods), Decimal(rate), included=included) == Decimal(expected)


@pytest.mark.parametrize("gross,rate,net", [
    ("110", "10", "100.0000"), ("121", "10", "110.0000"),
    ("100", "13", "88.4956"), ("1.2345", "0", "1.2345"),
])
def test_net_price(gross, rate, net):
    from app.modules.quote.tax import net_unit_price
    assert net_unit_price(Decimal(gross), Decimal(rate)) == Decimal(net)
