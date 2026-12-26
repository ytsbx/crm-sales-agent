"""只读对账。无参数核对最近的已存凭证，指定内部单号先查聚水潭接口，再补缺失的聚胜算凭证。"""
import asyncio
from collections import Counter, deque
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
import fcntl
import json
from pathlib import Path
import re
import subprocess
import sys

from time import monotonic

from supply_profit import CORE, KIND, FIELDS, SUBSIDIES, batches, complete_batch, review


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


def compare_group(rows, sales, cost, refund):
    """CRM 公司成本已含补发。仅合并报表侧，保留每张凭证的原值。"""
    if not rows or len({r['oid'] for r in rows}) != len(rows):
        raise ValueError('重复或缺少内部单号')
    evidence = []
    with localcontext() as ctx:
        ctx.prec = 40
        for index, row in enumerate(rows):
            if '红冲订单' in row['type']:
                raise ValueError('红冲单需与原记录合并核实')
            if len(rows) > 1 and Decimal(row['netSales']) - Decimal(row['salesCost']) != Decimal(row['gross']):
                raise ValueError('单据毛利与净额、成本不符，不能归集')
            if index and ('补发订单' not in row['type'].split(',') or
                          any(Decimal(row[k]) for k in ('netSales', 'refund')) or
                          row['adjustment'] is None or Decimal(row['adjustment'])):
                raise ValueError('补发收入、退款或调整未核清')
            detail = {k: row[k] for k in ('oid', 'ref', 'netSales', 'adjustment', 'refund',
                                          'shippedCost', 'returnedCost', 'salesCost', 'gross',
                                          'shippedQty', 'returnedQty', 'estimatedFreight', 'freightIncome')}
            # 按报表反推，不能当作原单实收。
            detail['beforeRefundAndAdjustment'] = (
                str(Decimal(row['netSales']) + Decimal(row['refund']) - Decimal(row['adjustment']))
                if row['adjustment'] is not None else None)
            # 报表自身差额不代表退货，不能直接拿来冲减公司成本。
            detail['manualCost'] = row.get('manualCost')
            costs = (row['shippedCost'], row['returnedCost'], row['salesCost'])
            detail['costDelta'] = (None if None in costs else
                                   str(Decimal(costs[0]) - Decimal(costs[1]) - Decimal(costs[2])))
            detail['unexplainedAfterManual'] = (
                str(Decimal(detail['costDelta']) + Decimal(detail['manualCost']))
                if detail['costDelta'] is not None and detail['manualCost'] is not None else None)
            evidence.append(detail)
        report = {k: str(sum(Decimal(row[k]) for row in rows))
                  for k in CORE}
    result = compare(report, sales, cost, refund)
    if result['missing']:
        status = '仍缺凭证'
    elif result['conflicts']:
        status = '存在差异'
    else:
        status = '补发归集后相符' if len(rows) > 1 else '相符'
    return dict(result, evidence=evidence, status=status)


def check_currency(payload, ship):
    if payload.get('unsupported_currency') not in (None, False, 'false') or any(
            str(c or '').strip().upper() not in ('', 'CNY', 'RMB', '人民币')
            for c in (payload.get('currency'), (ship.raw or {}).get('currency'))):
        raise ValueError('仅支持人民币')


def shared_parcel(S):
    from sqlalchemy import select, or_
    from sqlalchemy.orm import aliased
    other = aliased(S)
    return select(other.id).where(other.status == 'Confirmed', other.io_id != S.io_id,
        or_(other.o_id == S.o_id, other.q_l_id == S.q_l_id)).correlate(S).exists()


async def replacement_targets(session, items, links, skipped):
    from sqlalchemy import select
    from app.modules.payment.jst_exceptions import zero_evidence
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.outbound_cost import closed_day
    from app.modules.order.jst_order_read import service_kind

    ids = [s.id for group in links.values() for s, _ in group]
    unique = set(await session.scalars(select(S.id).where(
        S.id.in_(ids), S.status == 'Confirmed', ~shared_parcel(S)))) if ids else set()
    targets, groups = {}, {}
    for key, (parent, channel, _, _) in items.items():
        children = {}
        cases = set()
        for ship, p in links.get(parent.id, []):
            check_currency(p, ship)
            case = str(p.get('service_case_id') or '')
            child = str(ship.o_id)
            tracking = str((ship.raw or {}).get('l_id') or '')
            if (ship.id not in unique or not closed_day(ship) or not child.isdecimal()
                    or child in items or child in children or child in targets
                    or not case.isdecimal() or case in cases or str(p.get('service_parent_id')) != key
                    or service_kind(p.get('order_type')) != '补发订单'
                    or service_kind(ship.order_type) != '补发订单' or not zero_evidence(p)
                    or p.get('split_receipt') or ship.pay_amount not in (None, 0)
                    or ship.buyer_paid_amount not in (None, 0)
                    or parent.shop_id != ship.shop_id or ship.shop_id != p.get('shop_id')
                    or (channel == '供销' and (ship.drp_co_id_from != parent.drp_co_id_from
                        or ship.drp_co_id_from != str(p.get('distributor_id') or '')))
                    or not re.fullmatch('[A-Za-z0-9_-]{2,100}', tracking)):
                skipped[key] = '补发关系、零金额或出库凭证不可唯一核实'
                break
            from app.core.timebase import to_business
            day = to_business(ship.io_date).date()
            cases.add(case)
            children[child] = (ship, channel, tracking, day)
        else:
            if children:
                targets.update(children)
                groups[key] = list(children)
    return targets, groups


def business_scope(supply, offline, receipt):
    # 定制转单必须有已验证提交记录。不能仅凭商品名称或报价关联纳入电商零售。
    return (supply == 1) | (offline == 1) | receipt


async def query_originals(ids, reader):
    """指定订单先查聚水潭原单。接口故障、返回串单不能当成查无记录。"""
    if not ids or reader is None:
        return {}
    page = await reader({'o_ids': list(ids), 'page_index': 1, 'page_size': 100})
    rows = page.get('items') if isinstance(page, dict) else None
    if (not isinstance(rows, list) or page.get('has_next') is not False
            or any(not isinstance(row, dict) or 'order_id' not in row for row in rows)):
        raise ValueError('聚水潭原单接口未返回完整页')
    originals = {str(r['order_id']): r for r in rows}
    if len(originals) != len(rows) or not originals.keys() <= set(map(str, ids)):
        raise ValueError('聚水潭原单接口返回不完整或单号不唯一')
    return originals


def custom_quote(order):
    from sqlalchemy import select
    from app.modules.quote.model import QuoteItem
    return select(QuoteItem.id).where(QuoteItem.quote_version_id == order.quote_version_id,
        QuoteItem.inquiry_id.is_not(None)).correlate(order).exists()


def channel_name(supply, customized, verified):
    return '供销' if supply else ('定制' if customized and verified else '线下')


def order_kinds(value):
    return {t.strip() for t in str(value or '').replace('，', ',').split(',') if t.strip()}


def normal_identity(ship, snapshot, live, supply):
    for entry in (snapshot, live or {}):
        if entry.get('status') not in (None, 'Sent') or any(entry.get(k) for k in
                ('payment_conflict', 'invalid_payment_fields', 'replacement_only', 'service_case_id')):
            return False
    for value in (getattr(ship, 'order_type', None), snapshot.get('order_type'), (live or {}).get('order_type')):
        kinds = order_kinds(value)
        if kinds and (('供销Plus' in kinds) != bool(supply)
                      or kinds.intersection({'补发订单', '换货订单', '退货订单', '红冲订单'})):
            return False
    return True


