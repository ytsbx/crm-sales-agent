from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.modules.analytics.customer_margin import margin_report
from app.modules.order.jst_after_sales import import_after_sales
from app.modules.order.jst_order_read import parse_after_sale_page
from app.modules.shipment.jst_outbound_read import parse_page
from app.modules.shipment.model import JstFreightBill
from app.modules.shipment.outbound_cost import retry_missing
from app.modules.shipment.service import upsert_shipment
from test_shipment_board import board, row, DAY8, NOW


def outbound(idx, price):
    data = row(idx, o_id=idx, l_id=str(idx), created='2026-12-08 10:00:00')
    data["items"][0]["inout_item_flds"] = {"cost_price": price}
    return parse_page(dict(code=0, page_index=1, has_next=False, datas=[data]), 1)["records"][0]


@pytest.mark.anyio
async def test_supply_report_keeps_estimate_when_carrier_bill_arrives(board, monkeypatch):
    from datetime import UTC

    from app.core import timebase
    from app.modules.customer.model import Customer
    from app.modules.order import freight_evidence, jst_freight
    from app.modules.order.jst_order_store import JstOrder

    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    day = DAY8.date()
    monkeypatch.setattr(timebase, "today_business", lambda: day + timedelta(days=1))
    db.add(Customer(id=71, name="测试供销客户"))
    db.add(JstOrder(order_id=1, ordered_at=NOW, synced_at=NOW,
                    payload=dict(channel="供销分销", shop_id="1001", amount="100",
                                 paid_amount="100", freight="6", currency="CNY", status="Sent")))
    ship, _ = await upsert_shipment(session, dict(outbound(1, 30), l_id="YT001",
                                   order_type="普通订单,供销Plus", freight="6"), now=NOW)
    ship.customer_id = 71
    db.commit()
    proof = dict(发货时间=str(day), 物流单号="YT001", 内部订单号="1", 出库单号="1",
                 店铺ID="1001", 系统运费支出="11.694", 运费收入="6", 币种="人民币")
    assert await freight_evidence.store(session, [proof], {"YT001": 1}, day, day, NOW) == 1

    async def verify(actual):
        db.commit()
        user = SimpleNamespace(data_scope="all", id=1, has=lambda k: k == "customer:view")
        view = await margin_report(session, date_from=day, date_to=day, user=user,
                                   customer_id=71, order_view=True)
        fields = view["distribution_fees"]
        report = await margin_report(session, date_from=day, date_to=day, user=user)
        assert report["waiting_bill_count"] == int(actual is None)
        assert Decimal(fields["extra"]["amount"]) == 6
        assert Decimal(fields["estimated"]["amount"]) == Decimal("11.694")
        assert Decimal(fields["estimated_gross"]["amount"]) == Decimal("28.306")
        if actual is None:
            assert fields["gross"]["amount"] is None and fields["freight"]["amount"] is None
        else:
            assert Decimal(fields["freight"]["amount"]) == actual
            assert Decimal(fields["gross"]["amount"]) == 40 - actual

    await verify(None)
    for n, amount in enumerate([Decimal("11.48"), Decimal("10.50"), None], 1):
        bill = (1, 1, "YT001", "1001", day, amount)
        captured_at = NOW.astimezone(UTC) + timedelta(minutes=n)
        await jst_freight.reconcile_window(session, [bill], day, day, captured_at)
        await verify(amount)


@pytest.mark.anyio
async def test_retry_only_same_lines():
    calls = []
    async def reader(params):
        calls.append(params["io_ids"])
        return dict(page=1, has_next=False, records=[outbound(i, 40.2) for i in params["io_ids"]])
    rows = [outbound(i, None) for i in range(1, 73)]
    rows[0]['items'][0]['sku_id'] = 'other'
    result = await retry_missing(rows, reader, set())
    assert [len(c) for c in calls] == [50, 22]
    assert result[0]["items"][0]["cost_price"] is None
    assert result[-1]["items"][0]["cost_price"] == 40.2


