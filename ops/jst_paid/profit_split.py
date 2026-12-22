"""只读识别有独立收款凭证的供销拆单。不能据此分摊母单或认定利润。"""
from datetime import datetime
import re


def _pure(ship, order):
    from app.modules.shipment.outbound_cost import closed_day, number
    raw = ship.raw or {}
    blocked = ('is_merge', 'merged_split', 'original_order_id', 'replacement_only',
               'service_parent_id', 'service_case_id', 'sales_review', 'payment_conflict',
               'invalid_payment_fields', 'unsupported_currency')
    if (order.get('is_split') is not True or not closed_day(ship)
            or order.get('order_id') is not None and str(order['order_id']) != str(ship.o_id)
            or any(order.get(k) or raw.get(k) for k in blocked)
            or str(raw.get('currency') or '').strip().upper() not in ('', 'CNY', 'RMB', '人民币')
            or not ship.shop_id or not ship.drp_co_id_from
            or ship.drp_co_id_from != str(order.get('distributor_id') or '')):
        return False
    # 出库原文若指向红冲或另一张单，不可仅凭快照中普通订单的标记放行。
    for key in ('o_id', 'io_id'):
        if raw.get(key) is not None and str(raw[key]) != str(getattr(ship, key)):
            return False
    kinds = [ship.order_type, order.get('order_type')]
    if raw.get('order_type') is not None:
        kinds.append(raw['order_type'])
    for kind in kinds:
        if not isinstance(kind, str) or set(kind.split(',')) != {'普通订单', '供销Plus'}:
            return False
    if not all(isinstance(order.get(k), str) and order[k].strip()
               for k in ('source_group', 'split_receipt', 'split_tracking')):
        return False
    if not re.fullmatch('[A-Za-z0-9_-]{2,100}', order['split_tracking']):
        return False
    try:
        datetime.fromisoformat(order.get('paid_at'))
    except (TypeError, ValueError):
        return False
    amount = number(order.get('amount'))
    return bool(amount and (ship.pay_amount is None or number(ship.pay_amount) == amount))


async def verified_splits(session, ids) -> set[str]:
    """只返回通过既有全库去重检查的内部单号，不输出收款金额。"""
    from sqlalchemy import select, or_, cast, String
    from sqlalchemy.orm import aliased
    from app.modules.integration.model import ExternalRecord as E
    from app.modules.order.jst_order_store import JstOrder as O
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.service import _verified_split_dues
    from profit_compare import shared_parcel

    keys = {int(k) for k in ids if re.fullmatch('[1-9][0-9]{0,17}', str(k))}
    if not keys:
        return set()
    child = aliased(O)
    linked = select(child.order_id).where(or_(
        child.q_original_order_id == S.o_id,
        child.q_service_parent_id == cast(S.o_id, String))).correlate(S).exists()
    service = select(E.id).where(E.system_type == 'jushuitan',
        E.object_type == 'order_after_sale', E.order_key == cast(S.o_id, String)).correlate(S).exists()
    stmt = (select(S, O.payload).join(O, O.order_id == S.o_id)
            .where(S.status == 'Confirmed', S.o_id.in_(keys),
                   ~shared_parcel(S), ~linked, ~service))
    rows, snapshots, first = [], {}, {}
    for ship, order in await session.execute(stmt):
        if order and _pure(ship, order):
            rows.append(ship)
            snapshots[ship.o_id] = order
            first[ship.o_id] = ship.id
    if not rows:
        return set()
    # 此处只认 CRM 的原有核验，跨日期查同收款、同运单和同组母单。
    verified = await _verified_split_dues(session, rows, snapshots, first, set(first))
    return {str(key) for key, amount in verified.items() if amount is not None and amount > 0}
