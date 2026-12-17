"""Isolated CRM HTTP acceptance. Network transport is mocked in every pytest case."""
from datetime import datetime, UTC
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select
from app.core.audit import AuditLog
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.errors import AppError
from app.modules.quote import sandbox_order as sb
from app.modules.quote.model import Quote, QuoteVersion, QuoteItem, QuoteCharge
from app.modules.quote.router import router
from tests.conftest import make_user
from tests.test_quote_opportunity_source import source_case, accounts, ACTOR  # noqa: F401

PATH = "/quotes/20/versions/20/sandbox-order"
SKU = "K0AXX00010001701"


def accepted(db):
    q = db.get(Quote, 20)
    q.status = "accepted"
    q.current_version_id = 20
    v = db.get(QuoteVersion, 20)
    v.approval_status = "approved"
    v.sent_at = v.accepted_at = datetime.now(UTC)
    line = db.get(QuoteItem, 20)
    line.sku_code_snapshot = SKU
    v.subtotal_amount = Decimal("30")
    v.total_amount = Decimal("32")
    v.logistics_amount = v.charge_amount = Decimal("2")
    db.add(QuoteCharge(quote_version_id=20, charge_type=sb.service.CHARGE_TYPE_LOGISTICS,
                       amount=2, freight_payer="customer", logistics_confirmed_at=datetime.now(UTC)))
    db.commit()


def client(session, actor=ACTOR):
    from app.core.jsonio import DecimalJSONResponse
    app = FastAPI(default_response_class=DecimalJSONResponse)
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: actor
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://isolated")


@pytest.fixture
def local(source_case, monkeypatch):
    db, session = source_case
    accepted(db)
    monkeypatch.setattr(sb.settings, "jst_sandbox_quote_no", "QA-20")
    monkeypatch.setattr(sb.settings, "jst_legacy_sandbox_partner_id", "test")
    for name in ["token", "partner_key"]:
        monkeypatch.setattr(sb.settings, "jst_legacy_sandbox_" + name, SecretStr("test"))
    calls = []

    async def fake(method, body):
        calls.append((method, body))
        if method == "shops.query":
            return {"datas": [dict(shop_id=sb.SHOP, shop_site="线下店铺", enabled=True)]}
        if method == "sku.query":
            return {"datas": [dict(sku_id=SKU, enabled=1)]}
        if method == "jushuitan.orders.upload":
            raise AppError(50201, "timeout", 502)
        assert method == "orders.single.query"
        return {"orders": [dict(shop_id=sb.SHOP, so_id=body["so_ids"][0], o_id=88, status="WaitPay",
                                freight=2, paid_amount=0, pay_amount=32,
                                items=[dict(sku_id=SKU, qty=3, price=10, amount=30)])]}
    monkeypatch.setattr(sb, "gateway", fake)
    return db, session, calls


@pytest.mark.anyio
async def test_confirm_and_recover(local):
    db, session, calls = local
    async with client(session) as http:
        info = (await http.get(PATH)).json()["data"]
        assert not calls and info["pay_amount"] == 32
        payload = dict(fingerprint=info["fingerprint"], confirm=True)
        assert (await http.post(PATH, json={**payload, "confirm": False})).status_code == 422
        assert (await http.post(PATH, json={**payload, "shop_id": 123})).status_code == 422
        assert not calls
        for _ in range(2):
            assert (await http.post(PATH, json=payload)).json()["data"]["o_id"] == 88
    orders = [b[0] for m,b in calls if m == "jushuitan.orders.upload"]
    assert len(orders) == 1 and orders[0]["shop_status"] == "WAIT_BUYER_PAY"
    assert "复核客户" not in str(orders) and "复核SKU" not in str(orders)
    assert db.scalar(select(AuditLog).where(AuditLog.action == sb.ACTION))
    assert db.get(Quote, 20).status == "accepted"


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["disabled", "draft", "version", "currency", "sku", "amount", "archive",
                                  "approval", "stale", "permissions", "tax"])
