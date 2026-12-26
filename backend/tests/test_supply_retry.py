"""Scheduled retry checkpoints with isolated shipment/order tables and no external I/O."""
import importlib.util
import json
import sys
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.core import database, timebase
from app.core.config import settings
from app.modules.order.jst_order_store import JstOrder
from scripts import jst_paid_preflight as guard
from test_shipment_board import board, _seed, NOW


@pytest.fixture
def daily(monkeypatch, tmp_path):
    folder = Path(__file__).resolve().parents[2] / "ops/jst_paid"
    monkeypatch.syspath_prepend(str(folder))
    import check_cost
    monkeypatch.setattr(check_cost, "PROFILE_LOCK", tmp_path / "SingletonLock")
    monkeypatch.setitem(sys.modules, "jst_paid_preflight", guard)
    spec = importlib.util.spec_from_file_location("daily_retry", folder / "run.py")
    run = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run)
    monkeypatch.setattr(run, "RETRY_DIR", tmp_path / "state")
    return run


@pytest.mark.parametrize("hour", range(24))
def test_nightly_sales_window(daily, hour):
    from datetime import datetime
    expected = (date(2026, 12, 29), date(2027, 1, 1)) if hour in (0, 1, 3, 4, 5) else None
    assert daily.sales_window(datetime(2027, 1, 1, hour, 30)) == expected


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["timeout", "scope", "conflict", "expired", "login"])
async def test_pending_batches_save_independently(daily, monkeypatch, tmp_path, failure):
    from app.modules.order import pending_sales as pending
    from types import SimpleNamespace
    @asynccontextmanager
    async def factory():
        yield Mock(begin=factory)
    todo = {i:SimpleNamespace(o_id=i, shop_id="3", order_type="普通订单,供销Plus",
             status="WaitConfirm", raw={}, pay_amount=None) for i in range(1, 142)}
    saved = {}
    async def save(session, row, due, source):
        assert row.o_id not in saved
        saved[row.o_id] = source
        return 1
    monkeypatch.setattr(pending, "save", save)
    def api(k):
        return dict(order_id=k, shop_id="3", order_type="普通订单,供销Plus",
                    status="Delivering", is_split=False, amount=10)
    async def lookup(batch, _, *, bulk_only=False, initial=None):
        if bulk_only:
            return {k:api(k) for k in batch if k>40}, [k for k in batch if k<=40]
        if 1 in batch and failure == "timeout":
            raise TimeoutError
        return {}, sorted(batch)
    monkeypatch.setattr(daily, "pending_lookup", lookup)
    monkeypatch.setattr(daily, "wait_capacity", Mock())
    def export(batch):
        assert len(batch)<=20
        if failure=="login":
            raise daily.LoginRequired
        if 1 in batch and failure=="scope":
            raise daily.BatchScopeError
        raw=tmp_path/"batch.xlsx"
        raw.touch()
        return raw
    def parse(raw, batch, verify_scope):
        if 1 in batch and failure=="conflict":
            raise ValueError("invalid")
        return {k:10 for k in verify_scope(batch)}
    monkeypatch.setattr(daily, "export_batch", export)
    monkeypatch.setattr(daily, "pending_export", parse)
    monkeypatch.setattr(daily, "pending_web_scope", lambda ids: ids)
    queue=Mock()
    deadline=daily.time.monotonic()+300
    if failure=="login":
        with pytest.raises(daily.LoginRequired):
            await daily.process_pending(factory,todo,list(todo),deadline,queue)
        assert len(saved)==101
        return
    stats=await daily.process_pending(factory,todo,list(todo),-1 if failure=="expired" else deadline,queue)
    if failure=="expired":
        assert stats["deferred"]==141 and not saved
        return
    assert stats["written"]==131 and stats["failed"]==10
    assert saved[141]=="api" and saved[11]==saved[40]=="web"
    queue.keep.assert_called_once_with("pending",set(range(1,11)))
    assert not (tmp_path/"batch.xlsx").exists()


def test_rotate_persist_and_lock(daily):
    q = daily.RetryQueue(daily.RETRY_DIR)
    keys = q.schedule("confirmed", range(1, 301))
    q.rotate("confirmed", keys[:100])
    with pytest.raises(BlockingIOError):
        daily.RetryQueue(daily.RETRY_DIR)
    assert q.path.stat().st_mode & 0o777 == 0o600
    q.close()
    again = daily.RetryQueue(daily.RETRY_DIR)
    keys = again.schedule("confirmed", range(1, 401))
    assert keys[:50] == list(range(400, 350, -1))
    assert keys[50:100] == list(range(200, 150, -1))
    assert len(set(keys)) == len(keys) == 400
    again.keep("confirmed", {2,3})
    again.close()
    assert json.loads(again.path.read_text()) == {"confirmed":[3,2],"pending":[]}
    again.path.write_text('{"confirmed":[0],"pending":[]}')
    with pytest.raises(ValueError):
        daily.RetryQueue(daily.RETRY_DIR)


