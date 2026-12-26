"""隔离验证普通报价直接下单，聚水潭读写均用本地替身。"""
from datetime import UTC, date, datetime
import sys

import pytest
from sqlalchemy import select

from app.core.audit import AuditLog
from app.core.errors import AppError
from app.core.jsonio import exact_json_dumps
from app.modules.order.jst_order_read import parse_page
from app.modules.product.model import Sku
from app.modules.quote import jst_order_submit as jst, lifecycle
from app.modules.quote.jst_quote_upload import validate
from app.modules.quote.model import Quote, QuoteCharge, QuoteItem, QuoteSendLog, QuoteVersion
from app.modules.quote.schema import SendRequest
from tests.conftest import make_user
from tests.test_quote_sandbox_order import ACTOR, accounts, client, local, source_case  # noqa: F401

PATH = "/quotes/20/versions/20/jst-order-submission"


@pytest.fixture
def direct(local, monkeypatch):
    db, session, _ = local
    quote, version = db.get(Quote, 20), db.get(QuoteVersion, 20)
    quote.status = "approved"
    version.approved_at = datetime.now(UTC)
    version.sent_at = version.accepted_at = None
    item = db.get(QuoteItem, 20)
    item.cost_present_snapshot = item.cost_complete_snapshot = True
    db.commit()
    monkeypatch.setattr(jst.settings, "jst_quote_writer_python", sys.executable)
    monkeypatch.setattr(jst.settings, "jst_quote_write_shop_ids", "123")
    uploaded = []

    async def upload(action, orders):
        assert action == jst.UPLOAD
        validate(exact_json_dumps(orders), {"123"})
        uploaded.extend(orders)

    async def read(params):
        order, = uploaded
        assert params["so_ids"] == [order["so_id"]]
        row = dict(order, o_id=12345, status="WaitConfirm", currency="CNY")
        return parse_page(dict(code=0, page_index=1, has_next=False, orders=[row]), 1)

    monkeypatch.setattr(jst, "gateway", upload)
    monkeypatch.setattr(jst, "read_page", read)
    return db, session, uploaded


def body(preview):
    return dict(shop_id="123", receiver_name="模拟", receiver_phone="13800000000",
                province="浙江省", city="金华市", district="义乌市", address="隔离测试",
                delivery_method="现付+送货上门", confirm_unpaid=True, fingerprint=preview["fingerprint"])


@pytest.mark.anyio
@pytest.mark.parametrize("sent", [False, True])
@pytest.mark.parametrize("company_fee", [None, 0, 15])
async def test_direct_order_and_retry_after_expiry(direct, sent, company_fee):
    db, session, uploaded = direct
    quote, version = db.get(Quote, 20), db.get(QuoteVersion, 20)
    if sent:
        quote.status, version.sent_at = "sent", datetime.now(UTC)
    if company_fee is not None:
        charge = db.scalar(select(QuoteCharge))
        charge.freight_payer, charge.amount, charge.company_freight = "company", 0, company_fee
        version.total_amount = version.subtotal_amount
        version.logistics_amount = version.charge_amount = 0
    db.commit()
    before = (quote.status, version.sent_at)
    async with client(session) as http:
        preview = (await http.get(PATH)).json()["data"]
        assert not uploaded and not preview["record"]
        assert preview["freight"] == (2 if company_fee is None else 0)
        assert preview["pay_amount"] == 30 + preview["freight"]
        assert (await http.post(PATH, json=body(preview))).json()["data"]["order_id"] == "12345"
        quote.valid_until = date(2000, 1, 1)
        db.commit()
        assert (await http.post(PATH, json=body(preview))).json()["data"]["order_id"] == "12345"
    assert len(uploaded) == 1 and uploaded[0]["pay_amount"] == preview["pay_amount"]
    assert (quote.status, version.sent_at) == before and version.accepted_at is None
    assert db.scalar(select(QuoteSendLog)) is None
    assert db.scalar(select(AuditLog).where(AuditLog.action.in_(("send", "accept")))) is None
    assert db.scalar(select(QuoteCharge)).company_freight == company_fee
    assert "company_freight" not in uploaded[0] and "freight_info" not in uploaded[0]


