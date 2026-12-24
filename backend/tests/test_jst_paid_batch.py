import sys
from unittest.mock import AsyncMock, Mock

import pytest

from scripts import export_jst_supply_paid as export


@pytest.mark.parametrize("page, expected", [
    ("总共 1 页 20 条记录", 20),
    ("每页记录数 共 100条 1/2页", 100),
    ("每页记录数 共 95条 2/2页", 95),
    ("单号 1234567", None),
])
def test_result_count(page, expected):
    assert export.result_count(page) == expected


def test_export_reuses_session_across_batches(monkeypatch, tmp_path):
    orders = list(range(7100000, 7100237))
    monkeypatch.setattr(sys, "argv", ["export", "--browser", "edge", "--inbox",
                                      str(tmp_path), *map(str, orders + orders[:5])])
    monkeypatch.setattr(export, "browser_candidates", AsyncMock(return_value=orders))
    browser = Mock(return_value='{"session_id":"local"}')
    monkeypatch.setattr(export, "bsk", browser)
    monkeypatch.setattr(export, "navigate_orders", Mock())
    batches = []
    monkeypatch.setattr(export, "run_export", lambda session, ids, *_: batches.append(ids))
    export.main()
    assert [len(group) for group in batches] == [100, 100, 37]
    assert set.union(*batches) == set(orders)
    assert browser.call_count == 2
    browser.assert_called_with("session", "stop", "local")


def test_same_count_different_ids_not_published(monkeypatch, tmp_path):
    requested = set(range(7100000, 7100100))
    value = ",".join(map(str, sorted(requested)))
    page = (f'@e1 textbox "内部订单号" ="{value[:200]}"\n'
            '每页记录数 共 100条 1/2页\nStaticText "7100000"\n'
            '@e2 button "导出订单" [ctx: 菜单]\n@e3 button "导出所有符合条件的订单"\n'
            '正在操作导出订单\n@e4 button "确认"')
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    monkeypatch.setattr(export, "get_view", lambda _: ("test", page))
    monkeypatch.setattr(export, "bsk", Mock())
    def click(session, ctx, command, ref, *args):
        if ref == "@e4":
            (tmp_path / "订单_test.xlsx").touch()
    monkeypatch.setattr(export, "input_action", click)
    monkeypatch.setattr(export, "read_export", lambda _: dict.fromkeys(range(7100001, 7100101), 10))
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(export, "time", Mock(monotonic=lambda: next(clock)))
    with pytest.raises(RuntimeError, match="没有找到单号"):
        export.run_export("local", requested, tmp_path, inbox, False)
    assert not list(inbox.iterdir())


@pytest.mark.anyio
async def test_only_missing_after_both_queries_reaches_browser(monkeypatch):
    from scripts import jst_paid_preflight as guard
    # 1 已有有效金额，2 接口明确 0，3 按线上单号查到，4 缺失，5 在查询期间同步。
    async def gaps(ids, **kwargs):
        if 1 in ids:
            return {2: {'A'}, 3: {'B'}, 4: set(), 5: set()}
        return {i: set() for i in ids if i != 5}
    monkeypatch.setattr(guard, 'unresolved', gaps)
    reader = AsyncMock(side_effect=[
        {'items': [{'order_id': '2', 'paid_amount': '0', 'amount': '25'}], 'has_next': True},
        {'items': [{'order_id': '3', 'paid_amount': None}], 'has_next': False},
        {'items': [{'order_id': '3', 'paid_amount': '10', 'amount': '10'}, {'order_id': '6', 'paid_amount': '5'}],
         'has_next': False},
        {'items': [], 'has_next': False},
        {'items': [], 'has_next': False},
    ])
    monkeypatch.setattr(guard, 'read_page', reader)
    assert await guard.browser_candidates({1, 2, 3, 4, 5}, persist=False) == [4]
    assert reader.await_args_list[0].args[0]['o_ids'] == [2, 3, 4, 5]
    assert reader.await_args_list[1].args[0]['page_index'] == 2
    assert reader.await_args_list[2].args[0]['so_ids'] == ['B']


