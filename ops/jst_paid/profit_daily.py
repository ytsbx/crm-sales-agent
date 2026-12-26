"""每日受限补查。保留未完成单号，独立核实样品运费和免费补发。"""
import asyncio
from collections import deque
from datetime import datetime, UTC, date, timedelta
import fcntl
from pathlib import Path
import time

import profit_backfill as pb
import profit_compare as pc
import supply_profit as sp
from profit_archive import save_evidence
from profit_links import recover
from run import RETRY_DIR, OWNER, load_crm_environment, RetryQueue
from resource_guard import HighLoad, check_capacity


async def sample_targets(factory, ids=None):
    from sqlalchemy import text
    async with factory() as session:
        if ids is None:
            ids = list(await session.scalars(text("""
                SELECT o.order_id FROM jst_orders o
                WHERE o.payload->'verification_lines'->0->>'sku'='GSYP'
                  AND o.payload->'verification_lines'->0->>'type'='no_deliver'
                  AND o.payload->>'status'='Sent'
                  AND NOT EXISTS (SELECT 1 FROM external_records e
                      WHERE e.system_type='jushuitan' AND e.object_type IN ('shipment_profit_review','zero_sample_profit_review')
                        AND e.external_id=o.order_id::text AND e.shop_id=o.payload->>'shop_id'
                        AND e.last_seen_at>=o.synced_at AND (e.payload->>'freightOnly'='true'
                          OR e.payload->>'paidSample'='true'
                          OR (e.object_type='zero_sample_profit_review' AND e.payload->>'zeroSample'='true'))
                        AND NOT EXISTS (SELECT 1 FROM external_records a WHERE a.system_type='jushuitan'
                          AND a.object_type='order_after_sale' AND a.order_key=e.external_id AND a.last_seen_at>e.last_seen_at)
                        AND NOT EXISTS (SELECT 1 FROM jst_shipments s WHERE s.o_id=o.order_id
                            AND s.updated_at>e.last_seen_at))
                ORDER BY o.ordered_at DESC LIMIT 100""")))
        if not ids:
            return {}
        targets = await pc.scope(session, ids, skipped={})
        return {k:t for k,t in targets.items() if t[1]=='线下' and (
            getattr(t[0],'_sample_freight',None) or getattr(t[0],'_zero_sample',False)
            or getattr(t[0],'_paid_sample',None))}


async def untracked_targets(factory):
    from sqlalchemy import text
    async with factory() as session:
        ids = list(await session.scalars(text("""
            SELECT DISTINCT s.o_id FROM jst_shipments s
            WHERE s.status='Confirmed' AND s.io_date IS NOT NULL AND s.o_id>0
              AND s.raw->>'logistics_company'='无需物流' AND COALESCE(s.q_l_id,'')=''
              AND s.io_date < date_trunc('day', now(), 'Asia/Shanghai')
              AND s.io_date >= TIMESTAMPTZ '2026-11-01 00:00:00+08'
        """)))
        if not ids:
            return {}
        targets = await pc.scope(session, ids, skipped={})
        saved,_,_ = await pc.reports(session, targets, None)
        return {k:v for k,v in targets.items() if k not in saved and getattr(v[0], '_by_oid', False)}


def split(batch, rows=None):
    orders = {item['oid']:item for item in batch['orders']}
    return [dict(batch, orders=[orders[k] for k in keys]) for keys in pb.retry_groups(orders, rows)]


async def store(factory, items, sample, batch, rows, captured):
    keys = [o['oid'] for o in batch['orders']]
    if not sp.complete_batch(rows, keys):
        raise ValueError('返回单号不完整')
    if sample:
        subset = {k:items[k] for k in keys}
        if batch.get('byOid'):
            ship, channel, _, day = subset[keys[0]]
            if (len(keys)!=1 or not getattr(ship,'_by_oid',False)
                    or batch['start']!=str(day) or batch['end']!=str(day)):
                raise ValueError('无需物流查询范围不符')
            async with factory.begin() as session:
                return set(await save_evidence(session,channel,subset,rows,captured))
        for row in rows:
            verified = pc.live_report(row,subset[row['oid']],False)
            if not (verified.get('freightOnly') or verified.get('zeroSample') or verified.get('paidSample')):
                raise ValueError('寄样单校验失败')
        async with factory.begin() as session:
            return set(await save_evidence(session,'线下',subset,rows,captured))
    async with factory.begin() as session:
        expected = {k:items[k] for k in keys}
        written=set()
        await sp.save(session,expected,rows,captured,written=written)
        return written


