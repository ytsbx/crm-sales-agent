from types import SimpleNamespace

import pytest

from app.modules.product.packing_match import match_key, size_label


def sku(name="模拟浴桶【椭圆】粉色93*54*54", *, spec=None, color=None, material=None, unit="件"):
    return SimpleNamespace(name=name, specification=spec, color=color, material=material, unit=unit)


def test_catalog_flowers_without_spec_or_color():
    # 测试同款商品时，花色只写在名称里。
    source = sku("模拟浴桶【椭圆】黄色巴鲁狮93*54*54")
    peers = [
        "摩羯绿;", "粉色菱形", "咖啡菱形", "藏青MDL;", "简约灰;", "小黄鸭;", "蓝色波纹;", "暮云灰;",
    ]
    keys = {match_key(source), *(match_key(sku(f"模拟浴桶【椭圆】{color}93*54*54")) for color in peers)}
    assert len(keys) == 1 and None not in keys
    assert size_label(source) == "93 × 54 × 54"


def test_dimension_notation_and_explicit_colors():
    source = sku()
    source.product_id = 1
    target = sku("模拟浴桶【椭圆】蓝色;93×54×54cm", color="蓝色")
    target.product_id = 2
    assert match_key(source) is not None
    assert match_key(source) == match_key(target)
    assert match_key(source) == match_key(sku("模拟浴桶【椭圆】", spec="９３.０ Ｘ ５４ ＊ ５４ 厘米"))
    assert size_label(target) == "93 × 54 × 54 cm"


def test_duplicate_size_in_name_and_spec_must_agree():
    row = sku("模拟浴桶【圆形】70.50×65mm", spec="70.5*65毫米")
    assert size_label(row) == "70.5 × 65 mm"
    assert match_key(row) == match_key(sku("模拟浴桶【圆形】", spec="70.50*65mm"))
    assert match_key(row) != match_key(sku("模拟浴桶【圆形】", spec="70.5*65cm"))
    assert match_key(sku(spec="93×54×54cm")) == match_key(sku())
    assert size_label(sku(spec="93×54×54cm")) == "93 × 54 × 54 cm"


def test_identical_specs_do_not_override_different_frames():
    plastic = sku("模拟圆形布艺浴桶塑料支架牛津布蓝鲸鱼", spec="73*68")
    steel = sku("模拟圆形布艺浴桶不锈钢支架牛津布暗夜绿", spec="73*68")
    assert match_key(plastic) is not None
    assert match_key(plastic) != match_key(steel)


@pytest.mark.parametrize("other", [
    sku("模拟浴桶【圆管T版椭圆】蓝色93*54*54"),
    sku("模拟浴桶【椭圆】双包边93*54*54", color="双包边"),
    sku("模拟浴桶【椭圆】未知款93*54*54"),
    sku("模拟浴桶【椭圆】93*54*54加厚"),
    sku("模拟浴桶【椭圆】蓝色93*54*54mm"),
    sku("模拟浴桶【椭圆】蓝色93*54"),
    sku("模拟浴桶【椭圆】蓝色54*93*54"),
    sku(spec="带盖"), sku(spec="不锈钢支架"), sku(color="带盖"),
    sku(material="PVC"), sku(unit="套"), sku(unit=""),
])
def test_only_clear_color_differences_can_disappear(other):
    assert match_key(sku()) != match_key(other)


@pytest.mark.parametrize("row", [
    sku("模拟浴桶【圆形T版+DIY】粉色海豚;60*54"),
    sku("【定制】模拟浴桶【椭圆】灰白樱花93*54*54"),
    sku("模拟浴桶【椭圆】桶身93*54*54摩羯绿"),
    sku("【数显】模拟浴桶【椭圆】黄色巴鲁狮  93*54*54"),
    sku(spec="ＤＩＹ"), sku(color="定制蓝"), sku(material="数显"),
    sku(None, spec="93*54*54"), sku("93*54*54"), sku("粉色;93*54*54"),
    sku("尺寸：93*54*54"), sku("12345", spec="93*54*54"),
])
def test_unsafe_or_uninformative_items_have_no_match_key(row):
    assert match_key(row) is None


@pytest.mark.parametrize("row", [
    sku("模拟浴桶【椭圆】93#"), sku("模拟浴桶93*0*54"), sku("模拟浴桶9..5*54*54"),
    sku("模拟浴桶93*54*54*1"), sku("模拟浴桶93*54*54×"), sku("模拟浴桶93cm*54*54"),
    sku("模拟浴桶93*54mm*54cm"), sku("模拟浴桶93*54英寸"), sku("模拟浴桶93*54inch"),
    sku("模拟浴桶93*54/60"), sku("模拟浴桶93*54 90*60"),
    sku("模拟浴桶90~93*54"), sku("模拟浴桶93*54-60"), sku("模拟浴桶93*54²"),
    sku("模拟浴桶93*54克"), sku("模拟浴桶93*54平方米"), sku("模拟浴桶93*54+60"),
    sku(spec="100*54*54"), sku(spec="93*54*54mm"),
])
def test_missing_malformed_or_conflicting_size(row):
    assert match_key(row) is None
    assert size_label(row) == ""
