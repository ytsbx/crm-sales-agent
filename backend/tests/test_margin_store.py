"""核算结果保留精度、缺值和个人/公司口径。PG 测试须指定已迁移的独立本地库。"""
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.modules.analytics import margin_store as store
from app.modules.analytics.customer_margin import margin_report
from app.modules.integration.model import ExternalRecord
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment.model import JstFreightBill, JstShipment


def test_margin_facts_roundtrip():
    s = SimpleNamespace(id=12, o_id=701, customer_id=994, raw={"buyer": "不可持久化"})
    zero, amount = Decimal("0.0000"), Decimal("123456789123.2345")
    rows = ({12: amount}, {701: 12}, {12: zero}, {12: None}, {12: zero},
            {12: (zero, None)}, {}, {12: dict(product_gross=amount, company_only=True,
                                              adjustment=Decimal("-1.2520"))})
    data = store._encode(s, rows)
    assert "buyer" not in data and "994" not in data and "123456789123.2345" in data
    result = tuple({} for _ in rows)
    store.restore([(s, json.loads(data))], result)
    assert result == rows and str(result[4][12]) == "0.0000"
    unknown = ({}, {}, {}, {12: None}, {12: None}, {}, {}, {})
    result = tuple({} for _ in unknown)
    store.restore([(s, json.loads(store._encode(s, unknown)))], result)
    assert result == unknown


@pytest.mark.anyio
async def test_history_before_and_after_refresh(monkeypatch):
    dsn = os.getenv("CRM_MARGIN_TEST_URL")
    if not dsn:
        pytest.skip("需指定独立本地 PostgreSQL CRM_MARGIN_TEST_URL")
    url = make_url(dsn)
    assert url.drivername == "postgresql+asyncpg" and url.database.endswith("_iso_test")
    assert url.query.get("host", url.host or "").startswith(("/private/tmp/", "/tmp/"))
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as session:
            await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            assert await session.scalar(text("SELECT current_database()")) == url.database
            for table in ("jst_shipments", "jst_orders", "jst_freight_bills", "jst_shipment_items",
                          "external_records", "audit_logs", "customer_margin_facts"):
                await session.execute(text(
                    f"CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING ALL) ON COMMIT DROP"))
            await _exercise(session, monkeypatch)
            await session.rollback()
    finally:
        await engine.dispose()


async def _exercise(db, monkeypatch):
    monkeypatch.setattr(store, "_MIN_WINDOW", 1)
    now = datetime.now(UTC)
    old = datetime(2021, 7, 2, 2, tzinfo=UTC)
    user = SimpleNamespace(data_scope="all", has=lambda p: p == "order:view")
    order = dict(amount="100.00", paid_amount="100.00", status="Sent", shop_id="1",
                 currency="CNY", channel="线下批发", order_type="普通订单")
    await db.execute(insert(JstOrder), [dict(order_id=1, ordered_at=old, synced_at=old, payload=order)])
    raw = dict(created="2021-07-02 10:00:00", currency="CNY", l_id="TEST1",
               items=[dict(name="商品", sku_id="TEST", qty="2", cost_price="30.00")])
    await db.execute(insert(JstShipment), [dict(id=3, io_id=2, o_id=1, status="Confirmed", raw=raw,
                      io_date=old, order_type="普通订单", shop_id="1", shop_name="线下批发")])
    await db.execute(insert(JstFreightBill), [dict(io_id=2, o_id=1, tracking="TEST1", shop_id="1",
                      checked_at=old, shipped_on=old.date(), amount=Decimal("5"))])

    async def check(gross, changed):
        async def read():
            view = await margin_report(db, date_from=old.date(), date_to=old.date(), user=user)
            assert view["shipment_count"] == 1 and view["by_customer"][0]["gross"] == gross
            return view
        original = await read()
        assert await store.sync(db, datetime.now(UTC)) == changed
        assert await read() == original
        assert await store.sync(db, datetime.now(UTC)) == 0

    await check(35, 1)
    await db.execute(update(JstOrder).values(payload=dict(order, amount="110", paid_amount="110")))
    await check(45, 1)
    await db.execute(delete(JstFreightBill))
    await check(None, 1)
    await db.execute(insert(ExternalRecord), [dict(id=5, system_type="jushuitan", shop_id="*",
                  object_type="order_after_sale", dedupe_key="a", order_key="1", external_id="a",
                  payload={"status": "WaitConfirm"}, first_seen_at=now, last_seen_at=now, raw_digest="a")])
    await check(None, 1)
    assert await db.scalar(select(store.Fact.shipment_id)) is None
    await db.execute(delete(ExternalRecord))
    await check(None, 1)
    await db.execute(update(store.Fact).values(checked_at=now-timedelta(days=8)))
    await check(None, 1)
