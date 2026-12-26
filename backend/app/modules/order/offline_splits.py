"""Recover recently shipped offline splits before the historical catch-up cursor."""
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.timebase import BUSINESS_TZ
from app.modules.shipment.model import JstShipment as S
from .jst_order_read import business_channel, with_original_orders
from .jst_order_store import JstOrder as O, confirmed_outbound_filters, import_shipped_orders
from .jst_paid import paid_value


async def candidates(session, now, cooling):
    # Cover the current board, including yesterday at a month boundary.
    today = now.astimezone(BUSINESS_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    since = min(today.replace(day=1), today - timedelta(days=7))
    stmt = (select(O.order_id, O.online_order_no, S.shop_id)
            .join(S, O.order_id == S.o_id)
            .where(*confirmed_outbound_filters(), S.io_date >= since.astimezone(UTC),
                   S.order_type == '普通订单', O.q_channel == '线下批发',
                   O.q_status == 'Sent', O.q_is_split.in_(('true', '1')),
                   O.q_original_order_id.is_(None), O.order_id.not_in(cooling),
                   O.online_order_no == S.so_id, S.so_id != '', S.shop_id != '0',
                   O.payload['shop_id'].as_string() == S.shop_id)
            .distinct().order_by(O.order_id.desc()).limit(20))
    return {oid: (ref, shop) for oid, ref, shop in await session.execute(stmt)}


async def read_groups(anchors, shops, reader):
    """Keep the normal parent identity check. Reject partial or unbalanced groups."""
    refs = sorted({ref for ref, _ in anchors.values()})
    if not refs:
        return {}
    original = {}
    for page in range(1, 6):
        response = await reader(dict(so_ids=refs, page_index=page, page_size=100))
        for row in response['items']:
            oid = int(row['order_id'])
            if oid in original or row.get('online_order_no') not in refs:
                return {}
            original[oid] = row
        if response['has_next'] is False:
            break
    else:
        return {}
    groups = defaultdict(list)
    for row in with_original_orders(original.values()):
        if parent := row.get('original_order_id'):
            groups[parent].append(row)
    accepted = {}
    for root, children in groups.items():
        parent = original[root]
        if not any(c.get('status') == 'Sent' and
                   anchors.get(int(c['order_id'])) == (c['online_order_no'], c['shop_id'])
                   for c in children):
            continue
        # 付款关联缺失的同号子单（含零元子单）不可仅凭合计相等认定整组完整。
        peers = [r for r in original.values() if r.get('shop_id') == parent['shop_id']
                 and r.get('online_order_no') == parent['online_order_no']]
        if len(peers) != len(children) + 1 or len(children) < 2:
            continue
        if any(r.get('currency') not in (None, '', 'CNY', 'RMB') or r.get('unsupported_currency')
               or r.get('is_merge') or r.get('service_parent_id')
               or r.get('order_type') != '普通订单' or business_channel(r, shops) != '线下批发'
               or paid_value(r.get('amount')) is None for r in [parent, *children]):
            continue
        if sum(paid_value(c['amount']) for c in children) != paid_value(parent['amount']):
            continue
        accepted[root] = parent
        accepted.update((int(c['order_id']), c) for c in children if c.get('status') == 'Sent')
    return accepted


async def recover(factory, shops, reader, cooling, remember_miss):
    async with factory() as session:
        anchors = await candidates(session, datetime.now(UTC), cooling)
    if not anchors:
        return 0
    captured = datetime.now(UTC)
    records = await read_groups(anchors, shops, reader)
    for oid in anchors.keys() - records.keys():
        remember_miss(oid)
    if not records:
        return 0
    async with factory.begin() as session:
        return (await import_shipped_orders(session, list(records.values()), captured_at=captured,
                                            offline_shop_ids=shops))['changed']
