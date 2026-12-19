"""Order paid amounts from JST's API and authorized order exports."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
import logging
from pathlib import Path

from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.timebase import business_day_start, today_business
from app.modules.erp.collection import record_digest
from app.modules.integration.model import ExternalRecord
from app.modules.order.jst_order_store import JstOrder, import_shipped_orders, read_page
from app.modules.shipment.model import JstShipment

logger = logging.getLogger(__name__)
SYSTEM = "jushuitan"
EXPORT_KIND = "supply_order_paid_export"


def paid_value(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() and 0 <= parsed < 10**14 and parsed == round(parsed, 4) else None


def read_export(path: Path, *, dues: dict[int, Decimal] | None = None) -> dict[int, Decimal]:
    amounts = {}
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in workbook.worksheets:
            rows = sheet.iter_rows(values_only=True)
            headings = list(next(rows, ()))
            if "内部订单号" not in headings or "已付金额" not in headings:
                raise ValueError("导出表缺少内部订单号或已付金额")
            id_col, amount_col = headings.index("内部订单号"), headings.index("已付金额")
            due_col = headings.index("应付金额") if "应付金额" in headings else None
            type_col = headings.index("订单类型") if "订单类型" in headings else None
            currency_col = headings.index("币种") if "币种" in headings else None
            for row in rows:
                if currency_col is not None and str(row[currency_col] or "").strip().upper() not in ("", "CNY", "RMB", "人民币"):
                    continue
                if type_col is not None and "供销" not in str(row[type_col] or ""):
                    continue
                key = str(row[id_col] or "").strip()
                amount = paid_value(row[amount_col])
                if not key.isascii() or not key.isdecimal() or len(key) > 19 or not 0 < int(key) < 2**63:
                    continue
                if amount is None:
                    continue
                order_id = int(key)
                if order_id in amounts and amounts[order_id] != amount:
                    raise ValueError(f"订单 {order_id} 的已付金额存在冲突")
                if dues is not None and due_col is not None and row[due_col] is not None:
                    due = paid_value(row[due_col])
                    if due is None or dues.get(order_id, due) != due:
                        raise ValueError(f"订单 {order_id} 的应付金额无效或冲突")
                    dues[order_id] = due
                amounts[order_id] = amount
    finally:
        workbook.close()
    return amounts


async def ingest_export(session, path: Path) -> int:
    captured = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    dues = {}
    amounts = read_export(path, dues=dues)
    # 只保存本地已有供销出库凭据的订单金额。
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    order_ids = list(amounts)
    count = 0
    for offset in range(0, len(order_ids), 500):
        ids = (await session.execute(select(JstShipment.o_id).where(
            JstShipment.o_id.in_(order_ids[offset:offset + 500]), JstShipment.order_type.contains("供销"),
        ).distinct())).scalars().all()
        # 已付和应付可能分两次导出。按字段保留来源，旧文件只能补缺，不能回滚已付。
        existing = {row.external_id: row for row in (await session.scalars(
            select(ExternalRecord).where(
                ExternalRecord.system_type == SYSTEM, ExternalRecord.shop_id == "*",
                ExternalRecord.object_type == EXPORT_KIND, ExternalRecord.currency == "CNY",
                ExternalRecord.dedupe_key == ExternalRecord.external_id,
                ExternalRecord.external_id.in_([str(oid) for oid in ids]),
            ).with_for_update().execution_options(populate_existing=True)
        )).all()}
        facts = []
        for oid in ids:
            old = existing.get(str(oid))
            payload = {"order_id": str(oid), "paid_amount": str(amounts[oid]), "file_name": path.name}
            if oid in dues:
                payload.update(amount=str(dues[oid]), amount_file=path.name)
            if old is not None:
                previous = old.payload or {}
                seen = old.last_seen_at
                if seen.tzinfo is None:
                    seen = seen.replace(tzinfo=UTC)
                if captured <= seen:
                    if oid not in dues or previous.get("amount") is not None or old.amount != amounts[oid]:
                        continue
                    old.payload = {**previous, "amount": str(dues[oid]), "amount_file": path.name}
                else:
                    if oid not in dues and paid_value(previous.get("amount")) is not None:
                        payload.update(amount=previous["amount"], amount_file=previous.get("amount_file", previous.get("file_name")))
                    old.payload = payload
                    old.amount = amounts[oid]
                    old.last_seen_at = captured
                old.raw_digest = record_digest(dict(system_type=SYSTEM, shop_id="*", object_type=EXPORT_KIND,
                    dedupe_key=str(oid), external_id=str(oid), amount=old.amount, currency="CNY",
                    payload=old.payload, first_seen_at=old.first_seen_at, last_seen_at=old.last_seen_at))
                count += 1
                continue
            fact = dict(system_type=SYSTEM, shop_id="*", object_type=EXPORT_KIND, dedupe_key=str(oid),
                        external_id=str(oid), amount=amounts[oid], currency="CNY", payload=payload,
                        first_seen_at=captured, last_seen_at=captured)
            facts.append(dict(fact, raw_digest=record_digest(fact)))
        if facts:
            result = await session.execute(insert(ExternalRecord).values(facts).on_conflict_do_nothing(
                index_elements=["system_type", "shop_id", "object_type", "dedupe_key"],
            ))
            count += result.rowcount
        await session.flush()
    return count


def performance_due(snapshot):
    """Never substitute payment records for the final order total."""
    if (snapshot.get("unsupported_currency") or snapshot.get("currency") not in (None, "", "CNY")
            or snapshot.get("status") in ("Cancelled", "SentCancelled", "Delete", "Merged")
            or snapshot.get("is_split") or snapshot.get("original_order_id")):
        return None
    return paid_value(snapshot.get("amount"))


def needs_supply_export(snapshot, slips):
    types = [slip.order_type for slip in slips if slip.order_type]
    return ((snapshot.get("paid_amount") is None or snapshot.get("amount") is None)
            and snapshot.get("channel") in (None, "供销分销")
            and not snapshot.get("unsupported_currency") and snapshot.get("currency") in (None, "CNY", "RMB")
            and bool(types) and all("供销" in kind for kind in types))


async def exported_supply_payments(session, ids: set[int]) -> dict[int, Decimal]:
    return {oid: pair[0] for oid, pair in (await exported_supply_totals(session, ids)).items()}


async def exported_supply_totals(session, ids: set[int]) -> dict[int, tuple[Decimal, Decimal | None]]:
    if not ids:
        return {}
    rows = (await session.execute(select(ExternalRecord.external_id, ExternalRecord.amount, ExternalRecord.payload).where(
        ExternalRecord.system_type == SYSTEM, ExternalRecord.object_type == EXPORT_KIND,
        ExternalRecord.shop_id == "*", ExternalRecord.currency == "CNY",
        ExternalRecord.dedupe_key == ExternalRecord.external_id,
        ExternalRecord.external_id.in_([str(oid) for oid in ids]),
    ))).all()
    return {int(oid): (value, paid_value((payload or {}).get("amount")))
            for oid, raw, payload in rows if (value := paid_value(raw)) is not None}


async def refresh_supply_orders() -> None:
    today = today_business()
    lower = today - timedelta(days=settings.jst_shipment_lookback_days)
    shops = {value.strip() for value in settings.jst_order_offline_shop_ids.split(",") if value.strip()}
    async with SessionLocal() as session:
        rows = (await session.execute(select(JstShipment.o_id, JstShipment.so_id).where(
            JstShipment.io_date >= business_day_start(lower.year, lower.month, lower.day),
            JstShipment.io_date < business_day_start(today.year, today.month, today.day),
            JstShipment.status == "Confirmed", JstShipment.order_type.contains("供销"),
            JstShipment.o_id.is_not(None), JstShipment.so_id.is_not(None), JstShipment.so_id != "",
        ).distinct())).all()
    local_order_ids = {oid for oid, _ in rows}
    online_nos = sorted({number for _, number in rows})
    for offset in range(0, len(online_nos), 20):
        captured = datetime.now(UTC)
        result = await read_page({"so_ids": online_nos[offset:offset + 20], "page_index": 1, "page_size": 100})
        if result["has_next"]:
            raise ValueError("供销订单按单号查询超出单页上限")
        orders = [row for row in result["items"] if int(row["order_id"]) in local_order_ids
                  and paid_value(row.get("paid_amount")) is not None]
        if orders:
            async with SessionLocal.begin() as session:
                await import_shipped_orders(session, orders, captured_at=captured, offline_shop_ids=shops)


async def sync_supply_paid() -> None:
    if settings.jst_supply_paid_export_dir:
        folder = Path(settings.jst_supply_paid_export_dir)
        for workbook in sorted(folder.glob("*.xlsx")):
            try:
                async with SessionLocal.begin() as session:
                    count = await ingest_export(session, workbook)
                if count:
                    logger.info("聚水潭供销已付导入：%s 笔", count)
            except Exception:
                logger.exception("聚水潭供销已付文件导入失败：%s", workbook.name)
    if settings.jst_supply_paid_api_sync_enabled:
        try:
            await refresh_supply_orders()
        except Exception:
            logger.exception("聚水潭供销已付接口同步失败")


MONTHLY_WEB_KIND = "monthly_web_order_due"


async def monthly_web_dues(session, ids):
    """Verified monthly order totals only. Never substitute them for receipts."""
    if not ids:
        return {}
    result = {}
    for offset in range(0, len(ids), 3000):
        part = ids[offset:offset+3000]
        facts = (await session.scalars(select(ExternalRecord).where(
            ExternalRecord.system_type == SYSTEM, ExternalRecord.object_type == MONTHLY_WEB_KIND,
            ExternalRecord.external_id.in_([str(k) for k in part]), ExternalRecord.currency == "CNY",
            ExternalRecord.external_id == ExternalRecord.dedupe_key))).all()
        if not facts:
            continue
        from collections import defaultdict
        candidates = defaultdict(list)
        for ship in await session.scalars(select(JstShipment).where(
                JstShipment.o_id.in_([int(f.external_id) for f in facts]),
                JstShipment.status == "Confirmed")):
            candidates[ship.o_id].append(ship)
        for fact in facts:
            oid, proof = int(fact.external_id), fact.payload or {}
            if len(candidates[oid]) != 1:
                continue
            ship = candidates[oid][0]
            labels = {v.strip() for v in (ship.labels or "").replace("，", ",").split(",")}
            if (ship.io_id == proof.get("io_id") and str(ship.shop_id) == fact.shop_id
                    and "拼多多" in (ship.shop_name or "") and ship.order_type == "普通订单"
                    and "月结（业务用）" in labels and not any("退" in v or "售后" in v or "取消" in v for v in labels)
                    and proof.get("status") == "已发货" and proof.get("split") is False
                    and proof.get("merged") is False and proof.get("refund_mark") is False
                    and paid_value(fact.amount) is not None and ship.pay_amount in (None, fact.amount)
                    and (ship.raw or {}).get("currency") in (None, "", "CNY", "RMB")):
                result[oid] = fact.amount
    return result