async def test_reject(local, case):
    db, session, calls = local
    q, v = db.get(Quote, 20), db.get(QuoteVersion, 20)
    if case == "disabled": sb.settings.jst_sandbox_quote_no = ""
    if case == "draft": q.status = "draft"
    if case == "version": q.current_version_id = None
    if case == "currency": v.currency = "USD"
    if case == "sku": db.get(QuoteItem, 20).sku_code_snapshot = None
    if case == "amount": v.total_amount = 33
    if case == "archive": q.archived = True
    if case == "approval": v.approval_status = "pending"
    if case == "tax": v.invoice_tax_amount = 1
    db.commit()
    user = make_user(1, permissions=["quote:manage"]) if case == "permissions" else ACTOR
    async with client(session, user) as http:
        with pytest.raises(AppError):
            if case == "stale":
                await http.post(PATH, json=dict(fingerprint="0"*64, confirm=True))
            else:
                await http.get(PATH)
    assert not calls


@pytest.mark.anyio
async def test_quote_detail_shows_sandbox_entry_only_when_configured(local, monkeypatch):
    _, session, calls = local
    async with client(session) as http:
        response = await http.get("/quote-versions/20")
        assert response.json()["data"]["quote"]["sandbox_order_enabled"] is True
        monkeypatch.setattr(sb.settings, "jst_sandbox_quote_no", "")
        response = await http.get("/quote-versions/20")
        assert response.json()["data"]["quote"]["sandbox_order_enabled"] is False
    assert not calls


@pytest.mark.anyio
async def test_full_payment_creates_once_and_locks_payment_mode(local, monkeypatch):
    _, session, calls = local
    base_gateway = sb.gateway

    async def paid_gateway(method, body):
        if method == "orders.single.query":
            result = await base_gateway(method, body)
            result["orders"][0].update(
                status="WaitConfirm", paid_amount=32,
                pays=[dict(amount=32, status="Confirmed", is_order_pay=True)],
            )
            return result
        return await base_gateway(method, body)

    monkeypatch.setattr(sb, "gateway", paid_gateway)
    async with client(session) as http:
        info = (await http.get(PATH)).json()["data"]
        payload = dict(fingerprint=info["fingerprint"], confirm=True, payment_mode="paid_in_full")
        for _ in range(2):
            receipt = (await http.post(PATH, json=payload)).json()["data"]
            assert (receipt["o_id"], receipt["status"], receipt["paid_amount"]) == (88, "WaitConfirm", 32)
        assert (await http.get(PATH)).json()["data"]["payment_mode"] == "paid_in_full"
        with pytest.raises(AppError, match="付款状态已随原单提交"):
            await http.post(PATH, json={**payload, "payment_mode": "unpaid"})

    orders = [body[0] for method, body in calls if method == "jushuitan.orders.upload"]
    assert len(orders) == 1
    assert orders[0]["shop_status"] == "WAIT_SELLER_SEND_GOODS"
    assert orders[0]["pay"]["amount"] == orders[0]["pay_amount"] == 32
    assert orders[0]["pay"]["outer_pay_id"] == f'{orders[0]["so_id"]}-PAY'


