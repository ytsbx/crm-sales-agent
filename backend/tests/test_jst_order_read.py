from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.modules.customer.stage import historical_order_counts_map
from app.modules.integration.model import ExternalRecord, ExternalSyncWatermark
from app.modules.order import jst_order_read, jst_order_sync
from app.modules.order.jst_after_sales import import_after_sales
from app.modules.order.router import get_jst_order_detail, get_jst_order_shipment, list_jst_orders
from app.modules.order.jst_order_store import JstOrder, import_orders, import_shipped_orders, read_orders
from app.modules.order.model import SalesOrder
from app.modules.customer.model import Customer
from app.modules.shipment.model import JstDrpLink, JstShipment, JstShipmentItem, JstFreightBill
from app.modules.shipment.service import list_shipments
from conftest import SyncSessionAsAsync, make_engine

DAY = date(2026, 12, 10)


@pytest.mark.anyio
async def test_verified_jst_split_counts_original_once_and_keeps_visible_batches(monkeypatch):
    engine = make_engine()
    for model in (JstFreightBill, JstOrder, JstShipment, JstShipmentItem, ExternalRecord):
        model.__table__.create(engine, checkfirst=True)
    root, first, second = 7108383, 7108480, 7108481
    first_stamp = datetime(2026, 12, 10, 1, tzinfo=UTC)
    rows = [
        {"o_id": oid, "status": status, "is_split": split, "shop_id": "7", "so_id": "source-order",
         "outer_pay_id": payment, "order_date": "2026-12-10 00:15:00", "type": "普通订单",
         "pay_amount": amount, "paid_amount": amount}
        for oid, status, split, payment, amount in [
            (root, "Split", None, "same-payment", "118"),
            (first, "Sent", True, "same-payment", "0"),
            (second, "Sent", True, "same-payment", "118"),
            (7108490, "Sent", False, "same-payment", "22"),
            (7108491, "Sent", True, "another-payment", "33"),
        ]
    ]
    response = {"code": 0, "page_index": 1, "has_next": False, "orders": rows}
    records = jst_order_read.parse_page(response, 1)["items"]
    verified = jst_order_read.with_original_orders(records)
    assert [row.get("original_order_id") for row in verified] == [None, root, root, None, None]
    ambiguous = jst_order_read.with_original_orders(records + [
        {**records[0], "order_id": "7108384"},
    ])
    assert all(row.get("original_order_id") is None for row in ambiguous)
    assert all(row.get("original_order_id") is None
               for row in jst_order_read.with_original_orders(records[1:]))

    with Session(engine) as raw:
        db = SyncSessionAsAsync(raw)
        raw.add(Customer(id=10, name="隔离拆单客户"))
        raw.add_all([
            JstShipment(id=1, io_id=13791856, o_id=first, so_id="source-order", shop_id="7",
                        status="Confirmed", io_date=first_stamp, sales_owner_id=2, customer_id=10),
            JstShipment(id=2, io_id=13791857, o_id=second, so_id="source-order", shop_id="7",
                        status="Confirmed", io_date=first_stamp + timedelta(days=1), sales_owner_id=3, customer_id=10),
            JstShipment(id=3, io_id=13791858, o_id=first, so_id="source-order", shop_id="7",
                        status="Delete", io_date=first_stamp, sales_owner_id=2, customer_id=10),
        ])
        raw.commit()
        assert (await import_shipped_orders(db, verified, captured_at=first_stamp,
                                           offline_shop_ids={"7"}))["changed"] == 3
        # A newer incremental response without the parent cannot erase the verified link.
        await import_shipped_orders(db, records[1:3], captured_at=first_stamp + timedelta(minutes=1),
                                   offline_shop_ids={"7"})
        raw.commit()
        assert raw.get(JstOrder, first).payload["original_order_id"] == root
        assert raw.get(JstOrder, first).payload["split_checked"] is True
        assert "source_payment_id" not in raw.get(JstOrder, first).payload
        monkeypatch.setattr(jst_order_sync.settings, "jst_order_sync_enabled", False)
        full = SimpleNamespace(id=2, data_scope="all")
        scoped = SimpleNamespace(id=2, data_scope="self")
        _quote_receipts(raw, root)
        later = DAY + timedelta(days=1)

        listing = (await list_jst_orders(DAY, DAY, page=1, page_size=1, online_no=str(second),
                                         user=full, session=db))["data"]
        order, = listing["items"]
        assert listing["total"] == 1
        assert order["order_id"] == str(root) and order["paid_amount"] == "118"
        assert [batch["outbound_no"] for batch in order["shipments"]] == ["13791856", "13791857"]
        assert (await list_jst_orders(later, later, page=1, page_size=20, online_no=None,
                                      user=full, session=db))["data"]["total"] == 0
        detail = (await get_jst_order_detail(second, full, db))["data"]
        assert detail["order_id"] == str(root)
        assert [batch["internal_order_no"] for batch in detail["shipments"]] == [str(first), str(second)]
        assert (await get_jst_order_shipment(root, 2, full, db))["data"]["items"] == []
        restricted = (await get_jst_order_detail(root, scoped, db))["data"]
        assert [batch["outbound_no"] for batch in restricted["shipments"]] == ["13791856"]
        assert restricted["paid_amount"] is None and restricted["order_snapshot_restricted"]
        with pytest.raises(AppError):
            await get_jst_order_detail(second, scoped, db)
        with pytest.raises(AppError):
            await get_jst_order_shipment(root, 2, scoped, db)
        assert (await historical_order_counts_map(db, [10])) == {10: 1}
        items, count, _ = await list_shipments(db, customer_id=10, jst_o_id=root)
        assert count == 2 and {item["io_id"] for item in items} == {13791856, 13791857}
        assert {item["original_order_id"] for item in items} == {root}
        raw.add(SalesOrder(order_no="old-linked-crm-order", customer_id=10, jst_o_id=str(second)))
        raw.flush()
        assert (await historical_order_counts_map(db, [10])) == {10: 1}
    engine.dispose()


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
    JstFreightBill.__table__.create(engine, checkfirst=True)
    JstDrpLink.__table__.create(engine, checkfirst=True)
    ExternalRecord.__table__.create(engine, checkfirst=True)
    with Session(engine) as session:
        shipped_at = datetime(2026, 12, 10, 5, tzinfo=UTC)
        session.add_all([
            JstShipment(id=1, io_id=200, o_id=123, shop_id="7", status="Confirmed", io_date=shipped_at, sales_owner_id=2,
                        shop_buyer_id=" 样例买家 ", receiver_name="样例收件人", receiver_mobile="13800001234"),
            JstShipment(id=2, io_id=201, o_id=123, shop_id="7", status="WaitConfirm", sales_owner_id=2),
            JstShipment(id=3, io_id=202, o_id=123, shop_id="7", status="Delete", sales_owner_id=3,
                        shop_buyer_id="取消买家", receiver_name="取消收件人", receiver_mobile="13900005678"),
            JstShipment(id=4, io_id=203, o_id=124, shop_id="7", status="Confirmed", io_date=shipped_at, sales_owner_id=3,
                        shop_buyer_id="下游买家", receiver_name="下游收件人", receiver_mobile="13900005678"),
            JstShipment(id=5, io_id=204, o_id=125, shop_id="7", status="Confirmed", io_date=shipped_at, sales_owner_id=2),
            JstShipment(id=6, io_id=205, o_id=125, shop_id="7", status="Confirmed", io_date=shipped_at, sales_owner_id=3),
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
        company_user = SimpleNamespace(id=2, data_scope="all", has=lambda _: False)
        _quote_receipts(session, 123, 124, 125, 127, 128)
        response = await list_jst_orders(DAY, DAY, page=1, page_size=20, online_no=None, user=self_user, session=db)
        row, = response["data"]["items"]
        assert row["order_id"] == "123"
        assert row["buyer_accounts"] == ["样例买家"]
        assert row["receiver_hints"] == [{"name": "样例收件人", "phone_tail": "1234"}]
        assert "13800001234" not in str(row)
        assert [batch["outbound_no"] for batch in row["shipments"]] == ["200"]
        assert row["confirmed_goods"] == [{"sku": "S1", "name": "货品", "quantity": "1.5"}]
        assert (await get_jst_order_shipment(123, 1, self_user, db))["data"]["items"][0]["ioi_id"] == 10
        for oid, shipment_id in ((124, 4), (125, 5), (123, 4), (123, 2), (123, 3)):
            with pytest.raises(AppError) as error:
                await get_jst_order_shipment(oid, shipment_id, self_user, db)
            assert error.value.http_status == 404
        await import_after_sales(db, [
            {"order_id": "123", "case_id": "8001", "status": "Confirmed", "refund_amount": "10"},
            {"order_id": "124", "case_id": "8002", "status": "WaitConfirm", "refund_amount": "8"},
            {"order_id": "126", "case_id": "8003", "status": "WaitConfirm", "refund_amount": "8"},
        ], captured_at=datetime.now(UTC))
        detail = (await get_jst_order_detail(123, self_user, db))["data"]
        assert [case["case_id"] for case in detail["after_sales"]] == ["8001"]
        assert "paid_at" in detail
        assert [batch["outbound_no"] for batch in detail["shipments"]] == ["200"]
        with pytest.raises(AppError) as not_shipped:
            await get_jst_order_detail(126, company_user, db)
        assert not_shipped.value.http_status == 404
        all_orders = (await list_jst_orders(DAY, DAY, page=1, page_size=20, online_no=None, user=company_user, session=db))["data"]["items"]
        assert len(all_orders) == 3
        assert all(order["first_shipped_at"] == "2026-12-10 13:00:00" for order in all_orders)
        by_distributor = (await list_jst_orders(DAY, DAY, page=1, page_size=20, online_no="样例分销商", user=company_user, session=db))["data"]["items"]
        distributor_order, = by_distributor
        assert distributor_order["order_id"] == "124" and distributor_order["distributor_id"] == "800"
        assert distributor_order["receiver_hints"] == []
        assert distributor_order["buyer_accounts"] == []
        assert not (await list_jst_orders(DAY, DAY, page=1, page_size=20, online_no="样例分销商", user=self_user, session=db))["data"]["items"]
        mine = (await list_jst_orders(DAY, DAY, page=1, page_size=20, online_no=None, user=company_user, session=db, mine=True))["data"]["items"]
        assert [order["order_id"] for order in mine] == ["123"]
        session.add(JstShipment(id=7, io_id=206, o_id=127, shop_id="7", status="Confirmed",
                                io_date=shipped_at, order_type="供销Plus", sales_owner_id=2))
        for i, account in enumerate(["店铺甲", "店铺甲", "店铺乙"], 8):
            session.add(JstShipment(id=i, io_id=200+i, o_id=128, shop_id="7", status="Confirmed",
                                    shop_name="线下批发-测试", shop_buyer_id=account,
                                    io_date=shipped_at, sales_owner_id=2))
        for oid in (124,127):
            session.add(ExternalRecord(system_type="jushuitan", shop_id="*", object_type="supply_order_paid_export",
                dedupe_key=str(oid), external_id=str(oid), currency="CNY", amount=0, raw_digest="a"*64,
                payload={"amount":"80.15"}, first_seen_at=shipped_at, last_seen_at=shipped_at))
        session.commit()
        listing = (await list_jst_orders(DAY, DAY, page=1, page_size=20, online_no=None,
                                         user=company_user, session=db))["data"]["items"]
        by_id = {r["order_id"]:r for r in listing}
        assert not by_id["128"]["has_order_snapshot"]
        assert sorted(by_id["128"]["buyer_accounts"]) == ["店铺乙", "店铺甲"]
        assert by_id["125"]["buyer_accounts"] == []
        assert by_id["127"]["amount"] == "80.15" and not by_id["127"]["has_order_snapshot"]
        assert by_id["124"]["amount"] == "12"  # 原单优先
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


@pytest.mark.anyio
async def test_shipped_orders_use_first_batch_for_date_search_and_pagination():
    engine = make_engine()
    JstOrder.__table__.create(engine)
    JstShipment.__table__.create(engine)
    with Session(engine) as session:
        db = SyncSessionAsAsync(session)
        before_midnight = datetime(2026, 12, 9, 15, 30, tzinfo=UTC)
        first_batch = datetime(2026, 12, 9, 16, 30, tzinfo=UTC)
        later_batch = datetime(2026, 12, 10, 16, 30, tzinfo=UTC)
        await import_orders(db, [
            _business_order(order_id, ordered_at="2026-12-01 09:00:00", status=status)
            for order_id, status in [(301, "WaitConfirm"), (302, "WaitFConfirm"), (303, "Sent"),
                                     (304, "Sent"), (305, "SentCancelled")]
        ], captured_at=datetime.now(UTC), offline_shop_ids={"7"})
        session.add_all([
            JstShipment(io_id=31, o_id=301, shop_id="7", status="WaitConfirm", io_date=before_midnight),
            JstShipment(io_id=32, o_id=302, shop_id="7", status="Cancelled", io_date=first_batch),
            JstShipment(io_id=33, o_id=303, shop_id="7", status="Confirmed", io_date=first_batch),
            JstShipment(io_id=34, o_id=303, shop_id="7", status="Confirmed", io_date=later_batch),
            JstShipment(io_id=35, o_id=304, shop_id="7", status="Confirmed", io_date=first_batch),
            JstShipment(io_id=36, o_id=305, shop_id="7", status="SentCancelled", io_date=first_batch),
        ])
        session.commit()

        async def listing(day, number=None, page=1):
            return await read_orders(db, day, day, page, number, owner_ids=None, sort="newest",
                                     page_size=1, shipped_only=True)

        result = await listing(DAY)
        assert result["total"] == 2 and result["has_next"]
        assert result["items"][0]["order_id"] == "304"
        second = await listing(DAY, page=2)
        assert not second["has_next"]
        assert second["items"][0]["order_id"] == "303"
        assert second["items"][0]["ordered_at"] == "2026-12-01 09:00:00"
        assert second["items"][0]["first_shipped_at"] == "2026-12-10 00:30:00"
        for number in ("301", "302", "305"):
            assert (await listing(DAY, number))["total"] == 0
        assert (await listing(DAY + timedelta(days=1), "303"))["total"] == 0
        assert (await listing(DAY, "303"))["total"] == 1
        session.query(JstShipment).filter_by(io_id=31).update({"status": "Confirmed", "io_date": first_batch})
        session.commit()
        assert (await listing(DAY, "301"))["total"] == 1
    engine.dispose()


def test_payment_date_and_after_sale_fields_are_normalized():
    raw = {"o_id": 21, "paid_amount": "0", "pay_date": "2026-12-10 08:00:00"}
    page = {"code": 0, "data": {"page_index": 1, "has_next": False, "orders": [raw]}}
    assert jst_order_read.parse_page(page, 1)["items"][0]["paid_at"] is None
    raw["paid_amount"] = "22.50"
    assert jst_order_read.parse_page(page, 1)["items"][0]["paid_at"] == "2026-12-10 08:00:00"
    raw["pay_date"] = "1900-01-01 00:00:00"
    assert jst_order_read.parse_page(page, 1)["items"][0]["paid_at"] is None
    refund = {"o_id": 21, "as_id": 801, "shop_status": "SUCCESS", "refund": "22.50",
              "buyer_receive_refund": "20", "modified": "2026-12-11 12:00:00",
              "receiver_mobile": "private"}
    reply = {"code": 0, "data": {"page_index": 1, "has_next": False, "datas": [refund]}}
    case, = jst_order_read.parse_after_sale_page(reply, 1)["items"]
    assert case["case_id"] == "801" and case["buyer_received_refund"] == "20"
    assert "receiver_mobile" not in case
    refund["currency"] = "USD"
    case, = jst_order_read.parse_after_sale_page(reply, 1)["items"]
    assert case["refund_amount"] is None and case["buyer_received_refund"] is None


@pytest.mark.anyio
async def test_order_sync_only_stores_shipped_orders_and_backfills_delayed_outbound(monkeypatch):
    engine = make_engine()
    for model in (JstOrder, JstShipment, ExternalRecord, ExternalSyncWatermark):
        model.__table__.create(engine, checkfirst=True)
    monkeypatch.setattr(jst_order_sync.settings, "jst_order_offline_shop_ids", "7")
    for key, value in (("_missing_order_cursor", 0), ("_last_success_at", None)):
        monkeypatch.setattr(jst_order_sync, key, value)
    stamp = datetime(2026, 12, 10, 8, tzinfo=UTC)
    calls = []
    with Session(engine) as raw:
        raw.add_all([
            JstShipment(io_id=101, o_id=101, shop_id="7", status="Confirmed", io_date=stamp),
            JstShipment(io_id=102, o_id=102, shop_id="7", status="WaitConfirm", io_date=stamp),
            JstShipment(io_id=103, o_id=103, so_id="web-103", shop_id="7", status="Confirmed", io_date=stamp),
            JstShipment(io_id=104, o_id=104, shop_id="7", status="SentCancelled", io_date=stamp),
            JstShipment(io_id=105, o_id=105, shop_id="7", status="Confirmed", io_date=stamp),
        ])
        raw.commit()
        db = SyncSessionAsAsync(raw)
        await import_orders(db, [_business_order(105)], captured_at=stamp, offline_shop_ids={"7"})
        legacy = raw.get(JstOrder, 105)
        legacy.payload = {key: value for key, value in legacy.payload.items() if key != "paid_at"}
        raw.commit()

        @asynccontextmanager
        async def read_session():
            yield db

        @asynccontextmanager
        async def write_session():
            yield db
            raw.commit()

        class Sessions:
            begin = staticmethod(write_session)
            __call__ = staticmethod(read_session)

        monkeypatch.setattr(jst_order_sync, "SessionLocal", Sessions())

        async def reader(params, *, after_sales=False):
            calls.append((params, after_sales))
            if after_sales:
                return {"items": [{"order_id": str(oid), "case_id": str(900 + oid),
                                   "modified_at": "2026-12-10 12:00:00",
                                   "status": "WaitConfirm", "refund_amount": "7"} for oid in (101, 102, 104)],
                        "has_next": False}
            if params.get("so_ids"):
                ids = [103, 999]  # Do not import other orders returned under the same online number.
            elif "o_id" in params:
                ids = [params["o_id"]]
            else:
                ids = [101, 102, 104]
            return {"items": [_business_order(oid, paid_amount="12", paid_at="2026-12-10 08:00:00") for oid in ids],
                    "has_next": False}

        monkeypatch.setattr(jst_order_sync, "read_page", reader)
        sync = await jst_order_sync.sync_recent_orders(max_pages=7)
        assert sync["changed"] == 3 and sync["after_sale_changed"] == 1
        assert {item.order_id for item in raw.query(JstOrder).all()} == {101, 103, 105}
        assert raw.get(JstOrder, 101).payload["paid_at"] == "2026-12-10 08:00:00"
        stored, = raw.query(ExternalRecord).all()
        assert stored.order_key == "101"
        assert any(params.get("o_id") == 105 for params, _ in calls)
        assert raw.get(JstOrder, 105).payload["paid_at"] == "2026-12-10 08:00:00"
        stale = {"order_id": "101", "case_id": stored.external_id, "status": "Cancelled",
                 "modified_at": "2026-12-10 11:00:00"}
        assert await import_after_sales(db, [stale], captured_at=datetime.now(UTC)) == 0
        assert await import_after_sales(db, [{**stale, "modified_at": "2026-12-10 13:00:00"}],
                                        captured_at=datetime.now(UTC)) == 1
        raw.commit()
        assert raw.query(ExternalRecord).one().payload["status"] == "Cancelled"
    engine.dispose()


@pytest.mark.anyio
async def test_shipped_only_order_without_snapshot_lists_once_and_opens_detail():
    from app.modules.shipment.model import JstDrpPartner
    engine = make_engine()
    for model in (JstFreightBill, JstOrder, JstShipment, JstShipmentItem, JstDrpLink, ExternalRecord, JstDrpPartner):
        model.__table__.create(engine, checkfirst=True)
    with Session(engine) as raw:
        db = SyncSessionAsAsync(raw)
        first_shipped_at = datetime(2026, 12, 10, 5, tzinfo=UTC)
        second_shipped_at = first_shipped_at + timedelta(days=1)
        _quote_receipts(raw, 7169517)
        order_id = 7169517
        raw.add_all([
            JstShipment(id=61, io_id=13839417, drp_co_id_from="11180715", o_id=order_id, shop_id="7", shop_name="供销验收店",
                        order_type="普通订单,供销Plus", status="Confirmed", sales_owner_id=2,
                        io_date=first_shipped_at),
            JstShipment(id=62, io_id=13839418, o_id=order_id, shop_id="7", status="Confirmed",
                        sales_owner_id=2, io_date=second_shipped_at),
            JstShipment(id=63, io_id=13839419, o_id=order_id, shop_id="7", status="WaitConfirm",
                        sales_owner_id=2, io_date=second_shipped_at),
            JstShipment(id=64, io_id=13839420, o_id=None, shop_id="7", status="Confirmed",
                        sales_owner_id=2, io_date=first_shipped_at),
        ])
        raw.flush()
        raw.add_all([
            JstShipmentItem(shipment_id=61, ioi_id=610, sku_id="SKU-1", name="隔离商品", qty="2"),
            JstShipmentItem(shipment_id=62, ioi_id=620, sku_id="SKU-1", name="隔离商品", qty="3"),
            JstShipmentItem(shipment_id=63, ioi_id=630, sku_id="SKU-1", name="隔离商品", qty="9"),
            ExternalRecord(system_type="jushuitan", shop_id="*", object_type="supply_order_paid_export",
                           dedupe_key=str(order_id), external_id=str(order_id), amount=49, currency="CNY",
                           raw_digest="isolated-test", first_seen_at=first_shipped_at, last_seen_at=first_shipped_at),
        ])
        raw.commit()
        owner = SimpleNamespace(id=2, data_scope="self")
        stranger = SimpleNamespace(id=3, data_scope="self", has=lambda _: False)

        async def listed(user, day=DAY, keyword=None):
            return (await list_jst_orders(day, day, page=1, page_size=1, online_no=keyword,
                                          user=user, session=db, include_cancelled=False))["data"]

        unknown, = (await listed(owner))["items"]
        assert unknown["distributor_id"] == "11180715" and not unknown.get("distributor_name")
        raw.add(JstDrpPartner(drp_co_id="11180715", name="测试分销商"))
        raw.commit()
        for keyword in (None, str(order_id), "13839417", "供销验收店"):
            listing = await listed(owner, keyword=keyword)
            row, = listing["items"]
            assert listing["total"] == 1 and not listing["has_next"]
            assert row["order_id"] == str(order_id)
            assert row["distributor_name"] == "测试分销商"
            assert row["has_order_snapshot"] is False and row["ordered_at"] is None
            assert row["channel"] == "供销分销" and row["shop"] == "供销验收店"
            assert [batch["outbound_no"] for batch in row["shipments"]] == ["13839417", "13839418"]
            assert row["confirmed_goods"] == [{"sku": "SKU-1", "name": "隔离商品", "quantity": "5"}]

        assert (await listed(owner, DAY + timedelta(days=1)))["total"] == 0
        assert (await listed(stranger, keyword=str(order_id)))["total"] == 0
        detail = (await get_jst_order_detail(order_id, owner, db))["data"]
        assert detail["distributor_name"] == "测试分销商"
        assert detail["has_order_snapshot"] is False and detail["amount"] is None
        assert detail["paid_amount"] == "49.0000" and detail["paid_at"] is None
        raw.query(ExternalRecord).one().payload = {"amount": "85.20"}
        raw.commit()
        enriched, = (await listed(owner))["items"]
        detail = (await get_jst_order_detail(order_id, owner, db))["data"]
        assert enriched["amount"] == detail["amount"] == "85.20"
        assert not enriched["has_order_snapshot"] and not detail["has_order_snapshot"]
        assert (await listed(stranger))["total"] == 0
        assert [batch["outbound_no"] for batch in detail["shipments"]] == ["13839417", "13839418"]
        assert (await get_jst_order_shipment(order_id, 62, owner, db))["data"]["items"][0]["ioi_id"] == 620
        for forbidden in (get_jst_order_detail(order_id, stranger, db),
                          get_jst_order_shipment(order_id, 61, stranger, db),
                          get_jst_order_shipment(order_id, 63, owner, db)):
            with pytest.raises(AppError) as denied:
                await forbidden
            assert denied.value.http_status == 404

        await import_orders(db, [_business_order(order_id, order_type="普通订单,供销Plus", paid_amount="49")],
                            captured_at=second_shipped_at, offline_shop_ids={"7"})
        updated = await listed(owner)
        assert updated["total"] == 1 and updated["items"][0]["has_order_snapshot"] is True
        assert updated["items"][0]["first_shipped_at"] == detail["first_shipped_at"]
    engine.dispose()


@pytest.mark.anyio
async def test_distributor_lookup_preserves_order_name_and_other_channels():
    from app.modules.order.jst_order_store import fill_distributor_names
    from app.modules.shipment.model import JstDrpPartner

    engine = make_engine()
    JstDrpPartner.__table__.create(engine, checkfirst=True)
    with Session(engine) as raw:
        raw.add(JstDrpPartner(drp_co_id="123", name="名单名称"))
        raw.flush()
        rows = [
            dict(channel="供销分销", distributor_id=123, distributor_name="订单名称"),
            dict(channel="供销分销", distributor_id=123, distributor_name=" "),
            dict(channel="线下批发", distributor_id="123"),
        ]
        await fill_distributor_names(SyncSessionAsAsync(raw), rows)
        assert [r.get("distributor_name") for r in rows] == ["订单名称", "名单名称", None]


@pytest.mark.anyio
async def test_unassigned_offline_staff_hint_requires_consistent_visible_batches():
    engine = make_engine()
    for model in (JstFreightBill, JstOrder, JstShipment, JstShipmentItem, ExternalRecord):
        model.__table__.create(engine, checkfirst=True)
    with Session(engine) as raw:
        db = SyncSessionAsAsync(raw)
        _quote_receipts(raw, 501, 502)
        await import_orders(db, [_business_order(501), _business_order(502)],
                            captured_at=datetime.now(UTC), offline_shop_ids={"7"})
        for i, (oid, name) in enumerate([(501, "甲"), (502, "甲"), (502, "乙")], 1):
            raw.add(JstShipment(id=i, io_id=i, o_id=oid, shop_id="7", status="Confirmed",
                                io_date=datetime(2026, 12, 10, 5, tzinfo=UTC), sales_staff_name=name))
        raw.commit()
        result = await list_jst_orders(DAY, DAY, page=1, page_size=20, online_no=None,
                                       user=SimpleNamespace(id=1, data_scope="all"), session=db)
        rows = {row["order_id"]: row for row in result["data"]["items"]}
        assert rows["501"]["unmatched_staff_name"] == "甲"
        assert rows["501"]["salesperson_name"] is None
        assert not rows["502"].get("unmatched_staff_name")
        assert raw.get(JstShipment, 1).sales_owner_id is None
    engine.dispose()


@pytest.fixture
def after_sale_db(monkeypatch):
    engine = make_engine()
    for model in (JstOrder, JstShipment, ExternalRecord, ExternalSyncWatermark):
        model.__table__.create(engine, checkfirst=True)

    class Sessions:
        @asynccontextmanager
        async def __call__(self):
            with Session(engine) as raw:
                yield SyncSessionAsAsync(raw)

        @staticmethod
        @asynccontextmanager
        async def begin():
            with Session(engine) as raw, raw.begin():
                yield SyncSessionAsAsync(raw)

    monkeypatch.setattr(jst_order_sync, "SessionLocal", Sessions())
    yield engine
    engine.dispose()


@pytest.mark.anyio
async def test_after_sale_resume_filtered_pages_and_failure(monkeypatch, after_sale_db):
    now = datetime(2026, 12, 17, 12, tzinfo=UTC)
    calls = []

    async def read(params, *, after_sales):
        assert after_sales and params["page_size"] == 100
        calls.append(params)
        if len(calls) == 2:
            raise TimeoutError()
        return {"items": [], "has_next": len(calls) == 1}

    monkeypatch.setattr(jst_order_sync, "read_page", read)
    sync = jst_order_sync._sync_after_sales
    assert await sync(now, 1) is None
    assert await sync(now - timedelta(minutes=1), 2) is None
    assert len(calls) == 1
    with Session(after_sale_db) as raw:
        cursor = raw.query(ExternalSyncWatermark).one()
        assert cursor.watermark is None and cursor.page_no == 2 and cursor.page_token
    with pytest.raises(TimeoutError):
        await sync(now + timedelta(minutes=1), 2)
    with Session(after_sale_db) as raw:
        cursor = raw.query(ExternalSyncWatermark).one()
        assert cursor.status == "failed" and cursor.retry_count == 1 and cursor.page_no == 2
    await sync(now + timedelta(minutes=2), 7)
    assert calls[1] == calls[2] and calls[2]["page_index"] == 2
    assert calls[3]["modified_begin"] == calls[2]["modified_end"]
    assert await sync(now - timedelta(minutes=1), 2) is None
    assert await sync(now, 1) is None
    with Session(after_sale_db) as raw:
        cursor = raw.query(ExternalSyncWatermark).one()
        assert cursor.watermark == now.isoformat() and not cursor.page_token
        assert cursor.status == "idle" and cursor.retry_count == 0
    await sync(now + timedelta(minutes=3), 1)
    assert calls[-1]["modified_begin"] == "2026-12-17 11:58:00"


@pytest.mark.anyio
async def test_after_sale_interrupted_worker_resumes_only_after_lease(monkeypatch, after_sale_db):
    import asyncio

    now = datetime(2026, 12, 17, 12, tzinfo=UTC)
    calls = []

    async def read(params, *, after_sales):
        calls.append(params)
        if len(calls) == 2:
            raise asyncio.CancelledError()
        return {"items": [], "has_next": len(calls) == 1}

    monkeypatch.setattr(jst_order_sync, "read_page", read)
    sync = jst_order_sync._sync_after_sales
    with pytest.raises(asyncio.CancelledError):
        await sync(now, 10)
    assert await sync(now + timedelta(seconds=10), 10) is None
    assert len(calls) == 2
    with Session(after_sale_db) as raw:
        cursor = raw.query(ExternalSyncWatermark).one()
        assert cursor.status == "running" and cursor.page_no == 2
        cursor.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        raw.commit()
    assert await sync(now + timedelta(minutes=5), 10) == 0
    assert calls[1] == calls[2]
    with Session(after_sale_db) as raw:
        cursor = raw.query(ExternalSyncWatermark).one()
        assert cursor.watermark == now.isoformat() and cursor.page_token is None


@pytest.mark.anyio
async def test_after_sale_atomic_page_rollback_and_alert_recovery(monkeypatch, after_sale_db):
    from app.modules.notification.model import Notification
    from app.modules.settings.model import SystemSetting
    from app.modules.user.model import Role, User, user_roles

    now = datetime(2026, 12, 17, 12, tzinfo=UTC)
    for table in (Role.__table__, user_roles, SystemSetting.__table__, Notification.__table__):
        table.create(after_sale_db, checkfirst=True)
    with Session(after_sale_db) as raw:
        raw.add(Role(id=1, code="admin", name="管理员", status="active"))
        for uid, login in [(5, "liutao"), (6, "other")]:
            raw.add(User(id=uid, username=login, name="测试", password_hash="x", status="active"))
            raw.execute(user_roles.insert().values(user_id=uid, role_id=1))
        raw.add(ExternalSyncWatermark(system_type="JST", shop_id="*", object_type="order_after_sale",
                                     watermark=(now - timedelta(minutes=5)).isoformat()))
        raw.add(JstShipment(io_id=101, o_id=101, shop_id="7", status="Confirmed", io_date=now))
        raw.commit()

    calls = []

    async def read(params, *, after_sales):
        calls.append(params)
        return {"items": [{"order_id": "101", "case_id": "41", "status": "Confirmed", "type": "仅退款",
                           "modified_at": "2026-12-17 11:59:00", "refund_amount": "7"}], "has_next": False}

    async def fail_after_import(session, items, *, captured_at):
        await import_after_sales(session, items, captured_at=captured_at)
        await session.flush()
        raise RuntimeError("中断本页事务")

    monkeypatch.setattr(jst_order_sync, "read_page", read)
    monkeypatch.setattr(jst_order_sync, "import_after_sales", fail_after_import)
    sync = jst_order_sync._sync_after_sales
    for n in range(4):
        with pytest.raises(RuntimeError, match="中断本页事务"):
            await sync(now + timedelta(minutes=n), 10)
        with Session(after_sale_db) as raw:
            cursor = raw.query(ExternalSyncWatermark).one()
            assert cursor.retry_count == n + 1 and cursor.records_collected == 0
            assert cursor.watermark == (now - timedelta(minutes=5)).isoformat()
            assert raw.query(ExternalRecord).count() == 0
            assert raw.query(Notification).count() == int(n >= 2)
    monkeypatch.setattr(jst_order_sync, "import_after_sales", import_after_sales)
    assert await sync(now + timedelta(minutes=5), 10) == 1
    assert calls == [calls[0]] * 5
    with Session(after_sale_db) as raw:
        cursor = raw.query(ExternalSyncWatermark).one()
        assert cursor.watermark == now.isoformat() and cursor.records_collected == 1
        assert raw.query(ExternalRecord).count() == 1
        assert [(a.user_id, a.title) for a in raw.query(Notification).order_by(Notification.id)] == [
            (5, "聚水潭售后同步连续失败"), (5, "聚水潭售后同步已恢复")]


@pytest.mark.anyio
async def test_after_sale_over_200_pages_with_replays(monkeypatch, after_sale_db):
    from app.modules.order.jst_after_sales import order_deductions
    now = datetime(2026, 12, 17, 12, tzinfo=UTC)
    with Session(after_sale_db) as raw:
        raw.add(ExternalSyncWatermark(system_type="JST", shop_id="*", object_type="order_after_sale",
                                     watermark=(now - timedelta(minutes=5)).isoformat()))
        raw.add(JstShipment(io_id=101, o_id=101, shop_id="7", status="Confirmed", io_date=now))
        raw.commit()
        db = SyncSessionAsAsync(raw)

        async def read(params, *, after_sales):
            n = params["page_index"]
            items = [{"order_id": "101", "case_id": "41", "status": "Confirmed", "type": "仅退款",
                      "modified_at": "2026-12-17 11:59:00", "refund_amount": "7"}] if n in (1, 201) else []
            return {"items": items, "has_next": n < 201}

        monkeypatch.setattr(jst_order_sync, "read_page", read)
        assert await jst_order_sync._sync_after_sales(now, 200) is None
        assert raw.query(ExternalSyncWatermark).one().page_no == 201
        assert raw.query(ExternalRecord).count() == 1
        assert await jst_order_sync._sync_after_sales(now, 200) == 0
        raw.expire_all()
        assert raw.query(ExternalSyncWatermark).one().page_token is None
        assert raw.query(ExternalRecord).count() == 1
        assert await order_deductions(db, [101]) == {101: 7}


@pytest.mark.anyio
async def test_monthly_snapshot_missing_finance_labels_recovered_once(monkeypatch):
    engine = make_engine()
    for model in (JstOrder, JstShipment):
        model.__table__.create(engine, checkfirst=True)
    monkeypatch.setattr(jst_order_sync, "_missing_order_cursor", 0)
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    with Session(engine) as raw:
        db = SyncSessionAsAsync(raw)
        for oid in (110, 111, 112):
            raw.add(JstShipment(io_id=oid, o_id=oid, shop_id="7", status="Confirmed", io_date=stamp,
                                labels="月结（业务用）" if oid == 110 else None,
                                order_type="普通订单,供销Plus" if oid == 111 else "普通订单"))
            raw.add(JstOrder(order_id=oid, ordered_at=stamp, synced_at=stamp,
                             payload=dict(paid_amount="12", paid_at=None, status="Sent",
                                          order_type="普通订单", channel="线下批发")))
        raw.commit()

        @asynccontextmanager
        async def scope():
            yield db
            raw.commit()

        calls = []
        async def read(params):
            calls.append(params["o_id"])
            return dict(items=[_business_order(110, status="Sent", labels="月结（业务用）,已收款（财务用）")],
                        has_next=False)
        monkeypatch.setattr(jst_order_sync, "SessionLocal", type("Sessions", (), {
            "begin": staticmethod(scope), "__call__": staticmethod(scope)})())
        monkeypatch.setattr(jst_order_sync, "read_page", read)
        assert await jst_order_sync._fetch_missing_orders({"7"}) == 1
        assert raw.get(JstOrder, 110).payload["finance_settled"] is True
        assert await jst_order_sync._fetch_missing_orders({"7"}) == 0
        assert calls == [110]
    engine.dispose()


def test_supply_browser_rows_normalize_like_standard_order():
    raw = {
        "oid": "6844040", "soId": "16155521", "shopId": "12877323",
        "shopName": "【淘宝】巧乐熊旗舰店", "orderType": "普通订单,供销Plus",
        "orderStatus": "Sent", "orderTime": "2026-09-30 13:07:02",
        "payTime": "2026-09-30 13:07:06", "payAmount": 97.76, "paidAmount": 97.76,
        "freight": 0, "freeAmount": 0, "rawSoId": "5127744564014017442",
        "topDrpCoIdFrom": "11604452", "channelCoId": "11604452", "channelName": "巧乐熊",
        "isSplit": False, "isMerge": False, "labels": ["月结（业务用）", "已开票（财务用）"],
        "disInnerOrderGoodsViewList": [{
            "itemCode": "99DZ6011602", "itemName": "夏日派对-四层1.8米【电泵】",
            "itemCount": 1, "price": 97.76, "drpPrice": 97.76, "totalPrice": 97.76,
            "oiId": "6825461", "skuType": "combine", "isGift": False,
        }],
    }
    page = jst_order_read.parse_supply_rows([raw])
    assert page["has_next"] is False
    row, = page["items"]
    assert (row["order_id"], row["online_order_no"], row["ordered_at"]) == (
        "6844040", "16155521", "2026-09-30 13:07:02")
    assert (row["shop_id"], row["shop"], row["status"], row["order_type"]) == (
        "12877323", "【淘宝】巧乐熊旗舰店", "Sent", "普通订单,供销Plus")
    assert (row["amount"], row["paid_amount"], row["freight"], row["free_amount"]) == (
        "97.76", "97.76", "0", "0")
    assert (row["distributor_id"], row["distributor_name"]) == (11604452, "巧乐熊")
    assert row["labels"] == "月结（业务用）,已开票（财务用）"
    assert row["source_group"] == "d6bf4e196f53e0e8e1214a1277daf5eb3eb0b356b475624b20093cf70b5e1485"
    assert row["split_checked"] is True and row["is_split"] is False
    assert row["buyer_id"] is None
    assert row["fulfillment_lines"] == [{
        "oi_id": 6825461, "unit": None, "sku": "99DZ6011602", "quantity": "1", "type": "combine"}]
    assert row["items"] == [{
        "sku": "99DZ6011602", "name": "夏日派对-四层1.8米【电泵】", "quantity": "1",
        "price": "97.76", "amount": "97.76", "bundle": None, "gift": False}]


def test_supply_browser_rows_reject_non_cny():
    raw = {"oid": "1", "shopId": "2", "orderTime": "2026-10-01 00:00:00",
           "currency": "USD", "disInnerOrderGoodsViewList": []}
    with pytest.raises(ValueError, match="人民币"):
        jst_order_read.parse_supply_rows([raw])


def test_order_web_rows_normalize_like_standard_order():
    raw = {
        "o_id": "6849600", "so_id": "261004-443558141561189", "shop_id": 16095653,
        "shop_name": "【拼多多】漫多拉MANDLA天初专卖店", "src_status": "Sent",
        "type": "普通订单", "labels": "月结（业务用）",
        "order_date": "2026-10-04 13:38:33", "pay_date": "2026-10-04 13:38:33",
        "pay_amount": 59.8, "paid_amount": 59.8, "freight": 0, "free_amount": 0,
        "buyer_id": 4304361, "drp_co_id_from": None, "drp_from": None,
        "is_split": False, "is_merge": False, "wms_co_id": 13673110,
        "outer_pay_id": "NO-ID:-8584105145580255839", "node": None,
        "link_o_id": None, "as_id": None,
        "items": [{
            "oi_id": 6832231, "sku_id": "DZ3343LY-B-mt",
            "name": "定制七巧浴桶【G版保温—棉条款】70#确幸黄",
            "qty": 1, "price": 59.8, "amount": 59.8, "is_gift": False,
            "sku_type": "normal", "raw_so_id": "16095653:261004-443558141561189",
            "src_combine_sku_id": None,
        }],
    }
    page = jst_order_read.parse_web_order_rows([raw])
    assert page["has_next"] is False
    row, = page["items"]
    assert (row["order_id"], row["online_order_no"], row["ordered_at"]) == (
        "6849600", "261004-443558141561189", "2026-10-04 13:38:33")
    assert (row["shop_id"], row["shop"], row["status"], row["order_type"]) == (
        "16095653", "【拼多多】漫多拉MANDLA天初专卖店", "Sent", "普通订单")
    assert (row["labels"], row["amount"], row["paid_amount"], row["freight"]) == (
        "月结（业务用）", "59.8", "59.8", "0")
    assert row["paid_at"] == "2026-10-04 13:38:33" and row["buyer_id"] == 4304361
    assert row["is_split"] is False and "split_checked" not in row
    assert row["source_group"]
    assert row["fulfillment_lines"] == [{
        "oi_id": 6832231, "unit": None, "sku": "DZ3343LY-B-mt",
        "quantity": "1", "type": "normal"}]
    assert row["items"] == [{
        "sku": "DZ3343LY-B-mt", "name": "定制七巧浴桶【G版保温—棉条款】70#确幸黄",
        "quantity": "1", "price": "59.8", "amount": "59.8", "bundle": None, "gift": False}]


def test_order_web_rows_keep_service_link_and_reject_non_cny():
    raw = {
        "o_id": "7214286", "so_id": "5127647078188090644", "shop_id": 15724467,
        "shop_name": "【天猫】中古居家日用旗舰店", "src_status": "Sent",
        "type": "补发订单", "labels": "快递丢件,月结（业务用）",
        "order_date": "2026-12-25 11:29:55", "pay_date": "2026-12-25 11:29:55",
        "pay_amount": 0, "paid_amount": 0, "freight": None, "free_amount": 49.9,
        "buyer_id": 4497962, "is_split": False, "is_merge": False,
        "link_o_id": 7200603, "as_id": 1481291956,
        "items": [{"oi_id": 7406713, "sku_id": "00B20101", "name": "泡脚桶配件",
                   "qty": 1, "price": 2.18, "amount": 2.18, "is_gift": False,
                   "sku_type": "normal", "raw_so_id": "15724467:5127647078188090644"}],
    }
    row, = jst_order_read.parse_web_order_rows([raw])["items"]
    assert (row["service_parent_id"], row["service_case_id"]) == ("7200603", "1481291956")
    assert row["paid_at"] is None and row["labels"] == "快递丢件,月结（业务用）"
    raw["currency"] = "USD"
    with pytest.raises(ValueError, match="人民币"):
        jst_order_read.parse_web_order_rows([raw])
    raw["currency"] = "CNY"
    raw.pop("src_status")
    with pytest.raises(ValueError, match="原始状态"):
        jst_order_read.parse_web_order_rows([raw])


@pytest.mark.parametrize("staff", [None, "销售乙", "创建甲"])
def test_creator_is_not_evidence_of_sales_assignment(staff):
    row = dict(o_id=55, creator_name="创建甲", items=[])
    if staff:
        row["order_staff_name"] = staff
    parsed = jst_order_read.parse_page(dict(code=0, page_index=1, has_next=False, orders=[row]), 1)["items"][0]
    assert parsed["creator_name"] == "创建甲"
    assert parsed["sales_staff_name"] == staff


def _quote_receipts(session, *ids):
    from app.core.audit import AuditLog
    AuditLog.__table__.create(session.get_bind(), checkfirst=True)
    for oid in ids:
        session.add(AuditLog(business_type="quote", business_id=oid,
                             action="jst_order_submission_verified", after_data={"order_id": str(oid)}))
    session.flush()


@pytest.mark.anyio
async def test_retry_null_service_link_once(monkeypatch):
    engine = make_engine()
    for model in (JstOrder, JstShipment):
        model.__table__.create(engine, checkfirst=True)
    monkeypatch.setattr(jst_order_sync, "_missing_order_cursor", 0)
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    with Session(engine) as raw:
        db = SyncSessionAsAsync(raw)
        for oid in (110,):
            raw.add(JstShipment(io_id=oid, o_id=oid, shop_id="7", status="Confirmed", io_date=stamp,
                                labels=None,
                                order_type="补发订单"))
            raw.add(JstOrder(order_id=oid, ordered_at=stamp, synced_at=stamp,
                             payload=dict(paid_amount="12", paid_at=None, status="Sent",
                                          order_type="补发订单", service_parent_id=None, service_case_id=None, channel="线下批发")))
        raw.commit()

        @asynccontextmanager
        async def scope():
            yield db
            raw.commit()

        calls = []
        async def read(params):
            calls.append(params["o_id"])
            return dict(items=[_business_order(110, status="Sent", order_type="补发订单", service_parent_id="108", service_case_id="123", paid_amount="0", amount="0")],
                        has_next=False)
        monkeypatch.setattr(jst_order_sync, "SessionLocal", type("Sessions", (), {
            "begin": staticmethod(scope), "__call__": staticmethod(scope)})())
        monkeypatch.setattr(jst_order_sync, "read_page", read)
        assert await jst_order_sync._fetch_missing_orders({"7"}) == 1
        assert raw.get(JstOrder, 110).payload["service_parent_id"] == "108"
        assert await jst_order_sync._fetch_missing_orders({"7"}) == 0
        assert calls == [110]
    engine.dispose()


@pytest.mark.anyio
async def test_store_original_amount_for_discount_review():
    from app.modules.order.jst_quotes import _discount_check, priced_quantities
    engine = make_engine()
    JstOrder.__table__.create(engine)
    with Session(engine) as session:
        item = dict(sku="S", quantity="2000", price="1.3950", amount="2789.97")
        order = _business_order(15, amount="2791.97", freight="2", items=[item])
        await import_orders(SyncSessionAsAsync(session), [order], captured_at=datetime.now(UTC),
                            offline_shop_ids={"7"})
        p = session.get(JstOrder, 15).payload
        assert p['items'][0]['amount'] == item['amount']
        v = SimpleNamespace(discount_amount=0, other_charge_amount=0)
        prices = priced_quantities([('S', 2000, '1.3950')])
        assert _discount_check(p, v, prices, True) == (None, False)
        assert _discount_check(dict(p, amount='2791.95'), v, prices, True) == (None, True)


@pytest.mark.anyio
async def test_order_center_excludes_today_first_outbound():
    from app.core.timebase import business_day_start, today_business
    engine = make_engine()
    for model in (JstOrder, JstShipment, JstShipmentItem, JstFreightBill, JstDrpLink, ExternalRecord):
        model.__table__.create(engine, checkfirst=True)
    today = today_business()
    yesterday = today - timedelta(days=1)

    def at(day):
        return business_day_start(day.year, day.month, day.day) + timedelta(hours=4)

    with Session(engine) as session:
        db = SyncSessionAsAsync(session)
        _quote_receipts(session)
        await import_orders(db, [_business_order(301), _business_order(302)],
                            captured_at=datetime.now(UTC), offline_shop_ids={"7"})
        session.add_all([
            JstShipment(io_id=401, o_id=301, shop_id="7", status="Confirmed", io_date=at(today),
                        order_type="普通订单", sales_owner_id=2),
            JstShipment(io_id=402, o_id=302, shop_id="7", status="Confirmed", io_date=at(yesterday),
                        order_type="普通订单", sales_owner_id=2),
        ])
        session.commit()
        user = SimpleNamespace(id=2, data_scope="all", has=lambda _: False)
        listing = await list_jst_orders(None, None, page=1, page_size=20, online_no=None,
                                        user=user, session=db)
        assert [row["order_id"] for row in listing["data"]["items"]] == ["302"]
        assert listing["data"]["total"] == 1
        today_listing = await list_jst_orders(today, today, page=1, page_size=20, online_no=None,
                                              user=user, session=db)
        assert today_listing["data"]["items"] == []
        assert today_listing["data"]["total"] == 0
    engine.dispose()
