from datetime import timedelta
from decimal import Decimal

import pytest

from app.core import timebase
from app.modules.analytics import performance_snapshot as snap, performance_store as store
from app.modules.analytics.split_sales import verified_sales
from app.modules.integration.model import ExternalRecord
from app.modules.order.jst_order_store import JstOrder
from app.modules.order.jst_paid import EXPORT_KIND
from app.modules.order.split_web_payment import group_key
from app.modules.shipment import service
from test_outbound_margin import outbound
from test_shipment_board import board, NOW, DAY8, DAY9


async def child(board, oid, ref='A'):
    db, session = board
    raw = dict(outbound(oid, None), so_id=None, order_type='普通订单,供销Plus',
               drp_co_id_from='123', pay_amount=None, l_id=f'YT{oid}')
    ship, _ = await service.upsert_shipment(session, raw, now=NOW)
    ship.jst_modified = NOW - timedelta(hours=2)
    order = JstOrder(order_id=oid, ordered_at=NOW, synced_at=NOW,
                     payload=dict(status='Sent', channel='供销分销', order_type=raw['order_type'],
                                  source_group=group_key(ship.shop_id, ref), shop_id=ship.shop_id,
                                  is_split=True, distributor_id=123, amount='46', paid_amount='46'))
    db.add(order)
    data = dict(source='聚胜算订单利润', sourceOnly=True, originalPending=True, channel='供销',
                jstDue='46', jstPaid='46', ref=ref, oid=str(oid), outbound=str(oid), type=raw['order_type'],
                shipmentDay=str(timebase.to_business(ship.io_date).date()), reversal=False,
                shippedQty='2', returnedQty='0', shippedCost='26', returnedCost='0', refundCost='0',
                netSales='46', salesCost='26', gross='20', adjustment='0', refund='0', postRefund='0',
                preRefund='0', manualCost='0', otherCost='0', classifiedCost='0',
                checks=dict(costDelta='0', grossDelta='0', refundDelta='0'))
    for kind, shop, payload in [(EXPORT_KIND, '*', {'amount': '46'}),
                                ('source_only_profit_review', ship.shop_id, data)]:
        proof = ExternalRecord(system_type='jushuitan', object_type=kind, shop_id=shop, amount=Decimal('46'),
                               dedupe_key=str(oid), external_id=str(oid), currency='CNY', raw_digest='test',
                               payload=payload, first_seen_at=NOW, last_seen_at=NOW)
        db.add(proof)
    db.flush()
    return ship, order, proof


@pytest.fixture(autouse=True)
def closed(monkeypatch):
    monkeypatch.setattr(timebase, 'today_business', lambda: NOW.date()+timedelta(days=30))
    monkeypatch.setattr(snap, '_current', None)


@pytest.mark.anyio
async def test_sales_only_and_invalidation(board, monkeypatch):
    db, session = board
    a, _, _ = await child(board, 71)
    b, _, proof = await child(board, 72)
    from app.modules.analytics.service import _performance_totals
    assert not (await service._board_amounts(session, [a, b]))[0]
    assert (await _performance_totals(session, DAY8, DAY9, None))['2026-12'] == dict(
        amount=92, count=2, missing=0)
    assert (await snap.amounts(session, [a]))[0] == {a.id: 46}
    assert not await verified_sales(session, [a], {a.id: 0}, {71:a.id})
    assert not await verified_sales(session, [a], {}, {71:b.id})
    monkeypatch.setattr(snap, '_PAGE_SIZE', 1)
    data = await snap.build(session, NOW)
    assert data.net == {a.id:46, b.id:46} and data.sales_only == {a.id, b.id}
    keys = {'fees':[], f's:{a.id}':['x','o:71'], f's:{b.id}':['x','o:72'],
            'o:71':['x','group:A'], 'o:72':['x','group:A'], 'e:1':['x','o:72']}
    restored, _ = store.unpack(store.pack(data, keys))
    assert data == restored
    monkeypatch.setattr(snap, '_current', restored)
    assert not (await snap.grouped_amounts(session, [[a],[b]]))[0]
    result = await service.daily_board(session, start=DAY8, end=DAY9)
    assert Decimal(result['supply']['total_goods_amount']) == 92
    assert (await _performance_totals(session, DAY8, DAY9, None))['2026-12']['amount'] == 92
    ids = store.affected(keys, dict(keys, **{'e:1':['y','o:72']}))
    assert ids == {a.id, b.id}
    original = proof.payload
    proof.payload = dict(original, refund='46', netSales='0')
    db.flush()
    changed = await store.reprice(session, restored, ids, NOW)
    assert not changed.net and not changed.sales_only
    assert restored.net == data.net
    proof.payload = original
    db.flush()
    assert await store.reprice(session, changed, ids, NOW) == data
    await snap.retry_missing(session, changed, ids)
    assert changed == data


