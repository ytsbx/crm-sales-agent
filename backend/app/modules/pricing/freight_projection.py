"""Estimate historical whole-shipment charges from route and packed volume."""

import json
import math
import re
from functools import lru_cache
from collections import defaultdict
from pathlib import Path
from statistics import mean, median, quantiles


FAMILY_NAMES = ("中空板泡脚桶", "充气浴缸", "折叠浴桶", "七巧浴桶", "圆形PVC浴桶", "长方形浴桶", "中空板泡澡桶")


def package_observations(bills, origin):
    """One whole shipment per source row. Never infer parcels from SKU quantity."""
    seen = set()
    for bill in bills:
        if bill.origin != origin or bill.source_row in seen:
            continue
        if not bill.volume or bill.volume <= 0 or bill.total <= 0:
            continue
        match = re.fullmatch(r"([0-9]{1,6})(?:\.0+)?\s*(?:件|包|箱)?", (bill.package_quantity or "").strip())
        if not match or not 0 < int(match[1]) <= 100000:
            continue
        seen.add(bill.source_row)
        yield dict(volume=float(bill.volume), amount=float(bill.total), packages=int(match[1]),
                   city=bill.city, province=bill.province)


@lru_cache(maxsize=8)
def _package_rates(history_path, revision, origin):
    from .freight_history import read_bills
    rows = list(package_observations(read_bills(history_path), origin))
    if len(rows) < 4:
        return None
    return fit_rates(rows, use_packages=True)


def fit_rates(observations, *, use_packages=False):
    volumes = [math.log(row["volume"]) for row in observations]
    costs = [math.log(row["amount"]) for row in observations]
    x_mean, y_mean = mean(volumes), mean(costs)
    xx = sum((x - x_mean) ** 2 for x in volumes)
    xy = sum((x - x_mean) * (y - y_mean) for x, y in zip(volumes, costs))
    extra = {}
    if use_packages:
        # Fit log(cost) against log(volume) and log(parcel count) jointly.
        counts = [row["packages"] for row in observations]
        z = [math.log(n) for n in counts]
        z_mean = mean(z)
        zz = sum((v - z_mean) ** 2 for v in z)
        xz = sum((x - x_mean) * (v - z_mean) for x, v in zip(volumes, z))
        yz = sum((y - y_mean) * (v - z_mean) for y, v in zip(costs, z))
        det = xx * zz - xz * xz
        if det <= 1e-10 * xx * zz:
            return None
        slope = (xy * zz - yz * xz) / det
        beta = (yz * xx - xy * xz) / det
        intercept = y_mean - slope * x_mean - beta * z_mean
        density = [r["volume"] / r["packages"] for r in observations]
        extra = dict(package_slope=beta, min_packages=min(counts), max_packages=max(counts),
                     min_per_package=min(density), max_per_package=max(density))
    else:
        slope = xy / xx
        intercept = median(y - slope * x for x, y in zip(volumes, costs))
    levels = {"province": {}, "city": {}}
    for level in levels:
        residuals = defaultdict(list)
        sizes = defaultdict(list)
        for row in observations:
            key = row["province"] if level == "province" else f'{row["province"]}/{row["city"]}'
            residual = math.log(row["amount"]) - intercept - slope * math.log(row["volume"])
            if use_packages:
                residual -= beta * math.log(row["packages"])
            if level == "city":
                residual -= levels["province"].get(row["province"], {}).get("offset", 0)
            residuals[key].append(residual)
            sizes[key].append(row["volume"])
        levels[level] = {
            key: {"count": len(values), "min_volume": min(sizes[key]), "max_volume": max(sizes[key]),
                  "offset": median(values) * len(values) / (len(values) + 8)}
            for key, values in residuals.items()
        }
    fit = {"slope": slope, "intercept": intercept, "count": len(observations), **levels, **extra,
           "min_volume": min(row["volume"] for row in observations),
           "max_volume": max(row["volume"] for row in observations)}
    residual_ratios = [
        row["amount"] / point_estimate(fit, row["province"], row["city"], row["volume"], row.get("packages"))
        for row in observations
    ]
    deciles = quantiles(residual_ratios, n=10, method="inclusive")
    return {**fit, "lower_ratio": min(1, deciles[0]), "upper_ratio": max(1, deciles[-1])}


def point_estimate(fit, province, city, volume, packages=None):
    province_rate = fit["province"].get(province, {})
    city_rate = fit["city"].get(f"{province}/{city}", {})
    regional = sum(rate.get("offset", 0) for rate in (province_rate, city_rate) if rate.get("count", 0) >= 3)
    if "package_slope" in fit:
        regional += fit["package_slope"] * math.log(packages)
    return math.exp(fit["intercept"] + fit["slope"] * math.log(volume) + regional)


