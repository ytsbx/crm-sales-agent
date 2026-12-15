"""用户表格快递试算：纯数据与Decimal回归，不连接任何数据库。"""
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from app.core.errors import AppError
from app.modules.pricing.express_freight import ExpressEstimateRequest, catalog, estimate, public_catalog


def request(**changes):
    return ExpressEstimateRequest(**dict({'origin':'金华', 'province':'浙江',
        'length_cm':'10', 'width_cm':'10', 'height_cm':'10', 'weight_kg':'7.4'}, **changes))


def option(provider, **changes):
    return next(o for o in estimate(request(**changes))['options'] if o['provider'] == provider)


def test_shentong_matches_original_image_worked_example():
    o = option('金华申通', package_count=2)
    assert o['billed_weight'] == 7
    assert o['amount'] == D('9.10')  # 原附图：7.4kg→7×0.8+3.5
    assert o['total'] == D('18.20')


def test_yunda_half_kg_and_zhongtong_ceil_have_different_results():
    assert option('金华韵达')['billed_weight'] == D('7.5')
    assert option('金华韵达')['amount'] == D('9.50')
    assert option('金华中通')['billed_weight'] == 8
    assert option('金华中通')['amount'] == D('10.40')


def test_unconfirmed_divisors_do_not_change_shipping_weight():
    for carrier in ('金华申通', '金华极兔'):
        result = option(carrier, length_cm=30, width_cm=40, height_cm=40, weight_kg=2)
        assert result['volumetric_weight'] is None and result['chargeable_weight'] == 2


def test_each_carrier_compares_its_own_volumetric_weight(monkeypatch):
    for c in catalog()['carriers']:
        if c['name'] in ('金华申通', '金华极兔'):
            monkeypatch.setitem(c, 'divisor_confirmed', True)
            monkeypatch.setitem(c, 'divisor', '6000' if c['name']=='金华极兔' else '8000')
    dims = dict(length_cm='30', width_cm='40', height_cm='40', weight_kg='2')
    assert option('金华申通', **dims)['volumetric_weight'] == 6
    assert option('金华申通', **dims)['amount'] == D('8.30')
    assert option('金华极兔', **dims)['volumetric_weight'] == 8
    assert option('金华极兔', **dims)['amount'] == D('10.20')


def test_small_fixed_tiers_do_not_round_into_wrong_band_or_zero():
    assert option('金华极兔', weight_kg='0.4')['amount'] == D('1.70')
    o = option('金华申通', weight_kg='0.2')
    assert o['amount'] == D('1.93')
    assert o['billed_weight'] == D('0.2')
    assert option('金华极兔', weight_kg='1.01')['amount'] == D('2.40')
    assert option('金华极兔', weight_kg='3')['amount'] == D('2.80')
    assert option('金华极兔', weight_kg='3.001')['amount'] == D('6.60')


def test_shandong_original_decimal_example_does_not_subtract_first_kg():
    assert option('山东申通', origin='山东', weight_kg='7.09')['amount'] == D('10.09')
    assert option('山东中通', origin='山东', weight_kg='3.08')['amount'] == D('6.08')


def test_fixed_surcharge_is_per_parcel_not_per_batch():
    o = option('金华极兔', province='北京', weight_kg='2', package_count=3)
    assert o['surcharge'] == 1
    assert o['amount'] == D('3.40')
    assert o['total'] == D('10.20')
    assert option('山东中通', origin='山东', province='上海', weight_kg='2')['amount'] == D('3.50')


def test_no_fallback_to_other_origin_or_other_province_and_size_limits_visible():
    r = estimate(request(origin='山东', province='新疆', weight_kg='2'))
    assert [o['provider'] for o in r['options']] == ['山东中通']
    assert any(u['provider']=='山东申通' for u in r['unavailable'])
    r = estimate(request(length_cm='81', width_cm='10', height_cm='10', weight_kg='2'))
    assert any(o['provider']=='金华极兔' and '长度限制' in o['size_warning'] for o in r['options'])
    with pytest.raises(AppError):
        estimate(request(province='不存在的省份'))


def test_province_and_city_surcharges():
    assert option('金华申通', province='上海', weight_kg='2')['amount'] == D('3.30')
    assert option('山东申通', origin='山东', province='北京', weight_kg='2')['amount'] == D('4.30')
    normal = option('金华韵达', province='广东', weight_kg='4')['amount']
    shenzhen = option('金华韵达', province='广东', city='深圳', weight_kg='4')
    assert shenzhen['amount'] - normal == D('0.80')


def test_hainan_source_anomaly_stays_visible():
    assert any('倒挂' in n for n in option('山东中通',origin='山东',province='海南',weight_kg='1')['notes'])


@pytest.mark.parametrize('changes', [dict(currency='USD'),dict(package_count=0),dict(package_count=1.5),
    dict(package_count=100001),dict(weight_kg='NaN'),dict(weight_kg='Infinity'),dict(width_cm='0'),
    dict(height_cm='1.0001'),dict(length_cm='1001'),dict(origin='其他'),dict(extra=1)])
