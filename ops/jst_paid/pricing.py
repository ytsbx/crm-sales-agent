"""Bounded supply price recovery. No ERP mutations, no payment or stock writes."""
import asyncio
from collections import Counter, defaultdict, deque
from datetime import date, timedelta
import re
import fcntl
import json
import os
from pathlib import Path
import subprocess
import time

from run import PRIVATE_EXPORTS, OWNER, RETRY_DIR, load_crm_environment, pause_for_login
from resource_guard import check_capacity

HERE = Path(__file__).resolve().parent
BATCH = 20
MAX_BATCHES = 6
EXPORT_TIMEOUT = 205
RESERVE = EXPORT_TIMEOUT + 45
DEFAULT_START = date(2026, 11, 1)


def range_bounds(start=None, end=None, *, today):
    """把含首尾的业务日转换为北京时间半开区间；无参数时沿用每日范围。"""
    from app.core.timebase import business_day_start
    if (start is None) != (end is None):
        raise ValueError('历史补算须同时指定开始日期和结束日期')
    history = start is not None
    if not history:
        start, end = DEFAULT_START, today - timedelta(days=1)
    elif start > end or end >= today:
        raise ValueError('日期范围须为已结束的业务日，且开始日期不晚于结束日期')
    stop = end + timedelta(days=1)
    return (business_day_start(start.year, start.month, start.day),
            business_day_start(stop.year, stop.month, stop.day), history)


def parse_args(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', type=date.fromisoformat,
                        help='历史补算开始业务日（含），须与 --end 同时提供')
    parser.add_argument('--end', type=date.fromisoformat,
                        help='历史补算结束业务日（含），须早于今天')
    args = parser.parse_args(argv)
    if (args.start is None) != (args.end is None):
        parser.error('--start 和 --end 必须同时提供')
    if args.start is not None and args.start > args.end:
        parser.error('--start 不能晚于 --end')
    return args


async def acquire_writer(lock, deadline):
    stop = min(time.monotonic() + 180, deadline - RESERVE)
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = stop - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('分销补查等待写锁超时')
            print('其他补查进行中，等待写锁', flush=True)
            await asyncio.sleep(min(15, remaining))


async def record_failure(factory):
    from app.modules.notification.service import notify_roles
    marker = RETRY_DIR / 'pricing-failures'
    if not marker.exists():
        marker.write_text('1')
    elif marker.read_text() == '1':
        async with factory.begin() as session:
            await notify_roles(session, role_codes=['admin'], type_='system_alert',
                               title='聚水潭分销补查连续失败',
                               content='分销补查连续两轮未完成，请检查任务日志、写锁及网页登录状态。')
        marker.write_text('notified')


class ScopeMismatch(RuntimeError):
    """The requested order set was not confirmed. Never ingest this batch."""

    def __init__(self, message, visible=()):
        super().__init__(message)
        self.visible = visible


def partial_ids(stderr, keys):
    match = re.fullmatch(r'CRM_SCOPE_PARTIAL:([0-9]{1,16}(?:,[0-9]{1,16})*)', stderr.strip())
    if match:
        ids = list(map(int, match[1].split(',')))
        if len(set(ids)) == len(ids) and set(ids) < set(keys):
            return set(ids)
    return set()


