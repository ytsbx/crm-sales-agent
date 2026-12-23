"""Isolated CRM HTTP acceptance. Network transport is mocked in every pytest case."""
from datetime import datetime, UTC
from decimal import Decimal

import sys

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
    monkeypatch.setattr("app.modules.quote.jst_order_submit._new_reference", lambda: "CRM-72836195")
    db, session = source_case
    accepted(db)
    monkeypatch.setattr(sb.settings, "jst_sandbox_quote_no", "QA-20")
    monkeypatch.setattr(sb.settings, "jst_quote_formal_staff_names", [
        "业务甲", "模拟业务", "操作员", "下单人", "负责人甲", "负责人乙",
    ])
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
@pytest.mark.parametrize("kind", ["offline_bulk", "custom"])
async def test_formal_quote_timeout_recovers_by_reference_without_second_upload(monkeypatch, kind):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.modules.quote import jst_order_submit as formal
    from app.core.errors import AppError, ErrorCode

    request = formal.ConfirmOrder(kind=kind, shop_id="123", receiver_name="验收",
        receiver_phone="13800000000", province="浙江", city="金华", district="义乌",
        address="仅隔离测试", fingerprint="a" * 64, delivery_method="现付+送货上门", confirm_unpaid=True)
    draft = dict(record=None, fingerprint=request.fingerprint, freight=Decimal("2"),
                 pay_amount=Decimal("12"), customer_id=8,
                 items=[dict(sku_id="SKU-1", qty=1, price=Decimal("10"), amount=Decimal("10"))])
    events = {}

    async def audit(_session, *, action, after, **_):
        events[action] = after

    mocked_upload = AsyncMock(side_effect=AppError(ErrorCode.EXTERNAL_ERROR, "timeout", 502))
    match = dict(status="WaitPay", shop_buyer_id="CRM000008", order_id="55", shop_id="123", online_order_no="CRM-39581726", amount="12", freight="2",
                 items=[dict(sku="SKU-1", quantity="1", price="10")])
    mocked_read = AsyncMock(side_effect=[dict(items=[], has_next=False), dict(items=[dict(match, shop_buyer_id="CRM000009")], has_next=False), dict(items=[match], has_next=False)])
    monkeypatch.setattr(formal, "preview", AsyncMock(side_effect=lambda *a: {
        **draft, "record": events.get(formal.RESERVED),
    }))
    monkeypatch.setattr(formal, "configured_shops", lambda: {"123"})
    monkeypatch.setattr(formal.settings, "jst_quote_writer_python", sys.executable)
    monkeypatch.setattr(formal, "gateway", mocked_upload)
    monkeypatch.setattr(formal, "read_page", mocked_read)
    monkeypatch.setattr(formal, "write_audit", audit)
    monkeypatch.setattr(formal, "_new_reference", lambda: "CRM-39581726")
    session = SimpleNamespace(commit=AsyncMock(), scalar=AsyncMock(return_value=None),
                              get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name="sqlite")))
    user = SimpleNamespace(id=1)

    with pytest.raises(AppError, match="待核对"):
        await formal.submit(session,user,7,9,request)
    with pytest.raises(AppError, match="买家账号"):
        await formal.submit(session,user,7,9,request)
    result = await formal.submit(session,user,7,9,request)
    assert result["order_id"] == "55" and result["customer_id"] == 8
    assert events[formal.VERIFIED]["so_id"] == "CRM-39581726"
    mocked_upload.assert_awaited_once()
    sent = mocked_upload.await_args.args[1][0]
    assert sent["remark"] == "收件人：验收｜地址：浙江金华义乌仅隔离测试｜电话：13800000000｜配送方式：现付+送货上门"
    assert sent["labels"] == "CRM" and result["crm_label_missing"]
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
@pytest.mark.parametrize("carrier", [None, "ZTO.1", "ZTO", "wms", "DUMMY.5", "DUMMY"])
async def test_formal_quote_http_preview_and_confirm(local, monkeypatch, taxed, carrier):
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
    monkeypatch.setattr(formal.settings, "jst_quote_writer_python", sys.executable)
    monkeypatch.setattr(formal.settings, "jst_quote_write_shop_ids", "123")
    monkeypatch.setattr(formal.settings, "jst_quote_write_shop_names", {"123": "验收线下店铺"})
    monkeypatch.setattr(formal, "gateway", upload := AsyncMock(return_value={"code": 0}))
    monkeypatch.setattr(formal, "read_page", AsyncMock(return_value={"items": [{
        "order_id": "55", "status": "WaitPay", "shop_id": "123", "online_order_no": "CRM-72836195", "shop_buyer_id": "CRM000001", "amount": "32", "freight": "2",
        "items": [{"sku": SKU, "quantity": "3", "price": "10"}],
    }], "has_next": False}))
    body = dict(kind="custom", shop_id="123", receiver_name="模拟收件人", receiver_phone="13800000000",
                province="浙江省", city="金华市", district="义乌市", address="模拟地址", delivery_method="现付+送货上门", confirm_unpaid=True)
    async with client(session) as http:
        data = (await http.get(path)).json()["data"]
        assert data["pay_amount"] == (35 if taxed else 32)
        assert data["shops"] == [{"id": "123", "name": "验收线下店铺"}]
        assert "tax_note" not in data and data["freight"] == 2
        if taxed:
            assert data["tax_in_price"] and data["items"][0]["price"] == 11
            row = formal.read_page.return_value["items"][0]
            row["amount"] = "35"
            row["items"][0]["price"] = "11"
        upload.assert_not_called()
        assert len(data["carriers"]) == 16
        assert data["carriers"]["ZTO.1"] == "中通速递-山东"
        assert data["carriers"]["ZTO"] == "中通速递-金华"
        if taxed:
            body["offline_note"] = "预约送货"
        body["fingerprint"] = data["fingerprint"]
        with pytest.raises(formal.AppError, match="请选择有效的快递公司"):
            await http.post(path, json=dict(body, lc_id="invalid"))
        upload.assert_not_called()
        if carrier:
            body["lc_id"] = carrier
            formal.read_page.return_value["items"][0]["lc_id"] = carrier
        for _ in range(2):
            response = await http.post(path, json=body)
            assert response.json()["data"]["order_id"] == "55"
        upload.assert_awaited_once()
        from app.modules.quote.jst_quote_upload import validate
        from app.core.jsonio import exact_json_dumps
        orders = upload.await_args.args[1]
        assert orders[0].get("lc_id") == carrier
        assert ("lc_id" in orders[0]) == bool(carrier)
        validate(exact_json_dumps(orders), {"123"})
        with pytest.raises(ValueError, match="Invalid carrier"):
            validate(exact_json_dumps([dict(orders[0], lc_id="bad")]), {"123"})
        assert orders[0].get("node") == ("预约送货" if taxed else None)
        assert orders[0]["shop_buyer_id"] == "CRM000001"
        assert orders[0]["pay_amount"] == (35 if taxed else 32)
        assert orders[0]["items"][0]["amount"] == (33 if taxed else 30)
        assert (await http.post(path + "/recheck", json={})).json()["data"]["order_id"] == "55"
        assert (await formal.verified_link(session, "CRM-72836195", "123", 55))["customer_id"] == db.get(Quote, 20).customer_id
        assert await formal.verified_link(session, "CRM-72836195", "124", 55) is None


