"""客户列表一次聚合全年与历史订单数，独立校验拆单、取消与补录原单。"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.modules.customer import router, stage
from app.modules.customer.model import Customer, CustomerFollower, Tag, customer_tags
from app.modules.order.jst_order_store import JstOrder
from app.modules.quote.model import Quote, QuoteVersion
from app.modules.sample.model import SampleRequest
from app.modules.settings.model import SystemSetting
from app.modules.shipment.model import JstShipment
from conftest import make_engine, make_user, SyncSessionAsAsync


@pytest.mark.anyio
async def test_list_counts_history_and_recent_from_one_shipment_query(monkeypatch):
    now = datetime(2026, 12, 24, 10, tzinfo=UTC)
    cutoff = now - timedelta(days=365)
    monkeypatch.setattr(stage, "now_business", lambda: now)
    engine = make_engine()
    try:
        for model in (SystemSetting, Tag, JstShipment, JstOrder, Quote, QuoteVersion, SampleRequest):
            model.__table__.create(engine, checkfirst=True)
        customer_tags.create(engine, checkfirst=True)
        with Session(engine) as db:
            session = SyncSessionAsAsync(db)
            user = make_user(1, permissions=("customer:view",))
            db.add_all([Customer(id=i, name=f"客户{i}") for i in (1, 2, 3)])
            db.add_all([CustomerFollower(customer_id=i, user_id=1, source="manual") for i in (1, 2)])

            def order(oid, ordered=now, **payload):
                return JstOrder(order_id=oid, ordered_at=ordered, synced_at=now, payload=payload)

            db.add_all([
                order(10, cutoff), order(11, original_order_id=10), order(12, original_order_id=10),
                order(20, cutoff - timedelta(seconds=1)), order(30, status="Cancelled"),
                order(31, original_order_id=30), order(40, status="SentCancelled"), order(50),
            ])
            db.add_all(
                JstShipment(io_id=i, o_id=oid, customer_id=cid, shop_id="store", status="Confirmed")
                for i, (oid, cid) in enumerate([(11, 1), (12, 1), (12, 1), (20, 1), (31, 1),
                                                (40, 1), (60, 2), (50, 3)], 1)
            )
            db.commit()
            reads = []
            event.listen(engine, "before_cursor_execute", lambda *args: reads.append(args[2]))

            async def check():
                history = await stage.historical_order_counts_map(session, [1, 2])
                recent = await stage.historical_order_counts_map(session, [1, 2], since=cutoff)
                reads.clear()
                data = (await router.list_customers(user=user, session=session, page=1, page_size=20))["data"]
                assert sum("FROM jst_shipments" in sql for sql in reads) == 1
                assert data["total"] == 2
                result = {item["id"]: (item["historical_order_count"], item["recent_order_count"])
                          for item in data["items"]}
                assert result == {cid: (history.get(cid, 0), recent.get(cid, 0)) for cid in (1, 2)}
                return result

            assert await check() == {1: (3, 1), 2: (1, 0)}
            db.add(order(60))
            db.get(JstOrder, 10).payload = {"status": "Cancelled"}
            db.commit()
            assert await check() == {1: (3, 0), 2: (1, 1)}
    finally:
        engine.dispose()
