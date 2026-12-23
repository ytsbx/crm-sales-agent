"""建单归日、确认不迁日、取消回扫及历史补取的隔离回归。"""
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.core.deps import CurrentUser
from app.core.errors import AppError
from app.modules.order.jst_order_store import JstOrder
from app.modules.shipment import service as svc
from app.modules.shipment.jst_outbound_read import parse_page
from app.modules.shipment.model import JstShipment
from app.modules.user.model import User
from scripts.backfill_shipment_created import apply_plan, build_plan
from test_shipment_board import board, _seed, row, DAY8, DAY9, NOW


def viewer():
    return CurrentUser(User(id=99, username='admin', name='管理员'), {'customer:view'}, [], 'all')


@pytest.mark.anyio
async def test_confirming_next_day_keeps_all_rankings_and_drill_on_created_day(board):
    db, session = board
    for number, state in [(1, 'WaitConfirm'), (2, 'OuterConfirming'), (3, 'Archive')]:
        await _seed(db, session, number, status=state, created='2026-12-08 23:59:59',
                    io_date='2026-12-09 10:00:00')
    before = await svc.daily_board(session, start=DAY8, end=DAY9, ranking_user=viewer())
    assert before['shipment_count'] == 3
    assert before['total_goods_amount'] == '300.0000'
    assert sum(Decimal(x['qty']) for x in before['rankings']['products']) == 6
    await svc.upsert_shipment(session, row(1, status='Confirmed', created='2026-12-08 23:59:59',
                                          io_date='2026-12-09 11:00:00'), now=NOW)
    for view, entry in [('count', 'unassigned'), ('amount', 'unassigned'),
                        ('customers', 'unassigned'), ('products', 'SKU-1')]:
        detail = await svc.board_shipments(session, user=viewer(), start=DAY8, view=view,
                                           entry=entry, supply_only=False, page=1)
        assert detail['total'] == 3
        assert {r['io_id'] for r in detail['items']} == {1, 2, 3}
        assert all(r['source_created_at'] == '2026-12-08 23:59:59' for r in detail['items'])
    later = await svc.daily_board(session, start=DAY9, end=DAY9 + timedelta(days=1))
    assert later['shipment_count'] == 0


@pytest.mark.anyio
@pytest.mark.parametrize('status', ['Delete', 'Cancelled', 'SentCancelled'])
async def test_rescan_void_removes_from_original_created_day(board, status):
    db, session = board
    await _seed(db, session, 1, status='WaitConfirm')
    await svc.upsert_shipment(session, row(1, status=status, io_date='2026-12-09 11:00:00',
                                          created='2026-12-08 10:00:00'), now=NOW)
    result = await svc.daily_board(session, start=DAY8, end=DAY9, ranking_user=viewer())
    assert result['shipment_count'] == 0
    assert result['rankings']['products'] == []


@pytest.mark.anyio
async def test_supply_due_uses_first_created_batch_not_first_actual_outbound(board):
    db, session = board
    db.add(JstOrder(order_id=100, ordered_at=DAY8, synced_at=NOW,
                    payload={'channel': '供销分销', 'paid_amount': '12998.70', 'amount': '91'}))
    db.commit()
    for number, created, outbound in [(1, '2026-12-08 10:00:00', '2026-12-10 10:00:00'),
                                     (2, '2026-12-09 10:00:00', '2026-12-09 10:00:00')]:
        await _seed(db, session, number, o_id=100, order_type='普通订单,供销Plus',
                    created=created, io_date=outbound)
    first = await svc.daily_board(session, start=DAY8, end=DAY9)
    later = await svc.daily_board(session, start=DAY9, end=DAY9 + timedelta(days=1))
    assert Decimal(first['supply']['total_goods_amount']) == 91
    assert Decimal(later['supply']['total_goods_amount']) == 0


