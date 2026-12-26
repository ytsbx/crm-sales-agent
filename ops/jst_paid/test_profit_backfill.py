from collections import Counter, deque
from contextlib import asynccontextmanager
from datetime import datetime
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch
import profit_backfill as job


class BackfillTest(TestCase):
    def test_no_partial_combined_rows(self):
        targets = {str(x): object() for x in range(1, 5)}
        rows = [{'oid': '2'}, {'oid': '4'}]
        self.assertEqual(job.partition('线下', targets, rows),
                         ([], [('线下', [2, 4]), ('线下', [1, 3])]))
        for bad in ([], [{'oid':'9'}], [rows[0], rows[0]], [None]):
            self.assertEqual(job.partition('线下', targets, bad),
                             ([], [('线下', [1, 2]), ('线下', [3, 4])]))
        self.assertEqual(job.partition('供销', {'1': object()}, []), ([], []))

    def test_only_validated_rows_can_be_saved(self):
        rows = [{'oid': '1'}, {'oid': '2'}]
        with patch.object(job.pc, 'live_report', side_effect=[ValueError(), {}]):
            self.assertEqual(job.partition('供销', {'1': 1, '2': 2}, rows), ([rows[1]], []))

    def test_scheduled_windows(self):
        for h, m in [(1, 0), (5, 12), (8, 10), (15, 29), (15, 30), (17, 47), (17, 48)]:
            self.assertTrue(job.quiet_window(datetime(2026, 12, 21, h, m)))
        self.assertFalse(job.quiet_window(datetime(2026, 12, 21, 17, 38)))


class RecoveryTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.reasons = Counter()
        self.session = AsyncMock()

        @asynccontextmanager
        async def transaction():
            yield self.session

        self.factory = Mock(side_effect=transaction)
        self.factory.begin = Mock(side_effect=transaction)
        self.targets = {str(i): (object(), '线下', f'YT{i}', datetime(2026, 12, 1))
                        for i in range(1, 5)}
        self.rows = [dict(oid=k) for k in self.targets]

    async def test_single_snapshot_failure_does_not_block_other_orders(self):
        async def scope(session, ids, **kwargs):
            if 2 in ids:
                raise ValueError('private')
            return {str(i): self.targets[str(i)] for i in ids}
        with patch.object(job.pc, 'scope', scope):
            skipped = {}
            found = await job.isolated_scope(self.session, [1, 2, 3, 4], skipped)
        self.assertEqual(set(found), {'1', '3', '4'})
        self.assertEqual(skipped, {'2': '快照校验失败'})

    @patch.object(job, "check_capacity", lambda: None)
    async def test_skip_new_cache_before_request(self):
        with patch.object(job.pc, 'scope', return_value=self.targets), \
             patch.object(job.pc, 'reports', return_value=(self.targets, {}, {})), \
             patch.object(job.pc, 'query_originals') as reader:
            self.assertEqual(await job.prepare(self.factory, '线下', [1, 2, 3, 4], self.reasons), {})
        reader.assert_not_awaited()
        self.assertEqual(self.reasons, {'已有有效凭证': 4})

    async def test_write_rollback_then_isolate_and_revalidate(self):
        async def save(session, channel, subset, rows, captured):
            self.assertEqual(set(subset), {r['oid'] for r in rows})
            if '2' in subset:
                raise ValueError('private')
            return [k for k in subset if k != '4']
        count = await job.archive(self.factory, save, '线下', self.targets, self.rows,
                                  datetime.now(), self.reasons)
        self.assertEqual(count, 2)
        self.assertEqual(self.reasons, {'写入复核冲突': 1, '写入未生效': 1})
        self.assertEqual(self.factory.begin.call_count, 5)

    def test_count_incomplete_and_bad_rows(self):
        retry = job.partition('线下', self.targets, [], self.reasons)[1]
        self.assertEqual(len(retry), 2)
        self.assertFalse(self.reasons)
        job.partition('线下', {'1': self.targets['1']}, [], self.reasons)
        with patch.object(job.pc, 'live_report', side_effect=[ValueError('private'), {}, {}, {}]):
            job.partition('线下', self.targets, self.rows, self.reasons)
        self.assertEqual(self.reasons, {'网页未唯一匹配': 1, '报表校验失败': 1})

    async def simulate(self, queue, prepare, reads, limit, *, signal_progress=False):
        from contextlib import ExitStack, redirect_stdout
        from datetime import date
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        import sys

        with ExitStack() as stack:
            root = Path(stack.enter_context(TemporaryDirectory()))
            (root / 'writer.lock').touch()
            fake = dict(OWNER='test', RETRY_DIR=root)
            stack.enter_context(patch.dict(sys.modules, {
                'run': SimpleNamespace(**fake),
                'app.main': SimpleNamespace(app=None),
                'app.core.database': SimpleNamespace(SessionLocal=self.factory),
                'app.core.timebase': SimpleNamespace(today_business=date.today),
                'profit_archive': SimpleNamespace(save_evidence=None),
            }))
            stack.enter_context(patch.object(job, 'plan', return_value=queue))
            stack.enter_context(patch.object(job, 'quiet_window', return_value=False))
            stack.enter_context(patch.object(job, 'prepare', side_effect=prepare))
            stack.enter_context(patch.object(job, 'check_capacity'))
            stack.enter_context(patch.object(job.asyncio, 'sleep'))
            stack.enter_context(patch.object(job.asyncio, 'create_subprocess_exec'))
            stack.enter_context(patch.object(job, 'close'))
            stack.enter_context(patch.object(job, 'read', side_effect=reads))
            stack.enter_context(patch.object(job.pc, 'live_report', return_value={}))
            archive = stack.enter_context(patch.object(job, 'archive', return_value=1))
            stream = stack.enter_context(redirect_stdout(StringIO()))
            result = await job.run(date(2020, 1, 1), date(2020, 1, 1), limit, signal_progress=signal_progress)
            return result, archive.await_count, stream.getvalue()

    async def test_bounded_progress_signals_resume_only_when_work_remains(self):
        queue = deque([('线下', [1]), ('线下', [2])])
        with self.assertRaises(SystemExit) as stop:
            await self.simulate(queue, [{'1': self.targets['1']}], [[{'oid': '1'}]], 1,
                                signal_progress=True)
        self.assertEqual(stop.exception.code, 3)
        self.assertEqual(list(queue), [('线下', [2])])
        result, written, _ = await self.simulate(
            queue, [{'2': self.targets['2']}], [[{'oid': '2'}]], 1, signal_progress=True)
        self.assertTrue(result)
        self.assertEqual(written, 1)

    async def test_pressure_keeps_unread_work_and_preserves_attempts(self):
        queue = deque([('线下', [1]), ('线下', [2])])
        a, b = ({k: self.targets[k]} for k in ('1', '2'))
        result, written, log = await self.simulate(
            queue, [job.HighLoad(), job.HighLoad(), job.HighLoad(), a, b, b],
            [[{'oid': '1'}], job.HighLoad(), [{'oid': '2'}]], 2)
        self.assertTrue(result)
        self.assertEqual(written, 2)
        self.assertFalse(queue)
        self.assertEqual(log.count('负载高'), 4)

    async def test_partial_results_survive_timeout_and_limit(self):
        queue = deque([('线下', [1]), ('线下', [2])])
        result, written, log = await self.simulate(
            queue, [{'1': self.targets['1']}, {'2': self.targets['2']}],
            [[{'oid': '1'}], TimeoutError('private')], 2, signal_progress=True)
        self.assertFalse(result)
        self.assertEqual(written, 1)
        self.assertEqual(list(queue), [('线下', [2])])
        self.assertNotIn('private', log)
        self.assertIn('剩余单数 1', log)

    async def test_invalid_original_isolated_and_counted(self):
        queue = deque([('线下', [1, 2])])
        result, written, log = await self.simulate(
            queue, [ValueError('private'), {'1': self.targets['1']}, ValueError('private')],
            [[{'oid': '1'}]], 5)
        self.assertFalse(result)
        self.assertEqual(written, 1)
        self.assertNotIn('private', log)
        self.assertIn('原单接口校验失败', log)
        self.assertIn('待核 1', log)

    async def test_bounded_pause(self):
        queue = deque([('线下', [1])])
        result, written, log = await self.simulate(queue, [RuntimeError('private')] * 3, [], 5)
        self.assertFalse(result)
        self.assertEqual(written, 0)
        self.assertNotIn('private', log)
        self.assertIn('连续失败', log)

    async def test_cache_updated_during_original_lookup(self):
        import sys
        from types import SimpleNamespace
        reader = AsyncMock(return_value={'items': [], 'has_next': False})
        with patch.dict(sys.modules, {'app.modules.order.jst_order_store': SimpleNamespace(read_page=reader)}), \
             patch.object(job, 'check_capacity'), patch.object(job.pc, 'scope', return_value=self.targets), \
             patch.object(job.pc, 'reports', side_effect=[({}, {}, {}), (self.targets, {}, {})]):
            result = await job.prepare(self.factory, '线下', [1, 2, 3, 4], self.reasons)
        self.assertFalse(result)
        self.assertEqual(self.reasons, {'已有有效凭证': 4})
        reader.assert_awaited_once()

    async def test_transport_failure_is_not_a_record_conflict(self):
        import sys
        from types import SimpleNamespace
        reader = AsyncMock(side_effect=ValueError('private'))
        with patch.dict(sys.modules, {'app.modules.order.jst_order_store': SimpleNamespace(read_page=reader)}), \
             patch.object(job, 'check_capacity'), patch.object(job.pc, 'scope', return_value=self.targets), \
             patch.object(job.pc, 'reports', return_value=({}, {}, {})), self.assertRaises(RuntimeError):
            await job.prepare(self.factory, '线下', [1, 2, 3, 4], self.reasons)
        self.assertFalse(self.reasons)
        reader.assert_awaited_once()

    async def test_one_failing_page_does_not_starve_other_orders(self):
        queue = deque([('线下', [1]), ('线下', [2])])
        async def prepare(factory, channel, ids, reasons):
            return {str(i): self.targets[str(i)] for i in ids}
        async def read(browser, batch):
            key = batch['orders'][0]['oid']
            if key == '1':
                raise TimeoutError('private')
            return [{'oid': key}]
        result, written, log = await self.simulate(queue, prepare, read, 10)
        self.assertFalse(result)
        self.assertEqual(written, 1)
        self.assertEqual(list(queue), [('线下', [1])])
        self.assertNotIn('private', log)

    async def test_one_failing_api_does_not_starve_prefetched_orders(self):
        queue = deque([('线下', [1]), ('线下', [2])])
        async def prepare(factory, channel, ids, reasons):
            if ids == [2]:
                raise TimeoutError('private')
            return {'1': self.targets['1']}
        result, written, log = await self.simulate(queue, prepare, [[{'oid': '1'}]], 10)
        self.assertFalse(result)
        self.assertEqual(written, 1)
        self.assertEqual(list(queue), [('线下', [2])])
        self.assertNotIn('private', log)

    async def test_batch_assembly_failure_cannot_silently_drop_an_order(self):
        queue = deque([('线下', [1])])
        with patch.object(job.pc, 'lookup_batches', return_value=[]):
            result, written, log = await self.simulate(queue, [{'1': self.targets['1']}] * 3, [], 5)
        self.assertFalse(result)
        self.assertEqual(written, 0)
        self.assertEqual(list(queue), [('线下', [1])])

    async def test_transient_failure_recovers_once_without_duplicate_save(self):
        queue = deque([('线下', [1]), ('线下', [2])])
        calls = []
        async def prepare(factory, channel, ids, reasons):
            return {str(i): self.targets[str(i)] for i in ids}
        async def read(browser, batch):
            key = batch['orders'][0]['oid']
            calls.append(key)
            if len(calls) == 1:
                raise BlockingIOError('private')
            return [{'oid': key}]
        result, written, log = await self.simulate(queue, prepare, read, 5)
        self.assertTrue(result)
        self.assertEqual(calls, ['1', '2', '1'])
        self.assertEqual(written, 2)
        self.assertFalse(queue)
        self.assertNotIn('private', log)

