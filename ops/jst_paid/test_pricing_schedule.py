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
        self.session.execute = AsyncMock()
        modules['app.modules.order.distribution_evidence'].ingest = AsyncMock(return_value=[1])
        self.enterContext(patch.dict(sys.modules, modules))
        spec = importlib.util.spec_from_file_location('pricing', Path(__file__).with_name('pricing.py'))
        p = self.p = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(p)
        p.asyncio = Mock(sleep=AsyncMock(), to_thread=AsyncMock(return_value=(Mock(), [])))
        p.time = Mock()
        p.time.monotonic.return_value = 0
        p.time.time.return_value = 1080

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

    async def test_probe_is_read_only(self):
        await self.p.refresh(self.db.SessionLocal, True, 675)
        self.session.commit.assert_not_awaited()
        self.session.rollback.assert_awaited_once()
        self.assertFalse(list(self.folder.iterdir()))
