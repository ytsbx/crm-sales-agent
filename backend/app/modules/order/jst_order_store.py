"""Persist 聚水潭 order records independently of CRM accounting orders."""

import asyncio
import json
import os
from pathlib import Path
from datetime import UTC, date, datetime, timedelta
from typing import Literal

from sqlalchemy import BigInteger, DateTime, JSON, String, cast, exists, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped, mapped_column

from app.core.base import Base
from app.core.config import settings
from app.core.timebase import BUSINESS_TZ, business_day_start, to_business
from app.modules.customer.model import Customer
from app.modules.order.jst_order_read import assigned_orders_stmt, business_channel
from app.modules.order.model import SalesOrder
from app.modules.shipment.model import JstShipment
from app.modules.user.model import User


async def read_page(params, *, after_sales=False):
    helper = Path(__file__).with_name("jst_order_read.py")
    process = await asyncio.create_subprocess_exec(
        settings.jst_product_reader_python, str(helper), settings.jst_product_bridge_root,
        json.dumps(params), *(("--after-sales",) if after_sales else ()),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "TZ")},
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=30)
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


ORDER_FIELDS = (
    "shop", "shop_id", "status", "order_type", "buyer_id", "distributor_id", "sales_staff_name",
    "amount", "paid_amount", "paid_at", "unsupported_currency", "distributor_name",
)


async def import_orders(session, records: list[dict], *, captured_at: datetime, offline_shop_ids: set[str]) -> dict:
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
        payload["items"] = [
            {field: item.get(field) for field in ("sku", "name", "quantity")} for item in row.get("items", [])
        ]
        payload["channel"] = channel
        dedup[order_id] = {
            "order_id": order_id, "ordered_at": ordered_at.astimezone(UTC),
            "online_order_no": row.get("online_order_no"), "synced_at": captured_at.astimezone(UTC),
            "payload": payload,
        }
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    db_rows = list(dedup.values())
    changed = 0
    for offset in range(0, len(db_rows), 500):
        stmt = insert(JstOrder).values(db_rows[offset:offset + 500])
        result = await session.execute(stmt.on_conflict_do_update(
            index_elements=[JstOrder.order_id],
            set_={field: getattr(stmt.excluded, field) for field in (
                "ordered_at", "online_order_no", "synced_at", "payload",
            )},
            where=JstOrder.synced_at < stmt.excluded.synced_at,
        ))
        changed += result.rowcount
    return {"eligible": len(db_rows), "changed": changed}


def confirmed_outbound_filters():
    return JstShipment.status == "Confirmed", JstShipment.io_date.is_not(None)


async def shipped_order_ids(session, order_ids: list[int]) -> set[int]:
    if not order_ids:
        return set()
    return set((await session.scalars(select(JstShipment.o_id).where(
        *confirmed_outbound_filters(), JstShipment.o_id.in_(order_ids),
    ).distinct())).all())


async def import_shipped_orders(session, records: list[dict], *, captured_at: datetime, offline_shop_ids: set[str]) -> dict:
    eligible = await shipped_order_ids(session, [int(row["order_id"]) for row in records])
    return await import_orders(
        session, [row for row in records if int(row["order_id"]) in eligible],
        captured_at=captured_at, offline_shop_ids=offline_shop_ids,
    )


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


async def read_orders(
    session, start: date, end: date, page: int, order_no: str | None,
    *, owner_ids: list[int] | None, sort: Literal["newest", "oldest"], include_cancelled: bool = True,
    page_size: int = 20, shipped_only: bool = False,
) -> dict:
    start_at = business_day_start(start.year, start.month, start.day)
    day_after = end + timedelta(days=1)
    end_at = business_day_start(day_after.year, day_after.month, day_after.day)
    assigned_ids = assigned_orders_stmt(owner_ids) if owner_ids is not None else None
    external_scope = []
    if not include_cancelled:
        status = JstOrder.payload["status"].as_string()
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
    if shipped_only:
        # Apply the date range after picking the first batch so a later batch cannot re-list the order.
        first_outbound = (
            select(JstShipment.o_id, func.min(JstShipment.io_date).label("first_shipped_at"))
            .where(*confirmed_outbound_filters(), JstShipment.o_id.is_not(None), JstShipment.io_date < end_at)
            .group_by(JstShipment.o_id)
            .subquery()
        )
        listing = (
            select(first_outbound.c.o_id.label("record_id"), first_outbound.c.first_shipped_at.label("ordered_at"),
                   literal("jst").label("origin"))
            .outerjoin(JstOrder, first_outbound.c.o_id == JstOrder.order_id)
            .where(*external_scope, first_outbound.c.first_shipped_at >= start_at)
        )
        if assigned_ids is not None:
            listing = listing.where(first_outbound.c.o_id.in_(assigned_ids))
        if kw:
            listing = listing.where(or_(
                cast(first_outbound.c.o_id, String).ilike(kw),
                jst_metadata_match,
                first_outbound.c.o_id.in_(shipment_match),
            ))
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
    total = await session.scalar(select(func.count()).select_from(union))
    keys = (await session.execute(
        select(union).order_by(*order_by).offset((page - 1) * page_size).limit(page_size),
    )).all()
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
            payload = (order.payload or {}) if order else {}
            result.append({
                **payload, "origin": "jst", "order_id": str(key.record_id),
                "order_no": str(key.record_id), "online_order_no": order.online_order_no if order else None,
                "ordered_at": to_business(order.ordered_at).strftime("%Y-%m-%d %H:%M:%S") if order else None,
                "has_order_snapshot": order is not None,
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