class FailureAuditTest(IsolatedAsyncioTestCase):
    async def test_rejected_session_stops(self):
        browser = Mock(stdout=AsyncMock(), wait=AsyncMock(return_value=77))
        browser.stdin.drain = AsyncMock()
        browser.stdout.readline.return_value = b''
        with patch.object(job, 'check_capacity'), self.assertRaises(job.SessionPaused):
            await job.read(browser, {})

    def test_private_failure_list(self):
        from tempfile import TemporaryDirectory
        import json
        with TemporaryDirectory() as folder:
            counts = job.AuditCounts(folder)
            with patch.object(job.pc, 'live_report', side_effect=[ValueError('private'), ValueError('实发数量不一致')]):
                job.partition('供销', {'1': 1, '2': 2}, [{'oid':'1'}, {'oid':'2'}], counts)
            self.assertEqual(counts.path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(map(json.loads, counts.path.read_text().splitlines())),
                             [{'ids':[1], 'reason':'报表校验失败'}, {'ids':[2], 'reason':'实发数量不一致'}])


class PlanOrderTest(TestCase):
    def test_unseen_then_oldest_first_without_dropping_rechecks(self):
        group = [1, 2, 3, 5, 4]
        job.prioritize(group, {1: 9, 2: 4, 3: 4})
        self.assertEqual(group, [4, 5, 2, 3, 1])
        job.prioritize(group, {1: 9, 2: 4, 3: 4, 4: 12, 5: 13})
        self.assertEqual(group, [2, 3, 1, 4, 5])