def same_split_receipt(snapshot, live):
    # 只读对比须同时满足原有拆单核验及实时证据一致；不能拿母单的收款分摊。
    from app.modules.shipment.outbound_cost import number
    return (live.get('is_split') and live.get('status') == 'Sent'
            and live.get('order_type') == snapshot.get('order_type') == '普通订单,供销Plus'
            and all(snapshot.get(k) and snapshot[k] == live.get(k)
                    for k in ('source_group', 'split_receipt', 'split_tracking', 'paid_at'))
            and all(number(snapshot.get(k)) is not None
                    and number(snapshot.get(k)) == number(live.get(k)) for k in ('amount', 'paid_amount'))
            and not any(live.get(k) for k in ('is_merge', 'original_order_id', 'merged_split',
                        'service_parent_id', 'service_case_id', 'replacement_only', 'payment_conflict', 'sales_review')))


NO_LOGISTICS_KIND = 'no_logistics_profit_review'


def no_logistics(ship, p):
    from app.modules.shipment.outbound_cost import number
    raw = ship.raw or {}
    amount = number(p.get('amount'))
    return bool(raw.get('logistics_company') == '无需物流' and not raw.get('l_id')
        and ship.status == 'Confirmed' and ship.order_type in ('普通订单','普通订单,供销Plus')
        and p.get('status') == 'Sent' and not any(p.get(k) for k in (
            'is_split','is_merge','split_receipt','original_order_id','service_parent_id',
            'service_case_id','sales_review','unsupported_currency','payment_conflict'))
        and amount and amount == number(ship.pay_amount) and raw.get('items'))


def evidence_kind(ship):
    if getattr(ship, '_by_oid', False):
        return NO_LOGISTICS_KIND
    return SAMPLE_KIND if getattr(ship, '_zero_sample', False) else KIND


async def scope(session, ids, *, skipped, originals=None):
    from sqlalchemy import select
    from app.modules.shipment.model import JstShipment as S
    from app.modules.order.jst_order_store import JstOrder as O, offline_flag, supply_flag, quote_submission_filter
    from app.modules.shipment.service import _board_filters, daily_fee_ids
    from app.modules.shipment.outbound_cost import closed_day
    from app.modules.analytics.profit_source import paid_sample_sale

    shared = shared_parcel(S)
    custom = custom_quote(O)
    receipt = quote_submission_filter(S.o_id)
    rows = (await session.execute(select(S,O.payload,S.q_l_id,supply_flag(),custom,receipt)
        .outerjoin(O,O.order_id==S.o_id).where(S.o_id.in_(ids),S.status=='Confirmed',
        *_board_filters(None),~shared,business_scope(supply_flag(),offline_flag(),receipt)))).all()
    fees = await daily_fee_ids(session,[r[0] for r in rows]) if rows else set()
    split_ids = [ship.o_id for ship, p, _, supply, _, _ in rows if supply and p
                 and p.get('is_split') and p.get('split_receipt') and not p.get('is_merge')]
    verified_split = set()
    if split_ids:
        from profit_split import verified_splits
        verified_split = await verified_splits(session, split_ids)
    untracked = {str(s.o_id) for s,p,tr,*_ in rows if not tr and p and no_logistics(s,p)}
    if untracked:
        from app.modules.integration.model import ExternalRecord as E
        untracked.difference_update(await session.scalars(select(E.order_key).where(
            E.system_type=='jushuitan', E.object_type=='order_after_sale', E.order_key.in_(untracked))))
    result = {}
    for ship,p,tracking,supply,customized,verified in rows:
        key = str(ship.o_id)
        live = (originals or {}).get(key)
        split_ok = key in verified_split
        if not p:
            if not live or not supply or '供销Plus' not in (live.get('order_type') or '').split(','):
                skipped[key] = '缺少可核实的原单'
                continue
            # 只补查询线索。CRM 侧仍按实际已保存的数据核算。
            p = live
        try:
            check_currency(p, ship)
            if live:
                check_currency(live, ship)
        except ValueError:
            skipped[key] = '仅支持人民币'
            continue
        if not normal_identity(ship, p, live, supply):
            skipped[key] = '原单与出库渠道、售后类型或收款状态需核实'
            continue
        if split_ok and originals is not None and not live:
            skipped[key] = '拆单缺实时原单凭证'
            continue
        if live:
            if split_ok and not same_split_receipt(p, live):
                skipped[key] = '拆单收款或运单与实时原单不一致'
                continue
            if (live.get('status') != 'Sent' or live.get('shop_id') != ship.shop_id
                    or (supply and str(live.get('distributor_id') or '') != ship.drp_co_id_from)
                    or (not split_ok and any(live.get(k) for k in ('is_merge', 'is_split', 'service_parent_id',
                                                 'original_order_id', 'merged_split', 'split_receipt')))):
                skipped[key] = '实时原单与出库身份或状态无法核实'
                continue
        if ship.id in fees:
            skipped[key] = '日发快递费单'
        elif not closed_day(ship):
            skipped[key] = '出库日期缺失或当日未结束'
        elif not ship.shop_id or ship.shop_id != p.get('shop_id'):
            skipped[key] = '店铺无法核实'
        elif supply and (not ship.drp_co_id_from or ship.drp_co_id_from != str(p.get('distributor_id') or '')):
            skipped[key] = '分销商无法核实'
        elif p.get('is_merge') or p.get('merged_split'):
            skipped[key] = '合单或先合后拆，需核对原始订单和收款归属'
        elif p.get('service_parent_id') or p.get('replacement_only') or p.get('service_case_id'):
            skipped[key] = '售后单需核对原单及售后凭证'
        elif p.get('original_order_id') or (not split_ok and (p.get('split_receipt') or p.get('is_split'))):
            skipped[key] = '拆合单缺独立收款或唯一出库凭证'
        elif key not in untracked and not re.fullmatch('[A-Za-z0-9_-]{2,100}', tracking or ''):
            skipped[key] = '缺有效运单'
        if key in skipped:
            continue
        from app.core.timebase import to_business
        day = to_business(ship.io_date).date()
        channel = channel_name(supply, customized, verified)
        ship._by_oid = key in untracked
        ship._sample_freight = sample_freight(ship, p) if channel == '线下' else None
        ship._paid_sample = paid_sample_sale(ship, p) if channel == '线下' else None
        if live and ship._paid_sample is not None and ship._paid_sample != paid_sample_sale(ship, live):
            ship._paid_sample = None
        ship._zero_sample = channel == '线下' and zero_sample(ship, p) and (
            not live or zero_sample(ship, live))
        result[key] = (ship, channel, tracking, day)
    return result


def lookup_batches(missing, parent_days):
    ordinary = {}
    for key, item in missing.items():
        if getattr(item[0], '_by_oid', False):
            day = str(item[3])
            yield dict(start=day, end=day, byOid=True, orders=[dict(oid=key, offline=item[1]!='供销')])
        else:
            ordinary[key] = item
    missing = ordinary
    # 一起筛选原单和补发运单时，聚胜算可能只显示一张合计单。
    yield from batches({key: item for key, item in missing.items() if key not in parent_days})
    for key, item in missing.items():
        if key not in parent_days:
            continue
        batch = next(batches({key: item}))
        parent_day, child_day = parent_days[key], item[3]
        # 聚胜算可能沿用原单付款日。仅扩大查询时间窗，保留原始支付字段。
        if abs((child_day - parent_day).days) <= 30:
            batch.update(start=str(min(parent_day, child_day)), end=str(max(parent_day, child_day)))
        yield batch


