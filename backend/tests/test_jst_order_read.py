from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.modules.order import jst_order_read
from app.modules.order.router import get_jst_order_shipment, list_jst_orders
from app.modules.order.jst_order_store import JstOrder, import_orders, read_orders
from app.modules.order.model import SalesOrder
from app.modules.customer.model import Customer
from app.modules.shipment.model import JstDrpLink, JstShipment, JstShipmentItem
from conftest import SyncSessionAsAsync, make_engine

DAY = date(2026, 12, 10)


def test_order_page_accepts_waiting_orders_and_drops_personal_fields():
    row = {"o_id": 123, "status": "WaitFConfirm", "pay_amount": "0",
           "paid_amount": "0", "seller_income_amount": "66", "receiver_mobile": "hidden", "items": [{"sku_id": "S1", "qty": "2"}]}
    payload = {"code": 0, "data": {"page_index": 1, "has_next": False, "orders": [row]}}
    order = jst_order_read.parse_page(payload, 1)["items"][0]
    assert order["order_id"] == "123" and order["amount"] == "0"
    assert order["status"] == "WaitFConfirm"
    assert order["items"][0]["quantity"] == "2"
    assert order["paid_amount"] == "0"
    assert "seller_income_amount" not in order
    assert "receiver_mobile" not in order
    del row["paid_amount"]
    assert jst_order_read.parse_page(payload, 1)["items"][0]["paid_amount"] is None
    row["paid_amount"] = "4"
    row["currency"] = "USD"
    order = jst_order_read.parse_page(payload, 1)["items"][0]
    assert order["amount"] is None and order["paid_amount"] is None and order["unsupported_currency"]
    with pytest.raises(ValueError):
        jst_order_read.parse_page(payload, 2)


def _business_order(order_id, **changes):
    return {
        "ordered_at": "2026-12-10 00:15:00", "online_order_no": None, "order_id": str(order_id),
        "status": "WaitConfirm", "shop_id": "7", "order_type": "普通订单", "amount": "12", **changes,
    }


@pytest.mark.anyio
async def test_order_center_filters_by_confirmed_owner_and_totals_only_confirmed_batches():
    engine = make_engine()
    JstOrder.__table__.create(engine, checkfirst=True)
    JstShipment.__table__.create(engine, checkfirst=True)
    JstShipmentItem.__table__.create(engine, checkfirst=True)
    JstDrpLink.__table__.create(engine, checkfirst=True)
    with Session(engine) as session:
        session.add_all([
            JstShipment(id=1, io_id=200, o_id=123, shop_id="7", status="Confirmed", sales_owner_id=2,
                        receiver_name="样例收件人", receiver_mobile="13800001234"),
            JstShipment(id=2, io_id=201, o_id=123, shop_id="7", status="WaitConfirm", sales_owner_id=2),
            JstShipment(id=3, io_id=202, o_id=123, shop_id="7", status="Delete", sales_owner_id=3,
                        receiver_name="取消收件人", receiver_mobile="13900005678"),
            JstShipment(id=4, io_id=203, o_id=124, shop_id="7", status="Confirmed", sales_owner_id=3,
                        receiver_name="下游收件人", receiver_mobile="13900005678"),
            JstShipment(id=5, io_id=204, o_id=125, shop_id="7", status="Confirmed", sales_owner_id=2),
            JstShipment(id=6, io_id=205, o_id=125, shop_id="7", status="Confirmed", sales_owner_id=3),
        ])
        session.flush()
        session.add_all([
            JstShipmentItem(shipment_id=1, ioi_id=10, sku_id="S1", name="货品", qty="1.5"),
            JstShipmentItem(shipment_id=2, ioi_id=11, sku_id="S1", name="货品", qty="6"),
            JstShipmentItem(shipment_id=3, ioi_id=12, sku_id="S1", name="货品", qty="3"),
        ])
        session.commit()
        db = SyncSessionAsAsync(session)
        supply = _business_order(124, order_type="供销Plus", distributor_name="样例分销商", distributor_id=800)
        await import_orders(db, [_business_order(i) for i in (123, 125, 126)] + [supply],
                            captured_at=datetime.now(UTC), offline_shop_ids={"7"})
        self_user = SimpleNamespace(id=2, data_scope="self")
        company_user = SimpleNamespace(id=2, data_scope="all")
        response = await list_jst_orders(DAY, DAY, page=1, page_size=20, online_no=None, user=self_user, session=db)
        row, = response["data"]["items"]
        assert row["order_id"] == "123"
        assert row["receiver_hints"] == [{"name": "样例收件人", "phone_tail": "1234"}]
        assert "13800001234" not in str(row)
        assert [batch["outbound_no"] for batch in row["shipments"]] == ["200", "201", "202"]
        assert row["confirmed_goods"] == [{"sku": "S1", "name": "货品", "quantity": "1.5"}]
        assert (await get_jst_order_shipment(123, 1, self_user, db))["data"]["items"][0]["ioi_id"] == 10
        for oid, shipment_id in ((124, 4), (125, 5), (123, 4)):
            with pytest.raises(AppError) as error:
                await get_jst_order_shipment(oid, shipment_id, self_user, db)
            assert error.value.http_status == 404
        all_orders = (await list_jst_orders(DAY, DAY, page=1, page_size=20, online_no=None, user=company_user, session=db))["data"]["items"]
        assert len(all_orders) == 4
        by_distributor = (await list_jst_orders(DAY, DAY, page=1, page_size=20, online_no="样例分销商", user=company_user, session=db))["data"]["items"]
        distributor_order, = by_distributor
        assert distributor_order["order_id"] == "124" and distributor_order["distributor_id"] == "800"
        assert distributor_order["receiver_hints"] == []
        assert not (await list_jst_orders(DAY, DAY, page=1, page_size=20, online_no="样例分销商", user=self_user, session=db))["data"]["items"]
        mine = (await list_jst_orders(DAY, DAY, page=1, page_size=20, online_no=None, user=company_user, session=db, mine=True))["data"]["items"]
        assert [order["order_id"] for order in mine] == ["123"]
    engine.dispose()


