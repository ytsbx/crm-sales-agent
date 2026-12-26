"""One bounded pass over independent order-profit evidence. No business writes."""
import argparse
import asyncio
from collections import Counter, defaultdict, deque
from datetime import UTC, date, datetime
import fcntl
import json
import os
import tempfile
from pathlib import Path
import time
from zoneinfo import ZoneInfo

import profit_compare as pc
from supply_profit import complete_batch
from resource_guard import HighLoad, check_capacity


class SessionPaused(RuntimeError):
    pass


class AuditCounts(Counter):
    def __init__(self, directory):
        super().__init__()
        self.directory = directory
        self.path = None

    def record(self, ids, label):
        if self.path is None:
            fd, name = tempfile.mkstemp(prefix='profit-failures-', suffix='.jsonl', dir=self.directory)
            os.close(fd)
            self.path = Path(name)
        with self.path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(dict(ids=list(map(int, ids)), reason=label), ensure_ascii=False) + '\n')


def failed(counts, ids, label, detail=None):
    counts[label] += len(ids)
    if isinstance(counts, AuditCounts):
        counts.record(ids, detail or label)


def quiet_window(now):
    # Leave the shared profile free for paid, pricing, profit and price timers.
    return now.minute in (0, 1, 28, 29, 30, 31, 46, 47, 48, 49, 58, 59) or (
        now.hour in (5, 8) and 8 <= now.minute <= 14)


async def isolated_scope(session, ids, skipped, **kwargs):
    # 只隔离本地数据校验错误。连接、权限及资源错误必须向上抛出。
    local = {}
    try:
        targets = await pc.scope(session, ids, skipped=local, **kwargs)
    except ValueError:
        mid = len(ids) // 2
        if not mid:
            skipped[str(ids[0])] = '快照校验失败'
            return {}
        left = await isolated_scope(session, ids[:mid], skipped, **kwargs)
        right = await isolated_scope(session, ids[mid:], skipped, **kwargs)
        return {**left, **right}
    skipped.update(local)
    return targets


def reason(skipped, key):
    value = skipped.get(key)
    if value in ('仅支持人民币', '快照校验失败', '缺少可核实的原单', '缺有效运单', '缺有效支付日期',
                 '日发快递费单', '出库日期缺失或当日未结束', '售后单需核对原单及售后凭证',
                 '拆合单缺独立收款或唯一出库凭证', '合单或先合后拆，需核对原始订单和收款归属'):
        return value
    return '身份或范围已变化'


def prioritize(group, last_seen):
    # Rebuilding the queue must not repeatedly select the same refreshed orders.
    group.sort(key=lambda oid: (oid in last_seen, last_seen.get(oid), oid))


async def plan(factory, start, end):
    from sqlalchemy import text, select, func
    from app.modules.integration.model import ExternalRecord as E
    last_seen = {}
    async with factory() as session:
        await session.execute(text('SET TRANSACTION READ ONLY'))
        channels, ambiguous = await pc.expected_orders(session, start, end)
        ids = sorted(int(k) for k in channels if k not in ambiguous)
        months = defaultdict(list)
        excluded = Counter()
        excluded['多批出库或共用运单'] = len(ambiguous)
        for offset in range(0, len(ids), 500):
            check_capacity()
            skipped = {}
            batch = ids[offset:offset+500]
            targets = await isolated_scope(session, batch, skipped)
            excluded.update(reason(skipped, str(i)) for i in batch if str(i) not in targets)
            saved, _, _ = await pc.reports(session, targets, None)
            stale = [key for key in targets if key not in saved]
            if stale:
                previous = await session.execute(select(E.external_id, func.max(E.last_seen_at))
                    .where(E.system_type == 'jushuitan', E.currency == 'CNY',
                           E.object_type == pc.KIND, E.external_id.in_(stale))
                    .group_by(E.external_id))
                last_seen.update((int(key), seen) for key, seen in previous if seen is not None)
            for key, (_, channel, _, day) in targets.items():
                if key in saved:
                    excluded['已有有效凭证'] += 1
                elif channels.get(key) != channel:
                    excluded['渠道已变化'] += 1
                else:
                    months[channel, day.strftime('%Y-%m')].append(int(key))
    print('计划筛除', dict(excluded), flush=True)
    queue = deque()
    for group in months.values():
        prioritize(group, last_seen)
    for offset in range(0, max(map(len, months.values()), default=0), 25):
        for (channel, _), group in sorted(months.items(), reverse=True):
            if offset < len(group):
                queue.append((channel, group[offset:offset+25]))
    return queue