@pytest.mark.anyio
async def test_daily_carries_order_ids_across_cutoff_and_discards_completed(daily, board, monkeypatch):
    db, session = board
    rows = {}
    for k in range(1, 7):
        rows[k] = await _seed(db, session, k, o_id=k, order_type="普通订单,供销Plus",
                              status="WaitConfirm" if k in (4,5) else "Confirmed")

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()

    session.begin = factory
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(guard, "SessionLocal", factory)
    monkeypatch.setattr(database, "engine", Mock(dispose=AsyncMock()))
    monkeypatch.setattr(daily, "load_crm_environment", Mock())
    monkeypatch.setattr(daily, "wait_capacity", Mock())
    monkeypatch.setattr(daily, "verify_adjusted_sales", AsyncMock())
    monkeypatch.setattr(daily, "Path", Mock(return_value=Mock(read_text=lambda: "daily")))
    monkeypatch.setitem(sys.modules, "check_cost", Mock(schedule_costs=AsyncMock(), refresh_costs=AsyncMock()))
    monkeypatch.setattr(guard, "refresh_receivable_evidence", AsyncMock(return_value=0))
    monkeypatch.setattr(guard, "refresh_split_tracking", AsyncMock(return_value=0))
    monkeypatch.setattr(guard, "read_page", AsyncMock(side_effect=AssertionError("real API disabled")))
    monkeypatch.setattr(daily, "export_batch", Mock(side_effect=AssertionError("no browser")))
    monkeypatch.setattr(sys, "argv", ["run"])
    monkeypatch.setattr(settings, "jst_shipment_lookback_days", 1)
    monkeypatch.setattr(timebase, "today_business", lambda: date(2026,12,9))
    pending = AsyncMock(side_effect=TimeoutError())
    paid = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(daily, "pending_lookup", pending)
    monkeypatch.setattr(guard, "browser_candidates", paid)
    with pytest.raises(TimeoutError):
        await daily.main()
    state = daily.RETRY_DIR / "missing.json"
    saved = json.loads(state.read_text())
    assert set(saved["confirmed"]) == {1,2,3,6}
    assert set(saved["pending"]) == {4,5}

    def snapshot(k, **fields):
        db.add(JstOrder(order_id=k, ordered_at=NOW, synced_at=NOW, payload=fields))
    snapshot(1, amount=0, paid_amount=0)
    rows[2].status = "Cancelled"
    snapshot(3, is_split=True)
    rows[4].status = "Confirmed"
    db.commit()
    monkeypatch.setattr(timebase, "today_business", lambda: date(2026,12,18))
    pending.side_effect = None
    pending.return_value = ({5:dict(order_id=5, amount=100, shop_id="1001", order_type="供销Plus",
                                    status="Delivering", is_split=False)}, [])
    async def resolve(ids, **kwargs):
        assert ids == {4,6}
        for k in ids:
            snapshot(k, amount=100, paid_amount=100)
        db.commit()
        return []
    paid.side_effect = resolve
    await daily.main()
    assert pending.await_args.args[0] == [5]
    assert json.loads(state.read_text()) == {"confirmed":[], "pending":[], "split":[]}
    await daily.main()
    assert paid.await_count == pending.await_count == 2
    assert not list(daily.RETRY_DIR.glob("*.tmp"))


@pytest.mark.anyio
async def test_cost_checkpoint_restarts_after_timeout_and_rechecks_sale_zero(daily, board):
    from check_cost import refresh_costs, schedule_costs
    from test_outbound_margin import outbound
    from app.modules.shipment.service import upsert_shipment
    from app.modules.shipment.model import JstShipment
    import subprocess

    db, session = board
    for key in (1, 2, 3, 4):
        await upsert_shipment(session, outbound(key, 0 if key == 4 else None), now=NOW)
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    days = date(2026, 12, 8), date(2026, 12, 9)
    later = date(2026, 12, 16), date(2026, 12, 17)
    async def reader(params):
        return dict(records=[outbound(i, 30 if i in (3, 4) else None) for i in params['io_ids']],
                    page=1, has_next=False)
    api = AsyncMock(side_effect=reader)
    web = Mock(side_effect=subprocess.TimeoutExpired('web', 210))
    q = daily.RetryQueue(daily.RETRY_DIR)
    assert await schedule_costs(factory, *days, q) == [4, 3, 2, 1]
    args = dict(reader=api, web=web, wait_capacity=Mock())
    with pytest.raises(subprocess.TimeoutExpired):
        await refresh_costs(factory, *days, queue=q, **args)
    q.close()
    db.query(JstShipment).filter_by(io_id=2).one().status = 'Cancelled'
    db.commit()
    q = daily.RetryQueue(daily.RETRY_DIR)
    assert await schedule_costs(factory, *later, q) == [1]
    assert await refresh_costs(factory, *later, queue=q, deadline=-1, **args) == {1}
    assert api.await_count == 1
    assert await refresh_costs(factory, *later, queue=q, api_only=True, **args) == {1}
    assert web.call_count == 1
    web.side_effect = None
    web.return_value = [['1', '65(100-30-5)']]
    assert await refresh_costs(factory, *later, queue=q, **args) == set()
    assert q.data['cost'] == []
    assert await schedule_costs(factory, *days, q) == []
    assert api.await_count == 3
    q.close()