SAMPLE_KIND = 'zero_sample_profit_review'


def zero_sample(ship, p):
    from app.modules.shipment.outbound_cost import number
    raw = ship.raw or {}
    lines = p.get('verification_lines') or []
    if (getattr(ship,'order_type',None) != '普通订单' or raw.get('items') != [] or len(lines) != 1
            or p.get('status') != 'Sent' or p.get('payment_conflict') or p.get('unsupported_currency')
            or not isinstance(lines[0], dict)):
        return False
    line = lines[0]
    return (line.get('sku') == 'GSYP' and line.get('type') == 'no_deliver'
            and (number(line.get('qty')) or 0) > 0
            and all(number(x) == 0 for x in (line.get('price'), line.get('amount'),
                p.get('amount'), p.get('paid_amount'), raw.get('pay_amount')))
            and all(x is None or number(x) == 0 for x in
                (p.get('freight'), raw.get('freight'), raw.get('buyer_paid_amount'))))


def sample_freight(ship, p):
    from app.modules.shipment.outbound_cost import number
    raw = ship.raw or {}
    if (getattr(ship,'order_type',None) != '普通订单' or raw.get('items') != []
            or p.get('status') != 'Sent' or p.get('payment_conflict') or p.get('unsupported_currency')):
        return None
    lines = p.get('verification_lines') or []
    if len(lines) != 1:
        return None
    line = lines[0]
    if (line.get('sku') != 'GSYP' or line.get('type') != 'no_deliver'
            or number(line.get('qty')) != 1 or number(line.get('price')) != 0
            or number(line.get('amount')) != 0):
        return None
    fee = number(p.get('freight'))
    if fee and fee == number(p.get('amount')) == number(p.get('paid_amount')) == number(raw.get('freight')) == number(raw.get('pay_amount')):
        return fee


def live_report(raw, target, require_cost):
    from app.modules.shipment.outbound_cost import number
    ship, channel, _, _ = target
    row = review(raw, offline=channel != '供销', cost_only=require_cost)
    if row['reversal']:
        raise ValueError('红冲单需与原记录合并核实')
    quantities = [number(i.get('qty')) for i in (ship.raw or {}).get('items') or []]
    if not quantities:
        from app.modules.analytics.profit_source import paid_sample_report
        if (not require_cost and channel == '线下'
                and paid_sample_report(ship, row, getattr(ship, '_paid_sample', None))
                and not any(Decimal(v) for v in row['checks'].values())):
            return dict(row, paidSample=True)
        if (not require_cost and channel == '线下' and getattr(ship, '_zero_sample', False)
                and row['type'] == '普通订单' and all(number(row[k]) == 0 for k in (
                    'netSales','gross','salesCost','shippedQty','shippedCost','returnedQty',
                    'returnedCost','refund','refundCost','preRefund','postRefund','adjustment',
                    'freightIncome','manualCost','goodsCost','otherCost','classifiedCost'))):
            return dict(row, zeroSample=True)
        fee = getattr(ship, '_sample_freight', None)
        if (fee and channel == '线下' and row['type'] == '普通订单'
                and number(row['netSales']) == number(row['gross']) == number(row['freightIncome']) == fee
                and all(number(row[k]) == 0 for k in ('shippedQty','shippedCost','salesCost','returnedQty','returnedCost','refund','adjustment','manualCost'))):
            return dict(row, freightOnly=True)
        raise ValueError('缺出库商品明细')
    if not all(quantities) or number(row['shippedQty']) is None:
        raise ValueError('缺有效实发数量')
    if number(row['shippedQty']) != sum(quantities):
        raise ValueError('实发数量不一致')
    kinds = {'普通订单', '补发订单', '换货订单', '退货订单', '红冲订单'}
    expected = kinds.intersection(order_kinds(ship.order_type))
    if len(expected) != 1 or expected != kinds.intersection(order_kinds(row['type'])):
        raise ValueError('出库与报表订单类型不一致')
    if getattr(ship, '_by_oid', False):
        from app.modules.analytics.return_cost import outbound_total
        cost = outbound_total(ship)
        amount = number(ship.pay_amount)
        if (require_cost or not amount or not cost or row['oid'] != str(ship.o_id)
                or order_kinds(ship.order_type) != order_kinds(row['type'])
                or number(row['netSales']) != amount
                or number(row['salesCost']) != cost or number(row['shippedCost']) != cost
                or Decimal(row['gross']) != amount - cost
                or any(number(row[k]) != 0 for k in ('refund','returnedQty','returnedCost',
                    'manualCost','adjustment','refundCost','preRefund','postRefund'))):
            raise ValueError('无需物流报表与出库不一致')
        return dict(row, noLogistics=True)
    return row


def report_issue(raw, fallback, key):
    if '红冲订单' in order_kinds(raw.get('type')):
        return '红冲单需与原记录合并核实 ' + key
    return fallback + ' ' + key


REPORT_PAUSED = '聚胜算查询失败，需重新核实'


