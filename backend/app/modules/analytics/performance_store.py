"""Rolling performance checkpoint. Source dates are never change cursors."""
import asyncio
import json
import logging
import zlib
from collections import defaultdict
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from app.modules.shipment.model import JstShipment
from app.modules.shipment.outbound_cost import fee_codes
from .model import SalesPerformanceSnapshot as Store
from .performance_snapshot import Snapshot, build, identity, reconciliation_window, sales_amounts

log = logging.getLogger("crm.scheduler")
# Bump for changes to pricing rules or dependency keys.
_VERSION = 5

# All ages, including void batches and orders with no shipment yet. Hash the
# business inputs, not polling timestamps. Never store raw documents or contacts.
_QUERIES = (
    ("partner", ("o",), """
        SELECT e.id,md5(json_build_array(p.name,p.status)::text),e.external_id
        FROM external_records e LEFT JOIN jst_drp_partners p ON p.drp_co_id=e.payload->>'partner'
        WHERE e.system_type='jushuitan' AND e.object_type='supply_split_review'"""),
    ("special", ("o",), """
        SELECT id, action, business_id FROM audit_logs WHERE business_type='special_order_review'"""),
    ("s", ("o", "io", "tracking", "online"), """
        SELECT id, md5(json_build_array(raw_digest,q_created,q_currency,status,order_type,
               shop_id,shop_name,labels,drp_co_id_from,pay_amount,buyer_paid_amount,
               free_amount,freight,amount_status,io_date,coalesce(jst_modified,updated_at),
               io_date < date_trunc('day',now(),'Asia/Shanghai'),md5(raw::text))::text),
               o_id,io_id,md5(nullif(q_l_id,'')),md5(shop_id || ':' || nullif(so_id,''))
        FROM jst_shipments"""),
    ("i", ("s",), """
        SELECT id, md5(json_build_array(sku_id)::text), shipment_id FROM jst_shipment_items"""),
    ("o", ("o", "o", "group", "receipt", "tracking", "ref"), """
        SELECT order_id, md5(json_build_array(md5(payload::text),online_order_no)::text),
               q_original_order_id,q_service_parent_id,md5(nullif(q_source_group,'')),
               md5(nullif(q_split_receipt,'')),md5(nullif(payload->>'split_tracking','')),
               md5(nullif(payload #>> '{sales_review,ref}','')) FROM jst_orders"""),
    ("e", ("o", "o", "io", "ref", "receipt", "group", "tracking", "online", "o"), """
        SELECT id,md5(json_build_array(shop_id,object_type,external_id,dedupe_key,order_key,
               currency,amount,raw_digest,md5(payload::text),
               CASE WHEN object_type IN ('source_only_profit_review','shipment_profit_review')
                    THEN last_seen_at END)::text),order_key,
               CASE WHEN object_type NOT IN ('order_after_sale','shipment_non_delivery') THEN external_id END,
               CASE WHEN object_type='shipment_non_delivery' THEN external_id END,
               md5(nullif(payload->>'ref','')),md5(nullif(payload->>'receipt','')),
               md5(nullif(payload->>'group','')),md5(nullif(payload->>'tracking','')),
               md5((payload->>'shop') || ':' || nullif(payload->>'online','')),
               CASE WHEN object_type='shipment_profit_review' THEN dedupe_key END
        FROM external_records WHERE system_type='jushuitan' AND object_type IN
        ('order_after_sale','supply_order_paid_export','monthly_web_order_due','shipment_profit_review',
         'source_only_profit_review','supply_split_review',
         'pending_supply_due','receivable_exception','cancelled_replacement','shipment_non_delivery')"""),
)


async def inputs(session):
    result = {"fees": sorted(await fee_codes(session))}
    for prefix, fields, sql in _QUERIES:
        stream = await session.stream(text(sql).execution_options(yield_per=4000))
        async for batch in stream.partitions(4000):
            for key, stamp, *values in batch:
                links = [f"{field}:{v}" for field, v in zip(fields, values) if v not in (None, "")]
                result[f"{prefix}:{key}"] = [stamp, *links]
            await asyncio.sleep(0)
    return result


