import asyncio
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from services import queue
from services import telegram_media as media
from test_media_preparation import _make_video


class TelegramMediaTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "fixture.mp4"
        self.work = self.root / "work"
        self.work.mkdir()
        directory = patch.object(queue, "VIDEO_DIR", self.work)
        directory.start()
        self.addCleanup(directory.stop)
        self.status = SimpleNamespace(
            message_id=57,
            chat=SimpleNamespace(id=42), is_topic_message=True, message_thread_id=17,
            edit_text=AsyncMock(), delete=AsyncMock(),
            answer=AsyncMock(), answer_document=AsyncMock(),
            reply_to_message=SimpleNamespace(message_id=23),
        )

        async def download(file_id, *, destination, timeout):
            self.assertEqual(file_id, "telegram-id")
            destination.write_bytes(self.source.read_bytes())

        self.bot = SimpleNamespace(
            get_file=AsyncMock(return_value=SimpleNamespace(file_path="telegram-id", file_size=100)),
            download_file=AsyncMock(side_effect=download),
            send_audio=AsyncMock(), send_video_note=AsyncMock(), send_voice=AsyncMock(),
        )

    def tearDown(self):
        self.assertEqual(list(self.work.iterdir()), [])

    async def process(self, action):
        await media.process_media(self.bot, self.status, "telegram-id", action, user_id=42)

    async def make_video(self, audio=True):
        await asyncio.to_thread(_make_video, self.source, video_codec="libx264",
                                audio_codec="aac" if audio else None, duration=1)

    async def test_real_conversions_repeated_file_skips_cache_and_storage(self):
        await self.make_video()
        outputs = []

        async def inspect(**kwargs):
            upload = kwargs.get("video_note") or kwargs["audio"]
            self.assertEqual(kwargs["reply_parameters"].message_id, 23)
            outputs.append(await asyncio.to_thread(queue._probe_media, Path(upload.path)))

        self.bot.send_audio.side_effect = inspect
        self.bot.send_video_note.side_effect = inspect
        with (
            patch.object(queue, "SessionLocal") as session,
            patch.object(queue, "_upload_to_storage") as storage,
            patch.object(queue, "find_cached_video") as lookup,
            patch.object(queue, "upsert_cached_video") as save,
        ):
            await self.process("note")
            await self.process("audio")
        self.assertEqual(self.bot.download_file.await_count, 2)
        note, audio = outputs
        self.assertEqual((note.width, note.height, note.audio_codec), (384, 384, "aac"))
        self.assertEqual((audio.has_video, audio.audio_codec), (False, "mp3"))
        for dependency in (session, storage, lookup, save):
            dependency.assert_not_called()

    async def test_voice_from_video_and_audio_only(self):
        await self.make_video()
        outputs = []

        async def inspect(**options):
            path = Path(options["voice"].path)
            self.assertEqual(path.suffix, ".ogg")
            self.assertEqual(options["reply_parameters"].message_id, 23)
            outputs.append(await asyncio.to_thread(queue._probe_media, path))

        self.bot.send_voice.side_effect = inspect
        await self.process("voice")
        audio = self.root / "source.mp3"
        await asyncio.to_thread(queue._convert_download, self.source, audio, audio_only=True)
        self.source = audio
        await self.process("voice")
        self.assertEqual([(p.has_video, p.audio_codec) for p in outputs], [(False, "opus")] * 2)
        self.bot.send_audio.assert_not_awaited()

    async def test_music_uses_real_audio_chunks_without_database(self):
        await self.make_video()
        async def recognize(data):
            self.assertTrue(data.startswith(b"RIFF"))
            return {"track": {"title": "Title", "subtitle": "A & B"}}

        with (
            patch("shazamio.Shazam.recognize", side_effect=recognize),
            patch.object(queue, "SessionLocal") as session,
        ):
            await self.process("music")
        session.assert_not_called()
        self.assertIn("A &amp; B — Title", self.status.edit_text.await_args.args[0])

    async def test_standalone_mp3_without_ffprobe(self):
        await asyncio.to_thread(
            subprocess.run, [queue.FFMPEG_EXE, "-v", "error", "-f", "lavfi", "-i",
                             "sine=frequency=440:duration=1", "-f", "mp3", str(self.source)],
            check=True,
        )
        with (
            patch.object(queue, "FFPROBE_EXE", None),
            patch.object(queue, "_recognize_music_tracks", return_value="Artist — Song") as recognize,
        ):
            await self.process("music")
        self.assertAlmostEqual(recognize.await_args.args[1], 1, delta=0.1)
        self.assertIn("Artist — Song", self.status.edit_text.await_args.args[0])

    async def test_silent_video_can_become_a_note_but_not_audio(self):
        await self.make_video(audio=False)
        await self.process("note")
        self.bot.send_video_note.assert_awaited_once()
        for action in ("music", "audio", "voice"):
            await self.process(action)
            self.assertEqual("Не удалось загрузить материал", self.status.edit_text.await_args.args[0])
        self.bot.send_audio.assert_not_awaited()

    async def test_invalid_document_and_playlist_cannot_supply_external_tracks(self):
        await self.make_video()
        target = self.root / "original.mp4"
        self.source.rename(target)
        for data in (b"not a movie", b"ffconcat version 1.0\nfile original.mp4\n"):
            async def download(file_id, *, destination, timeout):
                (destination.parent / "original.mp4").write_bytes(target.read_bytes())
                destination.write_bytes(data)
            self.bot.download_file.side_effect = download
            await self.process("audio")
            self.assertEqual("Не удалось загрузить материал", self.status.edit_text.await_args.args[0])
        self.bot.send_audio.assert_not_awaited()

    async def test_long_results_and_no_match_are_not_service_errors(self):
        await self.make_video()
        text = "Tracks" + "".join(f"\n{i}: " + "x" * 100 for i in range(60))
        with patch.object(queue, "_recognize_music_tracks", side_effect=[text, "", None]):
            await self.process("music")
            self.assertIn("59: ", self.status.answer.await_args.args[0])
            await self.process("music")
            self.assertIn("не найдена", self.status.edit_text.await_args.args[0])
            self.assertIn("Пример:", self.status.edit_text.await_args.args[0])
            self.assertTrue(self.status.edit_text.await_args.kwargs["reply_markup"].inline_keyboard)
            await self.process("music")
            self.assertIn("Не удалось", self.status.edit_text.await_args.args[0])

    async def test_cleanup_on_send_or_conversion_failure_and_size_limit(self):
        await self.make_video()
        with patch.object(queue, "MAX_TELEGRAM_PART_BYTES", 1):
            await self.process("audio")
            self.assertEqual("Не удалось загрузить материал", self.status.edit_text.await_args.args[0])
            self.bot.send_audio.assert_not_awaited()
        self.bot.send_audio.side_effect = OSError("send failed")
        with self.assertLogs(level="WARNING"):
            await self.process("audio")
            self.assertEqual(list(self.work.iterdir()), [])
            with patch.object(queue, "_convert_download", side_effect=TimeoutError):
                await self.process("audio")
        self.assertEqual("Не удалось загрузить материал", self.status.edit_text.await_args.args[0])

    async def test_interrupted_download_cleans_partial_file_and_releases_worker(self):
        async def cancel(*args, destination, **kwargs):
            destination.write_bytes(b"partial")
            raise asyncio.CancelledError
        self.bot.download_file.side_effect = cancel
        with self.assertRaises(asyncio.CancelledError):
            await self.process("music")
        self.assertFalse(queue.media_work_lock.locked())

    async def test_shared_worker_lock_delays_download(self):
        self.source.write_bytes(b"bad")
        with patch.object(queue, "media_work_lock", asyncio.Lock()):
            async with queue.media_work_lock:
                job = asyncio.create_task(self.process("note"))
                await asyncio.sleep(0)
                self.bot.download_file.assert_not_awaited()
            await job
            self.bot.download_file.assert_awaited_once()

    async def test_local_api_timeout_covers_get_file_and_upload(self):
        await self.make_video()
        with patch.object(queue, "LOCAL_BOT_API_URL", "http://localhost:8081"):
            await self.process("audio")
        self.bot.get_file.assert_awaited_once_with("telegram-id", request_timeout=3600)
        kwargs = self.bot.send_audio.await_args.kwargs
        self.assertEqual(kwargs["request_timeout"], 3600)
        self.assertEqual(kwargs["message_thread_id"], 17)

    async def test_failed_continuation_keeps_first_page_and_sends_complete_text(self):
        await self.make_video()
        text = "Tracks" + "".join(f"\n{i}: " + "x" * 100 for i in range(60))
        self.status.answer.side_effect = OSError("connection failed")
        with patch.object(queue, "_recognize_music_tracks", return_value=text):
            await self.process("music")
        self.assertIn("0: ", self.status.edit_text.await_args.args[0])
        self.assertIn("59: ", self.status.answer_document.await_args.kwargs["document"].data.decode())

    async def test_failed_extractions_report_failure_instead_of_no_match(self):
        await self.make_video()
        with (
            patch("asyncio.create_subprocess_exec", side_effect=OSError("ffmpeg")),
            patch("shazamio.Shazam.recognize") as recognize,
        ):
            await self.process("music")
        self.assertIn("Не удалось", self.status.edit_text.await_args.args[0])
        recognize.assert_not_awaited()

    async def test_queue_rechecks_priority_when_attachment_releases_lock(self):
        music = queue.QueueJob(1, "1", "1", "song", "url", None, None, "music:queued", None)
        video = queue.QueueJob(2, "2", "2", "clip", "url", None, None, None, None)
        with (
            patch.object(queue, "media_work_lock", asyncio.Lock()),
            patch.object(queue, "_wait_for_next_job", side_effect=[music, asyncio.CancelledError]),
            patch.object(queue, "_load_next_job", return_value=video),
            patch.object(queue, "_process_music_job") as recognize,
            patch.object(queue, "_process_video_job") as convert,
        ):
            async with queue.media_work_lock:
                task = asyncio.create_task(queue.process_queue(self.bot))
                await asyncio.sleep(0)
            with self.assertRaises(asyncio.CancelledError):
                await task
        recognize.assert_not_awaited()
        convert.assert_awaited_once_with(self.bot, video)

    async def test_cancellation_waits_for_conversion_before_cleanup(self):
        await self.make_video()
        started = threading.Event()
        release = threading.Event()
        source_exists = []

        def convert(source, output, **kwargs):
            started.set()
            release.wait(5)
            source_exists.append(source.exists())

        with patch.object(queue, "_convert_download", side_effect=convert):
            task = asyncio.create_task(self.process("note"))
            self.assertTrue(await asyncio.to_thread(started.wait, 5))
            task.cancel()
            await asyncio.sleep(.01)
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(source_exists, [True])