def test_old_checkpoint_adds_separate_cost_ids(daily):
    q = daily.RetryQueue(daily.RETRY_DIR)
    q.schedule("confirmed", [70])
    q.close()
    q = daily.RetryQueue(daily.RETRY_DIR)
    q.schedule("cost", range(1, 101))
    q.rotate("cost", list(range(51, 101)))
    keys = q.schedule("cost", range(1, 201))
    assert keys[:50] == list(range(200, 175, -1)) + list(range(50, 25, -1))
    q.keep("cost", {70})
    q.close()
    q = daily.RetryQueue(daily.RETRY_DIR)
    assert q.data == {"confirmed": [70], "pending": [], "cost": [70]}
    q.close()


@pytest.mark.anyio
async def test_only_unresolved_offline_shipments_are_carried(daily, board):
    db, session = board
    for k, kind in enumerate(["普通订单", "补发订单", "普通订单,供销Plus", "普通订单"], 1):
        await _seed(db, session, k, o_id=k, order_type=kind, shop_name="线下批发-测试")
    db.add(JstOrder(order_id=4, ordered_at=NOW, synced_at=NOW, payload=dict(amount=0, paid_amount=0)))
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session

    assert await daily.missing_offline(factory, [1, 2, 3, 4]) == {1}
    db.add(JstOrder(order_id=1, ordered_at=NOW, synced_at=NOW, payload=dict(amount=10, paid_amount=10)))
    db.commit()
    assert not await daily.missing_offline(factory, [1])


@pytest.mark.anyio
async def test_daily_amount_failure_keeps_cost_then_resumes_after_cutoff(daily, board, monkeypatch):
    import check_cost
    from app.modules.shipment import service
    from app.modules.shipment.outbound_cost import web_totals
    from test_outbound_margin import outbound

    db, session = board
    source = dict(outbound(70, None), order_type='普通订单,供销Plus', pay_amount=None)
    await service.upsert_shipment(session, source, now=NOW)
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    monkeypatch.setattr(database, 'SessionLocal', factory)
    monkeypatch.setattr(guard, 'SessionLocal', factory)
    monkeypatch.setattr(database, 'engine', Mock(dispose=AsyncMock()))
    monkeypatch.setattr(daily, 'load_crm_environment', Mock())
    monkeypatch.setattr(daily, 'wait_capacity', Mock())
    monkeypatch.setattr(daily, 'verify_adjusted_sales', AsyncMock())
    monkeypatch.setattr(daily, 'Path', Mock(return_value=Mock(read_text=lambda: 'daily')))
    monkeypatch.setattr(guard, 'refresh_receivable_evidence', AsyncMock(return_value=0))
    monkeypatch.setattr(guard, 'refresh_split_tracking', AsyncMock(return_value=0))
    monkeypatch.setattr(sys, 'argv', ['run'])
    monkeypatch.setattr(settings, 'jst_shipment_lookback_days', 1)
    monkeypatch.setattr(timebase, 'today_business', lambda: date(2026, 12, 9))
    api = AsyncMock(return_value=dict(records=[source], page=1, has_next=False))
    web = Mock(return_value=[['70', '60(100-35-5)']])
    monkeypatch.setattr(service, '_read_page_default', api)
    monkeypatch.setattr(check_cost, 'read_costs', web)
    from contextlib import nullcontext
    import cost_export
    monkeypatch.setattr(daily, 'cost_download', lambda ids: nullcontext(None))
    monkeypatch.setattr(cost_export, 'export_totals', lambda *a, **kw: {})
    paid = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr(guard, 'browser_candidates', paid)
    with pytest.raises(TimeoutError):
        await daily.main()
    web.assert_not_called()
    api.assert_awaited_once()
    path = daily.RETRY_DIR / 'missing.json'
    state = json.loads(path.read_text())
    assert state['cost'] == state['confirmed'] == [70]

    async def found(keys, **kwargs):
        assert keys == {70}
        db.add(JstOrder(order_id=70, ordered_at=NOW, synced_at=NOW, payload=dict(amount=100, paid_amount=100)))
        db.commit()
        return []
    paid.side_effect = found
    monkeypatch.setattr(timebase, 'today_business', lambda: date(2026, 12, 18))
    await daily.main()
    assert not any(json.loads(path.read_text()).values())
    ship = db.query(service.JstShipment).filter_by(io_id=70).one()
    assert await web_totals(session, [ship]) == {ship.id: 35}
    await daily.main()
    assert api.await_count == paid.await_count == 2
    web.assert_called_once_with([70])


