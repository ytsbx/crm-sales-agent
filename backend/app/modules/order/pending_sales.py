"""Pending supply sales evidence. Never consumed by payment reconciliation."""
from datetime import datetime, UTC

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.modules.erp.collection import record_digest
from app.modules.integration.model import ExternalRecord as Fact
from app.modules.order.jst_paid import SYSTEM, performance_due, paid_value

KIND = "pending_supply_due"


def eligible(row, *, reuse=False):
    return ((row.status == "WaitConfirm" or (reuse and row.status == "Confirmed")) and row.o_id and row.shop_id
            and "供销" in (row.order_type or "")
            and not any(k in row.order_type for k in ("拆单", "合并", "补发", "换货", "退货"))
            and str(source_fields(row).get("currency") or "").strip().upper() in ("", "CNY", "RMB"))


def verified(row, data):
    if (not eligible(row) or str(data.get("order_id")) != str(row.o_id)
            or str(data.get("shop_id")) != str(row.shop_id)
            or "供销" not in (data.get("order_type") or "")
            or data.get("status") not in ("Delivering", "Sent")
            or data.get("is_split") is not False
            or any(data.get(k) for k in ("sales_review", "payment_conflict", "service_parent_id",
                                         "merged_split", "invalid_payment_fields"))):
        return None
    due = performance_due(data)
    return due if row.pay_amount is None or due == row.pay_amount else None


def source_fields(row):
    # The cached leaderboard projects just the two JSON fields it needs.
    if hasattr(row, "_mapping"):
        return {"created": row.q_created, "currency": row.q_currency}
    return row.raw or {}


def identity(row):
    return dict(io_id=str(row.io_id), shop=str(row.shop_id), created=source_fields(row).get("created"))


async def save(session, row, due, source):
    if not eligible(row) or paid_value(due) is None or (row.pay_amount is not None and row.pay_amount != due):
        raise ValueError("出库与订单金额不符")
    key = str(row.o_id)
    now = datetime.now(UTC)
    fact = dict(system_type=SYSTEM, shop_id="*", object_type=KIND, external_id=key,
                dedupe_key=key, amount=due, currency="CNY", payload=dict(identity(row), source=source),
                first_seen_at=now, last_seen_at=now)
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    result = await session.execute(insert(Fact).values(**fact, raw_digest=record_digest(fact))
        .on_conflict_do_nothing(index_elements=["system_type", "shop_id", "object_type", "dedupe_key"]))
    return result.rowcount


async def apply_pending(session, rows, first, snapshots, amounts):
    wanted = {str(r.o_id): r for r in rows if eligible(r, reuse=True) and r.o_id not in snapshots
              and first.get(r.o_id) == r.id and amounts.get(r.o_id) is None}
    if not wanted:
        return
    records = await session.execute(select(Fact.external_id, Fact.amount, Fact.payload).where(
        Fact.system_type == SYSTEM, Fact.object_type == KIND, Fact.currency == "CNY",
        Fact.shop_id == "*", Fact.dedupe_key == Fact.external_id, Fact.external_id.in_(wanted.keys())))
    for key, due, payload in records:
        row = wanted[key]
        if (isinstance(payload, dict) and payload.get("source") in ("api", "web")
                and all(v and payload.get(k) == v for k, v in identity(row).items())
                and (row.pay_amount is None or row.pay_amount == due)):
            amounts[row.o_id] = paid_value(due)


LINE_KIND = "shipment_non_delivery"


async def save_lines(session, row, items, order):
    """Only keep the lines needed to explain an existing amount, never a payment."""
    from app.modules.shipment.service import _matches_non_delivery
    if (row.status != "WaitConfirm" or str(order.get("order_id")) != str(row.o_id)
            or order.get("status") not in ("Sent", "Delivering")
            or order.get("currency") not in (None, "", "CNY", "RMB")
            or str((row.raw or {}).get("currency") or "").strip().upper() not in ("", "CNY", "RMB")
            or order.get("is_split") is not False
            or any(order.get(k) for k in ("merged_split", "service_parent_id", "sales_review", "payment_conflict"))
            or not _matches_non_delivery(row, items, order)):
        return False
    now = datetime.now(UTC)
    key = str(row.io_id)
    payload = dict(identity(row), order_id=str(row.o_id), source="api",
                   verification_lines=order["verification_lines"])
    fact = dict(system_type=SYSTEM, shop_id="*", object_type=LINE_KIND, external_id=key,
                dedupe_key=key, amount=row.pay_amount, currency="CNY", payload=payload,
                first_seen_at=now, last_seen_at=now)
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    result = await session.execute(insert(Fact).values(**fact, raw_digest=record_digest(fact))
        .on_conflict_do_nothing(index_elements=["system_type", "shop_id", "object_type", "dedupe_key"]))
    return bool(result.rowcount)


async def line_evidence(session, candidates, orders):
    wanted = {str(r.io_id): r for r in candidates if r.o_id not in orders}
    if not wanted:
        return {}
    records = await session.execute(select(Fact.external_id, Fact.amount, Fact.payload).where(
        Fact.system_type == SYSTEM, Fact.object_type == LINE_KIND, Fact.currency == "CNY",
        Fact.shop_id == "*", Fact.dedupe_key == Fact.external_id, Fact.external_id.in_(wanted.keys())))
    result = {}
    for key, due, payload in records:
        row = wanted[key]
        if (payload.get("order_id") == str(row.o_id) and payload.get("source") == "api"
                and str(source_fields(row).get("currency") or "").strip().upper() in ("", "CNY", "RMB")
                and all(v and payload.get(k) == v for k, v in identity(row).items())):
            result[row.id] = dict(shop_id=row.shop_id, amount=due, verification_lines=payload["verification_lines"])
    return result
