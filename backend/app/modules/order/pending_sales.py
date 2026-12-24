"""Pending supply sales evidence. Never consumed by payment reconciliation."""
from datetime import datetime, UTC

from sqlalchemy import select, or_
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


def split_proof(row, data):
    """只有本子单确认的付款和出库明细均可唯一对应时，才使用子单应付。"""
    if (not eligible(row) or data.get("is_split") is not True or data.get("status") != "Delivering"
            or str(row.o_id) != str(data.get("order_id")) or row.shop_id != data.get("shop_id")
            or not row.so_id or row.so_id != data.get("online_order_no")
            or not row.drp_co_id_from or row.drp_co_id_from != str(data.get("distributor_id"))
            or row.order_type != "普通订单,供销Plus" or data.get("order_type") != row.order_type or not data.get("source_group")
            or not data.get("pending_receipt") or not data.get("pending_tracking")
            or data["pending_tracking"] != (row.raw or {}).get("l_id")
            or any(data.get(k) for k in ("is_merge", "merged_split", "sales_review", "original_order_id",
                                         "payment_conflict", "service_parent_id", "invalid_payment_fields",
                                         "unsupported_currency", "replacement_only"))
            or data.get("currency") not in (None, "", "CNY", "RMB")):
        return None
    due = paid_value(data.get("amount"))
    if not due or due <= 0 or due != row.pay_amount or due != paid_value(data.get("paid_amount")):
        return None
    order_lines = data.get("fulfillment_lines") or []
    lines = (row.raw or {}).get("items") or []
    if not lines or not order_lines or any(not i.get("oi_id") or paid_value(i.get("quantity")) is None
                                           for i in order_lines):
        return None
    active = {str(i["oi_id"]) for i in order_lines if paid_value(i["quantity"]) > 0}
    if not active or active != {str(i.get("oi_id")) for i in lines}:
        return None
    return dict(receipt=data["pending_receipt"], group=data["source_group"],
                tracking=data["pending_tracking"], online=row.so_id, digest=row.raw_digest)


async def split_unique(session, row, proof):
    from app.modules.shipment.model import JstShipment as S
    from app.modules.shipment.service import BOARD_VOID_STATUSES
    from app.modules.order.jst_order_store import JstOrder as O

    # 跨日期查同源单、运单和付款。作废批次不再占用金额。
    peers = await session.execute(select(S.id, S.raw_digest).where(
        S.status.notin_(BOARD_VOID_STATUSES), or_(S.o_id == row.o_id,
        S.q_l_id == proof["tracking"], (S.shop_id == row.shop_id) & (S.so_id == proof["online"]))))
    if peers.all() != [(row.id, proof["digest"])]:
        return False
    orders = await session.execute(select(O.order_id, O.payload).where(or_(
        O.q_split_receipt == proof["receipt"], O.q_source_group == proof["group"],
        O.q_original_order_id == row.o_id, O.order_id == row.o_id)))
    for oid, d in orders:
        if (oid == row.o_id or not d.get("is_split") or not d.get("split_receipt")
                or d["split_receipt"] == proof["receipt"] or not d.get("split_tracking")
                or d["split_tracking"] == proof["tracking"] or d.get("merged_split")
                or d.get("original_order_id") or d.get("status") != "Sent"):
            return False
    other = await session.execute(select(Fact.external_id).where(
        Fact.system_type == SYSTEM, Fact.object_type == KIND, Fact.external_id != str(row.o_id),
        Fact.payload["receipt"].as_string() == proof["receipt"]).limit(1))
    return other.first() is None


async def save_split(session, row, data):
    proof = split_proof(row, data)
    if not proof or not await split_unique(session, row, proof):
        return False
    return await save(session, row, row.pay_amount, "split_api", proof=proof)


async def save(session, row, due, source, *, proof=None):
    if not eligible(row, reuse=source == "split_web") or paid_value(due) is None or (row.pay_amount is not None and row.pay_amount != due):
        raise ValueError("出库与订单金额不符")
    key = str(row.o_id)
    now = datetime.now(UTC)
    fact = dict(system_type=SYSTEM, shop_id="*", object_type=KIND, external_id=key,
                dedupe_key=key, amount=due, currency="CNY", payload=dict(identity(row), source=source, **(proof or {})),
                first_seen_at=now, last_seen_at=now)
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    statement = insert(Fact).values(**fact, raw_digest=record_digest(fact))
    keys = ["system_type", "shop_id", "object_type", "dedupe_key"]
    if proof and source in ("split_api", "split_web"):
        # 出库快照变化后允许重新核验，不覆盖普通单凭证。
        statement = statement.on_conflict_do_update(index_elements=keys,
            set_={k: getattr(statement.excluded, k) for k in ("payload", "amount", "raw_digest", "last_seen_at")},
            where=(Fact.payload["source"].as_string() == source)
                  & (Fact.payload["digest"].as_string() != proof["digest"]))
    else:
        statement = statement.on_conflict_do_nothing(index_elements=keys)
    result = await session.execute(statement)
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
        if isinstance(payload, dict) and payload.get("source") in ("split_web", "split_api"):
            web = payload["source"] == "split_web"
            valid = (row.status == "Confirmed" and row.order_type == "普通订单,供销Plus"
                     and row.pay_amount in (None, due)) if web else (
                         row.status == "WaitConfirm" and row.pay_amount == due)
            if (valid and due and due > 0
                    and all(payload.get(k) for k in ("receipt", "tracking", "group", "online", "digest"))
                    and all(v and payload.get(k) == v for k, v in identity(row).items())
                    and await split_unique(session, row, payload)):
                amounts[row.o_id] = paid_value(due)
            continue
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