async def pending(factory, channel, ids, reasons, **kwargs):
    from sqlalchemy import text
    skipped = {}
    async with factory() as session:
        await session.execute(text('SET TRANSACTION READ ONLY'))
        scoped = await isolated_scope(session, ids, skipped, **kwargs)
        current = await isolated_scope(session, ids, skipped) if kwargs else scoped
        selected = {k: item for k, item in scoped.items()
                    if item[1] == channel and k in current and current[k][1:] == item[1:]}
        saved, _, _ = await pc.reports(session, selected, None)
        reasons.update(reason(skipped, str(i)) for i in ids if str(i) not in selected)
        reasons['已有有效凭证'] += len(saved)
        return {k: item for k, item in selected.items() if k not in saved}


async def prepare(factory, channel, ids, reasons=None):
    check_capacity()
    counts = Counter()
    before = await pending(factory, channel, ids, counts)
    if before:
        from app.modules.order.jst_order_store import read_page
        remaining = list(map(int, before))
        async def read_originals(params):
            try:
                return await read_page(params)
            except ValueError as exc:
                # 桥接进程失败或 JSON 损坏不属于单据冲突，禁止放大成逐单请求。
                raise RuntimeError('原单接口暂不可用') from exc

        originals = await pc.query_originals(remaining, read_originals)
        current = await pending(factory, channel, remaining, counts, originals=originals)
        selected = {k: item for k, item in current.items() if before[k][1:] == item[1:]
                    and before[k][0].raw_digest == item[0].raw_digest}
        counts['快照已变化'] += len(current) - len(selected)
    else:
        selected = {}
    if reasons is not None:
        reasons.update(+counts)
    return selected


async def read(browser, batch):
    check_capacity(browser=True)
    browser.stdin.write((json.dumps(batch) + '\n').encode())
    await browser.stdin.drain()
    line = await asyncio.wait_for(browser.stdout.readline(), 125)
    if not line:
        if await asyncio.wait_for(browser.wait(), 8) == 77:
            raise SessionPaused('聚胜算拒绝或限流')
        raise RuntimeError('聚胜算读取未完成')
    return json.loads(line)


async def close(browser):
    browser.stdin.close()
    try:
        await asyncio.wait_for(browser.wait(), 12)
    except asyncio.TimeoutError:
        if browser.returncode is None:
            browser.terminate()
        try:
            await asyncio.wait_for(browser.wait(), 8)
        except asyncio.TimeoutError:
            if browser.returncode is None:
                browser.kill()
            await asyncio.wait_for(browser.wait(), 5)


def retry_groups(keys, rows):
    """Use returned IDs only as a hint for two new queries, never as evidence."""
    keys = list(keys)
    if len(keys) < 2:
        return []
    if isinstance(rows, list) and 0 < len(rows) < len(keys):
        returned = {r['oid'] for r in rows if isinstance(r, dict) and isinstance(r.get('oid'), str)}
        if len(returned) == len(rows) and returned < set(keys):
            return [[k for k in keys if k in returned], [k for k in keys if k not in returned]]
    mid = len(keys) // 2
    return [keys[:mid], keys[mid:]]


def partition(channel, targets, rows, reasons=None):
    if reasons is None:
        reasons = Counter()
    # Reject an entire incomplete response, including apparent matches.
    if not complete_batch(rows, targets):
        groups = retry_groups(targets, rows)
        if not groups:
            failed(reasons, list(map(int, targets)), '网页未唯一匹配')
        return [], [(channel, list(map(int, group))) for group in groups]
    valid = []
    for row in rows:
        try:
            pc.live_report(row, targets[row['oid']], False)
        except (TypeError, ValueError, AttributeError) as exc:
            detail = str(exc) if str(exc) in (
                '红冲单需与原记录合并核实', '实发数量不一致', '出库与报表订单类型不一致',
                '缺出库商品明细', '缺有效实发数量', 'unexpected fields',
                'invalid identity', 'invalid amount', 'incomplete report') else None
            failed(reasons, [row['oid']], '报表校验失败', detail)
            continue
        valid.append(row)
    return valid, []


