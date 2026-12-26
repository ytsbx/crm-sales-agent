"""Persist 聚水潭 order records independently of CRM accounting orders."""

from decimal import Decimal
import asyncio
import json
import os
from pathlib import Path
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from sqlalchemy import Computed, ForeignKey, Numeric, BigInteger, DateTime, JSON, String, Text, case, cast, exists, func, literal, or_, select
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base
from app.core.config import settings
from app.core.timebase import BUSINESS_TZ, business_day_start, to_business, today_business
from app.modules.customer.model import Customer
from app.modules.order.jst_order_read import assigned_orders_stmt, business_channel
from app.modules.order.model import SalesOrder
from app.modules.shipment.model import JstShipment
from app.modules.user.model import User


async def read_page(params, *, after_sales=False, timeout=30):
    helper = Path(__file__).with_name("jst_order_read.py")
    process = await asyncio.create_subprocess_exec(
        settings.jst_product_reader_python, str(helper), settings.jst_product_bridge_root,
        json.dumps(params), *(("--after-sales",) if after_sales else ()),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TZ")},
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode or len(stdout) > 2_000_000:
        raise ValueError("聚水潭订单页读取失败，未导入本批")
    return json.loads(stdout)


class JstOrder(Base):
    __tablename__ = "jst_orders"

    order_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    ordered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    online_order_no: Mapped[str | None] = mapped_column(String(256), index=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict] = mapped_column(JSON)
    # 仅用于检索。数据库随原始快照同步更新，业务写入仍只保存原文。
    q_original_order_id: Mapped[int | None] = mapped_column(
        BigInteger, Computed("CAST((payload ->> 'original_order_id') AS bigint)", persisted=True), deferred=True, index=True)
    q_status: Mapped[str | None] = mapped_column(
        Text, Computed("payload ->> 'status'", persisted=True), deferred=True)
    q_channel: Mapped[str | None] = mapped_column(
        Text, Computed("payload ->> 'channel'", persisted=True), deferred=True)
    q_order_type: Mapped[str | None] = mapped_column(
        Text, Computed("payload ->> 'order_type'", persisted=True), deferred=True)
    q_service_parent_id: Mapped[str | None] = mapped_column(
        Text, Computed("payload ->> 'service_parent_id'", persisted=True), deferred=True, index=True)
    q_service_case_id: Mapped[str | None] = mapped_column(
        Text, Computed("payload ->> 'service_case_id'", persisted=True), deferred=True)
    q_replacement_only: Mapped[str | None] = mapped_column(
        Text, Computed("payload ->> 'replacement_only'", persisted=True), deferred=True)
    q_is_split: Mapped[str | None] = mapped_column(
        Text, Computed("payload ->> 'is_split'", persisted=True), deferred=True)
    q_split_receipt: Mapped[str | None] = mapped_column(
        Text, Computed("payload ->> 'split_receipt'", persisted=True), deferred=True)
    q_source_group: Mapped[str | None] = mapped_column(
        Text, Computed("payload ->> 'source_group'", persisted=True), deferred=True)
    # CRM-only association. Upstream snapshot upserts must never replace these columns.
    quote_version_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("quote_versions.id"), index=True)
    quote_customer_id: Mapped[int | None] = mapped_column(BigInteger)
    quote_linked_by: Mapped[int | None] = mapped_column(BigInteger)
    quote_linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    quote_freight: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))


ORDER_FIELDS = (
    "sales_review", "source_group", "split_receipt", "split_tracking", "merged_split", "replacement_only",
    "shop", "shop_id", "status", "order_type", "buyer_id", "distributor_id", "sales_staff_name",
    "amount", "freight", "paid_amount", "paid_at", "unsupported_currency", "distributor_name",
    "service_parent_id", "service_case_id",
    "is_split", "free_amount", "shop_free_amount", "platform_free_amount",
)