@pytest.mark.anyio
async def test_real_shape_repeat_return_correction(board):
    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    db.add(JstFreightBill(io_id=1, o_id=1, shop_id="1001", tracking="1", amount=5,
                           checked_at=NOW, shipped_on=DAY8.date()))
    for price in (40.2, None):
        await upsert_shipment(session, outbound(1, price), now=NOW)
        db.commit()

    async def check():
        result = await margin_report(session, date_from=DAY8.date(), date_to=DAY8.date(),
                                     user=SimpleNamespace(data_scope="all", id=1))
        return result["by_shipment"][0]

    assert (await check())["cost"] == 80.4
    for n, (qty, expected) in enumerate([(1, 40.2), (1, 40.2), (3, None), (0, 80.4)]):
        case = dict(o_id=1, as_id=123, type="普通退货", good_status="SELLER_RECEIVED",
                    status="Confirmed", refund=45, items=[dict(sku_id="SKU-1", qty=0, r_qty=qty)])
        cases = parse_after_sale_page(dict(code=0, page_index=1, has_next=False, datas=[case]), 1)
        await import_after_sales(session, cases["items"], captured_at=NOW+timedelta(days=31+n))
        db.commit()
        data = await check()
        assert data["cost"] == expected and data["refund"] == 45
        if qty == 1:
            assert data["gross"] == 9.8


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["补发订单", "换货订单"])
@pytest.mark.parametrize("source", ["order", "shipment", "case", "unrelated", "negative", "missing_bill"])
async def test_service_billed_to_original_month(board, kind, source, monkeypatch):
    from app.modules.order.jst_order_store import JstOrder
    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    for idx in (1, 2):
        day = DAY8 if idx == 1 else DAY8 + timedelta(days=31)
        data = dict(outbound(idx, 10), created=day.strftime("%Y-%m-%d 10:00:00"),
                    io_date=day.strftime("%Y-%m-%d 11:00:00"))
        payload = dict(status="Sent", amount="100")
        if idx == 2:
            data["order_type"] = kind
            if source in ("order", "missing_bill"):
                payload["labels"] = "HX,质量问题❗❗❗"
            if source == "shipment":
                data["labels"] = "供应商补发"
            if source == "negative":
                payload["labels"] = "非质量问题"
            payload.update(order_type=kind, service_parent_id="1", service_case_id="80", amount="0")
        db.add(JstOrder(order_id=idx, ordered_at=day, synced_at=day, payload=payload))
        if idx == 1 or source != "missing_bill":
            db.add(JstFreightBill(io_id=idx, o_id=idx, shop_id="1001", tracking=str(idx), amount=5,
                                  checked_at=day, shipped_on=day.date()))
        await upsert_shipment(session, data, now=day)
    if (source == "case" and kind == "补发订单") or source == "unrelated":
        await import_after_sales(session, [dict(order_id="1", case_id="81" if source == "unrelated" else "80",
            status="Confirmed", type="补发", labels="供应商补发")], captured_at=day)
    if kind == "换货订单":
        await import_after_sales(session, [dict(order_id="1", case_id="80", status="Confirmed",
            type="换货", labels="质量问题" if source == "case" else None, goods_status="SELLER_RECEIVED",
            return_lines=[dict(sku="SKU-1", received="1")])], captured_at=day)
    db.commit()
    from app.modules.analytics.customer_margin import shipment_costs
    from app.modules.order.freight_evidence import store
    from app.modules.shipment.model import JstShipment
    original = db.query(JstShipment).filter_by(io_id=1).one()
    estimates = {}
    monkeypatch.setattr("app.core.timebase.today_business", lambda: day.date())
    assert (await shipment_costs(session, [original]))[0][original.id] is None
    monkeypatch.setattr("app.core.timebase.today_business", lambda: day.date() + timedelta(days=1))
    await shipment_costs(session,[original],service_estimates=estimates)
    assert estimates == {original.id:None}
    data = dict(发货时间=str(day.date()),物流单号='2',内部订单号='2',出库单号='2',
                店铺ID='1001',系统运费支出='4.20',运费收入='-')
    assert await store(session,[data],{'2':2},day.date(),day.date(),NOW)==1
    await shipment_costs(session,[original],service_estimates=estimates)
    assert estimates == {original.id:Decimal('4.20')}
    for end in [DAY8, day]:
        result = await margin_report(session, date_from=DAY8.date(), date_to=end.date(),
                                     user=SimpleNamespace(data_scope="all", id=1))
        item, = result["by_shipment"]
        company = 60 if kind == "换货订单" else 50
        assert item["sales"] == 100
        assert item["gross"] == (None if source == "missing_bill" else company)
        assert result["by_customer"][0]["gross"] == item["gross"]
        exempt = source not in ("negative", "unrelated")
        assert result["by_owner"][0]["gross"] == company + (25 if exempt else 0)
        assert result["by_owner"][0]["freight"] == (5 if exempt else 10)
        assert result["owner_missing_margin_count"] == 0

    for _ in range(2):
        await import_after_sales(session, [dict(order_id="1", case_id="82", status="Confirmed",
            type="仅退款", refund_amount="7", labels="质量问题")], captured_at=day)
        db.commit()
        result = await margin_report(session, date_from=DAY8.date(), date_to=DAY8.date(),
                                     user=SimpleNamespace(data_scope="all", id=1))
        assert result["refund_total"] == 7
        assert result["by_owner"][0]["gross"] == company - 7 + (25 if exempt else 0)
        assert result["by_customer"][0]["gross"] == (None if source == "missing_bill" else company - 7)


@pytest.mark.anyio
async def test_monthly_cost_replay(board):
    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    amounts = [63]*59 + [75]*5 + [65]*5 + [100]*3
    for n, amount in enumerate(amounts, 1):
        ship = dict(outbound(n, "40.20"), pay_amount=str(amount))
        ship["items"][0].update(qty=1, sale_price=amount, sale_amount=amount)
        await upsert_shipment(session, ship, now=NOW)
        db.add(JstFreightBill(io_id=n, o_id=n, shop_id="1001", tracking=str(n),
            amount=Decimal("10.90") if n < 72 else Decimal("16.80"), checked_at=NOW, shipped_on=DAY8.date()))
    db.commit()
    for offset in (31, 32):
        await import_after_sales(session, [dict(order_id=str(key), case_id=str(key), status="Confirmed",
            type="普通退货", goods_status="SELLER_RECEIVED", refund_amount=str(amounts[key-1]-6),
            return_lines=[dict(sku="SKU-1", received="1")]) for key in [1, 2, 60]],
            captured_at=NOW+timedelta(days=offset))
        db.commit()
        result = await margin_report(session, date_from=DAY8.date(), date_to=DAY8.date(),
                                     user=SimpleNamespace(data_scope="all", id=1))
        item, = result["by_customer"]
        assert (item["sales"], item["refund"], item["cost"], item["freight"], item["gross"]) == (
            4717, 183, 2773.80, 790.70, 969.50)


