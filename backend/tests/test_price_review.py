from contextlib import asynccontextmanager
from decimal import Decimal

import pytest

from app.modules.analytics.distribution_prices import check_prices, distribution_rates
from app.modules.notification.model import Notification
from app.modules.order.jst_order_store import JstOrder
from app.modules.order.jst_quotes import match_pending
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion
from app.modules.shipment.model import JstShipment
from app.modules.user.model import Permission, Role, User, role_permissions, user_roles
from test_jst_quotes import setup_case, NOW, PAYLOAD
from test_shipment_ledger import ledger


@pytest.mark.anyio
@pytest.mark.parametrize('assigned,access,expected', [
    (True, True, {101, 99}), (True, False, {101}), (False, True, {101}),
])
async def test_approved_low_unit_price_without_quantity_match(ledger, assigned, access, expected):
    db, session = await setup_case(ledger, bound=assigned)
    for table in (Permission.__table__, role_permissions):
        table.create(db.get_bind(), checkfirst=True)
    db.add_all([Role(id=12, code='admin', name='管理员'),
                Role(id=13, code='sales', name='销售', data_scope='all')])
    for uid in (101, 99):
        db.add(User(id=uid, name=str(uid), username=str(uid), password_hash='x'))
    db.flush()
    for uid, role in [(101, 12), (99, 13)]:
        db.execute(user_roles.insert().values(user_id=uid, role_id=role))
    for pid, code in enumerate(['quote:view', 'order:view'] if access else ['quote:view'], 1):
        db.add(Permission(id=pid, code=code, name=code))
        db.flush()
        db.execute(role_permissions.insert().values(role_id=13, permission_id=pid))
    db.get(Quote, 1).status = 'approved'
    v = db.get(QuoteVersion, 12)
    v.approval_status, v.approved_at, v.accepted_at = 'approved', NOW, None
    line = db.query(QuoteItem).filter_by(quote_version_id=12).one()
    line.quantity, line.quoted_price = 2000, 43
    order = db.get(JstOrder, 700)
    order.payload = dict(PAYLOAD, items=[dict(sku='SKU-1', quantity=1, price=p) for p in (40, 43)]
                         + [dict(sku='SKU-1', quantity=1, price=0, gift=True)])
    db.flush()
    await match_pending(session)
    await match_pending(session)
    notices = db.query(Notification).all()
    assert sorted(n.user_id for n in notices) == sorted(expected)
    for n in notices:
        assert n.type == ('jst_price_mismatch' if assigned else 'jst_price_possible')
        assert n.channel == 'inapp'
        assert '报价 ¥43.00，聚水潭 ¥40.00，每件低 ¥3.00' in n.content
        assert '¥0.00' not in n.content and '数量相同' not in n.title
    assert order.quote_version_id is None
    if not assigned:
        assert all(b.customer_id is None for b in db.query(JstShipment))


def test_distribution_each_rate_not_average():
    rates = distribution_rates([dict(sku='X', quantity=1, price=p) for p in (40, 43)]
                               + [dict(sku='X', quantity=1, price=0, gift=True)])
    result = check_prices([({'id':'1'}, {'code':'X','price':None})], {'1'}, {'1':NOW},
                          {'X':[(NOW,None,'Q1',Decimal(43))]}, {'1':rates})
    assert result['checked'] == 2 and result['mismatches'] == 1
    assert result['example']['delta'] == '-3'


@pytest.mark.anyio
async def test_missing_supply_internal_number_only(ledger, monkeypatch):
    from app.modules.order import jst_order_sync as sync
    db, session = await setup_case(ledger)
    batch = db.query(JstShipment).first()
    batch.order_type, batch.o_id, batch.so_id = '普通订单,供销Plus', 999, None
    db.flush()

    @asynccontextmanager
    async def scope():
        yield session

    calls = []
    async def page(params):
        calls.append(params['o_ids'])
        return dict(has_next=False, items=[dict(order_id='999', ordered_at=NOW.isoformat(),
                    order_type=batch.order_type, shop_id='1001', items=[], status='Sent')])

    monkeypatch.setattr(sync, 'SessionLocal', type('Sessions', (), {
        'begin': staticmethod(scope), '__call__': staticmethod(scope)})())
    monkeypatch.setattr(sync, '_supply_cursor', 0)
    monkeypatch.setattr(sync, 'read_page', page)
    assert await sync._fetch_missing_supply({'1001'}) == 1
    assert await sync._fetch_missing_supply({'1001'}) == 0
    assert calls == [[999]]


