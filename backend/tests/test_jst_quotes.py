from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.errors import AppError
from app.modules.customer.model import Customer
from app.modules.order.jst_order_store import JstOrder, import_shipped_orders
from app.modules.order.jst_quotes import linked_orders, match_pending, resolve
from app.modules.payment.jst_receivables import list_order_receivables
from app.modules.payment.model import PaymentRecord, ReceivablePlan
from app.modules.quote.model import Quote, QuoteItem, QuoteVersion
from app.modules.shipment.model import JstBuyerLink, JstShipment
from app.modules.shipment.service import upsert_shipment
from test_shipment_ledger import ledger, row

NOW = datetime(2026, 12, 8, tzinfo=UTC)
USER = SimpleNamespace(id=99, data_scope='all')
PAYLOAD = dict(status='Split', amount='210', freight='10', paid_amount='100',
               items=[dict(sku='SKU-1', quantity='4', price='50')])


def add_quote(db, qid, customer=31):
    db.add(Quote(id=qid, quote_no=f'Q{qid}', customer_id=customer, owner_id=99,
                 status='accepted', current_version_id=qid*10+2))
    for n in (1, 2):
        vid = qid*10+n
        db.add(QuoteVersion(id=vid, quote_id=qid, version_no=n, created_at=NOW,
                            accepted_at=NOW, total_amount=210, logistics_amount=10))
        db.add(QuoteItem(quote_version_id=vid, sku_code_snapshot='SKU-1', sku_id=1,
                         quantity=4, quoted_price=50))
    db.flush()


async def setup_case(ledger, *, bound=True):
    db, session = ledger
    from app.modules.notification.model import Notification
    from app.modules.settings.model import SystemSetting
    from app.modules.user.model import Role, user_roles
    for t in [Role.__table__, user_roles, Notification.__table__, SystemSetting.__table__]:
        t.create(db.get_bind(), checkfirst=True)
    for model in (JstOrder, Quote, QuoteVersion, QuoteItem, PaymentRecord, ReceivablePlan):
        model.__table__.create(db.get_bind(), checkfirst=True)
    db.add(Customer(id=31, name='隔离客户'))
    if bound:
        db.add(JstBuyerLink(buyer_id='qa-buyer', shop_id='1001', customer_id=31))
    db.add_all([JstOrder(order_id=i, ordered_at=NOW, synced_at=NOW,
                         payload=PAYLOAD.copy() if i == 700 else {'original_order_id':700, 'is_split':True})
                for i in (700,701,702)])
    add_quote(db, 1)
    add_quote(db, 2, customer=32)
    for i in (1,2):
        await upsert_shipment(session, row(i, o_id=700+i, buyer_id='qa-buyer',
                                           pay_amount='105', freight='5'), now=NOW)
    db.commit()
    return db, session


@pytest.mark.anyio
async def test_match_current_and_freeze_across_sync_and_new_version(ledger):
    db, session = await setup_case(ledger)
    await match_pending(session)
    order = db.get(JstOrder, 700)
    assert order.quote_version_id == 12 and order.quote_linked_by is None
    assert db.get(JstOrder, 701).quote_version_id is None
    db.get(Quote, 1).status = 'draft'
    db.get(Quote, 1).current_version_id = 13
    db.flush()
    await import_shipped_orders(session, [{**PAYLOAD, 'order_id':'700', 'shop_id':'1001',
        'ordered_at':NOW.isoformat(), 'freight':'12'}], captured_at=NOW+timedelta(minutes=1),
        offline_shop_ids={'1001'})
    await match_pending(session)
    assert await linked_orders(session, 12, USER) == ['700']
    assert await linked_orders(session, 11, USER) == []
    bill, = (await list_order_receivables(session, USER, order_no='700', page=1, page_size=20))['items']
    assert bill['quoted_freight'] == '10.00' and bill['order_freight'] == '12.00'
    assert bill['freight_note'] and bill['amount'] == '210.00'


