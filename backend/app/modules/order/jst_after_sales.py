"""Read-only 聚水潭 after-sales snapshots for shipped orders."""

from datetime import UTC, datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.core.timebase import BUSINESS_TZ
from app.modules.erp.collection import record_digest
from app.modules.integration.model import ExternalRecord
from app.modules.order.jst_order_store import shipped_order_ids

SYSTEM = "jushuitan"
KIND = "order_after_sale"


async def import_after_sales(session, rows: list[dict], *, captured_at: datetime,
                             export_fallback: bool = False) -> int:
    eligible = await shipped_order_ids(session, [int(row["order_id"]) for row in rows])
    from app.modules.order.jst_order_store import JstOrder, original_order_id, confirmed_outbound_filters
    from app.modules.shipment.model import JstShipment
    missing = {int(row["order_id"]) for row in rows} - eligible
    if missing:
        parent = original_order_id()
        eligible.update((await session.scalars(select(parent)
            .join_from(JstOrder, JstShipment, JstShipment.o_id == JstOrder.order_id)
            .where(parent.in_(missing), *confirmed_outbound_filters()).distinct())).all())
    # The ERP after-sale ID identifies the case. Its linked order can be corrected upstream.
    records = {}
    for row in rows:
        if int(row["order_id"]) not in eligible:
            continue
        modified_at = row.get("modified_at")
        updated = datetime.fromisoformat(modified_at) if modified_at else None
        if updated is not None and updated.tzinfo is None:
            updated = updated.replace(tzinfo=BUSINESS_TZ)
        records[row["case_id"]] = {
            "system_type": SYSTEM,
            "shop_id": "*",
            "object_type": KIND,
            "dedupe_key": row["case_id"],
            "external_id": row["case_id"],
            "order_key": row["order_id"],
            "payload": row,
            "raw_digest": record_digest({"payload": row}),
            "external_updated_at": updated.astimezone(UTC) if updated else None,
            "first_seen_at": captured_at,
            "last_seen_at": captured_at,
        }
    if not records:
        return 0
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    stmt = insert(ExternalRecord).values(list(records.values()))
    if export_fallback:
        result = await session.execute(stmt.on_conflict_do_nothing(
            index_elements=["system_type", "shop_id", "object_type", "dedupe_key"],
        ))
        return result.rowcount
    newer_source = stmt.excluded.external_updated_at > ExternalRecord.external_updated_at
    same_or_unknown_source = or_(
        stmt.excluded.external_updated_at == ExternalRecord.external_updated_at,
        ExternalRecord.external_updated_at.is_(None),
    )
    result = await session.execute(stmt.on_conflict_do_update(
        index_elements=["system_type", "shop_id", "object_type", "dedupe_key"],
        set_={field: getattr(stmt.excluded, field) for field in (
            "order_key", "payload", "raw_digest", "external_updated_at", "last_seen_at",
        )},
        where=or_(newer_source, and_(same_or_unknown_source,
                                     stmt.excluded.last_seen_at > ExternalRecord.last_seen_at,
                                     stmt.excluded.raw_digest.is_distinct_from(ExternalRecord.raw_digest))),
    ))
    return result.rowcount


async def after_sales_for_order(session, order_id: int, *, unsupported_currency: bool = False) -> list[dict]:
    rows = (await session.scalars(
        select(ExternalRecord.payload).where(
            ExternalRecord.system_type == SYSTEM,
            ExternalRecord.object_type == KIND,
            ExternalRecord.order_key == str(order_id),
        ).order_by(ExternalRecord.external_updated_at.desc().nulls_last(), ExternalRecord.id.desc())
    )).all()
    return [
        {**row, "refund_amount": None, "buyer_received_refund": None}
        if unsupported_currency else row
        for row in rows if row
    ]


def performance_refund(case):
    """仅按已确认售后扣业绩，不从退款单或支付流水推定实际到账。"""
    from app.modules.order.jst_paid import paid_value

    if (case.get("status") != "Confirmed"
            or case.get("type") not in {"普通退货", "拒收退货", "仅退款", "退货退款"}
            or case.get("unsupported_currency") or case.get("currency") not in (None, "", "CNY")):
        return None
    value = paid_value(case.get("refund_amount"))
    return value if value and value > 0 else None


