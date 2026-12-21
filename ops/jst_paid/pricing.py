"""Bounded supply price recovery. No ERP mutations, no payment or stock writes."""
import asyncio
from collections import deque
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
    result = subprocess.run(['runuser','-u',OWNER,'--','env','HOME=/var/lib/crm-jst-browser',
                             '/usr/bin/node', str(HERE/'export.cjs'), '--pricing', *map(str, keys)],
                            text=True, capture_output=True, timeout=EXPORT_TIMEOUT)
    if result.returncode:
        if '登录已失效' in result.stderr or '短信验证' in result.stderr:
            raise PermissionError('登录需要验证')
        if '冷却' in result.stderr:
            raise RuntimeError('导出冷却，下轮继续')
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


async def refresh(factory, dry, deadline):
    from sqlalchemy import text
    from app.modules.order.distribution_evidence import ingest
    # Cool down only batches that reached the end of verification.
    cursor = RETRY_DIR/'pricing-position.json'
    state = json.loads(cursor.read_text()) if cursor.exists() else {}
    now = int(time.time())
    state = {key:until for key,until in state.items() if until>now}
    async with factory() as session:
        rows = list(await session.execute(text("""
            SELECT s.o_id, max(s.io_date) >= now() - interval '72 hours' AS recent,
                   bool_or(o.q_is_split = 'true') AS split_child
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
              AND max(s.io_date) >= TIMESTAMPTZ '2026-11-01 00:00:00+08'
              AND max(s.io_date) < (((now() AT TIME ZONE 'Asia/Shanghai')::date)::timestamp
                                    AT TIME ZONE 'Asia/Shanghai')
            ORDER BY max(s.io_date) DESC, s.o_id DESC
        """)))
    recent, backlog = [], []
    split_children = set()
    for oid, is_recent, is_split in rows:
        if is_split:
            split_children.add(oid)
        if str(oid) not in state:
            (recent if is_recent else backlog).append(oid)
    # Resume only IDs still allowed by today's query and cooldown.
    retry_path = RETRY_DIR / 'pricing-retry.json'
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
                if not first or not second:
                    middle = len(keys) // 2
                    first, second = keys[:middle], keys[middle:]
                retries.extend([first, second])
                if resuming:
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


async def main():
    from app.core.database import SessionLocal, engine
    from app.main import app  # register ORM models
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
            if not dry and freight_window(time.time()):
                try:
                    await refresh_freight(SessionLocal, deadline)
                except Exception as exc:
                    print('运费查询失败，下轮重试',type(exc).__name__,flush=True)
            await refresh(SessionLocal, dry, deadline)
        if not dry:
            (RETRY_DIR / 'pricing-failures').unlink(missing_ok=True)
    except Exception:
        if not dry:
            await record_failure(SessionLocal)
        raise
    finally:
        await engine.dispose()


if __name__=='__main__':
    load_crm_environment()
    asyncio.run(main())