@pytest.mark.anyio
@pytest.mark.parametrize("delivery", ["现付+送货上门", "现付自提", "到付送货上门", "到付自提"])
async def test_quote_customer_shop_accounts_and_note(local, monkeypatch, delivery):
    from unittest.mock import AsyncMock
    from app.modules.quote import jst_order_submit as formal
    from app.modules.shipment.model import JstShipment, JstBuyerLink, JstSalesLink
    from app.modules.quote.jst_quote_upload import validate
    from app.core.jsonio import exact_json_dumps

    db, session, _ = local
    db.add(JstBuyerLink(shop_id="123", buyer_id="b1", confirmed_by=1, customer_id=1))
    db.add(JstSalesLink(jst_name="业务甲", user_id=1))
    for i, (buyer, shop, name, owner) in enumerate([
        ("b1", "123", "甲", 1), ("b1", "123", "乙", 1), ("b1", "123", "甲", 1),
        ("b1", "999", "丙", 1), ("b1", "123", "CRM-72836195", 1),
        ("b1", "123", "隐藏", 2), ("b2", "123", "未绑定", 1),
    ]):
        db.add(JstShipment(io_id=i+1, shop_id=shop, buyer_id=buyer, customer_id=1,
                           shop_buyer_id=name, sales_owner_id=owner))
    db.commit()
    monkeypatch.setattr(formal.settings, "jst_quote_writer_python", sys.executable)
    monkeypatch.setattr(formal.settings, "jst_quote_write_shop_ids", "123")
    monkeypatch.setattr(formal, "gateway", upload := AsyncMock(return_value={"code": 0}))
    monkeypatch.setattr(formal, "read_page", AsyncMock(return_value={"items": [{
        "order_id": "55", "status": "WaitPay", "shop_id": "123", "online_order_no": "CRM-72836195", "shop_buyer_id": "CRM000001", "amount": "32", "freight": "2",
        "items": [{"sku": SKU, "quantity": "3", "price": "10"}],
    }], "has_next": False}))
    path = "/quotes/20/versions/20/jst-order-submission"
    assert await formal.buyer_accounts(session, ACTOR, 1, ["123"]) == {}
    async with client(session, make_user(1, permissions=("quote:manage", "order:view"))) as http:
        data = (await http.get(path)).json()["data"]
        assert data["sales_names"] == ["业务甲"]
        assert data["buyer_account"] == "CRM000001" and data["linked_shop_ids"] == ["123"]
        body = dict(shop_id="123", receiver_name="隔离", receiver_phone="13800000000",
                    province="浙江省", city="金华市", district="义乌市", address="模拟地址",
                    delivery_method=delivery, confirm_unpaid=True, fingerprint=data["fingerprint"], offline_note="预约送货",
                    buyer_message="下午收货", seller_note="易碎", receiver_zip="322000",
                    landline="057900000000")
        assert (await http.post(path, json=dict(body, logistics_company="测试专线"))).status_code == 422
        for invalid in (None, "", "其他"):
            bad_body = {**body, "delivery_method": invalid}
            if invalid is None:
                del bad_body["delivery_method"]
            response = await http.post(path, json=bad_body)
            assert response.status_code == 422 and "delivery_method" in response.text
        body["lc_id"] = "SF"
        for bad in ("CRM000002", "丙", "隐藏"):
            with pytest.raises(AppError, match="买家账号"):
                await http.post(path, json=dict(body, buyer_account=bad))
        upload.assert_not_called()
        assert (await http.post(path, json=body)).json()["data"]["order_id"] == "55"
        orders = upload.await_args.args[1]
        validate(exact_json_dumps(orders), {"123"})
        assert orders[0]["shop_buyer_id"] == "CRM000001"
        assert db.query(JstBuyerLink).filter_by(buyer_id="b1").one().customer_id == 1
        assert orders[0]["node"] == "预约送货"
        assert orders[0]["receiver_mobile"] == "13800000000"
        assert orders[0]["receiver_phone"] == "057900000000"
        assert orders[0]["receiver_zip"] == "322000"
        assert orders[0]["buyer_message"] == "下午收货"
        assert orders[0]["remark"] == f"收件人：隔离｜地址：浙江省金华市义乌市模拟地址｜电话：13800000000｜配送方式：{delivery}｜备注：易碎"
        assert orders[0]["labels"] == "CRM"
        assert orders[0]["lc_id"] == "SF" and "logistics_company" not in orders[0]
        with pytest.raises(ValueError):
            validate(exact_json_dumps([dict(orders[0], logistics_company="测试专线")]), {"123"})


