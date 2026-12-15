"""Read-only workbook replay. Run from backend with -m scripts.freight_origin_audit XLSX OCR_ROOT NEW_DIRECTORY."""
import json
import math
import re
from xml.etree import ElementTree
import sys
import zipfile
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

import openpyxl

from app.modules.pricing.express_freight import destinations
from app.modules.pricing.freight_projection import estimate_from_file, fit_rates, point_estimate
from scripts.freight_time_audit import report

LOCAL = Path('data/freight-history-local')


def headers(root, archive, sheet):
    years = defaultdict(set)
    found = set()
    links = ElementTree.fromstring(archive.read('xl/drawings/_rels/drawing1.xml.rels'))
    assets = {r.attrib['Id']: Path(r.attrib['Target']).name for r in links}
    drawing = ElementTree.fromstring(archive.read('xl/drawings/drawing1.xml'))
    for anchor in drawing:
        blip = anchor.find('.//{*}blip')
        if blip is None:
            continue
        key = next(v for k, v in blip.attrib.items() if k.endswith('}embed'))
        i = int(anchor.findtext('{*}from/{*}row')) + 1
        col = int(anchor.findtext('{*}from/{*}col')) + 1
        path = root / 'ocr_results' / f'{i}_{col}_{assets[key]}.json'
        if not path.exists():
            continue
        boxes = json.loads(path.read_text())
        stamp = re.fullmatch(r'(\d+)\.(\d+)\.?', str(sheet[i][2]))
        if stamp:
            for box in boxes:
                if box['y'] <= .4:
                    continue
                for year, month, day in re.findall(r'(202[456])[-./年](\d{1,2})[-./月](\d{1,2})', box['t']):
                    try:
                        observed = date(int(year), int(month), int(day))
                        bill_day = date(int(year), *map(int, stamp.groups()))
                    except ValueError:
                        continue
                    if abs((observed-bill_day).days) <= 7:
                        years[i].add(int(year))
        for box in boxes:
            text = re.sub(r'\s+', '', box['t'])
            if box['y'] > .65 and re.fullmatch(r'天初塑业[（(]山东仓[）)](发货单)?', text):
                found.add(i)
    return found, years


def route(address):
    for province, cities in destinations().items():
        m = re.search(re.escape(province) + r'(?:省|壮族自治区|自治区)', address or '')
        if m:
            tail = address[m.end():].strip()
            for city in cities:
                if tail.startswith(city):
                    return province, city
    return None


def replay(rows, month, title):
    train = [r for r in rows if r['month'] < month]
    test = [r for r in rows if r['month'] >= month]
    blocked = {r['order'] for r in test if r['order']}
    train = [r for r in train if r['order'] not in blocked]
    print(f'\n### {title} · {month} 月起验证\n')
    print(f'训练 {len(train)}，验证 {len(test)}，前后无相同非空内部单号。')
    fit = fit_rates(train)

    def base(r):
        return point_estimate(fit, r['province'], r['city'], max(fit['min_volume'], r['volume']))

    def density(r):
        return math.log(r['packages'] / r['volume'])

    pairs = [(density(r), math.log(r['amount'] / base(r))) for r in train if r['packages']]
    center = mean(x for x, _ in pairs)
    beta = sum((x-center)*y for x, y in pairs) / sum((x-center)**2 for x, _ in pairs)
    groups = defaultdict(list)
    errors = []
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / 'model.json'
        path.write_text(json.dumps({'rates': fit}))
        for r in test:
            v = estimate_from_file(path, sku_codes=[], sku_name='', quantity=1,
                                   province=r['province'], city=r['city'], volume=r['volume'])
            if v['status'] != 'estimated':
                continue
            actual = r['amount']
            old = v['amount']
            new = round(base(r)*math.exp(beta*(density(r)-center))) if r['packages'] else old
            errors.append((abs(old-actual), abs(new-actual)))
            for key in ('原区间', r['province']+' · '+r['city']):
                groups[key].append((v['lower'], v['upper'], actual))
    print(f'无报价 {len(test)-len(errors)}。点估计 MAE 从 {mean(x for x,y in errors):.2f} 到 {mean(y for x,y in errors):.2f} 元。'
          f'改善 {sum(x>y for x,y in errors)} 笔，变差 {sum(x<y for x,y in errors)} 笔。以下是原区间的中点指标。\n')
    report(groups)


