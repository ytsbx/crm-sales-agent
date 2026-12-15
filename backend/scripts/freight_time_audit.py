"""From backend: .venv/bin/python -m scripts.freight_time_audit /tmp/holdback.jsonl ~/Desktop/汇馨恒辉物流对账_合并汇总_含截图.xlsx"""
import json
import math
import re
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from statistics import mean, median

import openpyxl

from app.modules.pricing.freight_projection import fit_rates, estimate_from_file, point_estimate
from scripts.check_parcel_bills import evaluate, groups, partition


def summary(data):
    errors = [(l+h)/2-a for l,h,a in data]
    return (len(data), f"{mean(l<=a<=h for l,h,a in data):.1%}",
            *[round(x,2) for x in (mean(h-l for l,h,a in data),mean(errors),mean(map(abs,errors)))],
            f"{median(abs(e)/a for e,(_,_,a) in zip(errors,data)):.1%}")


def report(rows):
    print("|分组|笔数|覆盖率|均宽 ¥|中点偏差 ¥|MAE ¥|中位相对误差|")
    print("|---|---:|---:|---:|---:|---:|---:|")
    for k,v in rows.items():
        print("|"+"|".join(map(str,[k,*summary(v)]))+"|")


def parcel(path):
    print("# 快递单件回放")
    seen, results = {}, defaultdict(list)
    missing, counts, abnormal = Counter(), Counter(), Counter()
    duplicate = 0
    for line in path.read_text().splitlines():
        r=json.loads(line)
        k=r['shipment_key']
        if not k or (k in seen and seen[k]!=r):
            raise ValueError("出库标识冲突")
        if k in seen:
            duplicate+=1
            continue
        seen[k]=r
        phase=partition(r,date(2026,10,1))
        counts[phase]+=1
        b=evaluate(r)
        if not b:
            missing[phase]+=1
            continue
        results[phase].append(b)
        if phase!='验证':
            continue
        for dim,key in groups(r):
            results[dim+' '+key].append(b)
        if r['origin']=='山东' and r['billed_kg']==0.01 and r['amount']==2:
            abnormal[(r['date'],r['sku_code'])]+=1
        alt=evaluate(dict(r,weight_kg=r['billed_kg']))
        if alt:
            results['事后计费重对照'].append(alt)
        else:
            missing['事后对照']+=1
    print(f"按出库去重后 {len(seen)} 笔，重复 {duplicate}，分期 {dict(counts)}，无费率 {sum(missing.values())}。")
    early=[r for r in seen.values() if r['date']<'2026-10-01']
    late=[r for r in seen.values() if partition(r,date(2026,10,1))=='验证']
    for names in [('sku_code',),('origin','province')]:
        keys=lambda data:{tuple(r[n] for n in names) for r in data}
        print(f"{names} 前期与验证共有 {len(keys(early)&keys(late))} 组。")
    print(f"山东 0.01 kg、2 元全部保留，分布 {dict(abnormal)}。计费重仅供事后诊断。")
    print("实际取账单金额，系统预估取报价区间。样本未提供客户代收、公司承担，均不推断。偏差为中点减账单。\n")
    report(results)


def bulk(path):
    print("\n# 大件整票回放")
    book=openpyxl.load_workbook(path,read_only=True,data_only=True)
    sheet=list(book['合并汇总'].values)
    book.close()
    print(dict(Counter(r[1] for r in sheet[1:])))
    rows=json.loads(Path('data/freight-history-local/searchable.json').read_text())
    train,test=[],[]
    reasons=Counter()
    ids=set()
    for r in rows:
        x=sheet[r['source_row']-1]
        if x[1]!='物流运费' or float(x[12])!=float(r['total']):
            raise ValueError('源表与本地记录不符')
        if not r.get('volume'):
            reasons['无方数']+=1
            continue
        if not r.get('date'):
            reasons['无完整日期']+=1
            continue
        if not x[4] or x[4] in ids:
            raise ValueError('物流单号缺失或重复')
        ids.add(x[4])
        pieces=re.fullmatch(r'(\d+)件',str(x[7]))
        row=dict(r,volume=float(r['volume']),amount=float(x[12]),packages=int(pieces[1]) if pieces else None)
        (train if date.fromisoformat(r['date'])<date(2026,7,1) else test).append(row)
    print(f"本地商品匹配记录 {len(rows)}，{dict(reasons)}。按物流单号去重（无出库标识），7 月前 {len(train)}，7 月起 {len(test)}。")
    print("跨期非空内部订单号交集",len({r['order_no'] for r in train if r['order_no']}&{r['order_no'] for r in test if r['order_no']}))
    print('缺内部订单号，按物流单保留',sum(not r['order_no'] for r in train+test))
    held={r['order_no'] for r in test if r['order_no']}
    train=[r for r in train if r['order_no'] not in held]
    print(f"移除前期重叠订单后训练 {len(train)} 笔，后期全部保留。")
    fit=fit_rates(train)
    def pred(r):
        return point_estimate(fit,r['province'],r['city'],max(r['volume'],fit['min_volume']))
    def density(r):
        return math.log(r['packages']/r['volume'])
    # Fit only on prior bills. No change to the deployed estimator or range.
    pairs=[(density(r),math.log(r['amount']/pred(r))) for r in train if r['packages']]
    center=mean(x for x,y in pairs)
    beta=sum((x-center)*y for x,y in pairs)/sum((x-center)**2 for x,y in pairs)
    results=defaultdict(list)
    baseline,trial=[],[]
    with tempfile.TemporaryDirectory() as tmp:
        model=Path(tmp)/'fit.json'
        model.write_text(json.dumps(dict(rates=fit)))
        for r in test:
            v=estimate_from_file(model,sku_codes=[],sku_name='',province=r['province'],city=r['city'],quantity=1,volume=r['volume'])
            if v['status']!='estimated':
                reasons['无报价']+=1
                continue
            for key in ['全部',r['province']+'→'+r['city'],v['route_level']]:
                results[key].append((v['lower'],v['upper'],r['amount']))
            price=v['amount']
            alt=round(pred(r)*math.exp(beta*(density(r)-center))) if r['packages'] else price
            baseline.append(abs(price-r['amount']))
            trial.append(abs(alt-r['amount']))
    print(f"无报价 {reasons['无报价']}，验证缺包裹数 {sum(not r['packages'] for r in test)} 笔沿用原值。")
    print(f"同票点估计 MAE 原模型 {mean(baseline):.2f} 元，尝试用每方包裹数修正 {mean(trial):.2f} 元。区间沿用原算法，未调宽。\n")
    report(results)
    print("\n原表无可靠发货仓、计费重量。本次按目的地列示。既有算法曾参考同批历史样本，仅供回放，不能替代未来独立验证。")


if __name__=='__main__':
    parcel(Path(sys.argv[1]))
    bulk(Path(sys.argv[2]))

