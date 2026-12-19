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