@pytest.mark.anyio
@pytest.mark.parametrize("original_due", ["118", None])
async def test_supply_split_counts_original_due_only_on_first_effective_batch(board, original_due):
    db, session = board
    db.add_all([
        JstOrder(order_id=100, ordered_at=DAY8, synced_at=NOW,
                 payload={"channel": "供销分销", "amount": original_due, "paid_amount": "12998.70"}),
        *[
            JstOrder(order_id=oid, ordered_at=DAY8, synced_at=NOW,
                     payload={"channel": "供销分销", "original_order_id": 100, "paid_amount": "118"})
            for oid in (101, 102)
        ],
    ])
    db.commit()
    await _seed(db, session, 1, o_id=101, order_type="普通订单,供销Plus",
                created="2026-12-08 10:00:00", io_date="2026-12-10 10:00:00")
    await _seed(db, session, 2, o_id=102, order_type="普通订单,供销Plus",
                created="2026-12-09 10:00:00", io_date="2026-12-09 10:00:00")

    first = (await svc.daily_board(session, start=DAY8, end=DAY9))["supply"]
    later = (await svc.daily_board(session, start=DAY9, end=DAY9 + timedelta(days=1)))["supply"]
    assert first["shipment_count"] == later["shipment_count"] == 1
    assert Decimal(first["total_goods_amount"]) == Decimal(original_due or "0")
    assert Decimal(later["total_goods_amount"]) == 0
    first_bucket, = first["items"]
    later_bucket, = later["items"]
    assert first_bucket["no_price_count"] == (original_due is None)
    assert later_bucket["no_price_count"] == 0
    detail = await svc.board_shipments(session, user=viewer(), start=DAY9, view="amount",
                                       entry="unassigned", supply_only=True, page=1)
    assert detail["items"][0]["later_batch"]
    assert detail["items"][0]["counted_amount"] is None

    await svc.upsert_shipment(session, row(1, o_id=101, order_type="普通订单,供销Plus", status="Cancelled",
                                          created="2026-12-08 10:00:00"), now=NOW)
    corrected = (await svc.daily_board(session, start=DAY9, end=DAY9 + timedelta(days=1)))["supply"]
    assert Decimal(corrected["total_goods_amount"]) == Decimal(original_due or "0")


@pytest.mark.anyio
async def test_missing_legacy_creation_is_explicit_and_backfill_preserves_business_data(board):
    db, session = board
    shipment = await _seed(db, session, 1)
    shipment.raw = {k: v for k, v in shipment.raw.items() if k != 'created'}
    db.commit()
    await _seed(db, session, 2, created='2026-12-08 10:00:00')
    result = await svc.daily_board(session, start=DAY8, end=DAY9)
    assert result['missing_created_count'] == 1 and result['shipment_count'] == 1
    detail = await svc.board_shipments(session, user=viewer(), start=DAY8, view='count',
                                       entry='unassigned', supply_only=False, page=1)
    assert detail['missing_created_count'] == 1 and detail['total'] == 1
    scoped = CurrentUser(User(id=99, username='sales', name='业务员'), {'order:view'}, [], 'self')
    assert (await svc.daily_board(session, start=DAY8, end=DAY9, ranking_user=scoped))['missing_created_count'] == 0
    original_status, original_io_date = shipment.status, shipment.io_date
    async def reader(params):
        assert params == {'page_index': 1, 'io_ids': [1]}
        return {'page': 1, 'has_next': False,
                'records': [{'io_id': 1, 'created': '2026-12-08 09:00:00', 'status': 'Cancelled'}]}
    plan, unresolved = await build_plan([{'id': shipment.id, 'io_id': 1, 'raw': shipment.raw,
                                         'status': shipment.status}], reader)
    assert unresolved == [] and 'created' not in shipment.raw  # dry-run does not write
    await apply_plan(session, plan)
    assert shipment.status == original_status and shipment.io_date == original_io_date
    restored = await svc.daily_board(session, start=DAY8, end=DAY9)
    assert restored['shipment_count'] == 2 and restored['missing_created_count'] == 0
    with pytest.raises(ValueError, match='已变化'):
        await apply_plan(session, plan)