@pytest.mark.parametrize('kind', ['pending', 'confirmed', 'offline', 'cost'])
def test_three_daily_checks_then_weekly_after_restart(daily, kind):
    from datetime import timedelta
    start = date(2026, 12, 29)
    checked = []
    for day in range(18):
        q = daily.RetryQueue(daily.RETRY_DIR, today=start + timedelta(days=day))
        keys = q.schedule(kind, [42])
        if keys:
            checked.append(day)
            q.checked(kind, keys)
            assert not q.schedule(kind, [42])
        assert q.data[kind] == [42]
        q.close()
    assert checked == [0, 1, 2, 9, 16]
    q = daily.RetryQueue(daily.RETRY_DIR, today=start + timedelta(days=18))
    assert q.schedule(kind, [42, 43]) == [43]
    q.keep(kind, [43])
    assert q.schedule(kind, [42]) == [42]
    q.close()


def test_timeout_before_completion_does_not_delay_retry(daily):
    for day in range(1, 6):
        q = daily.RetryQueue(daily.RETRY_DIR, today=date(2026, 12, day))
        keys = q.schedule('confirmed', [12])
        assert keys == [12]
        q.rotate('confirmed', keys)
        q.close()


@pytest.mark.anyio
async def test_weekly_cost_skip_and_new_cost_is_independent(daily, board):
    from check_cost import refresh_costs, schedule_costs
    from test_outbound_margin import outbound
    from app.modules.shipment.service import upsert_shipment
    db, session = board

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    days = date(2026, 12, 8), date(2026, 12, 9)
    await upsert_shipment(session, outbound(1, None), now=NOW)
    db.commit()
    calls = []
    async def api(params):
        calls.append(params['io_ids'])
        return dict(page=1, has_next=False, records=[
            outbound(i, None if i == 1 else 32) for i in params['io_ids']])
    for day in [9, 10, 11, 12, 13, 17, 18]:
        if day == 12:
            await upsert_shipment(session, outbound(2, None), now=NOW)
            db.commit()
        q = daily.RetryQueue(daily.RETRY_DIR, today=date(2026, 12, day))
        await schedule_costs(factory, *days, q)
        web = Mock(return_value=[['1', '未取得成本']])
        await refresh_costs(factory, *days, Mock(), queue=q, reader=api, web=web)
        assert q.data['cost'] == [1]
        assert web.call_count == int(day in (9, 10, 11, 18))
        q.close()
    assert calls == [[1], [1], [1], [2], [1]]


@pytest.mark.anyio
async def test_cost_browser_released_and_budget_reserved(daily, monkeypatch):
    import check_cost
    lock = Mock()
    sleep = AsyncMock()
    monkeypatch.setattr(check_cost, 'PROFILE_LOCK', lock)
    monkeypatch.setattr(check_cost, 'asyncio', Mock(sleep=sleep))
    monkeypatch.setattr(check_cost, 'time', Mock(monotonic=Mock(side_effect=[0, 0, 5, 5, 6])))
    lock.is_symlink.side_effect = [True, True, False]
    assert await check_cost.browser_available(300)
    sleep.assert_awaited_once_with(3)
    lock.is_symlink.side_effect = None
    lock.is_symlink.return_value = True
    assert not await check_cost.browser_available(216)
    assert sleep.await_args.args == (1,)
    lock.is_symlink.return_value = False
    assert await check_cost.browser_available(None)


@pytest.mark.anyio
async def test_old_web_cost_lost_on_sync_is_rechecked_only_once(daily, board):
    from check_cost import schedule_costs, refresh_costs
    from test_outbound_margin import outbound
    from app.modules.shipment.service import upsert_shipment
    from app.modules.shipment.model import JstShipment
    from app.modules.shipment.outbound_cost import web_totals
    db, session = board

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    early = date(2026, 12, 8), date(2026, 12, 9)
    late = date(2026, 12, 16), date(2026, 12, 19)
    source = outbound(1, None)
    await upsert_shipment(session, source.copy(), now=NOW)
    db.commit()
    q = daily.RetryQueue(daily.RETRY_DIR, today=early[1])

    async def read(params):
        assert params['io_ids'] == [1]
        return dict(records=[source], page=1, has_next=False)
    web = Mock(return_value=[['1', '55(100-40-5)']])
    assert await schedule_costs(factory, *early, q) == [1]
    assert not await refresh_costs(factory, *early, Mock(), queue=q, reader=read, web=web)
    q.close()
    source = dict(source, modified='2026-12-17 13:00:00')
    await upsert_shipment(session, source.copy(), now=NOW.replace(day=18))
    await upsert_shipment(session, outbound(2, None), now=NOW.replace(day=18))
    db.commit()
    q = daily.RetryQueue(daily.RETRY_DIR, today=late[1])
    assert await schedule_costs(factory, *late, q) == [1]
    assert await refresh_costs(factory, *late, Mock(), queue=q, deadline=-1) == {1}
    q.close()
    q = daily.RetryQueue(daily.RETRY_DIR, today=late[1])
    assert await schedule_costs(factory, *late, q) == [1]
    web.return_value = [['1', '53(100-42-5)']]
    assert not await refresh_costs(factory, *late, Mock(), queue=q, reader=read, web=web)
    await upsert_shipment(session, source.copy(), now=NOW.replace(day=19))
    db.commit()
    ship = db.query(JstShipment).filter_by(io_id=1).one()
    assert (await web_totals(session, [ship]))[ship.id] == 42
    assert not await schedule_costs(factory, *late, q)
    assert web.call_count == 2
    q.close()