async def order_deductions(session, ids):
    """Attribute each confirmed case to its original order, including split children."""
    from collections import defaultdict
    from decimal import Decimal
    from app.modules.order.jst_order_store import JstOrder, original_order_id

    totals = defaultdict(Decimal)
    seen = set()
    parent = original_order_id()
    for start in range(0, len(ids), 3000):
        roots = ids[start:start + 3000]
        children = {str(child): root for child, root in (await session.execute(
            select(JstOrder.order_id, parent).where(parent.in_(roots)))).all()}
        keys = [str(oid) for oid in roots] + list(children)
        cases = await session.execute(select(ExternalRecord.order_key, ExternalRecord.payload).where(
            ExternalRecord.system_type == SYSTEM, ExternalRecord.object_type == KIND,
            ExternalRecord.shop_id == "*", ExternalRecord.order_key.in_(keys)))
        for key, case in cases:
            amount = performance_refund(case or {})
            if amount and case.get("case_id") and case["case_id"] not in seen:
                seen.add(case["case_id"])
                totals[children.get(key, int(key))] += amount
    return totals


async def performance_deductions(session, rows, counted, order_keys, first_shipments):
    """Deduct once on the same batch that received the order amount."""
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.service import _board_filters, _board_created_column
    from sqlalchemy import func

    roots = {order_keys.get(r.o_id, r.o_id) for r in rows if r.o_id and r.id in counted}
    refunds = await order_deductions(session, list(roots))
    anchors = {order_keys[oid]: sid for oid, sid in first_shipments.items()}
    # Offline slips without a snapshot have per-batch amounts. Anchor their refund
    # globally so a page, date or salesperson filter cannot claim it a second time.
    missing = refunds.keys() - anchors.keys()
    if missing:
        created = _board_created_column()
        batches = await session.execute(select(JstShipment.o_id, JstShipment.id).where(
            JstShipment.o_id.in_(missing), *_board_filters(None),
            func.trim(func.coalesce(created, "")) != "", JstShipment.pay_amount.is_not(None))
            .order_by(created, JstShipment.id))
        for oid, sid in batches:
            anchors.setdefault(oid, sid)
    return {anchors[root]: value for root, value in refunds.items() if anchors.get(root) in counted}


async def service_orders(session, visible_ids, owner_ids):
    """Show confirmed replacement shipments only when both endpoints are visible."""
    from app.modules.order.jst_order_read import assigned_orders_stmt, service_kind
    from app.modules.order.jst_order_store import JstOrder, confirmed_outbound_filters
    from app.modules.shipment.model import JstShipment

    source = JstOrder.q_service_parent_id
    links = (await session.execute(select(JstOrder.order_id, JstOrder.payload).where(
        or_(source.in_([str(i) for i in visible_ids]),
            and_(JstOrder.order_id.in_(visible_ids), source.is_not(None)))))).all()
    if not links:
        return None, []
    ids = set(visible_ids)
    for oid, data in links:
        ids.update((oid, int(data["service_parent_id"])))
    stmt = select(JstShipment.o_id, JstShipment.io_id).where(
        JstShipment.o_id.in_(ids), *confirmed_outbound_filters())
    if owner_ids is not None:
        stmt = stmt.where(JstShipment.o_id.in_(assigned_orders_stmt(owner_ids)))
    slips = {}
    for oid, slip in (await session.execute(stmt.order_by(JstShipment.io_date, JstShipment.id))).all():
        slips.setdefault(oid, []).append(str(slip))
    parent, children = None, []
    for oid, data in links:
        original = int(data["service_parent_id"])
        kind = service_kind(data.get("order_type"))
        if not kind or oid not in slips or original not in slips or data.get("status") in (
            "Cancelled", "SentCancelled", "Delete"
        ):
            continue
        item = dict(order_id=str(oid), original_id=str(original), case_id=data["service_case_id"],
                    kind=kind, slips=slips[oid])
        if oid in visible_ids:
            parent = item
        else:
            children.append(item)
    return parent, sorted(children, key=lambda item: item["order_id"])
