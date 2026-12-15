"""Offline rolling evaluation. From backend: python -m scripts.freight_rolling XLSX OCR_ROOT"""
import json
import math
import sys
from collections import Counter, defaultdict
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

from app.modules.pricing.freight_projection import estimate_from_file, fit_rates, point_estimate
from scripts.freight_origin_audit import main as extract
from scripts.freight_time_audit import report


def adjustments(train, fit):
    """Fit a common package correction, then shrink local volume slopes toward zero."""
    def density(r):
        return math.log(r['packages'] / r['volume'])

    def residual(r):
        return math.log(r['amount'] / point_estimate(
            fit, r['province'], r['city'], max(fit['min_volume'], r['volume'])))

    pairs = [(density(r), residual(r)) for r in train if r['packages']]
    center = mean(x for x, _ in pairs)
    spread = sum((x-center)**2 for x, _ in pairs)
    beta = sum((x-center)*y for x,y in pairs) / spread if spread else 0

    def package(r):
        return beta*(density(r)-center) if r['packages'] else 0

    lanes = defaultdict(list)
    for r in train:
        lanes[r['province'], r['city']].append((math.log(r['volume']), residual(r)-package(r)))

    def lane(r):
        data = lanes.get((r['province'], r['city']), [])
        if len(data) < 3:
            return 0
        xs = [x for x, _ in data]
        x0 = mean(xs)
        # Same prior strength as existing regional pooling. No extrapolated correction.
        slope = sum((x-x0)*y for x,y in data) / (8 + sum((x-x0)**2 for x in xs))
        x = max(min(xs), min(max(xs), math.log(r['volume'])))
        return slope*(x-x0)
    return package, lane


def replay(rows, sheet):
    tables = defaultdict(list)
    support = defaultdict(list)
    routes = defaultdict(list)
    errors = []
    missing = Counter()
    dates = Counter(r['month'] for r in rows)
    print('# 山东仓逐月回放\n')
    print('按账单月分布', sorted(dates.items()), '。1–3 月起训，4 月起每月只用此前月份，验证票只出现一次。')
    print('仅用发货单抬头及日期佐证的 2026 样本，日期取账单月。原表无出库号，按物流单核对。')
    for month in sorted(m for m in dates if m >= 4):
        test = [r for r in rows if r['month']==month]
        blocked = {r['order'] for r in test if r['order']}
        prior = [r for r in rows if r['month'] < month]
        train = [r for r in prior if r['order'] not in blocked]
        fit = fit_rates(train)
        pack, lane = adjustments(train, fit)
        print(f"\n{month} 月训练 {len(train)}，排除重叠 {len(prior)-len(train)}，验证 {len(test)}。")
        with TemporaryDirectory() as folder:
            model = Path(folder)/'fit.json'
            model.write_text(json.dumps({'rates':fit, 'origin':'山东'}))
            for r in test:
                v = estimate_from_file(model, sku_codes=[], sku_name='', origin='山东',
                                       province=r['province'], city=r['city'], quantity=1, volume=r['volume'])
                if v['status']!='estimated':
                    missing[month]+=1
                    continue
                y = r['amount']
                mid = (v['lower']+v['upper'])/2
                shifts = [0,pack(r),pack(r)+lane(r)]
                diffs = []
                for label, adjustment in zip(('原区间','包裹修正','包裹及线路斜率'), shifts):
                    delta = max(-v['lower'], 5*round(mid*math.expm1(adjustment)/5))
                    result = (v['lower']+delta,v['upper']+delta,y)
                    diffs.append(abs(mid+delta-y))
                    for key in ('合计',f'{month} 月'):
                        tables[f'{key} · {label}'].append(result)
                    routes[f"{r['province']}/{r['city']} · {label}"].append(result)
                scope = v['route_level']
                if v['outside_route_volume']:
                    scope += ' · 超出本地历史方数'
                support[scope].append((v['lower'],v['upper'],y))
                errors.append((diffs,r,v))
    print('\n无报价',dict(missing),'，包裹数缺失',sum(not r['packages'] for _,r,_ in errors),'，运单号缺失',sum(not r['waybill'] for _,r,_ in errors),'。')
    print('误差为区间中点减实际整票运费，正值表示高估。每票只平移，宽度与原版相同。\n')
    report(tables)
    print('\n## 原区间按可用地区与方数分组\n')
    report(support)
    print('\n## 原区间中点绝对误差最大的 8 票（全部计入）\n')
    print('|原表行|城市|承运商|方数|包裹数|原区间|实际|送货费列|其他费列|')
    print('|---|---|---|---|---|---|---|---|---|')
    for _,r,v in sorted(errors,key=lambda t:-t[0][0])[:8]:
        x=sheet[r['row']]
        print('|'+ '|'.join(str(n) if n is not None else '未填' for n in
              (r['row'],r['city'],x[3],r['volume'],r['packages'],f"{v['lower']}–{v['upper']}",r['amount'],x[10],x[11]))+'|')
    print('\n## 线路分组\n')
    report(routes)
    print('\n同一批历史账单曾用于方案研究，逐月重训不能消除选模偏差。未更改计费规则。')


if __name__ == '__main__':
    with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
        rows, sheet = extract(Path(sys.argv[1]), Path(sys.argv[2]), Path(tmp)/'local', audit_only=True)
    replay(rows, sheet)

