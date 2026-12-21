"""只读对账。无参数核对最近的已存凭证，指定内部单号时从聚胜算实时读取。"""
import asyncio
from collections import Counter
from datetime import datetime
from decimal import Decimal, localcontext
import fcntl
import json
from pathlib import Path
import re
import subprocess
import sys

from supply_profit import KIND, FIELDS, batches, review


def compare(report, sales, cost, refund):
    # sales 已经扣过退款。实际运费与报表匹配的快递费不能互相代替。
    with localcontext() as ctx:
        ctx.prec = 40
        gross = sales - cost if None not in (sales, cost) else None
        crm = dict(netSales=sales, salesCost=cost, refund=refund, gross=gross)
        delta = {k: str(Decimal(report[k]) - v) if v is not None else None for k,v in crm.items()}
    # CRM 只取四个同口径指标。经营利润、账单明细、预估快递费不导入。
    conflicts = [k for k,v in delta.items() if v is not None and Decimal(v)]
    missing = [k for k,v in delta.items() if v is None]
    return dict(crm=crm, report={k:report[k] for k in crm}, delta=delta,
                conflicts=conflicts, missing=missing)


def business_scope(supply, offline, receipt):
    # 定制转单必须有已验证提交记录。不能仅凭商品名称或报价关联纳入电商零售。
    return (supply == 1) | (offline == 1) | receipt


async def scope(session, ids):
    from sqlalchemy import select, or_
    from sqlalchemy.orm import aliased
    from app.modules.shipment.model import JstShipment as S
    from app.modules.order.jst_order_store import JstOrder as O, offline_flag, supply_flag, quote_submission_filter
    from app.modules.shipment.service import _board_filters, daily_fee_ids
    from app.modules.quote.model import QuoteItem
    from app.modules.shipment.outbound_cost import closed_day

    other = aliased(S)
    shared = select(other.id).where(other.status=='Confirmed',other.io_id!=S.io_id,
        or_(other.o_id==S.o_id,other.q_l_id==S.q_l_id)).correlate(S).exists()
    custom = select(QuoteItem.id).where(QuoteItem.quote_version_id==O.quote_version_id,
        QuoteItem.inquiry_id.is_not(None)).correlate(O).exists()
    receipt = quote_submission_filter(S.o_id)
    rows = (await session.execute(select(S,O.payload,S.q_l_id,supply_flag(),custom,receipt)
        .join(O,O.order_id==S.o_id).where(S.o_id.in_(ids),S.status=='Confirmed',
        *_board_filters(None),~shared,business_scope(supply_flag(),offline_flag(),receipt)))).all()
    fees = await daily_fee_ids(session,[r[0] for r in rows]) if rows else set()
    result = {}
    for ship,p,tracking,supply,customized,verified in rows:
        if ship.id in fees or not closed_day(ship) or not ship.shop_id or ship.shop_id!=p.get('shop_id'):
            continue
        if supply and (not ship.drp_co_id_from or ship.drp_co_id_from!=str(p.get('distributor_id') or '')):
            continue
        if p.get('unsupported_currency') not in (None, False, 'false') or any(str(c or '').strip().upper() not in ('','CNY','RMB','人民币')
                for c in (p.get('currency'),ship.raw.get('currency'))):
            raise ValueError('仅支持人民币')
        if any(p.get(k) for k in ('original_order_id','service_parent_id','merged_split','split_receipt','replacement_only')):
            continue
        if not p.get('paid_at') or not re.fullmatch('[A-Za-z0-9_-]{2,100}',tracking or ''):
            continue
        channel = '供销' if supply else ('定制' if customized and verified else '线下')
        result[str(ship.o_id)] = (ship,channel,tracking,datetime.fromisoformat(p['paid_at']).date())
    return result


async def reconcile(session, ids, fetch=None, *, skipped=None):
    from sqlalchemy import select
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.analytics.customer_margin import shipment_costs
    from app.modules.shipment.service import _board_amounts
    saved = {}
    if not ids:
        records = (await session.scalars(select(E).where(E.system_type=='jushuitan',
            E.object_type==KIND,E.currency=='CNY').order_by(E.last_seen_at.desc(),E.id.desc()).limit(2000))).all()
        saved = {(e.external_id,e.shop_id):e for e in records}
        ids = [int(e.external_id) for e in records]
    if skipped is None:
        skipped = {}
    items = await scope(session, ids)
    for oid in ids:
        if str(oid) not in items:
            skipped[str(oid)] = '超出业务范围或缺少唯一可核对的订单凭证'

    answers = {}
    if fetch and items:
        for batch in batches(items):
            for entry in batch['orders']:
                entry['offline'] = items[entry['oid']][1]!='供销'
            rows = fetch(batch)
            counts = Counter(r['oid'] for r in rows)
            allowed = {o['oid'] for o in batch['orders']}
            for row in rows:
                key = row['oid']
                if key in allowed and counts[key]==1:
                    answers[key] = row
    ships = [v[0] for v in items.values()]
    if not ships:
        return []
    net,first,refunds = await _board_amounts(session,ships)
    costs,_,_ = await shipment_costs(session,ships)
    results = []
    for key,(ship,channel,_,day) in items.items():
        if first.get(ship.o_id)!=ship.id:
            skipped[key] = '非首批计入订单'
            continue
        entry = saved.get((key,ship.shop_id))
        raw = answers.get(key)
        if entry:
            value = entry.payload
            if value.get('outbound')==str(ship.io_id) and value.get('paidDate')==str(day) and value.get('oid')==key:
                raw = {k:value[k] for k in FIELDS|{'oid','ref','type'}}
        if not raw:
            skipped[key] = '未唯一匹配聚胜算明细'
            continue
        checked = review(raw, offline=channel!='供销')
        if checked['reversal']:
            skipped[key] = '红冲单需与原记录合并核实'
            continue
        data = compare(checked,net.get(ship.id),costs.get(ship.id),refunds.get(ship.id,Decimal(0)))
        results.append(dict(oid=key,channel=channel,outbound=str(ship.io_id),
                            customer_id=ship.customer_id,owner_id=ship.sales_owner_id,
                            source=str(entry.last_seen_at) if entry else '实时',**data))
    return results


def web(batch):
    from run import OWNER
    script = Path(__file__).resolve().with_name('supply_profit.cjs')
    result = subprocess.run(['runuser','-u',OWNER,'--','env','HOME=/var/lib/crm-jst-browser',
        '/usr/bin/node',str(script)],input=json.dumps(batch),text=True,capture_output=True,
        check=True,timeout=75)
    return json.loads(result.stdout)


async def main(ids):
    from app.main import app
    from app.core.database import SessionLocal
    from sqlalchemy import text
    from contextlib import nullcontext
    from run import RETRY_DIR
    with (open(RETRY_DIR/'writer.lock') if ids else nullcontext()) as lock:
        if ids:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        async with SessionLocal() as session:
            await session.execute(text('SET TRANSACTION READ ONLY'))
            skipped = {}
            result = await reconcile(session,ids,web if ids else None,skipped=skipped)
            print(json.dumps(dict(matched=result,unmatched=skipped),ensure_ascii=False,default=str))


if __name__=='__main__':
    from run import load_crm_environment
    ids = list(map(int,sys.argv[1:]))
    if len(ids)>25 or len(set(ids))!=len(ids) or any(i<=0 for i in ids):
        raise ValueError('仅允许指定至多25个不同内部订单号')
    load_crm_environment()
    asyncio.run(main(ids))