def build_packing(observations):
    by_sku = defaultdict(list)
    by_family = defaultdict(list)
    for row in observations:
        by_sku[row["sku"]].append(row["unit_volume"])
        if row["family"]:
            by_family[row["family"]].append(row)

    def summarize(values):
        lower, _, upper = quantiles(values, n=4, method="inclusive")
        return {"median": median(values), "lower": lower, "upper": upper, "count": len(values)}

    exact = {}
    for sku, values in by_sku.items():
        if len(values) >= 2:
            stats = summarize(values)
            if stats["upper"] <= 2 * stats["lower"]:
                exact[sku] = stats
    families = {}
    for family, rows in by_family.items():
        if len(rows) >= 4 and len({row["sku"] for row in rows}) >= 3:
            stats = summarize([row["unit_volume"] for row in rows])
            if stats["upper"] <= 2 * stats["lower"]:
                families[family] = stats
    return {"sku": exact, "family": families}


def estimate_from_file(path, *, sku_codes, sku_name, province, city, quantity, volume=None, origin=None,
                       package_count=None, history_path=None):
    if not path:
        return None
    model = json.loads(Path(path).read_text(encoding="utf-8"))
    if model.get("origin") and model["origin"] != origin:
        return {"status": "origin_mismatch"}
    source = "填写的整票方数"
    size = {"median": volume, "lower": volume, "upper": volume, "count": 0}
    if volume is None:
        exact = model["packing"]["sku"]
        candidates = [exact[sku] for sku in sku_codes if sku in exact]
        packing = max(candidates, key=lambda item: item["count"], default=None)
        source = "同商品历史装箱"
        if packing is None:
            family = next((name for name in FAMILY_NAMES if name in sku_name), "")
            packing = model["packing"]["family"].get(family)
            source = "同类商品历史装箱"
        if packing is None:
            return {"status": "need_volume"}
        size = {key: packing[key] * quantity for key in ("median", "lower", "upper")}
        size["count"] = packing["count"]

    fit = model["rates"]
    if size["median"] > fit["max_volume"] * 2:
        return {"status": "outside_volume_range", "volume": round(size["median"], 3),
                "min_volume": fit["min_volume"], "max_volume": fit["max_volume"]}
    used_packages = None
    if volume and package_count and history_path:
        path = Path(history_path)
        stat = path.stat()
        candidate = _package_rates(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size), model.get("origin") or None)
        if (candidate and candidate["min_volume"] <= volume <= candidate["max_volume"]
                and candidate["min_packages"] <= package_count <= candidate["max_packages"]
                and candidate["min_per_package"] <= volume / package_count <= candidate["max_per_package"]):
            fit = candidate
            used_packages = package_count
    extrapolated = size["median"] < fit["min_volume"] or size["median"] > fit["max_volume"]
    city_count = fit["city"].get(f"{province}/{city}", {}).get("count", 0)
    province_count = fit["province"].get(province, {}).get("count", 0)
    route_level = "本市样本" if city_count >= 3 else "省内样本" if province_count >= 3 else "跨地区粗估"
    scope = (fit["city"][f"{province}/{city}"] if city_count >= 3 else
             fit["province"][province] if province_count >= 3 else {})
    bounds = None
    if "min_volume" in scope and "max_volume" in scope:
        bounds = [scope["min_volume"], scope["max_volume"]]
    outside = None if bounds is None else not bounds[0] <= size["median"] <= bounds[1]
    point = point_estimate(fit, province, city, max(size["median"], fit["min_volume"]), used_packages)
    low = point_estimate(fit, province, city, max(size["lower"], fit["min_volume"]), used_packages) * fit["lower_ratio"]
    high = point_estimate(fit, province, city, max(size["upper"], fit["min_volume"]), used_packages) * fit["upper_ratio"]
    if route_level == "跨地区粗估" or extrapolated:
        low *= .85
        high *= 1.2
    return {"status": "estimated", "packages_used": used_packages, "origin": model.get("origin"), "volume": round(size["median"], 3), "volume_source": source,
            "route_volume_bounds": bounds, "outside_route_volume": outside,
            "packing_samples": size["count"], "extrapolated": extrapolated, "route_level": route_level, "route_samples": (
                city_count if city_count >= 3 else province_count if province_count >= 3 else 0
            ), "amount": round(point), "lower": math.floor(low / 5) * 5, "upper": math.ceil(high / 5) * 5}
