"""MES 传输层契约测试（不连真实 MES、不连数据库）。"""

from __future__ import annotations

import hashlib
import hmac
import json

import httpx
import pytest

from app.modules.erp.mes_adapter import (
    MesAdapter,
    MesNotFound,
    MesNotConfigured,
    MesRejected,
    MesResultUnknown,
    encode_order_body,
    sign_mes_request,
)


def _expected_signature(secret: str, stamp: str, signed_bytes: bytes) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        f"{stamp}.".encode("utf-8") + signed_bytes,
        hashlib.sha256,
    ).hexdigest()


def test_signature_matches_mes_contract_for_post_and_get():
    secret = "local-test-secret"
    stamp = "1766000000"
    body = b'{"order_no":"Q202612250001","order_version":1}'

    assert sign_mes_request(secret, stamp, body=body) == _expected_signature(
        secret, stamp, body
    )
    assert sign_mes_request(secret, stamp, identity="GET:materials") == (
        _expected_signature(secret, stamp, b"GET:materials")
    )
    assert sign_mes_request(secret, stamp, body=body) != sign_mes_request(
        secret, stamp, identity="GET:materials"
    )
    assert sign_mes_request(secret, stamp, body=body) != sign_mes_request(
        "other-secret", stamp, body=body
    )


def test_encode_order_body_keeps_chinese_and_compact_json():
    payload = {"order_no": "Q202612250001", "remark": "本地验收"}
    raw = encode_order_body(payload)
    assert raw == '{"order_no":"Q202612250001","remark":"本地验收"}'.encode("utf-8")
    assert json.loads(raw.decode("utf-8")) == payload


@pytest.mark.anyio
async def test_push_sales_order_sends_signed_payload_and_parses_response():
    secret = "local-test-secret"
    seen: list[httpx.Request] = []
    payload = {
        "order_no": "Q202612250001",
        "order_version": 1,
        "idempotency_key": "Q202612250001#1",
        "order_date": "2026-12-25T10:00:00+08:00",
        "currency": "CNY",
        "customer": {"crm_customer_id": 7, "name": "鑫瑞贸易"},
        "lines": [
            {
                "crm_line_id": 11,
                "line_no": 1,
                "sku_code": "SKU0010101",
                "unit": "件",
                "qty": "10.0000",
                "unit_price": "59.500000",
                "tax_rate": "0.130000",
                "price_mode": "TAX_INCLUSIVE",
                "promised_date": "2026-12-31",
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            201,
            json={
                "mes_order_id": "3d6f7c1e-8a55-4dc0-9f6b-1a2b3c4d5e6f",
                "document_no": "MES-2026-0001",
                "state": "RECEIVED",
                "replayed": False,
            },
        )

    adapter = MesAdapter(
        base_url="https://mes.example.test/",
        integration_key="crm-key",
        integration_secret=secret,
        timeout=5,
        transport=httpx.MockTransport(handler),
    )
    result = await adapter.push_sales_order(payload)

    assert result == {
        "mes_order_id": "3d6f7c1e-8a55-4dc0-9f6b-1a2b3c4d5e6f",
        "document_no": "MES-2026-0001",
        "state": "RECEIVED",
        "replayed": False,
    }
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert str(request.url) == "https://mes.example.test/api/v1/integration/crm/sales-orders"
    assert request.headers["X-Integration-Key"] == "crm-key"
    stamp = request.headers["X-Timestamp"]
    assert stamp.isdigit() and len(stamp) <= 12
    assert request.headers["X-Signature"] == _expected_signature(
        secret, stamp, request.content
    )
    assert json.loads(request.content.decode("utf-8")) == payload


@pytest.mark.anyio
async def test_push_order_replay_is_reported_as_replayed():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "mes_order_id": "mes-1",
                "document_no": "MES-0001",
                "state": "CONFIRMED",
                "replayed": True,
            },
        )

    adapter = MesAdapter(
        base_url="https://mes.example.test",
        integration_key="key",
        integration_secret="secret",
        transport=httpx.MockTransport(handler),
    )
    result = await adapter.push_sales_order({"order_no": "Q1", "order_version": 1})
    assert result["replayed"] is True
    assert result["state"] == "CONFIRMED"