@pytest.mark.anyio
@pytest.mark.parametrize("quick,monthly", [(True, True), (False, True), (True, False)])
async def test_quote_quick_monthly_staff_replay(local, monkeypatch, quick, monthly):
    from unittest.mock import AsyncMock
    from app.modules.quote import jst_order_submit as formal
    from app.modules.quote.jst_quote_upload import validate
    from app.modules.shipment.model import JstSalesLink
    from app.modules.order.jst_order_read import parse_page
    from app.core.jsonio import exact_json_dumps
    db, session, _ = local
    from app.modules.user.model import User
    db.add(User(id=3, name="报价负责人", username="quote_owner", password_hash="x"))
    db.flush()
    db.add_all([JstSalesLink(jst_name="模拟业务", user_id=3),
                JstSalesLink(jst_name="操作员", user_id=1),
                JstSalesLink(jst_name="停用", user_id=2),
                JstSalesLink(jst_name="未绑定", user_id=None)])
    db.commit()
    for k, v in dict(jst_quote_writer_python=sys.executable, jst_quote_write_shop_ids="123",
                     jst_quote_quick_pay_enabled=False).items():
        monkeypatch.setattr(formal.settings, k, v)
    monkeypatch.setattr(formal, "gateway", upload := AsyncMock(return_value={"code": 0}))
    src = dict(shop_buyer_id="CRM000001", o_id=901, status="WaitConfirm", shop_id=123, so_id="CRM-72836195", pay_amount=32, freight=2, creator_name="模拟业务",
               paid_amount=32 if quick else 0, labels="月结（业务用）" if monthly else None,
               pays=[dict(status="Confirmed", payment="快速支付", amount=32, outer_pay_id="CRM-72836195-PAY",
                          is_order_pay=True)] if quick else [],
               items=[dict(sku_id=SKU, qty=3, price=10, amount=30)])
    async def read(params):
        return parse_page(dict(code=0, page_index=1, has_next=False, orders=[src]), 1)
    monkeypatch.setattr(formal, "read_page", read)
    path = "/quotes/20/versions/20/jst-order-submission"
    async with client(session) as http:
        info = (await http.get(path)).json()["data"]
        assert info["default_staff_name"] == "操作员"
        assert set(info["sales_names"]) == {"模拟业务", "操作员"}
        assert info["staff_display"]["模拟业务"] == "报价负责人"
        body = dict(fingerprint=info["fingerprint"], shop_id="123", receiver_name="隔离",
                    receiver_phone="13800000000", province="浙江省", city="金华市", district="义乌市",
                    address="模拟", staff_name="模拟业务", monthly=monthly,
                    delivery_method="现付+送货上门", confirm_unpaid=not quick, confirm_quick=quick)
        if quick:
            with pytest.raises(AppError, match="尚未启用"):
                await http.post(path, json=body)
            monkeypatch.setattr(formal.settings,"jst_quote_quick_pay_enabled",True)
            for key in ("payer", "payee"):
                assert (await http.post(path, json={**body, key: "禁止覆盖"})).status_code == 422
        with pytest.raises(AppError, match="已绑定"):
            await http.post(path, json=dict(body, staff_name="其他员工"))
        upload.assert_not_called()
        if quick:
            src["pays"] *= 2
            with pytest.raises(AppError, match="快速支付记录"):
                await http.post(path, json=body)
            src["pays"].pop()
        if monthly:
            src["labels"] = "未月结（业务用）"
            with pytest.raises(AppError, match="月结标签"):
                await http.post(path, json=body)
            src["labels"] = "月结（业务用）"
        src["creator_name"] = "错误"
        with pytest.raises(AppError, match="创建人"):
            await http.post(path, json=body)
        src["creator_name"] = "模拟业务"
        for _ in range(2):
            data = (await http.post(path, json=body)).json()["data"]
            assert data["staff_verified"] is False and data["order_id"] == "901"
            assert data["order_name_verified"] and data["staff_name"] == "模拟业务"
            assert not data.get("staff_mismatch")
            assert "模拟付款账号" not in str(data) and "模拟收款账号" not in str(data)
    upload.assert_awaited_once()
    order, = upload.await_args.args[1]
    validate(exact_json_dumps([order]), {"123"})
    assert order["labels"] == ("CRM,月结（业务用）" if monthly else "CRM")
    assert order["creator_name"] == "模拟业务"
    assert ("pay" in order) is quick
    if quick:
        assert order["pay"]["amount"] == order["pay_amount"] == 32
        assert order["pay"]["payment"] == "快速支付"
        assert order["pay"]["buyer_account"] == order["pay"]["seller_account"] == "未知"
        assert order["shop_buyer_id"] == "CRM000001"
        for key in ("buyer_account", "seller_account"):
            with pytest.raises(ValueError, match="Invalid quick payment"):
                validate(exact_json_dumps([dict(order, pay={**order["pay"], key: "禁止覆盖"})]), {"123"})
        with pytest.raises(ValueError):
            validate(exact_json_dumps([dict(order, pay=dict(order["pay"], amount=1))]), {"123"})
    with pytest.raises(ValueError):
        validate(exact_json_dumps([dict(order, labels="已收款（财务用）")]), {"123"})