@pytest.mark.anyio
async def test_older_reader_cannot_erase_source_created_time(board):
    db, session = board
    await _seed(db, session, 1)
    value = row(1, status='Confirmed', io_date='2026-12-09 11:00:00')
    value.pop('created')
    await svc.upsert_shipment(session, value, now=NOW)
    saved = db.scalar(select(JstShipment).where(JstShipment.io_id == 1))
    assert saved.raw['created'] == '2026-12-08 10:00:00'


@pytest.mark.anyio
async def test_created_day_boundaries_and_related_claim_candidates(board):
    db, session = board
    anchor = await _seed(db, session, 1, buyer_id='same', created='2026-12-08 00:00:00',
                         io_date='2026-12-09 10:00:00')
    await _seed(db, session, 2, buyer_id='same', created='2026-12-08 23:59:59',
                io_date='2026-12-09 10:00:00')
    await _seed(db, session, 3, buyer_id='same', created='2026-12-09 00:00:00',
                io_date='2026-12-08 10:00:00')
    # The same Beijing business day expressed in UTC must select the same rows.
    from datetime import timezone
    result = await svc.daily_board(session, start=DAY8.astimezone(timezone.utc),
                                   end=DAY9.astimezone(timezone.utc))
    assert result['shipment_count'] == 2
    candidates = await svc.related_unattributed(session, shipment_id=anchor.id,
                                                day_start=DAY8, by_created=True)
    assert {r['shipment_id'] for r in candidates['items']} == {
        db.scalar(select(JstShipment.id).where(JstShipment.io_id == 2))}


@pytest.mark.anyio
async def test_backfill_refuses_incomplete_pagination_and_reports_missing_dates():
    records = [{'id': 1, 'io_id': 10, 'raw': {}, 'status': 'WaitConfirm'}]
    async def incomplete(params):
        return {'page': 1, 'has_next': True, 'records': []}
    with pytest.raises(ValueError, match='分页不完整'):
        await build_plan(records, incomplete)
    async def missing(params):
        return {'page': 1, 'has_next': False, 'records': [{'io_id': 10}]}
    plan, unresolved = await build_plan(records, missing)
    assert plan == [] and unresolved == [{'io_id': 10, 'status': 'WaitConfirm'}]


@pytest.mark.anyio
async def test_customer_permission_denial_precedes_backfill_readiness(board):
    db, session = board
    shipment = await _seed(db, session, 1)
    shipment.raw = {}
    db.commit()
    restricted = CurrentUser(User(id=99, username='viewer', name='查看者'), {'order:view'}, [], 'all')
    with pytest.raises(AppError) as denied:
        await svc.board_shipments(session, user=restricted, start=DAY8, view='customers',
                                  entry='unassigned', supply_only=False, page=1)
    assert denied.value.http_status == 403


def test_outbound_reader_keeps_source_creation_time():
    result = parse_page({'data': {'page_index': 1, 'has_next': False, 'datas': [
        {'io_id': 1, 'created': '2026-12-08 09:00:00', 'io_date': '2026-12-09 10:00:00', 'items': []},
    ]}}, 1)
    assert result['records'][0]['created'] == '2026-12-08 09:00:00'


