"""独立发货报表凭证。仅供核查，永不替代正式原单、实收或业绩。"""
import asyncio
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import profit_archive as pa
import profit_compare as pc
import profit_daily as daily
import profit_missing as pm
from resource_guard import HighLoad, check_capacity
from run import load_crm_environment, RETRY_DIR

KIND = 'source_only_profit_review'
DEFAULT_START = date(2026, 11, 1)


def range_bounds(start=None, end=None, *, today):
    """历史补算日期（含首尾业务日）；无参数时沿用每日固定窗口。"""
    if (start is None) != (end is None):
        raise ValueError('历史补算须同时指定开始日期和结束日期')
    if start is None:
        start, end = DEFAULT_START, today - timedelta(days=1)
    elif start > end or end >= today:
        raise ValueError('日期范围须为已结束的业务日，且开始日期不晚于结束日期')
    return start, end


def parse_args(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('pilot', 'history', 'daily', 'audit'))
    parser.add_argument('--start', type=date.fromisoformat,
                        help='历史补算开始业务日（含），须与 --end 同时提供')
    parser.add_argument('--end', type=date.fromisoformat,
                        help='历史补算结束业务日（含），须早于今天')
    args = parser.parse_args(argv)
    if (args.start is None) != (args.end is None):
        parser.error('--start 和 --end 必须同时提供')
    if args.start is not None and args.start > args.end:
        parser.error('--start 不能晚于 --end')
    if args.mode == 'daily' and args.start is not None:
        parser.error('daily 为每日固定窗口；历史补算请使用 history --start ... --end ...')
    return args


async def ready():
    for _ in range(60):
        try:
            check_capacity()
            return
        except HighLoad:
            await asyncio.sleep(10)
    check_capacity()


async def candidates(db, ids, offline):
    from app.core.timebase import to_business
    from app.modules.order.jst_paid import exported_supply_totals
    if offline:
        normal = await pc.scope(db, ids, skipped={})
        return {k:t for k,t in normal.items() if t[1] in ('线下','定制') and t[2]
                and t[0].order_type == '普通订单' and pc.shipment_signature(t[0].raw.get('items') or [])}
    ships, _ = await pm.eligible_shipments(db, ids)
    totals = await exported_supply_totals(db, set(ships)) if ships else {}
    from app.modules.order.split_web_payment import verified_dues
    web = await verified_dues(db, [s for oid, s in ships.items() if oid not in totals])
    targets = {}
    for oid, ship in ships.items():
        paid, due = totals.get(oid, (None,None))
        if oid in web:
            paid = due = web[oid][0]
        if paid is None or due is None or ship.pay_amount is not None and ship.pay_amount != due:
            continue
        ship._source_totals = (str(paid),str(due))
        targets[str(oid)] = (ship,'供销',ship.raw['l_id'],to_business(ship.io_date).date())
    return targets


def identity(key, target):
    return pa._identity(key,target,target[1]), getattr(target[0],'_source_totals',None)


def evidence(row, target):
    ship, channel, _, day = target
    if row['oid'] != str(ship.o_id) or (ship.so_id and row['ref'] != str(ship.so_id).strip()):
        raise ValueError('线上单号或内部单号不符')
    report = pc.live_report(row,target,False)
    if any(Decimal(v) for v in report['checks'].values()):
        raise ValueError('报表金额不平')
    result = dict(report, outbound=str(ship.io_id), shipmentDay=str(day),
                  sourceOnly=True, channel=channel)
    if channel == '供销':
        result['jstPaid'], result['jstDue'] = ship._source_totals
        result['originalPending'] = True
    return result


async def archive(factory, items, offline, batch, rows, captured):
    from sqlalchemy import select
    from sqlalchemy.dialects.postgresql import insert
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.shipment.model import JstShipment as S
    from app.modules.erp.collection import record_digest
    keys = [o['oid'] for o in batch['orders']]
    if not 1 <= len(keys) <= 25 or len(set(keys)) != len(keys) or not pc.complete_batch(rows,keys):
        raise ValueError('未完整命中')
    ids = sorted(map(int,keys))
    written = set()
    async with factory.begin() as db:
        locked = list(await db.scalars(select(S.o_id).where(S.o_id.in_(ids), S.status=='Confirmed',
            S.updated_at <= captured).order_by(S.o_id).with_for_update(read=True)))
        if locked != ids:
            raise ValueError('出库变化')
        fresh = await candidates(db,ids,offline)
        for row in rows:
            k = row['oid']
            if k not in fresh or identity(k,items[k]) != identity(k,fresh[k]):
                raise ValueError('凭证变化')
            payload = evidence(row,fresh[k])
            record = dict(system_type='jushuitan',object_type=KIND,shop_id=fresh[k][0].shop_id,
                          external_id=k,dedupe_key=k,currency='CNY',payload=payload)
            stmt = insert(E).values(**record,raw_digest=record_digest(record),first_seen_at=captured,
                                    last_seen_at=captured,collected_count=1)
            stmt = stmt.on_conflict_do_nothing(constraint='uq_external_records_dedupe').returning(E.id)
            if await db.scalar(stmt) is not None:
                written.add(k)
    return written