@pytest.mark.anyio
@pytest.mark.parametrize("price, tax, expected", [("1.00", "0.40", "6.40"), ("0.05", "0.02", "2.22")])
async def test_two_lines_tax_rounding_before_upload(local, price, tax, expected):
    from app.modules.quote.jst_order_submit import prepare
    db, session, _ = local
    version = db.get(QuoteVersion, 20)
    version.invoice_type = "normal"
    version.invoice_tax_rate = Decimal(10)
    version.other_charge_amount = version.invoice_tax_amount = Decimal(tax)
    version.subtotal_amount = Decimal(price) * 4
    version.total_amount = version.subtotal_amount + Decimal(tax) + 2
    db.get(QuoteItem, 20).quoted_price = Decimal(price)
    db.add(QuoteItem(quote_version_id=20, sku_code_snapshot='SECOND', sku_id=db.get(QuoteItem, 20).sku_id,
                     quantity=1, quoted_price=Decimal(price)))
    db.commit()
    _, data = await prepare(session, ACTOR, 20, 20)
    assert data['pay_amount'] == Decimal(expected)
    assert data['freight'] == 2
    assert sum(i['amount'] for i in data['items']) == Decimal(expected) - 2


@pytest.mark.anyio
async def test_inclusive_unit_never_adds_tax_twice(local):
    from app.modules.quote.jst_order_submit import prepare
    db, session, _ = local
    v = db.get(QuoteVersion, 20)
    v.invoice_type = "normal"
    v.invoice_tax_rate = Decimal(10)
    v.price_includes_tax = True
    v.invoice_tax_amount = Decimal("2.73")
    db.commit()
    _, data = await prepare(session, ACTOR, 20, 20)
    assert data['items'][0]['price'] == 10 and data['tax_in_price']
    assert data['pay_amount'] == 32 and data['freight'] == 2


