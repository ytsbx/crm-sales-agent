from datetime import date
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import profit_candidates as candidates


class CandidatesTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.args = (AsyncMock(), date(2026, 11, 1), date(2026, 12, 20), '线下')

    async def test_scope_and_cached_proofs_without_network(self):
        channels = {str(k): '线下' for k in [10, 9, 8, 7, 6, 5, 4, 3, 2, 1]}
        channels['3'] = '供销'

        async def scope(session, ids, *, skipped):
            self.assertEqual(ids, [2, 4, 5, 7, 8, 9, 10])
            skipped['4'] = '缺少可核实的原单'
            return {str(k): (None, '定制' if k == 9 else '线下', f'YT{k}', None)
                    for k in reversed(ids) if k != 4}

        async def reports(session, targets, fetch):
            self.assertIsNone(fetch)
            self.assertEqual(set(targets), {'2', '5', '7', '8', '10'})
            return {'5': {}}, {}, {'8': '已存报表校验失败 8'}

        with patch.object(candidates.pc, 'expected_orders', return_value=(channels, {'6'})), \
             patch.object(candidates.pc, 'scope', scope), patch.object(candidates.pc, 'reports', reports), \
             patch.object(candidates.pc, 'web', side_effect=AssertionError):
            result = await candidates.candidates(*self.args, after=1)
        self.assertEqual(result, dict(ids=[2, 7, 8, 10], scanned=7, nextAfter=None))
        self.args[0].commit.assert_not_awaited()

    async def test_resume_no_gaps_when_result_limit_inside_scan_batch(self):
        channels = {str(k): '线下' for k in range(520, 0, -1)}
        async def scope(session, ids, *, skipped):
            self.assertLessEqual(len(ids), 500)
            return {str(k): (None, '线下', f'YT{k}', None) for k in ids if k > 498}

        with patch.object(candidates.pc, 'expected_orders', return_value=(channels, set())), \
             patch.object(candidates.pc, 'scope', scope), \
             patch.object(candidates.pc, 'reports', return_value=({}, {}, {})):
            page = await candidates.candidates(*self.args, limit=4)
            self.assertEqual(page, dict(ids=[499, 500, 501, 502], scanned=502, nextAfter=502))
            page = await candidates.candidates(*self.args, after=page['nextAfter'])
            self.assertEqual(page, dict(ids=list(range(503, 521)), scanned=18, nextAfter=None))

    async def test_empty_and_invalid_inputs(self):
        with patch.object(candidates.pc, 'expected_orders', return_value=({}, set())) as expected:
            for kwargs in (dict(limit=0), dict(limit=26), dict(after=-1), dict(after=True)):
                with self.assertRaises(ValueError):
                    await candidates.candidates(*self.args, **kwargs)
            with self.assertRaises(ValueError):
                await candidates.candidates(*self.args[:3], '零售')
            with self.assertRaises(ValueError):
                await candidates.candidates(self.args[0], self.args[2], self.args[1], '供销')
            expected.assert_not_awaited()
            self.assertEqual(await candidates.candidates(*self.args), dict(ids=[], scanned=0, nextAfter=None))
