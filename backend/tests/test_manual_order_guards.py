from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.core.jsonio import DecimalJSONResponse
from starlette.requests import Request

from app.core.audit import AuditLog
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import AppError, register_exception_handlers
from app.modules.customer.model import Customer
from app.modules.erp import router as erp_router
from app.modules.order import milestones, router, service
from app.modules.order.model import (
    OrderShipmentBatch,
    OrderShipmentBatchItem,
    OrderStatusHistory,
    SalesOrder,
    SalesOrderItem,
)
from app.modules.order.schema import OrderCreate, OrderStatusChange, ShipmentBatchShip
from app.modules.product.model import Product, Sku
from app.modules.payment.router import preview_receivables
from app.modules.payment.schema import ReceivableGenerate
from conftest import SyncSessionAsAsync, make_user


@pytest.fixture
def manual_order_db(db_session, monkeypatch):
    for model in (
        Product, Sku, SalesOrderItem, OrderStatusHistory,
        OrderShipmentBatch, OrderShipmentBatchItem, AuditLog,
    ):
        model.__table__.create(db_session.get_bind(), checkfirst=True)
    db_session.add_all([
        Customer(id=1, name="测试客户", owner_id=101),
        Product(id=1, name="测试产品"),
        Sku(id=1, product_id=1, sku_code="SKU-MANUAL", name="测试规格"),
    ])
    db_session.flush()
    from tests.conftest import follow_customer

    follow_customer(db_session, 1, 101)
    db_session.commit()
    monkeypatch.setattr(service, "generate_order_no", AsyncMock(side_effect=["SO-1", "SO-2", "SO-3"]))
    followup = AsyncMock()
    monkeypatch.setattr(router.followup_service, "record_and_notify", followup)
    monkeypatch.setattr(router.notification_service, "dispatch_after_commit", AsyncMock())
    return db_session, SyncSessionAsAsync(db_session), followup


@pytest.mark.anyio
@pytest.mark.parametrize("method,path", [
    ("POST", "/orders/{id}/refresh-status"),
    ("GET", "/integrations/erp/orders/{id}/status"),
])
async def test_erp_status_sync_requires_order_management_in_scope(manual_order_db, monkeypatch, method, path):
    raw, session, _ = manual_order_db
    raw.add_all([
        SalesOrder(id=1, order_no="SO-OWN", customer_id=1, owner_id=101),
        SalesOrder(id=2, order_no="SO-OTHER", customer_id=1, owner_id=102),
        OrderStatusHistory(order_id=1, old_status="pending", new_status="in_production",
                           source="ERP", created_at=datetime.now(UTC)),
    ])
    raw.commit()
    actor = make_user(101, permissions={"order:view"})
    refresh = AsyncMock(return_value={"changed": False})
    monkeypatch.setattr(erp_router.svc, "refresh_status", refresh)
    app = FastAPI(default_response_class=DecimalJSONResponse)
    register_exception_handlers(app)
    app.include_router(router.router)
    app.include_router(erp_router.legacy_orders)
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = lambda: session

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        history = await client.get("/orders/1/status-history")
        assert history.status_code == 200
        assert history.json()["data"][0]["new_status"] == "in_production"
        assert (await client.request(method, path.format(id=1))).status_code == 403
        actor.permissions.add("order:manage")
        assert (await client.request(method, path.format(id=2))).status_code == 403
        refresh.assert_not_awaited()
        assert (await client.request(method, path.format(id=1))).status_code == 200
        refresh.assert_awaited_once_with(session, order=raw.get(SalesOrder, 1), operator_id=101)


@pytest.mark.anyio
async def test_order_search_matches_customer_or_number_before_pagination(manual_order_db):
    raw, session, _ = manual_order_db
    raw.add_all([
        Customer(id=2, name="天津渤化包装制品有限公司", short_name="渤化"),
        Customer(id=3, name="其他客户"),
        SalesOrder(id=11, order_no="SO-TEST-001", customer_id=2, owner_id=101),
        SalesOrder(id=12, order_no="SO-TEST-002", customer_id=2, owner_id=101, status="shipped"),
        SalesOrder(id=13, order_no="SO-TEST-003", customer_id=2, owner_id=102),
        SalesOrder(id=14, order_no="SO-TEST-004", customer_id=3, owner_id=101),
    ])
    raw.commit()
    user = make_user(101, permissions={"order:view"})

    async def search(keyword, *, status=None, page=1):
        response = await router.list_orders(
            keyword=keyword, status=status, page=page, page_size=1, user=user, session=session,
        )
        result = response["data"]
        return [order["id"] for order in result["items"]], result["total"]

    assert await search("  包装制品  ") == ([12], 2)
    assert await search("渤化", page=2) == ([11], 2)
    assert await search("渤化", status="shipped") == ([12], 1)
    assert await search("so-test-004") == ([14], 1)
    assert await search("不存在的客户") == ([], 0)


