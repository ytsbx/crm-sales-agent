"""Isolated scheduler tests with no browser, ERP or database connection."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch


class PricingSchedule(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        modules = {name: MagicMock() for name in (
            'run', 'resource_guard', 'fcntl', 'sqlalchemy', 'app.core.database',
            'app.main', 'app.modules.notification.service',
            'app.modules.order.distribution_evidence')}
        modules['run'].RETRY_DIR = self.folder
        self.notify = modules['app.modules.notification.service'].notify_roles = AsyncMock()
        self.db = modules['app.core.database']
        self.db.engine.dispose = AsyncMock()
        self.session = self.db.SessionLocal.return_value.__aenter__.return_value
        self.session.scalars = AsyncMock(return_value=list(range(200)))
        self.session.commit = AsyncMock()
        self.session.rollback = AsyncMock()
        self.session.execute = AsyncMock(return_value=[(i, True, False, False) for i in range(200)])
        modules['app.modules.order.distribution_evidence'].ingest = AsyncMock(return_value=[1])
        self.enterContext(patch.dict(sys.modules, modules))
        spec = importlib.util.spec_from_file_location('pricing', Path(__file__).with_name('pricing.py'))
        p = self.p = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(p)
        p.asyncio = Mock(sleep=AsyncMock(), to_thread=AsyncMock(return_value=(Mock(), [])))
        p.verified_api_ids = AsyncMock(return_value=set())
        p.time = Mock()
        p.time.monotonic.return_value = 0
        p.time.time.return_value = 1080

    async def test_api_first_including_regular_and_retry(self):
        p = self.p
        self.session.execute.return_value = [(i, True, False, i != 5) for i in range(1,6)]
        (self.folder/'pricing-retry.json').write_text('[[1,2,3,4,5]]')
        p.verified_api_ids.return_value = {1, 3}
        p.asyncio.to_thread.side_effect = [p.ScopeMismatch('部分', {2,4}), (Mock(), []), (Mock(), [])]
        await p.refresh(self.db.SessionLocal, False, 675)
        p.verified_api_ids.assert_awaited_once_with(self.session, [1,2,3,4])
        self.assertEqual([c.args[1] for c in p.asyncio.to_thread.await_args_list],
                         [[2,4,5], [2,4], [5]])
        self.assertEqual(self.session.commit.await_count, 2)

    async def test_complete_api_batch_never_opens_browser(self):
        self.session.execute.return_value = [(i, True, False, True) for i in range(200)]
        self.p.verified_api_ids.return_value = set(range(200))
        await self.p.refresh(self.db.SessionLocal, False, 675)
        self.p.asyncio.to_thread.assert_not_awaited()
        self.session.commit.assert_not_awaited()

    def test_partial_scope_strict(self):
        for raw in ('1,1','1,3','1,2','1x',''):
            self.assertFalse(self.p.partial_ids('CRM_SCOPE_PARTIAL:'+raw, [1,2]))
        self.assertEqual(self.p.partial_ids('CRM_SCOPE_PARTIAL:2', [1,2]), {2})

    def test_api_requires_full_price_and_physical_match(self):
        from types import SimpleNamespace
        from decimal import Decimal
        ship = SimpleNamespace(shop_id='8', raw={'items':[{'sku_id':'A','qty':8}]})
        item = dict(sku='kit', quantity='1', price='11.55')
        api = dict(status='Sent', shop_id='8', items=[item,item], freight='0', amount='23.1', is_split=True)
        kits = {'kit':{'A':4}}
        def check(**updates):
            return self.p.api_matches(ship, {**api, **updates}, kits)
        with patch.dict(sys.modules, {
            'app.modules.order.jst_paid':SimpleNamespace(paid_value=lambda v:Decimal(v) if v is not None else None),
            'app.modules.analytics.distribution_prices':SimpleNamespace(
                distribution_rates=lambda rows:{} if rows[0].get('gift') else {'kit':[Decimal('11.55')]})}):
            self.assertTrue(check())
            ship.raw['items'][0]['combine_sku_id'] = 'other'
            self.assertFalse(check())
            ship.raw['items'][0]['combine_sku_id'] = 'kit'
            self.assertTrue(check())
            self.assertFalse(check(currency='USD'))
            self.assertFalse(check(amount='24'))
            self.assertFalse(check(items=[item,dict(item,gift=True)]))
            self.assertFalse(check(items=[item,dict(item,price=None)]))
            kits['kit']['A'] = 3
            self.assertFalse(check())

    def test_beijing_freight_hours(self):
        from datetime import datetime, timezone
        for hour in range(24):
            stamp = datetime(2026, 12, 31, hour, 48, tzinfo=timezone.utc).timestamp()
            self.assertEqual(self.p.freight_window(stamp), (hour+8)%24 in (0, 1, 3, 4, 5, 6))

    def test_freight_prioritizes_new_and_reserves_retry_capacity(self):
        from datetime import date, timedelta
        today = date(2027, 1, 2)
        rows = [(i, str(i), today-timedelta(days=5 if i < 100 else 1)) for i in range(500)]
        active, batch = self.p.freight_batch(rows, {}, {}, 42, today)
        self.assertEqual((len(active), len(batch)), (500, 300))
        self.assertEqual([r[0] for r in batch], list(range(100,340)) + list(range(60)))

    def test_freight_rotates_windows_and_revalidates_tracking(self):
        from datetime import date
        rows = [(1, 'new', date(2027,1,1)), (2,'old',date(2026,11,10)),
                (3,'wait',date(2027,1,1)), (4,'skip',date(2027,1,1))]
        pending = {'1:old':[3,500], '2:old':[1,100], '3:wait':[2,500]}
        args = rows, pending, {'4:skip':300}, 200, date(2027,1,2)
        active, batch = self.p.freight_batch(*args)
        self.assertEqual(batch, rows[:1])
        self.assertNotIn('1:old', active)
        self.assertEqual(self.p.freight_batch(*args, catch_up=True)[1], rows[1:2])

    async def test_freight_failure_restart_and_cooldown(self):
        from datetime import date
        from types import SimpleNamespace
        clock = SimpleNamespace(today_business=Mock(return_value=date(2026,12,20)))
        store = AsyncMock(return_value=1)
        self.enterContext(patch.dict(sys.modules, {
            'app.core.timebase':clock, 'app.modules.order.freight_evidence':SimpleNamespace(store=store)}))
        self.session.execute.return_value = [(i, f'YT{i}', date(2026,12,17)) for i in range(1,5)]
        self.p.asyncio.to_thread.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await self.p.refresh_freight(self.db.SessionLocal, 675)
        path = self.folder/'estimate-queue.json'
        failed = json.loads(path.read_text())
        self.assertEqual(failed['limit'], 2)
        self.assertEqual(len(failed['pending']), 4)
        store.assert_not_awaited()
        self.p.time.time.return_value += 86400
        clock.today_business.return_value = date(2026,12,21)
        self.p.asyncio.to_thread.side_effect = None
        self.p.asyncio.to_thread.return_value = SimpleNamespace(stdout='{"rows":[{}]}\n{"total":1}')
        await self.p.refresh_freight(self.db.SessionLocal, 675)
        self.assertEqual(set(self.session.execute.await_args_list[-2].args[1]['pending']), {1,2,3,4})
        self.assertEqual(store.await_args.args[2], {'YT1':1,'YT2':2})
        await self.p.refresh_freight(self.db.SessionLocal, 675)
        self.assertEqual(store.await_args.args[2], {'YT3':3,'YT4':4})
        self.session.execute.return_value = []
        await self.p.refresh_freight(self.db.SessionLocal, 675)
        self.assertFalse(json.loads(path.read_text())['pending'])

    async def test_partial_freight_only_retries_unverified_tracks(self):
        from datetime import date
        from types import SimpleNamespace
        clock = SimpleNamespace(today_business=lambda:date(2026,12,21))
        self.enterContext(patch.dict(sys.modules, {'app.core.timebase':clock}))
        now = self.p.time.time.return_value
        rows = [(i,f'YT{i}',date(2026,12,20)) for i in (1,2)]
        path = self.folder/'estimate-queue.json'
        (self.folder/'estimate-attempts.json').write_text(json.dumps({'2:YT2':now+86400}))
        path.write_text(json.dumps({'pending':{'2:YT2':[0,now+86400]}}))
        self.session.execute.side_effect = [rows, rows[1:]]
        self.p.fetch_freight = AsyncMock(return_value=1)
        await self.p.refresh_freight(self.db.SessionLocal, 675)
        assert self.p.fetch_freight.await_args.args[1] == {'YT1':1,'YT2':2}
        pending = json.loads(path.read_text())['pending']
        assert pending == {'2:YT2':[1,now+1800]}
        assert not self.p.freight_batch(rows[1:],pending,{},now+1799,clock.today_business())[1]
        assert self.p.freight_batch(rows[1:],pending,{},now+1800,clock.today_business())[1] == rows[1:]

    async def test_retry_then_success(self):
        self.p.fcntl.flock.side_effect = [BlockingIOError(), None]
        await self.p.acquire_writer(Mock(), 675)
        self.p.asyncio.sleep.assert_awaited_once_with(15)
        self.assertEqual(self.p.fcntl.flock.call_count, 2)

    async def test_timeout_alert_once_and_reset(self):
        p = self.p
        p.fcntl.flock.side_effect = BlockingIOError()
        with patch.object(Path, 'read_text', autospec=True, side_effect=self.read_file):
            for expected in (0, 1, 1):
                p.time.monotonic.side_effect = [0, 0, 0, 180]
                with self.assertRaises(TimeoutError):
                    await p.main()
                self.assertEqual(self.notify.await_count, expected)
            p.asyncio.to_thread.assert_not_awaited()
            p.time.monotonic.side_effect = None
            p.fcntl.flock.side_effect = None
            await p.main()
        self.assertFalse((self.folder / 'pricing-failures').exists())
        self.assertEqual(self.session.commit.await_count, 6)
        self.assertEqual(len(json.loads((self.folder / 'pricing-position.json').read_text())), 120)

    @staticmethod
    def read_file(path):
        return 'crm-jst-pricing.service' if path.name == 'cgroup' else path.read_bytes().decode()

    async def test_late_start_preserves_failure_streak_without_export(self):
        marker = self.folder / 'pricing-failures'
        marker.write_text('1')
        self.p.time.time.return_value = 1660
        with patch.object(Path, 'read_text', autospec=True, side_effect=self.read_file):
            await self.p.main()
        self.assertEqual(marker.read_text(), '1')
        self.p.fcntl.flock.assert_not_called()
        self.p.asyncio.to_thread.assert_not_awaited()
        self.notify.assert_not_awaited()
        self.db.engine.dispose.assert_awaited_once()

    async def test_time_budget_leaves_next_batch_eligible(self):
        self.p.time.monotonic.side_effect = [0, 430]
        await self.p.refresh(self.db.SessionLocal, False, 675)
        self.assertEqual(self.session.commit.await_count, 1)
        self.assertEqual(len(json.loads((self.folder / 'pricing-position.json').read_text())), 20)

    async def test_failed_export_does_not_consume_a_day(self):
        p = self.p
        p.asyncio.to_thread.side_effect = [(Mock(), []), RuntimeError('主机负载过高')]
        with self.assertRaisesRegex(RuntimeError, '负载'):
            await p.refresh(self.db.SessionLocal, False, 675)
        state = json.loads((self.folder / 'pricing-position.json').read_text())
        self.assertEqual(set(state), set(map(str, range(20))))
        self.session.commit.assert_awaited_once()

    async def test_failed_commit_does_not_consume_a_day(self):
        self.session.commit.side_effect = RuntimeError('commit failed')
        with self.assertRaisesRegex(RuntimeError, 'commit failed'):
            await self.p.refresh(self.db.SessionLocal, False, 675)
        self.assertFalse((self.folder / 'pricing-position.json').exists())

    def test_transient_pressure_waits_without_relaxing_limits(self):
        p = self.p
        p.check_capacity.side_effect = [RuntimeError("主机负载过高"), None]
        with patch.object(p, "subprocess") as proc:
            proc.run.return_value = Mock(returncode=1, stderr="登录已失效")
            with self.assertRaises(PermissionError):
                p.export([42], 675)
            proc.run.assert_called_once()
            p.time.sleep.assert_called_once_with(15)

    def test_busy_only_retries_launch(self):
        p = self.p
        with patch.object(p, 'subprocess') as proc:
            proc.run.side_effect = [Mock(returncode=1, stderr='CRM_PROFILE_BUSY\n'),
                                    Mock(returncode=1, stderr='服务器未按时收到文件')]
            with self.assertRaisesRegex(RuntimeError, '未通过检查'):
                p.export([42], 675)
            self.assertEqual(proc.run.call_count, 2)
            self.assertEqual(p.check_capacity.call_count, 2)
            p.time.sleep.assert_called_once_with(5)

    def test_busy_ends_before_deadline(self):
        p = self.p
        for deadline, count in [(254, 1), (675, 7)]:
            with patch.object(p, 'subprocess') as proc:
                proc.run.return_value = Mock(returncode=1, stderr='CRM_PROFILE_BUSY')
                with self.assertRaisesRegex(RuntimeError, '仍被占用'):
                    p.export([42], deadline)
                self.assertEqual(proc.run.call_count, count)

    def test_no_browser_start_if_short_on_time_or_unsafe(self):
        p = self.p
        with patch.object(p, "subprocess") as proc:
            for reason, deadline in (("主机负载过高", 260), ("浏览器内存上限未生效", 675)):
                p.check_capacity.side_effect = RuntimeError(reason)
                with self.assertRaisesRegex(RuntimeError, reason):
                    p.export([42], deadline)
            p.time.sleep.assert_not_called()
            proc.run.assert_not_called()

    async def test_recent_and_backlog_share_the_slot_even_with_cooldown(self):
        self.session.execute.return_value = [(i, i < 150, False, False) for i in range(200)]
        (self.folder / 'pricing-position.json').write_text('{"0":9999,"150":9999}')
        await self.p.refresh(self.db.SessionLocal, False, 675)
        batches = [c.args[1] for c in self.p.asyncio.to_thread.await_args_list]
        self.assertEqual(batches[0], list(range(1, 21)))
        self.assertEqual(batches[1], list(range(151, 171)))
        self.assertEqual(set(sum(batches, [])), set(range(1, 101)) | set(range(151, 171)))

    async def test_backlog_uses_free_capacity(self):
        self.session.execute.return_value = [(i, i < 3, False, False) for i in range(200)]
        await self.p.refresh(self.db.SessionLocal, False, 675)
        self.assertEqual(sum([c.args[1] for c in self.p.asyncio.to_thread.await_args_list], []),
                         list(range(120)))

    async def test_scope_failure_splits_without_blocking_later_batches(self):
        p = self.p
        self.session.execute.return_value = [(i, i < 20, False, False) for i in range(40)]
        def export(fn, keys, deadline):
            if 3 in keys:
                raise p.ScopeMismatch('未找到：指定订单的结果数')
            return Mock(), []
        p.asyncio.to_thread.side_effect = export
        await p.refresh(self.db.SessionLocal, False, 675)
        groups = [call.args[1] for call in p.asyncio.to_thread.await_args_list]
        self.assertEqual(groups[:2], [list(range(20)), list(range(20,40))])
        self.assertEqual(len(groups), 6)
        checked = set(json.loads((self.folder / 'pricing-position.json').read_text()))
        self.assertEqual(checked, set(map(str, range(5,40))))

    async def test_scope_mismatch_separates_split_children_before_bisection(self):
        p = self.p
        self.session.execute.return_value = [(i, True, i in {4,5,6}, False) for i in range(1,21)]
        p.asyncio.to_thread.side_effect = [p.ScopeMismatch('范围'), (Mock(), []), (Mock(), [])]
        await p.refresh(self.db.SessionLocal, False, 675)
        groups = [c.args[1] for c in p.asyncio.to_thread.await_args_list]
        self.assertEqual(groups[1], [k for k in range(1,21) if k not in (4,5,6)])
        self.assertEqual(groups[2], [4,5,6])
        self.assertEqual(self.session.commit.await_count, 2)

    async def test_total_scope_failure_is_bounded_and_alertable(self):
        p = self.p
        p.asyncio.to_thread.side_effect = p.ScopeMismatch('范围')
        with self.assertRaises(p.ScopeMismatch):
            await p.refresh(self.db.SessionLocal, False, 675)
        self.assertEqual(p.asyncio.to_thread.await_count, 6)
        self.assertFalse((self.folder / 'pricing-position.json').exists())
        self.session.commit.assert_not_awaited()

    async def test_resume_until_only_unavailable_order_remains(self):
        p = self.p
        self.session.execute.return_value = [(i, True, False, False) for i in range(20)]
        def export(fn, keys, deadline):
            if 3 in keys:
                raise p.ScopeMismatch('范围')
            return Mock(), []
        p.asyncio.to_thread.side_effect = export
        await p.refresh(self.db.SessionLocal, False, 675)
        retry = self.folder / 'pricing-retry.json'
        remaining = json.loads(retry.read_text())
        self.assertTrue(remaining)
        for _ in range(3):
            p.asyncio.to_thread.reset_mock()
            await p.refresh(self.db.SessionLocal, False, 675)
            self.assertLessEqual(p.asyncio.to_thread.await_count, 6)
            self.assertEqual(p.asyncio.to_thread.await_args_list[0].args[1], remaining[0])
            remaining = json.loads(retry.read_text())
            if remaining == [[3]]:
                break
        self.assertEqual(remaining, [[3]])
        checked = json.loads((self.folder / 'pricing-position.json').read_text())
        self.assertEqual(set(checked), set(map(str, range(20))) - {'3'})
        with self.assertRaises(p.ScopeMismatch):
            await p.refresh(self.db.SessionLocal, False, 675)
        self.assertEqual(json.loads(retry.read_text()), [[3]])

    async def test_resume_filters_stale_ids_and_protects_new_and_backlog(self):
        retry = self.folder / 'pricing-retry.json'
        retry.write_text('[[1,2,300],[2,3],[4],[5],[6]]')
        (self.folder / 'pricing-position.json').write_text('{"1":9999}')
        self.session.execute.return_value = [(i, i < 150, False, False) for i in range(200)]
        await self.p.refresh(self.db.SessionLocal, True, 675)
        self.assertEqual(retry.read_text(), '[[1,2,300],[2,3],[4],[5],[6]]')
        self.p.asyncio.to_thread.reset_mock()
        await self.p.refresh(self.db.SessionLocal, False, 675)
        groups = [c.args[1] for c in self.p.asyncio.to_thread.await_args_list]
        self.assertEqual(len(groups), 6)
        self.assertEqual(groups[:4], [[0] + list(range(7,26)), list(range(150,170)), [2], [3]])
        self.assertEqual(json.loads(retry.read_text()), [[4],[5],[6]])

    async def test_interrupted_run_preserves_children_and_rotates_singletons(self):
        p = self.p
        retry = self.folder / 'pricing-retry.json'
        self.session.execute.return_value = [(i, True, False, False) for i in range(4)]
        retry.write_text('[[0],[1,2],[3]]')
        p.asyncio.to_thread.side_effect = [p.ScopeMismatch('范围'), p.ScopeMismatch('范围'),
                                           RuntimeError('冷却')]
        with self.assertRaisesRegex(RuntimeError, '冷却'):
            await p.refresh(self.db.SessionLocal, False, 675)
        self.assertEqual(json.loads(retry.read_text()), [[3],[0],[1],[2]])

    async def test_unverified_batch_does_not_block_next_export(self):
        ingest = sys.modules['app.modules.order.distribution_evidence'].ingest
        ingest.side_effect = [set(), {21}]
        self.session.execute.return_value = [(i, True, False, False) for i in range(1,22)]
        await self.p.refresh(self.db.SessionLocal, False, 675)
        self.assertEqual(ingest.await_count, 2)
        self.assertEqual(self.session.commit.await_count, 2)

    async def test_all_unverified_still_alerts(self):
        sys.modules['app.modules.order.distribution_evidence'].ingest.return_value = set()
        with self.assertRaises(self.p.ScopeMismatch):
            await self.p.refresh(self.db.SessionLocal, False, 675)
        self.assertEqual(self.p.asyncio.to_thread.await_count, 6)

    async def test_probe_is_read_only(self):
        await self.p.refresh(self.db.SessionLocal, True, 675)
        self.session.commit.assert_not_awaited()
        self.session.rollback.assert_awaited_once()
        self.assertFalse(list(self.folder.iterdir()))

    def test_history_range_bounds_and_cli(self):
        from datetime import date
        p = self.p
        today = date(2026, 12, 25)
        lower, upper, history = p.range_bounds(today=today)
        self.assertFalse(history)
        self.assertEqual(lower.isoformat(), '2026-10-31T16:00:00+00:00')
        self.assertEqual(upper.isoformat(), '2026-12-24T16:00:00+00:00')
        lower, upper, history = p.range_bounds(date(2026, 10, 1), date(2026, 10, 31), today=today)
        self.assertTrue(history)
        self.assertEqual(lower.isoformat(), '2026-09-30T16:00:00+00:00')
        self.assertEqual(upper.isoformat(), '2026-10-31T16:00:00+00:00')
        for start, end in ((None, date(2026, 10, 1)), (date(2026, 10, 1), None),
                           (date(2026, 10, 2), date(2026, 10, 1)),
                           (date(2026, 10, 1), today)):
            with self.assertRaises(ValueError):
                p.range_bounds(start, end, today=today)
        args = p.parse_args(['--start', '2026-10-01', '--end', '2026-10-31'])
        self.assertEqual((args.start, args.end), (date(2026, 10, 1), date(2026, 10, 31)))
        for argv in (['--start', '2026-10-01'],
                     ['--end', '2026-10-31'],
                     ['--start', '2026-10-31', '--end', '2026-10-01']):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                p.parse_args(argv)

    async def test_history_range_uses_bounds_and_isolated_state(self):
        from datetime import date
        p = self.p
        sys.modules['sqlalchemy'].text.side_effect = lambda sql: sql
        self.session.execute.return_value = [(1, True, False, False), (2, False, False, False)]
        await p.refresh(self.db.SessionLocal, False, 675, date(2026, 10, 1), date(2026, 10, 31))
        stmt, params = self.session.execute.await_args.args[:2]
        self.assertIn('max(s.io_date) >= :start', str(stmt))
        self.assertIn('max(s.io_date) < :end', str(stmt))
        self.assertEqual(params['start'].isoformat(), '2026-09-30T16:00:00+00:00')
        self.assertEqual(params['end'].isoformat(), '2026-10-31T16:00:00+00:00')
        self.assertEqual([c.args[1] for c in p.asyncio.to_thread.await_args_list], [[1, 2]])
        self.session.commit.assert_awaited_once()
        self.assertFalse((self.folder / 'pricing-position.json').exists())
        self.assertFalse((self.folder / 'pricing-retry.json').exists())

    async def test_history_range_failure_does_not_prune_daily_retry(self):
        from datetime import date
        p = self.p
        (self.folder / 'pricing-retry.json').write_text('[[99]]')
        self.session.execute.return_value = [(1, True, False, False)]
        p.asyncio.to_thread.side_effect = p.ScopeMismatch('范围')
        with self.assertRaises(p.ScopeMismatch):
            await p.refresh(self.db.SessionLocal, False, 675, date(2026, 10, 1), date(2026, 10, 31))
        self.assertEqual((self.folder / 'pricing-retry.json').read_text(), '[[99]]')
        history_retry = self.folder / 'pricing-history-2026-10-01-2026-10-31-retry.json'
        self.assertEqual(json.loads(history_retry.read_text()), [[1]])
        self.assertFalse((self.folder / 'pricing-position.json').exists())

    async def test_history_main_skips_daily_maintenance(self):
        from datetime import date
        p = self.p
        p.refresh = AsyncMock()
        p.refresh_freight = AsyncMock()
        p.record_failure = AsyncMock()
        with patch.object(Path, 'read_text', autospec=True, side_effect=self.read_file), \
             patch('app.core.timebase.today_business', return_value=date(2026, 12, 25)):
            await p.main(date(2026, 10, 1), date(2026, 10, 31))
        p.refresh_freight.assert_not_awaited()
        self.assertEqual(p.refresh.await_args.args[3:], (date(2026, 10, 1), date(2026, 10, 31)))
        p.record_failure.assert_not_awaited()
        p.refresh = AsyncMock(side_effect=RuntimeError('历史失败'))
        (self.folder / 'pricing-failures').write_text('1')
        with patch.object(Path, 'read_text', autospec=True, side_effect=self.read_file), \
             patch('app.core.timebase.today_business', return_value=date(2026, 12, 25)):
            with self.assertRaisesRegex(RuntimeError, '历史失败'):
                await p.main(date(2026, 10, 1), date(2026, 10, 31))
        p.record_failure.assert_not_awaited()
        self.assertEqual((self.folder / 'pricing-failures').read_text(), '1')


class ApiPricing(unittest.IsolatedAsyncioTestCase):
    async def test_ordinary_supply_api_must_cover_all_lines(self):
        from types import SimpleNamespace
        from app.main import app
        from pricing import verified_api_ids
        session = AsyncMock()
        def order(oid, price):
            ship = SimpleNamespace(o_id=oid, shop_id='a', order_type='普通订单,供销Plus',
                                   raw={'items': [{'sku_id': 'sku', 'qty': '2'}]})
            api = dict(status='Sent', shop_id='a', freight='0', amount='83',
                       items=[dict(sku='sku', quantity='1', price='43'),
                              dict(sku='sku', quantity='1', price=price)])
            return ship, api

        session.execute.side_effect = [[order(1, '40'), order(2, None), order(3, '39')], []]
        self.assertEqual(await verified_api_ids(session, [1, 2, 3]), {1})

    async def test_split_requires_actual_unit_price_not_parent_payment(self):
        from types import SimpleNamespace
        from pricing import split_price_matches
        line=dict(sku_id='S',qty=1,sale_price='61.95',sale_amount='61.95')
        ship=SimpleNamespace(raw=dict(items=[line]),shop_id='1')
        api=dict(status='Sent',shop_id='1',amount='61.95',freight=0,is_split=True,
                 split_receipt={'paid':999},items=[dict(sku='S',quantity=1,price='61.95')])
        self.assertTrue(split_price_matches(ship,api,{}))
        for patch in [dict(sale_price=None),dict(sale_amount=999),dict(qty=2),dict(sku_id='X')]:
            ship.raw=dict(items=[dict(line,**patch)])
            self.assertFalse(split_price_matches(ship,api,{}))