@pytest.mark.anyio
async def test_entire_group_held_on_conflict_even_outside_page(board):
    db, session = board
    a, _, _ = await child(board, 71)
    b, order, proof = await child(board, 72)

    async def read():
        db.flush()
        return await verified_sales(session, [a], {}, {71:a.id})

    assert await read()
    original = proof.payload
    for change in (dict(ref='B'), dict(oid='71'), dict(outbound='71'), dict(shipmentDay='2026-12-01'),
                   dict(shippedQty='1'), dict(jstPaid='45'), dict(gross='21'), dict(refund='1'),
                   dict(reversal=True), dict(preRefund='1'), dict(returnedQty='1'), dict(checks={}),
                   dict(adjustment='1'), dict(sourceOnly=False)):
        proof.payload = dict(original, **change)
        assert not await read(), change
    proof.payload = original
    base = order.payload
    for change in (dict(is_merge=True), dict(is_split=False), dict(status='Cancelled'), dict(currency='USD'),
                   dict(split_receipt='R'), dict(paid_amount='92'), dict(distributor_id=124), dict(service_parent_id=71)):
        order.payload = dict(base, **change)
        assert not await read(), change
    order.payload = base
    for item, attr, value in [(b,'labels','发货后售后'), (b,'status','Cancelled'),
                              (proof,'last_seen_at',NOW-timedelta(days=1)), (proof,'currency','USD')]:
        original = getattr(item, attr)
        setattr(item, attr, value)
        assert not await read()
        setattr(item, attr, original)
    assert await read()
    db.add(ExternalRecord(system_type='jushuitan', object_type='order_after_sale', order_key='72',
                          shop_id='*', external_id='case72', dedupe_key='case72', currency='CNY',
                          raw_digest='test', payload={}, first_seen_at=NOW, last_seen_at=NOW))
    assert not await read()


@pytest.mark.anyio
async def test_shared_tracking_and_missing_proof(board):
    db, session = board
    a, _, proof = await child(board, 71)
    assert (await snap.sales_amounts(session, [a]))[0] == {a.id:46}
    other, _ = await service.upsert_shipment(session, dict(outbound(73, 20), l_id='YT71'), now=NOW)
    db.flush()
    assert not (await snap.sales_amounts(session, [a]))[0]
    other.status = 'Cancelled'
    db.flush()
    assert (await snap.sales_amounts(session, [a]))[0]
    db.delete(proof)
    db.flush()
    assert not (await snap.sales_amounts(session, [a]))[0]


@pytest.mark.anyio
async def test_standard_report_overlapping_or_orphaned(board):
    from sqlalchemy import select
    db, session = board
    a, _, proof = await child(board, 71)
    standard = ExternalRecord(system_type='jushuitan', object_type='shipment_profit_review',
                              shop_id=a.shop_id, dedupe_key='71', external_id='71', currency='CNY',
                              raw_digest='test', first_seen_at=NOW, last_seen_at=NOW,
                              payload={k:v for k,v in proof.payload.items()
                                       if k not in ('sourceOnly','originalPending','channel','jstDue','jstPaid')})
    db.add(standard)

    async def read():
        db.flush()
        return (await snap.sales_amounts(session, [a]))[0]

    assert await read() == {a.id: 46}
    source = standard.payload
    standard.payload = dict(source, refund='1')
    assert not await read()
    standard.payload = source
    db.delete(db.scalar(select(ExternalRecord).where(ExternalRecord.object_type == EXPORT_KIND)))
    assert not await read()
    db.delete(proof)
    assert await read() == {a.id: 46}
    db.add(ExternalRecord(system_type='jushuitan', object_type='shipment_profit_review',
                          shop_id=a.shop_id, dedupe_key='77', external_id='77', currency='CNY',
                          raw_digest='test', first_seen_at=NOW, last_seen_at=NOW,
                          payload=dict(source, oid='77', outbound='77')))
    assert not await read()


def returned(proof, refund='46', qty='2', cost='26'):
    net = Decimal('46') - Decimal(refund)
    remaining = Decimal('26') - Decimal(cost)
    proof.payload = dict(proof.payload, refund=refund, postRefund=refund, netSales=str(net),
                         returnedQty=qty, refundCost=cost, returnedCost=cost,
                         salesCost=str(remaining), gross=str(net-remaining))