@pytest.mark.anyio
@pytest.mark.parametrize("freight", [None, "17.50"])
async def test_manual_order_replays_same_request_and_keeps_legacy_create(manual_order_db, freight):
    raw, session, followup = manual_order_db
    user = make_user(101, permissions={"order:assign"})
    request = Request({"type": "http", "headers": [(b"x-request-key", b"manual-1")]})
    payload = OrderCreate(
        customer_id=1, items=[{"sku_id": 1, "quantity": 2, "unit_price": "1.25"}],
        **({"customer_freight_amount": freight} if freight else {}),
    )
    first = await router.create_order(payload, request, user, session)
    retry = await router.create_order(payload.model_copy(update={
        "request_key": "manual-1",
        "customer_freight_amount": Decimal("17.5" if freight else "0.00"),
    }), request, user, session)
    assert retry["data"] == first["data"]
    assert raw.query(SalesOrder).count() == raw.query(SalesOrderItem).count() == 1
    assert raw.query(AuditLog).count() == followup.await_count == 1
    order = raw.get(SalesOrder, first["data"]["order_id"])
    amount = Decimal(freight or "0")
    assert order.goods_amount == Decimal("2.50")
    assert order.logistics_amount == amount
    assert order.total_amount == first["data"]["total_amount"] == Decimal("2.50") + amount
    assert order.freight_payer == ("customer" if freight else None)
    assert raw.query(SalesOrderItem).one().amount == Decimal("2.50")
    assert Decimal(raw.query(AuditLog).one().after_data["logistics_amount_exact"]) == amount
    preview = await preview_receivables(order.id, ReceivableGenerate(
        ratios=["0.3", "0.7"], first_due_date=datetime.now(UTC).date(),
    ), user, session)
    assert sum(Decimal(str(part)) for part in preview["data"]["amounts"]) == order.total_amount

    with pytest.raises(AppError, match="内容不一致"):
        await router.create_order(
            payload.model_copy(update={"customer_freight_amount": Decimal("18.00")}), request, user, session,
        )
    await session.rollback()
    assert raw.query(SalesOrder).count() == 1

    legacy = Request({"type": "http", "headers": []})
    fresh = await router.create_order(payload, legacy, user, session)
    assert fresh["data"]["order_id"] != first["data"]["order_id"]
    assert raw.query(SalesOrder).count() == 2

    raw.get(SalesOrder, first["data"]["order_id"]).owner_id = 102
    raw.commit()
    with pytest.raises(AppError) as denied:
        await router.create_order(payload, request, user, session)
    assert denied.value.http_status == 403
    assert raw.query(SalesOrder).count() == 2


@pytest.mark.anyio
async def test_manual_order_checks_freight_precision_and_total_limit(manual_order_db):
    raw, session, _ = manual_order_db
    items = [{"sku_id": 1, "quantity": 1, "unit_price": "1.00"}]
    for invalid in ("-1", "0.001", "100000000000000.00"):
        with pytest.raises(ValidationError, match="customer_freight_amount"):
            OrderCreate(customer_id=1, items=items, customer_freight_amount=invalid)

    payload = OrderCreate(customer_id=1, items=items, customer_freight_amount="99999999999999.99")
    request = Request({"type": "http", "headers": []})
    with pytest.raises(AppError, match="订单总额"):
        await router.create_order(payload, request, make_user(101, permissions={"order:assign"}), session)
    assert raw.query(SalesOrder).count() == 0


