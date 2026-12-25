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
    assert "crm_confirmed_amount" not in item
    assert item["payment_status"] == "已付清"
    assert (item["jst_paid_amount"], item["outstanding_amount"]) == ("236.00", "0.00")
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
        assert 'crm_confirmed_amount' not in bill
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

    for minute, actual, due in [(2, '250', '0.00'), (3, '236', '0.00')]:
        await import_shipped_orders(session, [dict(paid, paid_amount=actual)],
                                    captured_at=MOMENT+timedelta(minutes=minute), offline_shop_ids={'1001'})
        await check(2, '236.00', actual + '.00', due)
        bills = await list_order_receivables(session, SimpleNamespace(id=99, data_scope='all'),
                                             order_no=None, page=1, page_size=20)
        assert bills["items"][0]["payment_status"] == ("超付" if minute == 2 else "已付清")
        assert "overpaid_amount" not in bills["items"][0]
        assert not bills["items"][0]["issues"]

    from app.modules.order.jst_after_sales import import_after_sales
    case = dict(case_id="101", order_id="701", status="Confirmed", type="仅退款", refund_amount="10")
    for _ in range(2):
        await import_after_sales(session, [case], captured_at=MOMENT)
        bills = await list_order_receivables(session, SimpleNamespace(id=99, data_scope='all'),
                                             order_no="700", page=1, page_size=20)
        assert bills["items"][0]["payment_status"] == "有退款"
        assert bills["items"][0]["confirmed_refund"] == "10.00"
        assert bills["items"][0]["received_amount"] == "236.00"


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
        filtered = await list_order_receivables(session, SimpleNamespace(id=99, data_scope="all"),
                                                order_no="800", page=1, page_size=20, outstanding_only=True)
        assert filtered["items"] == ([item] if Decimal(item["outstanding_amount"] or "0") > 0 else [])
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


@pytest.mark.anyio
async def test_unclaimed_orders_compute_balance_without_claim_or_quote(ledger):
    from app.modules.payment.jst_receivables import outstanding_summary
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(), checkfirst=True)
    db.add(JstOrder(order_id=900, ordered_at=MOMENT, synced_at=MOMENT,
                    payload={"amount": "236", "paid_amount": "100"}))
    db.commit()
    for batch in (201, 202):
        await upsert_shipment(session, row(batch, o_id=900), now=MOMENT)
    user = SimpleNamespace(id=99, data_scope="all")
    bill, = (await list_order_receivables(session, user, order_no="900", page=1, page_size=20))["items"]
    assert bill["customer_name"] is None and not bill["issues"] and not bill["freight_note"]
    assert bill["confirmed_batches"] == 2 and bill["outstanding_amount"] == "136.00"
    assert await outstanding_summary(session, user) == {"amount": Decimal("136"), "unverified": 0}
    assert await outstanding_summary(session, SimpleNamespace(id=99, data_scope="self")) == {"amount": 0, "unverified": 0}
    db.get(JstOrder, 900).payload = {"amount": "236"}
    db.commit()
    assert await outstanding_summary(session, user) == {"amount": 0, "unverified": 1}


@pytest.mark.anyio
async def test_verified_split_only_once_then_rolls_up_to_original(ledger):
    from app.modules.payment.jst_receivables import outstanding_summary
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(), checkfirst=True)
    user = SimpleNamespace(id=99, data_scope="all")
    for oid in (81, 82):
        await upsert_shipment(session, row(oid, o_id=oid, l_id=str(oid), order_type="供销Plus"), now=MOMENT)
        db.add(JstOrder(order_id=oid, ordered_at=MOMENT, synced_at=MOMENT,
            payload=dict(amount="10",paid_amount="10",is_split=True,status="Sent",shop_id="1001",
                         split_tracking=str(oid),split_receipt=str(oid),source_group="group")))
    db.commit()
    async def bills():
        db.commit()
        return (await list_order_receivables(session,user,order_no=None,page=1,page_size=20))["items"]
    assert [b['outstanding_amount'] for b in await bills()] == ['0.00', '0.00']
    second = db.get(JstOrder,82)
    second.payload = dict(second.payload, split_receipt='81')
    assert all(b['outstanding_amount'] is None for b in await bills())
    second.payload = dict(second.payload, split_receipt='82')
    db.add(JstOrder(order_id=80, ordered_at=MOMENT, synced_at=MOMENT,
                    payload=dict(amount='20', paid_amount='15', status='Split',source_group='group')))
    for oid in (81,82):
        obj = db.get(JstOrder,oid)
        obj.payload = dict(obj.payload,original_order_id=80)
        assert await bills()
        assert (await outstanding_summary(session,user))["amount"] == Decimal("5")
    assert len(await bills()) == 1
    pending = await list_order_receivables(session, user, order_no=None, page=1, page_size=20,
                                           outstanding_only=True)
    assert pending["total"] == 1
    assert pending["items"][0]["outstanding_amount"] == "5.00"