async def reports(session, targets, fetch, *, require_cost=False, parent_days=None):
    from sqlalchemy import select
    from app.modules.integration.model import ExternalRecord as E
    saved = {}
    if targets:
        # 沿用供销利润任务的七天有效期。原单、出库或售后更新后重新取证。
        from sqlalchemy.orm import aliased
        from app.modules.order.jst_order_store import JstOrder
        after = aliased(E)
        changed = select(after.id).where(after.system_type == 'jushuitan',
            after.object_type == 'order_after_sale', after.order_key == E.external_id,
            after.last_seen_at > E.last_seen_at).correlate(E).exists()
        from sqlalchemy import String, cast
        from app.modules.shipment.model import JstShipment
        records = await session.scalars(select(E).join(JstOrder, cast(JstOrder.order_id, String) == E.external_id)
            .join(JstShipment, JstShipment.o_id == JstOrder.order_id)
            .where(E.system_type == 'jushuitan', E.object_type.in_([KIND, SAMPLE_KIND, NO_LOGISTICS_KIND]), E.currency == 'CNY',
                   JstShipment.status == 'Confirmed', E.last_seen_at >= JstShipment.updated_at,
                   E.external_id.in_(list(targets)), E.last_seen_at >= datetime.now(UTC) - timedelta(days=7),
                   E.last_seen_at >= JstOrder.synced_at, ~changed))
        saved = {(e.external_id, e.shop_id): e for e in records
                 if getattr(e,'object_type',KIND) == evidence_kind(targets[e.external_id][0])}

    checked_rows, sources, invalid = {}, {}, {}
    for key, (ship, channel, _, day) in targets.items():
        entry = saved.get((key, ship.shop_id))
        if not entry:
            continue
        value = entry.payload or {}
        if (not isinstance(value, dict) or value.get('outbound') != str(ship.io_id) or value.get('shipmentDay') != str(day)
                or value.get('oid') != key):
            continue
        try:
            raw = {k: value.get(k) for k in FIELDS | (SUBSIDIES & value.keys()) | {'oid', 'ref', 'type'}}
            checked_rows[key] = live_report(raw, targets[key], require_cost)
            sources[key] = str(entry.last_seen_at)
        except (ValueError, TypeError):
            invalid[key] = report_issue(raw, '已存报表校验失败', key)

    if fetch:
        missing_reports = {key: item for key, item in targets.items() if key not in checked_rows}
        retries = 6
        deadline = monotonic() + 90
        for group in lookup_batches(missing_reports, parent_days or {}):
            for entry in group['orders']:
                entry['offline'] = targets[entry['oid']][1] != '供销'
            pending = deque([group])
            while pending:
                batch = pending.popleft()
                orders = batch['orders']
                keys = {entry['oid'] for entry in orders}
                if batch is not group:
                    # 限制额外浏览器启动次数与窗口，不占用原单及关联补发的首次查询。
                    if not retries or monotonic() >= deadline:
                        invalid.update(dict.fromkeys(keys, '聚胜算拆分查询超限，待重查'))
                        continue
                    retries -= 1
                try:
                    rows = fetch(batch)
                except (subprocess.SubprocessError, json.JSONDecodeError, OSError, RuntimeError):
                    for key in missing_reports.keys() - checked_rows.keys():
                        invalid.setdefault(key, REPORT_PAUSED + ' ' + key)
                    for key in keys:
                        invalid[key] = REPORT_PAUSED + ' ' + key
                    return checked_rows, sources, invalid
                if not complete_batch(rows, keys):
                    # 可能是多张运单合计到一个单号，返回的行也必须重新取证。
                    if len(orders) == 1:
                        invalid.update(dict.fromkeys(keys, '未唯一匹配聚胜算明细'))
                    else:
                        mid = len(orders) // 2
                        pending.extend(dict(batch, orders=part) for part in (orders[:mid], orders[mid:]))
                    continue
                for raw in rows:
                    key = raw['oid']
                    try:
                        checked_rows[key] = live_report(raw, targets[key], require_cost)
                        sources[key] = '实时'
                        invalid.pop(key, None)
                    except (ValueError, TypeError):
                        invalid[key] = report_issue(raw, '报表金额、类型或实发数量未核实', key)

    return checked_rows, sources, invalid


async def reconcile(session, ids, fetch=None, *, skipped=None, reader=None):
    from sqlalchemy import select
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.analytics.customer_margin import shipment_costs
    from app.modules.shipment.service import _board_amounts
    live_requested = bool(ids and reader)
    originals = await query_originals(ids, reader)
    if not ids:
        # 最近凭证仅用于选单。原单及补发均在 reports 中重新核验时效。
        records = (await session.scalars(select(E.external_id).where(E.system_type=='jushuitan',
            E.object_type==KIND,E.currency=='CNY').order_by(E.last_seen_at.desc(),E.id.desc()).limit(2000))).all()
        ids = [int(key) for key in records]
    if skipped is None:
        skipped = {}
    items = await scope(session, ids, skipped=skipped, originals=originals if live_requested else None)
    for oid in ids:
        if str(oid) not in items:
            skipped.setdefault(str(oid), '超出业务范围或缺少唯一可核对的订单凭证')

    ships = [v[0] for v in items.values()]
    if not ships:
        return []
    net,first,refunds = await _board_amounts(session,ships)
    links = {}
    costs,_,personal = await shipment_costs(session, ships, service_links=links)
    extras, groups = await replacement_targets(session, items, links, skipped)
    targets = {k: v for k, v in items.items() if k not in skipped}
    targets.update(extras)
    for child in extras:
        skipped.pop(child, None)

    parent_days = {child: items[root][3] for root, children in groups.items() for child in children}
    checked_rows, sources, invalid = await reports(session, targets, fetch, parent_days=parent_days)
    results = []
    for key, (ship, channel, _, _) in items.items():
        if key in skipped:
            continue
        if first.get(ship.o_id)!=ship.id:
            skipped[key] = '非首批计入订单'
            continue
        keys = [key, *groups.get(key, [])]
        missing = [k for k in keys if k not in checked_rows]
        if missing:
            reason = '未唯一匹配聚胜算明细 ' if fetch else '缺有效已存凭证 '
            skipped[key] = invalid.get(missing[0], reason + ','.join(missing))
            continue
        try:
            data = compare_group([checked_rows[k] for k in keys], net.get(ship.id),
                                 costs.get(ship.id), refunds.get(ship.id, Decimal(0)))
        except ValueError as exc:
            skipped[key] = str(exc)
            continue
        for detail in data['evidence']:
            oid = detail['oid']
            detail.update(source=sources[oid], outbound=str(targets[oid][0].io_id))
        if key in originals:
            # 原单应付不代表实付，也不能替代聚胜算扣退净额。
            data['originalDue'] = originals[key].get('amount')
        if ship.id in personal:
            data['personalCost'] = personal[ship.id][0]
        results.append(dict(oid=key,channel=channel,outbound=str(ship.io_id),
                            customer_id=ship.customer_id,owner_id=ship.sales_owner_id,
                            source=sources[key],**data))
    return results


def web(batch):
    from run import OWNER
    script = Path(__file__).resolve().with_name('supply_profit.cjs')
    result = subprocess.run(['runuser','-u',OWNER,'--','env','HOME=/var/lib/crm-jst-browser',
        '/usr/bin/node',str(script)],input=json.dumps(batch),text=True,capture_output=True,
        check=True,timeout=75)
    return json.loads(result.stdout)


def summary(rows, skipped):
    # 只对同一渠道中两侧都有值的指标累计差额，缺值不当零。
    by_channel = {}
    with localcontext() as ctx:
        ctx.prec = 40
        for row in rows:
            metrics = by_channel.setdefault(row['channel'], {})
            for field, value in row['delta'].items():
                metric = metrics.setdefault(field, dict(compared=0, missing=0, delta=None))
                if value is None:
                    metric['missing'] += 1
                else:
                    metric['compared'] += 1
                    metric['delta'] = (metric['delta'] or Decimal(0)) + Decimal(value)
    return dict(matchedGroups=len(rows), unmatched=len(skipped),
                statuses=Counter(r['status'] for r in rows), byChannel=by_channel,
                reportCostGapGroups=sum(any(e.get('costDelta') is not None and Decimal(e['costDelta']) != 0
                                            for e in r.get('evidence', [])) for r in rows),
                withConflicts=sum(bool(r.get('conflicts')) for r in rows),
                conflictsWithMissing=sum(bool(r.get('conflicts') and r.get('missing')) for r in rows))


# 仅盘点可复用的聚胜算金额，不把预估运费当实际账单，也不改 CRM。
DIRECT_FIELDS = CORE + ('shippedCost', 'returnedCost', 'estimatedFreight', 'freightIncome', 'adjustment')


def shipment_period(S, start, end):
    """已结束的北京发货日，使用 UTC 半开区间，保留 io_date 索引。"""
    from app.core.timebase import business_day_start, today_business
    if start > end or end >= today_business():
        raise ValueError('仅可核对已结束的发货日')
    stop = end + timedelta(days=1)
    return (S.io_date >= business_day_start(start.year, start.month, start.day),
            S.io_date < business_day_start(stop.year, stop.month, stop.day))