@pytest.mark.anyio
@pytest.mark.parametrize('error', [
    TimeoutError(), ValueError('接口失败'),
    {'items': [], 'has_next': True},
    {'items': [{'order_id': '42', 'paid_amount': '1', 'unsupported_currency': True}], 'has_next': False},
    {'items': [{'order_id': '43', 'paid_amount': '1'}], 'has_next': False},
])
async def test_ambiguous_api_never_becomes_browser_task(error, monkeypatch):
    from scripts import jst_paid_preflight as guard
    monkeypatch.setattr(guard, 'unresolved', AsyncMock(return_value={42: set()}))
    monkeypatch.setattr(guard, 'read_page', AsyncMock(side_effect=[error]))
    with pytest.raises((ValueError, TimeoutError)):
        await guard.browser_candidates({42})


def test_cli_no_browser_for_zero_remaining(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, 'argv', ['export', '--browser', 'edge', '--inbox', str(tmp_path), '42'])
    monkeypatch.setattr(export, 'browser_candidates', AsyncMock(return_value=[]))
    browser = Mock()
    monkeypatch.setattr(export, 'bsk', browser)
    export.main()
    browser.assert_not_called()


def test_resource_guard(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'ops/jst_paid'))
    import resource_guard
    files = {'meminfo': 'MemAvailable: 1800000 kB\nSwapFree: 900000 kB\nSwapTotal: 3000000 kB',
             'cgroup': '0::/system.slice/crm-jst-paid-export.service', 'memory.max': '1073741824'}
    monkeypatch.setattr(Path, 'read_text', lambda p: files[p.name])
    monkeypatch.setattr(resource_guard, 'disk_usage', lambda _: SimpleNamespace(free=3 * 1024**3))
    monkeypatch.setattr(resource_guard.os, 'getloadavg', lambda: (0, 0, 0), raising=False)
    resource_guard.check_capacity(browser=True)
    files['memory.max'] = str(3 * 1024**3)
    resource_guard.check_capacity(browser=True)
    files['memory.max'] = str(3 * 1024**3 + 1)
    with pytest.raises(RuntimeError, match='上限'):
        resource_guard.check_capacity(browser=True)
    files['memory.max'] = 'max'
    with pytest.raises(RuntimeError, match='上限'):
        resource_guard.check_capacity(browser=True)
    files['meminfo'] = files['meminfo'].replace('1800000', '1200000')
    resource_guard.check_capacity()
    with pytest.raises(RuntimeError, match='可用内存'):
        resource_guard.check_capacity(browser=True)
    files['meminfo'] = files['meminfo'].replace('900000', '0')
    with pytest.raises(RuntimeError, match='交换空间'):
        resource_guard.check_capacity()


@pytest.mark.anyio
async def test_supply_preflight_needs_due_even_before_claim(monkeypatch):
    from contextlib import asynccontextmanager
    from decimal import Decimal
    from scripts import jst_paid_preflight as guard

    @asynccontextmanager
    async def session():
        rows = Mock()
        rows.all.return_value = [(1, "a", {}), (2, "b", {"amount": "0", "paid_amount": "0"}),
                                 (3, "c", {"status": "Cancelled"})]
        yield Mock(execute=AsyncMock(return_value=rows))

    monkeypatch.setattr(guard, "SessionLocal", session)
    monkeypatch.setattr(guard, "exported_supply_totals", AsyncMock(return_value={1: (Decimal(10), None)}))
    assert await guard.unresolved({1, 2, 3}) == {1: {"a"}}


def test_supply_history_window_preserves_daily_scope(monkeypatch):
    from datetime import date
    from pathlib import Path
    import importlib.util
    folder = Path(__file__).resolve().parents[2] / "ops/jst_paid"
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location("supply_run", folder / "run.py")
    run = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run)
    today = date(2026, 12, 15)
    assert run.supply_window(today, 7) == (date(2026, 12, 8), today)
    assert run.supply_window(today, 7, date(2026, 6, 23)) == (date(2026, 6, 17), date(2026, 6, 24))
    with pytest.raises(ValueError):
        run.supply_window(today, 7, today)


