from types import SimpleNamespace

import pytest

from app.modules.product.packing_match import match_key, size_label


def sku(name="折叠浴桶【椭圆】粉色95*55*55", *, spec=None, color=None, material=None, unit="件"):
    return SimpleNamespace(name=name, specification=spec, color=color, material=material, unit=unit)


def test_catalog_flowers_without_spec_or_color():
    # 聚水潭 317 款。3173BL 和 3173FG 的花色只在名称里。
    source = sku("折叠浴桶【椭圆】黄色巴鲁狮95*55*55")
    peers = [
        "摩羯绿;", "粉色菱形", "咖啡菱形", "藏青MDL;", "简约灰;", "小黄鸭;", "蓝色波纹;", "暮云灰;",
    ]
    keys = {match_key(source), *(match_key(sku(f"折叠浴桶【椭圆】{color}95*55*55")) for color in peers)}
    assert len(keys) == 1 and None not in keys
    assert size_label(source) == "95 × 55 × 55"


def test_dimension_notation_and_explicit_colors():
    source = sku()
    source.product_id = 1
    target = sku("折叠浴桶【椭圆】蓝色;95×55×55cm", color="蓝色")
    target.product_id = 2
    assert match_key(source) is not None
    assert match_key(source) == match_key(target)
    assert match_key(source) == match_key(sku("折叠浴桶【椭圆】", spec="９５.０ Ｘ ５５ ＊ ５５ 厘米"))
    assert size_label(target) == "95 × 55 × 55 cm"


def test_duplicate_size_in_name_and_spec_must_agree():
    row = sku("折叠浴桶【圆形】70.50×65mm", spec="70.5*65毫米")
    assert size_label(row) == "70.5 × 65 mm"
    assert match_key(row) == match_key(sku("折叠浴桶【圆形】", spec="70.50*65mm"))
    assert match_key(row) != match_key(sku("折叠浴桶【圆形】", spec="70.5*65cm"))
    assert match_key(sku(spec="95×55×55cm")) == match_key(sku())
    assert size_label(sku(spec="95×55×55cm")) == "95 × 55 × 55 cm"


def test_identical_specs_do_not_override_different_frames():
    plastic = sku("圆形布艺浴桶塑料支架牛津布蓝鲸鱼", spec="70*65")
    steel = sku("圆形布艺浴桶不锈钢支架牛津布暗夜绿", spec="70*65")
    assert match_key(plastic) is not None
    assert match_key(plastic) != match_key(steel)


@pytest.mark.parametrize("other", [
    sku("折叠浴桶【圆管G版椭圆】蓝色95*55*55"),
    sku("折叠浴桶【椭圆】双包边95*55*55", color="双包边"),
    sku("折叠浴桶【椭圆】未知款95*55*55"),
    sku("折叠浴桶【椭圆】95*55*55加厚"),
    sku("折叠浴桶【椭圆】蓝色95*55*55mm"),
    sku("折叠浴桶【椭圆】蓝色95*55"),
    sku("折叠浴桶【椭圆】蓝色55*95*55"),
    sku(spec="带盖"), sku(spec="不锈钢支架"), sku(color="带盖"),
    sku(material="PVC"), sku(unit="套"), sku(unit=""),
])
def test_only_clear_color_differences_can_disappear(other):
    assert match_key(sku()) != match_key(other)


@pytest.mark.parametrize("row", [
    sku("折叠浴桶【圆形G版+DIY】粉色海豚;60*55"),
    sku("【定制】折叠浴桶【椭圆】灰白樱花95*55*55"),
    sku("折叠浴桶【椭圆】桶身95*55*55摩羯绿"),
    sku("【数显】折叠浴桶【椭圆】黄色巴鲁狮  95*55*55"),
    sku(spec="ＤＩＹ"), sku(color="定制蓝"), sku(material="数显"),
    sku(None, spec="95*55*55"), sku("95*55*55"), sku("粉色;95*55*55"),
    sku("尺寸：95*55*55"), sku("12345", spec="95*55*55"),
])
def test_unsafe_or_uninformative_items_have_no_match_key(row):
    assert match_key(row) is None


@pytest.mark.parametrize("row", [
    sku("折叠浴桶【椭圆】95#"), sku("折叠浴桶95*0*55"), sku("折叠浴桶9..5*55*55"),
    sku("折叠浴桶95*55*55*1"), sku("折叠浴桶95*55*55×"), sku("折叠浴桶95cm*55*55"),
    sku("折叠浴桶95*55mm*55cm"), sku("折叠浴桶95*55英寸"), sku("折叠浴桶95*55inch"),
    sku("折叠浴桶95*55/60"), sku("折叠浴桶95*55 90*60"),
    sku("折叠浴桶90~95*55"), sku("折叠浴桶95*55-60"), sku("折叠浴桶95*55²"),
    sku("折叠浴桶95*55克"), sku("折叠浴桶95*55平方米"), sku("折叠浴桶95*55+60"),
    sku(spec="100*55*55"), sku(spec="95*55*55mm"),
])
def test_missing_malformed_or_conflicting_size(row):
    assert match_key(row) is None
    assert size_label(row) == ""