@pytest.mark.anyio
async def test_replacement_excluded_and_split_conflict_clears_with_verified_payment(ledger):
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(), checkfirst=True)
    user = SimpleNamespace(id=99, data_scope="all")
    for oid in (31,32,33):
        kind = "补发订单,供销Plus" if oid == 31 else "普通订单,供销Plus"
        await upsert_shipment(session, row(oid, o_id=oid, l_id=str(oid), order_type=kind), now=MOMENT)
        payload = dict(shop_id="1001", status="Sent", order_type=kind)
        if oid == 31:
            payload.update(replacement_only=True,service_parent_id="30",service_case_id="66",amount="-35",paid_amount="0")
        else:
            payload.update(is_split=True, amount="36.5", paid_amount="12998.7", source_group="shared")
        db.add(JstOrder(order_id=oid,ordered_at=MOMENT,synced_at=MOMENT,payload=payload))
    async def bills():
        db.commit()
        return (await list_order_receivables(session,user,order_no=None,page=1,page_size=20))["items"]
    items = await bills()
    assert len(items) == 2
    assert all(x["received_amount"] is None and "拆单实付异常" in x["issues"][0] for x in items)
    for oid in (32,33):
        obj = db.get(JstOrder,oid)
        obj.payload = dict(obj.payload,split_receipt=str(oid),split_tracking=str(oid),paid_amount="36.5")
    assert all(x["outstanding_amount"] == "0.00" for x in await bills())
    obj.payload = dict(obj.payload,merged_split=True)
    assert all(x["outstanding_amount"] is None for x in await bills())


@pytest.mark.parametrize('due, paid, expected', [
    (100, 100, '已付清'), (100, 0, '未付款'), (100, 10, '部分付款'),
    (0, 0, '无需付款'), (100, 120, '超付'), (None, 100, '待核实'),
])
def test_payment_status_is_not_financial_clearance(due, paid, expected):
    from app.modules.payment.jst_receivables import payment_status
    assert payment_status(None if due is None else Decimal(due), Decimal(paid), []) == expected
    assert payment_status(Decimal(100), Decimal(100), [], refund=Decimal(1)) == '有退款'
    assert payment_status(Decimal(100), Decimal(100), [], adjusted=True) == '涉及调账'
    assert payment_status(Decimal(100), Decimal(100), ['缺依据']) == '待核实'


@pytest.mark.anyio
async def test_sales_centers_filter_before_pagination(ledger):
    from app.modules.order.jst_order_store import read_orders
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(), checkfirst=True)
    for oid, paid in enumerate(('0', '50', '100', '120', None), 1):
        db.add(JstOrder(order_id=oid, ordered_at=MOMENT, synced_at=MOMENT,
                        quote_version_id=1 if oid == 4 else None,
                        payload={'amount': '100', 'paid_amount': paid}))
        await upsert_shipment(session, row(oid, o_id=oid, order_type='供销Plus' if oid >= 3 else '普通订单'), now=MOMENT)
    db.commit()
    orders = await read_orders(session, date(2026, 12, 1), date(2026, 12, 31), 1, None,
                               owner_ids=None, sort='newest', shipped_only=True, business_only=True)
    assert orders['total'] == 3
    assert {int(o['order_id']) for o in orders['items']} == {1, 2, 4}
    user = SimpleNamespace(id=99, data_scope='all')
    for page, oid in [(1, '2'), (2, '1')]:
        bills = await list_order_receivables(session, user, order_no=None, page=page,
                                             page_size=1, outstanding_only=True)
        assert bills['total'] == 2
        assert bills['items'][0]['jst_order_id'] == oid
    assert (await list_order_receivables(session, user, order_no='3', page=1, page_size=1))['total'] == 1


