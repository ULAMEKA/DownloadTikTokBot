import asyncio
import subprocess
import tempfile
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
            edit_text=AsyncMock(), delete=AsyncMock(), answer_audio=AsyncMock(),
            answer_video_note=AsyncMock(), answer=AsyncMock(), reply_to_message=SimpleNamespace(message_id=23),
        )

        async def download(file_id, *, destination, timeout):
            self.assertEqual(file_id, "telegram-id")
            destination.write_bytes(self.source.read_bytes())

        self.bot = SimpleNamespace(download=AsyncMock(side_effect=download))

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

        self.status.answer_audio.side_effect = inspect
        self.status.answer_video_note.side_effect = inspect
        with (
            patch.object(queue, "SessionLocal") as session,
            patch.object(queue, "_upload_to_storage") as storage,
            patch.object(queue, "find_cached_video") as lookup,
            patch.object(queue, "upsert_cached_video") as save,
        ):
            await self.process("note")
            await self.process("audio")
        self.assertEqual(self.bot.download.await_count, 2)
        note, audio = outputs
        self.assertEqual((note.width, note.height, note.audio_codec), (384, 384, "aac"))
        self.assertEqual((audio.has_video, audio.audio_codec), (False, "mp3"))
        for dependency in (session, storage, lookup, save):
            dependency.assert_not_called()

    async def test_music_uses_real_audio_chunks_without_database(self):
        await self.make_video()
        async def recognize(filename):
            self.assertTrue(Path(filename).read_bytes().startswith(b"RIFF"))
            return {"track": {"title": "Title", "subtitle": "A & B"}}

        with (
            patch.dict("sys.modules", {"shazamio": SimpleNamespace(
                Shazam=lambda **_: SimpleNamespace(recognize=recognize)
            )}),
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
        self.status.answer_video_note.assert_awaited_once()
        for action in ("music", "audio"):
            await self.process(action)
            self.assertIn("аудиодорож", self.status.edit_text.await_args.args[0])
        self.status.answer_audio.assert_not_awaited()

    async def test_invalid_document_and_playlist_cannot_supply_external_tracks(self):
        await self.make_video()
        target = self.root / "original.mp4"
        self.source.rename(target)
        for data in (b"not a movie", b"ffconcat version 1.0\nfile original.mp4\n"):
            async def download(file_id, *, destination, timeout):
                (destination.parent / "original.mp4").write_bytes(target.read_bytes())
                destination.write_bytes(data)
            self.bot.download.side_effect = download
            await self.process("audio")
            self.assertIn("формат", self.status.edit_text.await_args.args[0])
        self.status.answer_audio.assert_not_awaited()

    async def test_long_results_and_no_match_are_not_service_errors(self):
        await self.make_video()
        text = "Tracks" + "".join(f"\n{i}: " + "x" * 100 for i in range(60))
        with patch.object(queue, "_recognize_music_tracks", side_effect=[text, "", None]):
            await self.process("music")
            self.assertIn("59: ", self.status.answer.await_args.args[0])
            await self.process("music")
            self.assertIn("не найдена", self.status.edit_text.await_args.args[0])
            await self.process("music")
            self.assertIn("Не удалось", self.status.edit_text.await_args.args[0])

    async def test_cleanup_on_send_or_conversion_failure_and_size_limit(self):
        await self.make_video()
        with patch.object(queue, "MAX_TELEGRAM_PART_BYTES", 1):
            await self.process("audio")
            self.assertIn("слишком большой", self.status.edit_text.await_args.args[0])
            self.status.answer_audio.assert_not_awaited()
        self.status.answer_audio.side_effect = OSError("send failed")
        with self.assertLogs(level="WARNING"):
            await self.process("audio")
            self.assertEqual(list(self.work.iterdir()), [])
            with patch.object(queue, "_convert_download", side_effect=TimeoutError):
                await self.process("audio")
        self.assertIn("❌", self.status.edit_text.await_args.args[0])

    async def test_interrupted_download_cleans_partial_file_and_releases_worker(self):
        async def cancel(*args, destination, **kwargs):
            destination.write_bytes(b"partial")
            raise asyncio.CancelledError
        self.bot.download.side_effect = cancel
        with self.assertRaises(asyncio.CancelledError):
            await self.process("music")
        self.assertFalse(queue.media_work_lock.locked())

    async def test_shared_worker_lock_delays_download(self):
        self.source.write_bytes(b"bad")
        with patch.object(queue, "media_work_lock", asyncio.Lock()):
            async with queue.media_work_lock:
                job = asyncio.create_task(self.process("note"))
                await asyncio.sleep(0)
                self.bot.download.assert_not_awaited()
            await job
            self.bot.download.assert_awaited_once()
