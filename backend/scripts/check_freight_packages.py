"""Read-only repeated five-fold replay of explicit-volume shipment estimates."""
import json
from pathlib import Path
from random import Random
from statistics import mean, median
import sys

from app.modules.pricing.freight_history import read_bills
from app.modules.pricing.freight_projection import fit_rates, package_observations, point_estimate


def replay(folder):
    origin = json.loads((folder / "freight_projection.json").read_text()).get("origin")
    rows = list(package_observations(read_bills(folder / "searchable.json"), origin))
    rng = Random(11)
    errors = {"volume": [], "parcels": []}
    adjusted = 0
    width = len(rows) // 5
    for _ in range(30):
        rng.shuffle(rows)
        for k in range(5):
            test = rows[k * width:(k + 1) * width if k < 4 else None]
            train = [row for row in rows if row not in test]
            base = fit_rates(train)
            model = fit_rates(train, use_packages=True)
            for row in test:
                v, n = row["volume"], row["packages"]
                usable = (model and model["min_volume"] <= v <= model["max_volume"]
                          and model["min_packages"] <= n <= model["max_packages"]
                          and model["min_per_package"] <= v/n <= model["max_per_package"])
                adjusted += bool(usable)
                for key, rates in (("volume", base), ("parcels", model if usable else base)):
                    point = point_estimate(rates, row["province"], row["city"], max(v, rates["min_volume"]), n)
                    errors[key].append(abs(point / row["amount"] - 1))
    print(origin, len(rows), "shipments", adjusted, "adjusted predictions")
    for key, values in errors.items():
        print(key, f"median {median(values):.2%}, mean {mean(values):.2%}")


if __name__ == "__main__":
    replay(Path(sys.argv[1]))