async def expected_orders(session, start, end):
    from sqlalchemy import select
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.service import _board_filters
    from app.modules.order.jst_order_store import (
        JstOrder as O, daily_fee_flag, offline_flag, quote_submission_filter, supply_flag)

    receipt = quote_submission_filter(S.o_id)
    period = shipment_period(S, start, end)
    stmt = (select(S.o_id, supply_flag(), custom_quote(O), receipt, shared_parcel(S))
            .outerjoin(O, O.order_id == S.o_id)
            .where(S.status == 'Confirmed', S.o_id > 0, *period, *_board_filters(None),
                   business_scope(supply_flag(), offline_flag(), receipt), daily_fee_flag() == 0))
    channels, ambiguous = {}, set()
    for oid, supply, custom, verified, shared in await session.execute(stmt):
        key = str(oid)
        if shared or key in channels:
            ambiguous.add(key)
        if supply or key not in channels:
            channels[key] = channel_name(supply, custom, verified)
    return channels, ambiguous



def coverage_stats(channels, rows, skipped):
    by_channel = {}
    for channel in sorted(set(channels.values())):
        by_channel[channel] = dict(expected=0, matched=0, reasons=Counter(),
            fields={k: dict(available=0, missing=0, reportTotal=None) for k in DIRECT_FIELDS})
    matched = {row['oid']: row for row in rows}
    if len(matched) != len(rows) or not matched.keys() <= channels.keys():
        raise ValueError('覆盖统计订单重复或超出期间范围')
    with localcontext() as ctx:
        ctx.prec = 40
        for key, channel in channels.items():
            group = by_channel[channel]
            group['expected'] += 1
            row = matched.get(key)
            if row is None:
                reason = skipped.get(key, '未匹配')
                group['reasons'][reason.split(' ', 1)[0]] += 1
                continue
            group['matched'] += 1
            for field, metric in group['fields'].items():
                # 一组含原单和全部免费补发。任一行缺失都不把部分和值报成整单金额。
                values = [entry[field] for entry in row['evidence']]
                if not values or None in values:
                    continue
                metric['available'] += 1
                metric['reportTotal'] = (metric['reportTotal'] or Decimal(0)) + sum(map(Decimal, values))
                if field in CORE and row['crm'][field] is None:
                    metric['crmMissing'] = metric.get('crmMissing', 0) + 1
    for group in by_channel.values():
        for metric in group['fields'].values():
            metric['missing'] = group['expected'] - metric['available']
    return dict(expected=len(channels), matched=len(rows), byChannel=by_channel,
                comparison=summary(rows, skipped))


def split_case_reason(events):
    # 只解释拦截原因。待确认退货不能据此认定已退款，已确认补发也不说明成本为零。
    pending = any(status == 'WaitConfirm' and kind in ('普通退货', '拒收退货')
                  for kind, status in events)
    replaced = ('补发', 'Confirmed') in events
    if pending and replaced:
        return '退货待确认且有已确认补发'
    if pending:
        return '退货待确认'
    if replaced:
        return '已确认补发且另有售后' if len(events) > 1 else '已确认补发'
    return '其他售后记录' if events else '需核对收款、运单或母子单'


async def split_case_counts(session, channels, skipped):
    from collections import defaultdict
    from sqlalchemy import select
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.order.jst_after_sales import SYSTEM, KIND

    keys = [k for k, label in skipped.items() if channels.get(k) == '供销'
            and label == '拆合单缺独立收款或唯一出库凭证']
    counts = Counter()
    for offset in range(0, len(keys), 500):
        batch = keys[offset:offset+500]
        cases = defaultdict(set)
        for key, payload in await session.execute(select(E.order_key, E.payload).where(
                E.system_type == SYSTEM, E.object_type == KIND, E.order_key.in_(batch))):
            data = payload if isinstance(payload, dict) else {}
            cases[key].add((str(data.get('type')), str(data.get('status'))))
        counts.update(split_case_reason(cases[k]) for k in batch)
    return counts


async def coverage(session, start, end):
    channels, ambiguous = await expected_orders(session, start, end)
    skipped = {k: '多批出库或共用运单' for k in ambiguous}
    ids = [int(k) for k in channels if k not in ambiguous]
    rows = []
    for pos in range(0, len(ids), 500):
        batch = await reconcile(session, ids[pos:pos+500], skipped=skipped)
        rows.extend(batch)
    # 已有应付、实付凭证时，仍缺的是原单关系。不要重复导出付款或拿它推算毛利。
    missing = [int(k) for k, reason in skipped.items()
               if channels.get(k) == '供销' and reason == '缺少可核实的原单']
    original_gaps = Counter()
    if missing:
        from app.modules.order.jst_paid import exported_supply_totals
        for pos in range(0, len(missing), 500):
            keys = set(missing[pos:pos+500])
            totals = await exported_supply_totals(session, keys)
            for oid in keys:
                if oid not in totals:
                    original_gaps['缺原单及有效付款导出凭证'] += 1
                elif totals[oid][1] is None:
                    original_gaps['已有实付，缺应付及原单'] += 1
                else:
                    original_gaps['已有应付及实付，仍缺原单'] += 1
    return dict(start=start, end=end, basis='北京时间实际发货日，已确认业务出库，按内部单号去重，仅查已存凭证',
                supplyOriginalGaps=original_gaps,
                supplySplitReview=await split_case_counts(session, channels, skipped),
                **coverage_stats(channels, rows, skipped), unmatched=skipped)


def shipment_signature(items):
    from app.modules.shipment.outbound_cost import number
    result = {}
    for item in items:
        key = str(item.get('ioi_id') or '')
        qty = number(item.get('qty'))
        if not key or key in result or not item.get('sku_id') or not qty:
            return None
        result[key] = (item['sku_id'], qty)
    return result or None


PARTS_PENDING = '漏发配件网页为零，实际成本待核'


def parts_evidence(ship, cached):
    return dict(oid=str(ship.o_id), outbound=str(ship.io_id), source='聚水潭订单网页',
                reportedCost='0', shippedCost=None, cached=cached)


