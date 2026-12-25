from datetime import date
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import profit_source as ps


class RangeTest(TestCase):
    def test_default_and_explicit_bounds(self):
        today = date(2026, 12, 25)
        self.assertEqual(ps.range_bounds(today=today), (date(2026, 11, 1), date(2026, 12, 24)))
        self.assertEqual(ps.range_bounds(date(2026, 10, 1), date(2026, 10, 31), today=today),
                         (date(2026, 10, 1), date(2026, 10, 31)))
        for args in ((None, date(2026, 10, 1)), (date(2026, 10, 1), None),
                     (date(2026, 10, 2), date(2026, 10, 1)),
                     (date(2026, 10, 1), today)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                ps.range_bounds(*args, today=today)

    def test_cli_history_range_and_daily_guard(self):
        args = ps.parse_args(['history', '--start', '2026-10-01', '--end', '2026-10-31'])
        self.assertEqual((args.mode, args.start, args.end),
                         ('history', date(2026, 10, 1), date(2026, 10, 31)))
        args = ps.parse_args(['daily'])
        self.assertEqual((args.start, args.end), (None, None))
        for argv in (['history', '--start', '2026-10-01'],
                     ['history', '--end', '2026-10-31'],
                     ['history', '--start', '2026-10-31', '--end', '2026-10-01'],
                     ['daily', '--start', '2026-10-01', '--end', '2026-10-31'],
                     ['bogus']):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                ps.parse_args(argv)


class PendingTest(IsolatedAsyncioTestCase):
    async def test_history_range_passes_to_expected_orders(self):
        class Ctx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        db = Ctx()
        db.scalars = AsyncMock(return_value=set())
        db.execute = AsyncMock(return_value=[(123, None, '', None), (124, 55, '', None), (125, None, '', None)])
        expected = AsyncMock(return_value=({'123': '供销', '124': '供销', '125': '线下'}, set()))
        with patch.object(ps.pc, 'expected_orders', expected), \
             patch('app.core.timebase.today_business', return_value=date(2026, 12, 25)):
            todo = await ps.pending(lambda: db, True, start=date(2026, 10, 1), end=date(2026, 10, 31))
        expected.assert_awaited_once_with(db, date(2026, 10, 1), date(2026, 10, 31))
        self.assertEqual(todo, [(False, 123)])

    async def test_history_default_keeps_november_start(self):
        class Ctx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        db = Ctx()
        expected = AsyncMock(return_value=({}, set()))
        with patch.object(ps.pc, 'expected_orders', expected), \
             patch('app.core.timebase.today_business', return_value=date(2026, 12, 25)):
            todo = await ps.pending(lambda: db, True)
        expected.assert_awaited_once_with(db, date(2026, 11, 1), date(2026, 12, 24))
        self.assertEqual(todo, [])

    async def test_daily_rejects_explicit_range(self):
        with self.assertRaises(ValueError):
            await ps.run(None, 'daily', date(2026, 10, 1), date(2026, 10, 31))

    async def test_history_audit_forwards_range(self):
        pending = AsyncMock(return_value=[])
        with patch.object(ps, 'ready', AsyncMock()), patch.object(ps, 'pending', pending):
            await ps.run(None, 'audit', date(2026, 10, 1), date(2026, 10, 31))
        pending.assert_awaited_once_with(None, True, start=date(2026, 10, 1), end=date(2026, 10, 31))