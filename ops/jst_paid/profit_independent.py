"""按内部单号复核线下订单，仅保存独立凭证，不写正式金额。"""
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal

import profit_daily as daily
from run import RETRY_DIR
from profit_archive import _identity

KIND = 'source_only_profit_review'


async def targets(db, ids):
    from sqlalchemy import select
    from app.core.timebase import to_business
    from app.modules.order.jst_order_store import JstOrder as O, offline_flag, supply_flag, daily_fee_flag
    from app.modules.order.jst_paid import monthly_web_dues, exported_supply_totals
    from app.modules.payment.jst_exceptions import verified, FREE, REFUND
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.service import _board_filters
    from app.modules.shipment.outbound_cost import closed_day, number
    from app.modules.integration.model import ExternalRecord as E
    try:
        from profit_parcel_scope import groups  # 独立任务目录随发布附带同一份只读筛选函数
    except ModuleNotFoundError as exc:
        if exc.name != 'profit_parcel_scope':
            raise
        from app.modules.analytics.parcel_profit import groups
    from app.modules.analytics.parcel_profit import payment_groups
    found = {}

    def accept(ship, track, amount, reason, peers, payment=None):
        if (not ship.io_date or not closed_day(ship) or not track or not ship.shop_id
                or ship.order_type != '普通订单' or '特殊单' in (ship.labels or '')
                or not daily.pc.shipment_signature((ship.raw or {}).get('items') or [])
                or amount is None or ship.pay_amount not in (None, amount)):
            return
        target = (ship, '线下', track, to_business(ship.io_date).date())
        key = str(ship.o_id)
        try:
            _identity(key, target, '线下')
        except ValueError:
            return
        ship._proof = (str(amount), reason, tuple(sorted(peers)))
        if payment is not None:
            ship._proof += (str(payment),)
        found[key] = target

    async for group, payments in payment_groups(db, groups(db, ids)):
        for oid, (ship, order, track, _) in group.items():
            if oid in ids:
                accept(ship, track, number(order.get('amount')), '关联出库', group, payments.get(oid))

    stmt = select(S, S.q_l_id).outerjoin(O,O.order_id == S.o_id).where(
        S.o_id.in_(ids), O.order_id.is_(None), S.status == 'Confirmed',
        offline_flag() == 1, supply_flag() == 0, daily_fee_flag() == 0,
        ~daily.pc.shared_parcel(S), *_board_filters(None))
    rows = (await db.execute(stmt)).all()
    missing = {s.o_id for s,_ in rows}
    if not missing:
        return found
    dues = await monthly_web_dues(db, list(missing))
    cases = await verified(db, missing, {}, await exported_supply_totals(db, missing))
    blocked = set(await db.scalars(select(E.order_key).where(E.system_type=='jushuitan',
        E.object_type=='order_after_sale', E.order_key.in_(list(map(str,missing))))))
    from app.modules.order.jst_after_sales import order_deductions
    amounts = await order_deductions(db, [i for i in missing if cases.get(i, {}).get("status") == REFUND])
    for ship, track in rows:
        k = ship.o_id
        case = cases.get(k, {})
        if str(k) in blocked and (case.get('status') != REFUND or amounts.get(k) != number(case['amount'])):
            continue
        if k in dues and not case:
            accept(ship,track,dues[k],'业务月结',[k])
        elif case.get('status') == FREE and ship.so_id:
            accept(ship,track,Decimal(0),FREE,[k])
        elif case.get('status') == REFUND:
            accept(ship,track,number(case['amount']),REFUND,[k])
            if str(k) in found:
                ship._refund_ref = case['ref']
    return found


def evidence(raw, target):
    ship, _, _, day = target
    amount, reason, peers, *allocation = ship._proof
    if allocation and (reason != '关联出库' or Decimal(amount) != 0 or len(peers) < 2
                       or ship.o_id not in peers or Decimal(allocation[0]) < 0):
        raise ValueError('寄样付款关联不符')
    expected = Decimal(allocation[0] if allocation else amount)
    if str(ship.o_id) != raw.get('oid') or ship.so_id and ship.so_id != raw.get('ref'):
        raise ValueError('线上单号或内部单号不符')
    if reason == '已全退' and getattr(ship, '_refund_ref', None) != raw.get('ref'):
        raise ValueError('月结全退原始编号不一致')
    row = daily.pc.live_report(raw, target, False)
    if (any(Decimal(v) for v in row['checks'].values())
            or any(row.get(k) is None or Decimal(row[k]) for k in
                   ('adjustment','manualCost','classifiedCost','otherCost'))
            or Decimal(row['netSales']) + Decimal(row['refund']) != expected
            or Decimal(row['refund']) != (Decimal(amount) if reason == '已全退' else 0)
            or Decimal(row['netSales']) > 0 and Decimal(row['salesCost']) <= 0):
        raise ValueError('报表金额不平')
    return dict(row, outbound=str(ship.io_id), shipmentDay=str(day), sourceOnly=True,
                channel='线下', byInternalId=True, proofKind=reason,
                peerOrders=list(map(str,peers)), jstDue=amount, **(dict(samplePaid=allocation[0]) if allocation else {}))


