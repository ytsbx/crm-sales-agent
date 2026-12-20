"""Run from the dedicated, memory-limited systemd service. No temporary bill files."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

from jst_freight_report import check_night_window, parse_page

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


def read_server(_browser, start, end, *, include_report=False):
    guard()
    check_night_window()
    result = subprocess.run(
        ['/usr/sbin/runuser','-u','crm-jst-browser','--','env','HOME=/var/lib/crm-jst-browser',
         '/usr/bin/node',str(HERE/'report.cjs'),str(start),str(end)],
        cwd=HERE,env={'PATH':'/usr/local/bin:/usr/bin:/bin','LANG':'C.UTF-8'},
        capture_output=True, timeout=2400, check=True)
    records, report = [], []
    total = None
    for line in result.stdout.splitlines():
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
    from app.modules.order.jst_freight import sync_previous_month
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
    if today.day not in (*range(1,11),15,25):
        raise RuntimeError('不在运费采集日期')
    last = today.replace(day=1)-timedelta(days=1)
    try:
        if last < date.fromisoformat(settings.jst_freight_start):
            # Before the first eligible month, verify the reader only.
            rows = await asyncio.to_thread(read_server, None, last.replace(day=1), last)
            print('仅校验上月账单读取，未入库',len(rows))
        else:
            from functools import partial
            await sync_previous_month(reader=partial(read_server, include_report=True))
    finally:
        await engine.dispose()


if __name__=='__main__':
    asyncio.run(main())
