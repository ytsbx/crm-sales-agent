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
    async def gaps(ids):
        if 1 in ids:
            return {2: {'A'}, 3: {'B'}, 4: set(), 5: set()}
        return {i: set() for i in ids if i != 5}
    monkeypatch.setattr(guard, 'unresolved', gaps)
    reader = AsyncMock(side_effect=[
        {'items': [{'order_id': '2', 'paid_amount': '0', 'amount': '25'}], 'has_next': True},
        {'items': [{'order_id': '3', 'paid_amount': None}], 'has_next': False},
        {'items': [{'order_id': '3', 'paid_amount': '10', 'amount': '10'}, {'order_id': '6', 'paid_amount': '5'}],
         'has_next': False},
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
