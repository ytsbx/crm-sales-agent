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
async def test_supply_paid_uses_first_created_batch_not_first_actual_outbound(board):
    db, session = board
    db.add(JstOrder(order_id=100, ordered_at=DAY8, synced_at=NOW,
                    payload={'channel': '供销分销', 'paid_amount': '91'}))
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
@pytest.mark.parametrize("original_paid", ["118", None])
async def test_supply_split_counts_original_paid_only_on_first_effective_batch(board, original_paid):
    db, session = board
    db.add_all([
        JstOrder(order_id=100, ordered_at=DAY8, synced_at=NOW,
                 payload={"channel": "供销分销", "paid_amount": original_paid}),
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
    assert Decimal(first["total_goods_amount"]) == Decimal(original_paid or "0")
    assert Decimal(later["total_goods_amount"]) == 0
    first_bucket, = first["items"]
    later_bucket, = later["items"]
    assert first_bucket["no_price_count"] == (original_paid is None)
    assert later_bucket["no_price_count"] == 0
    detail = await svc.board_shipments(session, user=viewer(), start=DAY9, view="amount",
                                       entry="unassigned", supply_only=True, page=1)
    assert detail["items"][0]["later_batch"]
    assert detail["items"][0]["counted_amount"] is None

    await svc.upsert_shipment(session, row(1, o_id=101, order_type="普通订单,供销Plus", status="Cancelled",
                                          created="2026-12-08 10:00:00"), now=NOW)
    corrected = (await svc.daily_board(session, start=DAY9, end=DAY9 + timedelta(days=1)))["supply"]
    assert Decimal(corrected["total_goods_amount"]) == Decimal(original_paid or "0")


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