async def cost_probe(session, ids, outbound_reader, order_reader, fetch, erp_fetch=None):
    """只查供销实发成本。按出库核对，不将补发或退货计为另一笔销售。"""
    from sqlalchemy import select
    from app.modules.order.jst_order_store import JstOrder as O, supply_flag, daily_fee_flag
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.outbound_cost import closed_day, number, zero_cost_sale
    from app.core.timebase import to_business

    query = (select(S, O.payload, O.ordered_at, shared_parcel(S))
             .outerjoin(O, O.order_id == S.o_id)
             .where(S.o_id.in_(ids), S.status == 'Confirmed', supply_flag() == 1, daily_fee_flag() == 0))
    rows = list(await session.execute(query))
    counts = Counter(s.o_id for s, *_ in rows)
    skipped = {str(i): '无唯一已确认供销出库' for i in ids if counts[i] != 1}
    def accepted_currency(data, ship):
        try:
            check_currency(data, ship)
            return True
        except ValueError:
            if len(ids) == 1:
                raise
            skipped[str(ship.o_id)] = '仅支持人民币'
            return False

    candidates = {}
    for ship, snapshot, ordered, shared in rows:
        key = str(ship.o_id)
        if key in skipped:
            continue
        if not accepted_currency(snapshot or {}, ship):
            continue
        if not closed_day(ship):
            skipped[key] = '出库日尚未结束或缺日期'
            continue
        candidates[ship.io_id] = (ship, snapshot or {}, ordered, shared)

    results, pending, live = {}, {}, {}
    evidence = []
    if candidates and outbound_reader:
        page = await outbound_reader(dict(io_ids=sorted(candidates), page_index=1))
        records = page['records']
        live = {int(row['io_id']): row for row in records}
        if (page.get('page') != 1 or page.get('has_next') is not False
                or len(records) != len(live) or not live.keys() <= candidates.keys()):
            raise ValueError('出库接口分页不完整、单号重复或超出范围')
    for io, (ship, snapshot, ordered, shared) in candidates.items():
        key = str(ship.o_id)
        raw = ship.raw or {}
        items = raw.get('items') or []
        signature = shipment_signature(items)
        row = live.get(io)
        if not signature or not ship.shop_id:
            skipped[key] = '缺出库行标识或数量'
            continue
        if row:
            if not accepted_currency(row, ship):
                continue
            lines = row.get('items') or []
            if (row.get('status') != 'Confirmed' or str(row.get('o_id')) != key
                    or str(row.get('shop_id')) != ship.shop_id or shipment_signature(lines) != signature
                    or (row.get('drp_co_id_from') is not None
                        and str(row['drp_co_id_from']) != str(ship.drp_co_id_from))
                    or (row.get('order_type') and order_kinds(row['order_type']) != order_kinds(ship.order_type))
                    or (row.get('l_id') and row['l_id'] != raw.get('l_id'))):
                skipped[key] = '出库接口与本地订单、店铺或商品行不一致'
                continue
        else:
            lines = items
        qty = sum(q for _, q in signature.values())
        detail = dict(oid=key, outbound=str(io), shippedQty=str(qty))
        if all(number(i.get('cost_price')) and not zero_cost_sale(i) for i in lines):
            with localcontext() as ctx:
                ctx.prec = 40
                total = sum(number(i['qty']) * number(i['cost_price']) for i in lines)
            if total > 0:
                results[key] = dict(detail, shippedCost=str(total), source='聚水潭出库接口' if row else '出库快照')
                continue
        if shared or not re.fullmatch('[A-Za-z0-9_-]{2,100}', str(raw.get('l_id') or '')):
            skipped[key] = '缺唯一运单，不能按报表补查'
            continue
        pending[key] = (ship, snapshot, ordered, detail)

    def finish(paused=False):
        if paused:
            for key in pending.keys() - results.keys():
                skipped.setdefault(key, '核查暂停，待重查')
        return dict(requested=len(ids), sources=Counter(r['source'] for r in results.values()),
                    matched=list(results.values()), unmatched=skipped, pendingEvidence=evidence, paused=paused)

    try:
        originals = await query_originals([int(k) for k in pending], order_reader)
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        return finish(paused=True)
    # 供销订单接口可能查不到原单，出库单也没有线上单号。仅用于实发成本复核，
    # 按内部单号和独立应付凭证核实网页公式，不按商品或相同金额推断订单关系。
    if erp_fetch:
        from app.modules.order.jst_paid import exported_supply_totals
        from app.modules.shipment.outbound_cost import verified_web_costs, pending_parts_zero
        missing = {int(k) for k, (ship, snap, _, _) in pending.items()
                   if not snap and k not in originals and ship.drp_co_id_from
                   and ship.order_type in ('普通订单,供销Plus', '补发订单,供销Plus')}
        totals = await exported_supply_totals(session, missing) if missing else {}
        expected = {k: due for k, (_, due) in totals.items() if due is not None}
        if expected:
            try:
                proofs = verified_web_costs(erp_fetch(sorted(expected)), expected)
            except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
                return finish(paused=True)
            for oid in expected:
                key = str(oid)
                ship, _, _, detail = pending.pop(key)
                amount = proofs.get(oid)
                if amount is None:
                    skipped[key] = '网页成本公式或应付未核实'
                elif pending_parts_zero(ship.raw, amount):
                    evidence.append(parts_evidence(ship, False))
                    skipped[key] = PARTS_PENDING
                elif not amount:
                    skipped[key] = '网页零成本待核'
                else:
                    results[key] = dict(detail, shippedCost=str(amount), source='聚水潭订单网页')
    targets = {}
    for key, (ship, snapshot, ordered, _) in pending.items():
        p = originals.get(key, snapshot)
        if not accepted_currency(p, ship):
            continue
        types = order_kinds(p.get('order_type'))
        replacement = '补发订单' in types
        if (p.get('status') != 'Sent' or '供销Plus' not in types
                or types.intersection({'换货订单', '退货订单', '红冲订单'})
                or replacement != ('补发订单' in (ship.order_type or ''))
                or (replacement and not (p.get('service_parent_id') and p.get('service_case_id')))
                or ship.shop_id != p.get('shop_id') or not ship.drp_co_id_from
                or ship.drp_co_id_from != str(p.get('distributor_id') or '')
                or any(p.get(k) for k in ('is_split', 'is_merge', 'original_order_id', 'merged_split', 'split_receipt'))):
            skipped[key] = '原单、分销商或补发关系无法核实'
            continue
        if not ship.io_date:
            skipped[key] = '缺出库日期'
            continue
        day = to_business(ship.io_date).date()
        targets[key] = (ship, '供销', str(ship.raw['l_id']), day)

    try:
        checked, sources, invalid = await reports(session, targets, fetch, require_cost=True)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return finish(paused=True)
    for key in targets:
        ship, _, _, detail = pending[key]
        proof = checked.get(key)
        if not proof:
            skipped[key] = invalid.get(key, '未唯一匹配聚胜算明细' if fetch else '缺有效已存聚胜算凭证')
        elif proof['reversal'] or ('补发订单' in proof['type'].split(',')) != ('补发订单' in (ship.order_type or '')):
            skipped[key] = '红冲或报表订单类型冲突'
        elif number(proof['shippedQty']) != Decimal(detail['shippedQty']):
            skipped[key] = '聚胜算实发数量缺失或不一致'
        elif not number(proof['shippedCost']):
            skipped[key] = '实发成本缺失、为零或异常'
        else:
            results[key] = dict(detail, shippedCost=proof['shippedCost'], returnedCost=proof['returnedCost'],
                                salesCost=proof['salesCost'], source='聚胜算', captured=sources[key])
    return finish(paused=any(reason.startswith(REPORT_PAUSED) for reason in invalid.values()))


