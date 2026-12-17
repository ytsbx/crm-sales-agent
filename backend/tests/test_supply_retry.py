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
    monkeypatch.setitem(sys.modules, "jst_paid_preflight", guard)
    spec = importlib.util.spec_from_file_location("daily_retry", folder / "run.py")
    run = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run)
    monkeypatch.setattr(run, "RETRY_DIR", tmp_path / "state")
    return run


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
    monkeypatch.setitem(sys.modules, "check_cost", Mock(refresh_costs=AsyncMock()))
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
    assert json.loads(state.read_text()) == {"confirmed":[], "pending":[]}
    await daily.main()
    assert paid.await_count == pending.await_count == 2
    assert not list(daily.RETRY_DIR.glob("*.tmp"))