def test_web_formula_checks_order_due_without_using_template_freight():
    from app.modules.shipment.outbound_cost import verified_web_costs

    rows = [["1", "7.94(57.3-41.7-7.66)"], ["2", "-2.04(0-0-2.04)"]]
    assert verified_web_costs(rows, {1: "57.30", 2: 0}) == {1: Decimal("41.7"), 2: 0}
    assert verified_web_costs(rows, {1: 55, 2: None}) == {}
    assert verified_web_costs([["1", "5(57.3-41.7-7.66)"]], {1: "57.30"}) == {}
    with pytest.raises(ValueError):
        verified_web_costs([rows[0], rows[0]], {1: "57.30", 2: 0})


@pytest.mark.anyio
async def test_resume_after_outage_only_for_changed_missing_costs(board, monkeypatch, tmp_path):
    from contextlib import asynccontextmanager
    from datetime import date
    from pathlib import Path
    from unittest.mock import Mock, AsyncMock
    from app.modules.shipment.model import JstShipment
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "ops/jst_paid"))
    import check_cost
    db, session = board
    monkeypatch.setattr("app.core.timebase.today_business", lambda: date(2026, 12, 20))
    kind = "补发订单,供销Plus"
    for idx, label in enumerate([kind, "供销Plus, 补发订单", "普通订单,供销Plus",
                                 "换货订单,供销Plus", "补发订单", kind, kind, kind, kind], 1):
        data = outbound(idx, 22 if idx == 6 else None)
        data["order_type"] = label
        if idx == 7:
            data["items"][0]["name"] = "【日发快递费】测试"
        await upsert_shipment(session, data, now=NOW)
    # Shipments predate the rolling three-day scan. Only selected rows change
    # while the worker is offline, including an exchange and an ordinary sale.
    first = DAY8 + timedelta(days=7)
    later = first + timedelta(days=3)
    for ship in db.query(JstShipment).all():
        ship.updated_at = first + timedelta(hours=3) if ship.io_id != 5 else DAY8
    db.query(JstShipment).filter_by(io_id=8).one().status = "Delete"
    db.query(JstShipment).filter_by(io_id=9).one().io_date = DAY8 - timedelta(days=45)
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    q = Mock(data={"cost":[]}, path=tmp_path/"queue.json")
    q.schedule.side_effect = lambda kind, keys: sorted(keys)
    days = date(2026,12,17), date(2026,12,20)
    assert await check_cost.schedule_costs(factory,*days,None) == []
    assert not await check_cost.schedule_costs(factory,*days,q)
    checkpoint = tmp_path / "cost-scan-since.json"
    assert not checkpoint.exists()
    # On first use no history is swept. Simulate the previous successful scan.
    assert not await check_cost.schedule_costs(factory,*days,q,changed_since=later)
    check_cost.save_checkpoint(checkpoint,first.isoformat())
    q.schedule.side_effect = OSError("queue unavailable")
    with pytest.raises(OSError):
        await check_cost.schedule_costs(factory,*days,q,changed_since=later)
    assert first.isoformat() in checkpoint.read_text()
    q.schedule.side_effect = lambda kind, keys: sorted(keys)
    ids = [1,2,3,4]
    assert await check_cost.schedule_costs(factory,*days,q,changed_since=later) == ids
    assert later.isoformat() in checkpoint.read_text()
    q.data["cost"] = ids
    q.due.return_value = ids
    timeout = AsyncMock(side_effect=TimeoutError("JST request timed out"))
    with pytest.raises(TimeoutError):
        await check_cost.refresh_costs(factory,*days,Mock(),reader=timeout,queue=q,api_only=True)
    q.checked.assert_not_called()
    assert await check_cost.schedule_costs(factory,*days,q,changed_since=later) == ids
    api = AsyncMock(return_value=dict(page=1,has_next=False,records=[outbound(i,30) for i in ids]))
    await check_cost.refresh_costs(factory,*days,Mock(),reader=api,queue=q,api_only=True)
    api.assert_awaited_once_with(dict(io_ids=ids,page_index=1))
    assert not await check_cost.schedule_costs(factory,*days,q)
    assert not await check_cost.schedule_costs(factory,*days,q,changed_since=later)


@pytest.mark.anyio
async def test_recovery_window_uses_beijing_boundaries_and_preserves_old_queue(board, monkeypatch, tmp_path):
    from contextlib import asynccontextmanager
    from datetime import date, timedelta
    from pathlib import Path
    from unittest.mock import Mock, AsyncMock
    from app.core.timebase import business_day_start
    from app.modules.shipment.model import JstShipment
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "ops/jst_paid"))
    import check_cost
    db, session = board
    first, end = business_day_start(2026, 11), business_day_start(2027, 1)
    monkeypatch.setattr("app.core.timebase.today_business", lambda: date(2026, 12, 31))
    second = timedelta(seconds=1)
    dates = [first - second, first, end - second, end]
    for idx, stamp in enumerate(dates, 1):
        await upsert_shipment(session, outbound(idx, None), now=NOW)
        db.query(JstShipment).filter_by(io_id=idx).one().io_date = stamp
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session
    factory.begin = factory
    assert await check_cost.missing_costs(factory, [1, 2, 3, 4]) == {2}
    queue = Mock(data={"cost": [1, 2, 3, 4]}, path=tmp_path/"queue.json")
    queue.due.return_value = queue.data["cost"]
    queue.schedule.return_value = queue.data["cost"]
    assert await check_cost.schedule_costs(factory, None, None, queue, changed_since=first) == [2]
    queue.schedule.assert_called_once_with("cost", {1, 2, 3, 4})
    reader = AsyncMock(return_value=dict(page=1, has_next=False, records=[outbound(i, None) for i in (2,)]))
    await check_cost.refresh_costs(factory, None, None, Mock(), reader=reader, api_only=True, queue=queue)
    reader.assert_awaited_once_with(dict(io_ids=[2], page_index=1))
    assert {1, 3, 4} <= queue.keep.call_args.args[1]
    monkeypatch.setattr("app.core.timebase.today_business", lambda: date(2027, 1, 1))
    assert await check_cost.missing_costs(factory, [1, 3, 4]) == {3}
    monkeypatch.setattr("app.core.timebase.today_business", lambda: date(2027, 1, 2))
    assert await check_cost.missing_costs(factory, [1, 3, 4]) == {3, 4}


