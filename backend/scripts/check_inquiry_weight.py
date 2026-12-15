"""Offline only: python -m scripts.check_inquiry_weight LOCAL.sqlite YYYY-MM-DD
Reads logistics_quotes from a local isolated snapshot, never updates rates.
"""
import argparse
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from statistics import mean, median

from app.modules.pricing.freight_inquiry import Inquiry, METHOD


def compare(rows, cutoff):
    groups = defaultdict(list)
    seen = {}
    for ts, raw in rows:
        item = Inquiry.model_validate_json(raw)
        if item.request_id in seen:
            if item != seen[item.request_id]:
                raise ValueError('同一询价标识数据冲突')
            continue
        seen[item.request_id] = item
        when = datetime.fromisoformat(ts)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        day = when.astimezone(timezone(timedelta(hours=8))).date()
        groups[item.provider, item.origin, item.province, item.city].append((day, item))

    for lane, records in groups.items():
        train = [r for d,r in records if d < cutoff and r.gross_kg]
        test = [r for d,r in records if d >= cutoff and r.gross_kg]
        out = dict(lane=lane, train=len(train), test=len(test),
                   missing_weight=len(records)-len(train)-len(test),
                   zero_amount=sum(r.amount == 0 for _,r in records))
        if not test or len(train)<2:
            yield dict(out, status='前后期样本不足')
            continue
        # Diagnostic benchmarks, never a contract or automatic quote.
        a = median(r.amount/r.volume for r in train)
        b = median(r.amount/r.gross_kg for r in train)
        def mae(fn):
            return str(mean(abs(fn(r)-r.amount) for r in test).quantize(Decimal('0.01')))
        out.update(volume_mae=mae(lambda r:a*r.volume), weight_mae=mae(lambda r:b*r.gross_kg))
        ordered = sorted(train, key=lambda r:r.gross_kg/r.volume)
        candidates = []
        for i in range(2,len(train)-1):
            low, high = ordered[:i], ordered[i:]
            per_cube = median(r.amount/r.volume for r in low)
            per_kg = median(r.amount/r.gross_kg for r in high)
            if not per_cube or not per_kg:
                continue
            split = per_cube/per_kg
            if not low[-1].gross_kg/low[-1].volume < split < high[0].gross_kg/high[0].volume:
                continue
            error = sum(abs(max(r.volume*per_cube,r.gross_kg*per_kg)-r.amount) for r in train)
            candidates.append((error,per_cube,per_kg))
        if not candidates:
            yield dict(out,status='没有可验证的分界')
            continue
        _, cube, kg = min(candidates)
        sides = {r.volume*cube > r.gross_kg*kg for r in test if r.volume*cube != r.gross_kg*kg}
        out['combined_mae'] = mae(lambda r:max(r.volume*cube,r.gross_kg*kg))
        if len(sides)<2:
            yield dict(out,status='验证期未覆盖两侧')
            continue
        yield dict(out,status='仅供回测，非合同系数',candidate_divisor=str(round(1000000*kg/cube,2)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot',type=Path)
    parser.add_argument('cutoff',type=date.fromisoformat)
    args = parser.parse_args()
    with closing(sqlite3.connect(args.snapshot.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        rows = db.execute("SELECT created_at, raw_data FROM logistics_quotes WHERE shipping_method=? AND currency='CNY'", (METHOD,))
        for result in compare(rows,args.cutoff):
            print(json.dumps(result,ensure_ascii=False))