@pytest.mark.anyio
async def test_formal_quote_timeout_recovers_by_reference_without_second_upload(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.modules.quote import jst_order_submit as formal
    from app.core.errors import AppError, ErrorCode

    request = formal.ConfirmOrder(kind="offline_bulk", shop_id="123", receiver_name="验收",
        receiver_phone="13800000000", province="浙江", city="金华", district="义乌",
        address="仅隔离测试", fingerprint="a" * 64, confirm_unpaid=True)
    draft = dict(record=None, fingerprint=request.fingerprint, freight=Decimal("2"),
                 pay_amount=Decimal("12"), customer_id=8,
                 items=[dict(sku_id="SKU-1", qty=1, price=Decimal("10"), amount=Decimal("10"))])
    events = {}

    async def audit(_session, *, action, after, **_):
        events[action] = after

    mocked_upload = AsyncMock(side_effect=AppError(ErrorCode.EXTERNAL_ERROR, "timeout", 502))
    match = dict(order_id="55", shop_id="123", online_order_no="CRM-Q7-V9", amount="12", freight="2",
                 items=[dict(sku="SKU-1", quantity="1", price="10")])
    mocked_read = AsyncMock(side_effect=[dict(items=[], has_next=False), dict(items=[match], has_next=False)])
    monkeypatch.setattr(formal, "preview", AsyncMock(side_effect=lambda *a: {
        **draft, "record": events.get(formal.RESERVED),
    }))
    monkeypatch.setattr(formal, "configured_shops", lambda: {"123"})
    monkeypatch.setattr(formal.settings, "jst_quote_writer_python", "/bin/sh")
    monkeypatch.setattr(formal, "gateway", mocked_upload)
    monkeypatch.setattr(formal, "read_page", mocked_read)
    monkeypatch.setattr(formal, "write_audit", audit)
    session = SimpleNamespace(commit=AsyncMock(), scalar=AsyncMock(return_value=None))
    user = SimpleNamespace(id=1)

    with pytest.raises(AppError, match="待核对"):
        await formal.submit(session,user,7,9,request)
    result = await formal.submit(session,user,7,9,request)
    assert result["order_id"] == "55" and result["customer_id"] == 8
    assert events[formal.VERIFIED]["so_id"] == "CRM-Q7-V9"
    mocked_upload.assert_awaited_once()
    sent = mocked_upload.await_args.args[1][0]
    assert sent["shop_status"] == "WAIT_BUYER_PAY" and "pay" not in sent


@pytest.mark.anyio
async def test_formal_quote_requires_approved_shop_before_write(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.modules.quote import jst_order_submit as formal
    from app.core.errors import AppError

    monkeypatch.setattr(formal, "preview", AsyncMock(return_value={"record": None, "fingerprint": "a" * 64}))
    monkeypatch.setattr(formal, "configured_shops", lambda: set())
    upload = AsyncMock()
    monkeypatch.setattr(formal, "gateway", upload)
    form = SimpleNamespace(fingerprint="a" * 64, shop_id="123")
    with pytest.raises(AppError, match="写单授权"):
        await formal.submit(None, None, 7, 9, form)
    upload.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("taxed", [False, True])
async def test_formal_quote_http_preview_and_confirm(local, monkeypatch, taxed):
    from unittest.mock import AsyncMock
    from app.modules.quote import jst_order_submit as formal

    db, session, _ = local
    if taxed:
        version = db.get(QuoteVersion, 20)
        version.invoice_type = "normal"
        version.invoice_tax_rate = Decimal("10")
        version.other_charge_amount = version.invoice_tax_amount = Decimal("3")
        version.total_amount = Decimal("35")
        db.commit()
    path = "/quotes/20/versions/20/jst-order-submission"
    monkeypatch.setattr(formal.settings, "jst_quote_writer_python", "/bin/sh")
    monkeypatch.setattr(formal.settings, "jst_quote_write_shop_ids", "123")
    monkeypatch.setattr(formal.settings, "jst_quote_write_shop_names", {"123": "验收线下店铺"})
    monkeypatch.setattr(formal, "gateway", upload := AsyncMock(return_value={"code": 0}))
    monkeypatch.setattr(formal, "read_page", AsyncMock(return_value={"items": [{
        "order_id": "55", "shop_id": "123", "online_order_no": "CRM-Q20-V20", "amount": "32", "freight": "2",
        "items": [{"sku": SKU, "quantity": "3", "price": "10"}],
    }], "has_next": False}))
    body = dict(kind="custom", shop_id="123", receiver_name="模拟收件人", receiver_phone="13800000000",
                province="浙江省", city="金华市", district="义乌市", address="模拟地址", confirm_unpaid=True)
    async with client(session) as http:
        data = (await http.get(path)).json()["data"]
        assert data["pay_amount"] == 32 and data["shops"] == [{"id": "123", "name": "验收线下店铺"}]
        if taxed:
            from app.modules.order.jst_order_read import parse_page
            assert data["gross_total"] == 35 and data["tax_amount"] == 3
            assert "含税应收 35.00" in data["tax_note"]
            page = parse_page(dict(code=0, page_index=1, has_next=False, orders=[
                dict(o_id=55, node=data["tax_note"] + "\n其他便签", items=[])]), 1)
            formal.read_page.return_value["items"][0]["crm_tax_note"] = page["items"][0]["crm_tax_note"]
        upload.assert_not_called()
        body["fingerprint"] = data["fingerprint"]
        for _ in range(2):
            response = await http.post(path, json=body)
            assert response.json()["data"]["order_id"] == "55"
        upload.assert_awaited_once()
        from app.modules.quote.jst_quote_upload import validate
        from app.core.jsonio import exact_json_dumps
        orders = upload.await_args.args[1]
        validate(exact_json_dumps(orders), {"123"})
        assert orders[0].get("node") == data.get("tax_note")
        assert orders[0]["pay_amount"] == 32
        assert (await http.post(path + "/recheck", json={})).json()["data"]["order_id"] == "55"
        assert (await formal.verified_link(session, "CRM-Q20-V20", "123", 55))["customer_id"] == db.get(Quote, 20).customer_id
        assert await formal.verified_link(session, "CRM-Q20-V20", "124", 55) is None
