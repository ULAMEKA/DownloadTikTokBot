import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from services import monitor


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_only_stale_known_temporary_files(self):
        from services import queue
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old = root / 'stale.part'
            fresh = root / 'fresh.part'
            keep = root / 'important.mp4'
            for path in (old, fresh, keep):
                path.write_bytes(b'data')
            timestamp = time.time() - 90000
            os.utime(old, (timestamp, timestamp))
            os.utime(keep, (timestamp, timestamp))
            with patch.object(queue, 'VIDEO_DIR', root):
                await monitor.cleanup()
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(keep.exists())

    async def test_cleanup_skips_busy_worker(self):
        from services import queue
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'stale.part'
            path.write_bytes(b'data')
            timestamp = time.time() - 90000
            os.utime(path, (timestamp, timestamp))
            with patch.object(queue, 'VIDEO_DIR', Path(folder)):
                async with queue.media_work_lock:
                    await monitor.cleanup()
            self.assertTrue(path.exists())

    def test_alert_deduplication(self):
        state = monitor.AlertState()
        self.assertEqual(state.update({'disk': 'Диск'}), [])
        self.assertEqual(len(state.update({'disk': 'Диск'})), 1)
        self.assertEqual(state.update({'disk': 'Диск'}), [])
        self.assertEqual(len(state.update({})), 1)

    async def test_daily_marker_prevents_duplicate_delivery(self):
        from services import admin_access
        with tempfile.TemporaryDirectory() as folder, patch.object(admin_access, 'DB_PATH', Path(folder) / 'admin.db'), patch.object(admin_access, 'subscribers', AsyncMock(return_value=[42])):
            bot = type('Bot', (), {'send_message': AsyncMock()})()
            await monitor._notify(bot, 'daily', 'report', '2026-01-01')
            await monitor._notify(bot, 'daily', 'report', '2026-01-01')
            self.assertEqual(bot.send_message.await_count, 1)

    async def test_platform_failures_trigger_and_recover_alert(self):
        state = monitor.AlertState()
        with patch.object(monitor.reports, 'health', AsyncMock(return_value={'tiktok': (0, 5)})), patch.object(monitor, '_queue_count', AsyncMock(return_value=0)):
            self.assertIn('platform:tiktok', await monitor._problems())
        with patch.object(monitor.reports, 'health', AsyncMock(return_value={'tiktok': (5, 0)})), patch.object(monitor, '_queue_count', AsyncMock(return_value=0)):
            self.assertNotIn('platform:tiktok', await monitor._problems())

    async def test_availability_does_not_follow_redirects(self):
        class Response:
            status = 302
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        session = type('Session', (), {'head': lambda self, *args, **kwargs: Response() if kwargs.get('allow_redirects') is False else None})()
        self.assertEqual(await monitor._head(session, 'youtube', 'https://example.test/'), ('youtube', True))

    async def test_queue_and_telegram_problems(self):
        bot = type('Bot', (), {'get_me': AsyncMock(side_effect=TimeoutError())})()
        with patch.object(monitor.reports, 'health', AsyncMock(return_value={})), patch.object(monitor, '_queue_count', AsyncMock(return_value=20)):
            problems = await monitor._problems(bot)
        self.assertIn('queue', problems)
        self.assertIn('telegram', problems)
        bot.get_me = AsyncMock(return_value=object())
        with patch.object(monitor.reports, 'health', AsyncMock(return_value={})), patch.object(monitor, '_queue_count', AsyncMock(return_value=0)):
            problems = await monitor._problems(bot)
        self.assertNotIn('queue', problems)
        self.assertNotIn('telegram', problems)

    async def test_already_sent_report_is_not_rendered_again(self):
        from services import admin_access
        bot = type('Bot', (), {'send_message': AsyncMock()})()
        with tempfile.TemporaryDirectory() as folder, patch.object(admin_access, 'DB_PATH', Path(folder) / 'admin.db'), patch.object(admin_access, 'subscribers', AsyncMock(return_value=[42])), patch.object(monitor.reports, 'render', AsyncMock(return_value='<b>Отчёт</b>')) as render:
            await monitor._send_report(bot, 'daily', '2026-01-01', None, None)
            await monitor._send_report(bot, 'daily', '2026-01-01', None, None)
            self.assertEqual(render.await_count, 1)
            self.assertNotIn('<b>', bot.send_message.await_args.args[1])
