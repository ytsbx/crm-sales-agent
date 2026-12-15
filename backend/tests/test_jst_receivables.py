from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.modules.customer.model import Customer
from app.modules.order.jst_order_store import JstOrder, import_shipped_orders
from app.modules.order.model import SalesOrder
from app.modules.payment.jst_receivables import list_order_receivables, summarize_batches
from app.modules.payment.model import PaymentRecord, ReceivablePlan
from app.modules.shipment.model import JstBuyerLink
from app.modules.shipment.service import upsert_shipment
from test_shipment_ledger import ledger, row

MOMENT = datetime(2026, 12, 14, tzinfo=UTC)


@pytest.mark.anyio
async def test_confirmed_batches_update_one_receivable_and_keep_existing_confirmed_payments(ledger):
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(), checkfirst=True)
    db.add(Customer(id=31, name="隔离客户"))
    db.add(JstBuyerLink(buyer_id="qa-buyer", shop_id="1001", customer_id=31))
    db.add_all([
        JstOrder(order_id=700, ordered_at=MOMENT, synced_at=MOMENT,
                 payload={"amount": "236", "freight": "20", "paid_amount": "100"}),
        JstOrder(order_id=701, ordered_at=MOMENT, synced_at=MOMENT,
                 payload={"original_order_id": 700, "paid_amount": "40"}),
        JstOrder(order_id=702, ordered_at=MOMENT, synced_at=MOMENT,
                 payload={"original_order_id": 700, "paid_amount": "60"}),
    ])
    db.commit()

    def source(io_id, o_id, **changes):
        return row(io_id, o_id=o_id, buyer_id="qa-buyer", freight="10", pay_amount="118",
                   items=[{"ioi_id": io_id * 10, "sale_price": "54", "qty": "2", "sale_amount": "108"}],
                   **changes)

    async def listing(scope="all"):
        return await list_order_receivables(session, SimpleNamespace(id=99, data_scope=scope),
                                           order_no="700", page=1, page_size=20)

    first, second = source(101, 701), source(102, 702)
    await upsert_shipment(session, {**first, "status": "WaitConfirm"}, now=MOMENT)
    assert (await listing())["total"] == 0
    await upsert_shipment(session, first, now=MOMENT)
    item, = (await listing())["items"]
    assert (item["amount"], item["confirmed_batches"], item["outstanding_amount"]) == ("236.00", 1, "136.00")
    assert (item["received_amount"], item["received_source"]) == ("100.00", "jst_legacy_readonly")

    await upsert_shipment(session, second, now=MOMENT)
    _, replay = await upsert_shipment(session, second, now=MOMENT)
    assert replay == "duplicate"
    results = await listing()
    item, = results["items"]
    assert results["total"] == 1
    assert (item["amount"], item["confirmed_batches"]) == ("236.00", 2)
    assert item["outstanding_amount"] == "136.00"
    assert {batch["outbound_no"] for batch in item["batches"]} == {"101", "102"}
    assert (await listing("self"))["total"] == 0
    from app.modules.payment.jst_receivables import outstanding_summary
    restricted = await outstanding_summary(session, SimpleNamespace(id=99, data_scope="self"))
    assert restricted == {"amount": 0, "unverified": 0}
    all_orders = await outstanding_summary(session, SimpleNamespace(id=99, data_scope="all"))
    assert str(all_orders["amount"]) == "136.00"

    order = SalesOrder(order_no="QA-legacy", jst_o_id="701", customer_id=31, total_amount=236,
                       quote_version_id=123, logistics_amount=20)
    db.add(order)
    db.flush()
    db.add(ReceivablePlan(order_id=order.id, plan_name="原应收", due_date=date(2026, 12, 14), amount=236,
                          created_at=MOMENT))
    receipt = PaymentRecord(order_id=order.id, received_amount=100, status="confirmed",
                            received_date=date(2026, 12, 14), created_at=MOMENT)
    db.add(receipt)
    for amount, status in [(50, "pending"), (15, "voided")]:
        db.add(PaymentRecord(order_id=order.id, received_amount=amount, status=status,
                             received_date=date(2026, 12, 14), created_at=MOMENT))
    db.flush()
    item, = (await listing())["items"]
    assert (item["legacy_plan_amount"], item["received_amount"], item["outstanding_amount"]) == (
        "236.00", "100.00", "136.00",
    )
    assert db.query(ReceivablePlan).count() == 1
    assert (item["quoted_freight"], item["order_freight"], item["freight_note"]) == ("20.00", "20.00", None)
    root = db.get(JstOrder, 700)
    root.payload = {**root.payload, "freight": "25"}
    db.flush()
    item, = (await listing())["items"]
    assert item["freight_note"] == "报价与原单运费不一致"
    assert item["outstanding_amount"] == "136.00"
    root.payload = {**root.payload, "freight": None}
    db.flush()
    item, = (await listing())["items"]
    assert item["order_freight"] is None and item["quoted_freight"] == "20.00"
    assert item["freight_note"] == "聚水潭原单缺运费"
    root.payload = {**root.payload, "freight": "20"}
    db.flush()

    await upsert_shipment(session, {**second, "pay_amount": "110",
                                   "items": [{"ioi_id": 1020, "sale_price": "50", "qty": "2", "sale_amount": "100"}]},
                          now=MOMENT)
    item, = (await listing())["items"]
    assert (item["amount"], item["outstanding_amount"]) == ("236.00", "136.00")
    await upsert_shipment(session, {**second, "status": "Cancelled"}, now=MOMENT)
    item, = (await listing())["items"]
    assert (item["amount"], item["outstanding_amount"]) == ("236.00", "136.00")

    db.get(JstOrder, 701).payload = {"is_split": True}
    db.flush()
    unresolved = await list_order_receivables(
        session, SimpleNamespace(id=99, data_scope="all"), order_no="701", page=1, page_size=20,
    )
    item, = unresolved["items"]
    assert item["amount"] is None and item["outstanding_amount"] is None
    assert item["received_amount"] is None
    assert "拆单尚未核对到聚水潭原订单" in item["issues"]

    db.get(JstOrder, 701).payload = {"original_order_id": 700}
    db.flush()
    original = {"order_id": "700", "ordered_at": MOMENT.isoformat(), "shop_id": "1001", "shop": "线下批发",
                "status": "Split", "amount": "236", "freight": "20", "paid_amount": "236"}
    updated_at = MOMENT + timedelta(minutes=1)
    assert (await import_shipped_orders(
        session, [original], captured_at=updated_at, offline_shop_ids={"1001"},
    ))["changed"] == 1
    assert (await import_shipped_orders(
        session, [original], captured_at=updated_at, offline_shop_ids={"1001"},
    ))["changed"] == 0
    assert (await import_shipped_orders(
        session, [{**original, "paid_amount": "100"}], captured_at=MOMENT, offline_shop_ids={"1001"},
    ))["changed"] == 0
    item, = (await listing())["items"]
    assert (item["crm_confirmed_amount"], item["jst_paid_amount"], item["outstanding_amount"]) == (
        "100.00", "236.00", None,
    )
    db.delete(receipt)
    db.flush()
    item, = (await listing())["items"]
    assert (item["received_amount"], item["outstanding_amount"]) == ("236.00", "0.00")
    for source_amount, expected in [(None, None), ("-1", None), ("0", "236.00")]:
        updated_at += timedelta(minutes=1)
        await import_shipped_orders(
            session, [{**original, "paid_amount": source_amount}], captured_at=updated_at,
            offline_shop_ids={"1001"},
        )
        item, = (await listing())["items"]
        assert item["outstanding_amount"] == expected