def after_sale(db, oid, amount='46', status='Confirmed', kind='普通退货', case_id='123'):
    case = ExternalRecord(system_type='jushuitan', object_type='order_after_sale', shop_id='*',
                          external_id=case_id, dedupe_key=case_id, order_key=str(oid), currency='CNY',
                          raw_digest='test', first_seen_at=NOW, last_seen_at=NOW,
                          payload=dict(case_id=case_id, order_id=str(oid), status=status,
                                       type=kind, refund_amount=amount))
    db.add(case)
    db.flush()
    return case


@pytest.mark.anyio
async def test_refunded_split_leaves_pending_only_once(board, monkeypatch):
    from app.modules.analytics.service import _performance_totals
    db, session = board
    a, _, report = await child(board, 71)
    a.labels = '发货后售后'
    db.flush()
    old = await snap.build(session, NOW)
    assert a.id not in old.net
    returned(report)
    db.flush()
    data = await store.reprice(session, old, {a.id}, NOW)
    assert data.net == {a.id: 0} and data.refunds == {a.id: 46}
    assert data.sales_only == {a.id}
    assert data == await snap.build(session, NOW)
    monkeypatch.setattr(snap, '_current', data)
    assert (await _performance_totals(session, DAY8, DAY9, None))['2026-12'] == dict(
        amount=0, count=1, missing=0)
    daily = (await service.daily_board(session, start=DAY8, end=DAY9))['supply']
    assert Decimal(daily['total_goods_amount']) == 0
    assert sum(i['no_price_count'] for i in daily['items']) == 0
    assert (await snap.amounts(session, [a]))[2] == {a.id: 46}
    assert await snap.grouped_amounts(session, [[a]]) == await service._board_amounts(session, [a])
    case = after_sale(db, 71)
    assert data == await store.reprice(session, data, {a.id}, NOW)
    case.payload = dict(case.payload, status='WaitConfirm')
    db.flush()
    held = await store.reprice(session, data, {a.id}, NOW)
    assert not held.net and not held.refunds and not held.sales_only


@pytest.mark.anyio
async def test_confirmed_partial_and_conflicts_keep_group_together(board):
    db, session = board
    a, _, report = await child(board, 71)
    b, _, _ = await child(board, 72)
    a.labels = '发货后售后'
    returned(report, '23', '1', '13')
    case = after_sale(db, 71, '23')
    rows = [a, b]
    net, _, deductions = await snap.sales_amounts(session, rows)
    assert net == {a.id: 23, b.id: 46} and deductions == {a.id: 23}
    case.payload = dict(case.payload, refund_amount='22')
    db.flush()
    assert not (await snap.sales_amounts(session, [b]))[0]
    after_sale(db, 71, '1', case_id='124')
    assert (await snap.sales_amounts(session, rows))[0] == net
    b.labels = '发货后售后'
    db.flush()
    result = await snap.sales_amounts(session, rows)
    assert not result[0] and not result[2]


@pytest.mark.anyio
async def test_refund_without_return_needs_positive_confirmation(board):
    db, session = board
    a, _, report = await child(board, 71)
    a.labels = '发货后售后'
    returned(report, '46', '0', '0')
    db.flush()
    assert not (await snap.sales_amounts(session, [a]))[0]
    case = after_sale(db, 71)
    assert not (await snap.sales_amounts(session, [a]))[0]
    case.payload = dict(case.payload, type='仅退款', return_lines=[dict(received='1')])
    db.flush()
    assert not (await snap.sales_amounts(session, [a]))[0]
    case.payload = dict(case.payload, return_lines=[dict(received='0')])
    db.flush()
    assert (await snap.sales_amounts(session, [a]))[0] == {a.id: 0}
    returned(report)
    db.flush()
    assert not (await snap.sales_amounts(session, [a]))[0]


@pytest.mark.anyio
async def test_retry_waits_for_reports_to_agree_and_counts_once(board):
    db, session = board
    a, _, proof = await child(board, 71)
    a.labels = '发货后售后'
    standard = ExternalRecord(system_type='jushuitan', object_type='shipment_profit_review',
                              shop_id=a.shop_id, dedupe_key='71', external_id='71', currency='CNY',
                              raw_digest='test', first_seen_at=NOW, last_seen_at=NOW,
                              payload={k: v for k, v in proof.payload.items()
                                       if k not in ('sourceOnly', 'originalPending', 'channel', 'jstDue', 'jstPaid')})
    db.add(standard)
    db.flush()
    data = await snap.build(session, NOW)
    assert not data.net
    returned(standard)
    db.flush()
    await snap.retry_missing(session, data, [a.id])
    assert not data.net and not data.refunds
    returned(proof)
    db.flush()
    for _ in range(2):
        await snap.retry_missing(session, data, [a.id])
        assert data.net == {a.id: 0} and data.refunds == {a.id: 46}