@pytest.mark.anyio
async def test_tie_manual_recheck_and_scope(ledger):
    db, session = await setup_case(ledger)
    add_quote(db, 3)
    await match_pending(session)
    assert db.get(JstOrder, 700).quote_version_id is None
    assert len((await resolve(session,700,user=USER))['candidates']) == 2
    assert not (await resolve(session,700,user=SimpleNamespace(id=98,data_scope='self')))['candidates']
    for invalid in (11,22):
        with pytest.raises(AppError):
            await resolve(session,700,user=USER,confirm=invalid)
    for _ in range(2):
        assert (await resolve(session,700,user=USER,confirm=32))['linked']['version_no'] == 2
    with pytest.raises(AppError):
        await resolve(session,700,user=USER,confirm=12)
    assert db.get(JstOrder,700).quote_linked_by == USER.id
    db.query(JstShipment).filter_by(o_id=701).update({'customer_id':32})
    assert not await linked_orders(session,32,USER)


@pytest.mark.anyio
@pytest.mark.parametrize('change', [dict(amount='200'),dict(items=[]),dict(unsupported_currency=True),
                                    dict(is_split=True),dict(status='Cancelled')])
async def test_no_guessing(ledger,change):
    db, session = await setup_case(ledger)
    db.get(JstOrder,700).payload = {**PAYLOAD,**change}
    db.flush()
    await match_pending(session)
    assert db.get(JstOrder,700).quote_version_id is None


@pytest.mark.anyio
async def test_second_original_cannot_reuse_consumed_version(ledger):
    db, session = await setup_case(ledger)
    await match_pending(session)
    db.add(JstOrder(order_id=800, ordered_at=NOW, synced_at=NOW, payload={**PAYLOAD, 'status':'Sent'}))
    await upsert_shipment(session, row(3, o_id=800, buyer_id='qa-buyer'), now=NOW)
    db.flush()
    await match_pending(session)
    assert db.get(JstOrder,800).quote_version_id is None
    choice, = (await resolve(session,800,user=USER))['candidates']
    assert choice['already_used']
    with pytest.raises(AppError, match='已成交'):
        await resolve(session,800,user=USER,confirm=12)
    assert await linked_orders(session, 12, USER) == ['700']


@pytest.mark.anyio
@pytest.mark.parametrize('extra', [dict(price=None),dict(price='49'),dict(bundle='KIT'),dict(gift=True)])
async def test_price_and_bundle_are_not_guessed(ledger,extra):
    db, session = await setup_case(ledger)
    db.get(JstOrder,700).payload = {**PAYLOAD,'items':[{**PAYLOAD['items'][0],**extra}]}
    db.flush()
    await match_pending(session)
    assert db.get(JstOrder,700).quote_version_id is None


@pytest.mark.anyio
async def test_confirmation_after_order_or_unassigned_customer_stays_manual(ledger):
    db, session = await setup_case(ledger)
    db.get(QuoteVersion, 12).accepted_at = NOW + timedelta(hours=1)
    db.flush()
    await match_pending(session)
    result = await resolve(session, 700, user=USER)
    assert result['linked'] is None and result['candidates'][0]['accepted_later']
    db.query(JstShipment).filter_by(o_id=702).update({'customer_id': None})
    assert '客户归属' in (await resolve(session, 700, user=USER))['notice']
    assert not (await resolve(session, 700, user=USER, confirm=12))['linked']


def test_reader_preserves_price_bundle_and_gift_without_non_cny_amounts():
    from app.modules.order.jst_order_read import parse_page
    items = [dict(sku_id='SKU-1', qty=2, price='50.00', src_combine_sku_id='KIT', is_gift=False)]
    result = parse_page(dict(code=0, page_index=1, has_next=False, orders=[
        dict(o_id=1, currency='CNY', items=items), dict(o_id=2, currency='USD', items=items),
    ]), 1)
    first, other = result['items']
    assert first['items'][0]['price'] == '50.00'
    assert first['items'][0]['bundle'] == 'KIT'
    assert first['items'][0]['gift'] is False
    assert other['unsupported_currency'] and other['items'][0]['price'] is None


