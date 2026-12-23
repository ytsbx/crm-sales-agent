"""聚胜算按内部单号取证。整组身份及金额校验通过才可使用。"""
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from sqlalchemy import select, or_, func

from app.modules.integration.model import ExternalRecord as E
from app.modules.order.jst_order_store import JstOrder as O, offline_flag, supply_flag, daily_fee_flag
from app.modules.shipment.model import JstShipment as S
from app.modules.shipment.outbound_cost import closed_day, number
from .external_orders import tagged

KIND = 'parcel_profit_review'
INDEPENDENT = 'source_only_profit_review'


def utc(t):
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def clean(p):
    return (not any(p.get(k) for k in ('unsupported_currency','is_merge','merged_split',
            'replacement_only','service_case_id','service_parent_id','payment_conflict','sales_review'))
            and str(p.get('currency') or 'CNY').upper() in ('CNY','RMB','人民币'))


def balanced(parent, children):
    if not parent or parent.get('status') != 'Split' or not clean(parent) or parent.get('original_order_id'):
        return False
    amounts = [number(c.get('amount')) for c in children]
    return (len(children)>1 and None not in amounts and sum(amounts)==number(parent.get('amount'))
            and all(c.get('is_split') and c.get('shop_id')==parent.get('shop_id') for c in children))


async def groups(session, ids):
    if not ids:
        return
    fields = select(S,O.payload,S.q_l_id,O.q_original_order_id,O.synced_at,offline_flag(),
                    supply_flag(),daily_fee_flag()).outerjoin(O,O.order_id==S.o_id).where(S.status=='Confirmed')
    base = (await session.execute(fields.where(S.o_id.in_(ids)))).all()
    tracks = {tr for _,_,tr,*_ in base if tr}
    roots = {r for _,_,_,r,*_ in base if r}
    parents = {o.order_id:o for o in await session.scalars(select(O).where(O.order_id.in_(roots)))}
    children = defaultdict(set)
    for oid,r in await session.execute(select(O.order_id,O.q_original_order_id).where(O.q_original_order_id.in_(roots))):
        children[r].add(oid)
    if roots:
        tracks.update(await session.scalars(select(S.q_l_id).join(O,O.order_id==S.o_id)
            .where(O.q_original_order_id.in_(roots),S.status=='Confirmed',S.q_l_id.is_not(None))))
    rows = (await session.execute(fields.where(or_(S.q_l_id.in_(tracks),O.q_original_order_id.in_(roots))))).all()
    members = defaultdict(list)
    for row in rows:
        members['track',row[2]].append(row)
        if row[3]:
            members['root',row[3]].append(row)
    keys = {row[0].o_id for row in rows}
    if not keys:
        return
    multiple = set(await session.scalars(select(S.o_id).where(S.o_id.in_(keys|roots),S.status=='Confirmed')
                           .group_by(S.o_id).having((func.count()>1)|S.o_id.in_(roots))))
    blocked = set(await session.scalars(select(E.order_key).where(E.system_type=='jushuitan',
        E.object_type=='order_after_sale',E.order_key.in_(list(map(str,keys|roots))))))
    blocked.update(await session.scalars(select(O.q_service_parent_id).where(O.q_service_parent_id.in_(list(map(str,keys|roots))))))
    for (kind,key),items in members.items():
        if not key or len(items)<2:
            continue
        root = kind=='root'
        if root:
            parent=parents.get(key)
            if (not parent or key in multiple or str(key) in blocked or children[key]!={r[0].o_id for r in items}
                    or not balanced(parent.payload,[r[1] for r in items])):
                continue
        group={}
        for s,p,tr,r,sync,off,supply,fee in items:
            if (not p or not tr or not sync or not s.updated_at or not off or supply or fee or not closed_day(s)
                    or s.o_id in multiple or str(s.o_id) in blocked or not s.so_id
                    or s.order_type!='普通订单' or '特殊单' in (s.labels or '') or not clean(p)
                    or p.get('status')!='Sent' or p.get('shop_id')!=s.shop_id
                    or (root and (tr not in tracks or any(peer[3]!=key for peer in members['track',tr])))
                    or (not root and (r or p.get('is_split') or p.get('split_receipt')))):
                break
            group[s.o_id]=(s,p,tr,max(utc(sync),utc(s.updated_at),utc(parents[key].synced_at if root else sync)))
        else:
            if len(group)==len(items):
                yield group


