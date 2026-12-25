"""CRM ↔ MES 本地业务联调测试（内存 SQLite + 本机 MockTransport，不连外网）。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import AuditLog
from app.core.config import settings
from app.core.errors import AppError
from app.core.timebase import BUSINESS_TZ
from app.modules.customer.model import Customer
from app.modules.erp import mes_service
from app.modules.erp.mes_model import (
    PLAN_APPROVED,
    PLAN_NOT_REQUIRED,
    PLAN_PENDING,
    PLAN_PUSHED,
    PLAN_SUBMITTED,
    MesOrderPlan,
    MesOrderShare,
)
from app.modules.erp.mes_adapter import (
    MesAdapter,
    MesNotConfigured,
    MesRejected,
    MesResultUnknown,
)
from app.modules.integration.model import ExternalMapping, IntegrationLog
from app.modules.order.jst_order_store import JstOrder
from app.modules.product.model import Sku
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion
from app.modules.shipment.model import JstShipment
from app.modules.user.model import User
from conftest import SyncSessionAsAsync, make_engine

JST_ORDER_ID = 7209445
ORDER_NO = "CRM-12345678"
PROMISED = date(2026, 12, 31)


def _engine_with_mes_tables():
    engine = make_engine()
    for model in (
        AuditLog,
        QuoteItem,
        JstOrder,
        JstShipment,
        ExternalMapping,
        IntegrationLog,
        MesOrderPlan,
        MesOrderShare,
    ):
        model.__table__.create(engine, checkfirst=True)
    return engine


def _add_plan(
    raw: Session,
    *,
    status: str = PLAN_APPROVED,
    unit: str = "件",
    factory: str = "10",
    external: str = "0",
    unassigned: str = "0",
    stock: str = "10",
    production: str = "0",
    promised_date: date | None = PROMISED,
    submitted_by: int | None = 2,
):
    plan = MesOrderPlan(
        jst_order_id=JST_ORDER_ID,
        quote_id=100,
        quote_version_id=200,
        order_no=ORDER_NO,
        status=status,
        receiving_factory="默认接收厂",
        promised_date=promised_date,
        submitted_by=submitted_by,
        submitted_at=datetime.now(UTC) if submitted_by else None,
    )
    raw.add(plan)
    raw.flush()
    raw.add(
        MesOrderShare(
            plan_id=plan.id,
            quote_item_id=11,
            line_no=1,
            sku_code="SKU0010101",
            sku_name="测试成品",
            unit=unit,
            effective_qty=Decimal("10"),
            external_qty=Decimal(external),
            factory_qty=Decimal(factory),
            unassigned_qty=Decimal(unassigned),
            factory_stock_qty=Decimal(stock),
            factory_production_qty=Decimal(production),
        )
    )
    raw.flush()
    return plan


def _seed_order(
    raw: Session,
    *,
    status: str = "WaitConfirm",
    unit: str | None = "件",
    price_includes_tax: bool = True,
    quoted_price: str = "119.0000",
    jst_order_exists: bool = True,
    with_plan: bool = True,
    plan_status: str = PLAN_APPROVED,
):
    raw.add(Customer(id=7, name="鑫瑞贸易", tax_no="91330782TEST", owner_id=1))
    raw.add(Sku(id=885, product_id=1, sku_code="SKU0010101", name="测试成品", unit="件"))
    raw.add(
        Quote(
            id=100,
            quote_no="Q202612250001",
            customer_id=7,
            owner_id=1,
            status="accepted",
            current_version_id=200,
        )
    )
    raw.add(
        QuoteVersion(
            id=200,
            quote_id=100,
            version_no=1,
            currency="CNY",
            invoice_type="special",
            invoice_tax_rate=Decimal("13"),
            price_includes_tax=price_includes_tax,
            payment_terms="月结30天",
            approval_status="approved",
            created_at=datetime(2026, 12, 25, 9, 0, tzinfo=UTC),
        )
    )
    raw.add(
        QuoteItem(
            id=11,
            quote_version_id=200,
            sku_id=885,
            sku_code_snapshot="SKU0010101",
            sku_name_snapshot="测试成品",
            unit_snapshot=unit,
            quantity=Decimal("10"),
            quoted_price=Decimal(quoted_price),
            remark="客户备注",
        )
    )
    raw.add(
        AuditLog(
            id=1,
            business_type="quote",
            business_id=100,
            action="jst_order_submission_verified",
            created_at=datetime(2026, 12, 25, 10, 0, tzinfo=UTC),
            after_data={
                "order_id": str(JST_ORDER_ID),
                "version_id": 200,
                "so_id": ORDER_NO,
                "customer_id": 7,
                "shop_id": "12345",
                "items": [{"sku_id": "SKU0010101", "qty": 10, "price": "119.0000"}],
            },
        )
    )
    if jst_order_exists:
        raw.add(
            JstOrder(
                order_id=JST_ORDER_ID,
                ordered_at=datetime(2026, 12, 25, 10, 0, tzinfo=BUSINESS_TZ),
                online_order_no=ORDER_NO,
                synced_at=datetime(2026, 12, 25, 10, 1, tzinfo=UTC),
                payload={"status": status, "is_split": False, "is_merge": False},
            )
        )
    if with_plan:
        _add_plan(raw, status=plan_status, unit=unit or "")
    raw.commit()


def _mes_stub_transport(*, pushed=None, fail_timeout=False):
    orders = pushed if pushed is not None else {}
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if fail_timeout and request.method == "POST":
            raise httpx.ReadTimeout("simulated timeout", request=request)
        if request.method == "POST":
            payload = json.loads(request.content.decode("utf-8"))
            order_no = payload["order_no"]
            if order_no in orders:
                return httpx.Response(
                    200,
                    json={
                        "mes_order_id": orders[order_no]["mes_order_id"],
                        "document_no": orders[order_no]["document_no"],
                        "state": "RECEIVED",
                        "replayed": True,
                    },
                )
            order = {
                "mes_order_id": "mes-0001",
                "document_no": "MES-2026-0001",
                "state": "RECEIVED",
                "order_no": order_no,
                "lines": [
                    {
                        "crm_line_id": line["crm_line_id"],
                        "line_no": line["line_no"],
                        "sku_code": line["sku_code"],
                        "qty": line["qty"],
                        "terminated_qty": "0.0000",
                        "shipped_qty": "0.0000",
                        "accepted_qty": "0.0000",
                    }
                    for line in payload["lines"]
                ],
            }
            orders[order_no] = order
            return httpx.Response(
                201,
                json={
                    "mes_order_id": order["mes_order_id"],
                    "document_no": order["document_no"],
                    "state": "RECEIVED",
                    "replayed": False,
                },
            )
        if request.method == "GET":
            path = request.url.path
            if path.startswith("/api/v1/integration/crm/sales-orders/by-number/"):
                order_no = path.rsplit("/", 1)[-1]
                for order in orders.values():
                    if order["order_no"] == order_no:
                        return httpx.Response(200, json=order)
                return httpx.Response(404, json={"code": "NOT_FOUND", "detail": "未找到"})
        return httpx.Response(404, json={"code": "NOT_FOUND", "detail": "未找到"})

    return httpx.MockTransport(handler), calls, orders


def _adapter(transport: httpx.MockTransport, *, timeout: float = 5) -> MesAdapter:
    return MesAdapter(
        base_url="https://mes.local.test",
        integration_key="local-key",
        integration_secret="local-secret",
        timeout=timeout,
        transport=transport,
    )


@pytest.mark.anyio
async def test_build_payload_uses_verified_quote_and_mes_contract():
    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw)
        session = SyncSessionAsAsync(raw)
        payload = await mes_service.build_order_payload(
            session, JST_ORDER_ID, promised_date=PROMISED
        )

    assert payload == {
        "order_no": ORDER_NO,
        "order_version": 1,
        "idempotency_key": f"{ORDER_NO}#1",
        "order_date": "2026-12-25T10:00:00+08:00",
        "currency": "CNY",
        "payment_terms": "月结30天",
        "remark": "CRM报价 Q202612250001 第1版",
        "customer": {
            "crm_customer_id": 7,
            "name": "鑫瑞贸易",
            "tax_no": "91330782TEST",
        },
        "lines": [
            {
                "crm_line_id": 11,
                "line_no": 1,
                "sku_code": "SKU0010101",
                "sku_name": "测试成品",
                "unit": "件",
                "qty": "10.0000",
                "unit_price": "119.000000",
                "tax_rate": "0.130000",
                "price_mode": "TAX_INCLUSIVE",
                "promised_date": "2026-12-31",
                "remark": "客户备注",
            }
        ],
    }


@pytest.mark.anyio
async def test_build_payload_keeps_tax_exclusive_mode():
    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw, price_includes_tax=False, quoted_price="100.0000")
        payload = await mes_service.build_order_payload(
            SyncSessionAsAsync(raw), JST_ORDER_ID, promised_date=PROMISED
        )
    line = payload["lines"][0]
    assert line["price_mode"] == "TAX_EXCLUSIVE"
    assert line["unit_price"] == "100.000000"
    assert line["tax_rate"] == "0.130000"


@pytest.mark.anyio
async def test_push_order_writes_mapping_log_and_is_idempotent():
    engine = _engine_with_mes_tables()
    transport, calls, orders = _mes_stub_transport()
    with Session(engine) as raw:
        _seed_order(raw)
        session = SyncSessionAsAsync(raw)
        first = await mes_service.push_order(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            adapter=_adapter(transport),
        )
        second = await mes_service.push_order(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            adapter=_adapter(transport),
        )
        mapping = raw.scalar(
            select(ExternalMapping).where(
                ExternalMapping.system_type == "MES",
                ExternalMapping.business_type == "order",
                ExternalMapping.internal_id == JST_ORDER_ID,
            )
        )
        logs = raw.scalars(
            select(IntegrationLog).where(
                IntegrationLog.integration_type == "mes",
                IntegrationLog.business_id == JST_ORDER_ID,
            )
        ).all()
        status = await mes_service.get_local_status(session, JST_ORDER_ID)

    assert first["pushed"] is True and first["mes_order_id"] == "mes-0001"
    assert first["state"] == "RECEIVED" and first["replayed"] is False
    assert second["pushed"] is False and second["already_pushed"] is True
    assert second["mes_order_id"] == "mes-0001"
    assert len(calls) == 1  # 第二次走本地映射，不重复外发
    assert len(orders) == 1
    assert mapping is not None and mapping.external_id == "mes-0001"
    assert mapping.external_code == "MES-2026-0001"
    assert len(logs) == 1 and logs[0].status == "success"
    assert logs[0].request_data["idempotency_key"] == f"{ORDER_NO}#1"
    assert status["mapped"] is True and status["order_status"] == "RECEIVED"


@pytest.mark.anyio
async def test_push_order_conflict_records_failed_log_and_leaves_no_mapping():
    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw)
        session = SyncSessionAsAsync(raw)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                409,
                json={"code": "CUSTOMER_UNMAPPED", "message": "请先把 CRM 客户对应到本厂客户"},
            )

        with pytest.raises(MesRejected) as exc_info:
            await mes_service.push_order(
                session,
                jst_order_id=JST_ORDER_ID,
                promised_date=PROMISED,
                adapter=_adapter(httpx.MockTransport(handler)),
            )
        log = raw.scalar(select(IntegrationLog).where(IntegrationLog.integration_type == "mes"))
        mapping = raw.scalar(
            select(ExternalMapping).where(ExternalMapping.system_type == "MES")
        )

    assert exc_info.value.code == "CUSTOMER_UNMAPPED"
    assert log.status == "failed"
    assert "CUSTOMER_UNMAPPED" in (log.response_data or {}).get("code", "")
    assert mapping is None


@pytest.mark.anyio
async def test_timeout_is_unknown_and_next_push_recovers_by_query_without_duplicate():
    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw)
        session = SyncSessionAsAsync(raw)
        timeout_transport, _, _ = _mes_stub_transport(fail_timeout=True)
        with pytest.raises(MesResultUnknown):
            await mes_service.push_order(
                session,
                jst_order_id=JST_ORDER_ID,
                promised_date=PROMISED,
                adapter=_adapter(timeout_transport, timeout=0.05),
            )
        log = raw.scalar(select(IntegrationLog).where(IntegrationLog.integration_type == "mes"))
        assert log.status == "unknown"

        # 模拟 MES 实际已落单，第二次先 GET 按原订单号回查，查到后不再 POST。
        transport, calls, _ = _mes_stub_transport(
            pushed={
                ORDER_NO: {
                    "mes_order_id": "mes-recovered",
                    "document_no": "MES-RECOVERED",
                    "state": "CONFIRMED",
                    "order_no": ORDER_NO,
                    "lines": [],
                }
            }
        )
        result = await mes_service.push_order(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            adapter=_adapter(transport),
        )
        mapping = raw.scalar(
            select(ExternalMapping).where(ExternalMapping.system_type == "MES")
        )
        log = raw.scalar(select(IntegrationLog).where(IntegrationLog.integration_type == "mes"))

    assert result["recovered"] is True
    assert result["mes_order_id"] == "mes-recovered"
    assert [request.method for request in calls] == ["GET"]
    assert mapping is not None and mapping.external_id == "mes-recovered"
    assert log.status == "success" and log.response_data["recovered_by_query"] is True


@pytest.mark.anyio
async def test_push_order_unconfigured_is_refused_and_logged_skipped():
    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw)
        session = SyncSessionAsAsync(raw)
        adapter = MesAdapter(base_url="", integration_key="", integration_secret="")
        with pytest.raises(MesNotConfigured):
            await mes_service.push_order(
                session,
                jst_order_id=JST_ORDER_ID,
                promised_date=PROMISED,
                adapter=adapter,
            )
        log = raw.scalar(select(IntegrationLog).where(IntegrationLog.integration_type == "mes"))
    assert log.status == "skipped"


@pytest.mark.anyio
async def test_push_rejects_cancelled_missing_snapshot_shipped_and_missing_unit():
    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw, status="Cancelled")
        session = SyncSessionAsAsync(raw)
        with pytest.raises(AppError, match="未出库正式单|拆单"):
            await mes_service.build_order_payload(session, JST_ORDER_ID, promised_date=PROMISED)

    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw, jst_order_exists=False)
        with pytest.raises(AppError, match="找不到聚水潭订单快照"):
            await mes_service.build_order_payload(
                SyncSessionAsAsync(raw), JST_ORDER_ID, promised_date=PROMISED
            )

    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw)
        raw.add(
            JstShipment(
                id=1,
                io_id=9001,
                o_id=JST_ORDER_ID,
                so_id=ORDER_NO,
                shop_id="12345",
                status="Confirmed",
                io_date=datetime(2026, 12, 26, 2, 0, tzinfo=UTC),
            )
        )
        raw.commit()
        with pytest.raises(AppError, match="确认出库"):
            await mes_service.build_order_payload(
                SyncSessionAsAsync(raw), JST_ORDER_ID, promised_date=PROMISED
            )

    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw, unit=None)
        with pytest.raises(AppError, match="缺少单位"):
            await mes_service.build_order_payload(
                SyncSessionAsAsync(raw), JST_ORDER_ID, promised_date=PROMISED
            )


@pytest.mark.anyio
async def test_push_rejects_old_cancelled_receipt():
    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw)
        raw.add(
            AuditLog(
                id=2,
                business_type="quote",
                business_id=100,
                action="jst_order_submission_cancelled",
                created_at=datetime(2026, 12, 25, 11, 0, tzinfo=UTC),
                after_data={"order_id": str(JST_ORDER_ID), "version_id": 200, "so_id": ORDER_NO},
            )
        )
        raw.commit()
        with pytest.raises(AppError, match="已取消|不是当前有效"):
            await mes_service.build_order_payload(
                SyncSessionAsAsync(raw), JST_ORDER_ID, promised_date=PROMISED
            )


@pytest.mark.anyio
async def test_all_mes_webhook_states_recorded_and_duplicates_ignored():
    engine = _engine_with_mes_tables()
    transport, _, _ = _mes_stub_transport()
    with Session(engine) as raw:
        _seed_order(raw)
        session = SyncSessionAsAsync(raw)
        await mes_service.push_order(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            adapter=_adapter(transport),
        )

        accepted = []
        for index, status in enumerate(
            ["RECEIVED", "CONFIRMED", "IN_PRODUCTION"], start=1
        ):
            result = await mes_service.apply_mes_webhook(
                session,
                event_type="order",
                payload={
                    "source": "MES",
                    "event_id": f"mes-order-evt-{index}",
                    "order_no": ORDER_NO,
                    "erp_order_id": "mes-0001",
                    "status": status,
                    "remark": f"MES {status}",
                },
            )
            accepted.append(result["result"])

        duplicate = await mes_service.apply_mes_webhook(
            session,
            event_type="order",
            payload={
                "source": "MES",
                "event_id": "mes-order-evt-1",
                "order_no": ORDER_NO,
                "erp_order_id": "mes-0001",
                "status": "RECEIVED",
                "remark": "MES RECEIVED",
            },
        )
        partial = await mes_service.apply_mes_webhook(
            session,
            event_type="shipment",
            payload={
                "source": "MES",
                "event_id": "mes-ship-evt-1",
                "order_no": ORDER_NO,
                "erp_order_id": "mes-0001",
                "status": "PARTIALLY_SHIPPED",
                "remark": "MES 发运单 SH-1 已出库",
                "shipment": {
                    "mes_shipment_id": "sh-1",
                    "document_no": "SH-1",
                    "dispatched_at": "2026-12-27T10:00:00+08:00",
                    "carrier_name": "顺丰",
                    "tracking_no": "SF001",
                    "lines": [{"crm_line_id": 11, "qty": "4.0000"}],
                },
            },
        )
        shipped = await mes_service.apply_mes_webhook(
            session,
            event_type="shipment",
            payload={
                "source": "MES",
                "event_id": "mes-ship-evt-2",
                "order_no": ORDER_NO,
                "erp_order_id": "mes-0001",
                "status": "SHIPPED",
                "remark": "MES 发运单 SH-2 已出库",
                "shipment": {
                    "mes_shipment_id": "sh-2",
                    "document_no": "SH-2",
                    "dispatched_at": "2026-12-28T10:00:00+08:00",
                    "carrier_name": "顺丰",
                    "tracking_no": "SF002",
                    "lines": [{"crm_line_id": 11, "qty": "6.0000"}],
                },
            },
        )
        delivered = await mes_service.apply_mes_webhook(
            session,
            event_type="order",
            payload={
                "source": "MES",
                "event_id": "mes-order-evt-4",
                "order_no": ORDER_NO,
                "erp_order_id": "mes-0001",
                "status": "DELIVERED",
                "remark": "MES 交货义务已完成",
            },
        )
        status = await mes_service.get_local_status(session, JST_ORDER_ID)

    assert accepted == ["accepted"] * 3
    assert duplicate["result"] == "duplicate"
    assert partial["result"] == "accepted"
    assert shipped["result"] == "accepted"
    assert delivered["result"] == "accepted"
    assert status["order_status"] == "DELIVERED"
    assert status["shipment_status"] == "SHIPPED"
    assert status["shipped_lines"] == [{"crm_line_id": 11, "qty": "10.0000"}]
    assert len(status["events"]) == 6


@pytest.mark.anyio
async def test_mes_webhook_rejects_wrong_status_unmapped_and_number_mismatch():
    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw)
        session = SyncSessionAsAsync(raw)

        with pytest.raises(AppError) as exc_info:
            await mes_service.apply_mes_webhook(
                session,
                event_type="order",
                payload={
                    "source": "MES",
                    "event_id": "bad-1",
                    "order_no": ORDER_NO,
                    "erp_order_id": "mes-0001",
                    "status": "PARTIALLY_SHIPPED",
                },
            )
        assert exc_info.value.http_status == 400

        with pytest.raises(AppError) as exc_info:
            await mes_service.apply_mes_webhook(
                session,
                event_type="order",
                payload={
                    "source": "MES",
                    "event_id": "bad-2",
                    "order_no": ORDER_NO,
                    "erp_order_id": "unknown-mes",
                    "status": "RECEIVED",
                },
            )
        assert exc_info.value.http_status == 404

        raw.add(
            ExternalMapping(
                system_type="MES",
                business_type="order",
                internal_id=JST_ORDER_ID,
                external_id="mes-0001",
                external_code="MES-2026-0001",
            )
        )
        raw.commit()
        with pytest.raises(AppError) as exc_info:
            await mes_service.apply_mes_webhook(
                session,
                event_type="order",
                payload={
                    "source": "MES",
                    "event_id": "bad-3",
                    "order_no": "CRM-DIFFERENT",
                    "erp_order_id": "mes-0001",
                    "status": "RECEIVED",
                },
            )
        assert exc_info.value.http_status == 409
        logs = raw.scalars(
            select(IntegrationLog).where(IntegrationLog.integration_type == "mes")
        ).all()
        assert {log.status for log in logs} == {"unmatched", "conflict"}


@pytest.mark.anyio
async def test_mes_webhook_route_returns_top_level_result(monkeypatch):
    from app.core.database import get_db
    from app.main import app

    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw)
        raw.add(
            ExternalMapping(
                system_type="MES",
                business_type="order",
                internal_id=JST_ORDER_ID,
                external_id="mes-0001",
                external_code="MES-2026-0001",
            )
        )
        raw.commit()
        session = SyncSessionAsAsync(raw)
        monkeypatch.setattr(settings, "erp_webhook_secret", "local-webhook-secret")
        app.dependency_overrides[get_db] = lambda: session
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/v1/webhooks/erp/order-status",
                    headers={"X-ERP-Secret": "local-webhook-secret"},
                    json={
                        "source": "MES",
                        "event_id": "mes-order-evt-route-1",
                        "order_no": ORDER_NO,
                        "erp_order_id": "mes-0001",
                        "status": "CONFIRMED",
                        "remark": "MES 已审核确认接单",
                    },
                )
                replay = await client.post(
                    "/api/v1/webhooks/erp/order-status",
                    headers={"X-ERP-Secret": "local-webhook-secret"},
                    json={
                        "source": "MES",
                        "event_id": "mes-order-evt-route-1",
                        "order_no": ORDER_NO,
                        "erp_order_id": "mes-0001",
                        "status": "CONFIRMED",
                        "remark": "MES 已审核确认接单",
                    },
                )
        finally:
            app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    assert response.json()["result"] == "accepted"
    assert replay.status_code == 200
    assert replay.json()["result"] == "duplicate"

@pytest.mark.anyio
async def test_legacy_erp_webhook_path_still_returns_ok_wrapper(monkeypatch):
    """没有 source=MES 的旧聚水潭回调必须继续走原响应包装，不能被 MES 分流改坏。"""
    from app.core.database import get_db
    from app.main import app
    from app.modules.erp import router as erp_router

    async def fake_apply_status_webhook(session, **kwargs):
        return {"matched": True, "message": "已处理", "order_id": 1}

    monkeypatch.setattr(erp_router.svc, "apply_status_webhook", fake_apply_status_webhook)
    monkeypatch.setattr(settings, "erp_webhook_secret", "local-webhook-secret")
    app.dependency_overrides[get_db] = lambda: object()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/v1/webhooks/erp/order-status",
                headers={"X-ERP-Secret": "local-webhook-secret"},
                json={"order_no": "JST-OLD", "erp_order_id": "1", "status": "Sent"},
            )
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    body = response.json()
    assert body["code"] == 0
    assert body["data"]["matched"] is True
    assert "result" not in body


# ---------------------------------------------------------------- 待确认队列/份额审批


class _Actor:
    """轻量当前用户替身；真实请求里由 CurrentUser 注入，这里只测业务服务。"""

    def __init__(self, user_id: int, *, roles=(), permissions=()):
        self.id = user_id
        self.name = f"用户{user_id}"
        self.roles = list(roles)
        self.permissions = set(permissions)
        self.department_id = None
        self.data_scope = "all"

    def has(self, code: str) -> bool:
        return "admin" in self.roles or code in self.permissions


def _share_line(
    item_id: int = 11,
    *,
    effective: str = "10",
    external: str = "0",
    factory: str = "10",
    unassigned: str | None = None,
    stock: str = "10",
    production: str = "0",
):
    if unassigned is None:
        unassigned = str(Decimal(effective) - Decimal(external) - Decimal(factory))
    return {
        "quote_item_id": item_id,
        "external_qty": external,
        "factory_qty": factory,
        "unassigned_qty": unassigned,
        "factory_stock_qty": stock,
        "factory_production_qty": production,
    }


@pytest.mark.anyio
async def test_plan_save_validates_each_original_line_and_breakdown():
    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw, with_plan=False)
        session = SyncSessionAsAsync(raw)
        actor = _Actor(1, permissions={"order:manage", "order:view", "quote:view"})
        plan = await mes_service.save_plan(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            lines=[
                _share_line(
                    external="1",
                    factory="8",
                    unassigned="1",
                    stock="3",
                    production="5",
                )
            ],
            operator_id=actor.id,
        )
        shares = raw.scalars(select(MesOrderShare).where(MesOrderShare.plan_id == plan.id)).all()

        with pytest.raises(AppError, match="必须等于有效应交量"):
            await mes_service.save_plan(
                session,
                jst_order_id=JST_ORDER_ID,
                promised_date=PROMISED,
                lines=[_share_line(external="1", factory="8", unassigned="0", stock="8")],
                operator_id=actor.id,
            )
        with pytest.raises(AppError, match="必须等于工厂份额"):
            await mes_service.save_plan(
                session,
                jst_order_id=JST_ORDER_ID,
                promised_date=PROMISED,
                lines=[
                    _share_line(
                        external="1",
                        factory="8",
                        unassigned="1",
                        stock="3",
                        production="4",
                    )
                ],
                operator_id=actor.id,
            )
        with pytest.raises(AppError, match="最多保留四位小数"):
            await mes_service.save_plan(
                session,
                jst_order_id=JST_ORDER_ID,
                promised_date=PROMISED,
                lines=[
                    _share_line(
                        external="1.00001",
                        factory="7.99999",
                        unassigned="1",
                        stock="3",
                        production="4.99999",
                    )
                ],
                operator_id=actor.id,
            )

    assert plan.status == PLAN_PENDING
    assert len(shares) == 1
    assert shares[0].external_qty == Decimal("1.0000")
    assert shares[0].factory_qty == Decimal("8.0000")
    assert shares[0].unassigned_qty == Decimal("1.0000")
    assert shares[0].factory_stock_qty == Decimal("3.0000")
    assert shares[0].factory_production_qty == Decimal("5.0000")


@pytest.mark.anyio
async def test_submit_rejects_unassigned_share_until_fully_allocated():
    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw, with_plan=False)
        session = SyncSessionAsAsync(raw)
        await mes_service.save_plan(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            lines=[
                _share_line(
                    effective="10",
                    external="1",
                    factory="8",
                    unassigned="1",
                    stock="3",
                    production="5",
                )
            ],
            operator_id=1,
        )
        with pytest.raises(AppError, match="还有待分配量 1.0000"):
            await mes_service.submit_plan(session, jst_order_id=JST_ORDER_ID, operator_id=1)
        plan = await mes_service._load_plan(session, JST_ORDER_ID)
        assert plan is not None and plan.status == PLAN_PENDING

        await mes_service.save_plan(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            lines=[
                _share_line(
                    effective="10",
                    external="2",
                    factory="8",
                    unassigned="0",
                    stock="3",
                    production="5",
                )
            ],
            operator_id=1,
        )
        await mes_service.submit_plan(session, jst_order_id=JST_ORDER_ID, operator_id=1)
        plan_after = await mes_service._load_plan(session, JST_ORDER_ID)

    assert plan_after is not None and plan_after.status == PLAN_SUBMITTED


@pytest.mark.anyio
async def test_all_external_approval_marks_not_required_without_calling_mes():
    engine = _engine_with_mes_tables()
    transport, calls, _ = _mes_stub_transport()
    with Session(engine) as raw:
        _seed_order(raw, with_plan=False)
        session = SyncSessionAsAsync(raw)
        await mes_service.save_plan(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            lines=[_share_line(external="10", factory="0", stock="0", production="0")],
            operator_id=1,
        )
        await mes_service.submit_plan(session, jst_order_id=JST_ORDER_ID, operator_id=1)
        plan = await mes_service.approve_plan(session, jst_order_id=JST_ORDER_ID, operator_id=2)
        with pytest.raises(AppError, match="无需推送"):
            await mes_service.push_order(
                session, jst_order_id=JST_ORDER_ID, adapter=_adapter(transport)
            )

    assert plan.status == PLAN_NOT_REQUIRED
    assert plan.request_payload is None and plan.request_bytes is None
    assert calls == []


@pytest.mark.anyio
async def test_factory_share_only_payload_is_frozen_and_pushed_once():
    engine = _engine_with_mes_tables()
    transport, calls, orders = _mes_stub_transport()
    with Session(engine) as raw:
        _seed_order(raw, with_plan=False)
        raw.add(
            QuoteItem(
                id=12,
                quote_version_id=200,
                sku_id=885,
                sku_code_snapshot="SKU0020202",
                sku_name_snapshot="外仓成品",
                unit_snapshot="件",
                quantity=Decimal("5"),
                quoted_price=Decimal("100"),
                remark="只走外仓",
            )
        )
        raw.commit()
        session = SyncSessionAsAsync(raw)
        await mes_service.save_plan(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            lines=[
                _share_line(
                    effective="10",
                    external="2",
                    factory="8",
                    unassigned="0",
                    stock="3",
                    production="5",
                ),
                _share_line(
                    item_id=12,
                    effective="5",
                    external="5",
                    factory="0",
                    unassigned="0",
                    stock="0",
                    production="0",
                ),
            ],
            operator_id=1,
        )
        await mes_service.submit_plan(session, jst_order_id=JST_ORDER_ID, operator_id=1)
        plan = await mes_service.approve_plan(session, jst_order_id=JST_ORDER_ID, operator_id=2)
        approved_status = plan.status
        frozen_digest = plan.request_digest
        frozen_bytes = bytes(plan.request_bytes)
        payload = await mes_service.build_order_payload(session, JST_ORDER_ID)
        first = await mes_service.push_order(
            session, jst_order_id=JST_ORDER_ID, adapter=_adapter(transport)
        )
        second = await mes_service.push_order(
            session, jst_order_id=JST_ORDER_ID, adapter=_adapter(transport)
        )
        plan_after = await mes_service._load_plan(session, JST_ORDER_ID)

    assert approved_status == PLAN_APPROVED
    assert [line["crm_line_id"] for line in payload["lines"]] == [11]
    assert payload["lines"][0]["qty"] == "8.0000"  # 工厂总份额，不是需生产 5，也不是整单 10
    assert frozen_digest == hashlib.sha256(frozen_bytes).hexdigest()
    assert calls and calls[0].content == frozen_bytes
    assert len(payload["lines"]) == 1 and payload["lines"][0]["line_no"] == 1
    assert first["pushed"] is True and len(orders) == 1
    assert second["already_pushed"] is True and len(calls) == 1
    assert plan_after.status == PLAN_PUSHED


@pytest.mark.anyio
async def test_submit_locks_shares_and_reject_returns_to_editable_pending():
    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw, with_plan=False)
        session = SyncSessionAsAsync(raw)
        await mes_service.save_plan(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            lines=[_share_line()],
            operator_id=1,
        )
        await mes_service.submit_plan(session, jst_order_id=JST_ORDER_ID, operator_id=1)
        with pytest.raises(AppError, match="不能修改"):
            await mes_service.save_plan(
                session,
                jst_order_id=JST_ORDER_ID,
                promised_date=PROMISED,
                lines=[_share_line()],
                operator_id=1,
            )
        with pytest.raises(AppError, match="必须填写原因"):
            await mes_service.reject_plan(
                session, jst_order_id=JST_ORDER_ID, remark=" ", operator_id=2
            )
        rejected = await mes_service.reject_plan(
            session, jst_order_id=JST_ORDER_ID, remark="工厂份额要再核对", operator_id=2
        )
        rejected_status = rejected.status
        rejected_remark = rejected.decision_remark
        edited = await mes_service.save_plan(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            lines=[_share_line(external="2", factory="8", stock="8", production="0")],
            operator_id=1,
        )
        edited_remark = edited.decision_remark

    assert rejected_status == PLAN_PENDING
    assert rejected_remark == "工厂份额要再核对"
    assert edited_remark is None


@pytest.mark.anyio
async def test_direct_push_without_approved_plan_is_refused():
    engine = _engine_with_mes_tables()
    transport, calls, _ = _mes_stub_transport()
    with Session(engine) as raw:
        _seed_order(raw, with_plan=False)
        session = SyncSessionAsAsync(raw)
        with pytest.raises(AppError, match="待确认队列"):
            await mes_service.push_order(
                session, jst_order_id=JST_ORDER_ID, adapter=_adapter(transport)
            )
        await mes_service.save_plan(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            lines=[_share_line()],
            operator_id=1,
        )
        with pytest.raises(AppError, match="尚未审批通过"):
            await mes_service.push_order(
                session, jst_order_id=JST_ORDER_ID, adapter=_adapter(transport)
            )
    assert calls == []


@pytest.mark.anyio
async def test_queue_detail_shows_default_unassigned_and_blocks_cancelled_order():
    engine = _engine_with_mes_tables()
    with Session(engine) as raw:
        _seed_order(raw, with_plan=False)
        session = SyncSessionAsAsync(raw)
        actor = _Actor(
            1,
            roles=["salesperson"],
            permissions={"order:view", "order:manage", "quote:view"},
        )
        listed = await mes_service.list_queue(session, actor)
        detail = await mes_service.get_plan_detail(session, actor, JST_ORDER_ID)
        await mes_service.save_plan(
            session,
            jst_order_id=JST_ORDER_ID,
            promised_date=PROMISED,
            lines=[_share_line()],
            operator_id=1,
        )
        await mes_service.submit_plan(session, jst_order_id=JST_ORDER_ID, operator_id=1)

        manager = _Actor(
            2,
            roles=["sales_manager"],
            permissions={"order:view", "order:manage", "quote:view"},
        )
        manager_detail = await mes_service.get_plan_detail(session, manager, JST_ORDER_ID)
        self_manager = _Actor(
            1,
            roles=["sales_manager"],
            permissions={"order:view", "order:manage", "quote:view"},
        )
        self_detail = await mes_service.get_plan_detail(session, self_manager, JST_ORDER_ID)

        order = raw.get(JstOrder, JST_ORDER_ID)
        order.payload = {**order.payload, "status": "Cancelled"}
        raw.commit()
        blocked_detail = await mes_service.get_plan_detail(session, manager, JST_ORDER_ID)
        blocked_list = await mes_service.list_queue(session, manager)

    assert listed["total"] == 1 and listed["counts"]["pending"] == 1
    assert listed["items"][0]["shares_summary"]["unassigned_qty"] == "10.0000"
    assert listed["items"][0]["shares_summary"]["effective_qty"] == "10.0000"
    assert detail["lines"][0]["effective_qty"] == "10.0000"
    assert detail["lines"][0]["unassigned_qty"] == "10.0000"
    assert detail["lines"][0]["factory_qty"] == "0.0000"
    assert detail["permissions"]["can_edit"] is True
    assert manager_detail["permissions"]["can_approve"] is True
    assert self_detail["permissions"]["can_approve"] is False
    assert "不能审批自己提交的份额" in self_detail["permissions"]["approver_denied_reason"]
    assert blocked_detail["eligible"] is False
    assert "已取消" in blocked_detail["blocked_reason"] or "状态" in blocked_detail["blocked_reason"]
    assert blocked_list["items"][0]["eligible"] is False


@pytest.mark.anyio
async def test_mes_queue_routes_save_submit_approve_and_auto_push(monkeypatch):
    from app.core.database import get_db
    from app.core.deps import get_current_user
    from app.main import app

    engine = _engine_with_mes_tables()
    transport, calls, _ = _mes_stub_transport()
    real_push = mes_service.push_order

    async def push_with_stub(session, *, jst_order_id, promised_date=None, adapter=None):
        return await real_push(
            session,
            jst_order_id=jst_order_id,
            promised_date=promised_date,
            adapter=adapter or _adapter(transport),
        )

    monkeypatch.setattr(mes_service, "push_order", push_with_stub)
    with Session(engine) as raw:
        _seed_order(raw, with_plan=False)
        raw.add(
            User(
                id=1,
                name="业务员",
                username="sales1",
                password_hash="x",
                status="active",
            )
        )
        raw.add(
            User(
                id=2,
                name="销售主管",
                username="manager1",
                password_hash="x",
                status="active",
            )
        )
        raw.commit()
        session = SyncSessionAsAsync(raw)
        sales = _Actor(
            1,
            roles=["salesperson"],
            permissions={"order:view", "order:manage", "quote:view"},
        )
        manager = _Actor(
            2,
            roles=["sales_manager"],
            permissions={"order:view", "order:manage", "quote:view"},
        )
        app.dependency_overrides[get_db] = lambda: session
        app.dependency_overrides[get_current_user] = lambda: manager
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                app.dependency_overrides[get_current_user] = lambda: sales
                saved = await client.put(
                    f"/api/v1/integrations/mes/queue/{JST_ORDER_ID}",
                    json={
                        "promised_date": PROMISED.isoformat(),
                        "lines": [_share_line()],
                    },
                )
                submitted = await client.post(
                    f"/api/v1/integrations/mes/queue/{JST_ORDER_ID}/submit"
                )
                app.dependency_overrides[get_current_user] = lambda: sales
                forbidden = await client.post(
                    f"/api/v1/integrations/mes/queue/{JST_ORDER_ID}/approve"
                )
                app.dependency_overrides[get_current_user] = lambda: manager
                approved = await client.post(
                    f"/api/v1/integrations/mes/queue/{JST_ORDER_ID}/approve"
                )
                listed = await client.get("/api/v1/integrations/mes/queue?status=pushed")
        finally:
            app.dependency_overrides.pop(get_db, None)
            app.dependency_overrides.pop(get_current_user, None)

    assert saved.status_code == 200
    assert saved.json()["data"]["plan"]["status"] == PLAN_PENDING
    assert submitted.status_code == 200
    assert submitted.json()["data"]["plan"]["status"] == PLAN_SUBMITTED
    assert forbidden.status_code == 403
    assert approved.status_code == 200
    approved_data = approved.json()["data"]
    assert approved_data["push"]["pushed"] is True
    assert approved_data["detail"]["plan"]["status"] == PLAN_PUSHED
    assert len(calls) == 1
    assert listed.status_code == 200
    assert listed.json()["data"]["counts"]["pushed"] == 1