@pytest.mark.anyio
async def test_repeat_without_quote(ledger):
    from app.modules.order.jst_repeat import repeat_info
    db, session = await setup_case(ledger)
    db.query(QuoteItem).delete()
    db.query(QuoteVersion).delete()
    db.query(Quote).delete()
    for oid, status, buyer in [(800, 'Cancelled', 'qa-buyer'), (801, 'Sent', 'other'), (802, 'Sent', 'qa-buyer')]:
        current = JstOrder(order_id=oid, ordered_at=NOW+timedelta(days=oid-799), synced_at=NOW,
                           payload=dict(status=status, items=[dict(sku='SKU-1', quantity=6, price='48'),
                                                            dict(sku='SKU-1', quantity=1, gift=True, price=0)]))
        db.add(current)
        await upsert_shipment(session, row(oid, o_id=oid, buyer_id=buyer), now=NOW)
    db.commit()
    info = await repeat_info(session, current, 31, None)
    assert len(info['matches']) == 1
    match = info['matches'][0]
    assert (match['order_id'], match['qty_change'], match['price_change']) == ('700', '2', '-2')
    assert current.quote_version_id is None
    assert await repeat_info(session, current, 31, [999]) is None
    assert await repeat_info(session, db.get(JstOrder, 700), 31, None) is None


@pytest.mark.anyio
async def test_purchase_indicators_keep_strict_dates_latest_sku_and_scope(ledger):
    from app.modules.order.jst_repeat import order_indicators
    db, session = await setup_case(ledger)
    user = SimpleNamespace(id=99, data_scope='all', has=lambda _: False)
    for oid, day, status, codes in [
        (801, 1, 'Sent', ['A', 'B']), (802, 1, 'Sent', ['A']),
        (803, 2, 'Cancelled', ['B']), (804, 3, 'Sent', ['A', 'B', 'C']),
        (805, 3, 'Sent', ['A']), (806, 4, 'Sent', ['A','B']),
    ]:
        db.add(JstOrder(order_id=oid, ordered_at=NOW+timedelta(days=day), synced_at=NOW, payload={
            "status": status, "items": [dict(sku=code, quantity=1, price=str(oid)) for code in codes]}))
        await upsert_shipment(session, row(oid, o_id=oid, buyer_id="qa-buyer"), now=NOW)
    db.commit()
    results = await order_indicators(session, user, None, [806, 805, 801, 804, 803, 802])
    assert results['801']['count'] == results['802']['count'] == 1
    assert '803' not in results
    assert results['804']['count'] == results['805']['count'] == 3
    assert results['804']['changes'] == [dict(sku='A', previous='802', price='804'),
                                         dict(sku='B', previous='801', price='804')]
    assert results['806']['count'] == 5
    assert [r['previous'] for r in results['806']['changes']] == ['805','804']
    assert not await order_indicators(session, user, [1234], [804])


@pytest.mark.anyio
async def test_purchase_indicators(ledger):
    from app.modules.order.jst_repeat import order_indicators
    db, session = await setup_case(ledger)
    user = SimpleNamespace(id=99, data_scope='all', has=lambda p: True)
    db.add(JstOrder(order_id=800, ordered_at=NOW+timedelta(days=1), synced_at=NOW,
                    payload=dict(status='Sent', amount='202', items=[dict(sku='SKU-1', quantity=4, price='48')])))
    await upsert_shipment(session, row(4, o_id=800, buyer_id='qa-buyer'), now=NOW)
    db.commit()
    signals = await order_indicators(session, user, None, [700, 800])
    assert signals['700']['count'] == 0
    assert signals['800']['count'] == 1
    assert signals['800']['changes'] == [dict(sku='SKU-1', previous='50', price='48')]
    assert await order_indicators(session, user, None) == {'800': {'reason': '单价待核对'}}
    assert not await order_indicators(session, user, [999], [700,800])
    await match_pending(session)
    assert not await order_indicators(session, user, None)
    assert (await order_indicators(session, user, None, [700]))['700']['quote'] == '报价已关联'
    user.has = lambda p: False
    assert (await order_indicators(session, user, None, [700]))['700']['quote'] is None


