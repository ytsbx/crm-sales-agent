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


async def import_after_sales(session, rows: list[dict], *, captured_at: datetime) -> int:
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
                                     stmt.excluded.last_seen_at > ExternalRecord.last_seen_at)),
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


async def performance_deductions(session, rows, counted, supply_roots, supply_first):
    """Attach each case once, independent of the selected period, salesperson and page."""
    from collections import defaultdict
    from decimal import Decimal
    from sqlalchemy import String, cast
    from app.modules.order.jst_order_store import JstOrder, original_order_id, shipment_order_key
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.service import _board_filters, _board_created_column

    ids = list({r.o_id for r in rows if r.o_id and r.id in counted})
    deductions = defaultdict(Decimal)
    parent = original_order_id()
    # A supply order is credited only on its first shipment, even across split children.
    first = {supply_roots[oid]: sid for oid, sid in supply_first.items()}
    seen = set()
    for start in range(0, len(ids), 3000):
        chunk = ids[start:start + 3000]
        roots = {supply_roots.get(oid, oid) for oid in chunk}
        roots.update((await session.scalars(select(parent).where(
            JstOrder.order_id.in_(chunk), parent.is_not(None)))).all())
        children = select(cast(JstOrder.order_id, String)).where(parent.in_(roots))
        keys = [str(oid) for oid in roots]
        cases = (await session.execute(select(ExternalRecord.order_key, ExternalRecord.payload)
            .where(ExternalRecord.system_type == SYSTEM, ExternalRecord.object_type == KIND,
                   ExternalRecord.shop_id == "*",
                   or_(ExternalRecord.order_key.in_(keys), ExternalRecord.order_key.in_(children))))).all()
        refunds = defaultdict(Decimal)
        for key, case in cases:
            amount = performance_refund(case or {})
            if amount and case.get("case_id") and case["case_id"] not in seen:
                seen.add(case["case_id"])
                refunds[int(key)] += amount
        if not refunds:
            continue
        parents = dict((await session.execute(select(JstOrder.order_id, parent).where(
            JstOrder.order_id.in_(refunds), parent.is_not(None)))).all())
        affected = set(refunds) | set(parents.values())
        created = _board_created_column()
        batches = (await session.execute(select(JstShipment.id, JstShipment.o_id, shipment_order_key())
            .outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
            .where(shipment_order_key().in_(affected), *_board_filters(None),
                   created.is_not(None), created != "", JstShipment.pay_amount.is_not(None))
            .order_by(created, JstShipment.id))).all()
        anchors = {}
        for sid, oid, root in batches:
            anchors.setdefault(root, sid)
            anchors.setdefault(oid, sid)
        for oid, amount in refunds.items():
            sid = first.get(parents.get(oid, oid), anchors.get(oid))
            if sid in counted:
                deductions[sid] += amount
    return deductions


async def service_orders(session, visible_ids, owner_ids):
    """Show confirmed replacement shipments only when both endpoints are visible."""
    from app.modules.order.jst_order_read import assigned_orders_stmt, service_kind
    from app.modules.order.jst_order_store import JstOrder, confirmed_outbound_filters
    from app.modules.shipment.model import JstShipment

    source = JstOrder.payload["service_parent_id"].as_string()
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