@pytest.mark.anyio
async def test_half_hour_checks_late_shipments_once_and_respects_lock(daily, board, monkeypatch):
    from datetime import datetime, UTC, timedelta
    from app.modules.shipment import service
    from test_outbound_margin import outbound
    db, session = board
    now = datetime.now(UTC)
    monkeypatch.setattr(timebase, "now_business", lambda: now.replace(hour=1))
    for key in (91, 92, 93):
        await service.upsert_shipment(session, outbound(key, 0 if key != 93 else 8), now=NOW)
        db.query(service.JstShipment).filter_by(io_id=key).one().updated_at = (
            now - timedelta(days=5) if key == 92 else now)
        db.add(JstOrder(order_id=key, ordered_at=NOW, synced_at=NOW,
                        payload=dict(amount=100, paid_amount=100)))
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(database, "engine", Mock(dispose=AsyncMock()))
    monkeypatch.setattr(guard, "SessionLocal", factory)
    monkeypatch.setattr(daily, "load_crm_environment", Mock())
    monkeypatch.setattr(daily, "wait_capacity", Mock())
    monkeypatch.setattr(daily, "Path", Mock(return_value=Mock(read_text=lambda: "hourly")))
    monkeypatch.setattr(sys, "argv", ["run", "--hourly"])
    monkeypatch.setattr(daily, "verify_adjusted_sales", AsyncMock(side_effect=AssertionError()))
    monkeypatch.setattr(daily, "export_batch", Mock(side_effect=AssertionError()))
    api = AsyncMock(return_value=dict(records=[outbound(91, 12)], page=1, has_next=False))
    monkeypatch.setattr(service, "_read_page_default", api)
    locked = daily.RetryQueue(daily.RETRY_DIR)
    try:
        await daily.main()
        api.assert_not_awaited()
    finally:
        locked.close()
    await daily.main()
    await daily.main()
    api.assert_awaited_once_with(dict(io_ids=[91], page_index=1))
    assert json.loads((daily.RETRY_DIR / 'missing.json').read_text())['cost'] == []


@pytest.mark.anyio
async def test_recent_offline_only_missing_and_not_repeated_in_same_day(daily, board, monkeypatch):
    from datetime import datetime, UTC, timedelta
    db, session = board
    now = datetime.now(UTC)
    for key in (61, 62, 63):
        item = await _seed(db, session, key, o_id=key, shop_name='线下批发-测试')
        item.updated_at = now if key != 63 else now - timedelta(days=10)
    db.add(JstOrder(order_id=62, ordered_at=NOW, synced_at=NOW, payload=dict(amount=30, paid_amount=30)))
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session

    evidence = AsyncMock(return_value=0)
    monkeypatch.setattr(guard, 'refresh_receivable_evidence', evidence)
    q = daily.RetryQueue(daily.RETRY_DIR, today=date(2026, 12, 18))
    try:
        for _ in range(2):
            await daily.check_recent_offline(factory, q, now - timedelta(hours=2))
        evidence.assert_awaited_once_with([61], check=daily.wait_capacity)
        assert q.data['offline'] == [61]
    finally:
        q.close()


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["export", "formula"])
async def test_cost_scope_failure_isolated_and_only_commits_watched(daily, board, source, tmp_path, capsys):
    from openpyxl import Workbook
    from cost_export import FIELDS
    from check_cost import refresh_costs, watched, ScopeMismatch
    from test_outbound_margin import outbound
    from app.modules.shipment.service import upsert_shipment
    db, session = board
    for idx in range(1, 52):
        await upsert_shipment(session, outbound(idx, 0), now=NOW)
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    api_batches = []

    async def reader(params):
        api_batches.append(len(params['io_ids']))
        return dict(page=1, has_next=False, records=[outbound(k, 0) for k in params['io_ids']])

    def download(keys, *, cost):
        assert cost
        if 1 in keys:
            raise daily.BatchScopeError('scope')
        book = Workbook()
        book.active.append(FIELDS)
        for k in keys:
            book.active.append([k, '1001', 100, 'CNY', 'SKU-1', 2, 100, 0 if k == 2 else 30])
        path = tmp_path / "cost.xlsx"
        book.save(path)
        book.close()
        return path

    def formula(keys):
        if 1 in keys:
            if source == "export":
                pytest.fail("Do not reuse an unverified export scope")
            raise ScopeMismatch('scope')
        return [[str(k), '95(100-0-5)' if k == 2 else '35(100-60-5)'] for k in keys]

    daily.export_batch = download
    q = daily.RetryQueue(daily.RETRY_DIR, today=NOW.date())
    q.save('cost', list(range(1, 52)))
    try:
        left = await refresh_costs(factory, NOW.date(), NOW.date(), Mock(), reader=reader,
                                   web=formula, queue=q, export_reader=daily.cost_download if source == 'export' else None)
        assert api_batches == [50, 1]
        # Only 1 is invisible. Order 2 has an independent, balanced web
        # formula confirming zero; the outbound API zero alone is insufficient.
        from app.modules.shipment.model import JstShipment
        assert left == set(q.data['cost']) == {1}
        assert watched(q) == set(range(2, 52))
        assert db.query(JstShipment).filter_by(io_id=2).one().raw['_web_cost']['cost'] == '0'
        assert '_web_cost' not in db.query(JstShipment).filter_by(io_id=1).one().raw
        assert '返回零成本 1 笔' in capsys.readouterr().out
    finally:
        q.close()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["missing_line", "receipt", "scope", "mismatch", "foreign", "split"])