async def archive(factory, save, channel, targets, rows, captured, reasons):
    # 仅对已完整匹配并通过单行核验的凭证二分。每次新事务都重查数据库身份和采集时间。
    from sqlalchemy import text
    try:
        async with factory.begin() as session:
            await session.execute(text("SET LOCAL lock_timeout='1s'"))
            await session.execute(text("SET LOCAL statement_timeout='15s'"))
            subset = {r['oid']: targets[r['oid']] for r in rows}
            written = await save(session, channel, subset, rows, captured)
    except ValueError:
        mid = len(rows) // 2
        if not mid:
            failed(reasons, [rows[0]['oid']], '写入复核冲突')
            return 0
        left = await archive(factory, save, channel, targets, rows[:mid], captured, reasons)
        return left + await archive(factory, save, channel, targets, rows[mid:], captured, reasons)
    if len(written) < len(rows):
        failed(reasons, sorted(set(subset) - set(written)), '写入未生效')
    return len(written)


def profile_busy(path):
    # 预检避免其他任务长时间持锁时重复请求原单。实际启动前仍重新获取独占锁。
    with open(path) as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


async def run(start, end, limit, *, signal_progress=False):
    from app.main import app
    from app.core.database import SessionLocal as factory
    from profit_archive import save_evidence
    from run import OWNER, RETRY_DIR
    from app.core.timebase import today_business
    if start > end or end >= today_business() or limit <= 0:
        raise ValueError('范围无效')
    until = time.monotonic() + 12 * 3600
    while True:
        try:
            queue = await plan(factory, start, end)
            break
        except HighLoad:
            if time.monotonic() + 30 >= until:
                raise
            print('计划阶段负载高，30 秒后重查', flush=True)
            await asyncio.sleep(30)
    print('本次候选', dict(Counter(c for c, ids in queue for _ in ids)), flush=True)
    attempts = errors = 0
    reasons, saved = AuditCounts(RETRY_DIR), Counter()
    failures = Counter()
    exhausted = []

    def paused():
        return time.monotonic() >= until or quiet_window(datetime.now(ZoneInfo('Asia/Shanghai')))

    while queue and attempts < limit and time.monotonic() < until:
        if (RETRY_DIR/'login-required').exists():
            raise RuntimeError('等待登录')
        if paused() or profile_busy(RETRY_DIR / 'writer.lock'):
            await asyncio.sleep(15)
            continue
        # 缓存重查和原单接口在锁外完成。限制预取，避免长时间占用公共浏览器。
        ready = deque()
        completed = []
        failed_batch = None
        cooling = False
        stage = "原单复核"
        try:
            # 前一轮发生故障后先单批恢复，防止后一批接口故障反复阻塞已准备好的单据。
            for _ in range(min(1 if errors else 4, limit - attempts)):
                if not queue or paused():
                    break
                channel, ids = queue[0]
                counts = Counter()
                try:
                    targets = await prepare(factory, channel, ids, counts)
                except HighLoad:
                    raise
                except ValueError:
                    queue.popleft()
                    mid = len(ids) // 2
                    if mid:
                        queue.extend([(channel, ids[:mid]), (channel, ids[mid:])])
                    else:
                        failed(reasons, ids, '原单接口校验失败')
                    continue
                except (RuntimeError, OSError, asyncio.TimeoutError):
                    failed_batch = queue.popleft()
                    raise
                # 组批完整后才能移出原任务。异常时不接收部分结果或重复计入筛除数。
                groups = list(pc.lookup_batches(targets, {}))
                keys = [item['oid'] for group in groups for item in group['orders']]
                if (len(keys) != len(targets) or set(keys) != set(targets)
                        or len(keys) + sum(counts.values()) != len(ids)):
                    failed_batch = queue.popleft()
                    raise RuntimeError('批次组装不完整')
                for batch in groups:
                    for item in batch['orders']:
                        item['offline'] = channel != '供销'
                    subset = {item['oid']: targets[item['oid']] for item in batch['orders']}
                    ready.append((channel, subset, batch))
                queue.popleft()
                reasons.update(counts)
            if not ready:
                continue
            stage = '浏览器启动'
            with open(RETRY_DIR/'writer.lock') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    # 只有实际抢锁失败属于正常竞争。接口和浏览器的 I/O 故障必须计入重试。
                    await asyncio.sleep(15)
                    continue
                browser = None
                try:
                    while ready and attempts < limit and not paused():
                        if (RETRY_DIR/'login-required').exists():
                            raise RuntimeError('等待登录')
                        if browser is None:
                            check_capacity(browser=True)
                            browser = await asyncio.create_subprocess_exec(
                                '/usr/sbin/runuser', '-u', OWNER, '--', 'env', 'HOME=/var/lib/crm-jst-browser',
                                '/usr/bin/node', str(Path(__file__).with_name('profit_fetch.cjs')),
                                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=262144)
                        channel, targets, batch = ready[0]
                        captured = datetime.now(UTC)
                        attempts += 1
                        try:
                            stage = '聚胜算读取'
                            rows = await read(browser, batch)
                        except HighLoad:
                            attempts -= 1
                            raise
                        except (RuntimeError, OSError, asyncio.TimeoutError, ValueError):
                            ready.popleft()
                            failed_batch = channel, list(map(int, targets))
                            raise
                        completed.append((channel, targets, captured, rows))
                        ready.popleft()
                        errors = 0
                finally:
                    if browser is not None:
                        await close(browser)
        except HighLoad:
            cooling = True
            print('负载高，释放浏览器后等待 30 秒，保留未读批次', stage, flush=True)
        except (RuntimeError, OSError, asyncio.TimeoutError, ValueError) as exc:
            errors += 1
            if isinstance(exc, SessionPaused):
                stage = '拒绝或限流'
                if failed_batch:
                    reasons.record(failed_batch[1], stage)
                raise
            print('本批暂停', stage, type(exc).__name__, errors, flush=True)
            if failed_batch:
                reasons.record(failed_batch[1], stage + '重试 ' + type(exc).__name__)
        finally:
            # 无论后续页面是否失败，已完整返回的页面在锁释放后独立归档。
            for channel, targets, _ in ready:
                queue.append((channel, list(map(int, targets))))
            for channel, targets, captured, rows in completed:
                valid, retry = partition(channel, targets, rows, reasons)
                # 仅优先处理严格缩小的子批，漏单组先查。网络错误仍排队尾。
                enqueue = queue.extendleft if rows else queue.extend
                enqueue(retry)
                if valid:
                    saved[channel] += await archive(factory, save_evidence, channel, targets,
                                                    valid, captured, reasons)
            if failed_batch:
                # 故障批次排到未读批次之后。其他批次成功也不能清除该批的重试上限。
                channel, ids = failed_batch
                key = channel, tuple(sorted(ids))
                failures[key] += 1
                if failures[key] >= 3:
                    exhausted.append(failed_batch)
                else:
                    queue.append(failed_batch)
            if completed:
                print('已查询批次', attempts, '累计保存', dict(saved), '待查批次', len(queue) + len(exhausted),
                      '原因', dict(reasons), flush=True)
        if errors >= 3:
            print('连续失败，停止本轮', flush=True)
            break
        if queue and attempts < limit:
            await asyncio.sleep(30 if errors or cooling else 2)
    if exhausted:
        print('达到重试上限，保留至下轮', sum(len(ids) for _, ids in exhausted), flush=True)
    queue.extend(exhausted)
    remaining = sum(len(ids) for _, ids in queue)
    unresolved = sum(reasons.values()) - reasons['已有有效凭证']
    partial = bool(remaining or unresolved or errors >= 3)
    print('本轮未完成' if partial else '候选处理完成', dict(saved), '剩余批次', len(queue),
          '剩余单数', remaining, '待核', unresolved, '原因', dict(reasons), flush=True)
    if signal_progress and remaining and sum(saved.values()) and not (errors or exhausted or unresolved or cooling):
        # Bounded round with verified progress. Never report the month as done.
        raise SystemExit(3)
    return not partial


if __name__ == '__main__':
    from run import load_crm_environment
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('start', type=date.fromisoformat)
    parser.add_argument('end', type=date.fromisoformat)
    parser.add_argument('--limit', type=int, required=True)
    args = parser.parse_args()
    load_crm_environment()
    try:
        if not asyncio.run(run(**vars(args), signal_progress=True)):
            raise SystemExit(2)
    except Exception as exc:
        import traceback
        print('补查停止', type(exc).__name__, [(Path(x.filename).name, x.lineno)
              for x in traceback.extract_tb(exc.__traceback__) if x.filename.endswith('py')][:8], flush=True)
        raise SystemExit(1)