async def import_orders(session, records: list[dict], *, captured_at: datetime, offline_shop_ids: set[str],
                        verified_receipts: dict | None = None) -> dict:
    """A complete collection is written atomically. Older collections cannot overwrite newer ones."""
    if captured_at.tzinfo is None:
        raise ValueError("captured_at must include a time zone")
    dedup = {}
    for row in records:
        channel = business_channel(row, offline_shop_ids)
        if not channel:
            continue
        order_id = int(row["order_id"])
        if not 0 < order_id < 2**63:
            raise ValueError("Invalid 聚水潭 order ID")
        ordered_at = datetime.fromisoformat(row["ordered_at"])
        if ordered_at.tzinfo is None:
            ordered_at = ordered_at.replace(tzinfo=BUSINESS_TZ)
        payload = {field: row.get(field) for field in ORDER_FIELDS}
        # Only order-level labels are settlement evidence. Replace both flags on
        # every fresh snapshot so removing a label also revokes its effect.
        labels = {s.strip() for s in str(row.get("labels") or "").replace("，", ",").split(",")}
        payload["finance_settled"] = "已收款（财务用）" in labels
        payload["monthly_billing"] = "月结（业务用）" in labels
        receipt = (verified_receipts or {}).get(order_id)
        if receipt and receipt.get("tax_in_price"):
            payload["gross_quote_version_id"] = receipt["version_id"]
        if receipt and receipt.get("tax_note"):
            # Only a verified CRM submission can supply tax facts. Staff notes are not payments.
            payload["quote_tax"] = {
                "tax_amount": receipt["tax_amount"],
                "gross_total": receipt["gross_total"],
                "note_matches": row.get("crm_tax_note") == receipt["tax_note"],
            }
        for field in ("original_order_id", "split_checked"):
            if row.get(field):
                payload[field] = row[field]
        if row.get("verification_lines") and not row.get("unsupported_currency"):
            payload["verification_lines"] = [
                {k: line.get(k) for k in ("sku", "type", "qty", "price", "amount")}
                for line in row["verification_lines"]
            ]
        if row.get("is_merge"):
            payload["is_merge"] = True
        if row.get("fulfillment_lines"):
            payload["fulfillment_lines"] = [
                {key: item.get(key) for key in ("oi_id", "unit", "sku", "quantity", "type")}
                for item in row["fulfillment_lines"]
            ]
        payload["items"] = [
            {**{field: item.get(field) for field in ("sku", "name", "quantity", "price", "bundle", "gift")},
             **({"amount": item["amount"]} if "amount" in item and not row.get("unsupported_currency") else {})}
            for item in row.get("items", [])
        ]
        payload["channel"] = channel
        dedup[order_id] = {
            "order_id": order_id, "ordered_at": ordered_at.astimezone(UTC),
            "online_order_no": row.get("online_order_no"), "synced_at": captured_at.astimezone(UTC),
            "payload": payload,
        }
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    db_rows = list(dedup.values())
    # Keep independently verified figures across identical order refreshes.
    reviewing = [oid for oid, item in dedup.items() if item["payload"].get("sales_review")]
    for offset in range(0, len(reviewing), 500):
        previous = await session.execute(select(JstOrder.order_id, JstOrder.payload).where(
            JstOrder.order_id.in_(reviewing[offset:offset+500])))
        for oid, old in previous.all():
            new = dedup[oid]["payload"]
            if old.get("sales_review") == new["sales_review"] and old.get("verified_sales"):
                new["verified_sales"] = old["verified_sales"]
    changed = 0
    for offset in range(0, len(db_rows), 500):
        stmt = insert(JstOrder).values(db_rows[offset:offset + 500])
        payload = stmt.excluded.payload
        for field in ("original_order_id", "split_checked"):
            old = JstOrder.payload[field].as_string()
            if insert is sqlite_insert:
                copied = func.json_set(payload, f"$.{field}", func.json(JstOrder.payload.op("->")(field)))
            else:
                copied = cast(func.jsonb_set(
                    cast(payload, JSONB), cast([field], ARRAY(Text)),
                    cast(JstOrder.payload[field], JSONB),
                ), JSON)
            payload = case(
                (stmt.excluded.payload[field].as_string().is_(None) & old.is_not(None), copied),
                else_=payload,
            )
        result = await session.execute(stmt.on_conflict_do_update(
            index_elements=[JstOrder.order_id],
            set_={field: getattr(stmt.excluded, field) for field in (
                "ordered_at", "online_order_no", "synced_at",
            )} | {"payload": payload},
            where=JstOrder.synced_at < stmt.excluded.synced_at,
        ))
        changed += result.rowcount
    return {"eligible": len(db_rows), "changed": changed}