async def cost_gaps(session, start, end, outbound_reader=None, order_reader=None, fetch=None, erp_fetch=None):
    """供销实发成本缺口。按出库日查已结束的业务日，不写库或定时任务队列。"""
    from sqlalchemy import select
    from app.core.timebase import business_day_start, today_business
    from app.modules.order.jst_order_store import JstOrder as O, supply_flag
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.outbound_cost import (
        fee_codes, needs_cost, number, pending_parts_zero, quality_parts_only, web_totals, free_missing_parts)

    if end >= today_business() or start > end:
        raise ValueError('仅可核对已结束的出库日')
    stop = end + timedelta(days=1)
    stmt = (select(S).outerjoin(O, O.order_id == S.o_id)
            .where(S.status == 'Confirmed', S.o_id > 0, supply_flag() == 1,
                   S.io_date >= business_day_start(start.year, start.month, start.day),
                   S.io_date < business_day_start(stop.year, stop.month, stop.day)))
    codes = await fee_codes(session)
    excluded, counts = Counter(), Counter()
    gaps, skipped, matches = {}, {}, []
    evidence = []
    last = scanned = 0
    while True:
        ships = list(await session.scalars(stmt.where(S.id > last).order_by(S.id).limit(500)))
        if not ships:
            break
        last = ships[-1].id
        scanned += len(ships)
        verified = await web_totals(session, ships)
        free = await free_missing_parts(session, ships)
        for ship in ships:
            key = str(ship.o_id)
            counts[key] += 1
            raw = ship.raw or {}
            try:
                check_currency({}, ship)
            except ValueError:
                excluded['仅支持人民币'] += 1
                continue
            if not raw.get('items'):
                excluded['缺出库明细'] += 1
                continue
            if quality_parts_only(raw) and all(number(i.get('cost_price')) == 0 for i in raw['items']):
                excluded['质量补件零成本'] += 1
                continue
            if ship.id in free:
                excluded['免费漏发配件无新增商品成本'] += 1
                continue
            if pending_parts_zero(raw, verified.get(ship.id)):
                # 已有网页凭证，不再重复抓取。实际成本仍缺失。
                evidence.append(parts_evidence(ship, True))
                skipped[key] = PARTS_PENDING
            elif not needs_cost(raw, codes) or verified.get(ship.id) is not None:
                continue
            kind = ship.order_type or ''
            category = '补发' if '补发订单' in kind else '普通'
            if '换货' in kind or '退货' in kind:
                category = '其他售后'
                skipped[key] = '换退货需关联原单核实'
            gaps[key] = (category, str(ship.io_id))
        if len(ships) < 500:
            break

    for key in gaps:
        if counts[key] > 1:
            skipped[key] = '多批出库，不能按单号直接取成本'
    ids = [int(k) for k in gaps if k not in skipped]
    for offset in range(0, len(ids), 25):
        batch = ids[offset:offset + 25]
        try:
            result = await cost_probe(session, batch, outbound_reader, order_reader, fetch, erp_fetch)
        except (RuntimeError, subprocess.TimeoutExpired, subprocess.CalledProcessError):
            # 资源检查或网页子进程失败时停止续查，保留已完成批次，不输出命令参数。
            skipped.update({str(k): '核查暂停，待重查' for k in ids[offset:]})
            break
        except (TimeoutError, OSError, ValueError) as exc:
            # 请求失败不代表接口无数据，不能转网页。保留其他批次的正常结果。
            skipped.update({str(k): f'本批核验失败，待重查（{type(exc).__name__}）' for k in batch})
            continue
        skipped.update(result['unmatched'])
        evidence.extend(result.get('pendingEvidence', []))
        for row in result['matched']:
            key = row['oid']
            if row['outbound'] != gaps[key][1]:
                skipped[key] = '出库单已变化，需重新盘点'
                continue
            matches.append(dict(row, category=gaps[key][0]))
        if result.get('paused'):
            skipped.update({str(k): '核查暂停，待重查' for k in ids[offset + len(batch):]})
            break
    by_type = {}
    for category, _ in gaps.values():
        group = by_type.setdefault(category, dict(missing=0, matched=0, shippedCost=None))
        group['missing'] += 1
    with localcontext() as ctx:
        ctx.prec = 40
        for row in matches:
            group = by_type[row['category']]
            group['matched'] += 1
            group['shippedCost'] = (group['shippedCost'] or Decimal(0)) + Decimal(row['shippedCost'])
    return dict(start=start, end=end, basis='供销确认出库日，按内部单号去重，仅查实发成本',
                live=outbound_reader is not None, scannedShipments=scanned, excluded=excluded,
                missingOrders=len(gaps), matchedOrders=len(matches), byType=by_type,
                sources=Counter(r['source'] for r in matches), matched=matches, unmatched=skipped,
                reasons=Counter(skipped.values()), pendingEvidence=evidence)


def erp_cost_page(ids):
    from resource_guard import check_capacity
    from run import RETRY_DIR
    from importlib.util import module_from_spec, spec_from_file_location
    # 线上独立成本脚本位于浏览器服务根目录，按绝对路径加载，仅读取订单表。
    spec = spec_from_file_location('check_cost', '/opt/crm-jst-browser-login/check_cost.py')
    reader = module_from_spec(spec)
    spec.loader.exec_module(reader)
    check_capacity(browser=True)
    with open(RETRY_DIR/'writer.lock') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return reader.read_costs(ids)


async def service_evidence(session, evidence, fetch=None, originals=None):
    """分列出库、聚胜算、实结账单；不通过数量核验的报表只展示来源，不进结算。"""
    from sqlalchemy import select
    from app.modules.order.jst_freight import matches
    from app.modules.shipment.model import JstShipment as S, JstFreightBill as B
    from app.modules.shipment.outbound_cost import number
    from app.core.timebase import to_business
    from profit_replacement import diagnose_replacements

    if not evidence:
        return
    await diagnose_replacements(session, evidence, originals=originals)
    eligible = [item for item in evidence if not item['replacement'].get('invalid') and not item['replacement'].get('rejected')]
    if not eligible:
        return
    rows = await session.execute(select(S, B).outerjoin(B, B.io_id == S.io_id)
        .where(S.io_id.in_([int(item['outbound']) for item in eligible
                            if re.fullmatch('[1-9][0-9]{0,17}', str(item.get('outbound') or ''))]),
               S.status == 'Confirmed', ~shared_parcel(S)))
    by_io = {str(ship.io_id): (ship, bill) for ship, bill in rows}
    paused = False
    for item in eligible:
        diagnosis = item['replacement']
        ship, bill = by_io.get(item.get('outbound'), (None, None))
        if not ship or str(ship.o_id) != item.get('oid'):
            diagnosis.update(freightOnly=False, status='需重新核实唯一出库')
            diagnosis['missing'].append('出库已变化或非唯一运单')
            continue
        order = (originals or {}).get(item['oid'])
        try:
            check_currency(order or {}, ship)
        except ValueError:
            diagnosis.update(freightOnly=False, status='仅支持人民币', rejected=True)
            continue
        item['settledFreight'] = (str(bill.amount) if bill and bill.amount is not None
                                  and matches(ship, bill) else None)
        if order and (str(order.get('service_parent_id') or '') != (diagnosis['originalId'] or '')
                      or str(order.get('service_case_id') or '') != (diagnosis['caseId'] or '')
                      or order.get('shop_id') != ship.shop_id or order.get('status') != 'Sent'
                      or str(order.get('distributor_id') or '') != ship.drp_co_id_from
                      or order.get('order_type') != ship.order_type or number(order.get('amount')) != 0
                      or number(order.get('paid_amount')) != 0 or order.get('is_split') or order.get('is_merge')):
            diagnosis['missing'].append('实时售后关系或零收入凭证与快照不一致，需同步原单')
        tracking = str((ship.raw or {}).get('l_id') or '')
        if fetch and not order and diagnosis['freightOnly']:
            diagnosis['missing'].append('实时原单接口缺少补发记录')
        if paused:
            diagnosis['missing'].append('网页核查暂停，待重查')
        elif fetch and ship.io_date and re.fullmatch('[A-Za-z0-9_-]{2,100}', tracking):
            day = to_business(ship.io_date).date()
            batch = dict(start=str(day-timedelta(days=30)), end=str(day),
                         orders=[dict(oid=item['oid'], tracking=tracking)])
            try:
                response = fetch(batch)
                if not complete_batch(response, [item['oid']]):
                    raise ValueError('未核实唯一补发')
                report = review(response[0])
                item['profitReport'] = {k: report[k] for k in
                    (*CORE, 'shippedQty', 'shippedCost', 'returnedCost', 'estimatedFreight', 'adjustment')}
                if report['reversal'] or order_kinds(report['type']) != {'补发订单', '供销Plus'}:
                    diagnosis['missing'].append('红冲或非补发报表，需核原记录')
                quantities = [number(i.get('qty')) for i in ship.raw.get('items') or []]
                if not quantities or not all(quantities) or number(report['shippedQty']) != sum(quantities):
                    diagnosis['missing'].append('聚胜算与聚水潭实发数量不一致')
                if any(number(report.get(k)) != 0 for k in (*CORE, 'shippedCost', 'returnedCost', 'adjustment')):
                    diagnosis['missing'].append('聚胜算未证实零收入、零退款及零新增商品成本')
            except (RuntimeError, OSError, subprocess.SubprocessError, json.JSONDecodeError):
                paused = True
                diagnosis['missing'].append('网页核查暂停，待重查')
            except (ValueError, TypeError):
                diagnosis['missing'].append('聚胜算缺唯一完整的补发报表')
        elif fetch:
            diagnosis['missing'].append('缺有效补发运单或出库日期')
        if diagnosis['freightOnly'] and diagnosis['missing']:
            diagnosis.update(freightOnly=False, status='补寄凭证冲突，需核实')


