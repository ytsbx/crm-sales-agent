"""Read the JST domestic CNY freight report via an authorized Edge agent window."""
import json
import re
import subprocess
import time
import uuid
from datetime import date
from decimal import Decimal


def extract_page(run, start, end):
    targets = json.loads(run('extract', 'discover', '--json'))['targets']
    heads = [n for n, t in enumerate(targets) if '物流单号' in t['columns'] and '发货时间' in t['columns']]
    if len(heads) != 1:
        raise ValueError('未识别唯一运费表')
    header = targets[heads[0]]

    def table(target):
        data = json.loads(run('extract', 'table', '--target', target['target_id'],
                              '--max-columns', '100', '--max-rows', '120', '--max-bytes', '2000000', '--json'))
        if data['coverage']['truncated']:
            raise ValueError('账单读取被截断')
        return data

    head = table(header)
    if head['rows']:
        return parse_page(head['columns'], head['rows'], start, end)
    if heads[0] + 1 >= len(targets):
        raise ValueError('未识别账单明细')
    body = targets[heads[0]+1]
    if header['frame_id'] != body['frame_id'] or body['kind'] != 'table':
        raise ValueError('运费表与表头不一致')
    data = table(body)
    if len(head['columns']) != len(data['columns']):
        raise ValueError('运费表列数不匹配')
    return parse_page(head['columns'], data['rows'], start, end)


def parse_page(columns, records, start, end):
    needed = ['发货时间', '物流单号', '内部订单号', '出库单号', '账单运费支出', '运费', '店铺ID']
    keys = {c['name']: c['key'] for c in columns}
    if any(sum(c['name'] == name for c in columns) != 1 for name in needed):
        raise ValueError('账单列不完整')
    rows = []
    for row in records:
        shipped, tracking, order, outbound, bill, final, shop = [
            ' '.join((row[keys[name]] or '').split()) for name in needed]
        for label in ('币种', '货币', '账单币种'):
            if label in keys and row[keys[label]] not in ('人民币', 'RMB', 'CNY'):
                raise ValueError('只支持人民币运费')
        day = date.fromisoformat(shipped[:10])
        if not start <= day <= end or not all(re.fullmatch('[0-9]+', v) for v in (order, outbound, shop)):
            raise ValueError('账单范围或编号异常')
        amount = None
        if '已采用' in bill and '未采用' not in bill:
            match = re.fullmatch(r'([0-9]+(?:\.[0-9]{1,4})?) 已采用 修改运费', bill)
            if not match or Decimal(match[1]) != Decimal(final):
                raise ValueError('账单与采用金额不一致')
            amount = Decimal(match[1])
        entry = (int(outbound), int(order), tracking.strip(), shop, day, amount)
        if all(k in keys for k in ('发货仓', '系统收货省市区', '账单物流公司')):
            entry += ({k: str(row[keys[k]] or '').strip()[:80]
                       for k in ('发货仓', '系统收货省市区', '账单物流公司')},)
        rows.append(entry)
    return rows


def command(*args):
    p = subprocess.run(['bsk', *args], capture_output=True, text=True, timeout=45)
    if p.returncode:
        raise RuntimeError(f'Edge 操作失败（{args[0]}），未提交数据')
    return p.stdout


def ref(snapshot, pattern):
    m = re.search(r'(@e\d+) ' + pattern, snapshot)
    if not m:
        raise ValueError('聚水潭页面未就绪或登录失效')
    return m[1]


def check_night_window():
    from app.core.timebase import now_business
    if not 2 <= now_business().hour < 5:
        raise RuntimeError('已超出凌晨运费采集时段，保留原数据')


def read_report(browser, start, end):
    check_night_window()
    scope = 'freight-' + uuid.uuid4().hex[:12]
    opened = command('open', 'https://www.erp321.com/epaas', '--browser', browser, '--scope', scope)
    sid = re.search(r'\[state session=([\w-]+)', opened)
    if not sid:
        raise ValueError('未识别 Edge 会话')

    def run(*args):
        if args[0] != "close":
            check_night_window()
        return command(*args, '--session', sid[1])

    def wait_for(pattern):
        for _ in range(12):
            page = run('sync')
            if re.search(pattern, page):
                return page
            time.sleep(1)
        raise ValueError('未找到运费报表控件')

    try:
        run('click', ref(opened, 'link "[^"]* 数据"'))
        run('click', ref(wait_for('button "订单运费查询'), 'button "订单运费查询'))
        page = wait_for('textbox "结束日期"')
        first = ref(page, 'textbox "开始日期"')
        last = ref(page, 'textbox "结束日期"')
        run('click', first)
        for target, day in ((first, start), (last, end)):
            run('fill', target, '--value', day.isoformat())
            run('press', 'Enter', '--ref', target)
        toggle = re.search(r'button "只看有账单"[^\n]*\n\s+(@e\d+) switch \[(checked|unchecked)\]', page)
        if not toggle:
            raise ValueError('无法识别账单筛选')
        if toggle[2] == 'unchecked':
            run('click', toggle[1])
        run('click', ref(run('sync'), 'button "搜 索"'))
        records, seen, total = [], set(), None
        while True:
            time.sleep(2)
            for attempt in range(5):
                page = run('sync')
                count = re.search(r'list "共(\d+)条 .*? (\d+) 条/页', page)
                if not count or 'button "订单发货时间"' not in page or not all(re.search(f'textbox "{name}日期".*="{day}"', page)
                                        for name, day in [('开始', start), ('结束', end)]) or not re.search(
                        r'button "只看有账单"[^\n]*\n\s+@e\d+ switch \[checked\]', page):
                    time.sleep(1)
                    continue
                size, limit = map(int, count.groups())
                if size == 0 and total is None:
                    if attempt == 4:
                        return []
                    time.sleep(1)
                    continue
                try:
                    batch = extract_page(run, start, end)
                except ValueError:
                    if attempt == 4:
                        raise
                    time.sleep(1)
                    continue
                keys = {r[0] for r in batch}
                if (size and limit and len(batch) == len(keys) == min(limit, size-len(records))
                        and not seen.intersection(keys) and total in (None, size)):
                    break
                time.sleep(1)
            else:
                raise ValueError('账单为空、翻页不完整或存在重复出库单，未覆盖旧结果')
            total = size
            records.extend(batch)
            seen.update(keys)
            if len(records) == total:
                if 'listitem "下一页" [disabled]' not in page:
                    raise ValueError('末页校验失败')
                return records
            next_page = re.search(r'listitem "下一页"\s+(@e\d+) button "right"', page)
            if not next_page:
                raise ValueError('账单分页状态异常')
            run('click', next_page[1])
    finally:
        run('close')