@pytest.mark.anyio
async def test_cost_export_split_reserves_time_for_verified_fallback(board, monkeypatch):
    from contextlib import asynccontextmanager, contextmanager
    from pathlib import Path
    from types import SimpleNamespace
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "ops/jst_paid"))
    import check_cost
    import cost_export
    db, session = board
    for idx in (1, 2):
        await upsert_shipment(session, outbound(idx, None), now=NOW)
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    clock = [0]
    monkeypatch.setattr(check_cost, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(check_cost, "PROFILE_LOCK", Path(__file__).with_name("absent-browser-lock"))
    monkeypatch.setattr(cost_export, "export_totals", lambda *a, **kw: {})
    calls = []

    async def reader(params):
        calls.append(("api", params["io_ids"]))
        return dict(records=[outbound(i, None) for i in params["io_ids"]], page=1, has_next=False)

    @contextmanager
    def export(keys):
        calls.append(("export", keys))
        clock[0] += 150
        if len(keys) > 1:
            raise check_cost.ScopeMismatch()
        yield None

    def web(keys):
        calls.append(("web", keys))
        return [[str(k), "63(100-32-5)"] for k in keys]

    left = await check_cost.refresh_costs(factory, DAY8.date(), NOW.date(), lambda **kw: None,
                                         reader=reader, web=web, export_reader=export, deadline=600)
    assert calls == [("api", [1, 2]), ("export", [1, 2]), ("export", [1]), ("web", [1])]
    assert left == {2}


@pytest.mark.anyio
async def test_cost_job_api_first_and_recheck_batch(board, monkeypatch):
    from contextlib import asynccontextmanager
    from pathlib import Path
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.outbound_cost import web_totals
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'ops/jst_paid'))
    from check_cost import refresh_costs
    db, session = board
    for idx, price in [(1, None), (2, 0), (3, None)]:
        await upsert_shipment(session, outbound(idx, price), now=NOW)
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    calls = []
    async def reader(params):
        return dict(records=[outbound(i, 8 if i == 3 else None) for i in params['io_ids']],
                    page=1, has_next=False)
    def web(keys):
        calls.append(keys)
        return [['1', '95(100-0-5)'], ['2', '63(100-32-5)']]
    for _ in range(2):
        await refresh_costs(factory, DAY8.date(), NOW.date(), lambda **kw: None, reader=reader, web=web)
    assert calls == [[1, 2]]
    ship = db.query(JstShipment).filter_by(io_id=1).one()
    assert await web_totals(session, [ship]) == {ship.id: Decimal('0')}
    await upsert_shipment(session, dict(outbound(4, None), o_id=1), now=NOW)
    db.commit()
    assert await web_totals(session, [ship]) == {}

    async def partial(params):
        return dict(records=[], page=1, has_next=True)
    with pytest.raises(ValueError, match='范围不完整'):
        await refresh_costs(factory, DAY8.date(), NOW.date(), lambda **kw: None, reader=partial, web=web)
    assert calls == [[1, 2]]


@pytest.mark.anyio
async def test_return_conflict_outside_month_does_not_reassign_exchange(board):
    """首批在上月，同 SKU 跨两批退回不明，本月查看不能重扣换货或报错。"""
    from app.modules.order.jst_order_store import JstOrder

    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    later = DAY8 + timedelta(days=31)
    for idx in (1, 2, 3):
        day = DAY8 if idx == 1 else later
        data = dict(outbound(idx, 10), o_id=1 if idx < 3 else 3,
                    created=day.strftime("%Y-%m-%d 10:00:00"),
                    io_date=day.strftime("%Y-%m-%d 11:00:00"))
        if idx == 3:
            data["order_type"] = "换货订单"
            db.add(JstOrder(order_id=3, ordered_at=day, synced_at=day, payload=dict(
                order_type="换货订单", service_parent_id="1", service_case_id="80", status="Sent")))
        await upsert_shipment(session, data, now=day)
    await import_after_sales(session, [dict(order_id="1", case_id="80", status="Confirmed",
        type="换货", goods_status="SELLER_RECEIVED", return_lines=[dict(sku="SKU-1", received="1")])],
        captured_at=later)
    db.commit()
    result = await margin_report(session, date_from=later.date(), date_to=later.date(),
                                 user=SimpleNamespace(data_scope="all", id=1))
    item, = result["by_shipment"]
    assert item["name"] == "2" and item["cost"] is None and item["gross"] is None


@pytest.mark.anyio
async def test_numeric_zero_shop_cost_idempotent(board):
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.outbound_cost import reconcile_costs, fill_missing
    db, session = board
    before = dict(outbound(1, None), shop_id=0)
    source = dict(outbound(1, 28), shop_id=0)
    for bad in (None, "", " ", 2):
        assert fill_missing(before, dict(source, shop_id=bad)) == before
    await upsert_shipment(session, before, now=NOW)
    db.commit()
    for _ in range(2):
        assert await reconcile_costs(session, [source]) == {}
        db.commit()
        ship = db.query(JstShipment).one()
        assert ship.raw["items"][0]["cost_price"] == 28
        assert ship.raw["shop_id"] == 0


