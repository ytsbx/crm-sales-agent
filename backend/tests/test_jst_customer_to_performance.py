"""CRM 不建销售单。以同一笔聚水潭拆单贯穿归属、报价、付款、售后与业绩。"""
from datetime import timedelta
from decimal import Decimal

import pytest

from app.modules.analytics.service import monthly_jst_orders
from app.modules.order.jst_after_sales import import_after_sales
from app.modules.order.jst_order_store import JstOrder, import_shipped_orders
from app.modules.order.jst_quotes import linked_orders, match_pending
from app.modules.order.model import SalesOrder
from app.modules.payment.jst_receivables import list_order_receivables
from app.modules.shipment.model import JstShipment
from app.modules.shipment.service import claim_shipment, daily_board, upsert_shipment
from test_jst_quotes import NOW, PAYLOAD, USER, setup_case
from test_shipment_board import DAY8, DAY9
from test_shipment_ledger import ledger, row


@pytest.mark.anyio
async def test_claim_quote_payment_and_next_month_refund(ledger):
    db, session = await setup_case(ledger, bound=False)
    root = db.get(JstOrder, 700)
    a, b = db.query(JstShipment).order_by(JstShipment.io_id).all()

    async def bill():
        listing = await list_order_receivables(session, USER, order_no='700', page=1, page_size=20)
        assert listing["total"] == 1
        result, = listing["items"]
        assert result["confirmed_batches"] == 2
        assert result["amount"] == "210.00"
        return result

    await match_pending(session)
    assert a.customer_id is None and b.customer_id is None and root.quote_version_id is None
    assert (await bill())["outstanding_amount"] == "110.00"
    await claim_shipment(session, shipment_id=a.id, customer_id=31, sales_owner_id=None,
                         operator_id=USER.id, backfill_ids=[b.id], now=NOW)
    db.commit()
    db.expire_all()
    assert a.customer_id == b.customer_id == 31
    await match_pending(session)
    assert await linked_orders(session, 12, USER) == ["700"]
    assert await linked_orders(session, 11, USER) == []
    assert (await bill())["outstanding_amount"] == "110.00"

    paid = dict(PAYLOAD, order_id="700", shop_id="1001", ordered_at=NOW.isoformat(), paid_amount="210")
    for _ in range(2):
        await import_shipped_orders(session, [paid], captured_at=NOW+timedelta(minutes=5),
                                    offline_shop_ids={"1001"})
        for i in (1, 2):
            await upsert_shipment(session, row(i, o_id=700+i, buyer_id="qa-buyer",
                                               pay_amount="105", freight="5"), now=NOW)
        await match_pending(session)
        db.commit()
        assert (await bill())["outstanding_amount"] == "0.00"
        assert await linked_orders(session, 12, USER) == ["700"]
    refund = dict(case_id="501", order_id="701", status="Confirmed", type="仅退款", refund_amount="10")
    for _ in range(2):
        await import_after_sales(session, [refund], captured_at=NOW+timedelta(days=35))
        db.commit()
        current = await bill()
        assert current["confirmed_refund"] == "10.00" and current["received_amount"] == "210.00"
        board = await daily_board(session, start=DAY8, end=DAY9)
        month = await monthly_jst_orders(session, DAY8, DAY9, None, include_paid=True)
        assert Decimal(board["total_goods_amount"]) == Decimal(str(month["amount"])) == 200
        assert month["paid"] == 210
        assert db.query(JstShipment).count() == 2
        assert db.query(SalesOrder).count() == 0


@pytest.mark.anyio
async def test_tax_receipt_is_separate_from_split_payment(ledger, monkeypatch):
    from unittest.mock import AsyncMock
    from app.modules.quote import jst_order_submit

    db, session = await setup_case(ledger, bound=True)
    receipt = dict(tax_note="CRM报价 Q1", tax_amount="20.00", gross_total="230.00",
                   version_id=12, customer_id=31, freight="10")
    monkeypatch.setattr(jst_order_submit, "verified_link", AsyncMock(return_value=receipt))
    source = dict(PAYLOAD, order_id="700", shop_id="1001", ordered_at=NOW.isoformat(),
                  online_order_no="CRM-Q1-V12", crm_tax_note=receipt["tax_note"])
    for minute, paid, due in [(5, "100", "110.00"), (6, "210", "0.00"), (7, "210", "0.00")]:
        await import_shipped_orders(session, [dict(source, paid_amount=paid)],
                                    captured_at=NOW + timedelta(minutes=minute), offline_shop_ids={"1001"})
        db.commit()
        result = await list_order_receivables(session, USER, order_no="700", page=1, page_size=20)
        item, = result["items"]
        assert item["quote_tax"] == dict(tax_amount="20.00", gross_total="230.00", note_matches=True)
        assert item["amount"] == "210.00" and item["outstanding_amount"] == due