async def pending(factory, history, start=None, end=None):
    from sqlalchemy import select
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.order.jst_order_store import JstOrder as O
    from app.modules.shipment.model import JstShipment as S
    from app.core.timebase import today_business
    today = today_business()
    start, end = range_bounds(start, end, today=today)
    async with factory() as db:
        if history:
            channels, shared = await pc.expected_orders(db,start,end)
        else:
            from app.modules.order.jst_order_store import supply_flag,offline_flag,quote_submission_filter,daily_fee_flag
            from app.modules.shipment.service import _board_filters
            rows = await db.execute(select(S.o_id,supply_flag()).outerjoin(O,O.order_id==S.o_id)
                .where(S.status=='Confirmed',S.o_id>0,*_board_filters(None),daily_fee_flag()==0,
                       pc.business_scope(supply_flag(),offline_flag(),quote_submission_filter(S.o_id)),
                       ~pc.shared_parcel(S),*pc.shipment_period(S,start,end)))
            channels = {str(i):'供销' if supply else '线下' for i,supply in rows}
            shared = set()
        keys = sorted(int(k) for k in channels if k not in shared)
        todo = []
        for i in range(0,len(keys),1500):
            group = keys[i:i+1500]
            seen = set(await db.scalars(select(E.external_id).where(E.system_type=='jushuitan',
                E.object_type.in_((KIND,'shipment_profit_review','zero_sample_profit_review','no_logistics_profit_review')),
                E.currency=='CNY', E.external_id.in_(list(map(str,group))))))
            rows = await db.execute(select(S.o_id,O.order_id,S.labels,O.q_original_order_id).outerjoin(O,O.order_id==S.o_id)
                .where(S.o_id.in_(group),S.status=='Confirmed'))
            for oid,original,labels,parent in rows:
                if '特殊单' in (labels or '') or parent:
                    continue
                supply = channels[str(oid)]=='供销'
                if str(oid) in seen or supply != (original is None) or history and not supply:
                    continue
                todo.append((not supply,oid))
    return sorted(set(todo))


async def read_groups(ships, reader):
    try:
        return await pm.find_originals(ships, reader), []
    except HighLoad:
        raise
    except (ValueError,TimeoutError,OSError):
        if len(ships)<=1:
            return {}, list(map(str,ships))
        # 只重查出错的子组，每次重新核对完整响应。
        found, failed = {}, []
        keys = list(ships)
        size = 5 if len(keys)>5 else 1
        for pos in range(0,len(keys),size):
            await asyncio.sleep(1)
            rows, errors = await read_groups({i:ships[i] for i in keys[pos:pos+size]},reader)
            found.update(rows)
            failed.extend(errors)
        return found, failed


async def run(factory, mode, start=None, end=None):
    if mode == 'daily' and (start is not None or end is not None):
        raise ValueError('每日模式为固定窗口，历史补算请使用 history 并指定日期范围')
    from app.modules.order.jst_order_store import read_page
    await ready()
    todo = await pending(factory, mode!='daily', start=start, end=end)
    if mode=='pilot':
        todo=todo[:10]
    print('待查',len(todo),flush=True)
    if mode=='audit':
        return
    async def reader(params):
        await ready()
        return await read_page(params)
    issues = daily.pb.AuditCounts(RETRY_DIR)
    counts = Counter()
    for offline in (True,False):
        ids=[i for flag,i in todo if flag==offline]
        for offset in range(0,len(ids),100):
            targets={}
            for pos in range(offset,min(offset+100,len(ids)),25):
                group=ids[pos:pos+25]
                await ready()
                async with factory() as db:
                    from sqlalchemy import select
                    from app.modules.integration.model import ExternalRecord as E
                    seen = set(await db.scalars(select(E.external_id).where(E.system_type=='jushuitan',
                        E.object_type==KIND,E.external_id.in_(list(map(str,group))),E.currency=='CNY')))
                    group = [i for i in group if str(i) not in seen]
                    if not group:
                        continue
                    batch=await candidates(db,group,offline)
                skipped=set(map(str,group))-batch.keys()
                if skipped:
                    issues.record(sorted(skipped),'缺独立付款或有效出库明细，或属于特殊单')
                    counts['条件不符']+=len(skipped)
                if not offline:
                    originals, failed = await read_groups({int(k):t[0] for k,t in batch.items()},reader)
                    if failed:
                        issues.record(failed,'原单分组复查仍失败')
                        counts['接口待查']+=len(failed)
                        for k in failed:
                            batch.pop(k)
                    if originals:
                        issues.record(list(originals),'已查到原单，转原单核实')
                        counts['查到原单']+=len(originals)
                        for k in originals:
                            batch.pop(k)
                targets.update(batch)
            if targets:
                rest=await daily.process(factory,{} if offline else targets,targets if offline else {},
                                         archive=archive)
                counts['已保存']+=len(targets)-len(rest)
                counts['报表待核']+=len(rest)
                if mode!='daily' and len(rest)==len(targets):
                    raise RuntimeError('整组未核实，暂停')
            print('累计',dict(counts),flush=True)
    if mode=='daily':
        import profit_independent
        counts["报表待核"] += await profit_independent.run(factory)
    if counts['接口待查'] or counts['报表待核']:
        raise SystemExit(2)


if __name__=='__main__':
    args = parse_args()
    load_crm_environment()
    from app.main import app
    from app.core.database import SessionLocal
    asyncio.run(run(SessionLocal, args.mode, start=args.start, end=args.end))