def test_repeated_order_freight_counted_once_and_unknown_freight_flagged():
    batches = [
        SimpleNamespace(io_id=io_id, io_date=MOMENT, raw={}, amount_status="verified",
                        pay_amount=Decimal(118), freight=Decimal(10))
        for io_id in (101, 102)
    ]
    amount, issues, _ = summarize_batches(batches, {"freight": "10", "amount": "226"})
    assert amount == Decimal(226)
    assert not issues
    amount, issues, _ = summarize_batches(batches, {})
    assert amount == Decimal(216)
    assert issues == ["多批运费的分摊金额待核"]
    assert summarize_batches(batches, {"unsupported_currency": True})[0] is None
    assert summarize_batches(batches, {"freight": "20", "amount": "230"})[0] is None


@pytest.mark.anyio
async def test_pure_jst_split_order_and_receivable_share_root_through_final_payment(ledger):
    """同一客户、两个子单、两次出库，在订单中心和应收中均只记一笔。"""
    from app.modules.order.jst_order_store import read_orders
    from app.modules.shipment.model import JstShipment

    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(), checkfirst=True)
    db.add(Customer(id=31, name='隔离客户'))
    db.add(JstBuyerLink(buyer_id='qa-buyer', shop_id='1001', customer_id=31))
    db.add_all([JstOrder(order_id=i, ordered_at=MOMENT, synced_at=MOMENT, payload=(
        {'status': 'Split', 'amount': '236', 'paid_amount': '100', 'freight': '20'}
        if i == 700 else {'original_order_id': 700, 'paid_amount': '100'}
    )) for i in (700, 701, 702)])
    db.commit()

    async def check(batches, amount, paid, due):
        day = date(2026, 12, 8)
        orders = await read_orders(session, day, day, 1, None, owner_ids=None, sort='newest', shipped_only=True)
        bills = await list_order_receivables(session, SimpleNamespace(id=99, data_scope='all'),
                                             order_no=None, page=1, page_size=20)
        assert orders['total'] == bills['total'] == 1
        bill, = bills['items']
        assert orders['items'][0]['order_id'] == bill['jst_order_id'] == '700'
        assert db.query(JstShipment).filter_by(customer_id=31).count() == bill['confirmed_batches'] == batches
        assert (bill['amount'], bill['received_amount'], bill['outstanding_amount']) == (amount, paid, due)
        assert bill['crm_confirmed_amount'] is None
        assert db.query(SalesOrder).count() == db.query(PaymentRecord).count() == 0

    for i in (1, 2):
        batch = row(i, o_id=700+i, buyer_id='qa-buyer', freight='10', pay_amount='118',
                    items=[{'ioi_id': i*10, 'sale_price': '54', 'qty': '2', 'sale_amount': '108'}])
        await upsert_shipment(session, batch, now=MOMENT)
        await upsert_shipment(session, batch, now=MOMENT)
        await check(i, '236.00', '100.00', '136.00')
    paid = dict(order_id='700', ordered_at=MOMENT.isoformat(), shop_id='1001', shop='线下批发',
                status='Split', amount='236', freight='20', paid_amount='236')
    for _ in range(2):
        await import_shipped_orders(session, [paid], captured_at=MOMENT+timedelta(minutes=1),
                                    offline_shop_ids={'1001'})
        await check(2, '236.00', '236.00', '0.00')

    for minute, actual, due in [(2, '250', None), (3, '236', '0.00')]:
        await import_shipped_orders(session, [dict(paid, paid_amount=actual)],
                                    captured_at=MOMENT+timedelta(minutes=minute), offline_shop_ids={'1001'})
        await check(2, '236.00', actual + '.00', due)
        bills = await list_order_receivables(session, SimpleNamespace(id=99, data_scope='all'),
                                             order_no=None, page=1, page_size=20)
        assert bills["items"][0]["overpaid_amount"] == ("14.00" if due is None else None)
        assert any("实付超过整单应付 ¥14.00" in issue for issue in bills['items'][0]['issues']) == (due is None)


