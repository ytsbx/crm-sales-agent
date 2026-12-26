"""按当前可见出库批次解释售后与换单，不据此改动任何金额。"""
from collections import defaultdict

from sqlalchemy import select

from app.modules.integration.model import ExternalRecord as E
from app.modules.shipment.model import JstShipment as S, JstFreightBill as Bill
from app.modules.shipment.outbound_cost import number
from .jst_freight import matches, tracking
from .jst_order_store import JstOrder as O, offline_flag, supply_flag, quote_submission_filter


def describe(ship, cases, cancelled, bill):
    reasons = []
    for case in cases:
        if case.get('status') != 'WaitConfirm':
            continue
        received = case.get('goods_status') == 'SELLER_RECEIVED'
        label = '仓库已收回商品，售后仍待确认。' if received else '售后申请仍待确认。'
        amount = number(case.get('refund_amount'))
        if (amount and not case.get('unsupported_currency')
                and case.get('currency') in (None, '', 'CNY', 'RMB', '人民币')):
            value = format(amount, 'f')
            if amount.as_tuple().exponent >= -2:
                value = format(amount, '.2f')
            label += f'申请退款 ¥{value}，尚未确认退款。'
        reasons.append(dict(title='售后待确认', detail=label,
                            case_id=str(case.get('case_id') or '')))
    current = tracking(ship)
    old = [b for b in cancelled if b.o_id == ship.o_id and b.shop_id == ship.shop_id
           and b.status == 'Cancelled' and tracking(b) not in ('', '-', '0', current)
           and b.io_date and ship.io_date and b.io_date < ship.io_date]
    if (len(old) == 1 and current not in ('', '-', '0') and '撤销发货' in (ship.labels or '').split(',')
            and not (bill and matches(ship, bill))):
        prev = old[0]
        before = prev.raw.get('logistics_company') or '旧运单'
        after = ship.raw.get('logistics_company') or '新运单'
        reasons.append(dict(title='运单已更换', case_id='',
            detail=f'{before}（尾号 {tracking(prev)[-4:]}）已撤销，改用{after}（尾号 {current[-4:]}）。新运单尚未匹配实际运费账单。'))
    return reasons


async def review_reasons(session, ships, owners):
    from app.modules.shipment.service import _board_ids
    visible = {s.id:s for s in ships if s.o_id and s.status == 'Confirmed'}
    results = []
    keys = sorted(visible)
    seen = set()
    for start in range(0, len(keys), 2000):
        stmt = select(S.id).outerjoin(O, O.order_id == S.o_id).where(
            _board_ids(session, S.id, keys[start:start+2000]),
            (offline_flag() == 1) | (supply_flag() == 1) | quote_submission_filter(S.o_id))
        group = [visible[k] for k in await session.scalars(stmt)]
        if not group:
            continue
        cases, old, bills = defaultdict(list), defaultdict(list), {}
        for key, p in await session.execute(select(E.order_key, E.payload).where(
                E.system_type=='jushuitan', E.object_type=='order_after_sale', E.shop_id=='*',
                _board_ids(session, E.order_key, {str(s.o_id) for s in group}))):
            if isinstance(p,dict):
                cases[key].append(p)
        changed = [s for s in group if '撤销发货' in (s.labels or '').split(',')]
        if changed:
            stmt = select(S).where(S.o_id.in_({s.o_id for s in changed}), S.status=='Cancelled')
            if owners is not None:
                stmt = stmt.where(S.sales_owner_id.in_(owners))
            for batch in await session.scalars(stmt):
                old[batch.o_id].append(batch)
            bills = {b.io_id:b for b in await session.scalars(select(Bill).where(
                Bill.io_id.in_([s.io_id for s in changed])))}
        for ship in sorted(group,key=lambda s:s.id):
            oid = str(ship.o_id)
            for reason in describe(ship, cases[oid], old[ship.o_id], bills.get(ship.io_id)):
                key = (oid, reason['title'], reason['case_id'] or str(ship.io_id))
                if key not in seen:
                    seen.add(key)
                    results.append(dict(order_id=oid, **reason))
    return results