@pytest.mark.anyio
async def test_price_notice_admin_only_once(ledger):
    from app.modules.notification.model import Notification
    from app.modules.user.model import Role, User, user_roles
    db, session = await setup_case(ledger)
    db.add(Role(id=12, code='admin', name='管理员'))
    for uid in [101, 102, 103]:
        db.add(User(id=uid, name=str(uid), username=str(uid), password_hash='x',
                    status='inactive' if uid == 102 else 'active'))
    db.flush()
    for uid in [101, 102]:
        db.execute(user_roles.insert().values(user_id=uid, role_id=12))
    order = db.get(JstOrder, 700)
    order.payload = dict(PAYLOAD, items=[dict(sku='SKU-1', quantity=2, price='45')])
    db.flush()
    await match_pending(session)
    assert db.query(Notification).count() == 1
    for price in ['45', '45']:
        order.payload = dict(PAYLOAD, items=[dict(sku='SKU-1', quantity=4, price=price)])
        db.flush()
        await match_pending(session)
    assert order.quote_version_id is None
    with pytest.raises(AppError, match='降价'):
        await resolve(session, 700, user=USER, confirm=12)
    assert order.quote_version_id is None
    notice = db.query(Notification).one()
    assert (notice.user_id, notice.business_id, notice.channel) == (101, 700, 'inapp')
    assert '¥50.00' in notice.content and '¥45.00' in notice.content
    order.payload = dict(PAYLOAD, items=[dict(sku='SKU-1', quantity=4, price='55')])
    db.flush()
    await match_pending(session)
    await match_pending(session)
    assert db.query(Notification).count() == 1
    order.payload = PAYLOAD.copy()
    db.flush()
    await match_pending(session)
    assert db.query(Notification).count() == 1
    assert order.quote_version_id == 12
    order.payload = dict(PAYLOAD, items=[dict(sku='SKU-1', quantity=2, price=p) for p in ('42', '58')])
    db.flush()
    await match_pending(session)
    await match_pending(session)
    assert db.query(Notification).count() == 2
    mixed = db.query(Notification).order_by(Notification.id.desc()).first()
    assert '低于报价' in mixed.title and '¥42.00' in mixed.content and '¥58.00' not in mixed.content


@pytest.mark.anyio
@pytest.mark.parametrize('free,shop,platform,approved,freight,price,kind,expected', [
    (5, None, 0, 0, 15, 50, '普通订单', None),
    (5, 5, 0, 5, 10, 50, '普通订单', None),
    (5, 0, 5, 0, 10, 50, '普通订单', None),
    (0, 0, 0, 0, 30, 45, '普通订单', '¥45.00'),
    (5, 5, 0, 0, 10, 45, '补发订单', None),
    (0, 0, 0, 0, 0, 50, '普通订单', None),
    (0, 0, 0, 0, 5, 55, '普通订单', None),
    (5, 5, 0, 0, 15, 45, '普通订单', '¥45.00'),
])
async def test_discount_and_freight(ledger, free, shop, platform, approved, freight, price, kind, expected):
    from app.modules.notification.model import Notification
    from app.modules.user.model import Role, User, user_roles
    from app.modules.order.jst_order_read import parse_page
    db, session = await setup_case(ledger)
    db.add(Role(id=12, code='admin', name='管理员'))
    db.add(User(id=101, name='管理员', username='a', password_hash='x'))
    db.flush()
    db.execute(user_roles.insert().values(user_id=101, role_id=12))
    v = db.get(QuoteVersion, 12)
    v.discount_amount = -approved
    v.total_amount = 210-approved
    data = dict(o_id=700, type=kind, shop_id=1001, status='Split', order_date=NOW.isoformat(),
                pay_amount=price*4+freight-free, freight=freight, free_amount=free,
                shop_free_amount=shop, platform_free_amount=platform,
                items=[dict(sku_id='SKU-1', qty=4, price=price)])
    records = parse_page(dict(code=0, page_index=1, has_next=False, orders=[data]),1)['items']
    await import_shipped_orders(session, records, captured_at=NOW+timedelta(minutes=2), offline_shop_ids={'1001'})
    await match_pending(session)
    await match_pending(session)
    notices = db.query(Notification).all()
    assert len(notices) == int(bool(expected))
    if expected:
        assert expected in notices[0].content
        assert db.get(JstOrder,700).quote_version_id is None
        with pytest.raises(AppError):
            await resolve(session, 700, user=USER, confirm=12)
    elif approved:
        assert db.get(JstOrder,700).quote_version_id == 12