@pytest.mark.anyio
async def test_staff_defaults_only_to_unambiguous_quote_owner(local):
    from app.modules.quote.jst_order_submit import preview
    from app.modules.shipment.model import JstSalesLink
    from app.modules.user.model import User
    db, session, _ = local
    db.add(User(id=3, name="负责人", username="owner", password_hash="x"))
    db.flush()
    db.get(Quote, 20).owner_id = 3
    db.add(JstSalesLink(jst_name="下单人", user_id=1))
    db.commit()
    before = await preview(session, ACTOR, 20, 20)
    assert before["default_staff_name"] is None
    db.add(JstSalesLink(jst_name="负责人甲", user_id=3))
    db.commit()
    single = await preview(session, ACTOR, 20, 20)
    assert single["default_staff_name"] == "负责人甲"
    assert before["fingerprint"] != single["fingerprint"]
    db.add(JstSalesLink(jst_name="负责人旧称", user_id=3))
    db.commit()
    after_alias = await preview(session, ACTOR, 20, 20)
    assert after_alias["default_staff_name"] == "负责人甲"
    assert "负责人旧称" not in after_alias["sales_names"]
    assert after_alias["fingerprint"] == single["fingerprint"]
    db.add(JstSalesLink(jst_name="负责人乙", user_id=3))
    db.commit()
    assert (await preview(session, ACTOR, 20, 20))["default_staff_name"] is None


