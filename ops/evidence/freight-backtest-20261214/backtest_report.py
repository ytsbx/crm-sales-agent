"""生成物流试算专项回测的表格部分（只读，不改费率、不写库）。

用法（backend 目录下）：
    .venv/bin/python ../ops/evidence/freight-backtest-20261214/backtest_report.py /tmp/holdback.jsonl

口径：
- 单件、人民币、已核实账单，按出库标识去重（与 scripts/check_parcel_bills.py 一致）。
- 区间 = 同一仓同一目的地、所有可承运渠道报价的最小值到最大值，和页面「快递预估」一致。
- 账单重量 0.01kg 且金额 ≤4 元的记录单列为「账单重量异常」，不计入正常样本的准确率结论。
"""
import json
import sys
from collections import defaultdict
from decimal import Decimal
from statistics import mean, median

sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parents[3] / 'backend'))
from app.modules.pricing.express_freight import WeightEstimateRequest, estimate  # noqa: E402


def band(weight):
    return next((label for limit, label in [(1, '≤1kg'), (2, '1–2kg'), (3, '2–3kg'), (5, '3–5kg')]
                 if weight <= limit), '>5kg')


def rows(path):
    seen = {}
    for line in open(path, encoding='utf-8'):
        row = json.loads(line)
        seen.setdefault(row['shipment_key'], row)
    return [row for row in seen.values() if row['date'] >= '2026-10-01']


def measure(row):
    result = estimate(WeightEstimateRequest(origin=row['origin'], province=row['province'],
                                            city='', weight_kg=Decimal(str(row['weight_kg']))))
    prices = {item['provider']: item['amount'] for item in result['options']}
    if not prices:
        return None
    low, high = min(prices.values()), max(prices.values())
    actual = Decimal(str(row['amount']))
    return {'low': low, 'high': high, 'actual': actual, 'mid': (low + high) / 2,
            'diff': (low + high) / 2 - actual, 'width': high - low, 'prices': prices}


def table(title, groups):
    print(f'\n### {title}\n')
    print('| 分组 | 样本 | 区间覆盖率 | 平均区间宽度 | 中点偏差 | 平均绝对误差 |')
    print('| --- | ---: | ---: | ---: | ---: | ---: |')
    for key, items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), str(kv[0]))):
        count = len(items)
        print(f'| {key} | {count} | {sum(i["low"] <= i["actual"] <= i["high"] for i in items) / count:.0%} '
              f'| {float(mean(i["width"] for i in items)):.2f} | {float(mean(i["diff"] for i in items)):+.2f} '
              f'| {float(mean(abs(i["diff"]) for i in items)):.2f} |')


def collect(samples):
    buckets = defaultdict(list)
    for row, result in samples:
        for name, key in [('仓库', row['origin']),
                          ('线路', f"{row['origin']}→{row['province']}"),
                          ('重量段', band(Decimal(str(row['weight_kg'])))),
                          ('商品', row['sku_code'])]:
            buckets[(name, key)].append(result)
    return buckets


def main(path):
    data = rows(path)
    normal, abnormal, missing = [], [], []
    for row in data:
        result = measure(row)
        if result is None:
            missing.append(row)
        elif row['billed_kg'] <= 0.05 and row['amount'] <= 4:
            abnormal.append((row, result))
        else:
            normal.append((row, result))
    print(f'验证样本 {len(data)}，有报价 {len(data) - len(missing)}，无费率 {len(missing)}')
    print(f'正常账单 {len(normal)}，账单重量 0.01kg 异常 {len(abnormal)}')

    print('\n## 一、正常账单（排除 0.01kg 单据）\n')
    table('仓库', {(k[1]): v for k, v in collect(normal).items() if k[0] == '仓库'})
    table('线路', {(k[1]): v for k, v in collect(normal).items() if k[0] == '线路'})
    table('重量段', {(k[1]): v for k, v in collect(normal).items() if k[0] == '重量段'})
    table('商品', {(k[1]): v for k, v in collect(normal).items() if k[0] == '商品'})

    print('\n## 二、重量替代对照（把系统单重换成账单计费重）\n')
    print('| 口径 | 样本 | 平均绝对误差 | 误差中位数 | ≤0.5 元占比 | ≤1 元占比 |')
    print('| --- | ---: | ---: | ---: | ---: | ---: |')
    for label, use_bill in [('系统单重', False), ('账单计费重', True)]:
        diffs = []
        for row, _ in normal:
            weight = Decimal(str(row['billed_kg'])) if use_bill else Decimal(str(row['weight_kg']))
            result = estimate(WeightEstimateRequest(origin=row['origin'], province=row['province'],
                                                    city='', weight_kg=weight))
            prices = [item['amount'] for item in result['options']]
            if not prices:
                continue
            diffs.append(abs((min(prices) + max(prices)) / 2 - Decimal(str(row['amount']))))
        print(f'| {label} | {len(diffs)} | {float(mean(diffs)):.2f} | {float(median(diffs)):.2f} '
              f'| {sum(d <= Decimal("0.5") for d in diffs) / len(diffs):.0%} '
              f'| {sum(d <= 1 for d in diffs) / len(diffs):.0%} |')

    print('\n## 三、账单重量 0.01kg 的集中记录\n')
    print('| 出库标识 | 仓库 | 省份 | SKU | 单重 | 计费重 | 实际 | 系统区间 |')
    print('| --- | --- | --- | --- | ---: | ---: | ---: | --- |')
    for row, result in abnormal:
        print(f"| {row['shipment_key'][:8]} | {row['origin']} | {row['province']} | {row['sku_code']} "
              f"| {row['weight_kg']} | {row['billed_kg']} | {row['amount']:.2f} "
              f"| {result['low']:.2f}–{result['high']:.2f} |")

    print('\n## 四、正常账单里偏差超过 1 元的记录\n')
    print('| 仓库 | 线路 | SKU | 单重 | 计费重 | 实际 | 区间 | 中点偏差 | 渠道 |')
    print('| --- | --- | --- | ---: | ---: | ---: | --- | ---: | --- |')
    for row, result in sorted(normal, key=lambda item: -abs(item[1]['diff'])):
        if abs(result['diff']) <= 1:
            continue
        print(f"| {row['origin']} | {row['province']} | {row['sku_code']} | {row['weight_kg']} "
              f"| {row['billed_kg']} | {result['actual']:.2f} | {result['low']:.2f}–{result['high']:.2f} "
              f"| {float(result['diff']):+.2f} | {row['provider']} |")


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else '/tmp/holdback.jsonl')