@pytest.mark.anyio
@pytest.mark.parametrize("cancelled", [False, True])
@pytest.mark.parametrize("missing", ["absent", "company_amount", "legacy_zero", "inconsistent_company_charge"])
async def test_order_requires_freight_before_preview_and_write(direct, cancelled, missing):
    db, session, uploaded = direct
    version = db.get(QuoteVersion, 20)
    async with client(session) as http:
        request = body((await http.get(PATH)).json()["data"])
        if cancelled:
            db.add(AuditLog(business_type="quote", business_id=20, action=jst.CANCELLED,
                            after_data=dict(version_id=20, so_id="CRM-72836195", order_id="12345")))
        charge = db.scalar(select(QuoteCharge))
        if missing == "absent":
            db.delete(charge)
        else:
            charge.freight_payer = None if missing == "legacy_zero" else "company"
            if missing != "inconsistent_company_charge":
                charge.amount = 0
        version.total_amount = version.subtotal_amount
        version.logistics_amount = version.charge_amount = 0
        db.commit()
        with pytest.raises(AppError, match="运费") as err:
            await http.get(PATH)
        assert err.value.http_status == 422
        with pytest.raises(AppError, match="运费"):
            await http.post(PATH, json=request)
    assert not uploaded and not db.scalar(select(AuditLog).where(AuditLog.action == jst.RESERVED))


@pytest.mark.anyio
async def test_approved_quote_fill_freight_then_order(direct):
    db, session, uploaded = direct
    version = db.get(QuoteVersion, 20)
    db.delete(db.scalar(select(QuoteCharge)))
    version.total_amount = version.subtotal_amount
    version.logistics_amount = version.charge_amount = 0
    db.commit()
    async with client(session) as http:
        async def check_freight_hint(expected):
            detail = (await http.get("/quote-versions/20")).json()["data"]
            rows = (await http.get("/quotes?scope=active")).json()["data"]["items"]
            row = next(r for r in rows if r["id"] == 20)
            assert detail["order_freight_reason"] == row["order_freight_reason"] == expected
            assert detail["freight_unconfirmed_reason"] is None

        await check_freight_hint("下单前请选择运费承担方并填写运费")
        with pytest.raises(AppError, match="运费"):
            await http.get(PATH)
        response = await http.post("/quote-versions/20/charges", json={
            "charge_type": "logistics", "amount": 5, "freight_payer": "customer",
        })
        assert response.is_success and version.approval_status == "approved"
        await check_freight_hint(None)
        preview = (await http.get(PATH)).json()["data"]
        assert (await http.post(PATH, json=body(preview))).json()["data"]["order_id"] == "12345"
    assert len(uploaded) == 1 and uploaded[0]["freight"] == 5 and uploaded[0]["pay_amount"] == 35


@pytest.mark.anyio
@pytest.mark.parametrize("action", [jst.RESERVED, jst.REVIEW, jst.VERIFIED])
async def test_existing_receipt_without_freight_remains_readable(direct, action):
    db, session, uploaded = direct
    db.delete(db.scalar(select(QuoteCharge)))
    version = db.get(QuoteVersion, 20)
    version.total_amount = version.subtotal_amount
    version.logistics_amount = version.charge_amount = 0
    receipt = dict(version_id=20, so_id="CRM-72836195", freight="0", pay_amount="30")
    if action == jst.VERIFIED:
        receipt["order_id"] = "12345"
    db.add(AuditLog(business_type="quote", business_id=20, action=action, after_data=receipt))
    db.commit()
    async with client(session) as http:
        preview = (await http.get(PATH)).json()["data"]
        assert preview["record"] == receipt
    assert not uploaded


@pytest.mark.anyio
async def test_direct_order_timeout_rechecks_original_after_expiry(direct, monkeypatch):
    db, session, uploaded = direct
    read = jst.read_page

    async def timeout(params):
        raise TimeoutError

    async with client(session) as http:
        request = body((await http.get(PATH)).json()["data"])
        monkeypatch.setattr(jst, "read_page", timeout)
        with pytest.raises(AppError, match="回查原单号"):
            await http.post(PATH, json=request)
        assert (await jst.latest_submission(session, 20))[0] == jst.RESERVED
        db.get(Quote, 20).valid_until = date(2000, 1, 1)
        db.commit()
        monkeypatch.setattr(jst, "read_page", read)
        result = (await http.post(PATH + "/recheck", json={})).json()["data"]
        assert result["order_id"] == "12345" and len(uploaded) == 1
        assert db.get(QuoteVersion, 20).accepted_at is None