def test_invalid_inputs_cannot_produce_a_quote(changes):
    with pytest.raises(ValidationError): request(**changes)


def test_catalog_routes_resolve_and_packaging_references_are_not_sku_updates():
    data = public_catalog()
    assert len(data['packages']) == 118
    assert len(data['carriers']) == 7
    assert '金华中通' in [c['name'] for c in data['carriers']]
    for c in catalog()['carriers']:
        assert all(zone in c['zones'] for zone in c['provinces'].values())
    invalid = next(p for p in data['packages'] if p['name']=='喷水枪')
    assert invalid['bulk_dimensions'] is None  # 26*21*9..5 不猜成 9.5
    assert all('sku_id' not in p for p in data['packages'])


def test_batch_adds_whole_boxes_and_tail_without_merging_weight():
    from app.modules.pricing.express_freight import ExpressBatchEstimateRequest, estimate_batch
    full = dict(label='整箱',length_cm='10',width_cm='10',height_cm='10',weight_kg='7.4',package_count=2)
    tail = dict(label='尾箱',length_cm='10',width_cm='10',height_cm='10',weight_kg='2',package_count=1)
    result = estimate_batch(ExpressBatchEstimateRequest(origin='金华',province='浙江',packages=[full,tail]))
    sto = next(o for o in result['options'] if o['provider']=='金华申通')
    assert sto['total'] == D('20.70')  # 9.10×2 + 2.50；不是把16.8kg当1包计价
    assert [p['package_count'] for p in sto['parts']] == [2,1]
    assert [p['amount'] for p in sto['parts']] == [D('9.10'),D('2.50')]
    # 韵达缺尾箱小件档时不能仅报2整箱价格充当总价。
    assert all(o['provider']!='金华韵达' for o in result['options'])
    assert any(u['provider']=='金华韵达' and '尾箱' in u['reason'] for u in result['unavailable'])


def test_batch_with_only_tail_matches_single_package_quote():
    from app.modules.pricing.express_freight import ExpressBatchEstimateRequest, estimate_batch
    part = dict(label='尾箱',length_cm='10',width_cm='10',height_cm='10',weight_kg='2',package_count=1)
    result = estimate_batch(ExpressBatchEstimateRequest(origin='金华',province='浙江',packages=[part]))
    assert next(o for o in result['options'] if o['provider']=='金华申通')['total'] == D('2.50')


@pytest.mark.parametrize('changes',[{'packages':[]},{'currency':'USD'}, {'packages':[dict(label='尾箱',length_cm=10,width_cm=10,height_cm=10,package_count=1)]}])
def test_batch_rejects_missing_tail_measurements_and_foreign_currency(changes):
    from app.modules.pricing.express_freight import ExpressBatchEstimateRequest
    part = dict(label='整箱',length_cm=10,width_cm=10,height_cm=10,weight_kg=2,package_count=1)
    with pytest.raises(ValidationError):
        ExpressBatchEstimateRequest(**dict({'origin':'金华','province':'浙江','packages':[part]},**changes))