@pytest.mark.anyio
async def test_refund_does_not_bypass_identity_currency_or_amount_check(board):
    db, session = board
    a, _, report = await child(board, 71)
    a.labels = '发货后售后'
    returned(report)
    original = report.payload
    for changes in [dict(netSales='1'), dict(oid='72'), dict(outbound='77'), dict(reversal=True),
                    dict(preRefund='1'), dict(postRefund='0'), dict(shippedQty='3'), dict(returnedQty='3'),
                    dict(adjustment='1'), dict(currency='USD'), dict(jstDue='92'),
                    dict(otherIncome='1'), dict(shipmentDay='2026-12-01'), dict(checks={}),
                    dict(refund='0', netSales='46'), dict(refund='46.01', postRefund='46.01')]:
        report.payload = dict(original, **changes)
        db.flush()
        assert not (await snap.sales_amounts(session, [a]))[0], changes


@pytest.mark.anyio
async def test_hold_label_only_when_normal_peer_independently_proven(board):
    db, session = board
    a, _, proof = await child(board, 71)
    b, _, peer = await child(board, 72)
    b.labels = '发货后售后'
    standard = ExternalRecord(system_type='jushuitan', object_type='shipment_profit_review',
                              shop_id=a.shop_id, dedupe_key='71', external_id='71', currency='CNY',
                              raw_digest='test', first_seen_at=NOW, last_seen_at=NOW,
                              payload={k:v for k,v in proof.payload.items()
                                       if k not in ('sourceOnly','originalPending','channel','jstDue','jstPaid')})
    db.add(standard)

    async def read():
        db.flush()
        return await verified_sales(session, [a,b], {}, {71:a.id,72:b.id})

    assert await read() == {a.id: 46}
    assert not await verified_sales(session, [b], {}, {72:b.id})
    standard.last_seen_at = NOW - timedelta(days=1)
    assert not await read()
    standard.last_seen_at = NOW
    old = peer.payload
    peer.payload = dict(old, refund='5')
    assert not await read()
    peer.payload = old
    b.labels = ''
    assert await read() == {a.id:46,b.id:46}


@pytest.mark.anyio
async def test_web_replacement_and_free_shipment(board):
    from app.modules.analytics.split_review import save_reviews
    db, session = board
    a, order, _ = await child(board, 91)
    a.labels = '发货后售后'
    order.online_order_no = 'A'
    case = dict(case='123', kind='补发', status='已确认', amount='0', qty='0')
    async def check(cases):
        await save_reviews(session, {'91':dict(cases=cases, digest=a.raw_digest)})
        db.flush()
        return await verified_sales(session,[a],{},{91:a.id})
    assert not await check([dict(case,status='待确认')])
    assert await check([case]) == {a.id:46}
    assert not await check([case, case])
    assert not await check([dict(case,amount='1')])
    assert not await check([dict(case,qty='1')])
    b, second, report = await child(board, 92)
    second.online_order_no = 'A'
    b.order_type = '补发订单,供销Plus'
    b.labels = '供应商补发'
    second.payload = dict(second.payload, order_type=b.order_type, amount='0',paid_amount='0',is_split=False)
    db.delete(report)
    export = db.query(ExternalRecord).filter_by(external_id='92',object_type=EXPORT_KIND).one()
    export.amount, export.payload = 0, {'amount':'0'}
    b.raw = dict(b.raw,items=a.raw['items'])
    assert await check([case]) == {a.id:46}
    b.raw = dict(b.raw,items=[{'sku_id':'wrong','qty':2}])
    assert not await check([case])


@pytest.mark.anyio
async def test_web_identity_is_specific_to_one_shipment(board):
    from app.modules.analytics.split_review import save_reviews
    from app.modules.shipment.model import JstDrpPartner
    db, session = board
    a, order, _ = await child(board, 93)
    order.online_order_no = 'B'
    order.payload = dict(order.payload, distributor_id=456, distributor_name='甲')
    db.add(JstDrpPartner(drp_co_id='123', name='甲', status='生效'))
    proof = dict(source='供销已发货', partner='123', name='甲', shop=a.shop_id, online='B',
                 previous='456', digest=a.raw_digest, due='46')
    async def check(**changes):
        await save_reviews(session, {'93':dict(proof,**changes)})
        db.flush()
        return await verified_sales(session,[a],{},{93:a.id})
    assert await check() == {a.id:46}
    for field in proof:
        assert not await check(**{field:'wrong'})
    order.payload = dict(order.payload, is_merge=True)
    assert not await check()