@pytest.mark.anyio
async def test_probe_window_checks_all_batches_without_ingest(monkeypatch, tmp_path):
    import importlib.util
    from pathlib import Path
    from contextlib import asynccontextmanager
    from app.core import database, timebase
    from app.modules.order import jst_paid
    from scripts import jst_paid_preflight as preflight
    folder = Path(__file__).resolve().parents[2] / "ops/jst_paid"
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location("probe", folder / "run.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    for hour in (1, 5, 9):
        with pytest.raises(RuntimeError):
            probe.check_probe_time(hour)
    monkeypatch.setattr(sys, "argv", ["run", "--verify-window"])
    monkeypatch.setitem(sys.modules, "jst_paid_preflight", preflight)
    monkeypatch.setattr(probe, "check_capacity", Mock())
    monkeypatch.setattr(probe, "load_crm_environment", Mock())
    monkeypatch.setattr(timebase, "now_business", lambda: __import__("datetime").datetime(2026, 12, 17, 2))
    monkeypatch.setattr(database, "engine", Mock(dispose=AsyncMock()))
    monkeypatch.setattr("sqlalchemy.event.listens_for", lambda *a: lambda fn: fn)
    ids = list(range(1, 52))

    @asynccontextmanager
    async def fake_session():
        yield Mock(scalars=AsyncMock(return_value=Mock(all=lambda: ids)))

    monkeypatch.setattr(database, "SessionLocal", fake_session)
    monkeypatch.setattr(preflight, "unresolved", AsyncMock(side_effect=lambda group: group))
    api = AsyncMock(return_value=ids)
    monkeypatch.setattr(preflight, "browser_candidates", api)
    ingest = AsyncMock()
    monkeypatch.setattr(jst_paid, "ingest_export", ingest)
    batches = []

    def export_batch(batch):
        batches.append(batch)
        f = tmp_path / "test.xlsx"
        f.touch()
        return f

    def read_export(path, dues):
        dues.update(dict.fromkeys(batches[-1], 0))
        return dues.copy()

    monkeypatch.setattr(probe, "export_batch", export_batch)
    monkeypatch.setattr(jst_paid, "read_export", read_export)
    await probe.main()
    assert api.await_args.kwargs["persist"] is False
    assert list(map(len, batches)) == [50, 1]
    ingest.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.anyio
async def test_single_api_rechecks_only_remaining_before_browser(monkeypatch):
    from scripts import jst_paid_preflight as guard

    async def gaps(ids, cached=None):
        if cached is not None:
            cached[1] = ({"paid_amount": "0"}, set())
        return {i: set() for i in ids}

    monkeypatch.setattr(guard, "unresolved", gaps)
    reader = AsyncMock(side_effect=[
        {"items": [{"order_id": "1", "amount": "5"}], "has_next": False},
        {"items": [{"order_id": "2", "amount": "0", "paid_amount": "0"}], "has_next": False},
        {"items": [{"order_id": "3", "is_split": True}], "has_next": False},
        {"items": [], "has_next": False},
    ])
    monkeypatch.setattr(guard, "read_page", reader)
    assert await guard.browser_candidates({1, 2, 3, 4}, persist=False) == [4]
    assert [c.args[0].get("o_id") for c in reader.await_args_list] == [None, 2, 3, 4]


@pytest.mark.anyio
@pytest.mark.parametrize("last", [TimeoutError(), {"items": [], "has_next": True},
    {"items": [{"order_id": "42", "invalid_payment_fields": True}], "has_next": False},
    {"items": [{"order_id": "42", "amount": "55"}], "has_next": False}])
async def test_single_api_failure_or_conflict_blocks_web(monkeypatch, last):
    from scripts import jst_paid_preflight as guard
    monkeypatch.setattr(guard, "unresolved", AsyncMock(return_value={42: set()}))
    monkeypatch.setattr(guard, "read_page", AsyncMock(side_effect=[
        {"items": [{"order_id": "42", "amount": "50"}], "has_next": False}, last]))
    with pytest.raises((TimeoutError, ValueError)):
        await guard.browser_candidates({42}, persist=False)


@pytest.mark.anyio
async def test_single_rechecks_bounded_and_fail_closed(monkeypatch):
    import asyncio
    from scripts import jst_paid_preflight as guard

    calls = []
    active = peak = 0

    async def query(params):
        nonlocal active, peak
        if "o_id" in params:
            calls.append(params["o_id"])
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            if params["o_id"] == 3:
                raise TimeoutError
        return {"items": [], "has_next": False}

    ids = set(range(1, 8))
    monkeypatch.setattr(guard, 'unresolved', AsyncMock(return_value={i: set() for i in ids}))
    monkeypatch.setattr(guard, 'read_page', query)
    with pytest.raises(TimeoutError):
        await guard.browser_candidates(ids, persist=False)
    assert peak == 2 and active == 0
    assert calls == [1, 2, 3, 4]


def test_verify_single_orders_complete_only():
    from app.modules.order.jst_order_read import verify_single_orders
    client = Mock()
    client._signed_request.return_value = dict(code=0, orders=[], page_index=1, has_next=False)
    assert verify_single_orders(client, [5, 6])["checked_ids"] == [5, 6]
    assert client._signed_request.call_count == 2
    for bad in ([1, 1], [0], list(range(1, 12))):
        with pytest.raises(ValueError):
            verify_single_orders(client, bad)
    client._signed_request.return_value.update(has_next=True)
    with pytest.raises(ValueError):
        verify_single_orders(client, [5])


@pytest.mark.anyio
async def test_reuse_single_order_requires_complete_id_ack(monkeypatch):
    from scripts import jst_paid_preflight as guard
    monkeypatch.setattr(guard, "unresolved", AsyncMock(return_value={1: set(), 2: set()}))
    mock = AsyncMock(side_effect=[dict(items=[],has_next=False),
                                  dict(items=[],has_next=False,checked_ids=[1])])
    monkeypatch.setattr(guard, "read_page", mock)
    with pytest.raises(ValueError, match="逐单核对"):
        await guard.browser_candidates({1,2}, persist=False, reuse_client=True)


def test_supply_web_scope_rejects_cancelled_mixed_and_foreign(tmp_path):
    from scripts.jst_paid_preflight import validate_web_scope
    from openpyxl import Workbook
    path = tmp_path / 'check.xlsx'
    for kind, status, currency in [('普通订单','已发货','人民币'), ('补发订单','已发货','CNY'),
                                   ('普通订单','已合并','CNY'), ('普通订单','已发货','USD')]:
        w = Workbook()
        w.active.append(['内部订单号','订单类型','订单状态','币种'])
        w.active.append(['123',kind,status,currency])
        w.save(path)
        if currency == '人民币':
            validate_web_scope(path, {123})
            with pytest.raises(ValueError):
                validate_web_scope(path, {124})
        else:
            with pytest.raises(ValueError):
                validate_web_scope(path, {123})


def test_standalone_paid_script_registers_quote_fk():
    import subprocess
    from pathlib import Path
    subprocess.run([sys.executable, "-c",
                    "from scripts.jst_paid_preflight import JstOrder; "
                    "assert {fk.column.table.name for fk in JstOrder.__table__.foreign_keys} >= {'quote_versions'}"],
                   cwd=Path(__file__).resolve().parents[1], check=True)


@pytest.mark.anyio
async def test_recheck_after_transient_failure_never_skips_api(monkeypatch):
    from scripts import jst_paid_preflight as guard
    monkeypatch.setattr(guard.asyncio, "sleep", AsyncMock())
    reader = AsyncMock(side_effect=[ValueError('聚水潭订单页读取失败，未导入本批'),
                                    dict(items=[],has_next=False,checked_ids=[1])])
    monkeypatch.setattr(guard, "read_page", reader)
    assert await guard.lookup({"verify_o_ids":[1]}, {1}, lambda: None) == {}
    assert reader.await_count == 2


@pytest.mark.anyio
async def test_negative_replacement_does_not_trigger_browser_or_block_other_receipts(monkeypatch):
    from scripts import jst_paid_preflight as guard
    reader = AsyncMock(side_effect=[dict(items=[dict(order_id=1, order_type="补发订单,供销Plus",
                                                    amount="-35", paid_amount="0")],has_next=False),
                                    dict(items=[],has_next=False,checked_ids=[2])])
    monkeypatch.setattr(guard,"read_page",reader)
    async def gaps(ids, cached=None):
        return {k:set() for k in ids}
    monkeypatch.setattr(guard,"unresolved",gaps)
    assert await guard.browser_candidates({1,2},persist=False,reuse_client=True) == [2]


@pytest.mark.anyio
async def test_missing_tracking_only_accepts_matching_outbound(monkeypatch):
    from contextlib import asynccontextmanager
    from scripts import jst_paid_preflight as guard
    from app.modules.shipment import service
    slip = Mock(raw={})
    @asynccontextmanager
    async def session():
        yield Mock(execute=AsyncMock(return_value=Mock(all=lambda:[(1,2,'3','way')])),
                   scalar=AsyncMock(return_value=slip))
    session.begin=session
    monkeypatch.setattr(guard,'SessionLocal',session)
    for tracking in ['wrong','way','way']:
        reader = AsyncMock(return_value=dict(page=1,has_next=False,records=[
            dict(io_id=1,o_id=2,shop_id='3',status='Confirmed',l_id=tracking)]))
        monkeypatch.setattr(service,'_read_page_default',reader)
        expected = int(tracking == 'way' and not slip.raw)
        assert await guard.refresh_split_tracking([2]) == expected
    assert slip.raw == {'l_id':'way'}


@pytest.mark.anyio
async def test_daily_paid_evidence_uses_same_bounds_as_export(monkeypatch, tmp_path):
    from contextlib import asynccontextmanager
    from datetime import date
    from pathlib import Path
    import importlib.util
    from app.core import database, timebase
    from app.core.config import settings
    from app.modules.shipment import service as shipment_service
    from scripts import jst_paid_preflight as preflight
    folder = Path(__file__).resolve().parents[2] / "ops/jst_paid"
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location("daily_paid", folder / "run.py")
    daily = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(daily)
    monkeypatch.setattr(sys, "argv", ["run"])
    monkeypatch.setitem(sys.modules, "jst_paid_preflight", preflight)
    monkeypatch.setattr(daily, "RETRY_DIR", tmp_path / "retry")
    if sys.platform == "win32":
        # This query-window test needs an empty queue, without POSIX file locks.
        queue = Mock(data={"confirmed": [], "pending": []})
        queue.schedule.return_value = []
        monkeypatch.setattr(daily, "RetryQueue", Mock(return_value=queue))
    monkeypatch.setattr(daily, "Path", Mock(return_value=Mock(read_text=lambda: "daily")))
    monkeypatch.setattr(daily, "wait_capacity", Mock())
    monkeypatch.setattr(daily, "load_crm_environment", Mock())
    monkeypatch.setattr(daily, "verify_adjusted_sales", AsyncMock())
    monkeypatch.setattr(shipment_service, "_board_amounts", AsyncMock(return_value=({}, {}, {})))
    cost = AsyncMock()
    monkeypatch.setitem(sys.modules, "check_cost", Mock(schedule_costs=AsyncMock(), refresh_costs=cost))
    monkeypatch.setattr(database, "engine", Mock(dispose=AsyncMock()))
    monkeypatch.setattr(timebase, "today_business", lambda: date(2026, 12, 17))
    monkeypatch.setattr(settings, "jst_shipment_lookback_days", 3)
    queries = []

    async def capture(stmt):
        queries.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))
        return Mock(all=lambda: [])

    @asynccontextmanager
    async def fake_session():
        yield Mock(scalars=capture)

    monkeypatch.setattr(database, "SessionLocal", fake_session)
    await daily.main()
    assert len(queries) == 3
    pending = queries[-1]
    assert "WaitConfirm" in pending and "created" in pending
    assert "2026-12-14" in pending and "2026-12-17" in pending
    for sql in queries[:2]:
        assert "io_date >= " in sql and "io_date < " in sql
        for day in (14, 17):
            assert str(timebase.business_day_start(2026, 12, day)) in sql
    cost.assert_awaited_once()