@pytest.mark.anyio
async def test_cancelled_direct_order_requires_current_validity(direct):
    db, session, uploaded = direct
    db.add(AuditLog(business_type="quote", business_id=20, action=jst.CANCELLED,
                    after_data=dict(version_id=20, so_id="CRM-72836195", order_id="12345")))
    db.get(Quote, 20).valid_until = date(2000, 1, 1)
    db.commit()
    with pytest.raises(AppError, match="已过有效期"):
        await jst.preview(session, ACTOR, 20, 20)
    assert not uploaded


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", [
    "draft", "pending", "rejected", "declined", "archived", "expired", "old_version",
    "distribution", "foreign", "cost", "master", "freight", "amount", "stale", "shop",
])
async def test_direct_order_revalidates_before_submission(direct, invalid):
    db, session, uploaded = direct
    quote, version = db.get(Quote, 20), db.get(QuoteVersion, 20)
    async with client(session) as http:
        request = body((await http.get(PATH)).json()["data"])
        if invalid == "draft":
            quote.status = "draft"
        elif invalid in ("pending", "rejected"):
            version.approval_status = invalid
        elif invalid == "declined":
            version.declined_at = datetime.now(UTC)
        elif invalid == "archived":
            quote.archived = True
        elif invalid == "expired":
            quote.valid_until = date(2000, 1, 1)
        elif invalid == "old_version":
            quote.current_version_id = None
        elif invalid == "distribution":
            version.distribution_pricing = True
        elif invalid == "foreign":
            version.currency = "USD"
        elif invalid == "cost":
            db.get(QuoteItem, 20).cost_complete_snapshot = False
        elif invalid == "master":
            db.get(QuoteItem, 20).sku_name_snapshot = ""
        elif invalid == "freight":
            db.scalar(select(QuoteCharge)).logistics_confirmed_at = None
        elif invalid == "amount":
            version.total_amount = 33
        elif invalid == "stale":
            request["fingerprint"] = "0" * 64
        elif invalid == "shop":
            request["shop_id"] = "456"
        db.commit()
        with pytest.raises(AppError):
            await http.post(PATH, json=request)
    assert not uploaded and await jst.latest_submission(session, 20) == (None, None)


@pytest.mark.anyio
async def test_direct_order_enforces_manage_permission(direct):
    _, session, uploaded = direct
    async with client(session, make_user(1, permissions=("quote:view",))) as http:
        with pytest.raises(AppError):
            await http.get(PATH)
    assert not uploaded


@pytest.mark.anyio
async def test_direct_custom_fulfillment(direct, monkeypatch):
    db, session, uploaded = direct
    monkeypatch.setattr("app.modules.oa.client.configured", lambda: False)
    item, sku = db.get(QuoteItem, 20), db.get(Sku, 1)
    item.sku_id, item.inquiry_id, item.sku_code_snapshot = None, 333, "XQ-333"
    sku.jst_enabled, sku.jst_id = 1, "01"
    db.commit()
    choice = jst.FulfillmentSelection(sku_id=1, sku_code="QA-1", previous_sku_id=None)
    await jst.bind_fulfillment(session, ACTOR, 20, 20, 20, choice)
    actual = await jst.preview(session, ACTOR, 20, 20)
    assert actual["items"][0]["sku_id"] == "QA-1" and item.sku_code_snapshot == "XQ-333"
    assert not uploaded


@pytest.mark.anyio
@pytest.mark.parametrize("action", [jst.RESERVED, jst.VERIFIED])
async def test_order_locks_later_customer_actions(direct, action):
    db, session, _ = direct
    quote, version = db.get(Quote, 20), db.get(QuoteVersion, 20)
    db.add(AuditLog(business_type="quote", business_id=20, action=action,
                    after_data=dict(version_id=20, so_id="CRM-72836195", order_id="12345")))
    db.commit()
    args = dict(quote=quote, version=version, operator_id=1)
    with pytest.raises(AppError):
        await lifecycle.mark_version_sent(session, **args, payload=SendRequest(receiver="测试"))
    assert version.sent_at is None
    quote.status, version.sent_at = "sent", datetime.now(UTC)
    db.commit()
    with pytest.raises(AppError):
        await lifecycle.accept_version(session, **args)
    with pytest.raises(AppError):
        await lifecycle.decline_version(session, **args, reason="测试")
    assert version.accepted_at is None and version.declined_at is None


@pytest.mark.anyio
@pytest.mark.parametrize("action", [jst.RESERVED, jst.REVIEW, jst.VERIFIED])
async def test_no_freight_change_during_order_or_recheck(direct, action):
    db, session, uploaded = direct
    charge = db.scalar(select(QuoteCharge))
    db.add(AuditLog(business_type="quote", business_id=20, action=action,
                    after_data=dict(version_id=20, so_id="CRM-72836195", order_id="12345")))
    db.commit()
    async with client(session) as http:
        with pytest.raises(AppError, match="已提交聚水潭"):
            await http.patch(f"/quote-charges/{charge.id}", json={"amount": 8, "freight_payer": "customer"})
        with pytest.raises(AppError, match="已提交聚水潭"):
            await http.delete(f"/quote-charges/{charge.id}")
        with pytest.raises(AppError, match="已提交聚水潭"):
            await http.post("/quote-versions/20/charges",
                            json={"charge_type": "logistics", "amount": 12, "freight_payer": "customer"})
    assert charge.amount == 2 and not uploaded