@pytest.mark.anyio
async def test_customer_order_view(board):
    from app.modules.customer.model import Customer
    from app.modules.product.model import Sku, Product
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.quote.model import Quote, QuoteVersion, QuoteItem
    from app.core.errors import AppError
    db, session = board
    for model in (Product, Sku, JstFreightBill, JstOrder, Quote, QuoteVersion, QuoteItem):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add_all([Product(id=100, name='测试商品'),
                Sku(product_id=100, sku_code='SKU-1', source_image_url='https://example.com/sku1.jpg'),
                Customer(id=71, name='客户'), Customer(id=72, name='空档案'),
                Quote(id=1, customer_id=71, owner_id=1, quote_no='Q1', created_at=NOW),
                QuoteVersion(id=1, quote_id=1, accepted_at=NOW, created_at=NOW, version_no=1),
                QuoteItem(id=1, quote_version_id=1, quantity=4, sku_code_snapshot='SKU-1', quoted_price=55),
                JstOrder(order_id=1, ordered_at=NOW, synced_at=NOW, quote_version_id=1, quote_customer_id=71,
                         payload={'amount':'200','items':[{'sku':'SKU-1','price':'50','quantity':4}]})])
    for i in (1, 2):
        ship, _ = await upsert_shipment(session, dict(outbound(i, 40), o_id=1), now=NOW)
        ship.customer_id = 71
    db.commit()

    async def view(cid=71, quotes=True, images=True):
        user = SimpleNamespace(data_scope='all', id=1, has=lambda code: {'quote:view': quotes, 'product:view': images}.get(code, True))
        return await margin_report(session, date_from=DAY8.date(), date_to=DAY8.date(),
                                   user=user, customer_id=cid, order_view=True)
    data = await view()
    assert data['products'][0]['source_image_url'] == 'https://example.com/sku1.jpg'
    assert (await view(images=False))['products'][0]['source_image_url'] is None
    order, = data['orders']
    assert order['batches'] == 2 and Decimal(data['net_sales']) == 200 and data['gross'] is None
    item, = order['products']
    assert Decimal(item['qty']) == 4 and Decimal(item['quote']) == 55 and Decimal(item['price']) == 50
    assert Decimal(item["difference"]) == -5
    assert (await view(quotes=False))["orders"][0]["products"][0]["difference"] is None
    assert (await view(quotes=False))['orders'][0]['products'][0]['quote'] is None
    assert (await view(72))['orders'] == []
    with pytest.raises(AppError):
        await view(73)
    assert Decimal(data['products'][0]['net_sales']) == 200
    original = db.get(JstOrder, 1)
    original.payload = {'amount': '200', 'items': [
        {'sku': 'SKU-1', 'price': '50', 'quantity': 2},
        {'sku': 'SKU-2', 'price': '50', 'quantity': 2},
    ]}
    db.commit()
    mixed = await view()
    assert mixed['products'][0]['net_sales'] is None
    assert mixed['products'][0]['quote'] is None
    assert Decimal(mixed['net_sales']) == 200
    from app.modules.shipment.model import JstShipment
    db.query(JstShipment).filter_by(io_id=1).update({'order_type': '普通订单,供销Plus'})
    db.commit()
    dist = await view()
    assert dist['orders'][0]['channel'] == 'distribution'
    strip = lambda row: {k: v for k, v in row.items() if k != 'channel'}
    assert [strip(row) for row in dist['orders']] == [strip(row) for row in mixed['orders']]
    original.quote_version_id = None
    db.commit()
    summary = await view()
    assert summary['has_sales'] and summary['has_distribution']
    assert Decimal(summary['product_gross']) == 40 and summary['gross'] is None
    assert summary['products'][0]['count'] == 1
    assert summary['products'][0]['product_gross'] is None
    assert len(summary['orders']) == 1 and summary['orders'][0]['channel'] == 'distribution'
    assert summary['order_count'] == 1
    for key in ('products', 'months', 'net_sales', 'gross', 'latest'):
        assert summary[key] == mixed[key]
    original.payload = {'amount': '200', 'items': [{'sku': 'SKU-1', 'price': '50', 'quantity': 4}]}
    db.commit()
    single = await view()
    assert Decimal(single['products'][0]['product_gross']) == 40
    assert single['products'][0]['count'] == 1
    extra, _ = await upsert_shipment(session, dict(outbound(3, 40), order_type='普通订单'), now=NOW)
    extra.customer_id = 71
    db.commit()
    both = await view()
    assert both['order_count'] == 2
    assert {o['id']: o['channel'] for o in both['orders']} == {'3': 'offline', '1': 'distribution'}
    assert not (await view(72))['has_sales']