async def store(factory, items, sample, batch, rows, captured):
    from sqlalchemy import select
    from sqlalchemy.dialects.postgresql import insert
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.shipment.model import JstShipment as S
    from app.modules.erp.collection import record_digest
    if not sample or not batch.get('byOid') or len(batch['orders']) != 1:
        raise ValueError('只允许单笔核实')
    key = batch['orders'][0]['oid']
    target = items[key]
    ship, _, _, day = target
    if not daily.sp.complete_batch(rows,[key]) or batch['start'] != str(day) or batch['end'] != str(day):
        raise ValueError('未完整命中')
    payload = evidence(rows[0],target)
    async with factory.begin() as db:
        ids = list(await db.scalars(select(S.id).where(S.o_id==int(key), S.status=='Confirmed',
                         S.updated_at<=captured).with_for_update(read=True)))
        if ids != [ship.id]:
            raise ValueError('出库变化')
        current = (await targets(db,[int(key)])).get(key)
        if (not current or current[0]._proof != ship._proof or current[0].so_id != ship.so_id
                or _identity(key,current,'线下') != _identity(key,target,'线下')):
            raise ValueError('凭证变化')
        record = dict(system_type='jushuitan',object_type=KIND,shop_id=ship.shop_id,
                      external_id=key,dedupe_key=key,currency='CNY',payload=payload)
        stmt = insert(E).values(**record, raw_digest=record_digest(record),
            first_seen_at=captured,last_seen_at=captured,collected_count=1)
        stmt = stmt.on_conflict_do_update(constraint='uq_external_records_dedupe',
            set_=dict(payload=payload,raw_digest=record_digest(record),last_seen_at=captured,
                      collected_count=E.collected_count+1),
            where=(E.currency=='CNY') & (E.external_id==key) & (E.last_seen_at<captured)
                & (E.payload['proofKind'].as_string()=='关联出库')
                & (E.payload['sourceOnly'].as_boolean().is_(True))
                & (E.payload['byInternalId'].as_boolean().is_(True)))
        if not await db.scalar(stmt.returning(E.id)):
            raise ValueError('凭证变化')
    return {key}


async def run(factory, history=False, *, through=None):
    from sqlalchemy import select
    from app.core.timebase import today_business
    from datetime import datetime, UTC
    from sqlalchemy import or_, String, cast
    from sqlalchemy.orm import aliased
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.shipment.model import JstShipment as S
    from app.modules.order.jst_order_store import JstOrder as O
    today = today_business()
    start = date(2026,11,1)
    end = through or today-timedelta(days=1)
    async with factory() as db:
        channels, shared = await daily.pc.expected_orders(db,start,end)
        ids = []
        keys = [k for k,c in channels.items() if c=='线下']
        parent = aliased(O)
        changed = select(S.id).join(O,O.order_id==S.o_id).outerjoin(
            parent,parent.order_id==O.q_original_order_id).where(
            S.status=='Confirmed',cast(S.o_id,String)==E.external_id,
            or_(S.updated_at>E.last_seen_at,O.synced_at>E.last_seen_at,
                parent.synced_at>E.last_seen_at)).exists()
        refresh_before = datetime.now(UTC)-timedelta(days=6)
        for pos in range(0,len(keys),1000):
            part = keys[pos:pos+1000]
            seen = set(await db.scalars(select(E.external_id).where(E.system_type=='jushuitan',
                E.currency=='CNY', or_(E.object_type!=KIND, E.payload['proofKind'].as_string().is_(None),
                E.payload['proofKind'].as_string()!='关联出库', (E.last_seen_at>=refresh_before) & ~changed),
                E.object_type.in_((KIND,'shipment_profit_review','parcel_profit_review',
                'zero_sample_profit_review','no_logistics_profit_review')), E.external_id.in_(part))))
            rows = await db.execute(select(S.o_id,O.order_id,O.q_original_order_id,S.labels).outerjoin(
                O,O.order_id==S.o_id).where(S.o_id.in_([int(k) for k in part if k not in seen]), S.status=='Confirmed'))
            ids.extend(i for i,o,r,l in rows if '特殊单' not in (l or '') and (history or not o or r or str(i) in shared))
        ids = sorted(set(ids))
        selected = await targets(db,ids) if ids else {}
    audit = daily.pb.AuditCounts(RETRY_DIR)
    rejected = set(ids)-set(map(int,selected))
    if rejected:
        async with factory() as db:
            after = set(await db.scalars(select(E.order_key).where(E.system_type=='jushuitan',
                E.object_type=='order_after_sale',E.order_key.in_(list(map(str,rejected))))))
            for oid, labels, parent in await db.execute(select(S.o_id,S.labels,O.q_original_order_id)
                    .outerjoin(O,O.order_id==S.o_id).where(S.o_id.in_(rejected),S.status=='Confirmed')):
                if '撤销发货' in (labels or ''):
                    reason='撤销发货后缺有效明细，请核对当前运单'
                elif str(oid) in after:
                    reason='关联单有售后，待核对退回与实际发货成本'
                elif str(oid) in shared or parent:
                    reason='关联组未通过整组核实，请核对同运单售后与拆单关系'
                else:
                    reason='缺可核实原单或有效出库明细'
                audit.record([oid],reason)
    print('独立核实',len(ids),'初筛',dict(Counter(t[0]._proof[1] for t in selected.values())),flush=True)
    if not selected:
        return 0
    pending = await daily.process(factory,{},selected,archive=store,internal_ids=True)
    print('独立凭证已保存',len(selected)-len(pending),'未通过',len(pending),flush=True)
    return len(pending)
