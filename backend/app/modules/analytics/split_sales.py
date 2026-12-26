"""Sales only. Hold conflicts across the group, isolate pending service labels."""
from collections import defaultdict

from sqlalchemy import or_, select
from sqlalchemy.orm import undefer

from app.modules.integration.model import ExternalRecord as E
from app.modules.order.jst_after_sales import performance_refund
from app.modules.order.jst_order_store import JstOrder as O, daily_fee_flag
from app.modules.order.jst_paid import exported_supply_totals, paid_value
from app.modules.order.split_web_payment import group_key
from app.modules.shipment.model import JstShipment as S
from app.modules.shipment.outbound_cost import closed_day
from .split_review import free_reship, replacement, reviews, verified_partner
from .external_orders import tagged
from .parcel_profit import INDEPENDENT, utc
from .profit_source import checked, refund_only, matches_shipment

_KIND = '普通订单,供销Plus'
_STANDARD = 'shipment_profit_review'


def _refund_net(ship, order, p, due, refund, confirmed):
    """聚胜算发货报表已扣退款。只确认本次销售净额，不据此冲成本或认定到账。"""
    if (not matches_shipment(ship, order, p, group_verified=True)
            or refund > due or paid_value(p.get('netSales')) != due - refund
            or paid_value(p.get('postRefund')) != refund or paid_value(p.get('preRefund')) != 0
            or (confirmed and sum(amount for amount, _ in confirmed) != refund)):
        return None
    shipped = paid_value(p.get('shippedQty'))
    returned = paid_value(p.get('returnedQty'))
    items = ship.raw.get('items')
    if (not shipped or returned is None or returned > shipped or not isinstance(items, list)
            or not all(isinstance(i, dict) and paid_value(i.get('qty')) for i in items)
            or sum(paid_value(i['qty']) for i in items) != shipped):
        return None
    # 没有接口售后单时，只接受已退回且发货报表明确扣款的记录。
    if not returned and (not confirmed or not all(only for _, only in confirmed)):
        return None
    if returned and confirmed and all(only for _, only in confirmed):
        return None
    return paid_value(p['netSales'])


def _net(ship, order, record, exported, confirmed=None, *, check_peer=False, partner_checked=False):
    d = order.payload
    p = record.payload
    due = paid_value(d.get('amount'))
    if not isinstance(p, dict) or record.currency != 'CNY' or record.external_id != record.dedupe_key:
        return None
    if record.object_type == INDEPENDENT:
        if (p.get('channel') != '供销' or p.get('sourceOnly') is not True
                or p.get('originalPending') is not True or exported != (due, due)
                or any(paid_value(p.get(k)) != due for k in ('jstDue', 'jstPaid'))):
            return None
    elif p.get('sourceOnly') or (exported is not None and exported != (due, due)):
        return None
    if (not due or due <= 0 or d.get('is_split') is not True or d.get('status') != 'Sent'
            or d.get('channel') != '供销分销' or d.get('order_type') != _KIND
            or any(d.get(key) for key in ('original_order_id', 'service_parent_id', 'service_case_id',
                   'sales_review', 'is_merge', 'merged_split', 'replacement_only', 'split_receipt',
                   'split_tracking', 'payment_conflict', 'invalid_payment_fields', 'unsupported_currency'))
            or ship.status != 'Confirmed' or not closed_day(ship) or ship.order_type != _KIND
            or not ship.shop_id or ship.shop_id == '0' or not ship.drp_co_id_from
            or not ship.q_l_id or ship.q_l_id.strip() in ('', '0') or ship.q_l_id != ship.q_l_id.strip()
            or not ship.q_created or tagged(ship)
            or '特殊单' in (ship.labels or '')
            or (not partner_checked and str(d.get('distributor_id')) != str(ship.drp_co_id_from))
            or record.shop_id != ship.shop_id or not isinstance(p.get('ref'), str)
            or p.get('specialLabel') or paid_value(p.get('classifiedCost', '0')) != 0
            or str(p.get('currency') or 'CNY').upper() not in ('CNY', 'RMB', '人民币')
            or p['ref'].strip() in ('', '0') or group_key(ship.shop_id, p['ref']) != d.get('source_group')
            or (ship.so_id and ship.so_id != p['ref'])
            or paid_value(d.get('paid_amount')) != due
            or ship.pay_amount not in (None, due)
            or paid_value(p.get('adjustment')) != 0
            or paid_value(p.get('otherIncome', '0')) != 0):
        return None
    checks = p.get('checks')
    if (not isinstance(checks, dict) or not {'costDelta', 'grossDelta', 'refundDelta'} <= checks.keys()
            or any(paid_value(v) != 0 for v in checks.values())):
        return None
    refund = paid_value(p.get('refund'))
    if refund:
        return _refund_net(ship, d, p, due, refund, confirmed)
    if (refund is None or confirmed is not None or (not check_peer and '售后' in (ship.labels or ''))
            or paid_value(p.get('netSales')) != due
            or any(paid_value(p.get(key)) != 0 for key in
                   ('preRefund', 'postRefund', 'returnedQty', 'refundCost'))):
        return None
    result = checked(ship, d, p, group_verified=True)
    return result['net'] if result else None