def confirmed_outbound_filters():
    return JstShipment.status == "Confirmed", JstShipment.io_date.is_not(None)


def original_order_id(order=JstOrder):
    return order.q_original_order_id


def shipment_order_key():
    return func.coalesce(original_order_id(), JstShipment.o_id)


def shipment_candidate_ids(roots):
    """按索引取原单和拆单的候选单号。调用方仍须核对归并后的原单键与可见范围。"""
    ids = select(JstShipment.o_id).where(JstShipment.o_id.in_(roots)).union_all(
        select(JstOrder.order_id).where(JstOrder.q_original_order_id.in_(roots))
    ).cte()
    return select(ids.c.o_id)


def grouped_outbound(roots, *, owner_ids=None, include_cancelled=True):
    """Read visible physical batches for logical orders, retaining child IDs."""
    key = shipment_order_key()
    stmt = (select(key, JstShipment).outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
            .where(key.in_(roots), *confirmed_outbound_filters()))
    candidates = None
    if isinstance(roots, (list, tuple, set)) and 0 < len(roots) <= 6000:
        # 跨表 COALESCE 无法直接查索引。先按本页原单号和拆单关联找物理单号，
        # 再沿用原条件校验，避免把本身也是子单的编号误算成另一张原单。
        candidates = shipment_candidate_ids(roots)
        stmt = stmt.where(JstShipment.o_id.in_(candidates))
    if owner_ids is not None:
        stmt = stmt.where(JstShipment.o_id.in_(assigned_orders_stmt(owner_ids, candidates=candidates)))
    if not include_cancelled:
        status = JstOrder.q_status
        stmt = stmt.where(or_(status.is_(None), status.not_in(("Cancelled", "SentCancelled", "Delete"))))
    return stmt.order_by(JstShipment.io_date, JstShipment.id)


async def shipped_order_ids(session, order_ids: list[int]) -> set[int]:
    if not order_ids:
        return set()
    return set((await session.scalars(select(JstShipment.o_id).where(
        *confirmed_outbound_filters(), JstShipment.o_id.in_(order_ids),
    ).distinct())).all())


async def import_shipped_orders(session, records: list[dict], *, captured_at: datetime, offline_shop_ids: set[str]) -> dict:
    incoming_ids = {int(row["order_id"]) for row in records}
    submitted_shops = set()
    linked = {}
    # CRM 已核实过的回执单即使未出库也要保留快照，用来感知聚水潭侧的取消/付款变化。
    for row in records:
        if not str(row.get("online_order_no") or "").startswith("CRM-") or row.get("original_order_id"):
            continue
        from app.modules.quote.jst_order_submit import verified_link

        receipt = await verified_link(session, row["online_order_no"], row.get("shop_id"), row["order_id"])
        if receipt:
            linked[int(row["order_id"])] = receipt
            submitted_shops.add(str(row["shop_id"]))
    eligible = await shipped_order_ids(session, list(incoming_ids))
    roots = {row["original_order_id"] for row in records if int(row["order_id"]) in eligible
             and row.get("original_order_id")}
    # A payment-only update may contain the original without any of its shipped children.
    remaining = incoming_ids - eligible - roots - set(linked)
    if remaining:
        parent = original_order_id()
        roots.update((await session.scalars(
            select(parent).join(JstShipment, JstShipment.o_id == JstOrder.order_id)
            .where(parent.in_(remaining), *confirmed_outbound_filters()).distinct(),
        )).all())
    accepted = eligible | roots | set(linked)
    visible = [row for row in records if int(row["order_id"]) in accepted]
    outcome = await import_orders(
        session, visible, captured_at=captured_at, offline_shop_ids=offline_shop_ids | submitted_shops,
        verified_receipts=linked,
    )
    if linked:
        from sqlalchemy import update
        for order_id, receipt in linked.items():
            await session.execute(update(JstOrder).where(
                JstOrder.order_id == order_id, JstOrder.quote_version_id.is_(None),
            ).values(quote_version_id=receipt["version_id"], quote_customer_id=receipt["customer_id"],
                     quote_freight=Decimal(receipt["freight"])))
        from app.modules.quote.jst_order_submit import sync_external_cancellation
        for row in visible:
            receipt = linked.get(int(row["order_id"]))
            if receipt:
                await sync_external_cancellation(session, receipt, row)
    return outcome


