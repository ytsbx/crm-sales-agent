import json
from app.modules.pricing.freight_projection import estimate_from_file, fit_rates


def test_origin_specific_projection(tmp_path):
    path = tmp_path / "sample.json"
    rates = fit_rates([dict(volume=v, amount=v*100, province="浙江", city="金华")
                       for v in (1, 2, 3)])
    path.write_text(json.dumps({"origin": "山东", "rates": rates}))
    kwargs = dict(sku_codes=[], sku_name="", province="浙江", city="金华", quantity=5, volume=2)
    for origin in ("金华", None):
        assert estimate_from_file(path, origin=origin, **kwargs) == {"status": "origin_mismatch"}
    result = estimate_from_file(path, origin="山东", **kwargs)
    assert result["origin"] == "山东"
    assert result["lower"] <= 200 <= result["upper"]


def test_local_volume_bounds_without_price_changes(tmp_path):
    rates = fit_rates([dict(volume=v, amount=v*100, province="浙江", city=c)
                       for c, v in [("金华",1), ("金华",2), ("金华",3), ("杭州",9)]])
    path = tmp_path / "model.json"

    def quote(city, volume, province="浙江"):
        path.write_text(json.dumps({"origin": "山东", "rates": rates}))
        return estimate_from_file(path, origin="山东", sku_codes=[], sku_name="",
                                  province=province, city=city, quantity=1, volume=volume)

    large = quote("金华", 5)
    assert large["outside_route_volume"] and not large["extrapolated"]
    assert large["route_volume_bounds"] == [1, 3]
    for boundary in [1, 3]:
        assert quote("金华", boundary)["outside_route_volume"] is False
    assert quote("杭州", 5)["route_volume_bounds"] == [1, 9]
    assert quote("和田地区", 5, "新疆")["outside_route_volume"] is None
    for level in ("city", "province"):
        for info in rates[level].values():
            del info["min_volume"], info["max_volume"]
    legacy = quote("金华", 5)
    assert legacy["outside_route_volume"] is None
    for field in ("amount", "lower", "upper"):
        assert legacy[field] == large[field]