def test_pending_export_requires_consistent_evidence_on_every_row(monkeypatch, tmp_path):
    from pathlib import Path
    import importlib.util
    from openpyxl import Workbook
    from scripts import jst_paid_preflight as guard

    folder = Path(__file__).resolve().parents[2] / "ops/jst_paid"
    monkeypatch.syspath_prepend(str(folder))
    monkeypatch.setitem(sys.modules, "jst_paid_preflight", guard)
    spec = importlib.util.spec_from_file_location("daily_paid", folder / "run.py")
    daily = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(daily)
    path = tmp_path / "pending.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["内部订单号", "应付金额", "已付金额", "订单类型", "订单状态", "是否拆单", "是否合并"])
    sheet.append([1, 10, 10, "供销Plus", "待发货", "否", "否"])
    sheet.append([2, 0, 0, "供销Plus", "已发货", "否", "否"])
    sheet.append([1, 10, 10, "供销Plus", "待发货", "是", "否"])
    sheet.append([3, 15, 15, "供销Plus", "发货中", None, "否"])
    book.save(path)
    assert daily.pending_export(path, {1, 2, 3}) == {2: 0}
    sheet.cell(1, 7).value = "是否拆单"
    book.save(path)
    assert not daily.pending_export(path, {1, 2, 3})
    assert not daily.pending_export(path, {1, 2, 3}, verify_scope=lambda _: pytest.fail("重复列"))
    sheet.delete_cols(4, 4)
    book.save(path)
    assert not daily.pending_export(path, {1, 2, 3})
    assert daily.pending_export(path, {1, 2, 3}, verify_scope=lambda ids: ids - {1}) == {2: 0, 3: 15}
    sheet.cell(1, 4).value = "是否合并"
    for i, flag in enumerate(["否", "否", "是", None], 2):
        sheet.cell(i, 4).value = flag
    book.save(path)
    assert daily.pending_export(path, {1, 2, 3}, verify_scope=lambda ids: ids) == {2: 0}