async def fill_distributor_names(session, rows):
    from app.modules.shipment.model import JstDrpPartner

    missing = [row for row in rows if row.get("channel") == "供销分销"
               and row.get("distributor_id") and not (row.get("distributor_name") or "").strip()]
    if not missing:
        return
    ids = {str(row["distributor_id"]) for row in missing}
    names = dict((await session.execute(
        select(JstDrpPartner.drp_co_id, JstDrpPartner.name).where(JstDrpPartner.drp_co_id.in_(ids))
    )).all())
    for row in missing:
        row["distributor_name"] = (names.get(str(row["distributor_id"])) or "").strip() or None


def shipment_order_fields(batch: JstShipment) -> dict:
    fields = {
        "online_order_no": batch.so_id,
        "shop": batch.shop_name,
        "shop_id": batch.shop_id,
        "order_type": batch.order_type,
        "labels": batch.labels,
        "buyer_id": batch.buyer_id,
        "distributor_id": batch.drp_co_id_from,
        "sales_staff_name": batch.sales_staff_name,
    }
    shops = {shop.strip() for shop in settings.jst_order_offline_shop_ids.split(",")}
    fields["channel"] = business_channel(fields, shops)
    return fields


def quote_submission_filter(root):
    """Only verified CRM submissions. A later manual quote link is not a submission."""
    from app.core.audit import AuditLog
    receipts = select(cast(AuditLog.after_data["order_id"].as_string(), String)).where(
        AuditLog.business_type == "quote", AuditLog.business_id.is_not(None),
        AuditLog.action == "jst_order_submission_verified",
    ).correlate(None)
    return cast(root, String).in_(receipts)


def supply_flag():
    supply = or_(func.coalesce(JstOrder.q_channel, "") == "供销分销",
                 func.coalesce(JstShipment.order_type, "").contains("供销Plus"))
    return case((supply, 1), else_=0).label("supply")


def offline_flag():
    prefixes = [p.strip() for p in settings.jst_shipment_offline_prefixes.split(",") if p.strip()]
    offline = or_(JstOrder.q_channel.in_(("线下批发", "业务月结")),
                  JstShipment.labels.contains("月结（业务用）"),
                  *(JstShipment.shop_name.startswith(p, autoescape=True) for p in prefixes))
    return case((offline, 1), else_=0).label("offline")


def daily_fee_flag():
    from app.modules.shipment.model import JstShipmentItem as Item
    from app.modules.shipment.outbound_cost import fee_name, fee_skus
    lines = select(Item.id).where(Item.shipment_id == JstShipment.id)
    is_fee = fee_name(Item.name) | func.coalesce(Item.sku_id, "").in_(fee_skus())
    fee = lines.exists() & ~lines.where(~is_fee).exists()
    return case((fee, 1), else_=0).label("daily_fee")


def center_scope(batches, receipt):
    """订单、回款按整单共用同一范围，分批出库不重复计单。"""
    return receipt | ((func.max(batches.c.offline) == 1)
                      & (func.max(batches.c.supply) == 0)
                      & (func.min(batches.c.daily_fee) == 0))