@pytest.mark.anyio
async def test_simultaneous_pending_scans_are_scoped_and_short_lived(monkeypatch):
    import asyncio
    from app.modules.payment import jst_receivables as jr

    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    bind = type("Bind", (), {"dialect": engine.dialect})()
    session = SimpleNamespace(get_bind=lambda: bind)
    gate = asyncio.Event()
    calls = []

    async def scan(*args):
        calls.append(args)
        n = len(calls)
        await gate.wait()
        return [n]

    monkeypatch.setattr(jr, "_possible_pending", scan)

    def start(scope=None, order=None):
        return asyncio.create_task(jr._pending_candidates(session, None, None, scope, order))

    tasks = [start(), start(), start([3]), start([]), start(None, "123"), start()]
    await asyncio.sleep(0)
    tasks[-1].cancel()
    gate.set()
    assert await asyncio.gather(*tasks[:-1]) == [[1], [1], [2], [3], [4]]
    assert await start() == [5]
    gate.clear()
    first, second = start(), start()
    await asyncio.sleep(0)
    first.cancel()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await second == [7]
    assert not jr._pending_scans


@pytest.mark.anyio
async def test_monthly_finance_label_lifecycle_and_summary(ledger):
    from app.modules.order.jst_order_read import parse_page
    from app.modules.payment.jst_receivables import outstanding_summary
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(), checkfirst=True)
    user = SimpleNamespace(id=99, data_scope="all")
    monthly, paid = "月结（业务用）", "已收款（财务用）"
    for i in (1, 2):
        await upsert_shipment(session, row(i, o_id=7076099, labels=monthly + "," + paid), now=MOMENT)
    db.commit()

    async def sync(minute, tags, amount, kind="普通订单", currency="CNY"):
        record = dict(o_id=7076099, shop_id=1001, shop_name="线下批发-隔离",
                      type=kind, labels=tags, pay_amount=100, paid_amount=amount,
                      currency=currency, order_date="2026-12-20 00:00:00", status="Sent")
        rows = parse_page(dict(code=0, page_index=1, has_next=False, orders=[record]), 1)["items"]
        await import_shipped_orders(session, rows, captured_at=MOMENT+timedelta(minutes=minute),
                                    offline_shop_ids=set())
        db.commit()
        result = await list_order_receivables(session, user, order_no="7076099", page=1, page_size=20)
        item, = result["items"]
        assert item["confirmed_batches"] == 2
        return item

    async def check(total, unknown, pending):
        assert await outstanding_summary(session, user) == {"amount": total, "unverified": unknown}
        data = await list_order_receivables(session, user, order_no=None, page=1, page_size=20,
                                            outstanding_only=True)
        assert data["total"] == pending
        review = await list_order_receivables(session, user, order_no=None, page=1, page_size=20, review_offset=0)
        assert len(review["items"]) == unknown

    for i, value in enumerate((100, 0, None)):
        item = await sync(i, monthly + ",未" + paid, value)
        assert item["payment_status"] == "未结清" and item["outstanding_amount"] is None
        await check(0, 1, 0)
    for i, value in enumerate((30, None), 3):
        item = await sync(i, monthly + "， " + paid, value)
        assert item["payment_status"] == "已结清" and item["outstanding_amount"] == "0.00"
        assert item["received_amount"] == ("30.00" if value else None)
        await check(0, 0, 0)
    assert (await sync(5, monthly, 100))["payment_status"] == "未结清"
    assert (await sync(4, paid, 100))["payment_status"] == "未结清"
    await check(0, 1, 0)
    assert (await sync(6, monthly, 100, "普通订单,供销Plus"))["payment_status"] == "未结清"
    await check(0, 1, 0)
    assert (await sync(7, monthly + "," + paid, 100, "普通订单,供销Plus"))["payment_status"] == "已结清"
    assert (await sync(8, paid, 100, "普通订单,供销Plus"))["payment_status"] == "已付清"
    await check(0, 0, 0)
    assert (await sync(9, paid, 30))["outstanding_amount"] == "70.00"
    await check(70, 0, 1)
    assert (await sync(10, monthly + "," + paid, 30, currency="USD"))["outstanding_amount"] is None
    await check(0, 1, 0)


