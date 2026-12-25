import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import InlineQueryResultCachedVoice, InlineQueryResultCachedVideo
from routers import inline_router
from services import inline_voice, queue, settings, telemetry, analytics


class InlineVoiceTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        inline_voice._ready.clear()

    async def test_circle_button_sends_separate_cached_video_only_for_owner(self):
        key = inline_voice.prepare("42", "stored-circle", "twitter", 123, circle=True)
        query = SimpleNamespace(query=key, from_user=SimpleNamespace(id=43, is_bot=False), answer=AsyncMock())
        await inline_router.handle_inline_query(query, AsyncMock())
        self.assertEqual(query.answer.await_args.kwargs["results"], [])
        query.from_user.id = 42
        await inline_router.handle_inline_query(query, AsyncMock())
        answer = query.answer.await_args.kwargs
        self.assertTrue(answer["is_personal"])
        self.assertEqual(answer["cache_time"], 0)
        result, = answer["results"]
        self.assertIsInstance(result, InlineQueryResultCachedVideo)
        self.assertEqual(result.video_file_id, "stored-circle")
        self.assertIsNone(result.input_message_content)
        with (patch.object(telemetry, "enabled", True), patch.object(analytics, "touch", AsyncMock()),
              patch.object(analytics, "record_batch", AsyncMock()) as record):
            await inline_router.inline_router.propagate_event(
                "chosen_inline_result", SimpleNamespace(query=key, result_id=result.id, from_user=query.from_user),
            )
            events = record.await_args.args[0]
            self.assertEqual([name for name, _ in events], ["request", "success", "video"])
            self.assertEqual(events[0][1]["mode"], "video_note")
        with patch.dict(settings.values, twitter=False):
            self.assertIsNone(inline_voice.lookup(key, 42))
        with patch.object(inline_voice, "TTL", 0):
            expired = inline_voice.prepare("42", "expired", "telegram", 10, circle=True)
            self.assertIsNone(inline_voice.lookup(expired, 42))

    async def test_uploaded_voice_is_selectable_only_by_requester(self):
        bot = AsyncMock()
        bot.send_voice.return_value = SimpleNamespace(message_id=55, voice=SimpleNamespace(file_id="telegram-voice"))
        job = queue.QueueJob(1, "42", "42", "sample", "https://pin.it/SECRET", None, None,
                             "inline_convert:voice:destination", None)
        with tempfile.TemporaryDirectory() as directory, patch.object(queue, "STORAGE_CHAT_ID", "-1001"):
            path = Path(directory) / "sample.ogg"
            path.write_bytes(b"fixture")
            await queue._prepare_inline_message(bot, job, "destination", path)
            bot.delete_message.assert_awaited_once_with(chat_id="-1001", message_id=55)
            self.assertEqual(bot.send_voice.await_args.kwargs["chat_id"], "-1001")
            data = bot.edit_message_text.await_args.kwargs
            self.assertEqual(data["inline_message_id"], "destination")
            self.assertNotIn("SECRET", str(data))
            key = data["reply_markup"].inline_keyboard[0][0].switch_inline_query_current_chat
            self.assertTrue(key.startswith(inline_voice.PREFIX))

        query = SimpleNamespace(query=key, from_user=SimpleNamespace(id=43), answer=AsyncMock())
        await inline_router.handle_inline_query(query, AsyncMock())
        self.assertEqual(query.answer.await_args.kwargs["results"], [])
        query.from_user.id = 42
        await inline_router.handle_inline_query(query, AsyncMock())
        answer = query.answer.await_args.kwargs
        self.assertTrue(answer["is_personal"])
        self.assertEqual(answer["cache_time"], 0)
        result, = answer["results"]
        self.assertIsInstance(result, InlineQueryResultCachedVoice)
        self.assertEqual(result.voice_file_id, "telegram-voice")
        self.assertIsNone(result.input_message_content)
        with patch.object(telemetry, "enabled", True), patch.object(analytics, "record_batch", AsyncMock()) as record:
            await inline_router.chosen_ready_media(SimpleNamespace(query=key, result_id=result.id, from_user=query.from_user))
            events = record.await_args.args[0]
            self.assertEqual([name for name, _ in events], ["request", "success", "voice"])
            self.assertEqual(events[0][1]["platform"], "pinterest")
        with patch.dict(settings.values, pinterest=False):
            self.assertIsNone(inline_voice.lookup(key, 42))
        with patch.object(inline_voice, "TTL", 0):
            expired = inline_voice.prepare("42", "expired", "telegram", 10)
            self.assertIsNone(inline_voice.lookup(expired, 42))

    async def test_failed_telegram_upload_type_still_cleans_storage(self):
        bot = AsyncMock()
        bot.send_voice.return_value = SimpleNamespace(voice=None, message_id=66)
        with patch.object(queue, "STORAGE_CHAT_ID", "-1001"), self.assertRaises(queue.MediaPreparationError):
            await queue._prepare_inline_message(bot, None, "inline", Path("test.ogg"))
        bot.delete_message.assert_awaited_once_with(chat_id="-1001", message_id=66)
        bot.edit_message_text.assert_not_awaited()

    async def test_link_to_voice_from_audio_or_video_post(self):
        import asyncio
        from services.post_media import DownloadedPost, PostPreview
        from test_media_preparation import _make_video

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            video = root / "input.mp4"
            audio = root / "input.mp3"
            await asyncio.to_thread(_make_video, video, video_codec="libx264", audio_codec="aac", duration=1)
            await asyncio.to_thread(queue._convert_download, video, audio, audio_only=True)
            for media in (audio, video):
                query = SimpleNamespace(query="https://soundcloud.com/artist/track?si=SECRET", answer=AsyncMock())
                preview = PostPreview(has_audio=True, has_video=media == video)
                with (patch.object(inline_router, "STORAGE_CHAT_ID", "-1001"),
                      patch.object(inline_router, "check_inline_preview", return_value=preview)):
                    await inline_router.handle_inline_query(query, AsyncMock())
                ids = {item.id for item in query.answer.await_args.kwargs["results"]}
                self.assertIn("download_voice", ids)
                self.assertEqual("download_circle" in ids, media == video)
                bot = AsyncMock()
                probes = []

                async def upload(**options):
                    probes.append(await asyncio.to_thread(queue._probe_media, Path(options["voice"].path)))
                    return SimpleNamespace(message_id=7, voice=SimpleNamespace(file_id="file"))

                bot.send_voice.side_effect = upload
                job = queue.QueueJob(1, "42", "42", "test", query.query, None, None,
                                     "inline_convert:voice:destination", None)
                with (patch.object(queue, "VIDEO_DIR", root),
                      patch.object(queue, "STORAGE_CHAT_ID", "-1001"),
                      patch.object(queue, "_download_post", return_value=DownloadedPost((media,))),
                      patch.object(queue, "_discard_job", AsyncMock()) as discard):
                    await queue._process_converted_download(bot, job)
                discard.assert_awaited_once_with(1)
                self.assertEqual([p.audio_codec for p in probes], ["opus"])
                self.assertEqual(bot.edit_message_text.await_args.kwargs["inline_message_id"], "destination")
                bot.send_message.assert_not_awaited()
                bot.delete_message.assert_awaited_once_with(chat_id="-1001", message_id=7)
                self.assertEqual(set(root.iterdir()), {video, audio})
