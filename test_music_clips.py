import io
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram.types import CallbackQuery, Message
from shazamio import Shazam
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from db.base import Base
from handlers import telegram_media as handler
from routers import command_router
from services import music_clips as clips, music_context, music_recognition as music, queue, telegram_media
from test_music_stream import write_audio, hit
from test_telegram_media_handlers import USER, VIDEO, PRIVATE


class ClipTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bot = AsyncMock()
        self.bot.return_value = self.message(message_id=78)
        self.addCleanup(clips.pending.clear)

    def message(self, **fields):
        data = {"message_id": 7, "date": 123, "chat": PRIVATE, "from": fields.pop("from_user", USER), **fields}
        return Message.model_validate(data, context={"bot": self.bot})

    def test_examples_boundaries_and_errors(self):
        self.assertIn("Пример:", music.TOO_LONG)
        self.assertEqual(music.TOO_LONG.count("<pre>"), 2)
        self.assertEqual(clips.parse("12:30–18:45"), clips.Clip(750, 1125))
        self.assertEqual(clips.parse("1:02:00 - 1:09:00"), clips.Clip(3720, 4140))
        for value in ("0:00-7:01", "1:60-2:20", "2:03-2:03", "-1:23-2:00",
                      "4:00-3:00", "1:60:00–2:01:00", "0:00", "00:00-01:00 extra"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                clips.parse(value)
        self.assertNotEqual(music.cache_key('u', None, clips.Clip(0, 5)),
                            music.cache_key('u', None, clips.Clip(1, 6)))

    async def test_real_seek_and_original_timestamps(self):
        path = self.root / "source.wav"
        write_audio(path, 500)
        seen = []

        async def recognize(audio):
            with wave.open(io.BytesIO(audio)) as w:
                seen.append((int.from_bytes(w.readframes(1), 'little'), w.getnframes()))
            return hit(str(len(seen)))

        with patch.object(Shazam, "recognize", side_effect=recognize):
            result = await queue._recognize_music_tracks(
                path, 500, input_options=telegram_media.INPUT_OPTIONS, clip=clips.Clip(450, 470),
            )
            self.assertIn("07:30 — Test — 1", result)
            self.assertIn("07:42 — Test — 2", result)
            self.assertEqual(seen, [(1450, 192000), (1462, 128000)])
            result = await queue._recognize_music_tracks(path, 500, clip=clips.Clip(490, 501))
            self.assertEqual(result, clips.OUTSIDE)
            self.assertEqual(len(seen), 2)

    async def test_telegram_owner_reply_validation_and_expiry(self):
        await handler.handle_attachment(self.message(), self.bot, self.message(video=dict(VIDEO, duration=490)).video, True, 7)
        menu = self.bot.await_args.args[0]
        self.assertIn("Пример:", menu.text)
        self.assertEqual(menu.parse_mode, "HTML")
        reply = self.message(text="7:30-8:00", reply_to_message=self.bot.return_value)
        self.assertFalse(handler.clip_reply(self.message(
            text=reply.text, from_user=dict(USER, id=43), reply_to_message=self.bot.return_value,
        )))
        with patch.object(handler, 'process_media') as process:
            async def submit(message):
                await handler.handle_clip_reply(message, self.bot, None, **handler.clip_reply(message))
            await submit(self.message(text="7:30-8:20", reply_to_message=self.bot.return_value))
            process.assert_not_awaited()
            await submit(reply)
            self.assertEqual(process.await_args.args[2:], ("clip", "music"))
            self.assertEqual(process.await_args.kwargs["clip"], clips.Clip(450, 480))
        with patch.object(clips, 'monotonic', return_value=10**14):
            self.assertFalse(handler.clip_reply(reply))

    async def test_link_reply_round_trips_through_sqlite_queue(self):
        engine = create_async_engine(f"sqlite+aiosqlite:///{self.root / 'clip.db'}")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        url = 'https://x.com/demo/status/1234567890'
        prompt = self.bot.return_value
        clips.bind(42, prompt, clips.Source(url=url, format_id="hd"))
        reply = self.message(text="1:02:00-1:09:00", reply_to_message=prompt)
        with (
            patch.object(queue, "SessionLocal", factory),
            patch.object(queue, "_recognize_music_from_source", return_value="found") as recognize,
            patch.object(queue, "notify_queue_enqueued"),
            patch.object(queue, 'show_music_request_result'),
            patch.object(music, '_results', {}),
        ):
            async with factory() as session:
                await handler.handle_clip_reply(reply, self.bot, session, **handler.clip_reply(reply))
            job = await queue._load_next_job()
            self.assertTrue(job.is_music)
            self.assertEqual(job.user_id, "42")
            await queue._process_music_job(self.bot, job, job.music_token)
            self.assertEqual(recognize.await_args.kwargs['clip'], clips.Clip(3720, 4140))
            self.assertEqual(recognize.await_args.args[2], "hd")
            self.assertIsNone(await queue._load_next_job())

    async def test_inline_clip_link_is_private_and_bound_to_owner(self):
        token = 'c' * 32
        url = 'https://x.com/demo/status/1234567890'
        request = queue.MusicRequestSnapshot(token, '42', '42', None, 'inline', url, None, 'done', music.TOO_LONG)
        with (
            patch.object(queue, '_get_music_bot_username', return_value='DemoBot'),
            patch.object(music_context, '_contexts', {}),
        ):
            music_context.put(request)
            await queue._offer_music_clip(self.bot, request, music.TOO_LONG)
            markup = self.bot.edit_message_text.await_args.kwargs['reply_markup']
            self.assertTrue(markup.inline_keyboard[0][0].url.endswith(f'?start=clip_{token}'))
            for user in [dict(USER, id=43), USER]:
                start = self.message(text=f'/start clip_{token}', from_user=user)
                await command_router.start_handler(start, None)
                self.assertEqual('Пример:' in self.bot.await_args.args[0].text, user == USER)
            self.assertEqual(clips.resolve(42, 42, 78).url, url)

    async def test_retry_button_on_matches_and_misses(self):
        for text in ('', '🎵 Треки\n• 00:00 — A'):
            for inline in (None, 'inline'):
                req = queue.MusicRequestSnapshot('c'*32, '42', '42', 78, inline,
                                                 'https://x.com/demo/status/123', None, 'done', text)
                with patch.object(queue, '_get_music_bot_username', return_value='DemoBot'):
                    await queue.show_music_request_result(self.bot, req, text)
                kwargs = self.bot.edit_message_text.await_args.kwargs
                self.assertIn('Если нужная музыка не распозналась', kwargs['text'])
                self.assertTrue(kwargs['text'].endswith(clips.EXAMPLES))
                button = kwargs['reply_markup'].inline_keyboard[-1][0]
                self.assertIn('Распознать по фрагменту', button.text)
                if inline:
                    self.assertIn('start=clip_', button.url)
                else:
                    self.assertEqual(button.callback_data, 'music_fragment')
                    self.assertEqual(clips.resolve(42, 42, 78).url, req.tiktok_link)

    async def test_fragment_callback_only_prompts_original_requester(self):
        source = clips.Source(file_id='file', duration=120)
        clips.bind(42, self.message(), source)
        for user in [dict(USER, id=43), USER]:
            callback = CallbackQuery.model_validate({
                'id': 'q', 'from': user, 'chat_instance': 'chat',
                'message': self.message(), 'data': clips.PICK,
            }, context={'bot': self.bot})
            await handler.router.propagate_event('callback_query', callback, bot=self.bot)
            if user != USER:
                self.assertTrue(self.bot.await_args.args[0].show_alert)
                self.assertIsNone(clips.resolve(43, 42, 78))
            else:
                self.assertIn('Пример:', self.bot.await_args.args[0].text)
                self.assertEqual(clips.resolve(42, 42, 78), source)