@pytest.mark.anyio
async def test_import_is_idempotent_and_only_newer_data_can_update_status():
    engine = make_engine()
    JstOrder.__table__.create(engine)
    with Session(engine) as session:
        db = SyncSessionAsAsync(session)
        stamp = datetime(2026, 12, 10, 2, tzinfo=UTC)
        retail = _business_order(99, shop_id="123")
        order = _business_order(15, paid_amount="0")
        imported = await import_orders(db, [retail, order, order], captured_at=stamp, offline_shop_ids={"7"})
        assert imported == {"eligible": 1, "changed": 1}
        duplicate = await import_orders(db, [order], captured_at=stamp, offline_shop_ids={"7"})
        assert duplicate["changed"] == 0
        newer = await import_orders(db, [{**order, "status": "Sent"}],
                                    captured_at=stamp + timedelta(hours=1), offline_shop_ids={"7"})
        assert newer["changed"] == 1
        stale = await import_orders(db, [order], captured_at=stamp, offline_shop_ids={"7"})
        assert stale["changed"] == 0
        row = await db.get(JstOrder, 15)
        assert row.payload["status"] == "Sent"
        assert row.payload["paid_amount"] == "0"
    engine.dispose()


@pytest.mark.anyio
async def test_combined_order_center_keeps_native_crm_and_deduplicates_linked_orders():
    engine = make_engine()
    JstOrder.__table__.create(engine)
    JstShipment.__table__.create(engine)
    with Session(engine) as session:
        db = SyncSessionAsAsync(session)
        customer = Customer(name="验收客户")
        session.add(customer)
        session.flush()
        # 00:15 Beijing is on the previous UTC day.
        stamp = datetime(2026, 12, 9, 16, 15, tzinfo=UTC)
        session.add_all([
            SalesOrder(order_no="SO-linked", customer_id=customer.id, jst_o_id="15", created_at=stamp),
            SalesOrder(order_no="SO-crm", customer_id=customer.id, created_at=stamp),
        ])
        session.flush()
        await import_orders(db, [_business_order(15), _business_order(16, shop_id="99")],
                            captured_at=stamp, offline_shop_ids={"7"})
        result = await read_orders(db, DAY, DAY, 1, None, owner_ids=None, sort="newest")
        assert {(r["origin"], r["order_no"]) for r in result["items"]} == {("jst", "15"), ("crm", "SO-crm")}
        assert result["total"] == 2
        exact = await read_orders(db, DAY, DAY, 1, "SO-linked", owner_ids=None, sort="oldest")
        assert exact["total"] == 1
    engine.dispose()


@pytest.mark.anyio
async def test_cancelled_filter_applies_before_count_and_preserves_unknown_status():
    engine = make_engine()
    JstOrder.__table__.create(engine)
    with Session(engine) as session:
        db = SyncSessionAsAsync(session)
        await import_orders(db, [
            _business_order(21, status="Cancelled"),
            _business_order(22, status=None),
            _business_order(23, status="SentCancelled"),
        ], captured_at=datetime.now(UTC), offline_shop_ids={"7"})
        filtered = await read_orders(db, DAY, DAY, 1, None, owner_ids=None, sort="newest", include_cancelled=False)
        assert filtered["total"] == 1
        assert filtered["items"][0]["order_id"] == "22"
        all_orders = await read_orders(db, DAY, DAY, 1, None, owner_ids=None, sort="newest", include_cancelled=True)
        assert all_orders["total"] == 3
    engine.dispose()