@pytest.mark.anyio
async def test_monthly_split_requires_parent_label_even_with_confirmed_partial(ledger):
    from app.modules.payment.jst_receivables import outstanding_summary
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(), checkfirst=True)
    user = SimpleNamespace(id=99, data_scope="all")
    db.add(Customer(id=31, name="隔离月结"))
    db.add(JstBuyerLink(buyer_id="qa-monthly", shop_id="1001", customer_id=31))
    parent = JstOrder(order_id=800, ordered_at=datetime(2026, 12, 20, 4, tzinfo=UTC), synced_at=MOMENT,
                      payload=dict(amount="100", paid_amount="30", monthly_billing=True))
    db.add(parent)
    for oid in (801, 802):
        db.add(JstOrder(order_id=oid, ordered_at=MOMENT, synced_at=MOMENT,
                        payload=dict(original_order_id=800, finance_settled=True)))
    order = SalesOrder(order_no="QA-monthly", jst_o_id="800", customer_id=31, total_amount=100)
    db.add(order)
    db.commit()
    for oid in (801, 802):
        await upsert_shipment(session, row(oid, o_id=oid, buyer_id="qa-monthly"), now=MOMENT)
    db.commit()

    async def check(status, balance, unknown):
        result = await list_order_receivables(session, user, order_no="800", page=1, page_size=20)
        item, = result["items"]
        assert item["payment_status"] == status and item["outstanding_amount"] == balance
        assert await outstanding_summary(session, user) == dict(amount=Decimal(balance or 0), unverified=unknown)
        pending = await list_order_receivables(session, user, order_no=None, page=1, page_size=20,
                                               outstanding_only=True)
        assert pending["total"] == int(status == "部分付款")
    await check("未结清", None, 1)
    db.add(PaymentRecord(order_id=order.id, received_amount=30, status="confirmed",
                         received_date=date(2026, 12, 14), created_at=MOMENT))
    db.commit()
    await check("未结清", None, 1)
    parent.payload = dict(parent.payload, finance_settled=True)
    db.commit()
    await check("已结清", "0.00", 0)


@pytest.mark.anyio
async def test_monthly_cutoff_keeps_historical_unmarked_out_of_unsettled(ledger):
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(), checkfirst=True)
    user = SimpleNamespace(id=99, data_scope="all")
    monthly = "月结（业务用）"
    for oid, ordered_at, settled in (
        (810, datetime(2026, 12, 19, 15, 59, tzinfo=UTC), False),
        (811, datetime(2026, 12, 19, 16, 0, tzinfo=UTC), False),
        (812, datetime(2026, 12, 19, 15, 59, tzinfo=UTC), True),
    ):
        db.add(JstOrder(order_id=oid, ordered_at=ordered_at, synced_at=MOMENT,
                        payload=dict(amount="100", paid_amount="100", monthly_billing=True,
                                     finance_settled=settled)))
        await upsert_shipment(session, row(oid, o_id=oid, labels=monthly), now=MOMENT)
    db.commit()

    async def item(oid):
        result = await list_order_receivables(session, user, order_no=str(oid), page=1, page_size=20)
        return result["items"][0]

    assert (await item(810))["payment_status"] == "历史未打标"
    assert (await item(810))["outstanding_amount"] is None
    assert (await item(811))["payment_status"] == "未结清"
    assert (await item(812))["payment_status"] == "已结清"

    monthly_rows = await list_order_receivables(
        session, user, order_no=None, page=1, page_size=20, ledger_tab="monthly")
    assert [g["count"] for g in monthly_rows["groups"]] == [1]
    review = await list_order_receivables(session, user, order_no=None, page=1, page_size=20, review_offset=0)
    assert {row["jst_order_id"] for row in review["items"]} == {"811"}
    from app.modules.payment.jst_receivables import outstanding_summary
    assert await outstanding_summary(session, user) == {"amount": 0, "unverified": 1}


@pytest.mark.anyio
async def test_review_pages_skip_verified_balances(ledger):
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(), checkfirst=True)
    for oid, paid in enumerate((None, '100', '0', None), 1):
        db.add(JstOrder(order_id=oid, ordered_at=MOMENT, synced_at=MOMENT,
                        payload={'amount': '100', 'paid_amount': paid}))
        await upsert_shipment(session, row(oid, o_id=oid), now=MOMENT)
    db.commit()
    user = SimpleNamespace(id=99, data_scope='all')
    async def review(offset, number=None):
        return await list_order_receivables(session, user, order_no=number, page=1,
                                            page_size=1, review_offset=offset)
    for size, offsets in [(1, [0, 3]), (2, [0]), (20, [0])]:
        index = await list_order_receivables(session, user, order_no=None, page=1,
                                            page_size=size, review_index=True)
        assert index['total'] == 2 and index['offsets'] == offsets
        assert index['items'] == []
        assert (await review(index['offsets'][-1]))['items'][0]['jst_order_id'] == ('1' if size == 1 else '4')
    first = await review(0)
    assert first['items'][0]['jst_order_id'] == '4'
    second = await review(first['next_offset'])
    assert second['items'][0]['jst_order_id'] == '1'
    assert second['next_offset'] is None
    assert (await review(0, '2'))['items'] == []