@pytest.mark.anyio
async def test_manual_shipped_status_requires_actual_quantity_but_erp_can_report_status(manual_order_db):
    raw, session, _ = manual_order_db
    user = make_user(101, permissions={"order:manage"})
    request = Request({"type": "http", "headers": []})
    order = SalesOrder(id=1, order_no="SO-SHIP", customer_id=1, owner_id=101, status="pending")
    erp_order = SalesOrder(id=2, order_no="SO-ERP", customer_id=1, owner_id=101, status="pending")
    line = SalesOrderItem(id=1, order_id=1, sku_id=1, quantity=2, unit_price=1, amount=2)
    batch = OrderShipmentBatch(id=1, order_id=1, status="planned", created_at=datetime.now(UTC))
    batch_line = OrderShipmentBatchItem(batch_id=1, order_item_id=1, planned_qty=2, shipped_qty=0)
    raw.add_all([order, erp_order, line, batch, batch_line])
    raw.commit()

    change = OrderStatusChange(status="shipped")
    with pytest.raises(AppError, match="登记实际发货数量"):
        await router.change_status(order.id, change, request, user, session)
    assert order.status == "pending" and raw.query(OrderStatusHistory).count() == 0
    batch.status = "shipped"
    batch_line.shipped_qty = 1
    raw.flush()
    await router.change_status(order.id, change, request, user, session)
    assert order.status == "shipped"

    await service.change_status(session, erp_order, new_status="shipped", operator_id=None, source="ERP")
    assert erp_order.status == "shipped"

    receipt = OrderStatusChange(status="delivered")
    with pytest.raises(AppError, match="登记实际发货数量"):
        await router.change_status(erp_order.id, receipt, request, user, session)
    assert erp_order.status == "shipped"

    with pytest.raises(AppError, match="整单还有未发数量") as partial:
        await router.change_status(order.id, receipt, request, user, session)
    assert partial.value.http_status == 422
    assert order.status == "shipped"
    assert raw.query(OrderStatusHistory).filter_by(order_id=order.id).count() == 1

    final_batch = OrderShipmentBatch(id=2, order_id=1, batch_no=2, status="shipped", created_at=datetime.now(UTC))
    final_line = OrderShipmentBatchItem(batch_id=2, order_item_id=1, planned_qty=1, shipped_qty=1)
    raw.add_all([final_batch, final_line])
    raw.flush()
    await router.change_status(order.id, receipt, request, user, session)
    assert order.status == "delivered"

    for target_status in ("pending", "in_production", "shipped"):
        with pytest.raises(AppError, match="必须填写更正原因"):
            await router.change_status(
                order.id, OrderStatusChange(status=target_status, remark="  "), request, user, session,
            )
    assert order.status == "delivered"
    assert raw.query(OrderStatusHistory).filter_by(order_id=order.id).count() == 2
    with pytest.raises(AppError, match="最多填写 255 字"):
        await router.change_status(
            order.id, OrderStatusChange(status="pending", remark="更" * 256), request, user, session,
        )

    reason = "客户只签收了第一批"
    await router.change_status(
        order.id, OrderStatusChange(status="shipped", remark=f" {reason} "), request, user, session,
    )
    history = raw.query(OrderStatusHistory).filter_by(old_status="delivered").one()
    audit = raw.query(AuditLog).filter_by(business_id=order.id, action="change_status").order_by(AuditLog.id.desc()).first()
    assert order.status == "shipped"
    assert history.remark == audit.after_data["remark"] == reason


@pytest.mark.anyio
@pytest.mark.parametrize("items", [
    [{"order_item_id": 1, "shipped_qty": 3}],
    [],
    None,
])
async def test_ship_batch_requires_complete_actuals_when_items_are_supplied(manual_order_db, monkeypatch, items):
    raw, session, followup = manual_order_db
    mark_milestone = AsyncMock()
    monkeypatch.setattr(milestones, "mark_batch_shipped", mark_milestone)
    user = make_user(101, permissions={"order:manage"})
    request = Request({"type": "http", "headers": []})
    order = SalesOrder(id=1, order_no="SO-ACTUAL", customer_id=1, owner_id=101, status="shipped")
    batch = OrderShipmentBatch(id=1, order_id=1, status="planned", created_at=datetime.now(UTC))
    lines = [
        OrderShipmentBatchItem(batch_id=1, order_item_id=i, planned_qty=5, shipped_qty=0, sku_snapshot=name)
        for i, name in ((1, "甲货"), (2, "乙货"))
    ]
    raw.add_all([order, batch, *lines])
    raw.add_all(SalesOrderItem(id=i, order_id=1, sku_id=1, quantity=5, unit_price=1, amount=5)
                for i in (1, 2))
    raw.commit()

    if items is not None:
        with pytest.raises(AppError, match="请填齐本批实发数量，未发货请填 0") as error:
            await router.ship_batch(1, 1, ShipmentBatchShip(items=items), request, user, session)
        assert error.value.http_status == 422
        assert batch.status == "planned" and batch.actual_ship_date is None
        assert [line.shipped_qty for line in lines] == [0, 0]
        assert raw.query(AuditLog).count() == 0
        mark_milestone.assert_not_awaited()
        followup.assert_not_awaited()
        payload = ShipmentBatchShip(company_freight_amount="80.13", items=[
            {"order_item_id": 1, "shipped_qty": 3}, {"order_item_id": 2, "shipped_qty": 0},
        ])
        expected = [3, 0]
    else:
        payload = ShipmentBatchShip()
        expected = [5, 5]

    response = await router.ship_batch(1, 1, payload, request, user, session)
    assert batch.status == "shipped"
    assert [line.shipped_qty for line in lines] == expected
    assert Decimal(response["data"]["summary"]["remaining_exact"]) == 10 - sum(expected)
    log = raw.query(AuditLog).one()
    shipment = (await service.order_shipments(session, order))["batches"][0]
    expected_freight = None if items is None else "80.13"
    assert shipment["company_freight_amount"] == log.after_data.get("company_freight_amount") == expected_freight
    mark_milestone.assert_awaited_once()
    followup.assert_awaited_once()