def export(keys, deadline):
    # Same transient pressure checks as the payment job, bounded by this slot.
    for attempt in range(9):
        if time.monotonic() + RESERVE >= deadline:
            raise TimeoutError('剩余时间不足，保留分销补查批次')
        try:
            check_capacity(browser=True)
            break
        except RuntimeError as exc:
            if (attempt == 8 or time.monotonic() + 15 + RESERVE >= deadline
                    or not any(word in str(exc) for word in ('负载', '可用内存', '交换空间'))):
                raise
            time.sleep(15)
    if (RETRY_DIR / 'login-required').exists():
        raise RuntimeError('等待恢复网页登录')
    for attempt in range(7):
        result = subprocess.run(['runuser','-u',OWNER,'--','env','HOME=/var/lib/crm-jst-browser',
                                 '/usr/bin/node', str(HERE/'export.cjs'), '--pricing', *map(str, keys)],
                                text=True, capture_output=True, timeout=EXPORT_TIMEOUT)
        if not result.returncode or result.stderr.strip() != 'CRM_PROFILE_BUSY':
            break
        if attempt == 6 or time.monotonic() + 5 + RESERVE >= deadline:
            raise RuntimeError('核价浏览器仍被占用，保留批次')
        print('核价浏览器被占用，5 秒后重试启动', flush=True)
        time.sleep(5)
        if time.monotonic() + RESERVE >= deadline or (RETRY_DIR/'login-required').exists():
            raise RuntimeError('核价浏览器重试条件不满足，保留批次')
        check_capacity(browser=True)
    if result.returncode:
        if '登录已失效' in result.stderr or '短信验证' in result.stderr:
            raise PermissionError('登录需要验证')
        if '冷却' in result.stderr:
            raise RuntimeError('导出冷却，下轮继续')
        if result.stderr.strip().startswith('CRM_SCOPE_PARTIAL:'):
            raise ScopeMismatch('网页只返回部分订单', partial_ids(result.stderr, keys))
        for reason in ('未找到：指定订单的结果数', '未找到：对应的可见内部订单号', '内部订单号筛选值不一致'):
            if reason in result.stderr:
                raise ScopeMismatch(reason)
        raise RuntimeError('聚水潭核价导出未通过检查')
    data = json.loads(result.stdout)
    path = Path(data['target']).resolve(strict=True)
    if path.parent != PRIVATE_EXPORTS or path.suffix != '.xlsx' or not path.is_file():
        raise ValueError('核价文件路径不符')
    return path, data['estimates']


def save_groups(path, groups):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(groups))
    os.replace(tmp, path)


