"""Recheck supply orders in Shengsuan. Only writes independent source evidence."""
import asyncio
from collections import defaultdict, deque
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import fcntl
import json
from pathlib import Path
import re
import subprocess
import sys
import time

CORE = ('netSales', 'salesCost', 'refund', 'gross')
KIND = 'shipment_profit_review'
FIELDS = set("""netSales salesCost gross adjustment expenses operatingProfit freightIncome
shippedCost shippedQty refund refundCost returnedQty returnedCost postRefund preRefund
packaging estimatedFreight billExpense manualExpense manualCost otherCost goodsCost classifiedCost""".split())


SUBSIDIES = {'refundSubsidy','preRefundSubsidy','postRefundSubsidy'}


def review(row, *, offline=False, cost_only=False):
    if set(row) - SUBSIDIES - {"otherIncome"} != FIELDS | {'oid', 'ref', 'type'}:
        raise ValueError('unexpected fields')
    kinds = {t.strip() for t in (row['type'] or '').replace('，', ',').split(',')}
    if (not row['type'] or ('供销Plus' in kinds) == offline or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', row['ref'])
            or not re.fullmatch('[1-9][0-9]*', row['oid'])):
        raise ValueError('invalid identity')
    for k in FIELDS | ((SUBSIDIES | {"otherIncome"}) & row.keys()):
        if row[k] is not None and not re.fullmatch(r'-?[0-9]{1,16}(?:\.[0-9]{1,10})?', row[k]):
            raise ValueError('invalid amount')
    # 费用和经营利润不参与商品毛利核对。缺值留空，不能按零入账。
    # 单独查实发成本时仅返回只读证据，不能当作完整利润凭证入库。
    required = ('shippedQty', 'shippedCost') if cost_only else CORE
    if any(row[k] is None for k in required):
        raise ValueError('incomplete report')
    checks = {}
    for name, a, b, c in (
        ('grossDelta','netSales','salesCost','gross'),
        ('operatingDelta','gross','expenses','operatingProfit'),
        ('refundDelta','refund','preRefund','postRefund'),
        ('costDelta','shippedCost','returnedCost','salesCost')):
        if None not in (row[a],row[b],row[c]):
            checks[name] = str(Decimal(row[a])-Decimal(row[b])-Decimal(row[c]))
    # 退款合计已含退平台补贴，原始退款和商品毛利不再调整。
    if any(row.get(k) is not None and Decimal(row[k]) != 0 for k in SUBSIDIES):
        if 'refundDelta' not in checks or any(row.get(k) is None for k in SUBSIDIES):
            raise ValueError('退平台补贴明细不完整')
        subsidy = Decimal(row['refundSubsidy'])
        before, after = Decimal(row['preRefundSubsidy']), Decimal(row['postRefundSubsidy'])
        if (min(before, after, Decimal(row['preRefund']), Decimal(row['postRefund'])) < 0
                or subsidy != before + after or subsidy != Decimal(checks['refundDelta'])):
            raise ValueError('退平台补贴与退款合计不符')
        checks['refundDelta'] = str(Decimal(checks['refundDelta']) - subsidy)
    return dict(row, checks=checks, source='聚胜算订单利润', reversal='红冲订单' in row['type'])


