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


def test_validation_separates_prior_samples_and_calibrated_routes():
    row = dict(date='2026-10-15', sku_code='S', origin='金华', province='浙江', weight_kg='2')
    cutoff = bills.date(2026, 10, 1)
    assert bills.partition(row, cutoff) == '已校准范围'
    assert bills.partition({**row, 'weight_kg':'2.001'}, cutoff) == '验证'
    assert bills.partition({**row, 'origin':'山东'}, cutoff) == '验证'
    assert bills.partition({**row, 'date':'2026-09-30'}, cutoff) == '前期'
    assert bills.partition({**row, 'sku_code':'3203FZYSG', 'origin':'山东'}, cutoff) == '已校准范围'


def test_report_keeps_warehouse_totals_and_separates_months(tmp_path, monkeypatch, capsys):
    sample = dict(currency='CNY', sku_code='S', origin='山东', province='河南',
                  weight_kg='7.05', billed_kg='0.01', amount=2, provider='未知')
    rows = [{**sample, 'shipment_key':str(n), 'date':day} for n,day in
            enumerate(('2026-09-30','2026-10-01','2026-10-31'))]
    path = tmp_path / 'input.jsonl'
    path.write_text(''.join(bills.json.dumps(r)+'\n' for r in [*rows,rows[1]]))
    monkeypatch.setattr('sys.argv', ['check', str(path), '--validation-from', '2026-10-01'])
    bills.main()
    output = capsys.readouterr().out
    assert '验证\t仓库\t山东\t2\t' in output
    assert '前期\t仓库\t山东\t1\t' in output
    rows[0]['shipment_key'] = rows[1]['shipment_key']
    path.write_text(''.join(bills.json.dumps(r)+'\n' for r in rows))
    with pytest.raises(ValueError, match='重复数据冲突'):
        bills.main()