@pytest.mark.anyio
async def test_retired_overpayment_hidden_without_erasing_history(ledger):
    from app.modules.notification.model import Notification
    from app.modules.notification.visibility import process_notification_filter, BusinessEvent, Lead, Opportunity, SalesOrder, SampleRequest
    from types import SimpleNamespace
    db, session = await setup_case(ledger)
    user = SimpleNamespace(id=99, data_scope="all", roles=["admin"], has=lambda p: True)
    for model in (BusinessEvent, Lead, Opportunity, SalesOrder, SampleRequest):
        model.__table__.create(db.get_bind(), checkfirst=True)
    for kind in ("jst_overpaid", "jst_overpaid_resolved", "normal"):
        db.add(Notification(user_id=99, type=kind, title="test", content="test"))
    db.flush()
    visible = await process_notification_filter(session, user)
    assert [n.type for n in db.query(Notification).filter(visible)] == ["normal"]
    assert db.query(Notification).count() == 3


@pytest.mark.anyio
async def test_quote_split_payment_and_later_refund_replay(ledger):
    """分批出库共用成交版本与应收，次月售后重复同步只扣一次原月业绩。"""
    from app.modules.order.jst_after_sales import import_after_sales
    from app.modules.shipment.service import daily_board
    from test_shipment_board import DAY8, DAY9

    from app.modules.integration.model import ExternalRecord

    from app.modules.shipment.service import claim_shipment
    from app.modules.user.model import User

    db, session = await setup_case(ledger, bound=False)
    ExternalRecord.__table__.create(db.get_bind(), checkfirst=True)
    db.add(User(id=99, username="seller", name="验收业务员", password_hash="x"))
    db.commit()
    first, second = db.query(JstShipment).order_by(JstShipment.io_id).all()
    await match_pending(session)
    assert db.get(JstOrder, 700).quote_version_id is None
    assert first.customer_id is None and second.customer_id is None
    before = await daily_board(session, start=DAY8, end=DAY9)
    result = await claim_shipment(session, shipment_id=first.id, customer_id=31,
        operator_id=99, sales_owner_id=99, backfill_ids=[second.id], now=NOW)
    db.commit()
    assert result["backfilled"] == 1
    assert first.customer_id == second.customer_id == 31
    assert before["total_goods_amount"] == (await daily_board(
        session, start=DAY8, end=DAY9))["total_goods_amount"]
    from app.modules.oa.result_archive import archive, history
    from app.modules.oa.sales_metric import read_sales_metric
    from sqlalchemy import select

    history.create(db.get_bind())

    async def archive_day(seq):
        result = await read_sales_metric(session, user=USER, tenant_id="demo",
            entity_ref="company", period_start=DAY8.date(), period_end=DAY9.date(),
            rule_version=1, as_of=NOW + timedelta(days=seq),
            result_id=f"day-{seq}", evidence_refs=("fixture-order-700",))
        return await archive(session, "demo", result)

    await match_pending(session)

    async def check_bill(received, due):
        result = await list_order_receivables(session, USER, order_no=None, page=1, page_size=20)
        bill, = result['items']
        assert bill['jst_order_id'] == '700' and bill['confirmed_batches'] == 2
        assert (bill['amount'], bill['received_amount'], bill['outstanding_amount']) == (
            '210.00', received, due)
        assert db.get(JstOrder, 700).quote_version_id == 12

    await check_bill('100.00', '110.00')
    paid = dict(PAYLOAD, order_id='700', ordered_at=NOW.isoformat(), shop_id='1001',
                shop='线下批发', paid_amount='210')
    for _ in range(2):
        await import_shipped_orders(session, [paid], captured_at=NOW+timedelta(minutes=1),
                                    offline_shop_ids={'1001'})
        await check_bill('210.00', '0.00')
    # 榜单按应付金额统计，含两批各 5 元运费。
    board = await daily_board(session, start=DAY8, end=DAY9)
    from decimal import Decimal
    assert Decimal(board['total_goods_amount']) == 210
    verified = await archive_day(1)
    assert Decimal(verified.value) == 210 and verified.correction_of is None
    refund = dict(case_id='98765', order_id='701', status='Confirmed', type='仅退款',
                  refund_amount='20', buyer_received_refund='0')
    for seq in (32, 33):
        await import_after_sales(session, [refund], captured_at=NOW+timedelta(days=31))
        db.commit()
        board = await daily_board(session, start=DAY8, end=DAY9)
        assert Decimal(board['total_goods_amount']) == 190
        adjusted = await archive_day(seq)
        assert Decimal(adjusted.value) == 190
        assert adjusted.result_id == "day-32" and adjusted.correction_of == "day-1"
    assert len(db.execute(select(history)).all()) == 2

    # 同一买家再下单，客户沿用，已成交的报价不自动重用。
    db.add(JstOrder(order_id=800, ordered_at=NOW + timedelta(days=35), synced_at=NOW + timedelta(days=35),
                    payload={**PAYLOAD, "status": "Sent"}))
    batch, _ = await upsert_shipment(session, row(3, o_id=800, buyer_id="qa-buyer",
        created="2027-01-12 10:00:00", io_date="2027-01-12 10:00:00"), now=NOW + timedelta(days=35))
    db.commit()
    await match_pending(session)
    assert batch.customer_id == 31 and db.get(JstOrder, 800).quote_version_id is None
    assert await linked_orders(session, 12, USER) == ["700"]
    assert await archive_day(36) == adjusted