@pytest.mark.anyio
async def test_pending_due_rechecks_paid_only_but_not_zero_or_split(monkeypatch):
    import importlib.util
    from pathlib import Path
    from scripts import jst_paid_preflight as guard
    folder = Path(__file__).resolve().parents[2] / "ops/jst_paid"
    monkeypatch.syspath_prepend(str(folder))
    monkeypatch.setitem(sys.modules, "jst_paid_preflight", guard)
    spec = importlib.util.spec_from_file_location("paid_daily", folder / "run.py")
    daily = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(daily)
    todo = {k: Mock(so_id="online", shop_id="3") for k in (1, 2, 3, 4)}
    partial = dict(paid_amount=49, shop_id="3", status="Sent", is_split=False, order_type="供销Plus")
    reader = AsyncMock(side_effect=[
        {1: partial, 2: dict(partial, amount=0), 3: dict(partial, is_split=True)}, {},
        {1: dict(partial, amount=49)}])
    monkeypatch.setattr(guard, "lookup", reader)
    found, missing = await daily.pending_lookup(list(todo), todo)
    assert found[1]["amount"] == 49 and missing == [4]
    assert reader.await_args_list[1].args[1] == {1, 4}
    assert reader.await_args_list[2].args[0] == {"verify_o_ids": [1, 4]}


