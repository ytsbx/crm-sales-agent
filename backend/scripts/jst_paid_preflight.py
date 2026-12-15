"""Verify missing supply payments against JST before opening any browser."""
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.config import settings
from app.core.database import SessionLocal
from app.modules.order.jst_order_read import business_channel
from app.modules.order.jst_order_store import JstOrder, import_shipped_orders, read_page
from app.modules.order.jst_paid import paid_value, exported_supply_totals
from app.modules.shipment.model import JstShipment


async def unresolved(ids):
    """Only confirmed supply shipments without either valid payment source."""
    if not ids:
        return {}
    async with SessionLocal() as session:
        rows = (await session.execute(
            select(JstShipment.o_id, JstShipment.so_id, JstOrder.payload, JstShipment.customer_id)
            .outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
            .where(JstShipment.status == 'Confirmed', JstShipment.io_date.is_not(None),
                   JstShipment.order_type.contains('供销'), JstShipment.o_id.in_(ids))
        )).all()
        known = await exported_supply_totals(session, set(ids))
    result = {}
    for oid, number, payload, customer in rows:
        snapshot = payload or {}
        if snapshot.get('unsupported_currency') or snapshot.get('currency') not in (None, '', 'CNY', 'RMB'):
            raise ValueError('仅支持人民币，已停止本批补查')
        paid, due = known.get(oid, (None, None))
        if ((paid is not None or paid_value(snapshot.get('paid_amount')) is not None)
                and (customer is None or due is not None or paid_value(snapshot.get('amount')) is not None)):
            continue
        if snapshot.get('status') in ('Delete', 'Cancelled', 'SentCancelled'):
            continue
        result.setdefault(oid, set())
        if number:
            result[oid].add(number)
    return result


async def lookup(params, wanted, check):
    """An incomplete response is an error, never proof of missing payment."""
    found = {}
    for page in range(1, 21):
        check()
        response = await read_page({**params, 'page_index': page, 'page_size': 100})
        items = response['items']
        if type(response['has_next']) is not bool or not isinstance(items, list) or (not items and response['has_next']):
            raise ValueError('订单接口分页异常')
        for row in items:
            oid = int(row['order_id'])
            if oid not in wanted:
                if 'o_ids' in params:
                    raise ValueError('内部订单号查询返回范围异常')
                continue
            if row.get('unsupported_currency') or row.get('currency') not in (None, '', 'CNY', 'RMB'):
                raise ValueError('仅支持人民币，已停止本批补查')
            amount = paid_value(row.get('paid_amount'))
            due = paid_value(row.get('amount'))
            if (amount is None and row.get('paid_amount') is not None) or (due is None and row.get('amount') is not None):
                raise ValueError('订单金额格式异常')
            if amount is None and due is None:
                continue
            if oid in found and (amount, due) != (paid_value(found[oid].get('paid_amount')), paid_value(found[oid].get('amount'))):
                raise ValueError('同一订单实付金额冲突')
            found[oid] = row
        if not response['has_next']:
            return found
    raise ValueError('订单接口分页未完成，禁止转网页')


async def browser_candidates(ids, *, persist=True, check=lambda: None):
    """Recheck every candidate, including explicit CLI IDs. Zero is a valid payment."""
    missing = await unresolved(ids)
    candidates = set()
    keys = sorted(missing)
    shops = {s.strip() for s in settings.jst_order_offline_shop_ids.split(',') if s.strip()}
    for start in range(0, len(keys), 100):
        group = keys[start:start + 100]
        captured = datetime.now(UTC)
        found = await lookup({'o_ids': group}, set(group), check)
        remaining = {oid for oid in group if oid not in found or found[oid].get('paid_amount') is None
                     or found[oid].get('amount') is None}
        numbers = sorted({num for oid in remaining for num in missing[oid]})
        for offset in range(0, len(numbers), 20):
            extra = await lookup({'so_ids': numbers[offset:offset + 20]}, remaining, check)
            for oid, item in extra.items():
                for field in ('paid_amount', 'amount'):
                    previous = found.get(oid, {}).get(field)
                    if previous is not None:
                        if item.get(field) is not None and paid_value(previous) != paid_value(item[field]):
                            raise ValueError('订单金额冲突')
                        item[field] = previous
                found[oid] = item
        if found and persist:
            if any(business_channel(row, shops) != '供销分销' for row in found.values()):
                raise ValueError('订单渠道与供销出库不符，停止本批')
            async with SessionLocal.begin() as session:
                await import_shipped_orders(session, list(found.values()), captured_at=captured, offline_shop_ids=shops)
        candidates.update(oid for oid in group if oid not in found or found[oid].get('paid_amount') is None
                          or found[oid].get('amount') is None)
    # The scheduled sync may have filled a gap while we were reading the API.
    return sorted(await unresolved(candidates))
