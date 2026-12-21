"""Recheck supply orders in Shengsuan. Only writes independent source evidence."""
import asyncio
from collections import Counter, defaultdict
from datetime import UTC, datetime
from decimal import Decimal
import fcntl
import json
from pathlib import Path
import re
import subprocess
import sys
import time

KIND = 'supply_profit_review'
FIELDS = set("""netSales salesCost gross adjustment expenses operatingProfit freightIncome
shippedCost shippedQty refund refundCost returnedQty returnedCost postRefund preRefund
packaging estimatedFreight billExpense manualExpense""".split())


def review(row, *, offline=False):
    if set(row) != FIELDS | {'oid', 'ref', 'type'}:
        raise ValueError('unexpected fields')
    if (not row['type'] or ('供销Plus' in row['type'].split(',')) == offline or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', row['ref'])
            or not re.fullmatch('[1-9][0-9]*', row['oid'])):
        raise ValueError('invalid identity')
    for k in FIELDS:
        if row[k] is not None and not re.fullmatch(r'-?[0-9]{1,16}(?:\.[0-9]{1,10})?', row[k]):
            raise ValueError('invalid amount')
    if any(row[k] is None for k in ('netSales','salesCost','gross','refund','expenses','operatingProfit')):
        raise ValueError('incomplete report')
    checks = {}
    for name, a, b, c in (
        ('grossDelta','netSales','salesCost','gross'),
        ('operatingDelta','gross','expenses','operatingProfit'),
        ('refundDelta','refund','preRefund','postRefund'),
        ('costDelta','shippedCost','returnedCost','salesCost')):
        if None not in (row[a],row[b],row[c]):
            checks[name] = str(Decimal(row[a])-Decimal(row[b])-Decimal(row[c]))
    return dict(row, checks=checks, source='聚胜算订单利润', reversal='红冲订单' in row['type'])


async def targets(session, ids=None):
    from sqlalchemy import text
    # Exactly one confirmed parcel for an order, with a non-shared tracking number.
    restriction = "s.o_id=ANY(CAST(:ids AS bigint[]))" if ids else """
        s.io_date >= now() - interval '60 days'
        AND s.io_date < date_trunc('day', now(), 'Asia/Shanghai')
        AND (e.id IS NULL OR e.last_seen_at < now()-interval '7 days'
             OR a.changed > e.last_seen_at)"""
    rows = await session.execute(text(f"""
        SELECT s.o_id, s.io_id, s.shop_id, s.q_l_id, o.payload->>'paid_at',
               s.raw->>'currency', o.payload->>'currency', o.payload->>'unsupported_currency'
        FROM jst_shipments s JOIN jst_orders o ON o.order_id=s.o_id
        LEFT JOIN external_records e ON e.system_type='jushuitan' AND e.object_type=:kind
          AND e.shop_id=s.shop_id AND e.dedupe_key=s.o_id::text
        LEFT JOIN (
          SELECT order_key,max(last_seen_at) AS changed FROM external_records
          WHERE system_type='jushuitan' AND object_type='order_after_sale'
          GROUP BY order_key
        ) a ON a.order_key=s.o_id::text
        WHERE s.status='Confirmed' AND s.order_type LIKE '%供销Plus%'
          AND s.shop_id=o.payload->>'shop_id' AND s.drp_co_id_from=o.payload->>'distributor_id' AND s.q_l_id ~ '^[A-Za-z0-9_-]{{2,100}}$'
          AND NOT EXISTS (SELECT 1 FROM jst_shipments b WHERE b.status='Confirmed'
            AND b.io_id<>s.io_id AND (b.o_id=s.o_id OR b.q_l_id=s.q_l_id))
          AND {restriction}
        ORDER BY (a.changed IS NOT NULL AND (e.id IS NULL OR a.changed>e.last_seen_at)) DESC,
                 s.io_date DESC,s.io_id DESC LIMIT 2000
    """), {'ids':ids,'kind':KIND})
    result = {}
    for oid, io, shop, tracking, paid, currency, order_currency, unsupported in rows:
        if unsupported not in (None,'false') or any((c or '').strip().upper() not in
                ('','CNY','RMB','人民币') for c in (currency,order_currency)):
            if ids:
                raise ValueError('仅支持人民币')
            continue
        if not paid:
            continue
        day = datetime.fromisoformat(paid).date()
        result[str(oid)] = (io,shop,tracking,day)
    return result