def retry_window(batch, targets):
    if batch.get("byOid"):
        return batch
    # 付款日与当天出库日可能跨日，仍须唯一运单和内部单号。
    start,end=date.fromisoformat(batch['start']),date.fromisoformat(batch['end'])
    if len(batch["orders"])==1:
        key=batch["orders"][0]["oid"]
        if len(targets[key])==4:
            start=end=targets[key][3]
    if start==end:
        return dict(batch,start=str(start-timedelta(days=1)),end=str(end+timedelta(days=2)))
    return batch


async def process(factory, supply, samples, *, seconds=4200, checkpoint=None, archive=None, internal_ids=False, special=False, deferred=None):
    queue = deque()
    if internal_ids:
        if not archive or supply:
            raise ValueError('内部编号核查仅用于独立报表')
        batches = (dict(start=str(t[3]),end=str(t[3]),byOid=True,orders=[dict(oid=k,offline=t[1]!="供销")])
                   for k,t in samples.items())
    else:
        batches = pc.lookup_batches(samples, {})
    for batch in batches:
        for row in batch['orders']:
            row.setdefault('offline', True)
        queue.append((True,batch,0))
    queue.extend((False,b,0) for b in sp.batches(supply))
    stats = pb.AuditCounts(RETRY_DIR)
    limit = time.monotonic()+seconds
    saved = total = 0
    remaining = set(samples) | set(supply)
    if len(remaining)!=len(samples)+len(supply):
        raise ValueError('渠道冲突')
    by_oid = sum(bool(getattr(t[0], '_by_oid', False)) for t in samples.values())
    print('候选',len(remaining),'供销',len(supply),'线下及定制' if archive else '样品',len(samples)-by_oid,'无需物流',by_oid,flush=True)
    errors = 0
    cooling = False
    while queue and time.monotonic()+150 < limit and errors<3:
        if cooling:
            print('主机负载高，已释放浏览器，30 秒后复查', flush=True)
            await asyncio.sleep(30)
            cooling = False
            continue
        if (RETRY_DIR/'login-required').exists():
            raise pb.SessionPaused('等待登录')
        with (RETRY_DIR/'writer.lock').open('a') as lock:
            try:
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                await asyncio.sleep(5)
                continue
            try:
                check_capacity(browser=True)
            except HighLoad:
                cooling = True
                continue
            browser = await asyncio.create_subprocess_exec(
                '/usr/sbin/runuser','-u',OWNER,'--','env','HOME=/var/lib/crm-jst-browser',
                '/usr/bin/node',str(Path(__file__).with_name('profit_fetch.cjs')),
                stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,limit=262144)
            try:
                for _ in range(4):
                    if not queue or time.monotonic()+150>=limit:
                        break
                    sample,batch,retry=queue.popleft()
                    keys=[o['oid'] for o in batch['orders']]
                    if checkpoint and not sample:
                        checkpoint.rotate("confirmed", list(map(int,keys)))
                    total+=1
                    captured=datetime.now(UTC)
                    try:
                        rows=await pb.read(browser,batch)
                    except HighLoad:
                        queue.appendleft((sample,batch,retry))
                        total -= 1
                        cooling = True
                        break
                    except pb.SessionPaused:
                        raise
                    except (RuntimeError, OSError, asyncio.TimeoutError, ValueError):
                        errors+=1
                        if retry<2:
                            queue.append((sample,retry_window(batch,samples if sample else supply),retry+1))
                        else:
                            stats.record(keys,'聚胜算查询失败')
                        break
                    errors=0
                    try:
                        written=await (archive or store)(factory,samples if sample else supply,sample,batch,rows,captured)
                    except ValueError as exc:
                        if archive and not rows and len(keys)>1:
                            if not retry:
                                queue.append((sample,batch,1))
                            else:
                                stats.record(keys,'聚胜算整批未返回，保留下次核查')
                            continue
                        parts=split(batch, rows)
                        if parts:
                            # 子批严格缩小，先复查漏单，避免在时限前排不到。
                            enqueue = queue.extendleft if rows else queue.extend
                            enqueue((sample,p,0) for p in parts)
                        elif retry<1:
                            queue.append((sample,retry_window(batch,samples if sample else supply),retry+1))
                        else:
                            reason = '单独复查仍不匹配'
                            if archive:
                                if not rows:
                                    reason = '聚胜算未返回'
                                elif str(exc) in {'线上单号或内部单号不符','报表金额不平','实发数量不一致',
                                        '凭证变化','出库变化','红冲单需与原记录合并核实','未完整命中',
                                        '出库与报表订单类型不一致','缺有效实发数量','缺出库商品明细'}:
                                    reason = str(exc)
                            stats.record(keys,reason)
                            # 单笔两轮查完仍缺证据；错误单号、批量缺失和执行中断不能降级。
                            if (deferred is not None and len(keys) == 1 and
                                    (rows == [] or sp.complete_batch(rows, keys))):
                                deferred.update(keys)
                        continue
                    saved+=len(written)
                    remaining.difference_update(written)
                    missed=[o for o in batch['orders'] if o['oid'] not in written]
                    if missed and retry<1:
                        queue.append((sample,dict(batch,orders=missed),retry+1))
                    elif missed:
                        stats.record([o['oid'] for o in missed],'凭证已变化')
            finally:
                await pb.close(browser)
        print('已读批次',total,'保存',saved,'待核批次',len(queue),flush=True)
        if queue and not cooling:
            await asyncio.sleep(15 if errors else 2)
    if checkpoint:
        checkpoint.keep("confirmed", set(map(int,remaining)))
    if remaining:
        stats.record(sorted(remaining),'下轮重新核验')
    print('已保存',saved,'未完整核验',len(remaining),flush=True)
    return remaining