@pytest.mark.anyio
async def test_sales_can_follow_quote_to_split_original(ledger):
    db, session = await setup_case(ledger)
    sales = SimpleNamespace(id=99, data_scope='self')
    batches = db.query(JstShipment).order_by(JstShipment.id).all()
    for batch in batches:
        batch.sales_owner_id = sales.id
    db.commit()
    await match_pending(session)
    assert await linked_orders(session, 12, sales) == ['700']
    assert (await resolve(session, 700, user=sales))['linked']['version_id'] == 12
    batches[1].sales_owner_id = 98
    db.commit()
    assert not await linked_orders(session, 12, sales)


@pytest.mark.anyio
async def test_missing_snapshot_items_and_no_visible_quote_are_distinct(ledger):
    db, session = await setup_case(ledger)
    order = db.get(JstOrder, 700)
    order.payload = {**order.payload, 'items': []}
    db.flush()
    result = await resolve(session, 700, user=USER)
    assert result['missing_items'] and not result['candidates'][0]['comparable']
    await resolve(session, 700, automatic=True)
    assert order.quote_version_id is None
    db.get(Quote, 1).status = 'draft'
    db.flush()
    result = await resolve(session, 700, user=USER)
    assert not result['candidates'] and '仅记录成交' in result['notice']


@pytest.mark.anyio
async def test_verified_gross_price_matches_without_taxing_freight(ledger):
    db, session = await setup_case(ledger)
    version = db.get(QuoteVersion, 12)
    version.invoice_tax_rate = 10
    version.invoice_tax_amount = version.other_charge_amount = 20
    version.total_amount = 230
    order = db.get(JstOrder, 700)
    order.payload = dict(PAYLOAD, gross_quote_version_id=12, amount='230',
                         items=[dict(sku='SKU-1', quantity='4', price='55')])
    db.commit()
    await match_pending(session)
    assert order.quote_version_id == 12


@pytest.mark.anyio
async def test_order_list_quote_refs(ledger):
    from app.core.audit import AuditLog
    from app.modules.order.jst_quotes import list_quote_refs
    from app.modules.order.jst_order_store import grouped_outbound
    db, session = await setup_case(ledger)
    AuditLog.__table__.create(db.get_bind(), checkfirst=True)
    await match_pending(session)
    batches = (await session.execute(grouped_outbound([700]))).all()
    expected = {"700": [dict(quote_id=1, quote_no="Q1", version_id=12, version_no=2)]}
    assert await list_quote_refs(session, batches, None) == expected
    assert await list_quote_refs(session, batches[:1], [99]) == {}
    assert not (await list_quote_refs(session, batches, [98])).get("700")
    db.add(AuditLog(business_type="quote", business_id=1, action="jst_order_submission_verified",
                    after_data={"order_id": "700", "version_id": 12}))
    db.flush()
    assert await list_quote_refs(session, batches, None) == expected
    db.get(JstOrder, 700).quote_version_id = None
    db.flush()
    assert await list_quote_refs(session, batches, None) == expected