def freight_batch(rows, pending, cooldown, now, cutoff, *, catch_up=False, limit=300):
    """Keep uncompleted shipments after the three-day discovery window closes."""
    from datetime import timedelta
    recent = cutoff - timedelta(days=3)
    fresh, retries, backlog = [], [], []
    active = {}
    for io, track, day in rows:
        key = f'{io}:{track}'
        count, due = pending.get(key, [0, cooldown.get(key, 0)])
        # Old workers cooled down even unreturned tracks for 24 h. Keep
        # short in-flight leases, but release inherited, unverified misses.
        if not count and due > now + 1800 and cooldown.get(key) == due:
            due = 0
        active[key] = [count, due]
        if due > now:
            continue
        group = backlog if day < recent else retries if count or due else fresh
        group.append((io, track, day))
    # Rotate older misses by last attempt. Preserve SQL supply priority for ties.
    for group in (backlog, retries):
        group.sort(key=lambda r: active[f'{r[0]}:{r[1]}'][1])
    new = fresh + retries
    if not (new or backlog):
        return active, []
    # One bounded report per run. Keep each query within a single 28-day span.
    anchor = (backlog if backlog and (catch_up or not new) else new)[0][2]
    lower = cutoff - timedelta(days=28) if anchor >= recent else anchor
    upper = lower + timedelta(days=27)
    old = [r for r in backlog if lower <= r[2] <= upper]
    current = [r for r in new if lower <= r[2] <= upper]
    reserved = min(len(old), max(1, limit // 5))
    take = min(len(current), limit - reserved)
    return active, current[:take] + old[:limit-take]


async def refresh_freight(factory, deadline):
    """One bounded lookup independent of SKU price exports and monthly bills."""
    from datetime import date, datetime, UTC, timedelta, timezone
    from sqlalchemy import text
    from app.core.timebase import today_business

    if time.monotonic() + 170 + RESERVE >= deadline or (RETRY_DIR/'login-required').exists():
        return
    cutoff = today_business()
    queue_path = RETRY_DIR/'estimate-queue.json'
    queue = json.loads(queue_path.read_text()) if queue_path.exists() else {}
    pending = queue.get('pending', {})
    # Start with the usual window, never enumerate history on deployment.
    start = min(cutoff - timedelta(days=3), date.fromisoformat(queue.get('next', cutoff.isoformat())))
    state_file = RETRY_DIR/'estimate-attempts.json'
    now = int(time.time())
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    state = {k:v for k,v in state.items() if v > now}
    async with factory() as session:
        candidates = text("""
            SELECT s.io_id,s.q_l_id, DATE(s.io_date AT TIME ZONE 'Asia/Shanghai')
            FROM jst_shipments s
            LEFT JOIN external_records e ON e.system_type='jushuitan' AND e.shop_id='*'
              AND e.object_type='shipment_freight_report' AND e.dedupe_key=s.io_id::text
            WHERE s.status='Confirmed' AND s.o_id>0
              AND (s.io_date >= (CAST(:start AS date)::timestamp AT TIME ZONE 'Asia/Shanghai')
                   OR s.io_id = ANY(CAST(:pending AS bigint[])))
              AND s.io_date < (CAST(:cutoff AS date)::timestamp AT TIME ZONE 'Asia/Shanghai')
              AND s.q_l_id ~ '^[A-Za-z0-9_-]{2,100}$'
              AND NOT EXISTS (SELECT 1 FROM jst_shipments t WHERE t.q_l_id=s.q_l_id
                              AND t.id<>s.id AND t.status='Confirmed')
              AND (e.id IS NULL OR e.payload->>'estimated' IS NULL
                   OR e.payload->>'tracking' IS DISTINCT FROM s.q_l_id
                   OR e.payload->>'order' IS DISTINCT FROM s.o_id::text
                   OR e.payload->>'shop' IS DISTINCT FROM s.shop_id
                   OR (e.payload->>'income' IS NULL AND NOT EXISTS (
                       SELECT 1 FROM jst_orders o WHERE o.order_id=s.o_id
                         AND o.payload->>'freight' IS NOT NULL)))
            ORDER BY (s.order_type LIKE '%供销Plus%') DESC NULLS LAST, s.io_date, s.io_id
        """)
        rows = await session.execute(candidates, dict(start=start, cutoff=cutoff,
            pending=list({int(k.split(':')[0]) for k in pending})))
        hour = datetime.fromtimestamp(now, UTC).astimezone(timezone(timedelta(hours=8))).hour
        active, batch = freight_batch(rows, pending, state, now, cutoff,
                                      catch_up=hour == 6, limit=queue.get('limit', 300))
    queue.update(pending=active, next=cutoff.isoformat())
    save_groups(queue_path, queue)
    expected = {track:io for io,track,_ in batch}
    if not expected:
        return
    check_capacity(browser=True)
    start = min(day for _,_,day in batch)
    end = max(day for _,_,day in batch)
    # A timeout or invalid report must not block the same first 300 every round.
    for io,track,_ in batch:
        active[f'{io}:{track}'][1] = now + 1800
    queue['limit'] = max(1, len(batch)//2)
    save_groups(queue_path, queue)
    saved = await fetch_freight(factory, expected, start, end)
    # Reuse the eligibility query restricted to this batch. A successful
    # request can still leave individual tracks unmatched or incomplete.
    async with factory() as session:
        remaining = {(io,track) for io,track,_ in await session.execute(
            candidates, dict(start=cutoff, cutoff=cutoff, pending=list(expected.values())))}
    for io,track,_ in batch:
        key = f'{io}:{track}'
        if (io,track) not in remaining:
            active.pop(key, None)
            continue
        count = min(4, active[key][0]+1)
        delay = (1800, 3600, 86400, 7*86400)[count-1]
        active[key] = [count, now + delay]
    queue['limit'] = 300
    save_groups(queue_path, queue)
    print('运费查询',len(expected),'匹配',saved,flush=True)


async def fetch_freight(factory, expected, start, end):
    """The same guarded report and transactional verification for all windows."""
    from datetime import datetime, UTC
    from app.modules.order.freight_evidence import store
    if not 1 <= len(expected) <= 300 or not 0 <= (end-start).days < 31:
        raise ValueError('运费查询范围异常')
    check_capacity(browser=True)
    captured = datetime.now(UTC)
    result = await asyncio.to_thread(subprocess.run,
        ['runuser','-u',OWNER,'--','env','HOME=/var/lib/crm-jst-browser',
         '/usr/bin/node','/opt/crm-jst-freight/report.cjs',str(start),str(end),'--estimates'],
        text=True,input=json.dumps(list(expected)),capture_output=True,timeout=170,check=True)
    parts = [json.loads(line) for line in result.stdout.splitlines()]
    records = [row for part in parts[:-1] for row in part['rows']]
    if not parts or parts[-1].get('total') != len(records) or len(records)>len(expected):
        raise ValueError('运费查询返回不完整')
    async with factory.begin() as session:
        saved = await store(session,records,expected,start,end,captured)
    return saved


def api_matches(ship, api, kits):
    """Skip a repeat export only if every API line reconciles with shipped units."""
    from app.modules.order.jst_paid import paid_value
    from app.modules.analytics.distribution_prices import distribution_rates

    if (not api or api.get('status') != 'Sent' or str(api.get('shop_id')) != ship.shop_id
            or api.get('currency') not in (None, 'RMB', 'CNY') or api.get('unsupported_currency')
            or api.get('original_order_id') or api.get('is_merge') or api.get('merged_split')):
        return False
    if str((ship.raw or {}).get('currency') or '').strip().upper() not in ('', 'CNY', 'RMB', '人民币'):
        return False
    actual, expected = Counter(), Counter()
    tagged = any(i.get("combine_sku_id") for i in (ship.raw or {}).get("items") or [])
    for item in (ship.raw or {}).get('items') or []:
        qty = paid_value(item.get('qty'))
        if not qty or not item.get('sku_id'):
            return False
        actual[item.get('combine_sku_id') or None, item['sku_id']] += qty
    total = paid_value(api.get('freight'))
    if not actual or total is None:
        return False
    for item in api.get('items') or []:
        code = item.get('sku')
        qty, price = paid_value(item.get('quantity')), paid_value(item.get('price'))
        if not code or not qty or not price or distribution_rates([item]).get(code) != [price]:
            return False
        total += qty * price
        for part, units in kits.get(code, {code: 1}).items():
            if not units or units <= 0:
                return False
            expected[code if tagged and code in kits else None, part] += qty * units
    return actual == expected and total == paid_value(api.get('amount'))


def split_price_matches(ship, api, kits):
    """A payment shared by siblings is never evidence of a unit price."""
    from app.modules.order.jst_paid import paid_value
    lines, items = (ship.raw or {}).get('items') or [], api.get('items') or []
    if len(lines) != 1 or len(items) != 1 or not api_matches(ship, api, kits):
        return False
    line, item = lines[0], items[0]
    price, qty = paid_value(item.get('price')), paid_value(item.get('quantity'))
    return (item['sku'] not in kits and not line.get('combine_sku_qty')
            and paid_value(line.get('sale_price')) == price
            and paid_value(line.get('sale_amount')) == price * qty)


async def verified_api_ids(session, ids):
    from sqlalchemy import select
    from app.modules.product.model import Sku, SkuBundleComponent as Part
    from app.modules.order.distribution_evidence import direct_supply_line, checked_item, CHECK, lookup
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.shipment.model import JstShipment as Ship

    verified = set()
    for pos in range(0, len(ids), 400):
        rows = list(await session.execute(select(Ship, JstOrder.payload)
            .join(JstOrder, Ship.o_id == JstOrder.order_id)
            .where(Ship.status == 'Confirmed', Ship.o_id.in_(ids[pos:pos+400]),
                   JstOrder.quote_version_id.is_(None))))
        codes = {i.get('sku') for _, p in rows for i in (p or {}).get('items') or []}
        kits = defaultdict(dict)
        for code, part, qty in await session.execute(select(Sku.sku_code, Part.component_code, Part.quantity)
                .join(Part, Part.bundle_sku_id == Sku.id).where(Sku.deleted_at.is_(None),
                    Sku.jst_enabled == 1, Sku.jst_id.is_(None), Sku.jst_bundle_code == Sku.sku_code,
                    Sku.sku_code.in_(codes))):
            kits[code][part] = qty
        counts = Counter(ship.o_id for ship, _ in rows)
        pending = []
        for ship, api in rows:
            if not api or api.get('service_parent_id') or counts[ship.o_id] != 1:
                continue
            direct = direct_supply_line(ship, api)
            if api.get('split_receipt'):
                if not api.get('is_split'):
                    continue
                matched = direct or split_price_matches(ship, api, kits)
            else:
                matched = direct or api_matches(ship, api, kits)
            if matched:
                verified.add(ship.o_id)
            elif len(api.get('items') or []) == 1:
                pending.append((ship, api))
        if pending:
            checks = await lookup(session, [ship.o_id for ship, _ in pending], kind=CHECK)
            for ship, api in pending:
                if checked_item(ship, api, checks.get(ship.o_id, {})):
                    verified.add(ship.o_id)
    return verified


async def refresh(factory, dry, deadline, start=None, end=None):
    from sqlalchemy import text
    from app.modules.order.distribution_evidence import ingest
    from app.core.timebase import today_business
    lower, upper, history = range_bounds(start, end, today=today_business())
    if history:
        print('历史补算区间', start, end, flush=True)
        # 历史补算使用独立重试队列，避免裁剪每日任务的续查组或改写其冷却状态。
        cursor = None
        state = {}
        retry_path = RETRY_DIR / f'pricing-history-{start.isoformat()}-{end.isoformat()}-retry.json'
    else:
        # Cool down only batches that reached the end of verification.
        cursor = RETRY_DIR/'pricing-position.json'
        state = json.loads(cursor.read_text()) if cursor.exists() else {}
        retry_path = RETRY_DIR / 'pricing-retry.json'
    now = int(time.time())
    state = {key:until for key,until in state.items() if until>now}
    async with factory() as session:
        rows = list(await session.execute(text("""
            SELECT s.o_id, max(s.io_date) >= now() - interval '72 hours' AS recent,
                   bool_or(o.q_is_split = 'true') AS split_child,
                   bool_or(o.order_id IS NOT NULL) AS has_snapshot
            FROM jst_shipments s
            LEFT JOIN jst_orders o ON o.order_id=s.o_id
            WHERE s.status='Confirmed' AND s.io_date IS NOT NULL AND s.o_id>0
              AND s.order_type LIKE '%供销Plus%' AND s.order_type NOT SIMILAR TO '%(补发|换货|退货)%'
              AND o.q_original_order_id IS NULL
              AND coalesce(o.q_status,'') NOT IN ('Cancelled','SentCancelled','Delete','Merged')
              AND EXISTS (SELECT 1 FROM jst_shipment_items i WHERE i.shipment_id=s.id
                          AND coalesce(i.name,'') NOT LIKE '【日发快递费】%'
                          AND coalesce(i.name,'') NOT LIKE '（日发快递费）%'
                          AND NOT EXISTS (SELECT 1 FROM skus k WHERE k.sku_code=i.sku_id
                              AND k.deleted_at IS NULL AND (k.name LIKE '【日发快递费】%'
                                  OR k.name LIKE '（日发快递费）%')))
              AND NOT EXISTS (SELECT 1 FROM external_records e WHERE e.system_type='jushuitan'
                  AND e.shop_id='*' AND e.object_type='supply_price_export' AND e.dedupe_key=s.o_id::text)
              AND (o.order_id IS NOT NULL OR EXISTS (SELECT 1 FROM external_records p
                  WHERE p.system_type='jushuitan' AND p.object_type='supply_order_paid_export'
                  AND p.shop_id='*' AND p.dedupe_key=s.o_id::text AND p.currency='CNY'))
            GROUP BY s.o_id HAVING count(*)=1
              AND max(s.io_date) >= :start
              AND max(s.io_date) < :end
            ORDER BY max(s.io_date) DESC, s.o_id DESC
        """), {'start': lower, 'end': upper}))
        # 供销原单同步已通过聚水潭接口取数。完整核验后从新任务及重试队列同时排除。
        candidates = [row[0] for row in rows if row[3] and str(row[0]) not in state]
        verified = await verified_api_ids(session, candidates) if candidates else set()
        rows = [row for row in rows if row[0] not in verified]
        print('原单接口已核实单价', len(verified), flush=True)
    recent, backlog = [], []
    split_children = set()
    for oid, is_recent, is_split, _ in rows:
        if is_split:
            split_children.add(oid)
        if str(oid) not in state:
            (recent if is_recent else backlog).append(oid)
    # Resume only IDs still allowed by this query and cooldown.
    previous = json.loads(retry_path.read_text()) if retry_path.exists() else []
    eligible = set(recent + backlog)
    retries = []
    for group in previous:
        live = []
        for oid in group:
            if type(oid) is int and oid in eligible:
                eligible.remove(oid)
                live.append(oid)
        retries.extend(live[i:i+BATCH] for i in range(0, len(live), BATCH))
    if not dry and previous != retries:
        save_groups(retry_path, retries)
    print('待导出', len(rows), '冷却中', len(rows)-len(recent)-len(backlog),
          '近72小时可查', len(recent), '其余可查', len(backlog), '续查组', len(retries), flush=True)
    recent = [k for k in recent if k in eligible]
    backlog = [k for k in backlog if k in eligible]
    # Reserve the second slot for older orders so a shortened run can still reach them.
    ready = recent[:BATCH] + backlog[:BATCH] + recent[BATCH:] + backlog[BATCH:]
    limit = min(len(ready), BATCH * (1 if dry else MAX_BATCHES))
    fresh = [ready[pos:pos+BATCH] for pos in range(0, limit, BATCH)]
    resuming = bool(retries)
    pending = deque(fresh[:2] + retries[:2] + fresh[2:] + retries[2:])
    completed = 0
    for pos in range(1 if dry else MAX_BATCHES):
        if not pending:
            break
        if time.monotonic() + RESERVE >= deadline:
            if not pos:
                raise TimeoutError('距离下一轮核对时间不足')
            print('剩余时间不足，未开始的批次留到下轮', flush=True)
            break
        keys = pending.popleft()
        if keys in retries:
            retries.remove(keys)
        try:
            path, estimates = await asyncio.to_thread(export, keys, deadline)
        except ScopeMismatch as exc:
            if dry:
                raise
            print('核价范围未通过', len(keys), str(exc), flush=True)
            if len(keys) > 1:
                # A split child can have a different visible scope in JST.
                # Isolate it from regular orders, still requiring exact proof for both.
                first = [k for k in keys if k not in split_children]
                second = [k for k in keys if k in split_children]
                if exc.visible:
                    first = [k for k in keys if k in exc.visible]
                    second = [k for k in keys if k not in exc.visible]
                if not first or not second:
                    middle = len(keys) // 2
                    first, second = keys[:middle], keys[middle:]
                retries.extend([first, second])
                if exc.visible:
                    pending.appendleft(first)
                    pending.append(second)
                elif resuming:
                    pending.extend([first, second])
                else:
                    pending.insert(min(1, len(pending)), first)
                    pending.insert(min(2, len(pending)), second)
            else:
                # Rotate unavailable singletons without trying them twice this run.
                retries.append(keys)
            save_groups(retry_path, retries)
            continue
        except PermissionError:
            if not dry:
                await pause_for_login(RETRY_DIR, factory)
            raise
        try:
            async with factory() as session:
                if dry:
                    await session.execute(text('SET TRANSACTION READ ONLY'))
                saved = await ingest(session,path,keys,estimates,dry=dry)
                if dry:
                    await session.rollback()
                else:
                    await session.commit()
                    # Only completed, committed checks should enter the daily cooldown.
                    if cursor is not None:
                        state.update({str(k): int(time.time()) + 86400 for k in keys})
                        tmp = cursor.with_suffix('.tmp')
                        tmp.write_text(json.dumps(state))
                        os.replace(tmp, cursor)
                    if retry_path.exists():
                        save_groups(retry_path, retries)
            print('只读核验' if dry else '已保存',len(saved),'本批',len(keys),'利润明细',len(estimates),flush=True)
            if not saved and dry:
                raise ValueError('没有通过核验的订单')
            if not saved:
                print('本批无通过核验的订单，继续检查其他批次', flush=True)
        finally:
            path.unlink(missing_ok=True)
        completed += int(bool(saved))
        if not dry and pending and pos + 1 < MAX_BATCHES:
            await asyncio.sleep(5)
    if (limit or resuming) and not completed:
        raise ScopeMismatch('本轮核价未取得可核验的订单，保留下轮重试')


def freight_window(timestamp):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(timestamp, ZoneInfo("Asia/Shanghai")).hour in (0, 1, 3, 4, 5, 6)


async def main(start=None, end=None):
    from app.core.database import SessionLocal, engine
    from app.main import app  # register ORM models
    from app.core.timebase import today_business
    range_bounds(start, end, today=today_business())
    history = start is not None or end is not None
    dry = Path('/proc/self/cgroup').read_text().strip().endswith('/crm-jst-pricing-probe.service')
    deadline = time.monotonic() + min(675, 1800 - time.time() % 1800 - 30)
    try:
        # A timer reload can trigger a late start outside the export window.
        # Do not touch the queue or failure streak when no batch can fit.
        if time.monotonic() + RESERVE >= deadline:
            print('本轮启动过晚，保留队列至下次定时补查', flush=True)
            return
        with (RETRY_DIR/'writer.lock').open('a') as lock:
            await acquire_writer(lock, deadline)
            if not history and not dry and freight_window(time.time()):
                try:
                    await refresh_freight(SessionLocal, deadline)
                except Exception as exc:
                    print('运费查询失败，下轮重试',type(exc).__name__,flush=True)
            await refresh(SessionLocal, dry, deadline, start, end)
        if not dry and not history:
            (RETRY_DIR / 'pricing-failures').unlink(missing_ok=True)
    except Exception:
        # 历史补算失败不写入每日任务的连续失败标记，避免误告警或影响定时轮次。
        if not dry and not history:
            await record_failure(SessionLocal)
        raise
    finally:
        await engine.dispose()


if __name__=='__main__':
    args = parse_args()
    load_crm_environment()
    asyncio.run(main(args.start, args.end))