@pytest.mark.anyio
async def test_push_order_conflict_is_rejected_with_mes_code():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={
                "code": "IDEMPOTENCY_CONFLICT",
                "message": "同一订单号内容已变化",
            },
        )

    adapter = MesAdapter(
        base_url="https://mes.example.test",
        integration_key="key",
        integration_secret="secret",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(MesRejected) as exc_info:
        await adapter.push_sales_order({"order_no": "Q1", "order_version": 1})
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "IDEMPOTENCY_CONFLICT"


@pytest.mark.anyio
async def test_push_order_unauthenticated_is_rejected_not_retried_as_unknown():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": "UNAUTHENTICATED", "detail": "签名错误"})

    adapter = MesAdapter(
        base_url="https://mes.example.test",
        integration_key="key",
        integration_secret="secret",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(MesRejected) as exc_info:
        await adapter.push_sales_order({"order_no": "Q1"})
    assert exc_info.value.status_code == 401
    assert exc_info.value.code == "UNAUTHENTICATED"


@pytest.mark.anyio
async def test_push_order_timeout_is_result_unknown():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    adapter = MesAdapter(
        base_url="https://mes.example.test",
        integration_key="key",
        integration_secret="secret",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(MesResultUnknown):
        await adapter.push_sales_order({"order_no": "Q1"})


@pytest.mark.anyio
async def test_push_order_server_error_is_result_unknown():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    adapter = MesAdapter(
        base_url="https://mes.example.test",
        integration_key="key",
        integration_secret="secret",
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(MesResultUnknown) as exc_info:
        await adapter.push_sales_order({"order_no": "Q1"})
    assert "502" in str(exc_info.value)


@pytest.mark.anyio
async def test_unconfigured_adapter_refuses_without_sending_request():
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    adapter = MesAdapter(
        base_url="",
        integration_key="",
        integration_secret="",
        transport=httpx.MockTransport(handler),
    )
    assert adapter.missing_config == [
        "MES_BASE_URL",
        "MES_INTEGRATION_KEY",
        "MES_INTEGRATION_SECRET",
    ]
    with pytest.raises(MesNotConfigured):
        await adapter.push_sales_order({"order_no": "Q1"})
    with pytest.raises(MesNotConfigured):
        await adapter.get_sales_order(order_no="Q1")
    with pytest.raises(MesNotConfigured):
        await adapter.fetch_materials()
    assert called is False


@pytest.mark.anyio
async def test_get_order_by_number_and_id_signed_as_get_identity():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "missing" in str(request.url):
            return httpx.Response(404, json={"code": "NOT_FOUND", "detail": "未找到"})
        return httpx.Response(
            200,
            json={
                "mes_order_id": "mes-1",
                "document_no": "MES-0001",
                "state": "CONFIRMED",
                "order_no": "Q202612250001",
                "lines": [],
            },
        )

    adapter = MesAdapter(
        base_url="https://mes.example.test",
        integration_key="key",
        integration_secret="secret",
        transport=httpx.MockTransport(handler),
    )
    by_number = await adapter.get_sales_order(order_no="Q202612250001")
    assert by_number["state"] == "CONFIRMED"
    by_id = await adapter.get_sales_order(order_id="mes-1")
    assert by_id["mes_order_id"] == "mes-1"

    first, second = seen
    assert first.method == "GET"
    assert first.url.path == "/api/v1/integration/crm/sales-orders/by-number/Q202612250001"
    assert first.headers["X-Signature"] == _expected_signature(
        "secret", first.headers["X-Timestamp"], b"GET:Q202612250001"
    )
    assert second.url.path == "/api/v1/integration/crm/sales-orders/mes-1"
    assert second.headers["X-Signature"] == _expected_signature(
        "secret", second.headers["X-Timestamp"], b"GET:mes-1"
    )

    with pytest.raises(MesNotFound) as exc_info:
        await adapter.get_sales_order(order_no="missing")
    assert exc_info.value.code == "NOT_FOUND"


@pytest.mark.anyio
async def test_get_order_requires_exactly_one_identifier():
    adapter = MesAdapter(
        base_url="https://mes.example.test",
        integration_key="key",
        integration_secret="secret",
    )
    with pytest.raises(ValueError):
        await adapter.get_sales_order()
    with pytest.raises(ValueError):
        await adapter.get_sales_order(order_no="Q1", order_id="mes-1")


@pytest.mark.anyio
async def test_materials_query_is_signed_with_materials_identity():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "code": "SKU0010101",
                        "name": "测试成品",
                        "specification": "",
                        "color": "",
                        "base_unit": "件",
                        "active": True,
                        "state": "PUBLISHED",
                        "configuration_version": 1,
                        "published_at": "2026-12-20T08:00:00+08:00",
                    }
                ],
                "total": 1,
                "page": 2,
                "page_size": 50,
            },
        )

    adapter = MesAdapter(
        base_url="https://mes.example.test",
        integration_key="key",
        integration_secret="secret",
        transport=httpx.MockTransport(handler),
    )
    result = await adapter.fetch_materials(
        page=2, page_size=50, published_after="2026-12-01T00:00:00+08:00"
    )
    assert result["total"] == 1
    request = seen[0]
    assert request.method == "GET"
    assert request.url.path == "/api/v1/integration/crm/materials"
    assert request.url.params["page"] == "2"
    assert request.url.params["page_size"] == "50"
    assert request.url.params["published_after"] == "2026-12-01T00:00:00+08:00"
    assert request.headers["X-Signature"] == _expected_signature(
        "secret", request.headers["X-Timestamp"], b"GET:materials"
    )