@pytest.mark.anyio
async def test_missing_supply_falls_back_to_logged_in_browser(ledger, monkeypatch):
    from app.modules.order import jst_order_sync as sync
    db, session = await setup_case(ledger)
    batch = db.query(JstShipment).first()
    batch.order_type, batch.o_id, batch.so_id, batch.buyer_id = (
        '普通订单,供销Plus', 999, '16155521', '60798713')
    db.flush()

    @asynccontextmanager
    async def scope():
        yield session

    calls = []

    async def page(params, **kwargs):
        calls.append((params, kwargs))
        if 'supply_browser_o_ids' in params:
            return {'has_next': False, 'items': [{
                'order_id': '999', 'online_order_no': '16155521', 'ordered_at': NOW.isoformat(),
                'shop': '测试店', 'shop_id': '1001', 'status': 'Sent',
                'order_type': '普通订单,供销Plus', 'labels': '月结（业务用）',
                'amount': '26.5', 'paid_amount': '26.5', 'paid_at': '2026-10-01 15:23:15',
                'freight': '0', 'free_amount': '0', 'items': [], 'unsupported_currency': False,
                'buyer_id': None,
            }]}
        return {'has_next': False, 'items': []}

    monkeypatch.setattr(sync, 'SessionLocal', type('Sessions', (), {
        'begin': staticmethod(scope), '__call__': staticmethod(scope)})())
    monkeypatch.setattr(sync, '_supply_cursor', 0)
    monkeypatch.setattr(sync, 'read_page', page)
    assert await sync._fetch_missing_supply({'1001'}) == 1
    assert calls[0] == ({'so_ids': ['16155521'], 'page_index': 1, 'page_size': 100}, {})
    assert calls[1] == ({'o_ids': [999], 'page_index': 1, 'page_size': 100}, {})
    assert calls[2] == ({'supply_browser_o_ids': [999]}, {'timeout': 50})
    order = db.get(JstOrder, 999)
    assert order.payload['channel'] == '供销分销'
    assert order.payload['monthly_billing'] is True
    assert order.payload['buyer_id'] == 60798713
    assert await sync._fetch_missing_supply({'1001'}) == 0


def _official_supply_row(order_id: str, online_no: str, shop_id: str = '1001'):
    return {
        'order_id': order_id, 'online_order_no': online_no, 'ordered_at': NOW.isoformat(),
        'shop': '测试店', 'shop_id': shop_id, 'status': 'Sent',
        'order_type': '普通订单,供销Plus', 'labels': '月结（业务用）',
        'amount': '26.5', 'paid_amount': '26.5', 'paid_at': '2026-11-01 12:00:00',
        'freight': '0', 'free_amount': '0', 'items': [], 'unsupported_currency': False,
        'buyer_id': None,
    }


@pytest.mark.anyio
async def test_missing_supply_prefers_official_so_ids(ledger, monkeypatch):
    from app.modules.order import jst_order_sync as sync
    db, session = await setup_case(ledger)
    batch = db.query(JstShipment).first()
    batch.order_type, batch.o_id, batch.so_id, batch.buyer_id = (
        '普通订单,供销Plus', 999, '28909237', '60798713')
    db.flush()

    @asynccontextmanager
    async def scope():
        yield session

    calls = []
    async def page(params, **kwargs):
        calls.append((params, kwargs))
        assert 'supply_browser_o_ids' not in params
        return {'has_next': False, 'items': [_official_supply_row('999', '28909237')]}

    monkeypatch.setattr(sync, 'SessionLocal', type('Sessions', (), {
        'begin': staticmethod(scope), '__call__': staticmethod(scope)})())
    monkeypatch.setattr(sync, '_supply_cursor', 0)
    monkeypatch.setattr(sync, 'read_page', page)
    assert await sync._fetch_missing_supply({'1001'}) == 1
    assert calls == [({'so_ids': ['28909237'], 'page_index': 1, 'page_size': 100}, {})]
    order = db.get(JstOrder, 999)
    assert order.payload['channel'] == '供销分销'
    assert order.payload['buyer_id'] == 60798713
    assert order.payload['split_checked'] is True


