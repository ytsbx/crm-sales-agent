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
