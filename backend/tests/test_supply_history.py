from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
import sys
from unittest.mock import AsyncMock, Mock

import pytest

from test_shipment_board import board, _seed, NOW


@pytest.fixture
def recovery(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'ops/jst_paid'))
    import history
    return history


def test_bounds_and_batches(recovery):
    today = date(2027, 1, 1)
    start = date(2026, 11, 1)
    for a, b in [(start, today), (start-timedelta(days=1), start), (today, start)]:
        with pytest.raises(ValueError):
            recovery.bounds(a, b, today)
    assert recovery.bounds(start, today-timedelta(days=1), today)[1].date() == today
    rows = [(i, str(i), start+timedelta(days=i%60)) for i in range(1123)]
    groups = recovery.groups(rows)
    assert sorted(r for batch in groups for r in batch) == rows
    assert all(len(batch)<=300 and (batch[0][2]-batch[-1][2]).days<28 for batch in groups)
    for hour, minute in [(2, 9), (3, 48), (12, 57), (5, 29)]:
        assert not recovery.available(NOW.replace(hour=hour, minute=minute))


@pytest.mark.anyio
async def test_history_skips_shared_void_and_already_checked(recovery, board, monkeypatch):
    from app.modules.order.freight_evidence import store
    from app.core import timebase
    monkeypatch.setattr(timebase, "today_business", lambda: NOW.date())
    db, session = board
    @asynccontextmanager
    async def factory():
        yield session

    for i, track in enumerate(['A1','B2','B2','C3','D4','E5'], 1):
        await _seed(db, session, i, o_id=i, l_id=track, order_type='普通订单,供销Plus',
                    status='Delete' if i==4 else 'Confirmed',
                    io_date='2026-12-09 08:00:00' if i==5 else '2026-12-08 10:00:00')
    start, end = recovery.bounds(date(2026,12,8), date(2026,12,8), NOW.date())
    ids = await recovery.inventory(factory, start, end)
    assert ids == [1,2,3,6]
    todo, stats = await recovery.freight_gaps(factory, ids)
    assert stats['共用运单'] == 2 and {x[0] for x in todo} == {1,6}
    report = {'出库单号':'1','物流单号':'A1','发货时间':'2026-12-08','内部订单号':'1',
              '店铺ID':'1001','系统运费支出':'-','运费收入':'0'}
    assert await store(session, [report], {'A1':1}, start.date(), start.date(), NOW) == 1
    todo, stats = await recovery.freight_gaps(factory, ids)
    assert [r[0] for r in todo] == [6] and stats['报表无预估'] == 1


@pytest.mark.anyio
async def test_history_plan_and_recovery(recovery, monkeypatch):
    from types import SimpleNamespace
    import check_cost
    day = NOW.date()
    data = [(i,str(i),day) for i in range(1,5)]
    remaining = set(range(1,5))
    async def gaps(factory, ids):
        todo = [r for r in data if r[0] in ids and r[0] in remaining]
        return todo, {'有预估':len(ids)-len(todo)}
    async def read(factory, expected, start, end):
        if len(expected)>2:
            raise RuntimeError('timeout')
        remaining.difference_update(expected.values())
        return len(expected)
    fetch = AsyncMock(side_effect=read)
    monkeypatch.setitem(sys.modules,'pricing',SimpleNamespace(fetch_freight=fetch))
    monkeypatch.setitem(sys.modules,'run',SimpleNamespace(cost_download=Mock(),wait_capacity=Mock()))
    monkeypatch.setattr(check_cost,'missing_costs',AsyncMock(return_value=set()))
    monkeypatch.setattr(recovery,'inventory',AsyncMock(return_value=list(remaining)))
    monkeypatch.setattr(recovery,'freight_gaps',gaps)
    monkeypatch.setattr(recovery,'acquire',AsyncMock(return_value=Mock()))
    monkeypatch.setattr(recovery,'asyncio',SimpleNamespace(sleep=AsyncMock()))
    await recovery.recover(None,NOW,NOW,False)
    fetch.assert_not_awaited()
    await recovery.recover(None,NOW,NOW,True)
    assert not remaining and fetch.await_count == 3
    await recovery.recover(None,NOW,NOW,True)
    assert fetch.await_count == 3
    remaining.update(range(1,5))
    await recovery.recover(None,NOW,NOW,True,limit=2)
    assert remaining == {3,4}
    await recovery.recover(None,NOW,NOW,True,limit=2)
    assert not remaining and fetch.await_count == 5


@pytest.mark.anyio
async def test_history_cost_api_then_web_and_restart(recovery, board, monkeypatch, tmp_path):
    from types import SimpleNamespace
    import check_cost
    import run
    from app.core import timebase
    from app.modules.shipment import service
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.outbound_cost import web_totals
    from app.modules.order.jst_order_store import JstOrder
    from test_outbound_margin import outbound
    monkeypatch.setattr(timebase, "today_business", lambda: NOW.date())
    db, session = board
    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    sources = []
    for i in (1,2):
        data = outbound(i, None)
        data.update(order_type='普通订单,供销Plus', l_id=None)
        data['items'][0].update(sale_amount=None, sale_price=None)
        await service.upsert_shipment(session, data, now=NOW)
        db.add(JstOrder(order_id=i, ordered_at=NOW, synced_at=NOW,
                        payload=dict(amount=100, currency='CNY', unsupported_currency=False)))
        sources.append(data)
    db.commit()
    sources[0] = dict(sources[0], items=[dict(sources[0]['items'][0], cost_price=18)])
    api = AsyncMock(return_value=dict(records=sources, page=1, has_next=False))
    monkeypatch.setattr(service, '_read_page_default', api)
    web = Mock(return_value=[['2','35(100-60-5)']])
    monkeypatch.setattr(check_cost, 'read_costs', web)
    monkeypatch.setattr(check_cost, 'PROFILE_LOCK', tmp_path/'lock')
    monkeypatch.setattr(run, 'wait_capacity', Mock())
    monkeypatch.setitem(sys.modules, 'pricing', SimpleNamespace(fetch_freight=AsyncMock()))
    monkeypatch.setattr(recovery, 'asyncio', SimpleNamespace(sleep=AsyncMock()))
    def queue():
        return run.RetryQueue(tmp_path/'q', today=NOW.date())
    q = queue()
    q.save('cost', [999])
    q.close()
    monkeypatch.setattr(recovery, 'acquire', AsyncMock(side_effect=queue))
    start, end = recovery.bounds(date(2026,12,8), date(2026,12,8), NOW.date())
    for _ in range(2):
        await recovery.recover(factory, start, end, True)
    api.assert_awaited_once_with(dict(io_ids=[1,2], page_index=1))
    web.assert_called_once_with([2])
    ships = db.query(JstShipment).order_by(JstShipment.io_id).all()
    assert ships[0].raw['items'][0]['cost_price'] == 18
    assert await web_totals(session, ships) == {ships[1].id:60}
    q = queue()
    assert q.data['cost'] == [999]
    q.close()