@pytest.mark.anyio
async def test_missing_supply_browser_only_gets_so_ids_gaps(ledger, monkeypatch):
    from app.modules.order import jst_order_sync as sync
    db, session = await setup_case(ledger)
    first = db.query(JstShipment).first()
    first.order_type, first.o_id, first.so_id, first.buyer_id = (
        '普通订单,供销Plus', 999, '28909237', '60798713')
    db.add(JstShipment(
        io_id=10001, o_id=1000, so_id='28909999', shop_id='1001', status='Confirmed',
        io_date=NOW, order_type='普通订单,供销Plus', buyer_id='60798713'))
    db.flush()

    @asynccontextmanager
    async def scope():
        yield session

    calls = []
    async def page(params, **kwargs):
        calls.append((params, kwargs))
        if 'so_ids' in params:
            assert params['so_ids'] == ['28909237', '28909999']
            return {'has_next': False, 'items': [_official_supply_row('999', '28909237')]}
        if 'supply_browser_o_ids' in params:
            return {'has_next': False, 'items': [_official_supply_row('1000', '28909999')]}
        assert params['o_ids'] == [1000]
        return {'has_next': False, 'items': []}

    monkeypatch.setattr(sync, 'SessionLocal', type('Sessions', (), {
        'begin': staticmethod(scope), '__call__': staticmethod(scope)})())
    monkeypatch.setattr(sync, '_supply_cursor', 0)
    monkeypatch.setattr(sync, 'read_page', page)
    assert await sync._fetch_missing_supply({'1001'}) == 2
    assert [list(params)[0] for params, _ in calls] == ['so_ids', 'o_ids', 'supply_browser_o_ids']
    assert calls[2] == ({'supply_browser_o_ids': [1000]}, {'timeout': 50})
    assert db.get(JstOrder, 999) is not None
    assert db.get(JstOrder, 1000) is not None


@pytest.mark.anyio
async def test_missing_supply_browser_deferred_is_retried(ledger, monkeypatch):
    from app.modules.order import jst_order_sync as sync
    db, session = await setup_case(ledger)
    batch = db.query(JstShipment).first()
    batch.order_type, batch.o_id = '普通订单,供销Plus', 999
    db.flush()

    @asynccontextmanager
    async def scope():
        yield session

    async def page(params, **kwargs):
        if 'supply_browser_o_ids' in params:
            return {'has_next': False, 'items': [], 'deferred': 'browser_busy'}
        return {'has_next': False, 'items': []}

    monkeypatch.setattr(sync, 'SessionLocal', type('Sessions', (), {
        'begin': staticmethod(scope), '__call__': staticmethod(scope)})())
    monkeypatch.setattr(sync, '_supply_cursor', 25)
    monkeypatch.setattr(sync, 'read_page', page)
    assert await sync._fetch_missing_supply({'1001'}) == 0
    assert sync._supply_cursor == 25
    assert db.get(JstOrder, 999) is None


@pytest.mark.anyio
async def test_missing_web_orders_official_first_then_browser(monkeypatch):
    from datetime import UTC, datetime
    from sqlalchemy.orm import Session
    from conftest import SyncSessionAsAsync, make_engine
    from app.modules.order import jst_order_sync as sync

    engine = make_engine()
    for model in (JstOrder, JstShipment):
        model.__table__.create(engine, checkfirst=True)
    stamp = datetime(2026, 12, 25, 10, tzinfo=UTC)
    with Session(engine) as raw:
        raw.add_all([
            JstShipment(io_id=1, o_id=9001, so_id='261004-443558141561189', shop_id='16095653',
                        status='Confirmed', io_date=stamp, order_type='普通订单',
                        labels='月结（业务用）', buyer_id='4304361'),
            JstShipment(io_id=2, o_id=9002, so_id='S261216160745201', shop_id='18441363',
                        status='Confirmed', io_date=stamp, order_type='普通订单'),
        ])
        raw.commit()
        db = SyncSessionAsAsync(raw)

        @asynccontextmanager
        async def scope():
            yield db
            raw.commit()

        calls = []

        async def page(params, **kwargs):
            calls.append((params, kwargs))
            if 'o_ids' in params:
                assert params['o_ids'] == [9001, 9002]
                return {'has_next': False, 'items': [{
                    'order_id': '9002', 'online_order_no': 'S261216160745201',
                    'ordered_at': '2026-12-16 16:06:49', 'shop': '线下批发-木棉（阿福）',
                    'shop_id': '18441363', 'status': 'Sent', 'order_type': '普通订单',
                    'amount': '12', 'paid_amount': '12', 'items': [], 'unsupported_currency': False,
                }]}
            if 'order_web_o_ids' in params:
                assert params['order_web_o_ids'] == [9001]
                return {'has_next': False, 'items': [{
                    'order_id': '9001', 'online_order_no': '261004-443558141561189',
                    'ordered_at': '2026-10-04 13:38:33', 'shop': '【拼多多】漫多拉MANDLA天初专卖店',
                    'shop_id': '16095653', 'status': 'Sent', 'order_type': '普通订单',
                    'labels': '月结（业务用）', 'amount': '59.8', 'paid_amount': '59.8',
                    'paid_at': '2026-10-04 13:38:33', 'free_amount': '0',
                    'items': [], 'unsupported_currency': False, 'buyer_id': None,
                }]}
            raise AssertionError(params)

        monkeypatch.setattr(sync, 'SessionLocal', type('Sessions', (), {
            'begin': staticmethod(scope), '__call__': staticmethod(scope)})())
        monkeypatch.setattr(sync, '_web_order_cursor', 0)
        monkeypatch.setattr(sync, '_recent_misses', {})
        monkeypatch.setattr(sync, 'read_page', page)
        assert await sync._fetch_missing_web_orders({'18441363'}) == 2
        assert calls[0][0] == {'o_ids': [9001, 9002], 'page_index': 1, 'page_size': 100}
        assert calls[1] == ({'order_web_o_ids': [9001]}, {'timeout': 85})
        first = raw.get(JstOrder, 9001)
        second = raw.get(JstOrder, 9002)
        assert first.payload['channel'] == '业务月结' and first.payload['monthly_billing'] is True
        assert first.payload['buyer_id'] == 4304361 and first.payload['paid_amount'] == '59.8'
        assert second.payload['channel'] == '线下批发' and second.payload['paid_amount'] == '12'
        assert await sync._fetch_missing_web_orders({'18441363'}) == 0
    engine.dispose()