@pytest.mark.anyio
@pytest.mark.parametrize("amount,method", [("4.50", "银行转账"), ("32", "微信"), ("32.00", "支付宝")])
async def test_manual_payment_roundtrip(local, monkeypatch, amount, method):
    from unittest.mock import AsyncMock
    from app.modules.quote import jst_order_submit as formal
    from app.modules.order.jst_order_read import parse_page
    from app.modules.quote.jst_quote_upload import validate
    from app.core.jsonio import exact_json_dumps
    db, session, _ = local
    for k, val in dict(jst_quote_writer_python=sys.executable, jst_quote_write_shop_ids="123",
                       jst_quote_manual_pay_enabled=True).items():
        monkeypatch.setattr(formal.settings, k, val)
    monkeypatch.setattr(formal, "gateway", upload := AsyncMock(return_value={"code": 0}))
    changes = {}
    async def read(params):
        order, = upload.await_args.args[1]
        entry = dict(order['pay'], status='Confirmed', is_order_pay=True)
        entry.update(changes)
        return parse_page(dict(code=0, page_index=1, has_next=False, orders=[
            dict(order, o_id=912, status="WaitConfirm", paid_amount=amount, pays=[entry])]), 1)
    monkeypatch.setattr(formal, "read_page", read)
    path = "/quotes/20/versions/20/jst-order-submission"
    pay = dict(payment=method, amount=amount, outer_pay_id='PAY-TEST-123', buyer_account='test-payer',
               seller_account='test-payee', pay_date='2020-01-02 10:00:00')
    async with client(session) as http:
        info = (await http.get(path)).json()["data"]
        assert method in info["manual_methods"]
        body = dict(shop_id="123", receiver_name="隔离", receiver_phone="13800000000",
                    province="浙江省", city="金华市", district="义乌市", address="模拟地址",
                    delivery_method="现付+送货上门", confirm_unpaid=False, confirm_manual=True, fingerprint=info["fingerprint"], manual_payment=pay)
        for invalid in [dict(amount='33'),dict(payment='快速支付'),dict(pay_date='2099-01-01 10:00:00')]:
            with pytest.raises(AppError):
                await http.post(path, json=dict(body, manual_payment=dict(pay, **invalid)))
        with pytest.raises(AppError):
            await http.post(path, json=dict(body, confirm_quick=True))
        upload.assert_not_called()
        for key in pay:
            changes[key] = '1' if key == 'amount' else 'different'
            with pytest.raises(AppError, match='支付信息'):
                await http.post(path, json=body)
            changes.clear()
        for _ in range(2):
            receipt = (await http.post(path, json=body)).json()['data']
            assert receipt['order_id'] == '912' and Decimal(receipt['manual_amount']) == Decimal(amount)
            assert all(pay[k] not in str(receipt) for k in ['buyer_account','seller_account','outer_pay_id'])
        upload.assert_awaited_once()
        orders = upload.await_args.args[1]
        validate(exact_json_dumps(orders), {'123'})
        assert orders[0]['pay'] == dict(pay, amount=Decimal(amount))
        assert orders[0]['pay_amount'] == 32