async def check_replacements(session, ids, reader, fetch):
    from sqlalchemy import select
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.outbound_cost import web_totals, closed_day
    from app.modules.analytics.return_cost import outbound_total
    from profit_missing import find_originals
    ships = list(await session.scalars(select(S).where(
        S.o_id.in_(ids), S.status == 'Confirmed', S.order_type == '补发订单,供销Plus', ~shared_parcel(S))))
    originals = await find_originals({ship.o_id: ship for ship in ships}, reader)
    verified = await web_totals(session, ships)
    evidence = []
    rejected = {}
    for ship in ships:
        try:
            check_currency(originals.get(str(ship.o_id), {}), ship)
        except ValueError:
            rejected[str(ship.o_id)] = '仅支持人民币'
            continue
        if not closed_day(ship) or not ship.shop_id or not ship.drp_co_id_from:
            continue
        actual = outbound_total(ship)
        evidence.append(dict(oid=str(ship.o_id), outbound=str(ship.io_id),
                             reportedCost=str(verified[ship.id]) if ship.id in verified else None,
                             shippedCost=str(actual) if actual is not None else None))
    await service_evidence(session, evidence, fetch, originals)
    checked = {r['oid'] for r in evidence}
    return dict(evidence=evidence, unmatched={str(i): rejected.get(str(i), '缺唯一已结束的供销补发出库凭证')
                                            for i in ids if str(i) not in checked})


async def main(ids, period=None, cost_only=False, gap_period=None, lookup=False, replacement=False):
    from app.main import app
    from app.core.database import SessionLocal
    from app.modules.order.jst_order_store import read_page
    from sqlalchemy import text
    from contextlib import ExitStack
    from run import RETRY_DIR
    with ExitStack() as stack:
        lock = None

        def fetch(batch):
            nonlocal lock
            if lock is None:
                lock = stack.enter_context(open(RETRY_DIR/'writer.lock'))
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return web(batch)

        async with SessionLocal() as session:
            await session.execute(text('SET TRANSACTION READ ONLY'))
            if replacement:
                from resource_guard import check_capacity
                def inspect(batch):
                    check_capacity(browser=True)
                    with open(RETRY_DIR/'writer.lock') as handle:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        return web(batch)
                check_capacity()
                async def read_service(params):
                    check_capacity()
                    return await read_page(params)
                result = await check_replacements(session, ids, read_service, inspect)
                print(json.dumps(result, ensure_ascii=False, default=str))
                return
            if gap_period:
                readers = ()
                if lookup:
                    from app.modules.shipment.service import _read_page_default
                    from resource_guard import check_capacity

                    async def read_cost(params):
                        check_capacity()
                        return await _read_page_default(params)

                    def web_cost(batch):
                        check_capacity(browser=True)
                        # 历史核查仅在单次网页读取期间占锁，避免阻塞定时采集。
                        with open(RETRY_DIR/'writer.lock') as handle:
                            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            return web(batch)

                    readers = (read_cost, read_page, web_cost, erp_cost_page)
                result = await cost_gaps(session, *gap_period, *readers)
                await service_evidence(session, result['pendingEvidence'])
                print(json.dumps(result, ensure_ascii=False, default=str))
                return
            if cost_only:
                from app.modules.shipment.service import _read_page_default
                result = await cost_probe(session, ids, _read_page_default, read_page, fetch, erp_cost_page)
                print(json.dumps(result, ensure_ascii=False, default=str))
                return
            if period:
                print(json.dumps(await coverage(session, *period), ensure_ascii=False, default=str))
                return
            skipped = {}
            result = await reconcile(session,ids,fetch if ids else None, skipped=skipped, reader=read_page)
            print(json.dumps(dict(summary=summary(result, skipped), matched=result, unmatched=skipped),ensure_ascii=False,default=str))


if __name__=='__main__':
    from run import load_crm_environment
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ids', nargs='*', type=int)
    parser.add_argument('--coverage', nargs=2, type=date.fromisoformat, metavar=('起始日', '结束日'),
                        help='按北京时间实际发货日统计已存凭证的覆盖范围，含首尾日期，不发起网络补查')
    parser.add_argument('--cost-only', action='store_true', help='按供销内部订单号只读核对实发成本，接口缺失时查报表')
    parser.add_argument('--cost-gaps', nargs=2, type=date.fromisoformat, metavar=('起始日', '结束日'),
                        help='按供销确认出库日盘点缺失实发成本，含首尾日，默认仅读本地凭证')
    parser.add_argument('--lookup', action='store_true', help='供销成本缺口实时只读核对，先出库接口再查网页')
    parser.add_argument('--replacement', action='store_true', help='按补发单核对原单、售后、聚胜算及实结运费')
    args = parser.parse_args()
    if args.replacement and (not args.ids or args.coverage or args.cost_only or args.cost_gaps or args.lookup):
        parser.error('补发核查需单独指定内部单号')
    if args.lookup and not args.cost_gaps:
        parser.error('--lookup 仅用于 --cost-gaps')
    if args.cost_gaps and (args.ids or args.coverage or args.cost_only or args.cost_gaps[0] > args.cost_gaps[1]):
        parser.error('请单独指定有效的成本缺口起止日期')
    if args.cost_only and (args.coverage or not args.ids):
        parser.error('成本核对需单独指定内部订单号')
    ids = args.ids
    if args.coverage and (ids or args.coverage[0] > args.coverage[1] or args.coverage[1] == date.max):
        parser.error('覆盖统计需单独指定有效起止日期')
    if len(ids)>25 or len(set(ids))!=len(ids) or any(i<=0 for i in ids):
        raise ValueError('仅允许指定至多25个不同内部订单号')
    load_crm_environment()
    asyncio.run(main(ids, args.coverage, args.cost_only, args.cost_gaps, args.lookup, args.replacement))