@pytest.mark.anyio
async def test_packaging_reads_carton_and_express_separately_without_net_weight_fallback(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.modules.product import service
    from app.modules.pricing.logistics_router import express_packaging
    sku = SimpleNamespace(express_length=D('360'),express_width=D('280'),express_height=D('160'),
        express_gross_weight=D('3.2'),unit='件',carton_qty=10,carton_length=D('600'),
        carton_width=D('400'),carton_height=D('500'),carton_weight=None,weight=D('2'))
    monkeypatch.setattr(service,'require_available_sku',AsyncMock(return_value=sku))
    result = (await express_packaging(1,None,None))['data']
    assert result['length_cm']==36 and result['weight_kg']==D('3.2')
    assert result['carton_qty']==10
    assert result['carton']['length_cm']==60
    assert result['carton']['weight_kg'] is None  # 不借用单件毛重或净重猜整箱重。


@pytest.mark.parametrize('city', ['22223', '深圳'])
def test_city_must_match_province(city):
    with pytest.raises(AppError, match='请选择与目的省份匹配的城市或地区'):
        estimate(request(province='河南', city=city))


@pytest.mark.parametrize("province,city,billed_weight,bill", [
    ("四川", "遂宁", "4.71", "11.48"),
    ("吉林", "长春", "4.80", "11.64"),
    ("四川", "泸州", "4.26", "10.67"),
])
def test_shandong_weight_only_matches_template_and_bills(province, city, billed_weight, bill):
    from app.modules.pricing.express_freight import WeightEstimateRequest

    for weight, expected in [("4.83", "11.69"), (billed_weight, bill)]:
        result = estimate(WeightEstimateRequest(origin="山东", province=province, city=city, weight_kg=weight))
        assert result["volume_m3"] is None
        assert {option["amount"] for option in result["options"]} == {D(expected)}


def test_parcel_adjustment_scope_and_holdout():
    from types import SimpleNamespace
    from app.modules.pricing.express_freight import (
        WeightEstimateRequest, corrected_weight, parcel_adjustment, parcel_sample,
    )

    sku = SimpleNamespace(sku_code='3183Q', weight=D('4.83'), express_gross_weight=None)
    assert parcel_adjustment(sku)['weight_kg'] == D('4.794')
    sku.express_gross_weight = D('5')
    assert parcel_adjustment(sku) is None
    sku.express_gross_weight = None
    sku.weight = D('5')
    assert parcel_adjustment(sku) is None
    sku.weight = D('4.83')
    sku.sku_code = 'other'
    assert parcel_adjustment(sku) is None

    bills = parcel_sample()['bills']
    for fold in range(5):
        train = [D(row[1]) for i, row in enumerate(bills) if i % 5 != fold]
        errors = [D(0), D(0)]
        for province, _, template, bill in bills[fold::5]:
            for index, weight in enumerate([sku.weight, corrected_weight(sku.weight, train)]):
                result = estimate(WeightEstimateRequest(origin='山东', province=province, weight_kg=weight))
                prices = [option['amount'] for option in result['options']]
                if index == 0:
                    assert D(template).quantize(D('.01')) in prices
                errors[index] += max(min(prices) - D(bill), D(bill) - max(prices), D(0))
        assert errors[1] < errors[0]


def test_yto_verified_routes_and_volume_limits():
    assert option('金华圆通', province='山西', weight_kg='2', package_count=3)['total'] == D('7.05')
    assert option('金华圆通', weight_kg='1.75', length_cm=50, width_cm=20, height_cm=20)['chargeable_weight'] == D('1.75')
    for changes in [dict(weight_kg='2.001'),
                    dict(weight_kg='1.75', province='北京')]:
        assert not any(o['provider'] == '金华圆通' for o in estimate(request(**changes))['options'])


def test_weight_correction_discards_large_discrepancies():
    from app.modules.pricing.express_freight import corrected_weight
    reference = D('7.05')
    assert corrected_weight(reference, [D('0.01')] * 10) == reference
    assert corrected_weight(reference, [D('7')] * 5 + [D('0.01')] * 10) == D('7.038')


def test_dominant_billing_tier_scoped_to_valid_routes_and_source_weight():
    from types import SimpleNamespace
    from app.modules.pricing.express_freight import parcel_adjustment, parcel_contract

    sku = SimpleNamespace(sku_code='3203FZYSG', weight=D('4.2'), express_gross_weight=None)
    result = parcel_adjustment(sku)
    assert result['provider'] == '山东申通'
    assert result['route_counts']['江苏'] == 5 and '山西' not in result['route_counts']
    assert result['weight_kg'] == 5 and result['samples'] == 24
    assert '河南' in result['provinces'] and '山西' not in result['provinces']
    sku.express_gross_weight = D('4.31')
    assert parcel_adjustment(sku) is None
    sku.express_gross_weight = None
    sku.weight = D('4.3')
    assert parcel_adjustment(sku) is None
    assert parcel_contract(sku.sku_code) is None
    assert parcel_contract('0030504')['reference_kg'] == '1.03'
    assert parcel_contract('N0171YG')['reference_kg'] == '0.8'


def test_overweight_rejected_oversize_warned():
    """超重拒绝，超长提醒。"""
    big = estimate(request(length_cm='120', width_cm='80', height_cm='100', weight_kg='300'))
    assert big['options'] == []
    capped = {u['provider']: u['reason'] for u in big['unavailable']}
    for provider in ('金华申通', '金华韵达', '金华圆通'):
        assert '超过表内单包计费重量范围' in capped[provider]
    # 常规小件照旧出价，限制不能误伤
    small = option('金华申通', length_cm='40', width_cm='30', height_cm='20', weight_kg='2')
    assert small['amount'] == D('2.50')
    # 超长件仍显示参考价
    long = estimate(request(length_cm='200', width_cm='10', height_cm='10', weight_kg='3'))
    assert any(u['provider'] == '金华申通' and '长度限制' in u['size_warning'] for u in long['options'])
    # 山东中通的 50kg 口径：40kg 可发、55kg 不出价
    assert any(o['provider'] == '山东中通'
               for o in estimate(request(origin='山东', province='广东', length_cm='60', width_cm='50',
                                         height_cm='40', weight_kg='40'))['options'])
    assert not any(o['provider'] == '山东中通'
                   for o in estimate(request(origin='山东', province='广东', length_cm='60', width_cm='50',
                                             height_cm='40', weight_kg='55'))['options'])


def test_shandong_oversize_reference_and_tail_warning():
    from app.modules.pricing.express_freight import ExpressBatchEstimateRequest, estimate_batch
    pack = dict(length_cm=100,width_cm=100,height_cm=150,weight_kg=1,package_count=1,label='整箱')
    batch = ExpressBatchEstimateRequest(origin='山东',province='浙江',city='金华',
        packages=[pack,dict(pack,height_cm=200,label='尾箱')])
    result = estimate_batch(batch)
    assert len(result['options']) == 2
    for opt in result['options']:
        assert opt['total'] > 0 and not opt['parts'][0]['size_warning']
        assert '尾箱' in opt['size_warning'] and '200 cm' in opt['size_warning']
        assert '150 cm' in opt['size_warning']