async def targets(session, ids=None):
    from sqlalchemy import text
    # Exactly one confirmed parcel for an order, with a non-shared tracking number.
    restriction = "s.o_id=ANY(CAST(:ids AS bigint[]))" if ids else """
        (s.io_date >= now() - interval '60 days' OR
             (e.id IS NOT NULL AND (a.changed > e.last_seen_at OR o.synced_at > e.last_seen_at
                                      OR s.updated_at > e.last_seen_at)))
        AND s.io_date < date_trunc('day', now(), 'Asia/Shanghai')
        AND (e.id IS NULL OR e.last_seen_at < now()-interval '7 days'
             OR a.changed > e.last_seen_at OR o.synced_at > e.last_seen_at
             OR s.updated_at > e.last_seen_at)"""
    rows = await session.execute(text(f"""
        SELECT s.o_id, s.io_id, s.shop_id, s.q_l_id, o.payload->>'paid_at',
               s.raw->>'currency', o.payload->>'currency', o.payload->>'unsupported_currency',
               (s.io_date AT TIME ZONE 'Asia/Shanghai')::date
        FROM jst_shipments s JOIN jst_orders o ON o.order_id=s.o_id
        LEFT JOIN external_records e ON e.system_type='jushuitan' AND e.object_type=:kind
          AND e.shop_id=s.shop_id AND e.dedupe_key=s.o_id::text
        LEFT JOIN (
          SELECT order_key,max(last_seen_at) AS changed FROM external_records
          WHERE system_type='jushuitan' AND object_type='order_after_sale'
          GROUP BY order_key
        ) a ON a.order_key=s.o_id::text
        WHERE s.status='Confirmed' AND s.io_date IS NOT NULL AND s.order_type LIKE '%供销Plus%'
          AND (s.order_type NOT LIKE '%补发订单%' OR NULLIF(trim(o.payload->>'paid_at'), '') IS NOT NULL OR (
               s.order_type LIKE '%补发订单%' AND o.q_service_parent_id IS NOT NULL
               AND o.payload->>'service_case_id' IS NOT NULL AND o.payload->>'status'='Sent'
               AND o.payload->>'amount' ~ '^0([.]0+)?$' AND o.payload->>'paid_amount' ~ '^0([.]0+)?$'
               AND o.ordered_at IS NOT NULL
               AND (EXISTS (SELECT 1 FROM jst_orders child WHERE child.q_service_parent_id=s.o_id::text)
                    OR EXISTS (SELECT 1 FROM jst_orders parent WHERE parent.order_id=CASE WHEN o.q_service_parent_id ~ '^[0-9]{{1,18}}$' THEN o.q_service_parent_id::bigint END
                               AND parent.q_service_parent_id IS NOT NULL))))
          AND s.shop_id=o.payload->>'shop_id' AND s.drp_co_id_from=o.payload->>'distributor_id' AND s.q_l_id ~ '^[A-Za-z0-9_-]{{2,100}}$'
          AND NOT EXISTS (SELECT 1 FROM jst_shipments b WHERE b.status='Confirmed'
            AND b.io_id<>s.io_id AND (b.o_id=s.o_id OR b.q_l_id=s.q_l_id))
          AND {restriction}
        ORDER BY (a.changed IS NOT NULL AND (e.id IS NULL OR a.changed>e.last_seen_at)) DESC,
                 e.last_seen_at ASC NULLS FIRST, s.io_date DESC,s.io_id DESC LIMIT 2000
    """), {'ids':ids,'kind':KIND})
    result = {}
    for oid, io, shop, tracking, paid, currency, order_currency, unsupported, ordered_day in rows:
        if unsupported not in (None,'false') or any((c or '').strip().upper() not in
                ('','CNY','RMB','人民币') for c in (currency,order_currency)):
            if ids:
                raise ValueError('仅支持人民币')
            continue
        try:
            day = ordered_day
            if not isinstance(day, date):
                raise ValueError('缺发货查询日期')
        except ValueError:
            if ids:
                raise
            continue
        result[str(oid)] = (io,shop,tracking,day) if paid else (io,shop,tracking,day,"ordered")
    return result


def batches(items):
    months = defaultdict(list)
    for oid, (_,_,track,day,*source) in items.items():
        if source:
            # 免费补发常与原单共用线上单号，单独查询，避免金额混在一起。
            yield dict(start=str(day - timedelta(days=30)), end=str(day), orders=[dict(oid=oid,tracking=track)])
            continue
        months[day.strftime('%Y-%m')].append((oid,track,day))
    for offset in range(0,max(map(len,months.values()),default=0),25):
        for group in months.values():
            if offset >= len(group):
                continue
            chunk = group[offset:offset+25]
            days = [d for _,_,d in chunk]
            yield dict(start=str(min(days)), end=str(max(days)),
                       orders=[dict(oid=k,tracking=t) for k,t,_ in chunk])


def complete_batch(rows, expected):
    # 聚胜算混查可能把多单金额合计到其中一个内部单号。缺行时整批均不可用。
    return (isinstance(rows, list) and len(rows) == len(expected)
            and all(isinstance(r, dict) and isinstance(r.get('oid'), str) for r in rows)
            and {r['oid'] for r in rows} == set(expected))


def validated_reports(rows, expected, current):
    if not complete_batch(rows, expected):
        return {}, []
    valid, rejected = {}, []
    for row in rows:
        oid = row['oid']
        if current.get(oid) != expected[oid]:
            continue
        try:
            valid[oid] = review(row)
        except (ValueError, TypeError):
            rejected.append(oid)
    return valid, rejected