@pytest.mark.anyio
async def test_replacement_links_and_net_sales(board):
    from app.modules.order.jst_order_read import parse_page
    from app.modules.order.jst_order_store import import_shipped_orders
    from app.modules.order.jst_after_sales import service_orders

    db, session = board
    orders = []
    for oid, kind, owner in [(7147296, "普通订单", 2), (7171343, "换货订单", 2), (7152104, "补发订单", 3)]:
        await _seed(db, session, oid, o_id=oid, owner=owner, pay_amount="118",
                    order_type=kind if oid != 7171343 else "普通订单")
        orders.append(dict(o_id=oid, shop_id=1001, type=kind, order_date="2026-12-08 10:00:00",
                           link_o_id=7147296, as_id=oid+100, status="Sent", pay_amount=118))
    await _seed(db, session, 999, o_id=7171343, owner=2, order_type="换货订单")
    records = parse_page(dict(code=0, page_index=1, has_next=False, orders=orders), 1)["items"]
    for _ in range(2):
        await import_shipped_orders(session, records, captured_at=NOW, offline_shop_ids={"1001"})
        db.commit()
    parent, children = await service_orders(session, {7147296}, None)
    assert parent is None and len(children) == 2
    assert (await service_orders(session, {7171343}, None))[0]["original_id"] == "7147296"
    assert (await service_orders(session, {7152104}, [3])) == (None, [])
    visible = (await service_orders(session, {7147296}, [2]))[1]
    assert len(visible) == 1 and set(visible[0]["slips"]) == {"7171343", "999"}
    result = await svc.daily_board(session, start=DAY8, end=DAY9, ranking_user=viewer())
    assert result["shipment_count"] == 1 and Decimal(result["total_goods_amount"]) == 118


@pytest.mark.anyio
async def test_final_due_not_payment_and_confirmed_refund_once_across_months(board):
    from app.modules.analytics.service import monthly_jst_orders
    from app.modules.order.jst_after_sales import import_after_sales
    db, session = board
    for oid, due, paid in [(100, "36.50", "12998.70"), (200, "15960", "25560")]:
        db.add(JstOrder(order_id=oid, ordered_at=DAY8, synced_at=NOW,
                        payload={"amount": due, "paid_amount": paid}))
        for offset in (0, 1):
            await _seed(db, session, oid+offset, o_id=oid, pay_amount="38",
                        order_type="普通订单,供销Plus" if oid == 100 else "普通订单")
    db.commit()
    for _ in range(2):
        await import_after_sales(session, [
            {"case_id": str(i), "order_id": "100", "status": status,
             "type": "仅退款", "refund_amount": "5.00"}
            for i, status in enumerate(("Confirmed", "WaitConfirm", "Cancelled"), 1)
        ], captured_at=NOW+timedelta(days=35))
    db.commit()
    daily = await svc.daily_board(session, start=DAY8, end=DAY9)
    assert Decimal(daily["total_goods_amount"]) == 15960
    assert Decimal(daily["supply"]["total_goods_amount"]) == Decimal("31.50")
    month = await monthly_jst_orders(session, DAY8, DAY9, None, include_paid=True)
    assert Decimal(str(month["amount"])) == Decimal("15991.50")
    assert month["paid"] == Decimal("38558.70")


@pytest.mark.anyio
async def test_first_claim_required_even_for_unique_buyer_and_distributor_names(board):
    from app.modules.customer.model import Customer
    from app.modules.shipment.model import JstDrpPartner, JstBuyerLink, JstDrpLink
    db, session = board
    db.add_all([Customer(id=21, name="木棉"), Customer(id=22, name="测试采购公司"),
                Customer(id=23, name="甲公司"), Customer(id=24, name="乙公司", short_name="甲公司"),
                Customer(id=25, name="已删除", deleted_at=NOW),
                JstDrpPartner(drp_co_id="765", name="测试采购公司")])
    db.commit()
    for index, name in enumerate((None, "甲公司", "已删除", "测试采购公司"), 1):
        s = await _seed(db, session, index, shop_name="线下批发-木棉（Sally）", shop_buyer_id=name)
        assert s.customer_id is None and s.attribution_basis is None
    supply = await _seed(db, session, 5, order_type="普通订单,供销Plus",
                         drp_co_id_from="765", shop_buyer_id="木棉")
    assert (supply.customer_id, supply.attribution_basis) == (None, None)
    db.add(JstBuyerLink(shop_id="1001", buyer_id="1346530", customer_id=21))
    db.commit()
    linked = await _seed(db, session, 6, shop_buyer_id="测试采购公司")
    assert (linked.customer_id, linked.attribution_basis) == (21, "buyer_link")
    # 终端买家已绑定也不能替分销商决定归属。
    pending = await _seed(db, session, 7, order_type="普通订单,供销Plus", drp_co_id_from="765")
    assert pending.customer_id is None
    db.add(JstDrpLink(drp_co_id="765", customer_id=23, confirmed_by=1))
    db.commit()
    bound = await _seed(db, session, 8, order_type="普通订单,供销Plus", drp_co_id_from="765")
    assert (bound.customer_id, bound.attribution_basis) == (23, "drp_link")