async def test_cost_fallback_independent_order_check(daily, board, mode):
    from check_cost import refresh_costs, ScopeMismatch
    from test_outbound_margin import outbound
    from app.modules.shipment.service import upsert_shipment
    from app.modules.shipment.model import JstShipment
    db, session = board
    source = outbound(1, None)
    if mode != "scope":
        source["items"][0].update(sale_amount=None, sale_price=None)
    if mode == "receipt":
        from app.modules.order.jst_paid import ExternalRecord, SYSTEM, EXPORT_KIND
        source.update(pay_amount=None, order_type="普通订单,供销Plus")
        db.add(ExternalRecord(system_type=SYSTEM, shop_id="*", object_type=EXPORT_KIND,
                              external_id="1", dedupe_key="1", amount=95, currency="CNY",
                              payload={"amount": "100"}, raw_digest="a"*64,
                              first_seen_at=NOW, last_seen_at=NOW))
    else:
        db.add(JstOrder(order_id=1, ordered_at=NOW, synced_at=NOW,
                        payload=dict(amount=100, currency="USD" if mode == "foreign" else "CNY",
                                     unsupported_currency=mode == "foreign", is_split=mode == "split")))
    await upsert_shipment(session, source, now=NOW)
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    api = AsyncMock(return_value=dict(page=1, has_next=False, records=[source]))
    export = Mock(side_effect=ScopeMismatch())
    web = Mock(return_value=[["1", "25(90-60-5)" if mode=="mismatch" else "35(100-60-5)"]])
    left = await refresh_costs(factory, date(2026,12,8), date(2026,12,9), Mock(),
                               reader=api, export_reader=export, web=web)
    if mode in ("foreign", "split"):
        web.assert_not_called()
    else:
        web.assert_called_once_with([1])
    if mode == "scope":
        export.assert_called_once_with([1])
    else:
        export.assert_not_called()
    proof = db.query(JstShipment).one().raw.get("_web_cost")
    if mode in ("scope", "missing_line", "receipt"):
        assert not left and proof["cost"] == "60"
    else:
        assert left == {1} and not proof


@pytest.mark.anyio
async def test_cost_subdivision_deadline_and_auth_stop(daily):
    from check_cost import scoped_batches, ScopeMismatch
    fetch = Mock(side_effect=ScopeMismatch())
    assert [v async for v in scoped_batches([1,2], fetch, Mock(), -1)] == []
    fetch.assert_not_called()
    assert [v async for v in scoped_batches(range(50), fetch, Mock(), None)] == []
    assert fetch.call_count == 15
    login = Mock(side_effect=daily.LoginRequired())
    with pytest.raises(daily.LoginRequired):
        async for _ in scoped_batches([1,2], login, Mock(), None):
            pytest.fail("login failure must stop all browser requests")
    login.assert_called_once()


@pytest.mark.anyio
async def test_seven_good_orders_survive_four_invisible_orders(daily):
    from check_cost import scoped_batches, ScopeMismatch
    good = set(range(1, 8))
    invisible = set(range(8, 12))

    def fetch(batch):
        if invisible.intersection(batch):
            raise ScopeMismatch()
        return {k: 30 for k in batch}

    accepted, blocked = set(), set()
    async for batch, results in scoped_batches(good | invisible, fetch, Mock(), None):
        if results is None:
            assert len(batch) == 1
            blocked.update(batch)
        else:
            assert not accepted.intersection(results)
            accepted.update(results)
    assert accepted == good
    assert blocked == invisible


@pytest.mark.anyio
async def test_changed_shipment_not_counted_as_saved(daily, board, capsys):
    from check_cost import refresh_costs, watched
    from test_outbound_margin import outbound
    from app.modules.shipment.service import upsert_shipment
    from app.modules.shipment.model import JstShipment
    db, session = board
    source = outbound(1, 0)
    await upsert_shipment(session, source, now=NOW)
    db.commit()

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    real_begin = factory.begin
    calls = 0

    @asynccontextmanager
    async def changing_begin():
        nonlocal calls
        calls += 1
        if calls == 2:
            db.query(JstShipment).one().raw_digest = 'a' * 64
            db.commit()
        async with real_begin() as current:
            yield current

    factory.begin = changing_begin
    q = daily.RetryQueue(daily.RETRY_DIR, today=NOW.date())
    try:
        q.save('cost', [1])
        api = AsyncMock(return_value=dict(page=1, has_next=False, records=[source]))
        left = await refresh_costs(factory, NOW.date(), NOW.date(), Mock(), queue=q, reader=api,
                                   web=lambda keys: [['1', '35(100-60-5)']])
        assert left == {1} and not watched(q)
        assert '入库复核通过 0 笔' in capsys.readouterr().out
    finally:
        q.close()