@pytest.mark.anyio
async def test_split_cost_requires_matching_export_and_unique_receipt(ledger):
    from app.modules.shipment.outbound_cost import reconcile_costs, web_totals
    from app.modules.shipment.model import JstShipment
    db, session = ledger
    JstOrder.__table__.create(session.get_bind(), checkfirst=True)
    ref = row(81, o_id=81, l_id="81", order_type="供销Plus")
    await upsert_shipment(session, ref, now=MOMENT)
    payload = dict(amount="100", paid_amount="100", is_split=True, status="Sent", shop_id="1001",
                   split_tracking="81", split_receipt="81", source_group="group")
    db.add(JstOrder(order_id=81, ordered_at=MOMENT, synced_at=MOMENT, payload=payload))
    db.commit()
    export_only = set()
    expected = await reconcile_costs(session, [ref], export_only=export_only)
    assert export_only == {81}
    proof = {81: (*expected[81], Decimal("46"))}
    ship = db.query(JstShipment).one()
    await reconcile_costs(session, [ref], verified=proof)
    assert not await web_totals(session, [ship])
    await reconcile_costs(session, [ref], verified=proof, sku_checked=True)
    assert await web_totals(session, [ship]) == {ship.id: Decimal("46")}
    db.add(JstOrder(order_id=82, ordered_at=MOMENT, synced_at=MOMENT, payload=payload))
    db.commit()
    assert not await web_totals(session, [ship])


@pytest.mark.anyio
async def test_split_samples_keep_one_payment_and_require_complete_family(ledger):
    from app.modules.payment.jst_exceptions import paid_sample_splits
    from app.modules.shipment.model import JstShipment
    db, session = ledger
    for model in (JstOrder, PaymentRecord, ReceivablePlan):
        model.__table__.create(session.get_bind(), checkfirst=True)
    for oid in (700, 701, 702):
        p = dict(amount="0", shop_id="1001", source_group="shared", split_checked=True,
                 paid_amount="0" if oid == 701 else "98", status="Split" if oid == 700 else "Sent",
                 paid_at=None if oid == 701 else "2026-11-02 09:27:33")
        if oid != 700:
            p.update(is_split=True, original_order_id=700)
            await upsert_shipment(session, row(oid, o_id=oid, labels="寄样", so_id="S123", pay_amount="0",
                items=[dict(ioi_id=oid, sale_price=0, qty=1, sale_amount=0)]), now=MOMENT)
        db.add(JstOrder(order_id=oid, ordered_at=MOMENT, synced_at=MOMENT, online_order_no="S123", payload=p))
    db.commit()
    user = SimpleNamespace(id=99, data_scope="all")
    async def page(**kw):
        return await list_order_receivables(session, user, order_no=None, page=1, page_size=20, **kw)
    bill, = (await page())['items']
    assert (bill['payment_status'], bill['received_amount'], bill['outstanding_amount']) == ('寄样已支付','98.00','0.00')
    assert bill['confirmed_batches']==2 and bill['amount']=='0.00'
    assert not (await page(outstanding_only=True))['items']
    assert await paid_sample_splits(session,{700}) == {700:{701,702}}
    c=db.get(JstOrder,702)
    orig=c.payload
    for change in [dict(paid_amount="97"),dict(finance_settled=True),dict(amount="1"),dict(paid_at=None),
                   dict(source_group="other"),dict(unsupported_currency=True),dict(monthly_billing=True)]:
        c.payload=dict(orig,**change)
        db.commit()
        assert not await paid_sample_splits(session,{700})
    c.payload=orig
    db.query(JstShipment).filter_by(o_id=701).one().labels="非寄样"
    db.commit()
    assert (await page())['items'][0]['payment_status']=='超付'
    assert not db.query(PaymentRecord).count()