async def verified_sales(session, rows, counted, first, refunds=None):
    wanted = {s.o_id: s.id for s in rows if s.order_type == _KIND and s.o_id
              and s.status == 'Confirmed' and s.id not in counted and first.get(s.o_id) == s.id}
    if not wanted:
        return {}
    from app.modules.shipment.service import _board_ids
    groups = sorted(set(await session.scalars(select(O.q_source_group).where(
        _board_ids(session, O.order_id, list(wanted)), O.q_source_group.is_not(None), O.q_original_order_id.is_(None),
        O.q_split_receipt.is_(None), O.q_is_split.in_(('true', '1'))))))
    result = {}
    for offset in range(0, len(groups), 400):
        result.update(await _check_groups(session, groups[offset:offset + 400], wanted, refunds))
    return result


async def _check_groups(session, groups, wanted, refunds=None):
    # Load peers even outside the viewer's scope, date range and page. Only the
    # originally requested first shipments can be returned.
    from app.modules.shipment.service import BOARD_VOID_STATUSES

    orders = defaultdict(dict)
    for order in await session.scalars(select(O).where(O.q_source_group.in_(groups))):
        orders[order.payload['source_group']][order.order_id] = order
    ids = {k for members in orders.values() if len(members) <= 500 for k in members}
    if not ids:
        return {}
    if len(ids) > 4000:
        mid = len(groups) // 2
        return (await _check_groups(session, groups[:mid], wanted, refunds)
                | await _check_groups(session, groups[mid:], wanted, refunds))
    keys = set(map(str, ids))
    web, names = await reviews(session, keys)
    blocked = set()
    confirmed = defaultdict(list)
    for case in await session.scalars(select(E).where(
            E.system_type == 'jushuitan', E.object_type == 'order_after_sale', E.order_key.in_(keys))):
        oid = int(case.order_key)
        data = case.payload
        amount = (performance_refund(data) if isinstance(data, dict)
                  and isinstance(data.get('type'), str) else None)
        if (not amount or case.currency not in (None, 'CNY') or case.shop_id != '*'
                or not case.external_id or case.external_id != case.dedupe_key
                or data.get('case_id') != case.external_id or data.get('order_id') != case.order_key):
            blocked.add(oid)
        else:
            if data['type'] == '仅退款' and not refund_only(data):
                blocked.add(oid)
            confirmed[oid].append((amount, data['type'] == '仅退款'))
    for parent, service in await session.execute(select(O.q_original_order_id, O.q_service_parent_id).where(
            or_(O.q_original_order_id.in_(ids), O.q_service_parent_id.in_(keys)))):
        if parent:
            blocked.add(parent)
        if service in keys:
            blocked.add(int(service))

    active = S.status.notin_(BOARD_VOID_STATUSES)
    ships = defaultdict(list)
    stmt = select(S, daily_fee_flag()).options(undefer(S.q_l_id), undefer(S.q_created))
    for ship, fee in await session.execute(stmt.where(S.o_id.in_(ids), active)):
        if fee:
            blocked.add(ship.o_id)
        ships[ship.o_id].append(ship)
    tracks = {s.q_l_id for batch in ships.values() for s in batch if s.q_l_id}
    owners = defaultdict(set)
    for number, sid in await session.execute(select(S.q_l_id, S.id).where(S.q_l_id.in_(tracks), active)):
        owners[number].add(sid)
    exports = await exported_supply_totals(session, ids)
    reports = defaultdict(list)
    for record in await session.scalars(select(E).where(
            E.system_type == 'jushuitan', E.object_type.in_((INDEPENDENT, _STANDARD)),
            E.external_id.in_(keys))):
        reports[int(record.external_id)].append(record)

    # A report can arrive before its sibling's order snapshot. Check the
    # reverse direction too, so a partial set cannot pass as a whole.
    refs = {r.payload['ref'] for records in reports.values() for r in records
            if isinstance(r.payload, dict) and isinstance(r.payload.get('ref'), str)}
    ref = E.payload['ref'].as_string()
    for shop, raw_ref, oid in await session.execute(select(E.shop_id, ref, E.external_id).where(
            E.system_type == 'jushuitan', E.object_type.in_((INDEPENDENT, _STANDARD)),
            ref.in_(refs))):
        members = orders.get(group_key(shop, raw_ref))
        if members and (not oid or not oid.isdecimal() or len(oid) > 19 or int(oid) not in members):
            blocked.update(members)

    result = {}
    for members in orders.values():
        if len(members) > 500 or blocked.intersection(members):
            continue
        group = {}
        independent = set()
        held = False
        deductions = {}
        distributors = set()
        reships = [i for i in members if len(ships[i]) == 1 and ships[i][0].raw_digest
                   and web.get(i, {}).get('digest') == ships[i][0].raw_digest
                   and replacement(web[i].get('cases')) and not confirmed.get(i)
                   and '售后' in (ships[i][0].labels or '')]
        for oid, order in members.items():
            if len(ships[oid]) != 1:
                break
            ship = ships[oid][0]
            if owners[ship.q_l_id] != {ship.id}:
                break
            if (len(reships) == 1 and len(members) == 2 and oid != reships[0]
                    and not confirmed.get(oid) and order.online_order_no
                    and order.online_order_no == members[reships[0]].online_order_no
                    and free_reship(order, ship, ships[reships[0]][0], exports.get(oid), reports[oid])):
                continue
            if not reports[oid]:
                break
            partner = verified_partner(ship, order, web.get(oid, {}), names)
            if (partner or oid in reships) and exports.get(oid) != (paid_value(order.payload.get('amount')),)*2:
                break
            distributors.add(ship.drp_co_id_from)
            # Coexisting reports must agree. Use only one amount, and require
            # evidence at least as fresh as the latest shipment change.
            stamp = ship.jst_modified or ship.updated_at
            if (len(distributors) > 1 or not stamp
                    or max(utc(r.last_seen_at) for r in reports[oid]) < utc(stamp)):
                break
            # Validate even the held sibling. Only a label with no reported
            # refund may be isolated, never a missing or conflicting amount.
            pending = '售后' in (ship.labels or '') and all(
                paid_value(r.payload.get('refund')) == 0 for r in reports[oid]
                if isinstance(r.payload, dict))
            amounts = {_net(ship, order, r, exports.get(oid), confirmed.get(oid),
                            check_peer=pending, partner_checked=partner) for r in reports[oid]}
            if len(amounts) != 1 or None in amounts:
                break
            if pending and oid not in reships:
                held = True
                continue
            if wanted.get(oid) == ship.id:
                group[ship.id] = amounts.pop()
                if (len(reports[oid]) == 2 and {r.object_type for r in reports[oid]} == {INDEPENDENT, _STANDARD}
                        and all(utc(r.last_seen_at) >= utc(stamp) for r in reports[oid])
                        and '售后' not in (ship.labels or '') and not confirmed.get(oid)
                        and exports.get(oid) == (group[ship.id], group[ship.id])):
                    independent.add(ship.id)
                deduction = paid_value(order.payload['amount']) - group[ship.id]
                if deduction:
                    deductions[ship.id] = deduction
        else:
            if held:
                group = {sid: amount for sid, amount in group.items() if sid in independent}
                deductions = {}
            result.update(group)
            if refunds is not None:
                refunds.update(deductions)
    return result