def test_pending_second_pass_only_once_and_never_ahead_of_new_orders(daily):
    q = daily.RetryQueue(daily.RETRY_DIR, today=date(2026, 12, 19))
    try:
        q.schedule("pending", range(1, 33))
        q.checked("pending", range(1, 19))
        fresh = q.schedule("pending", range(1, 33))
        assert len(fresh) == 14
        second = q.pending_retry(40 - len(fresh))
        assert set(second) == set(range(1, 19))
        assert not set(fresh).intersection(second)
    finally:
        q.close()
    q = daily.RetryQueue(daily.RETRY_DIR, today=date(2026, 12, 19))
    try:
        assert q.pending_retry(40) == []
        assert len(q.due("pending")) == 14
    finally:
        q.close()


@pytest.mark.anyio
@pytest.mark.parametrize("hour", [0, 2, 13])
async def test_sales_queue_only_runs_at_night(daily, monkeypatch, hour):
    from datetime import datetime
    from unittest.mock import MagicMock
    now = datetime(2027, 1, 1, hour)
    monkeypatch.setattr(timebase, "now_business", lambda: now)
    monkeypatch.setattr(sys, "argv", ["run", "--hourly"])
    monkeypatch.setattr(daily, "Path", Mock(return_value=Mock(read_text=lambda: "")))
    daily.wait_capacity = daily.load_crm_environment = Mock()
    queue = Mock(data={"confirmed": [17], "pending": [18]}, **{"schedule.return_value": []})
    daily.RetryQueue = Mock(return_value=queue)
    daily.gaps = AsyncMock(return_value=set())
    daily.check_recent_offline = daily.check_pending_lines = AsyncMock()
    daily.pending_sales = AsyncMock(return_value={})
    costs = Mock(schedule_costs=AsyncMock(), refresh_costs=AsyncMock())
    monkeypatch.setitem(sys.modules, "check_cost", costs)
    monkeypatch.setitem(sys.modules, "receivable_check", Mock(refresh=AsyncMock()))
    factory = MagicMock()
    factory.return_value.__aenter__.return_value.scalars = AsyncMock(return_value=Mock(all=lambda: [19]))
    monkeypatch.setattr(database, "SessionLocal", factory)
    monkeypatch.setattr(database, "engine", Mock(dispose=AsyncMock()))
    await daily.main()
    if hour == 0:
        costs.refresh_costs.assert_awaited_once()
        assert costs.refresh_costs.await_args.args[1:3] == (date(2026, 12, 29), now.date())
        assert daily.gaps.await_args_list[0].args[0] == {17, 18, 19}
        assert daily.pending_sales.await_args.args[1:] == (date(2026, 12, 29), now.date())
    else:
        costs.schedule_costs.assert_not_awaited()
        costs.refresh_costs.assert_not_awaited()
        queue.schedule.assert_not_called()
        queue.keep.assert_not_called()
        daily.pending_sales.assert_not_awaited()
        factory.assert_not_called()


def test_reuse_negative_profit_formula_only_for_matching_sale(daily):
    from decimal import Decimal
    from check_cost import pricing_cost
    item = dict(sku_id='A',qty=1,sale_amount=None)
    row = dict(o_id=12, shop_id='1001', order_type='普通订单,供销Plus', items=[item])
    line = dict(sku='A',quantity='1',price='21.4',gift=False)
    p = dict(shop_id='1001', amount='21.4', freight='0', estimated_freight='2.86',
             estimate_source='-0.26(21.4-18.8-2.86)', items=[line])
    due = Decimal('21.40')
    assert pricing_cost(row,p,due) == Decimal('18.8')
    for change in [dict(shop_id='2'),dict(freight='1'),dict(amount='12'),dict(estimated_freight='4'),
                   dict(estimate_source='0.26(21.4-18.8-2.86)'),dict(items=[line,line]),
                   *[dict(items=[dict(line,**x)]) for x in [dict(sku='B'),dict(quantity=2),dict(gift=True)]]]:
        assert pricing_cost(row,dict(p,**change),due) is None