@pytest.mark.anyio
async def test_distribution_tab(board):
    from app.modules.order.jst_order_store import JstOrder, read_orders
    from app.modules.shipment.model import JstDrpPartner
    db, session = board
    for model in (JstFreightBill, JstOrder, JstDrpPartner):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add(JstDrpPartner(id=1, drp_co_id='123', name='CYJ2'))
    for i in range(1, 6):
        db.add(JstOrder(order_id=i, ordered_at=NOW, synced_at=NOW, quote_version_id=1 if i == 3 else None,
            payload={'amount':'100','channel':'业务月结' if i == 4 else '供销分销',
                     'distributor_id':'123' if i != 5 else None}))
        await upsert_shipment(session, dict(outbound(i, 40), order_type='普通订单,供销Plus',
            labels='月结（业务用）' if i == 4 else None), now=NOW)
    await upsert_shipment(session, dict(outbound(6, 40), o_id=1, order_type='供销Plus', io_date='2026-12-09 10:00:00'), now=NOW)
    db.commit()
    async def read(term=None, **kw):
        return await read_orders(session, DAY8.date(), DAY8.date(), 1, term, owner_ids=None, sort='newest', shipped_only=True, **kw)
    dist = await read(distribution=True)
    assert dist['count'] == 4 and dist['total'] == 2
    summary = await read(distribution=True, summary_only=True, page_size=1)
    assert summary['count'] == 4 and summary['total'] == 2
    assert 'orders' not in summary['items'][0]
    for row in dist['items']:
        for i, order in enumerate(row['orders'], 1):
            detail = await read_orders(session, None, None, i, None, owner_ids=None, sort='newest',
                shipped_only=True, distribution=True, detail_code=row['code'] or '', page_size=1)
            assert detail == dict(items=[order], total=len(row['orders']))
    assert (await read('CYJ2', distribution=True, detail_code=''))['total'] == 0
    assert {str(r['order_id']) for r in (await read(business_only=True))['items']} == {'3'}
    group = (await read('CYJ2', distribution=True))['items'][0]
    assert {r['id']:r['batches'] for r in group['orders']} == {'1':2,'2':1,'4':1}
    assert Decimal(group['net']) == 300 and group['gross'] is None

    assert next(g for g in dist['items'] if not g['code'])['orders'][0]['id'] == '5'
    tomorrow = DAY8.date() + timedelta(days=1)
    later = await read_orders(session, tomorrow, tomorrow, 1, None, owner_ids=None, sort='newest',
                              shipped_only=True, distribution=True)
    assert later['count'] == 0
    async def all_dates(term=None, **kw):
        return await read_orders(session, None, None, 1, term, owner_ids=None, sort='newest',
                                 shipped_only=True, **kw)
    assert (await all_dates(distribution=True))['count'] == 4
    assert (await all_dates('CYJ2', distribution=True))['count'] == 3
    assert (await all_dates('3', business_only=True))['total'] == 1
    assert (await all_dates('999999', business_only=True))['total'] == 0
    await upsert_shipment(session, dict(outbound(7, 40), o_id=2, order_type='供销Plus',
                                      drp_co_id_from='999'), now=NOW)
    db.commit()
    conflict = await read(distribution=True)
    assert {o['id'] for g in conflict['items'] if not g['code'] for o in g['orders']} == {'2', '5'}
    assert (await read('123', distribution=True))['count'] == 2


@pytest.mark.anyio
async def test_monthly_supply_with_and_without_order_snapshot(board):
    from app.modules.order.jst_order_store import JstOrder, read_orders
    from app.modules.shipment.model import JstDrpPartner
    db, session = board
    for model in (JstFreightBill, JstOrder, JstDrpPartner):
        model.__table__.create(db.get_bind(), checkfirst=True)
    for i in range(1, 10):
        if i > 2:
            db.add(JstOrder(order_id=i, ordered_at=NOW, synced_at=NOW,
                payload={'amount': '100', 'channel': '供销分销' if i < 9 else '线下批发'}))
        await upsert_shipment(session, dict(outbound(i, 40), labels='月结（业务用）',
            order_type='普通订单,供销Plus' if i < 9 else '普通订单'), now=NOW)
    db.commit()
    async def read(**kw):
        return await read_orders(session, DAY8.date(), DAY8.date(), 1, None,
                                 owner_ids=None, sort='newest', shipped_only=True, **kw)
    assert {int(r['order_id']) for r in (await read(business_only=True))['items']} == {9}
    dist = await read(distribution=True)
    assert dist['count'] == 8
    assert {int(o['id']) for g in dist['items'] for o in g['orders']} == set(range(1, 9))


def test_zero_sale_cost_recheck_is_scoped():
    from app.modules.shipment.outbound_cost import fill_missing, needs_cost
    zero, latest = outbound(1, 0), outbound(1, 32.1)
    assert needs_cost(zero)
    assert fill_missing(zero, latest, recheck_zero=True)["items"][0]["cost_price"] == 32.1
    assert fill_missing(latest, zero, recheck_zero=True) == latest
    assert fill_missing(zero, outbound(2, 44), recheck_zero=True) == zero
    zero["items"][0]["sale_amount"] = 0
    assert not needs_cost(zero)
    assert fill_missing(zero, latest, recheck_zero=True) == zero