@pytest.mark.anyio
async def test_record_freight_only_once_on_visible_shipped_batch(manual_order_db):
    raw, session, _ = manual_order_db
    now = datetime.now(UTC)
    order = SalesOrder(id=1, order_no="SO-FREIGHT", customer_id=1, owner_id=101, status="completed")
    raw.add_all([
        order,
        SalesOrder(id=2, order_no="SO-OTHER", customer_id=1, owner_id=102),
        OrderShipmentBatch(id=1, order_id=1, batch_no=1, status="shipped", actual_ship_date=now.date(), created_at=now),
        OrderShipmentBatch(id=2, order_id=1, batch_no=2, status="planned", created_at=now),
        OrderShipmentBatch(id=3, order_id=1, batch_no=3, status="shipped", actual_ship_date=now.date(), created_at=now),
        OrderShipmentBatch(id=4, order_id=2, batch_no=1, status="shipped", actual_ship_date=now.date(), created_at=now),
    ])
    raw.commit()

    actor = make_user(101, permissions={"order:view"})
    app = FastAPI(default_response_class=DecimalJSONResponse)
    register_exception_handlers(app)
    app.include_router(router.router)
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = lambda: session
    path = "/orders/1/shipments/1/freight"
    body = {"company_freight_amount": "80.13"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.patch(path, json=body)).status_code == 403
        actor.permissions.add("order:manage")
        assert (await client.patch("/orders/2/shipments/4/freight", json=body)).status_code == 403
        assert (await client.patch("/orders/1/shipments/4/freight", json=body)).status_code == 404
        assert (await client.patch("/orders/1/shipments/2/freight", json=body)).status_code == 422
        for invalid in (None, "-1", "1.001"):
            assert (await client.patch(path, json={"company_freight_amount": invalid})).status_code == 400

        assert (await client.patch(path, json={**body, "customer_freight_amount": "1"})).status_code == 400
        for _ in range(2):
            saved = await client.patch(path, json=body)
            assert saved.status_code == 200
            assert saved.json()["data"] == body
        assert (await client.patch(path, json={"company_freight_amount": "81"})).status_code == 409
        assert (await client.patch(path, json={"customer_freight_amount": "80.13"})).status_code == 409
        assert order.freight_payer == "company"
        next_batch = "/orders/1/shipments/3/freight"
        assert (await client.patch(next_batch, json={"customer_freight_amount": "12.50"})).status_code == 422
        for _ in range(2):
            saved = await client.patch(next_batch, json={"company_freight_amount": "12.50"})
            assert saved.status_code == 200
            assert saved.json()["data"] == {"company_freight_amount": "12.50"}

        overview = await client.get("/orders/1/shipments")
        assert overview.status_code == 200
        by_id = {row["id"]: row for row in overview.json()["data"]["batches"]}
        assert by_id[1]["company_freight_amount"] == "80.13"
        assert by_id[2]["company_freight_amount"] is None
        assert by_id[3]["company_freight_amount"] == "12.50"
        assert by_id[3]["customer_freight_amount"] is None

    logs = raw.query(AuditLog).filter_by(action="record_shipment_freight").order_by(AuditLog.id).all()
    assert len(logs) == 2
    assert logs[0].after_data["company_freight_amount"] == "80.13"
    assert logs[1].after_data["company_freight_amount"] == "12.50"
    assert "customer_freight_amount" not in logs[1].after_data
    assert logs[0].before_data["company_freight_amount"] is None
    assert raw.get(SalesOrder, 1).status == "completed"
    assert raw.get(OrderShipmentBatch, 1).actual_ship_date == now.date()