@pytest.mark.anyio
async def test_pending_sales_api_only_and_timeout(monkeypatch):
    import importlib.util
    from contextlib import asynccontextmanager
    from datetime import date
    from pathlib import Path
    from app.modules.order import pending_sales
    from app.modules.shipment import service
    from scripts import jst_paid_preflight as guard

    folder = Path(__file__).resolve().parents[2] / "ops/jst_paid"
    monkeypatch.syspath_prepend(str(folder))
    monkeypatch.setitem(sys.modules, "jst_paid_preflight", guard)
    spec = importlib.util.spec_from_file_location("paid_daily", folder / "run.py")
    daily = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(daily)
    from types import SimpleNamespace
    rows = [SimpleNamespace(o_id=k, id=k, status="WaitConfirm", order_type="普通订单,供销Plus",
                 raw={}, shop_id="3", pay_amount=None) for k in range(1,42)]
    @asynccontextmanager
    async def factory():
        yield Mock(scalars=AsyncMock(return_value=Mock(all=lambda:rows)), begin=factory)
    monkeypatch.setattr(service, "_board_amounts", AsyncMock(return_value=({}, {i:i for i in range(1,42)}, {})))
    found = {k:dict(order_id=k, shop_id="3", status="Sent", order_type="供销Plus",
                    is_split=k>19, amount=10) for k in range(1,30)}
    monkeypatch.setattr(daily, "pending_lookup", AsyncMock(return_value=(found,list(range(30,42)))))
    web = Mock(side_effect=AssertionError("不允许网页补查"))
    monkeypatch.setattr(daily, "export_batch", web)
    save = AsyncMock(return_value=1)
    monkeypatch.setattr(pending_sales, "save", save)
    args = factory, date(2026,12,16), date(2026,12,17)
    stats = await daily.pending_sales(*args, expected=41)
    assert stats == dict(scope=41,written=19,split=10,api_missing=12,deferred=0,remaining=22)
    expired = await daily.pending_sales(*args, deadline=-1)
    assert expired["deferred"] == expired["remaining"] == 41
    assert save.await_count == 19
    queue = Mock()
    queue.data = {"pending": []}
    queue.schedule.return_value = list(range(1, 42))
    daily.pending_lookup.return_value = ({k: found[k] for k in range(1, 21)}, [])
    limited = await daily.pending_sales(*args, queue=queue, limit=20)
    assert limited["written"] == 19
    assert daily.pending_lookup.await_args.args[0] == list(range(1, 21))
    queue.keep.assert_called_once_with("pending", set(range(20, 42)))
    web.assert_not_called()