async def read_orders(
    session, start: date | None, end: date | None, page: int, order_no: str | None,
    *, owner_ids: list[int] | None, sort: Literal["newest", "oldest"], include_cancelled: bool = True,
    page_size: int = 20, shipped_only: bool = False, business_only: bool = False, daily_fee: bool = False, distribution: bool = False,
    group_view: Literal["all", "customers", "pending"] | None = None, group_key: str | None = None,
    quote_only: bool = False, order_center: bool = False, quote_matched: bool | None = None,
    include_overview: bool = False, summary_only: bool = False, detail_code: str | None = None, refresh_roots: list[int] | None = None,
) -> dict:
    if start is None or end is None:
        if not shipped_only or start is not None or end is not None:
            raise ValueError("需要完整的查询日期区间")
        start_at = end_at = None
    else:
        start_at = business_day_start(start.year, start.month, start.day)
        day_after = end + timedelta(days=1)
        end_at = business_day_start(day_after.year, day_after.month, day_after.day)
    if (shipped_only and distribution and (summary_only or detail_code is not None)
            and owner_ids is None and not include_cancelled and not (order_no or '').strip()
            and refresh_roots is None):
        from .distribution_rollup import cached_page
        cached = await cached_page(session, start, end, page, page_size, detail_code)
        if cached is not None:
            return cached
    assigned_ids = assigned_orders_stmt(owner_ids) if owner_ids is not None else None
    external_scope = []
    if not include_cancelled:
        status = JstOrder.q_status
        external_scope.append(or_(status.is_(None), status.not_in(("Cancelled", "SentCancelled", "Delete"))))
    kw = f"%{order_no.strip()}%" if order_no and order_no.strip() else None
    if kw:
        # payload 里的店铺/业务员只在 PG 能用 ->> 取，SQLite（单测）走 json_extract。
        def payload_text(key: str):
            if session.get_bind().dialect.name == "sqlite":
                return func.json_extract(JstOrder.payload, f"$.{key}")
            return JstOrder.payload.op("->>")(key)

        shipment_match = select(JstShipment.o_id).where(
            *(confirmed_outbound_filters() if shipped_only else ()),
            or_(
                JstShipment.so_id.ilike(kw),
                cast(JstShipment.io_id, String).ilike(kw),
                JstShipment.shop_name.ilike(kw),
                JstShipment.receiver_name.ilike(kw),
                JstShipment.shop_buyer_id.ilike(kw),
                JstShipment.buyer_id.ilike(kw),
                JstShipment.drp_co_id_from.ilike(kw),
                JstShipment.sales_staff_name.ilike(kw),
                JstShipment.customer_id.in_(select(Customer.id).where(Customer.name.ilike(kw))),
                JstShipment.sales_owner_id.in_(select(User.id).where(User.name.ilike(kw))),
            ),
        )
        jst_metadata_match = or_(
            JstOrder.online_order_no.ilike(kw),
            payload_text("shop").ilike(kw),
            payload_text("distributor_name").ilike(kw),
            payload_text("distributor_id").ilike(kw),
            payload_text("sales_staff_name").ilike(kw),
        )
        crm_match = or_(
            SalesOrder.order_no.ilike(kw),
            SalesOrder.jst_o_id.ilike(kw),
            SalesOrder.customer_id.in_(select(Customer.id).where(Customer.name.ilike(kw))),
            SalesOrder.owner_id.in_(select(User.id).where(User.name.ilike(kw))),
        )
    else:
        crm_match = None
    if shipped_only and (group_view or order_center) and session.get_bind().dialect.name == "postgresql":
        # Compiling the grouping expressions costs more than running them.
        from sqlalchemy import text
        await session.execute(text("SET LOCAL jit = off"))
    if shipped_only:
        # Apply the date range after picking the first batch so a later batch cannot re-list the order.
        key = shipment_order_key()
        batches = (select(key.label("order_key"), JstShipment.o_id, JstShipment.io_date)
                   .outerjoin(JstOrder, JstOrder.order_id == JstShipment.o_id)
                   .where(*confirmed_outbound_filters(), JstShipment.o_id.is_not(None), *external_scope))
        if quote_only:
            batches = batches.where(quote_submission_filter(key))
        if order_center and quote_matched is True:
            # 默认页仅查已关联报价的订单。按原单号预筛选，保留所有兄弟批次，
            # 之后仍按可见范围判断关联、首批时间、供销与运费，不能由此扩大权限。
            linked = JstOrder.quote_version_id.is_not(None)
            candidates = select(JstOrder.order_id).where(linked).union_all(
                select(JstOrder.q_original_order_id).where(linked, JstOrder.q_original_order_id.is_not(None))
            )
            batches = batches.where(key.in_(candidates) | quote_submission_filter(key))
        if refresh_roots is not None:
            batches = batches.where(key.in_(refresh_roots))
        if assigned_ids is not None:
            batches = batches.where(JstShipment.o_id.in_(assigned_ids))
        if group_view:
            from app.modules.shipment.model import JstBuyerLink
            business_only = True
            buyer = func.nullif(func.nullif(func.trim(JstShipment.buyer_id), ""), "0")
            batches = batches.outerjoin(JstBuyerLink, JstBuyerLink.buyer_id == buyer).add_columns(
                func.coalesce(JstShipment.customer_id, JstOrder.quote_customer_id,
                              JstBuyerLink.customer_id).label("customer"),
                buyer.label("buyer"), JstShipment.shop_buyer_id.label("account"))
        if business_only or distribution or order_center:
            # 按整单判断，保留首批日期和拆单归并。缺少订单快照时用出库单识别分销。
            # 月结是结算方式。任一批次有供销证据即按分销展示，已关联报价仍优先。
            batches = batches.add_columns(
                supply_flag(),
                case((JstOrder.quote_version_id.is_not(None), 1), else_=0).label("quoted"),
            )
        if order_center:
            batches = batches.add_columns(offline_flag())
        if business_only or distribution or daily_fee or order_center:
            batches = batches.add_columns(daily_fee_flag())
        batch_rows = batches.cte()
        listing = (
            select(batch_rows.c.order_key.label("record_id"), func.min(batch_rows.c.io_date).label("ordered_at"),
                   literal("jst").label("origin"))
            .group_by(batch_rows.c.order_key)
        )
        if order_center:
            # 整单判断，不能先过滤批次导致首批日期变化。报价转单始终保留。
            receipt = quote_submission_filter(batch_rows.c.order_key).is_(True)
            listing = listing.having(center_scope(batch_rows, receipt)).add_columns(receipt.label("from_quote"))
            if quote_matched is not None:
                linked_roots = select(JstOrder.order_id).where(JstOrder.quote_version_id.is_not(None))
                matched = receipt | (func.max(batch_rows.c.quoted) == 1) | batch_rows.c.order_key.in_(linked_roots)
                listing = listing.having(matched if quote_matched else ~matched)
            # 订单中心只展示已关账日期（截至昨日首批出库）的订单，当天出库单不进入列表。
            today = today_business()
            today_start = business_day_start(today.year, today.month, today.day)
            listing = listing.having(func.min(batch_rows.c.io_date) < today_start)
        if business_only or distribution or daily_fee:
            listing = listing.having(func.min(batch_rows.c.daily_fee) == int(daily_fee))
        if start_at is not None:
            listing = listing.having(func.min(batch_rows.c.io_date) >= start_at, func.min(batch_rows.c.io_date) < end_at)
        if business_only or distribution:
            quoted = select(JstOrder.order_id).where(JstOrder.quote_version_id.is_not(None))
            business = or_(func.max(batch_rows.c.supply) == 0,
                           func.max(batch_rows.c.quoted) == 1, batch_rows.c.order_key.in_(quoted))
            if distribution:
                from .distribution import distributor_summary
                return await distributor_summary(session, listing.having(~business), owner_ids,
                                                 include_cancelled, order_no, page, page_size,
                                                 summary_only=summary_only, detail_code=detail_code,
                                                 refresh_roots=refresh_roots)
            listing = listing.having(business)
        if kw:
            metadata_match = select(JstOrder.order_id).where(jst_metadata_match)
            matching_roots = select(batch_rows.c.order_key).where(or_(
                cast(batch_rows.c.o_id, String).ilike(kw), batch_rows.c.o_id.in_(metadata_match),
                batch_rows.c.order_key.in_(metadata_match), batch_rows.c.o_id.in_(shipment_match),
            ))
            listing = listing.where(or_(
                cast(batch_rows.c.order_key, String).ilike(kw), batch_rows.c.order_key.in_(matching_roots),
            ))
        if group_view:
            from .distribution import customer_listing
            listing = await customer_listing(session, listing, batch_rows, group_view, group_key,
                                             owner_ids, include_cancelled, page, page_size, overview=summary_only,
                                             include_overview=include_overview and group_key is None)
            if group_key is None or summary_only:
                return listing
    else:
        if assigned_ids is not None:
            external_scope.append(JstOrder.order_id.in_(assigned_ids))
        jst_match = or_(cast(JstOrder.order_id, String).ilike(kw), jst_metadata_match,
                        JstOrder.order_id.in_(shipment_match)) if kw else None
        external = select(
            JstOrder.order_id.label("record_id"), JstOrder.ordered_at.label("ordered_at"), literal("jst").label("origin"),
        ).where(*external_scope, JstOrder.ordered_at >= start_at, JstOrder.ordered_at < end_at)
        crm = select(
            SalesOrder.id.label("record_id"), SalesOrder.created_at.label("ordered_at"), literal("crm").label("origin"),
        ).where(
            SalesOrder.created_at >= start_at, SalesOrder.created_at < end_at,
            ~exists(select(JstOrder.order_id).where(
                *external_scope, cast(JstOrder.order_id, String) == SalesOrder.jst_o_id,
                JstOrder.ordered_at >= start_at, JstOrder.ordered_at < end_at,
                *([jst_match] if jst_match is not None else []),
            )),
        )
        if not include_cancelled:
            crm = crm.where(SalesOrder.status != "cancelled")
        if owner_ids is not None:
            crm = crm.where(SalesOrder.owner_id.in_(owner_ids))
        if jst_match is not None:
            external = external.where(jst_match)
            crm = crm.where(crm_match)
        listing = external.union_all(crm)

    union = listing.subquery()
    columns = (union.c.ordered_at, union.c.origin, union.c.record_id)
    order_by = [column.desc() if sort == "newest" else column.asc() for column in columns]
    # 复杂聚合只执行一次，页码超出范围才单独回查总数。
    keys = (await session.execute(
        select(union, func.count().over().label("total")).order_by(*order_by)
        .offset((page - 1) * page_size).limit(page_size),
    )).all()
    total = keys[0].total if keys else 0
    if not keys and page > 1:
        total = await session.scalar(select(func.count()).select_from(union))
    external_ids = [key.record_id for key in keys if key.origin == "jst"]
    crm_ids = [key.record_id for key in keys if key.origin == "crm"]
    by_external = {
        order.order_id: order for order in (await session.scalars(
            select(JstOrder).where(JstOrder.order_id.in_(external_ids)),
        )).all()
    } if external_ids else {}
    by_crm = {
        order.id: (order, customer, owner) for order, customer, owner in (await session.execute(
            select(SalesOrder, Customer.name, User.name).outerjoin(Customer, Customer.id == SalesOrder.customer_id)
            .outerjoin(User, User.id == SalesOrder.owner_id).where(SalesOrder.id.in_(crm_ids)),
        )).all()
    } if crm_ids else {}
    result = []
    for key in keys:
        if key.origin == "jst":
            order = by_external.get(key.record_id)
            if shipped_only and owner_ids is not None and order and order.payload.get("status") == "Split":
                order = None  # A parent snapshot can include goods from children outside the viewer's scope.
            payload = (order.payload or {}) if order else {}
            result.append({
                **{k: v for k, v in payload.items() if k not in ("service_parent_id", "service_case_id")},
                "origin": "jst", "order_id": str(key.record_id),
                "order_no": str(key.record_id), "online_order_no": order.online_order_no if order else None,
                "ordered_at": to_business(order.ordered_at).strftime("%Y-%m-%d %H:%M:%S") if order else None,
                "has_order_snapshot": order is not None,
                **({"from_quote": bool(key.from_quote)} if order_center and shipped_only else {}),
                **({"first_shipped_at": to_business(key.ordered_at).strftime("%Y-%m-%d %H:%M:%S")}
                   if shipped_only else {}),
            })
        else:
            order, customer, owner = by_crm[key.record_id]
            result.append({
                "origin": "crm", "order_id": f"crm-{order.id}", "order_no": order.order_no, "online_order_no": None,
                "shop": None, "ordered_at": to_business(order.created_at).strftime("%Y-%m-%d %H:%M:%S"),
                "status": order.status, "channel": "CRM 自建", "customer_name": customer,
                "salesperson_name": owner, "amount": str(order.total_amount) if order.currency == "CNY" else None,
                "unsupported_currency": order.currency != "CNY", "crm_order_id": order.id,
                "crm_order_no": order.order_no, "items": [], "shipments": [], "confirmed_goods": [],
            })
    return {"items": result, "total": total, "has_next": total > page * page_size}
