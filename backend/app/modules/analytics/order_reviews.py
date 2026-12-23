"""按已结束的北京发货日查询。只读展示，不生成新的收入或付款凭证。"""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from sqlalchemy import func, select, or_, cast, String

from app.core.timebase import business_day_start, to_business
from app.modules.integration.model import ExternalRecord as E
from app.modules.order.jst_order_store import (
    JstOrder as O, daily_fee_flag, offline_flag, quote_submission_filter, supply_flag)
from app.modules.order.jst_paid import exported_supply_totals, performance_due
from app.modules.payment.jst_exceptions import paid_sample_splits, verified, REFUND
from app.modules.shipment.model import JstShipment as S, JstFreightBill
from app.modules.shipment.service import _board_filters, daily_fee_ids
from app.modules.shipment.outbound_cost import number
from .external_orders import tagged
from .special_orders import marked

START = date(2026, 11, 1)
PROOFS = ('shipment_profit_review','zero_sample_profit_review','source_only_profit_review',
          'no_logistics_profit_review','parcel_profit_review')


def scope(start, end):
    stop = end + timedelta(days=1)
    return select(S, O.payload).outerjoin(O, O.order_id == S.o_id).where(
        S.status == 'Confirmed', S.o_id > 0, *_board_filters(None),
        S.io_date >= business_day_start(start.year,start.month,start.day),
        S.io_date < business_day_start(stop.year,stop.month,stop.day),
        or_(supply_flag()==1,offline_flag()==1,quote_submission_filter(S.o_id))
    ).order_by(S.io_date.desc(), S.id.desc())


def cny(ship, order):
    return not order.get('unsupported_currency') and all(
        str(p.get('currency') or 'CNY').upper() in ('CNY','RMB') for p in (ship.raw or {},order))


def base(s,p):
    return dict(oid=str(s.o_id), day=str(to_business(s.io_date).date()), staff=s.sales_staff_name or (p or {}).get("sales_staff_name"))


def fee_amount(ship, order, export, split=None):
    if not cny(ship,order):
        return None, '币种不支持'
    due = performance_due(order) if order else None
    if order.get('is_split') and split is not None and split == number(ship.pay_amount):
        return split, '拆单已核对'
    if order and due is None:
        return None, '原单应付待核实'
    if due is None and '供销' in (ship.order_type or '') and export:
        due = number(export[1])
    slip = number(ship.pay_amount)
    if ship.pay_amount is not None and (slip is None or due is not None and due != slip):
        return None, '出库与订单金额待核实'
    if due is None:
        return (slip, '出库应付') if slip is not None else (None, '缺应付凭证')
    return due, '聚水潭原单' if order else '聚水潭导出'


async def daily_fees(db, start, end):
    rows = (await db.execute(scope(start,end).where(daily_fee_flag()==1))).all()
    included = await daily_fee_ids(db,[s for s,_ in rows])
    ids = {s.o_id for s,_ in rows if s.id in included}
    exports = await exported_supply_totals(db,ids)
    from app.modules.shipment.service import _verified_split_dues
    split_rows = [s for s,p in rows if s.id in included and (p or {}).get('is_split') and '供销' in (s.order_type or '')]
    unique = dict((await db.execute(select(S.o_id,func.min(S.id)).where(
        S.o_id.in_([s.o_id for s in split_rows]),S.status=='Confirmed')
        .group_by(S.o_id).having(func.count()==1))).all())
    splits = await _verified_split_dues(db,split_rows,{s.o_id:p for s,p in rows if p},unique,set(unique))
    seen = set()
    result = []
    total = Decimal(0)
    for s,p in rows:
        if s.id not in included or s.o_id in seen:
            continue
        seen.add(s.o_id)
        amount, reason = fee_amount(s,p or {},exports.get(s.o_id),splits.get(s.o_id))
        if amount is not None:
            total += amount
        result.append(dict(**base(s,p),amount=None if amount is None else format(amount,'f'),reason=reason))
    return dict(rows=result,total=format(total,'f'),missing=sum(r['amount'] is None for r in result))