@pytest.mark.anyio
async def test_supply_export_once_per_root_and_api_zero_wins(ledger, tmp_path):
    from openpyxl import Workbook
    from app.modules.integration.model import ExternalRecord
    from app.modules.order.jst_paid import ingest_export
    from app.modules.shipment.model import JstShipment

    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan, ExternalRecord):
        model.__table__.create(session.get_bind(), checkfirst=True)
    db.add(Customer(id=31, name="隔离供销客户"))
    for io in (901, 902, 902):
        await upsert_shipment(session, row(io, o_id=800, order_type="供销Plus"), now=MOMENT)
    db.query(JstShipment).update({"customer_id": 31})
    db.commit()
    book = Workbook()
    book.active.append(["内部订单号", "已付金额", "币种", "应付金额"])
    book.active.append([800, 65, "CNY", 200])
    path = tmp_path / "supply.xlsx"
    book.save(path)
    for _ in range(2):
        await ingest_export(session, path)

    async def current():
        result = await list_order_receivables(session, SimpleNamespace(id=99, data_scope="all"),
                                              order_no="800", page=1, page_size=20)
        item, = result["items"]
        return item

    item = await current()
    assert item["received_source"] == "jst_supply_export"
    assert (item["confirmed_batches"], item["received_amount"], item["outstanding_amount"]) == (2, "65.00", "135.00")
    from app.modules.payment.jst_receivables import outstanding_summary
    import os
    totals = await outstanding_summary(session, SimpleNamespace(id=99, data_scope="all"))
    assert str(totals["amount"]) == "135.00" and totals["unverified"] == 0
    # 旧版只写入已付，使用相同文件重跑也应补缺。再导入只有已付的新版不能丢掉应付。
    record = db.query(ExternalRecord).one()
    record.payload = {"paid_amount": "65"}
    db.commit()
    assert await ingest_export(session, path) == 1
    assert await ingest_export(session, path) == 0
    assert (await current())["amount"] == "200.00"
    simple = Workbook()
    simple.active.append(["内部订单号", "已付金额"])
    simple.active.append([800, 80])
    later = tmp_path / "simple.xlsx"
    simple.save(later)
    stamp = path.stat().st_mtime + 60
    os.utime(later, (stamp, stamp))
    assert await ingest_export(session, later) == 1
    assert await ingest_export(session, path) == 0
    assert (await current())["outstanding_amount"] == "120.00"
    order = JstOrder(order_id=800, ordered_at=MOMENT, synced_at=MOMENT,
                     payload={"channel": "供销分销", "paid_amount": "0"})
    db.add(order)
    db.commit()
    assert (await current())["outstanding_amount"] == "200.00"
    order.payload = {"channel": "供销分销", "paid_amount": "200"}
    db.commit()
    assert (await current())["outstanding_amount"] == "0.00"
    order.payload = {"channel": "供销分销", "amount": "200"}
    db.query(ExternalRecord).update({"currency": "USD"})
    db.commit()
    assert (await current())["received_amount"] is None