def main(file, root, out, *, audit_only=False):
    out.mkdir(mode=0o700, exist_ok=False)
    book = openpyxl.load_workbook(file, read_only=True, data_only=True)
    sheet = dict(enumerate(book.worksheets[0].values, 1))
    conflicts = {x[2] for x in book.worksheets[1].values if '不一致' in str(x[10])}
    book.close()
    with zipfile.ZipFile(file) as z:
        marked, years = headers(root, z, sheet)
    verified = {r['row']: r for r in json.loads((root/'volume_observations.json').read_text())}
    bills = json.loads((LOCAL/'searchable.json').read_text())
    for bill in bills:
        i = bill['source_row']
        assert float(bill['total']) == float(sheet[i][12])
        if i in marked and not bill.get('origin'):
            bill['origin'] = '山东'
    print('# 汇馨恒辉整票账单复核\n')
    print('431 笔商品记录中，严格匹配山东仓抬头', sum(b.get('origin') == '山东' for b in bills), '笔。其余仓库不猜。')
    (out/'searchable.json').write_text(json.dumps(bills, ensure_ascii=False))
    rows, seen, reasons = [], set(), Counter()
    for i, x in sheet.items():
        if x[1] != '物流运费':
            continue
        m = re.fullmatch(r'(\d+(?:\.\d+)?)方?', str(x[8]).strip())
        if not m or float(m[1]) <= 0:
            reasons['无有效方数'] += 1
            continue
        if i in verified:
            r = verified[i]
            assert r['volume'] == float(m[1]) and r['amount'] == float(x[12])
            province, city = r['province'], r['city']
        else:
            match = route(x[6])
            if not match:
                reasons['待核线路'] += 1
                continue
            province, city = match
        if x[4] and x[4] in seen:
            raise ValueError('重复运单需核实')
        seen.add(x[4])
        p = re.fullmatch(r'(\d+)件?', str(x[7]))
        rows.append(dict(province=province, city=city, amount=float(x[12]), volume=float(m[1]),
                         month=int(x[2].split('.')[0]), packages=int(p[1]) if p else None,
                         order=x[5], warehouse=i in marked, waybill=x[4], row=i))
    print('按方可回放',len(rows),'笔，未入组',dict(reasons),'。新识别原表行',[r['row'] for r in rows if r['row'] not in verified])
    print('缺物流单号',sum(not r['waybill'] for r in rows),'笔按原表独立行保留。重复表金额冲突涉及',
          sum(r['waybill'] in conflicts for r in rows),'笔。')
    print('原表日期为月日，按账期月份排序，无法保证跨年顺序。缺出库号，不等同于按出库去重。'
          '仅检验实际方数已知时的费用，包裹数缺失沿用原值。两期窗口重叠，不合并计分。')
    matched = [r for r in rows if r['warehouse']]
    dated = [r for r in matched if years[r['row']] == {2026}]
    if audit_only:
        return dated, sheet
    payload = {'origin': '山东', 'rates': fit_rates(matched), 'packing': {'sku': {}, 'family': {}}}
    (out/'freight_projection.json').write_text(json.dumps(payload, ensure_ascii=False))
    print('山东抬头且截图日期与账单月日相差不超过七天、只匹配到 2026 年', len(dated), '笔。仅作时间敏感性复核。')
    for data, title in [(dated, '山东仓 · 2026 年截图日期佐证'), (rows, '全部可定位账单'), ([r for r in rows if r['warehouse']], '山东仓抬头')]:
        for month in (6, 7):
            replay(data, month, title)


if __name__ == '__main__':
    main(*map(Path, sys.argv[1:]))

