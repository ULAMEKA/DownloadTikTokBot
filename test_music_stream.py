import asyncio
import io
import subprocess
import tempfile
import unittest
import wave
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from shazamio import RateLimited, Shazam

from services import analytics, music_recognition as music, queue, reports, telemetry
from services.telegram_media import INPUT_OPTIONS


def write_audio(path, seconds, *, silent=False):
    with wave.open(str(path), 'wb') as out:
        out.setparams((1, 2, 16000, 0, 'NONE', ''))
        for i in range(seconds):
            out.writeframesraw((0 if silent else 1000 + i).to_bytes(2, 'little') * 16000)


def hit(title):
    return {'track': {'title': title, 'subtitle': 'Test'}}


MISS = {'matches': []}


class MusicStreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'source.wav'

    async def scan(self, seconds, responses, *, silent=False, duration=None):
        write_audio(self.path, seconds, silent=silent)
        self.windows = []
        answers = iter(responses)

        async def answer(data):
            with wave.open(io.BytesIO(data)) as wav:
                self.windows.append((int.from_bytes(wav.readframes(1), 'little') - 1000,
                                     wav.getnframes(), wav.getframerate()))
            item = next(answers)
            if isinstance(item, Exception):
                raise item
            return item

        with patch.object(Shazam, 'recognize', side_effect=answer):
            return await queue._recognize_music_tracks(
                self.path, duration if duration is not None else seconds, input_options=INPUT_OPTIONS,
            )

    async def test_one_process_real_fingerprints_and_final_tail(self):
        write_audio(self.path, 31)
        samples = []

        async def send(*, sig, **kwargs):
            samples.append(sig.signature.samples)
            return hit('A' if len(samples) != 2 else 'B')

        with (
            patch.object(Shazam, 'send_recognize_request_v2', side_effect=send),
            patch('asyncio.create_subprocess_exec', wraps=asyncio.create_subprocess_exec) as launch,
        ):
            result = await queue._recognize_music_tracks(self.path, 31, input_options=INPUT_OPTIONS)
        launch.assert_awaited_once()
        self.assertIn('-protocol_whitelist', launch.await_args.args)
        self.assertEqual(samples, [12000, 12000, 7000])
        self.assertIn('00:00 — Test — A', result)
        self.assertIn('00:12 — Test — B', result)
        self.assertIn('00:24 — Test — A', result)

    async def test_shift_recovers_middle_track_in_order(self):
        result = await self.scan(36, [hit('A'), MISS, hit('B'), hit('A')])
        self.assertEqual([x[0] for x in self.windows], [0, 12, 6, 24])
        self.assertIn('00:06 — Test — B', result)
        self.assertEqual(result.count('Test — A'), 2)

    async def test_two_extra_checks_maximum_and_silence(self):
        self.assertEqual(await self.scan(420, [MISS] * 37), '')
        self.assertEqual(len(self.windows), 37)
        self.assertTrue(all(x[1:] == (192000, 16000) for x in self.windows))
        self.assertEqual(await self.scan(24, [], silent=True), '')
        self.assertEqual(self.windows, [])

    async def test_short_clip_speed_variants_only_on_miss(self):
        result = await self.scan(10, [MISS, MISS, hit('B')])
        self.assertEqual([x[2] for x in self.windows], [16000, 15200, 16800])
        self.assertIn('00:00 — Test — B', result)

    async def test_short_tail_without_a_full_shift_uses_first_window_for_speed_checks(self):
        result = await self.scan(13, [MISS, MISS, hit('C')])
        self.assertEqual(self.windows, [(0, 192000, 16000), (12, 16000, 16000), (0, 192000, 15200)])
        self.assertIn('00:00 — Test — C', result)
        await self.scan(17, [MISS, hit('A')])
        self.assertEqual(len(self.windows), 2)

    async def test_over_limit_known_or_underreported(self):
        with patch('asyncio.create_subprocess_exec') as launch:
            result = await queue._recognize_music_tracks(self.path, 421)
        launch.assert_not_awaited()
        self.assertIn('7 мин', result)
        self.assertIn('7 мин', await self.scan(421, [hit('A')] * 35, duration=420))
        self.assertLessEqual(len(self.windows), 35)

    async def test_exact_limit_with_aac_padding(self):
        source = self.path.with_suffix(".m4a")
        await asyncio.to_thread(
            subprocess.run, [queue.FFMPEG_EXE, "-v", "error", "-f", "lavfi", "-i",
                             "sine=frequency=440:duration=420", "-c:a", "aac", str(source)], check=True,
        )
        with patch.object(Shazam, "recognize", return_value=hit("A")) as recognize:
            result = await queue._recognize_music_tracks(source, 420)
        self.assertIn("Test — A", result)
        self.assertEqual(recognize.await_count, 35)

    async def test_long_link_blocked_before_ytdlp_file_transfer(self):
        def metadata(url, options, **kwargs):
            options["match_filter"]({"duration": 421}, incomplete=False)
            self.fail("transfer should be stopped")

        with (
            patch.object(queue, "VIDEO_DIR", self.path.parent),
            patch.object(queue, "_extract_ydl", side_effect=metadata),
            patch.object(queue, "_gallery_download") as fallback,
            patch.object(Shazam, "recognize") as recognize,
        ):
            for url in ("https://youtu.be/abcd1234", "https://www.tiktok.com/@a/video/123"):
                result = await queue._recognize_music_from_source(url, "music_limit", None)
                self.assertIn("7 мин", result)
        fallback.assert_not_called()
        recognize.assert_not_awaited()

    async def test_warning_uses_audio_duration_and_strict_threshold(self):
        for seconds, replies, expected in (
            (60, [TimeoutError()] + [hit('A')] * 4, False),
            (59, [TimeoutError()] + [hit('A')] * 4, True),
            (25, [hit('A'), hit('A'), TimeoutError()], False),
            (24, [hit('A'), MISS, TimeoutError()], False),
            (60, [hit('A')] * 4 + [RateLimited('limit')], False),
            (61, [hit('A')] * 4 + [RateLimited('limit')], True),
        ):
            with self.subTest(seconds=seconds, expected=expected), patch.object(telemetry, 'music_error') as report:
                result = await self.scan(seconds, replies)
                self.assertIn('Test — A', result)
                self.assertEqual(music.PARTIAL in result, expected)
                report.assert_called_once()

    async def test_errors_are_not_misses_and_throttling_stops_requests(self):
        for errors in ([TimeoutError(), TimeoutError()], [RateLimited('slow')], [{'error': 'bad'}, MISS]):
            with self.subTest(errors=errors):
                self.assertIsNone(await self.scan(24, errors))
                self.assertEqual(len(self.windows), len(errors))
        result = await self.scan(60, [hit('A'), RateLimited('slow')])
        self.assertIn('Test — A', result)
        self.assertIn('не полностью', result)
        self.assertEqual(len(self.windows), 2)

    async def test_malformed_tracks_and_error_envelopes_never_retry_as_misses(self):
        for reply in (hit([1]), {'matches': [], 'errors': [{'status': 'unavailable'}]}):
            self.assertIsNone(await self.scan(10, [reply, MISS, MISS]))
            self.assertEqual(len(self.windows), 1)

    async def test_timeout_preserves_partial_tracks_and_records_cause(self):
        original_read = music._read
        for deadline in (False, True):
            calls = 0

            async def stall(stream):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return await original_read(stream)
                if deadline:
                    await asyncio.sleep(2)
                raise asyncio.TimeoutError

            with (
                patch.object(music, '_read', side_effect=stall),
                patch.object(music, 'SCAN_TIMEOUT', 1, create=True),
                patch.object(telemetry, 'music_error') as report,
            ):
                result = await self.scan(36, [hit("A")])
            self.assertIn('Test — A', result)
            self.assertTrue(result.endswith(music.PARTIAL))
            report.assert_called_once_with("timeout", 1)

    async def test_cancel_reaps_ffmpeg_and_closes_http_client(self):
        write_audio(self.path, 150)
        entered = asyncio.Event()
        launch = asyncio.create_subprocess_exec
        children = []
        clients = []

        async def start(*args, **kwargs):
            child = await launch(*args, **kwargs)
            children.append(child)
            return child

        async def block(client, method, url, **kwargs):
            clients.append(client)
            entered.set()
            await asyncio.Event().wait()

        with (
            patch('asyncio.create_subprocess_exec', side_effect=start),
            patch('shazamio.HTTPClient.request', block),
            patch('shazamio.HTTPClient.close', autospec=True) as close,
        ):
            task = asyncio.create_task(queue._recognize_music_tracks(self.path, 150))
            try:
                await asyncio.wait_for(entered.wait(), 4)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 4)
        self.assertIsNotNone(children[0].returncode)
        self.assertEqual(clients[0].retry_options.attempts, 1)
        close.assert_awaited_once_with(clients[0])

    async def test_link_cache_only_reuses_complete_results(self):
        url = 'https://x.com/demo/status/984235'
        job = queue.QueueJob(1, '1', '1', 'song', url, None, None, 'music:token', None)
        request = queue.MusicRequestSnapshot('token', '1', '1', 17, None, url, None, 'queued', None)
        with (
            patch.object(music, '_results', {}, create=True) as cache,
            patch.object(music, 'monotonic', return_value=0, create=True) as clock,
            patch.object(queue, '_load_music_request', return_value=request),
            patch.object(queue, '_recognize_music_from_source', side_effect=[
                '', None, music.TOO_LONG, 'A\\n' + music.PARTIAL, 'B', 'C',
            ]) as recognize,
            patch.object(queue, '_finish_music_job', return_value=request),
            patch.object(queue, 'update_music_request_message'),
            patch.object(queue, 'show_music_request_result') as show,
        ):
            for _ in range(6):
                await queue._process_music_job(None, job, 'token')
            self.assertEqual(recognize.await_count, 5)
            self.assertEqual(show.await_args.args[-1], 'B')
            self.assertNotIn(url, repr(cache))
            clock.return_value = 3601
            await queue._process_music_job(None, job, 'token')
            self.assertEqual(show.await_args.args[-1], 'C')

    async def test_anonymous_music_failures_in_features_report(self):
        db = self.path.with_suffix('.db')
        today = datetime.now(timezone.utc).date()
        with patch.object(analytics, 'DB_PATH', db), patch.object(telemetry, 'enabled', True):
            async with telemetry.track('', 'attachment', 'recognition'):
                await self.scan(24, [TimeoutError('SECRET'), RateLimited('SECRET')])
            report = await reports.render('features', today, today)
            self.assertIn('Истекло время ожидания: 1', report)
            self.assertIn('Ограничение частоты: 1', report)
            self.assertNotIn(b'SECRET', db.read_bytes())
            self.assertEqual(await reports.health(), {})
