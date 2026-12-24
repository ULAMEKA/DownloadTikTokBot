import asyncio
import csv
import io
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path


class AnalyticsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from services import analytics
        self.analytics = analytics
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db_path = analytics.DB_PATH
        analytics.DB_PATH = Path(self.tmp.name) / 'admin.db'
        await analytics.init()

    async def asyncTearDown(self):
        self.analytics.DB_PATH = self.old_db_path
        self.tmp.cleanup()

    async def test_youtube_retries_are_separate_from_failures(self):
        from services import reports, telemetry, queue, youtube_retry
        from unittest.mock import patch
        url = "https://youtu.be/SECRET12345"
        today = datetime.now(timezone.utc).date()
        jar = Path(self.tmp.name) / "test.cookies.txt"
        jar.write_text("test")
        with (
            patch.object(telemetry, "enabled", True),
            patch.object(youtube_retry, "sleep"),
            patch.object(youtube_retry, "gate", youtube_retry.Gate()),
            patch.object(queue, "cookie_files_for_url", return_value=[jar]),
            patch.object(queue.yt_dlp, "YoutubeDL") as ctor,
        ):
            extract = ctor.return_value.__enter__.return_value.extract_info
            error = queue.yt_dlp.utils.DownloadError("HTTP Error 403: Forbidden SECRET12345")
            extract.side_effect = [error, error, {"id": "test"}]
            async with telemetry.track(url, "private", "video"):
                await asyncio.to_thread(queue._ydl_download, url, "unused")
                telemetry.delivered("video")
            extract.side_effect = error
            with tempfile.TemporaryDirectory() as root:
                async with telemetry.track(url, "inline", "video"):
                    with self.assertRaises(queue.yt_dlp.utils.DownloadError):
                        await asyncio.to_thread(queue._download_post, url, Path(root))
                    telemetry.fail("download")
        report = await reports.render("errors", today, today)
        self.assertIn("YouTube: 1 из 2", report)
        self.assertIn("Повторных попыток: 9", report)
        self.assertIn("Скачано после повтора: 1", report)
        self.assertIn("Доступ запрещён (403): 1", report)
        self.assertNotIn(b"SECRET12345", self.analytics.DB_PATH.read_bytes())

    async def test_private_aggregates_and_reports(self):
        from services import reports
        await self.analytics.touch(123456789, -987654321)
        await self.analytics.touch(123456789, -987654321)
        await self.analytics.record('request', platform='tiktok', entry='link', mode='video')
        await self.analytics.record('success', platform='tiktok', entry='link', mode='video')
        await self.analytics.record('failure', platform='tiktok', reason='https://secret.example/private')
        for event in ('document', 'animation', 'text'):
            await self.analytics.record(event)
        features = await reports.render('features', datetime.now(timezone.utc).date(), datetime.now(timezone.utc).date())
        self.assertIn('Документы: 1', features)
        self.assertIn('Анимации: 1', features)
        self.assertIn('Текст: 1', features)
        self.assertEqual((await reports.health())['tiktok'], (1, 1))
        report = await reports.render('downloads', datetime.now(timezone.utc).date(), datetime.now(timezone.utc).date())
        self.assertIn('1', report)
        raw = self.analytics.DB_PATH.read_bytes()
        with closing(sqlite3.connect(self.analytics.DB_PATH)) as con:
            self.assertEqual(con.execute("SELECT identifier FROM audience WHERE kind='user'").fetchone()[0], 123456789)
        self.assertFalse(Path(str(self.analytics.DB_PATH) + '.secret').exists())
        self.assertNotIn(b'secret.example', raw)
        rows = list(csv.reader(io.StringIO((await reports.export_csv(datetime.now(timezone.utc).date(), datetime.now(timezone.utc).date())).decode('utf-8-sig'))))
        self.assertGreater(len(rows), 1)

    def test_platform_host_matching(self):
        self.assertEqual(self.analytics.platform_for('https://www.tiktok.com/@a/video/1'), 'tiktok')
        self.assertEqual(self.analytics.platform_for('https://tiktok.com.evil.example/a'), 'other')


    async def test_report_details_comparison_csv_and_boundary(self):
        from services import reports
        db = self.analytics.DB_PATH
        with closing(sqlite3.connect(db)) as con:
            con.executemany('INSERT INTO audience VALUES (?,?,?)', [('user', 101, '2026-01-01'), ('user', 102, '2026-01-02')])
            con.executemany('INSERT INTO active_days VALUES (?,?,?)', [('user', 101, '2026-01-01'), ('user', 101, '2026-01-02'), ('user', 102, '2026-01-02')])
            rows = [
                ('2026-01-02T13:00:00Z', 'request', 'facebook', 'inline', 'video_note', '', 2, 0, 0),
                ('2026-01-02T13:00:00Z', 'success', 'facebook', 'inline', 'video_note', '', 1, 0, 4096),
                ('2026-01-02T14:00:00Z', 'request', 'facebook', 'private', 'no_description_spoiler', '', 1, 0, 0),
                ('2026-01-02T14:00:00Z', 'failure', 'facebook', 'private', 'video', 'timeout', 1, 0, 0),
                ('2026-01-02T14:00:00Z', 'preview', 'facebook', 'inline', 'other', '', 2, 500, 0),
                ('2026-01-01T10:00:00Z', 'request', 'facebook', 'link', 'video', '', 1, 0, 0),
            ]
            con.executemany('INSERT INTO aggregates VALUES (?,?,?,?,?,?,?,?,?)', rows)
            con.commit()
        day = date(2026, 1, 2)
        home = await reports.render('home', day, day, compare=True)
        self.assertIn('новых 1, вернувшихся 1', home)
        self.assertIn('Предыдущий период', home)
        self.assertNotIn('<b>', home)
        downloads = await reports.render('downloads', day, day)
        for item in ('4096 байт', 'Inline: 2', 'Кружок: 2', 'Без описания и со спойлером: 1'):
            self.assertIn(item, downloads)
        self.assertIn('Истекло время ожидания: 1', await reports.render('errors', day, day))
        self.assertIn('250 мс', await reports.render('inline', day, day))
        self.assertIn('Пик: 13:00 UTC · запросов за период — 2', await reports.render('chart', day, day))
        csv_text = (await reports.export_csv(day, day)).decode('utf-8-sig')
        self.assertIn('audience_user_active', csv_text)
        self.assertIn('audience_user_returning', csv_text)
        self.assertNotIn('101', csv_text)
        self.assertNotIn('102', csv_text)
        self.assertIn('Предыдущий период недоступен', await reports.render('home', date.min, date.min, compare=True))
        self.assertIn('сокращён', await reports.render('audience', date(1, 1, 2), date(1, 1, 4), compare=True))

    async def test_platform_buttons_include_every_configured_platform(self):
        from routers import admin_router
        from services import settings
        keyboard = admin_router._keyboard('platforms', {}, False)
        callbacks = {button.callback_data for row in keyboard.inline_keyboard for button in row}
        self.assertTrue({'adm:platform_' + name for name in settings.PLATFORMS} <= callbacks)