def return_detail(ships, cases):
    lines = [(oid,c,line) for oid,c in cases for line in c.get('return_lines') or []
             if number(line.get('received'))]
    if len(lines)!=1:
        return '同一运单有多笔售后或缺少签收明细，待核对'
    oid,case,line = lines[0]
    sku = line.get('sku')
    matches = [s for s in ships for i in (s.raw or {}).get('items') or []
               if sku and i.get('sku_id')==sku and number(i.get('qty'))==number(line['received'])]
    state = '售后尚未确认' if case.get('status')!='Confirmed' else '售后已确认'
    if len(matches)!=1:
        return f'{state}，退回商品无法唯一对应出库记录'
    s = matches[0]
    return f'{state}。售后登记在 {oid}，退回商品 {sku} 与 {s.o_id} 的出库明细一致'


async def exceptions(db,start,end):
    proof = select(E.id).where(E.system_type=='jushuitan',E.currency=='CNY',
        E.object_type.in_(PROOFS),E.external_id==cast(S.o_id,String),E.external_id==E.dedupe_key).exists()
    rows = (await db.execute(scope(start,end).where(daily_fee_flag()==0,~proof))).all()
    rows = [(s,p or {}) for s,p in rows if not marked(s.labels)]
    if not rows:
        return []
    ids = {s.o_id for s,_ in rows}
    roots = {int(p['original_order_id']) for _,p in rows if p.get('original_order_id')}
    samples = await paid_sample_splits(db,roots)
    parents = dict((await db.execute(select(O.order_id,O.payload).where(O.order_id.in_(list(samples))))).all())
    refunds = await verified(db,ids,{s.o_id:p for s,p in rows if p},await exported_supply_totals(db,ids))
    cases = defaultdict(list)
    for key,p in await db.execute(select(E.order_key,E.payload).where(E.system_type=='jushuitan',
            E.object_type=='order_after_sale',E.order_key.in_(list(map(str,ids))))):
        cases[int(key)].append((key,p))
    external = defaultdict(set)
    tracks = defaultdict(list)
    for s,p in rows:
        if tagged(s):
            external[int(p.get('original_order_id') or s.o_id)].add(s.o_id)
        tr = (s.raw or {}).get('l_id')
        if tr:
            tracks[s.shop_id,tr].append(s)
    bills = {bill.io_id:bill for bill in await db.scalars(select(JstFreightBill).where(JstFreightBill.o_id.in_(ids)))}
    result = {}
    for s,p in rows:
        oid = s.o_id
        root = int(p.get('original_order_id') or oid)
        siblings = tracks[s.shop_id,(s.raw or {}).get('l_id')]
        after = [c for peer in siblings for c in cases[peer.o_id]]
        proof_row = refunds.get(oid,{})
        group = [oid]
        if not cny(s,p):
            category,reason = '其他待核实','币种不支持'
        elif oid in samples.get(root,set()):
            group = sorted(samples[root])
            category = '寄样已核对'
            reason = f"原单 {root} 与拆单付款一致，整组已付 ¥{parents[root]['paid_amount']}，仅展示一次，不新增回款"
        elif proof_row.get('status')==REFUND:
            category = '退款已核对'
            reason = f"聚水潭和聚胜算均确认全退 ¥{proof_row['refund']}，销售净额 ¥0，成本凭证另核"
        elif len(siblings)>1 and after:
            category,reason = '售后归属',return_detail(siblings,after)
            group = sorted({peer.o_id for peer in siblings})
        elif tagged(s):
            group = sorted(external[root])
            category = '外部发货'
            reason = f'原单 {root}，需核对首次发货与补发成本'
        elif '寄样' in (s.labels or '') and '撤销发货' in (s.labels or ''):
            from app.modules.order.jst_freight import matches
            bill = bills.get(s.io_id)
            category = '寄样运费'
            reason = ('当前运单已有账单，待核对商品明细' if bill and bill.amount is not None and matches(s,bill)
                      else '撤销发货后，当前运单缺结算凭证，不沿用旧运费')
        else:
            category,reason = '其他待核实','缺少完整发货报表凭证'
        result.setdefault((category,tuple(group)),dict(**base(s,p),orders=list(map(str,group)),category=category,reason=reason))
    for item in result.values():
        item['missing'] = [oid for oid in item['orders'] if int(oid) in ids]
    return list(result.values())