@pytest.mark.anyio
async def test_order_cost_template_then_page_only_for_missing(board, monkeypatch, tmp_path):
    from contextlib import asynccontextmanager, contextmanager
    from pathlib import Path
    from openpyxl import Workbook
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.outbound_cost import web_totals
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'ops/jst_paid'))
    from check_cost import refresh_costs
    from cost_export import FIELDS, export_totals, eligible_cny_orders
    monkeypatch.setattr("check_cost.PROFILE_LOCK", tmp_path / "SingletonLock")
    from app.modules.order.jst_order_store import JstOrder
    db, session = board
    source = [outbound(i, 0) for i in [1, 2, 3]]
    for row in source:
        await upsert_shipment(session, row, now=NOW)
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    calls = []

    async def api(params):
        calls.append(params["io_ids"])
        return dict(page=1, has_next=False, records=[outbound(i, 30 if i==3 else None) for i in params["io_ids"]])

    path = tmp_path / "orders.xlsx"
    first = source[0]
    line = first["items"][0]
    entry = [1, first["shop_id"], 100, "CNY", line["sku_id"], line["qty"], line["sale_amount"], 32.1]

    def save(*rows):
        book = Workbook()
        book.active.append(FIELDS)
        for values in rows:
            book.active.append(values)
        book.save(path)
        book.close()

    expected = {1: (1, "digest", Decimal(100))}
    save([*entry[:3], None, *entry[4:]])
    assert not export_totals(path, expected, [{**first, "currency": ""}])
    assert export_totals(path, expected, [{**first, "currency": "CNY"}])[1] == Decimal("32.1") * Decimal(str(line["qty"]))
    with pytest.raises(ValueError):
        export_totals(path, expected, [{**first, "currency": "USD"}])
    order = JstOrder(order_id=1, ordered_at=NOW, synced_at=NOW, payload=dict(amount=99, unsupported_currency=False))
    db.add(order)
    db.commit()
    assert not await eligible_cny_orders(session, expected)
    order.payload = dict(amount=100, unsupported_currency=False)
    db.commit()
    assert await eligible_cny_orders(session, expected) == {1}
    save(entry, entry)
    assert not export_totals(path, expected, source)
    save([*entry[:2], 99, *entry[3:]])
    assert not export_totals(path, expected, source)
    save([*entry[:3], "USD", *entry[4:]])
    with pytest.raises(ValueError):
        export_totals(path, expected, source)

    @contextmanager
    def export(ids):
        calls.append(ids)
        save([*entry[:3], None, *entry[4:]])
        yield path

    def page(ids):
        calls.append(ids)
        return [["2", "55(100-40-5)"]]

    for _ in range(2):
        await refresh_costs(factory, DAY8.date(), NOW.date(), lambda **kw: None,
                            reader=api, export_reader=export, web=page)
    assert calls == [[1, 2, 3], [1, 2], [2]]
    ship = db.query(JstShipment).filter_by(io_id=1).one()
    assert (await web_totals(session, [ship]))[ship.id] == Decimal("32.1") * Decimal(str(line["qty"]))


@pytest.mark.anyio
async def test_margin_delay_and_cost_retry_use_beijing_dates(board, monkeypatch):
    from datetime import date
    from app.modules.shipment.model import JstShipment
    from app.modules.analytics.customer_margin import shipment_costs
    from app.modules.shipment.outbound_cost import closed_day
    db, session = board
    from app.modules.shipment.model import JstFreightBill
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    await upsert_shipment(session, outbound(1, 20), now=NOW)
    db.commit()
    ship = db.query(JstShipment).one()
    monkeypatch.setattr("app.core.timebase.today_business", lambda: date(2026, 12, 8))
    assert not closed_day(ship)
    assert (await shipment_costs(session, [ship]))[0][ship.id] is None
    monkeypatch.setattr("app.core.timebase.today_business", lambda: date(2026, 12, 9))
    assert closed_day(ship)
    assert (await shipment_costs(session, [ship]))[0][ship.id] == 40
    calls = []
    async def reader(params):
        calls.extend(params["io_ids"])
        return dict(page=1, has_next=False, records=[outbound(2, 30)])
    rows = [outbound(2, None), dict(outbound(3, None), io_date="2026-12-09 00:00:00")]
    await retry_missing(rows, reader, set(), before=date(2026, 12, 9))
    assert calls == [2]