def batches(items):
    months = defaultdict(list)
    for oid, (_,_,track,day) in items.items():
        months[day.strftime('%Y-%m')].append((oid,track,day))
    for offset in range(0,max(map(len,months.values()),default=0),25):
        for group in months.values():
            if offset >= len(group):
                continue
            chunk = group[offset:offset+25]
            days = [d for _,_,d in chunk]
            yield dict(start=str(min(days)), end=str(max(days)),
                       orders=[dict(oid=k,tracking=t) for k,t,_ in chunk])


async def save(session, expected, rows, captured):
    from app.modules.integration.model import ExternalRecord
    from app.modules.erp.collection import record_digest
    from sqlalchemy.dialects.postgresql import insert
    current = await targets(session, list(map(int,expected)))
    counts = Counter(r['oid'] for r in rows)
    saved = 0
    for row in rows:
        oid = row['oid']
        if oid not in expected or counts[oid]!=1 or current.get(oid)!=expected[oid]:
            continue
        io, shop, _, day = expected[oid]
        payload = dict(review(row), outbound=str(io), paidDate=str(day))
        rec = dict(system_type='jushuitan',object_type=KIND,shop_id=shop,
                   external_id=oid,dedupe_key=oid,currency='CNY',payload=payload)
        digest = record_digest(rec)
        stmt = insert(ExternalRecord).values(**rec,raw_digest=digest,first_seen_at=captured,
            last_seen_at=captured,collected_count=1).on_conflict_do_update(
            constraint='uq_external_records_dedupe',
            set_=dict(payload=payload,raw_digest=digest,last_seen_at=captured,
                      collected_count=ExternalRecord.collected_count+1),
            where=ExternalRecord.last_seen_at<captured).returning(ExternalRecord.id)
        saved += (await session.scalar(stmt)) is not None
    return saved


async def main(ids):
    from app.main import app  # register models
    from app.core.database import SessionLocal, engine
    from resource_guard import check_capacity
    from run import OWNER, RETRY_DIR
    deadline = time.monotonic()+800
    attempted = saved = failed = 0
    try:
        with (RETRY_DIR/'writer.lock').open('a') as lock:
            for _ in range(24):
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(5)
            else:
                raise RuntimeError('其他浏览器补查仍占用写锁')
            async with SessionLocal() as session:
                items = await targets(session,ids)
            if ids and set(map(str,ids)) != set(items):
                raise ValueError('指定订单未全部通过范围核验')
            for batch in batches(items):
                if time.monotonic()+80 >= deadline or failed>=3:
                    break
                if (RETRY_DIR/'login-required').exists():
                    raise RuntimeError('等待恢复网页登录')
                check_capacity(browser=True)
                expected = {o['oid']:items[o['oid']] for o in batch['orders']}
                attempted += len(expected)
                captured = datetime.now(UTC)
                try:
                    result = subprocess.run(['/usr/sbin/runuser','-u',OWNER,'--','env',
                        'HOME=/var/lib/crm-jst-browser','/usr/bin/node',
                        str(Path(__file__).with_name('supply_profit.cjs'))],text=True,
                        input=json.dumps(batch),capture_output=True,timeout=75,check=True)
                    rows = json.loads(result.stdout)
                    async with SessionLocal.begin() as session:
                        saved += await save(session, expected, rows, captured)
                except (subprocess.CalledProcessError, ValueError) as exc:
                    failed += 1
                    print('聚胜算本批未通过校验',type(exc).__name__,flush=True)
                print('聚胜算累计查询',attempted,'保存',saved,'候选',len(items),flush=True)
        if failed or (ids and saved!=len(ids)):
            raise RuntimeError('存在未完成的聚胜算核对批次')
    finally:
        await engine.dispose()


if __name__ == '__main__':
    from run import load_crm_environment
    ids = list(map(int, sys.argv[1:]))
    if len(ids)>25 or any(i<=0 for i in ids) or len(set(ids))!=len(ids):
        raise ValueError('指定复核限 25 笔不同订单')
    load_crm_environment()
    asyncio.run(main(ids))