def test_staff_label_avoids_duplicate_salesperson():
    from app.modules.quote.jst_order_submit import _staff_label
    for name in ("张晟源（阿福）", "张晟源 (阿福)", "张晟源"):
        assert _staff_label(name, "张晟源") == name
    assert _staff_label("账号A", "张晟源") == "张晟源"


@pytest.mark.anyio
async def test_disabled_sku_blocks_new_jst_order_but_keeps_quote(local):
    from app.modules.product.model import Sku
    from app.modules.quote import jst_order_submit as formal
    db, session, _ = local
    line = db.get(QuoteItem, 20)
    db.get(Sku, line.sku_id).status = 'disabled'
    db.commit()
    with pytest.raises(AppError, match='停用'):
        await formal.preview(session, ACTOR, 20, 20)
    assert db.get(QuoteItem, 20).sku_code_snapshot == SKU


@pytest.mark.anyio
async def test_distribution_pricing_blocks_order_even_after_acceptance(local, monkeypatch):
    from unittest.mock import AsyncMock
    from app.modules.quote import jst_order_submit as formal

    db, session, calls = local
    version = db.get(QuoteVersion, 20)
    version.distribution_pricing = True
    version.delivery_terms = formal.service.DISTRIBUTION_TERMS
    db.delete(db.query(QuoteCharge).filter_by(quote_version_id=20).one())
    version.charge_amount = version.logistics_amount = 0
    version.total_amount = version.subtotal_amount
    db.commit()
    monkeypatch.setattr(formal, "gateway", upload := AsyncMock())
    path = "/quotes/20/versions/20/jst-order-submission"
    async with client(session) as http:
        detail = (await http.get("/quote-versions/20")).json()["data"]
        assert detail["quote"]["distribution_pricing"] is True
        assert detail["quote"]["sandbox_order_enabled"] is False
        rows = (await http.get("/quotes?scope=active")).json()["data"]["items"]
        row = next(item for item in rows if item["id"] == 20)
        assert row["distribution_pricing"] and not row.get("sandbox_order_enabled")
        for url in (path, PATH):
            with pytest.raises(AppError, match="仅用于核价"):
                await http.get(url)
        with pytest.raises(AppError, match="仅用于核价"):
            await http.post(PATH, json=dict(fingerprint="a"*64, confirm=True))
        for kind in ("custom", "offline_bulk"):
            with pytest.raises(AppError, match="仅用于核价"):
                await http.post(path, json=dict(
                    kind=kind, shop_id="123", receiver_name="模拟收件人", receiver_phone="13800000000",
                    province="浙江省", city="金华市", district="义乌市", address="模拟地址",
                    delivery_method="现付+送货上门", confirm_unpaid=True, fingerprint="a"*64))
    upload.assert_not_called()
    assert not calls
    assert db.get(Quote, 20).status == "accepted"


@pytest.mark.anyio
async def test_cleared_code_blocks_existing_quote_and_custom_binding(local):
    from app.modules.product.model import Sku
    from app.modules.quote import jst_order_submit as formal
    db, session, calls = local
    line = db.get(QuoteItem, 20)
    sku = db.get(Sku, line.sku_id)
    sku.manual_fields = {'crm_code': None}
    db.commit()
    for operation in (formal.preview, sb.preview):
        with pytest.raises(AppError, match='编码未维护'):
            await operation(session, ACTOR, 20, 20)
    with pytest.raises(AppError, match='编码未维护'):
        await formal.validate_fulfillment(session, sku.id, sku.sku_code)
    assert not calls and line.sku_code_snapshot == SKU
