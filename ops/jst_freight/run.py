"""Run from the dedicated, memory-limited systemd service. No temporary bill files."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

from jst_freight_report import check_night_window, parse_export, parse_page

APP = Path('/opt/crm-sales-agent/app/backend')
HERE = Path(__file__).resolve().parent


def guard():
    group = Path('/proc/self/cgroup').read_text().strip().split(':', 2)[-1]
    if not group.endswith('/crm-jst-freight.service'):
        raise RuntimeError('运费采集必须在限额服务中运行')
    cap = (Path('/sys/fs/cgroup') / group.lstrip('/') / 'memory.max').read_text().strip()
    if not cap.isdigit() or not 0 < int(cap) <= 3 * 1024**3:
        raise RuntimeError('运费采集内存上限未生效')
    sys.path.insert(0, '/opt/crm-jst-browser-login')
    from resource_guard import check_capacity
    check_capacity()
    import time
    from check_cost import PROFILE_LOCK
    stop = time.monotonic() + 90
    while PROFILE_LOCK.is_symlink():
        if time.monotonic() >= stop:
            raise RuntimeError('聚水潭浏览器使用中，稍后重试')
        time.sleep(3)


def read_server(_browser, start, end, *, include_report=False):
    guard()
    check_night_window()
    result = subprocess.run(
        ['/usr/sbin/runuser','-u','crm-jst-browser','--','env','HOME=/var/lib/crm-jst-browser',
         '/usr/bin/node',str(HERE/'report.cjs'),str(start),str(end)],
        cwd=HERE,env={'PATH':'/usr/local/bin:/usr/bin:/bin','LANG':'C.UTF-8'},
        capture_output=True, timeout=2400, check=True)
    stdout = result.stdout.encode() if isinstance(result.stdout, str) else result.stdout
    head, has_newline, body = stdout.partition(b'\n')
    try:
        meta = json.loads(head) if has_newline else None
    except ValueError:
        meta = None
    if isinstance(meta, dict) and meta.get('export') == 'xlsx':
        expected = meta.get('expected')
        if not isinstance(expected, int) or isinstance(expected, bool) or expected <= 0:
            raise ValueError('账单导出缺少完整页数')
        records, report = parse_export(body, start, end, expected=expected)
        if not records:
            raise ValueError('账单导出无有效已出库账单')
        print(f'运费账单批量导出解析 {len(records)} 行（页面 {expected} 行）', file=sys.stderr)
        check_night_window()
        return (records, report) if include_report else records
    records, report = [], []
    total = None
    for line in stdout.splitlines():
        entry = json.loads(line)
        if total is not None:
            raise ValueError('账单结束标识异常')
        if 'total' in entry:
            total = entry['total']
        else:
            rows = entry['rows']
            if include_report:
                report.extend(rows)
            fields = [dict(name=k,key=k) for k in rows[0]]
            records.extend(parse_page(fields, rows, start, end))
    if total != len(records) or len({r[0] for r in records}) != total:
        raise ValueError('未读全运费账单')
    check_night_window()
    return (records, report) if include_report else records


async def main():
    os.chdir(APP)
    sys.path.insert(0, str(APP))
    from app.modules.order.jst_freight import BILL_DAYS, sync_freight_bills
    from app.core.config import settings
    from app.core.database import engine
    from app.core.timebase import today_business
    from datetime import date, timedelta
    import logging
    logging.basicConfig(level=logging.INFO)
    guard()
    if '--check' in sys.argv:
        print('freight runtime OK',settings.jst_freight_start)
        return
    check_night_window()
    today = today_business()
    if today.day not in BILL_DAYS:
        raise RuntimeError('不在运费采集日期')
    last = today.replace(day=1)-timedelta(days=1)
    try:
        if last < date.fromisoformat(settings.jst_freight_start):
            # Before the first eligible month, verify the reader only.
            rows = await asyncio.to_thread(read_server, None, last.replace(day=1), last)
            print('仅校验上月账单读取，未入库',len(rows))
        else:
            from functools import partial
            await sync_freight_bills(reader=partial(read_server, include_report=True))
    finally:
        await engine.dispose()


if __name__=='__main__':
    asyncio.run(main())