async def queue_replacement_roots(session, ids):
    """随凭证一同提交，沿直接父单追到已有分销原单。UNION 避免环路和重复。"""
    if not ids:
        return
    from sqlalchemy import text
    await session.execute(text("""
        WITH RECURSIVE chain(oid, parent) AS (
            SELECT order_id, q_service_parent_id FROM jst_orders
            WHERE order_id = ANY(CAST(:ids AS bigint[])) AND q_service_parent_id IS NOT NULL
            UNION
            SELECT o.order_id, o.q_service_parent_id
            FROM chain c JOIN jst_orders o ON o.order_id =
                CASE WHEN c.parent ~ '^[1-9][0-9]{0,17}$' THEN c.parent::bigint END
        )
        INSERT INTO drp_recalc(oid)
        SELECT c.oid FROM chain c JOIN drp_fact f ON f.root=c.oid
        WHERE c.parent IS NULL
    """), {"ids": ids})


async def save(session, expected, rows, captured, *, rejected=None, written=None):
    from app.modules.integration.model import ExternalRecord
    from app.modules.erp.collection import record_digest
    from sqlalchemy.dialects.postgresql import insert
    current = await targets(session, list(map(int,expected)))
    valid, invalid = validated_reports(rows, expected, current)
    if rejected is not None:
        rejected.extend(invalid)
    elif invalid:
        raise ValueError('订单利润凭证未通过校验')
    saved = 0
    replacements = []
    for oid, checked in valid.items():
        io, shop, _, day, *source = expected[oid]
        payload = dict(checked, outbound=str(io))
        payload['shipmentDay'] = str(day)
        rec = dict(system_type='jushuitan',object_type=KIND,shop_id=shop,
                   external_id=oid,dedupe_key=oid,currency='CNY',payload=payload)
        digest = record_digest(rec)
        stmt = insert(ExternalRecord).values(**rec,raw_digest=digest,first_seen_at=captured,
            last_seen_at=captured,collected_count=1).on_conflict_do_update(
            constraint='uq_external_records_dedupe',
            set_=dict(payload=payload,raw_digest=digest,last_seen_at=captured,
                      collected_count=ExternalRecord.collected_count+1),
            where=ExternalRecord.last_seen_at<captured).returning(ExternalRecord.id)
        if await session.scalar(stmt) is not None:
            saved += 1
            if written is not None:
                written.add(oid)
            if source:
                replacements.append(int(oid))
    await queue_replacement_roots(session, replacements)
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
            pending = deque(batches(items))
            while pending:
                if time.monotonic()+80 >= deadline or failed>=3:
                    break
                batch = pending.popleft()
                if (RETRY_DIR/'login-required').exists():
                    raise RuntimeError('等待恢复网页登录')
                check_capacity(browser=True)
                expected = {o['oid']:items[o['oid']] for o in batch['orders']}
                captured = datetime.now(UTC)
                try:
                    result = subprocess.run(['/usr/sbin/runuser','-u',OWNER,'--','env',
                        'HOME=/var/lib/crm-jst-browser','/usr/bin/node',
                        str(Path(__file__).with_name('supply_profit.cjs'))],text=True,
                        input=json.dumps(batch),capture_output=True,timeout=75,check=True)
                    rows = json.loads(result.stdout)
                    if not complete_batch(rows, expected):
                        orders = batch['orders']
                        if len(orders) == 1:
                            raise ValueError('单独查询仍未唯一匹配')
                        # 不复用混查的任何一行。子批次重新经过时间、登录和资源检查。
                        mid = len(orders) // 2
                        pending.appendleft(dict(batch, orders=orders[mid:]))
                        pending.appendleft(dict(batch, orders=orders[:mid]))
                        print('聚胜算返回单号不完整，拆分重查', len(orders), flush=True)
                        continue
                    rejected = []
                    async with SessionLocal.begin() as session:
                        count = await save(session, expected, rows, captured, rejected=rejected)
                    saved += count
                    if count != len(expected):
                        failed += 1
                        print('聚胜算本批未保存', len(expected)-count, flush=True)
                except (subprocess.SubprocessError, ValueError) as exc:
                    failed += 1
                    print('聚胜算本批未通过校验',type(exc).__name__,flush=True)
                attempted += len(expected)
                print('聚胜算累计查询',attempted,'保存',saved,'候选',len(items),flush=True)
        if failed or saved != len(items):
            print('聚胜算未完成', len(items)-saved, '其中未查', len(items)-attempted, flush=True)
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