async def payment_groups(session, candidates):
    """复用回款核验。只有整组零应付寄样才允许按唯一实付子单核对净额。"""
    from app.modules.payment.jst_exceptions import paid_sample_splits

    pending = {}
    async for group in candidates:
        _, order, _, _ = next(iter(group.values()))
        root = order.get('original_order_id')
        if root and all(number(p.get('amount')) == 0 for _, p, _, _ in group.values()):
            pending[int(root)] = group
        else:
            yield group, {}
    if not pending:
        return
    parents = dict((await session.execute(select(O.order_id, O.payload)
                   .where(O.order_id.in_(list(pending))))).all())
    paid = {root for root, group in pending.items()
            if any(p.get('paid_amount') is not None and number(p['paid_amount']) != 0
                   for p in [parents.get(root, {}), *(r[1] for r in group.values())])}
    confirmed = await paid_sample_splits(session, paid)
    for root, group in pending.items():
        if root not in parents:
            continue
        if root not in paid:
            yield group, {}
        elif confirmed.get(root) == set(group):
            amounts = {oid: number(p.get('paid_amount')) for oid, (_, p, _, _) in group.items()}
            if (None not in amounts.values() and sum(v > 0 for v in amounts.values()) == 1
                    and min(amounts.values()) == 0
                    and sum(amounts.values()) == number(parents[root].get('paid_amount'))):
                yield group, amounts


def validate(group, saved, payments=None):
    from .profit_source import checked
    result={}
    for oid,(ship,p,tr,changed) in group.items():
        data,stamp=saved.get((str(oid),ship.shop_id),(None,None))
        if data and data.get('sourceOnly'):
            if (data.get('sourceOnly') is not True or data.get('proofKind') != '关联出库'
                    or data.get('channel') != '线下'
                    or data.get('peerOrders') != list(map(str, sorted(group)))
                    or number(data.get('jstDue')) != number(p.get('amount'))
                    or number(ship.pay_amount) not in (None,number(p.get('amount')))
                    or any(number(data.get(k)) != 0 for k in ('manualCost','otherCost','refundCost'))):
                return {}
        if (not data or not stamp or utc(stamp)<changed or data.get('ref')!=ship.so_id
                or data.get('byInternalId') is not True
                or any(number(data.get(k))!=0 for k in ('refund','preRefund','postRefund','classifiedCost','adjustment'))
                or number(data.get('expenses')) is None or data.get('operatingProfit') is None):
            return {}
        # 订单应付和出库应付保留原值，只有聚胜算收入校验使用已核实的付款分配。
        if 'samplePaid' in data and (not payments or number(data['samplePaid']) != payments[oid]):
            return {}
        expected = dict(p, amount=payments[oid]) if payments else p
        row=checked(ship,expected,data,group_verified=True)
        if not row or row['cost']<=Decimal(0):
            return {}
        if tagged(ship):
            from .return_cost import outbound_total
            if outbound_total(ship)!=row['cost']:
                return {}
        result[ship.id]=row
    return result


async def verified_groups(session, ships):
    ids={s.o_id for s in ships}
    if not ids:
        return {}
    stmt=select(E.external_id,E.shop_id,E.payload,E.last_seen_at).where(E.system_type=='jushuitan',
        or_(E.object_type==KIND, (E.object_type==INDEPENDENT) &
            (E.payload['proofKind'].as_string()=='关联出库') &
            (E.payload['sourceOnly'].as_boolean().is_(True))),E.dedupe_key==E.external_id,E.currency=='CNY',
        E.last_seen_at>=datetime.now(UTC)-timedelta(days=7))
    active=[]
    keys=list(map(str,ids))
    for pos in range(0,len(keys),3000):
        active.extend(await session.scalars(stmt.with_only_columns(E.external_id)
                      .where(E.external_id.in_(keys[pos:pos+3000]))))
    if not active:
        return {}
    sets=[pair async for pair in payment_groups(session, groups(session,list(map(int,active))))]
    keys={str(i) for g, _ in sets for i in g}
    saved={}
    for i,shop,data,stamp in await session.execute(stmt.where(E.external_id.in_(keys))):
        saved[i,shop] = (None,None) if (i,shop) in saved else (data,stamp)
    result={}
    for group, payments in sets:
        result.update(validate(group,saved,payments))
    return {s.id:result[s.id] for s in ships if s.id in result}
