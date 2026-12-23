"""特殊单人工核实。聚胜算凭证与人工决定分别保存。"""
import re
from datetime import UTC, datetime, timedelta
from app.core.timebase import to_business
from app.modules.order.jst_paid import exported_supply_totals
from app.modules.shipment.outbound_cost import actual_web_totals
from sqlalchemy import String, cast, or_, select
from app.core.audit import AuditLog as A
from app.core.errors import AppError, ErrorCode
from app.modules.integration.model import ExternalRecord as E
from app.modules.order.jst_order_store import (
    JstOrder as O, supply_flag, offline_flag, quote_submission_filter, daily_fee_flag,
)
from app.modules.shipment.model import JstShipment as S
from app.modules.shipment.outbound_cost import number
from .return_cost import outbound_total

KIND = 'special_profit_review'
REVIEW = 'special_order_review'


async def decisions(db):
    result = {}
    for row in await db.scalars(select(A).where(A.business_type == REVIEW).order_by(A.id.desc())):
        result.setdefault(row.business_id, row)
    return result


async def excluded_orders(db):
    return {oid for oid, row in (await decisions(db)).items() if row.action == 'brush'}


def marked(labels):
    return '特殊单' in re.split(r'[,，;；、|\s]+', labels or '')


async def candidates(db, oid=None):
    audits = await decisions(db)
    evidence = select(E).where(
        E.system_type == 'jushuitan', E.currency == 'CNY', E.external_id == E.dedupe_key,
        E.object_type.in_((KIND, 'shipment_profit_review', 'source_only_profit_review')))
    if oid is not None:
        evidence = evidence.where(E.external_id == str(oid))
    keys = evidence.where(or_(E.object_type == KIND,
        E.payload['classifiedCost'].as_string().notin_(['0','0.0','0.00','0.0000'])
    )).with_only_columns(E.external_id)
    stmt = select(S, O.payload, supply_flag()).outerjoin(O, O.order_id == S.o_id).where(
        S.status == 'Confirmed', S.o_id > 0, daily_fee_flag() == 0,
        or_(supply_flag() == 1, offline_flag() == 1, quote_submission_filter(S.o_id)))
    if oid is not None:
        stmt = stmt.where(S.o_id == oid)
    hits = stmt.where(or_(S.labels.contains('特殊单'), S.o_id.in_(list(audits)),
                          cast(S.o_id, String).in_(keys))).with_only_columns(S.o_id).correlate(None)
    groups = {}
    for s, order, supply in await db.execute(stmt.where(S.o_id.in_(hits)).order_by(S.id)):
        order = order or {}
        groups.setdefault(s.o_id, []).append((s, order, supply))
    if not groups:
        return
    reports = {}
    for e in await db.scalars(evidence.where(E.external_id.in_(list(map(str, groups))))
                              .order_by(E.last_seen_at.desc(), E.id.desc())):
        reports.setdefault((e.external_id, e.shop_id), e)
    for key, group in groups.items():
        if any(p.get('unsupported_currency') or any(str(x.get('currency') or 'CNY').upper()
               not in ('CNY','RMB','人民币') for x in (s.raw or {}, p)) for s,p,_ in group):
            continue
        ship, order, supply = group[0]
        e = reports.get((str(key), ship.shop_id))
        p = e.payload if e else {}
        if (p.get('oid') != str(key) or (ship.so_id and p.get('ref') != ship.so_id)
                or p.get('outbound') != str(ship.io_id) or not ship.io_date
                or p.get('shipmentDay') != str(to_business(ship.io_date).date())):
            p = {}
        tag = any(marked(s.labels) for s,_,_ in group)
        classified = p.get('specialLabel') is True or bool(number(p.get('classifiedCost')))
        audit = audits.get(key)
        if not (tag or classified or audit or (e and e.object_type == KIND)):
            continue
        yield group, p, audit, tag, classified, e


async def listing(db, oid=None):
    result = []
    cases = [item async for item in candidates(db, oid)]
    ships = [group[0][0] for group, *_ in cases if len(group) == 1]
    totals = await exported_supply_totals(db, {s.o_id for s in ships})
    actual = await actual_web_totals(db, ships) if ships else {}
    for group, p, audit, tag, classified, e in cases:
        ship, order, _ = group[0]
        single = len(group) == 1
        action = audit.action if audit else 'pending'
        info = audit.after_data if audit else {}
        cost = actual.get(ship.id, outbound_total(ship)) if single else None
        amount = ship.pay_amount if ship.pay_amount is not None else totals.get(ship.o_id, (None, None))[1]
        if amount is None:
            amount = number(order.get('amount'))
        def utc(t):
            return t if t.tzinfo else t.replace(tzinfo=UTC)
        restored = (single and not tag and not classified and e and e.object_type == KIND
                    and p.get('specialLabel') is False and number(p.get('classifiedCost')) == 0
                    and number(p.get('netSales')) is not None and number(p['netSales']) > 0
                    and number(p.get('salesCost')) is not None and number(p['salesCost']) > 0
                    and utc(e.last_seen_at) >= datetime.now(UTC) - timedelta(days=2)
                    and (not audit or utc(e.last_seen_at) > utc(audit.created_at))
                    and all(number(p.get('checks', {}).get(k)) == 0 for k in ('grossDelta','costDelta')))
        status = {'pending':'待人工核实', 'normal':'待移除特殊单标记' if tag else '待聚胜算更新',
                  'brush':'已确认刷单', 'other':'其他特殊情况'}[action]
        if restored and action in ('normal','pending'):
            status = '已恢复正常'
        products = [str(i.get('name') or i.get('sku_id') or '未知商品')
                    for s,_,_ in group for i in (s.raw or {}).get('items', [])]
        result.append(dict(oid=str(ship.o_id), staff=ship.sales_staff_name, products=products,
            version=audit.id if audit else 0, action=action, reason=info.get('reason',''),
            operator=info.get('operator'), status=status, tagged=tag, classified=classified,
            pending=action in ('pending','normal') and not restored,
            independent=single and not any(order.get(k) for k in
                ('is_split','original_order_id','is_merge','merged_split','service_parent_id')),
            amount=str(amount) if single and amount is not None else None,
            cost=str(cost) if cost is not None else None,
            checked=e.last_seen_at if e and p else None,
            report={k:p.get(k) for k in ('netSales','salesCost','estimatedFreight','expenses',
                                         'operatingProfit','classifiedCost')}))
    return sorted(result, key=lambda r: (not r['pending'], -int(r['oid'])))


def admin(user):
    if 'admin' not in user.roles:
        raise AppError(ErrorCode.FORBIDDEN, '仅管理员可核实特殊单', 403)
