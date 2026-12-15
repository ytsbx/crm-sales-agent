from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.modules.customer.model import Customer
from app.modules.order.jst_order_store import JstOrder
from app.modules.order.model import SalesOrder
from app.modules.payment import jst_legacy_sandbox as legacy
from app.modules.payment.jst_receivables import list_order_receivables
from app.modules.payment.model import PaymentRecord, ReceivablePlan
from app.modules.shipment.model import JstShipment
from test_shipment_ledger import ledger

MOMENT = datetime(2026, 12, 14, tzinfo=UTC)
ENTRY = {"pay_id": 10, "is_order_pay": True, "status": "Confirmed", "amount": "100"}
PARTIAL = {"pay_amount": "236", "paid_amount": "100", "pays": [ENTRY]}


def test_sandbox_payment_requires_deduplicated_confirmed_order_details():
    expected = Decimal("236")
    assert legacy.confirmed_paid({**PARTIAL, "pays": [ENTRY, ENTRY]}, expected) == Decimal("100")
    assert legacy.confirmed_paid({**PARTIAL, "paid_amount": "0", "pays": []}, expected) == Decimal("0")
    for invalid in (
        {**PARTIAL, "pays": [{**ENTRY, "status": "Pending"}]},
        {**PARTIAL, "pays": [ENTRY, {**ENTRY, "amount": "50"}]},
        {**PARTIAL, "currency": "USD"},
        {**PARTIAL, "pay_amount": "235.99"},
        {**PARTIAL, "is_split": True},
        {**PARTIAL, "status": "Cancelled"},
        {**PARTIAL, "paid_amount": "NaN"},
    ):
        with pytest.raises(legacy.SandboxPaymentUnavailable):
            legacy.confirmed_paid(invalid, expected)


@pytest.mark.anyio
async def test_only_sandbox_row_uses_legacy_paid_and_crm_receipts_do_not_double_count(ledger, monkeypatch):
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(), checkfirst=True)
    monkeypatch.setattr(legacy.settings, "jst_legacy_sandbox_order_id", 700)
    monkeypatch.setattr(legacy.settings, "jst_legacy_sandbox_shop_id", 70)
    calls = []

    def fake_order(order_id, shop_id, online_order_no):
        calls.append((order_id, shop_id, online_order_no))
        return PARTIAL

    monkeypatch.setattr(legacy, "_load_order", fake_order)
    snapshot = {"shop_id": "70", "amount": "236", "legacy_sandbox_so_id": "CRMTEST700"}
    db.add(Customer(id=31, name="隔离客户"))
    for root in (700, 701):
        db.add(JstOrder(order_id=root, ordered_at=MOMENT, synced_at=MOMENT, payload=snapshot.copy()))
        db.add(JstShipment(io_id=root, o_id=root, customer_id=31, shop_id="70", io_date=MOMENT,
                           status="Confirmed", amount_status="verified", pay_amount=Decimal("236")))
    db.commit()

    async def read(order_id, scope="all"):
        return (await list_order_receivables(session, SimpleNamespace(id=99, data_scope=scope),
                                             order_no=order_id, page=1, page_size=20))["items"]

    assert not await read("700", "self")
    assert (await read("701"))[0]["outstanding_amount"] is None
    assert not calls
    for _ in range(2):
        result, = await read("700")
        assert (result["received_amount"], result["outstanding_amount"], result["received_source"]) == (
            "100.00", "136.00", "jst_legacy_sandbox",
        )
    assert calls == [(700, 70, "CRMTEST700")] * 2
    assert db.query(PaymentRecord).count() == 0

    order = SalesOrder(order_no="QA-700", jst_o_id="700", customer_id=31, total_amount=236)
    db.add(order)
    db.flush()
    receipt = PaymentRecord(order_id=order.id, received_amount=100, status="confirmed",
                            received_date=date(2026, 12, 14), created_at=MOMENT)
    db.add(receipt)
    db.flush()
    result, = await read("700")
    assert (result["received_amount"], result["outstanding_amount"], result["received_source"]) == (
        "100.00", "136.00", "jst_legacy_sandbox",
    )
    receipt.received_amount = Decimal(90)
    db.flush()
    result, = await read("700")
    assert result["received_amount"] == "100.00" and result["crm_confirmed_amount"] == "90.00" and result["outstanding_amount"] is None
    assert "聚水潭实付与 CRM 确认回款不一致" in result["issues"]

    db.delete(receipt)
    db.flush()

    def unavailable(*args):
        raise legacy.SandboxPaymentUnavailable

    monkeypatch.setattr(legacy, "_load_order", unavailable)
    result, = await read("700")
    assert result["received_amount"] is None and result["outstanding_amount"] is None
    assert "聚水潭沙箱实付待核" in result["issues"]
