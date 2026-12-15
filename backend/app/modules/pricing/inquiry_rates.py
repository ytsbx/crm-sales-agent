"""Local carrier inquiry comparisons. No tariff or settlement writes."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from statistics import mean, quantiles

LOCAL = timezone(timedelta(hours=8))
MIN_DAYS = 3
D = Decimal


def day(row):
    stamp = row.created_at
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(LOCAL).date()


def value(row, field):
    entry = row.raw_data.get(field)
    return D(str(entry)) if entry is not None else None


def money(x):
    return str(x.quantize(D(".01"), rounding=ROUND_HALF_UP))


def rate_table(rows, key):
    samples = [r for r in rows if value(r, key)]
    if len({day(r) for r in samples}) < MIN_DAYS:
        return None
    sizes = [value(r, key) for r in samples]
    rates = [r.amount / v for r, v in zip(samples, sizes)]
    low, _, high = quantiles(rates, n=4, method="inclusive")
    return min(sizes),max(sizes),low,high


def price_band(table, size):
    if not table or not size or not table[0] <= size <= table[1]:
        return None
    _, _, low, high = table
    return [money(low*size), money(high*size)]


def midpoint(band):
    return (D(band[0])+D(band[1]))/2


def shift(band, target):
    half = (D(band[1])-D(band[0]))/2
    middle = max(half, target)
    return [money(middle-half),money(middle+half)]


def analyze(rows, volume, gross, reference=None):
    paired = [r for r in rows if value(r, "gross_kg") and value(r, "volume")]
    days = sorted({day(r) for r in paired})
    # Hold out the most recent third of complete days. Compare on identical bills.
    split = days[len(days)*2//3] if days else None
    prior = [r for r in paired if day(r) < split]
    held = [r for r in paired if day(r) >= split]
    fields = ("volume", "gross_kg")
    errors = {key: [] for key in fields}
    trained = {k: rate_table(prior,k) for k in fields}
    trials = []
    for r in held:
        bands = {k: price_band(trained[k], value(r,k)) for k in fields}
        if all(bands.values()):
            trials.append((r,bands))
            for k in fields:
                errors[k].append(abs(midpoint(bands[k])-r.amount))
    current = {k: price_band(rate_table(paired,k), size) for k,size in zip(fields, (volume,gross))}
    result = dict(provider=rows[0].provider, count=len(rows), paired=len(paired),
                  volume=current["volume"] or price_band(rate_table(rows,"volume"),volume),
                  gross_kg=current["gross_kg"], recommended=None,
                  tested=len(errors["volume"]), held=len(held))
    if len(days) < 9 or not held or len(errors["volume"]) != len(held):
        return result
    scores = {k: mean(errors[k]) for k in fields}
    result["mae"] = {k: money(scores[k]) for k in fields}
    # Require improvement over the alternative on both MAE and a majority of bills.
    best, other = sorted(fields, key=scores.get)
    wins = sum(a < b for a,b in zip(errors[best],errors[other]))
    if (all(current.values()) and result["mae"][best] != result["mae"][other]
            and wins*2 > len(held) and scores[best] < scores[other]):
        result["recommended"] = best
        if reference and all(r.raw_data.get("reference") for r in held):
            before, after = [], []
            for row, bands in trials:
                original = row.raw_data["reference"]
                adjusted = shift(original,midpoint(bands[best]))
                for bucket, band in ((before, original), (after, adjusted)):
                    bucket.append((abs(midpoint(band)-row.amount), D(band[0]) <= row.amount <= D(band[1])))
            if sum(x[0] for x in after) < sum(x[0] for x in before) and sum(x[1] for x in after) >= sum(x[1] for x in before):
                result["adjusted"] = shift(reference,midpoint(current[best]))
    return result


def by_provider(rows, volume, gross, reference=None):
    groups = defaultdict(list)
    for row in rows:
        groups[row.provider].append(row)
    return [analyze(group,volume,gross,reference) for group in groups.values()]