@pytest.mark.anyio
async def test_margin_same_confirmed_refund_as_board_and_scope(board):
    from types import SimpleNamespace
    from app.modules.analytics.customer_margin import margin_report
    from app.modules.order.jst_after_sales import import_after_sales
    from app.modules.product.model import Sku
    from app.modules.pricing.model import ProductCost
    from app.modules.shipment.model import JstFreightBill
    db, session = board
    for model in (Sku, ProductCost, JstFreightBill):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Sku(id=5, product_id=1, sku_code="SKU-1"))
    db.add(ProductCost(sku_id=5, factory_cost=10, effective_from=DAY8.date(), effective_to=DAY8.date()))
    db.add(ProductCost(sku_id=5, factory_cost=15, effective_from=DAY9.date()))
    db.add(JstFreightBill(io_id=10, o_id=100, shop_id="1001", tracking="track",
                           amount=5, checked_at=NOW, shipped_on=DAY9.date()))
    await _seed(db, session, 10, owner=8, o_id=100, l_id="track",
                items=[dict(row(10)["items"][0], cost_price="10")],
                created="2026-12-08 23:59:59", io_date="2026-12-09 08:00:00")
    await _seed(db, session, 11, owner=9, o_id=101)
    await import_after_sales(session, [{"case_id":"33", "order_id":"100", "type":"仅退款",
        "refund_amount":"7", "status":"Confirmed"}], captured_at=NOW+timedelta(days=35))
    db.commit()
    async def check(day, uid):
        return await margin_report(session, date_from=day.date(), date_to=day.date(),
                                   user=SimpleNamespace(data_scope="self", id=uid))
    result = await check(DAY8, 8)
    assert result["shipment_count"] == 1 and result["refund_total"] == 7
    for key in ("by_customer", "by_owner", "by_shipment"):
        assert result[key][0]["gross"] == 68 and result[key][0]["refund"] == 7
    assert (await check(DAY9, 8))["shipment_count"] == 0
    assert (await check(DAY8, 9))["by_owner"][0]["gross"] is None

    async def both_days():
        return await margin_report(session, date_from=DAY8.date(), date_to=DAY9.date(),
                                   user=SimpleNamespace(data_scope="self", id=8))
    assert (await both_days())["by_owner"][0]["gross"] == 68
    from app.modules.order.jst_order_store import JstOrder
    db.add(JstOrder(order_id=100, ordered_at=DAY8, synced_at=NOW,
                    payload={"status": "Sent", "amount": "100"}))
    await _seed(db, session, 12, owner=8, o_id=100,
                items=[dict(row(12)["items"][0], cost_price="15")],
                created="2026-12-09 00:00:00", io_date="2026-12-09 12:00:00")
    combined = await both_days()
    assert {r["name"]: r["cost"] for r in combined["by_shipment"]} == {"10": 20, "12": 30}
    assert combined["by_owner"][0]["sales"] == 100
    assert combined["by_owner"][0]["gross"] is None