@pytest.mark.anyio
async def test_missing_web_orders_deferred_keeps_cursor(monkeypatch):
    from datetime import UTC, datetime
    from sqlalchemy.orm import Session
    from conftest import SyncSessionAsAsync, make_engine
    from app.modules.order import jst_order_sync as sync

    engine = make_engine()
    for model in (JstOrder, JstShipment):
        model.__table__.create(engine, checkfirst=True)
    stamp = datetime(2026, 12, 25, 10, tzinfo=UTC)
    with Session(engine) as raw:
        raw.add(JstShipment(io_id=1, o_id=9001, so_id='261004-443558141561189', shop_id='16095653',
                            status='Confirmed', io_date=stamp, order_type='普通订单',
                            labels='月结（业务用）'))
        raw.commit()
        db = SyncSessionAsAsync(raw)

        @asynccontextmanager
        async def scope():
            yield db
            raw.commit()

        async def page(params, **kwargs):
            if 'o_ids' in params:
                return {'has_next': False, 'items': []}
            if 'order_web_o_ids' in params:
                return {'has_next': False, 'items': [], 'deferred': 'browser_busy'}
            raise AssertionError(params)

        monkeypatch.setattr(sync, 'SessionLocal', type('Sessions', (), {
            'begin': staticmethod(scope), '__call__': staticmethod(scope)})())
        monkeypatch.setattr(sync, '_web_order_cursor', 12)
        monkeypatch.setattr(sync, '_recent_misses', {})
        monkeypatch.setattr(sync, 'read_page', page)
        assert await sync._fetch_missing_web_orders({'16095653'}) == 0
        assert sync._web_order_cursor == 12
        assert raw.get(JstOrder, 9001) is None
    engine.dispose()


@pytest.mark.anyio
async def test_backfill_missing_orders_default_includes_web_fallback(monkeypatch):
    from scripts.backfill_jst_missing_orders import replay_missing
    from app.modules.order import jst_order_sync as sync

    events = []

    async def web(shops):
        events.append('web')
        return 1

    async def old(shops):
        events.append('old')
        return 0

    monkeypatch.setattr(sync, '_fetch_missing_web_orders', web)
    monkeypatch.setattr(sync, '_fetch_missing_orders', old)
    counts = iter([
        {'total': 1, 'supply': 0, 'other': 1},
        {'total': 0, 'supply': 0, 'other': 0},
    ])

    async def counter():
        return next(counts)

    async def supply(shops):
        return 0

    result = await replay_missing(max_batches=1, supply_fetcher=supply, counter=counter)
    assert events == ['web', 'old']
    assert result['orders_changed'] == 1 and result['remaining']['total'] == 0


@pytest.mark.anyio
async def test_backfill_missing_orders_replays_until_no_progress():
    from scripts.backfill_jst_missing_orders import replay_missing

    events = []
    counts = iter([
        {'total': 3, 'supply': 2, 'other': 1},
        {'total': 1, 'supply': 0, 'other': 1},
        {'total': 1, 'supply': 0, 'other': 1},
    ])

    async def counter():
        return next(counts)

    async def supply_fetcher(shops):
        events.append(('supply', shops))
        return 2 if len(events) == 1 else 0

    async def orders_fetcher(shops):
        events.append(('orders', shops))
        return 1 if len(events) == 2 else 0

    batches = []
    result = await replay_missing(
        max_batches=10, supply_fetcher=supply_fetcher,
        orders_fetcher=orders_fetcher, counter=counter, on_batch=batches.append,
    )
    assert result == {
        'batches': 2, 'supply_changed': 2, 'orders_changed': 1,
        'remaining': {'total': 1, 'supply': 0, 'other': 1}, 'stopped': 'no_progress',
    }
    assert [item['batch'] for item in batches] == [1, 2]
    assert events[0][1] == events[1][1] == events[2][1] == events[3][1]


