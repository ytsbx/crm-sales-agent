from decimal import Decimal as D

import pytest

from scripts import check_parcel_bills as bills


def test_default_uses_product_weight_even_with_bill_suggestion(monkeypatch):
    def estimate(request):
        assert request.weight_kg == D('4.2')
        return {'options': [{'provider': '测试', 'amount': D('8')}]}

    monkeypatch.setattr(bills, 'estimate', estimate)
    result = bills.evaluate(dict(currency='CNY', sku_code='3203FZYSG', origin='山东',
                                 province='河南', weight_kg='4.2', billed_kg=5, amount=8))
    assert result.error == 0


def test_metrics_count_range_and_midpoint_separately():
    results = [bills.BillResult(D('5'), D('10'), D('10')),
               bills.BillResult(D('10.5'), D('11.5'), D('10'))]
    assert bills.metrics(results) == [2, 1, 1, D('1.75'), D('-0.75')]


def test_extreme_billed_weight_is_flagged_and_retained():
    keys = dict(bills.groups(dict(date='2026-10-31', origin='山东', province='河南',
                                  weight_kg='7.05', billed_kg='0.01', sku_code='S')))
    assert '待核实' in keys['账单重量']
    assert keys['全部'] == '单件'


def test_non_cny_rejected():
    with pytest.raises(ValueError, match='人民币'):
        bills.evaluate({'currency': 'USD'})