@pytest.mark.anyio
async def test_targeted_replay_reuses_exact_proof_and_preserves_other_retries(daily,board,monkeypatch):
    from app.modules.order import distribution_evidence
    from app.modules.shipment.service import upsert_shipment
    from app.modules.shipment.outbound_cost import web_totals
    from test_outbound_margin import outbound
    from decimal import Decimal
    import check_cost, cost_export
    db,session=board
    source=outbound(1,None)
    source.update(order_type='普通订单,供销Plus')
    source['items'][0]['sale_amount']=None
    ship,_=await upsert_shipment(session,source,now=NOW)
    db.commit()
    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin=factory
    proof=dict(shop_id='1001',amount='100',freight='0',estimated_freight='5',
               estimate_source='35(100-60-5)',items=[dict(sku='SKU-1',quantity=2,price=50,gift=False)])
    monkeypatch.setattr(distribution_evidence,'lookup',AsyncMock(return_value={1:proof}))
    monkeypatch.setattr(cost_export,'eligible_cny_orders',AsyncMock(return_value={1}))
    q=daily.RetryQueue(daily.RETRY_DIR,today=NOW.date())
    try:
        q.save('cost',[1,2])
        q.checked('cost',[1,2])
        api=AsyncMock(return_value=dict(page=1,has_next=False,records=[source]))
        for retry in [False,True,True]:
            await check_cost.refresh_costs(factory,NOW.date(),NOW.date(),Mock(),queue=q,only_ids={1},
                 retry_selected=retry,reader=api,web=Mock(side_effect=AssertionError('unexpected browser')))
        api.assert_awaited_once()
        assert q.data['cost']==[2]
        assert (await web_totals(session,[ship]))[ship.id]==Decimal('60')
    finally:
        q.close()


@pytest.mark.anyio
async def test_quality_parts_excluded_from_sales_and_zero_retry_only(daily, board):
    from app.modules.shipment.service import daily_board
    from test_shipment_board import DAY8, DAY9
    from check_cost import missing_costs

    db, session = board
    @asynccontextmanager
    async def factory():
        yield session

    for i in range(1, 7):
        lines = [dict(ioi_id=i*10, sku_id="BFPJ" if i != 4 else "A", qty=1,
                      sale_price=10, sale_amount=10, cost_price=None if i == 6 else 0)]
        if i == 5:
            lines.append(dict(lines[0], ioi_id=51, sku_id="A"))
        saved = await _seed(db, session, i, o_id=i, so_id="123" if i == 2 else f"S123{i}",
                            labels="非质量问题" if i == 3 else "分销订单,质量问题❗❗❗,预发货",
                            pay_amount=str(10*len(lines)), items=lines)
        assert saved.pay_amount == 10*len(lines)
    result = await daily_board(session, start=DAY8, end=DAY9)
    assert result["shipment_count"] == 4
    assert await missing_costs(factory, list(range(1,7))) == {2,3,4,5,6}


@pytest.mark.anyio
async def test_no_snapshot_split_skips_ordinary_export_and_keeps_payment_gap(daily, board, monkeypatch, tmp_path):
    import check_cost
    import split_recovery
    from openpyxl import Workbook
    from app.modules.order.jst_paid import exported_supply_totals
    db, session = board
    for key in (31,32):
        await _seed(db, session, key, o_id=key, order_type='普通订单,供销Plus', pay_amount=None)

    @asynccontextmanager
    async def factory():
        yield session
        db.commit()
    factory.begin = factory
    monkeypatch.setattr(database,'SessionLocal',factory)
    monkeypatch.setattr(guard,'SessionLocal',factory)
    monkeypatch.setattr(database,'engine',Mock(dispose=AsyncMock()))
    monkeypatch.setattr(daily,'load_crm_environment',Mock())
    monkeypatch.setattr(daily,'Path',lambda p: Mock(read_text=lambda: 'daily') if p == '/proc/self/cgroup' else Path(p))
    monkeypatch.setattr(daily,'wait_capacity',Mock())
    monkeypatch.setattr(daily,'verify_adjusted_sales',AsyncMock())
    monkeypatch.setattr(guard,'refresh_receivable_evidence',AsyncMock(return_value=0))
    monkeypatch.setattr(guard,'refresh_split_tracking',AsyncMock(return_value=0))
    monkeypatch.setattr(check_cost,'schedule_costs',AsyncMock())
    monkeypatch.setattr(check_cost,'refresh_costs',AsyncMock())
    monkeypatch.setattr(sys,'argv',['run'])
    monkeypatch.setattr(settings,'jst_shipment_lookback_days',1)
    monkeypatch.setattr(timebase,'today_business',lambda: date(2026,12,9))
    async def missing(keys, *, offline_web, **kwargs):
        offline_web.update(keys)
        return sorted(keys)
    def scope(keys, *, split=False):
        assert keys == ({31,32} if split else {32})
        return {31} if split else {32}
    def export(ids):
        assert ids == [32]
        sheet = Workbook()
        sheet.active.append(['内部订单号','已付金额','币种','应付金额'])
        sheet.active.append(['32', '50', 'CNY', '50'])
        path = tmp_path / '订单_1.xlsx'
        sheet.save(path)
        return path
    monkeypatch.setattr(guard,'browser_candidates', missing)
    monkeypatch.setattr(daily,'pending_web_scope',scope)
    monkeypatch.setattr(daily,'export_batch',export)
    monkeypatch.setattr(split_recovery,'web_hints',lambda *args: {31:'original-1'})
    await daily.main()
    assert set(await exported_supply_totals(session, {31,32})) == {32}
    assert json.loads((daily.RETRY_DIR/'missing.json').read_text())['confirmed'] == [31]
    await daily.main()
