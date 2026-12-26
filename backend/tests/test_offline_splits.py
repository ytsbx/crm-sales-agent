"""近期拆单与历史补查。只用内存库和模拟聚水潭返回。"""
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal

import pytest

from app.modules.order import jst_order_sync as sync, offline_splits as splits
from app.modules.order.jst_order_store import JstOrder, import_shipped_orders
from app.modules.shipment import service
from app.modules.shipment.model import JstShipment
from test_shipment_board import board, _seed, DAY8, DAY9, NOW

pytestmark = pytest.mark.anyio


def sessions(db, session):
    @asynccontextmanager
    async def scope():
        yield session
        db.commit()

    return type('Sessions', (), {'begin': staticmethod(scope), '__call__': staticmethod(scope)})()


def group():
    return [dict(order_id=str(oid), shop_id='1001', shop='线下批发', order_type='普通订单',
                 ordered_at='2026-12-08 10:00:00', online_order_no='REF', source_payment_id='p',
                 status=status, amount=amount, paid_amount=amount, is_split=oid != 100)
            for oid, status, amount in [(100, 'Split', '9600'), (101, 'Sent', '5300'),
                                        (102, 'Question', '4300')]]


async def test_recent_split_precedes_history_and_never_recounts(board, monkeypatch):
    db, session = board
    rows = group()
    await _seed(db, session, 1, o_id=101, so_id='REF', pay_amount='5300')
    await import_shipped_orders(session, rows[1:], captured_at=DAY8, offline_shop_ids={'1001'})
    db.commit()
    factory = sessions(db, session)
    stamp = NOW
    monkeypatch.setattr(splits, 'datetime', type('Clock', (), {'now': staticmethod(lambda tz: stamp)}))
    assert not await splits.candidates(session, NOW, (101,))
    calls = []

    async def reader(params):
        calls.append(params)
        assert params['so_ids'] == ['REF']
        return dict(items=rows, has_next=False)

    async def check():
        db.expire_all()
        result = await service.daily_board(session, start=DAY8, end=DAY9)
        assert Decimal(result['total_goods_amount']) == 9600

    assert await splits.recover(factory, {'1001'}, reader, (), pytest.fail) == 2
    assert db.get(JstOrder, 102) is None
    assert db.get(JstOrder, 101).payload['original_order_id'] == 100
    assert await splits.recover(factory, {'1001'}, reader, (), pytest.fail) == 0
    assert len(calls) == 1
    await check()
    rows[2]['status'] = 'Sent'
    await _seed(db, session, 2, o_id=102, so_id='REF', pay_amount='4300')
    await import_shipped_orders(session, rows, captured_at=NOW, offline_shop_ids={'1001'})
    db.commit()
    stamp += timedelta(seconds=1)
    await splits.recover(factory, {'1001'}, reader, (), pytest.fail)
    assert db.get(JstOrder, 102).payload['original_order_id'] == 100
    await check()


@pytest.mark.parametrize('change', ['zero', 'gap', 'duplicate', 'payment', 'shop', 'foreign',
                                    'partial', 'merge', 'wrong_source', 'ambiguous', 'missing'])
async def test_complete_unique_group_only(change):
    rows = group()
    if change == 'zero':
        for r in rows:
            r.update(amount='0', paid_amount='0')
    elif change == 'gap':
        rows[2]['amount'] = '4299.9999'
    elif change == 'duplicate':
        rows.append(rows[0])
    elif change == 'payment':
        rows.append(dict(rows[-1], order_id='103', source_payment_id=None, amount='0'))
    elif change == 'shop':
        rows[1]['shop_id'] = '1002'
    elif change == 'foreign':
        rows[0]['unsupported_currency'] = True
    elif change == 'merge':
        rows[1]['is_merge'] = True
    elif change == 'wrong_source':
        rows[0]['source_payment_id'] = 'other'
    elif change == 'ambiguous':
        rows.append(dict(rows[0], order_id='99'))
    elif change == 'missing':
        rows.pop()

    async def reader(params):
        page = params['page_index']
        return dict(items=rows if page == 1 else [], has_next=change == 'partial')

    result = await splits.read_groups({101: ('REF', '1001')}, {'1001'}, reader)
    assert set(result) == ({100, 101} if change == 'zero' else set())


@pytest.mark.parametrize('error', [None, 'foreign_id', 'duplicate', 'partial', 'timeout'])
async def test_history_batch_limits_and_retry(board, monkeypatch, error):
    db, session = board
    db.add_all(JstShipment(io_id=i, o_id=i, shop_id='1001', status='Confirmed',
                           io_date=NOW, so_id=f'REF{i}') for i in range(1, 102))
    db.commit()
    monkeypatch.setattr(sync, 'SessionLocal', sessions(db, session))
    monkeypatch.setattr(sync, '_missing_order_cursor', 0)
    monkeypatch.setattr(sync, '_recent_misses', {})
    calls = []

    async def reader(params):
        calls.append(params)
        if 'so_ids' in params:
            assert len(params['so_ids']) <= 20
            return dict(items=[], has_next=False)
        if error == 'timeout':
            raise TimeoutError
        if 'o_id' in params:
            return dict(items=[], has_next=False)
        assert params['o_ids'] == list(range(1, 101))
        ids = {'foreign_id': [101], 'duplicate': [1, 1]}.get(error, [])
        return dict(items=[dict(order_id=i) for i in ids], has_next=error == 'partial')

    monkeypatch.setattr(sync, 'read_page', reader)
    assert await sync._fetch_missing_orders({'1001'}) == 0
    assert sync._missing_order_cursor == 100
    assert len(calls) == 6
    assert set(sync._cooling_ids()) == (set() if error else set(range(1, 101)))
    assert await sync._fetch_missing_orders({'1001'}) == 0
    assert calls[-1]['o_id'] == 101
    assert sync._missing_order_cursor == 0


async def test_online_lookup_caps_errors_and_drops_partial_pages(monkeypatch):
    calls = []

    async def reader(params):
        calls.append(params)
        if params['page_index'] == 1:
            return dict(items=[group()[0]], has_next=True)
        raise TimeoutError

    monkeypatch.setattr(sync, 'read_page', reader)
    assert await sync._fetch_by_so_ids([str(i) for i in range(100)], {100}) == []
    assert len(calls) == 4
