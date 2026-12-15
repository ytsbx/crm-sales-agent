"""Run from backend with python -m scripts.check_parcel_bills reviewed.jsonl.

Optional --validation-from YYYY-MM-DD separates prior data and known calibration
exposure from validation. It does not train a model or alter rates.

One CNY single-item, adopted, weight-priced bill per line. Required fields:
shipment_key (opaque stable key), date, sku_code, origin, province, provider,
weight_kg, billed_kg, amount, currency. Do not include customer details.
"""
import argparse
import json
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from statistics import mean
from typing import NamedTuple

from app.modules.pricing.express_freight import (
    WeightEstimateRequest, estimate, jinhua_yto, parcel_contract, weight_samples,
)


class BillResult(NamedTuple):
    low: Decimal
    high: Decimal
    actual: Decimal

    @property
    def difference(self):
        return (self.low + self.high) / 2 - self.actual

    @property
    def error(self):
        return abs(self.difference) / self.actual


def evaluate(row):
    if row['currency'] != 'CNY':
        raise ValueError('仅支持人民币运费账单')
    weight = Decimal(str(row['weight_kg']))
    amount = Decimal(str(row['amount']))
    billed = Decimal(str(row['billed_kg']))
    if not all(value.is_finite() and value > 0 for value in (weight, billed, amount)):
        raise ValueError('缺少有效重量或账单金额')
    # Match the default single-SKU form. Bill suggestions require a manual click.
    result = estimate(WeightEstimateRequest(
        origin=row['origin'], province=row['province'], city=row.get('city', ''), weight_kg=weight,
    ))
    prices = {item['provider']: item['amount'] for item in result['options']}
    if not prices:
        return None
    contract = parcel_contract(row['sku_code'])
    route = contract and contract['routes'].get(row['province'])
    if (route and row['origin'] == contract['origin']
            and weight == Decimal(contract['reference_kg'])
            and prices.get(contract['provider']) == Decimal(contract['first_fee'])):
        low, high = prices[contract['provider']], Decimal(route['max_bill'])
    else:
        low, high = min(prices.values()), max(prices.values())
    return BillResult(low, high, amount)


def compare(row):
    result = evaluate(row)
    return result.error if result else None


def groups(row):
    weight = Decimal(str(row['weight_kg']))
    band = next((label for limit, label in [(1, '≤1'), (2, '1–2'), (3, '2–3'), (5, '3–5')]
                 if weight <= limit), '>5')
    billed = Decimal(str(row['billed_kg']))
    flag = '系统重量的0.5至2倍' if weight / 2 <= billed <= weight * 2 else '超出0.5至2倍，待核实'
    return [('全部', '单件'), ('账单重量', flag), ('月份', row['date'][:7]), ('商品', row['sku_code']),
            ('仓库', row['origin']), ('线路', row['origin'] + '→' + row['province']), ('重量kg', band)]


def metrics(results):
    return [len(results), sum(r.low <= r.actual <= r.high for r in results),
            sum(r.error <= Decimal('0.1') for r in results),
            round(mean(abs(r.difference) for r in results), 2),
            round(mean(r.difference for r in results), 2)]


def partition(row, validation_from):
    if date.fromisoformat(row['date']) < validation_from:
        return '前期'
    # The YTO first tier enters the range for any matching parcel, even
    # when the special single-SKU contract does not apply.
    contract = jinhua_yto()
    route_used = (row['origin'] == contract['origin']
                  and row['province'] in contract['routes']
                  and Decimal(str(row['weight_kg'])) <= Decimal(contract['first_kg']))
    if route_used or row['sku_code'] in contract['sku_weights'] or row['sku_code'] in weight_samples():
        return '已校准范围'
    return '验证'


def main():
    parser = argparse.ArgumentParser(description='按发货月份回测已核实的单件快递账单')
    parser.add_argument('bills', type=Path)
    parser.add_argument('--validation-from', type=date.fromisoformat,
                        help='从指定日期（含）验证，单列此前账单及已用于校准的商品和首重线路')
    args = parser.parse_args()
    grouped = defaultdict(list)
    seen = {}
    missing = defaultdict(int)
    with args.bills.open(encoding='utf-8') as source:
        for line in source:
            row = json.loads(line)
            key = row['shipment_key']
            if not key or (key in seen and row != seen[key]):
                raise ValueError('出库标识缺失或重复数据冲突')
            if key in seen:
                continue
            seen[key] = row
            result = evaluate(row)
            group = (partition(row, args.validation_from),) if args.validation_from else ()
            if result is None:
                missing[group] += 1
            else:
                for dimension in groups(row):
                    grouped[group + dimension].append(result)
    prefix = ('样本',) if args.validation_from else ()
    print(*prefix, '维度', '分组', '有报价笔数', '区间内笔数', '中点误差≤10%笔数', '平均绝对误差元', '平均偏差元', '平均区间宽度元', sep='\t')
    for key, results in grouped.items():
        print(*key, *metrics(results), round(mean(r.high - r.low for r in results), 2), sep='\t')
    if args.validation_from:
        for group, count in missing.items():
            print(*group, '无可用费率', count, sep='\t')
    print('无可用费率', sum(missing.values()))


if __name__ == '__main__':
    main()