@pytest.mark.anyio
async def test_customer_contribution_uses_net_original_order_and_scope(board):
    from app.modules.analytics.customer_margin import margin_report
    from app.modules.customer.model import Customer, CustomerFollower
    from app.modules.order.jst_after_sales import import_after_sales
    from app.modules.shipment.model import JstFreightBill

    db, session = board
    for model in (CustomerFollower, JstFreightBill):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add_all([Customer(id=18, name="同名", pool_status="public"), Customer(id=19, name="同名")])
    for oid, due, parent in [(100, 200, None), (101, 200, 100), (102, 50, None),
                             (103, 100, None), (104, 60, None)]:
        payload = {"amount": str(due)}
        if parent:
            payload["original_order_id"] = parent
        db.add(JstOrder(order_id=oid, ordered_at=DAY8, synced_at=NOW, payload=payload))
    db.commit()
    for oid, cid in [(100, 18), (101, 18), (102, 18), (103, 19), (104, None)]:
        ship = await _seed(db, session, oid, owner=8, o_id=oid)
        ship.customer_id = cid
        db.commit()
    refund = dict(case_id="71", order_id="101", type="仅退款", status="Confirmed", refund_amount="10")
    for _ in range(2):
        await import_after_sales(session, [refund], captured_at=NOW+timedelta(days=35))
    db.commit()

    async def run(user):
        report = await margin_report(session, date_from=DAY8.date(), date_to=DAY8.date(), user=user)
        return report["contribution"]

    data = await run(viewer())
    assert Decimal(data["total"]) == 400
    assert Decimal(data["unassigned"]) == 60
    assert [r["customer_id"] for r in data["rows"]] == [18, 19]
    lead = data["rows"][0]
    assert Decimal(lead["net_sales"]) == 240 and Decimal(lead["share"]) == Decimal("0.6")
    assert lead["period_repeats"] == 1 and Decimal(lead["refund_rate"]) == Decimal("0.04")
    assert lead["gross"] is None
    actor = CurrentUser(User(id=8, username="sales", name="成员"), {"customer:view"}, [], "self")
    scoped = await run(actor)
    assert [r["customer_id"] for r in scoped["rows"]] == [18]
    assert Decimal(scoped["restricted"]) == 100
    report = await margin_report(session, date_from=DAY8.date(), date_to=DAY8.date(), user=actor)
    assert [r["sales"] for r in report["by_customer"] if r["name"] == "未归属"] == [60]
    assert [r["sales"] for r in report["by_customer"] if r["name"] == "客户档案不可见"] == [100]
    async def drill(cid, user=actor):
        return await margin_report(session, date_from=DAY8.date(), date_to=DAY8.date(),
                                   user=user, customer_id=cid)

    details = await drill(18)
    assert details["customer"] == {"id": 18, "name": "同名"}
    assert {r["io_id"] for r in details["items"]} == {"100", "101", "102"}
    assert sum(Decimal(r["net_sales"]) for r in details["items"]) == Decimal(lead["net_sales"])
    assert sum(Decimal(r["refund"]) for r in details["items"]) == 10
    assert all(r["gross"] is None for r in details["items"])
    assert (await drill(19, viewer()))["items"][0]["order_id"] == "103"
    for cid in (19, 98765):
        with pytest.raises(AppError) as err:
            await drill(cid)
        assert err.value.http_status == 404
    with pytest.raises(AppError):
        await drill(18, CurrentUser(User(id=8, username="sales", name="成员"), set(), [], "self"))
    db.get(JstOrder, 104).payload = {"unsupported_currency": True}
    db.commit()
    partial = await run(viewer())
    assert partial["total"] is None and all(r["share"] is None for r in partial["rows"])


@pytest.mark.anyio
async def test_drill_covers_more_than_fifty_but_not_other_days(board):
    from app.modules.analytics.customer_margin import margin_report
    from app.modules.customer.model import Customer
    from app.modules.shipment.model import JstFreightBill
    db, session = board
    JstFreightBill.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Customer(id=22, name="大客户"))
    for i in range(1, 53):
        ship = await _seed(db, session, i, o_id=1000+i,
                           created="2026-12-09 00:00:00" if i == 52 else "2026-12-08 23:59:59")
        ship.customer_id = 22
    db.commit()
    result = await margin_report(session, date_from=DAY8.date(), date_to=DAY8.date(),
                                 user=viewer(), customer_id=22)
    assert len(result["items"]) == 51
    assert all(r["created"].startswith("2026-12-08") for r in result["items"])