@pytest.mark.anyio
async def test_backfill_missing_orders_stops_when_changed_but_remaining_unchanged():
    from scripts.backfill_jst_missing_orders import replay_missing

    async def counter():
        return {'total': 31, 'supply': 0, 'other': 31}

    async def supply_fetcher(shops):
        return 0

    async def orders_fetcher(shops):
        return 20

    batches = []
    result = await replay_missing(
        max_batches=10, supply_fetcher=supply_fetcher,
        orders_fetcher=orders_fetcher, counter=counter, on_batch=batches.append,
    )
    assert result['batches'] == 1
    assert result['orders_changed'] == 20
    assert result['remaining'] == {'total': 31, 'supply': 0, 'other': 31}
    assert result['stopped'] == 'no_progress'
    assert len(batches) == 1


@pytest.mark.anyio
async def test_backfill_missing_orders_respects_max_batches():
    from scripts.backfill_jst_missing_orders import replay_missing

    counts = iter([
        {'total': 2, 'supply': 1, 'other': 1},
        {'total': 1, 'supply': 0, 'other': 1},
    ])

    async def counter():
        return next(counts)

    async def supply_fetcher(shops):
        return 1

    async def orders_fetcher(shops):
        return 0

    result = await replay_missing(
        max_batches=1, supply_fetcher=supply_fetcher,
        orders_fetcher=orders_fetcher, counter=counter,
    )
    assert result['batches'] == 1
    assert result['supply_changed'] == 1
    assert result['remaining'] == {'total': 1, 'supply': 0, 'other': 1}
    assert result['stopped'] == 'max_batches'


@pytest.mark.anyio
async def test_daily_distribution_digest_uses_unit_not_total(ledger):
    from app.modules.order.distribution_alerts import review_distribution
    db, session = await setup_case(ledger)
    db.add(Role(id=12, code='admin', name='管理员'))
    db.add(User(id=101, name='管理员', username='101', password_hash='x'))
    db.flush()
    db.execute(user_roles.insert().values(user_id=101, role_id=12))
    v = db.get(QuoteVersion, 12)
    v.distribution_pricing, v.logistics_amount = True, 0
    order = db.get(JstOrder, 700)
    order.payload = dict(PAYLOAD, channel='供销分销', freight='42', is_split=True,
                         items=[dict(sku='SKU-1', quantity=1, price=p) for p in (40, 50, 47)])
    for b in db.query(JstShipment):
        b.order_type = '普通订单,供销Plus'
    db.flush()
    await review_distribution(session)
    await review_distribution(session)
    n = db.query(Notification).one()
    assert n.user_id == 101 and n.channel == 'inapp'
    assert '2 处低价' in n.content and '¥40.00' in n.content and '¥47.00' in n.content
    assert '¥42.00' not in n.content and order.quote_version_id is None


@pytest.mark.anyio
@pytest.mark.parametrize('split', [True, False])
async def test_separate_products_use_latest_quote_for_each(ledger, split):
    from test_jst_quotes import add_quote
    from datetime import timedelta

    db, session = await setup_case(ledger)
    db.add(Role(id=12, code='admin', name='管理员'))
    db.add(User(id=101, name='管理员', username='101', password_hash='x'))
    db.flush()
    db.execute(user_roles.insert().values(user_id=101, role_id=12))
    db.get(QuoteVersion, 12).accepted_at = NOW - timedelta(days=1)
    add_quote(db, 3)
    db.query(QuoteItem).filter_by(quote_version_id=32).one().sku_code_snapshot = 'B'
    order = db.get(JstOrder, 700)
    order.payload = dict(PAYLOAD, is_split=split, items=[
        dict(sku='SKU-1', quantity=1, price=45), dict(sku='B', quantity=500, price=46)])
    db.flush()
    await match_pending(session)
    assert order.quote_version_id is None
    assert {n.content.splitlines()[1] for n in db.query(Notification)} == {
        'SKU-1 报价 ¥50.00，聚水潭 ¥45.00，每件低 ¥5.00',
        'B 报价 ¥50.00，聚水潭 ¥46.00，每件低 ¥4.00',
    }