@pytest.mark.anyio
async def test_relay_unreachable_fallback_is_explicit_and_never_accepts_partial_pages(monkeypatch):
    from scripts import jst_paid_preflight as guard
    from scripts.jst_paid_preflight import RelayConnectTimeout, relay_connect_timeout

    assert relay_connect_timeout(b"Connection timed out during banner exchange\r\nConnection to relay port 22 timed out")
    assert relay_connect_timeout(b"ssh: connect to host relay port 22: Connection timed out")
    assert not relay_connect_timeout(b"Permission denied")
    assert not relay_connect_timeout(b"HTTP read timed out")
    monkeypatch.setattr(guard, "unresolved", AsyncMock(return_value={42: set()}))
    monkeypatch.setattr(guard, "read_page", AsyncMock(side_effect=RelayConnectTimeout()))
    with pytest.raises(RelayConnectTimeout):
        await guard.browser_candidates({42}, persist=False)
    web = set()
    assert await guard.browser_candidates({42}, persist=False, offline_web=web) == [42]
    assert web == {42}
    web.clear()
    monkeypatch.setattr(guard, "read_page", AsyncMock(side_effect=[
        {"items": [{"order_id": "42", "amount": "50"}], "has_next": True}, RelayConnectTimeout()]))
    with pytest.raises(ValueError, match="分页未完成"):
        await guard.browser_candidates({42}, persist=False, offline_web=web)
    assert not web


@pytest.mark.anyio
async def test_web_amount_requires_split_check_if_no_api_order_exists(monkeypatch):
    from scripts import jst_paid_preflight as guard

    monkeypatch.setattr(guard, "unresolved", AsyncMock(return_value={42: set()}))
    monkeypatch.setattr(guard, "read_page", AsyncMock(return_value={"items": [], "has_next": False}))
    web = set()
    assert await guard.browser_candidates({42}, persist=False, offline_web=web) == [42]
    assert web == {42}
