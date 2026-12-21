from contextlib import asynccontextmanager
from datetime import timedelta
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import select

from test_shipment_ledger import NOW, ledger, ExternalSyncWatermark, svc

OPS = Path(__file__).resolve().parents[2] / "ops"


def load(path):
    spec = importlib.util.spec_from_file_location("local_test", OPS / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def gate(tmp_path, monkeypatch):
    module = load("jst_relay/crm_jst_budget.py")
    for name in "0123":
        (tmp_path / name).touch()
    (tmp_path / "state").write_text("{}")
    clock = [10000.]
    now = lambda: clock[0]
    monkeypatch.setattr(module, "time", SimpleNamespace(time=now, monotonic=now,
                        sleep=lambda delay: clock.__setitem__(0, clock[0]+delay)))
    return module


def test_reserve_writes(gate, tmp_path):
    with gate.state(tmp_path) as data:
        data["calls"] = [(9999., False)] * 60
    with pytest.raises(gate.Busy):
        gate.reserve(tmp_path, False)
    assert gate.reserve(tmp_path, True) == 0
    assert gate.reserve(tmp_path, True) > 0


@pytest.mark.parametrize("write", [True, False])
def test_shared_cooldown_no_replay(gate, tmp_path, write):
    send = Mock(return_value=httpx.Response(429, headers={"Retry-After": "125"}))
    with httpx.Client(transport=httpx.MockTransport(send)) as transport:
        gate.guard(SimpleNamespace(_client=transport), write=write, folder=tmp_path)
        if write:
            assert transport.post("https://mock.invalid").status_code == 429
        else:
            with pytest.raises(gate.Busy):
                transport.get("https://mock.invalid")
        with pytest.raises(gate.Busy):
            gate.reserve(tmp_path, False)
        assert json.loads((tmp_path / "state").read_text())["until"] == 10125
        assert send.call_count == 1


@pytest.mark.anyio
async def test_failed_delta_replays_window(ledger):
    db, session = ledger
    calls = []

    async def read(params):
        calls.append(params)
        return dict(page=1, records=[], has_next=False)

    await svc.run_sync(session, incremental=True, now=NOW, reader=read)
    with pytest.raises(ValueError):
        await svc.run_sync(session, incremental=True, now=NOW+timedelta(minutes=5),
                           reader=AsyncMock(return_value={}))
    assert db.scalar(select(ExternalSyncWatermark.watermark)) == "2026-12-09 14:00:00"
    await svc.run_sync(session, incremental=True, now=NOW+timedelta(minutes=10), reader=read)
    assert calls[-1]["modified_begin"] == "2026-12-09 13:58:00"
    assert calls[-1]["modified_end"] == "2026-12-09 14:10:00"
    assert calls[-1]["date_type"] == 0


@pytest.mark.anyio
async def test_hourly_rechecks_api_and_pauses_login(monkeypatch, tmp_path):
    from app.core import database
    from app.modules.notification import service
    from scripts import jst_paid_preflight as preflight
    monkeypatch.syspath_prepend(str(OPS / "jst_paid"))
    job = load("jst_paid/run.py")
    from app.core import timebase
    monkeypatch.setattr(timebase, "now_business", lambda: NOW.replace(hour=1))
    monkeypatch.setattr(sys, "argv", ["run", "--hourly"])
    monkeypatch.setitem(sys.modules, "jst_paid_preflight", preflight)
    monkeypatch.setattr(Path, "read_text", lambda path: "" if str(path)=="/proc/self/cgroup" else path.read_bytes().decode())
    job.RETRY_DIR = tmp_path / "retry"
    job.check_capacity = job.load_crm_environment = Mock()
    monkeypatch.setattr(database, "engine", Mock(dispose=AsyncMock()))

    @asynccontextmanager
    async def session():
        yield Mock(scalars=AsyncMock(return_value=Mock(all=lambda: [1, 1])))

    session.begin = session
    monkeypatch.setattr(database, "SessionLocal", session)
    monkeypatch.setattr(service, "notify_roles", AsyncMock())
    monkeypatch.setattr(preflight, "unresolved", AsyncMock(side_effect=lambda group: group))
    api = AsyncMock(side_effect=[RuntimeError("限流"), [1], [1]])
    monkeypatch.setattr(preflight, "browser_candidates", api)
    job.export_batch = Mock(side_effect=job.LoginRequired("登录已失效"))
    job.verify_adjusted_sales = AsyncMock()
    job.check_recent_offline = AsyncMock()
    monkeypatch.setitem(sys.modules, "check_cost", Mock(schedule_costs=AsyncMock(), refresh_costs=AsyncMock()))
    with pytest.raises(RuntimeError, match="限流"):
        await job.main()
    job.export_batch.assert_not_called()
    with pytest.raises(job.LoginRequired):
        await job.main()
    with pytest.raises(RuntimeError, match="等待管理员"):
        await job.main()
    job.export_batch.assert_called_once_with([1])
    service.notify_roles.assert_awaited_once()
    job.verify_adjusted_sales.assert_not_awaited()
    assert json.loads((job.RETRY_DIR / "missing.json").read_text())["confirmed"] == [1]


def test_order_overlap_and_missing_id_cooldown(monkeypatch):
    from app.modules.order import jst_order_sync as sync
    monkeypatch.setattr(sync, "_last_success_at", NOW)
    assert sync._sync_window(NOW + timedelta(minutes=5))[0] == NOW - timedelta(minutes=2)
    monkeypatch.setattr(sync, "_recent_misses", {10: 5, 11: 20})
    monkeypatch.setattr(sync, "time", SimpleNamespace(monotonic=lambda: 10))
    assert sync._cooling_ids() == (11,)


@pytest.mark.anyio
async def test_directory_requires_complete_batches(monkeypatch):
    read = AsyncMock(side_effect=[dict(items=[1], next_page=11), dict(items=[2], next_page=None),
                                  dict(items=[1], next_page=11), dict(items=[2])])
    monkeypatch.setattr(svc, "_read_drp_batch", read)
    assert await svc._read_all_drp_partners() == [1, 2]
    assert [call.args[0] for call in read.await_args_list] == [1, 11]
    with pytest.raises(ValueError):
        await svc._read_all_drp_partners()