@pytest.mark.anyio
async def test_daily_snapshot_reuses_amounts_and_rechecks_owner(board, monkeypatch):
    from app.modules.analytics import performance_snapshot as snap, service
    from unittest.mock import AsyncMock
    db, session = board
    one = await _seed(db, session, 1, owner=1, created='2026-12-08 10:00:00')
    await _seed(db, session, 2, owner=2, created='2026-12-08 11:00:00')
    expected = await service._performance_totals(session, DAY8, DAY9, None)
    daily = await svc.daily_board(session, start=DAY8, end=DAY9)
    snapshot = await snap.build(session, NOW)
    monkeypatch.setattr(snap, "_current", snapshot)
    monkeypatch.setattr(svc, "_board_amounts", AsyncMock(side_effect=AssertionError("recalculated")))
    assert await service._performance_totals(session, DAY8, DAY9, None) == expected
    assert await svc.daily_board(session, start=DAY8, end=DAY9) == daily
    assert (await service._performance_totals(session, DAY8, DAY9, [1]))["2026-12"]["count"] == 1
    one.sales_owner_id = 2
    db.commit()
    assert not await service._performance_totals(session, DAY8, DAY9, [1])
    assert await service._performance_totals(session, DAY8, DAY9, [2]) == expected
    assert snap.current(DAY8 - timedelta(days=365), DAY9) is None


@pytest.mark.anyio
async def test_board_root_batches_preserve_global_first_and_refund(board, monkeypatch):
    from app.modules.order.jst_after_sales import import_after_sales

    db, session = board
    for oid, payload in [(100, {"amount": "120"}), (101, {"original_order_id": 100}),
                         (102, {"original_order_id": 100}), (200, {"amount": "70"})]:
        db.add(JstOrder(order_id=oid, ordered_at=DAY8, synced_at=NOW, payload=payload))
    db.commit()
    for io, oid, day in [(1, 102, 9), (2, 200, 9), (3, 101, 8)]:
        await _seed(db, session, io, o_id=oid, order_type="普通订单,供销Plus",
                    created=f"2026-12-{day:02} 12:00:00")
    await import_after_sales(session, [dict(case_id="71", order_id="102", type="仅退款",
                                           status="Confirmed", refund_amount="10")], captured_at=NOW)
    db.commit()
    rows = db.scalars(select(JstShipment)).all()
    expected = await svc._board_amounts(session, rows)
    monkeypatch.setattr(svc, "_BOARD_ROOT_BATCH", 1)
    actual = await svc._board_amounts(session, rows[::-1])
    assert actual == expected
    assert sum(actual[0].values()) == 180
    assert sum(actual[2].values()) == 10
    assert sum((await svc._board_amounts(session, [r for r in rows if r.o_id != 101]))[0].values()) == 70


@pytest.mark.anyio
async def test_month_query_stays_within_asyncpg_parameter_budget(board):
    from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg

    db, session = board
    original = session.execute
    sizes = []

    async def check(stmt):
        compiled = stmt.compile(dialect=PGDialect_asyncpg(), compile_kwargs={"render_postcompile": True})
        sizes.append(len(compiled.positiontup))
        assert sizes[-1] <= 32767
        return await original(stmt)

    session.execute = check
    rows = [JstShipment(id=i, o_id=i, order_type="普通订单,供销Plus", status="Confirmed")
            for i in range(1, 23361)]
    assert await svc._board_amounts(session, rows) == ({}, {}, {})
    assert max(sizes) >= len(rows)