def affected(old, new):
    """Walk both graphs so a moved batch invalidates its former AND new root."""
    dirty = {k for k in old.keys() | new.keys() if old.get(k) != new.get(k)}
    if not dirty:
        return set()
    links = defaultdict(set)
    for state in (old, new):
        for key, values in state.items():
            if key == "fees":
                continue
            for peer in values[1:]:
                links[key].add(peer)
                links[peer].add(key)
    pending = list(dirty)
    while pending:
        for peer in links.get(pending.pop(), ()):
            if peer not in dirty:
                dirty.add(peer)
                pending.append(peer)
    return {int(k[2:]) for k in dirty if k.startswith("s:")}


async def reprice(session, data, ids, now):
    from app.modules.shipment.service import _board_date_filters, _board_filters
    result = Snapshot(data.start, data.end, now, data.identity.copy(), data.net.copy(),
                      data.first.copy(), data.refunds.copy(), data.sales_only - ids)
    for sid in ids:
        previous = result.identity.pop(sid, None)
        if previous:
            result.first.pop(previous[0], None)
        result.net.pop(sid, None)
        result.refunds.pop(sid, None)
    keys = sorted(ids)
    for offset in range(0, len(keys), 8000):
        rows = (await session.scalars(select(JstShipment).where(
            *_board_filters(None), *_board_date_filters(data.start, data.end),
            JstShipment.id.in_(keys[offset:offset+8000])).order_by(JstShipment.id))).all()
        if rows:
            net, first, refunds = await sales_amounts(session, rows, result.sales_only)
            result.identity.update((r.id, identity(r)) for r in rows)
            result.net.update(net)
            result.first.update(first)
            result.refunds.update(refunds)
    return result


def pack(data, keys):
    body = [_VERSION, data.start.isoformat(), data.end.isoformat(), data.captured.isoformat(),
            data.identity, data.net, data.first, data.refunds, keys, sorted(data.sales_only)]
    return zlib.compress(json.dumps(body, default=str, separators=(",", ":")).encode(), 1)


def unpack(blob):
    body = json.loads(zlib.decompress(blob))
    if len(body) != 10 or body[0] != _VERSION:
        raise ValueError("业绩计算版本已变更")
    _, start, end, when, rows, net, first, refunds, keys, sales_only = body
    result = Snapshot(datetime.fromisoformat(start), datetime.fromisoformat(end), datetime.fromisoformat(when),
                      {int(k): tuple(v) for k, v in rows.items()}, {int(k): Decimal(v) for k, v in net.items()},
                      {int(k): v for k, v in first.items()}, {int(k): Decimal(v) for k, v in refunds.items()},
                      set(sales_only))
    if not (result.refunds.keys() <= result.net.keys() <= result.identity.keys()
            and result.sales_only <= result.net.keys() and "fees" in keys and all(f"s:{sid}" in keys for sid in result.identity)):
        raise ValueError("业绩快照不完整")
    return result, keys


def due(now, verified, data):
    cutoff, _ = reconciliation_window(now)
    return verified < cutoff or not data.start <= now < data.end or data.captured > now


async def sync(session, now, on_recent=None):
    """Caller owns a repeatable-read transaction. Publish only after commit."""
    if not await session.scalar(text("SELECT pg_try_advisory_xact_lock(12123001)")):
        return None
    row = await session.get(Store, 1)
    previous = None
    if row:
        try:
            previous, old = await asyncio.to_thread(unpack, row.payload)
        except (ValueError, TypeError, KeyError, ArithmeticError, zlib.error):
            log.warning("业绩快照不可用，将重新核算")
    keys = await inputs(session)
    if previous is None or due(now, row.verified_at, previous) or keys["fees"] != old["fees"]:
        result = await build(session, now, on_recent=on_recent)
        verified = now
        if previous:
            for name in ("identity", "net", "first", "refunds"):
                a, b = getattr(previous, name), getattr(result, name)
                changes = sum(a.get(k) != b.get(k) for k in a.keys() | b.keys())
                log.info("业绩全量核对 %s 变化 %d", name, changes)
    else:
        if keys == old:
            return replace(previous, captured=now)
        ids = await asyncio.to_thread(affected, old, keys)
        result = await reprice(session, previous, ids, now)
        verified = row.verified_at
        log.info("业绩增量核算涉及 %d 张出库单", len(ids))
    values = dict(payload=await asyncio.to_thread(pack, result, keys), updated_at=now, verified_at=verified)
    stmt = insert(Store).values(id=1, **values)
    await session.execute(stmt.on_conflict_do_update(
        index_elements=[Store.id], set_={k: stmt.excluded[k] for k in values}))
    return result