def daily_success(total, pending, deferred, link_error):
    if link_error or (pending and (len(pending) >= total or not pending <= deferred)):
        print('每日核查未完成', '剩余', len(pending), '补发关联失败', link_error, flush=True)
        return False
    if pending:
        print('每日核查完成，单笔待核实', len(pending), '下轮复查', flush=True)
    return True


async def daily():
    from app.main import app
    from app.core.database import SessionLocal as factory, engine
    try:
        startup_limit = time.monotonic() + 300
        link_error=False
        while True:
            try:
                check_capacity()
                try:
                    await recover(factory)
                except HighLoad:
                    raise
                except (ValueError, TimeoutError, OSError, RuntimeError) as exc:
                    print('免费补发查询暂未完成',type(exc).__name__,flush=True)
                    link_error=True
            except HighLoad:
                if time.monotonic() >= startup_limit:
                    raise
                print('启动时负载高，30 秒后复查', flush=True)
                await asyncio.sleep(30)
                continue
            break
        samples=await sample_targets(factory)
        samples.update(await untracked_targets(factory))
        async with factory() as session:
            supply=await sp.targets(session)
        checkpoint=RetryQueue(RETRY_DIR/'profit-daily')
        try:
            order=checkpoint.schedule("confirmed",list(map(int,supply)))
            supply={str(k):supply[str(k)] for k in order}
            deferred = set()
            pending=await process(factory,supply,samples,checkpoint=checkpoint,deferred=deferred)
        finally:
            checkpoint.close()
        return daily_success(len(samples)+len(supply), pending, deferred, link_error)
    finally:
        await engine.dispose()


if __name__=='__main__':
    load_crm_environment()
    if not asyncio.run(daily()):
        raise SystemExit(2)