@pytest.mark.anyio
async def test_board_interval_inclusive_and_details_paged(board):
    from app.modules.shipment import router

    db, session = board
    for i, created in enumerate(["2026-12-07 23:59:59", "2026-12-08 00:00:00",
                                 "2026-12-09 23:59:59", "2026-12-10 00:00:00"], 1):
        await _seed(db, session, i, created=created, io_date="2026-12-11 11:00:00")
    args = dict(user=viewer(), session=session)
    legacy = await router.daily_board(**args, date="2026-12-08")
    assert legacy["data"]["shipment_count"] == 1
    args.update(day=DAY8.date(), end_day=DAY9.date())
    summary = (await router.daily_board(**args, include_rankings=True))["data"]
    assert summary["shipment_count"] == 2
    details = []
    for page in (1, 2):
        result = (await router.shipment_board_details(**args, view="amount", entry="unassigned",
                  page=page, page_size=1, drp_co_id=None, supply_only=False))["data"]
        assert result["total"] == 2
        details.extend(result["items"])
    assert {int(item["io_id"]) for item in details} == {2, 3}
    assert sum(Decimal(item["counted_amount"]) for item in details) == Decimal(summary["total_goods_amount"])
    with pytest.raises(AppError):
        await router.daily_board(**args, date="2026-12-07")
    with pytest.raises(AppError):
        await router.daily_board(user=viewer(), session=session, day=DAY9.date(), end_day=DAY8.date())


def test_large_board_ranking_uses_single_postgres_bind():
    from unittest.mock import Mock
    from sqlalchemy.dialects.postgresql.asyncpg import PGDialect_asyncpg

    session = Mock()
    session.get_bind.return_value.dialect.name = "postgresql"
    stmt = select(JstShipment.id).where(svc._board_ids(session, JstShipment.id, range(40000)))
    compiled = stmt.compile(dialect=PGDialect_asyncpg(), compile_kwargs={"render_postcompile": True})
    assert "ANY" in str(compiled)
    assert len(compiled.positiontup) == 1


@pytest.mark.anyio
async def test_board_reloads_full_rows_on_snapshot_identity_change(board, monkeypatch):
    from app.modules.analytics import performance_snapshot as snap
    db, session = board
    one = await _seed(db, session, 1, owner=1, created="2026-12-08 10:00:00")
    frozen = await snap.build(session, NOW)
    one.raw = {**one.raw, "created": "2026-12-08 11:00:00"}
    db.commit()
    expected = await svc.daily_board(session, start=DAY8, end=DAY9, ranking_user=viewer())
    frozen.net[one.id] = Decimal("9999999")
    monkeypatch.setattr(snap, "_current", frozen)
    assert await svc.daily_board(session, start=DAY8, end=DAY9, ranking_user=viewer()) == expected


@pytest.mark.anyio
async def test_recent_snapshot_includes_yesterday_at_month_boundary(board, monkeypatch):
    import asyncio
    from app.modules.analytics import performance_snapshot as snap

    db, session = board
    older = await _seed(db, session, 801, created="2026-11-29 23:59:59")
    yesterday = await _seed(db, session, 802, created="2026-11-30 23:59:59")
    today = await _seed(db, session, 803, created="2026-12-01 00:00:00")
    monkeypatch.setattr(snap, "_current", None)
    monkeypatch.setattr(snap, "_recent_ready", asyncio.Event())
    monkeypatch.setattr(snap, "_ready", asyncio.Event())
    monkeypatch.setattr(snap, "_PAGE_SIZE", 1)
    now = NOW.replace(day=1)
    full = await snap.build(session, now, on_recent=snap._publish_recent)
    partial = snap.latest_snapshot()
    assert set(partial.identity) == {yesterday.id, today.id}
    assert set(full.identity) == {older.id, yesterday.id, today.id}
    assert snap.current(full.start, full.end) is None
    await asyncio.wait_for(snap.wait_for_first_build(partial.start, partial.end), 1)
    trend = asyncio.create_task(snap.wait_for_first_build(full.start, full.end))
    await asyncio.sleep(0)
    assert not trend.done()
    snap._current = full
    snap._ready.set()
    await asyncio.wait_for(trend, 1)
    snap._publish_recent(partial)
    assert snap.current(full.start, full.end) is full