@pytest.mark.anyio
@pytest.mark.parametrize("change,expected", [
    ({}, 60), ({"conflicting_web": True}, None), ({"paid_amount": "1"}, 40), ({"amount": "1"}, 40),
    ({"paid_amount": None}, 40), ({"service_case_id": "2"}, 40),
    ({"status": "Cancelled"}, 40), ({"unsupported_currency": True}, 40),
    ({"payment_conflict": True}, 40), ({"service_parent_id": None}, 40),
])
async def test_chained_free_service(board, monkeypatch, change, expected):
    from app.modules.analytics.customer_margin import shipment_costs
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.shipment.model import JstShipment
    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    monkeypatch.setattr("app.core.timebase.today_business", lambda: DAY8.date() + timedelta(days=2))
    for idx in (1, 2, 3):
        data = outbound(idx, 10)
        payload = dict(status="Sent", amount="100")
        if idx > 1:
            data["order_type"] = "补发订单,供销Plus"
            payload.update(order_type=data["order_type"], service_parent_id=str(idx-1),
                           service_case_id=str(idx), paid_amount="0", amount="0")
        if idx == 3:
            payload.update(change)
        db.add(JstOrder(order_id=idx, ordered_at=DAY8, synced_at=DAY8, payload=payload))
        await upsert_shipment(session, data, now=DAY8)
    db.commit()
    parent = db.query(JstShipment).filter_by(io_id=1).one()
    if change.get("conflicting_web"):
        child = db.query(JstShipment).filter_by(io_id=2).one()
        async def conflict(session, ships):
            return {child.id: Decimal("0.22")}
        monkeypatch.setattr("app.modules.analytics.return_cost.actual_web_totals", conflict)
    for _ in range(2):
        links = {}
        costs, _, _ = await shipment_costs(session, [parent], service_links=links)
        assert costs[parent.id] == expected
        assert len(links[parent.id]) == (2 if expected is None else expected // 20 - 1)


@pytest.mark.anyio
async def test_customer_transaction_prices_dedup_and_freight_basis(board):
    from app.modules.analytics.customer_orders import customer_transaction_prices
    from app.modules.customer.model import Customer
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.product.model import Product, Sku

    db, session = board
    for model in (Product, Sku, Customer, JstOrder):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add_all([
        Product(id=100, name='测试商品'),
        Sku(id=101, product_id=100, sku_code='SKU-1', name='桶'),
        Customer(id=71, name='分销客户'),
    ])

    def order(oid, price, *, freight='0', items=None, channel='普通订单,供销Plus'):
        db.add(JstOrder(
            order_id=oid, ordered_at=NOW, synced_at=NOW,
            payload={
                'shop_id': '1001', 'status': 'Sent', 'currency': 'CNY',
                'amount': '100', 'freight': freight,
                'items': items if items is not None else [
                    {'sku': 'SKU-1', 'price': price, 'quantity': 1}],
            },
        ))
        return oid, channel, freight

    specs = [
        order(1, '50'),
        order(2, '50'),
        order(3, '50', freight='10'),
        order(4, '55'),
        order(5, '0', items=[
            {'sku': 'SKU-1', 'price': '50', 'quantity': 1, 'gift': True},
            {'sku': 'SKU-2', 'price': '20', 'quantity': 1, 'bundle': 'B1'},
        ]),
        order(6, '99', channel='普通订单'),
    ]
    for idx, (_oid, order_type, freight) in enumerate(specs, 1):
        data = dict(outbound(idx, 40), order_type=order_type, freight=freight)
        if idx == 2:
            data['created'] = '2026-12-09 10:00:00'
            data['io_date'] = '2026-12-09 10:00:00'
        ship, _ = await upsert_shipment(session, data, now=NOW)
        ship.customer_id = 71
    db.commit()

    result = await customer_transaction_prices(
        session, customer_id=71,
        user=SimpleNamespace(data_scope='all', id=1, has=lambda k: True),
    )
    assert {r['sku_code'] for r in result['items']} == {'SKU-1'}
    assert len(result['items']) == 3
    sku = next(r for r in result['items']
               if r['unit_price'] == '50' and r['freight_basis'] == 'included')
    assert sku['sku_id'] == 101 and sku['sku_name'] == '桶'
    assert sku['count'] == 2 and sku['last_date'] == '2026-12-09'
    assert sku['last_order_id'] == '2'
    assert [o['id'] for o in sku['orders']] == ['2', '1']
    assert not any(r['freight_basis'] == 'unknown' for r in result['items'])

    extra = next(r for r in result['items'] if r['freight_basis'] == 'extra')
    assert extra['unit_price'] == '50' and extra['extra_freight'] == '10'
    assert extra['count'] == 1 and extra['last_order_id'] == '3'
    high = next(r for r in result['items'] if r['unit_price'] == '55')
    assert high['count'] == 1 and high['last_order_id'] == '4'
    assert result['order_count'] == 4
    summary = await customer_transaction_prices(
        session, customer_id=71, user=SimpleNamespace(data_scope='all', id=1, has=lambda k: True),
        summary_only=True,
    )
    assert summary['items'] == [
        {k: v for k, v in item.items() if k not in ('orders', 'last_order_id')}
        for item in result['items']
    ]


@pytest.mark.anyio
async def test_customer_order_combo_prices_and_sale_items(board):
    from app.modules.customer.model import Customer
    from app.modules.order.jst_order_store import JstOrder
    from app.modules.product.model import Product, Sku
    from app.modules.quote.model import Quote, QuoteVersion, QuoteItem

    db, session = board
    for model in (Customer, Product, Sku, JstFreightBill, JstOrder, Quote, QuoteVersion, QuoteItem):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Customer(id=75, name='组合装分销客户'))
    db.add(JstOrder(order_id=11, ordered_at=NOW, synced_at=NOW, payload={
        'amount': '50.7', 'channel': '供销分销', 'status': 'Sent', 'currency': 'CNY',
        'fulfillment_lines': [{'sku': '99COMBO-1', 'quantity': '1', 'type': 'combine'}],
        'items': [{'sku': '99COMBO-1', 'name': '组合浴桶', 'price': '50.7', 'quantity': '1'}],
    }))
    db.add(JstOrder(order_id=12, ordered_at=NOW, synced_at=NOW, payload={
        'amount': '60', 'channel': '供销分销', 'status': 'Sent', 'currency': 'CNY',
        'items': [
            {'sku': '99COMBO-2', 'name': '组合浴桶含配件', 'price': '60', 'quantity': '0'},
            {'sku': 'SKU-1', 'name': '桶', 'price': '30', 'quantity': '1', 'bundle': '99COMBO-2'},
            {'sku': 'SKU-2', 'name': '盖', 'price': '30', 'quantity': '1', 'bundle': '99COMBO-2'},
        ],
    }))
    for idx, oid in ((1, 11), (2, 12)):
        ship, _ = await upsert_shipment(session, dict(
            outbound(idx, 40), o_id=oid, order_type='普通订单,供销Plus',
            items=[
                {'ioi_id': idx * 10 + 1, 'sku_id': 'SKU-1', 'name': '桶',
                 'qty': '1', 'sale_price': '30', 'sale_amount': '30'},
                {'ioi_id': idx * 10 + 2, 'sku_id': 'SKU-2', 'name': '盖',
                 'qty': '1', 'sale_price': '30', 'sale_amount': '30'},
            ],
        ), now=NOW)
        ship.customer_id = 75
    db.commit()

    user = SimpleNamespace(data_scope='all', id=1, has=lambda code: code != 'product:view')
    data = await margin_report(session, date_from=DAY8.date(), date_to=DAY8.date(),
                               user=user, customer_id=75, order_view=True)
    orders = {o['id']: o for o in data['orders']}
    assert orders['11']['sale_items'] == [
        {'code': '99COMBO-1', 'name': '组合浴桶', 'qty': '1', 'price': '50.7', 'combo': True}
    ]
    assert all(p['price'] is None for p in orders['11']['products'])
    assert {p['code']: p['price'] for p in orders['12']['products']} == {'SKU-1': '30', 'SKU-2': '30'}
    assert orders['12']['sale_items'] == [
        {'code': '99COMBO-2', 'name': '组合浴桶含配件', 'qty': '1', 'price': '60', 'combo': True}
    ]
