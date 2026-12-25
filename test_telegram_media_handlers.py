import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.methods import AnswerCallbackQuery
from aiogram.types import CallbackQuery, Message

from handlers import telegram_media as handler


USER = {"id": 42, "first_name": "A", "is_bot": False}
VIDEO = dict(file_id="clip", file_unique_id="v", duration=90, width=240, height=360)
AUDIO = dict(file_id="song", file_unique_id="a", duration=120)
DOCUMENT = dict(file_id="doc", file_unique_id="d")
GROUP = dict(id=-1001, type="supergroup")
PRIVATE = dict(id=42, type="private")


class AttachmentHandlerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = AsyncMock()
        self.bot.me.return_value = SimpleNamespace(username="DemoBot")
        worker = patch.object(handler, "process_media", new_callable=AsyncMock)
        self.process = worker.start()
        self.addCleanup(worker.stop)
        self.bot.return_value = self.message(message_id=78)

    def tearDown(self):
        handler._menus.clear()

    def message(self, **fields):
        data = {"message_id": 7, "date": 123, "chat": PRIVATE, "from": USER, **fields}
        return Message.model_validate(data, context={"bot": self.bot})

    async def dispatch(self, **fields):
        return await handler.router.propagate_event("message", self.message(**fields), bot=self.bot)

    async def click(self, data, user_id=42, chat=PRIVATE, message_id=78):
        callback = CallbackQuery.model_validate({
            "id": "q", "from": dict(USER, id=user_id), "chat_instance": "chat",
            "message": self.message(chat=chat, message_id=message_id), "data": data,
        }, context={"bot": self.bot})
        await handler.router.propagate_event("callback_query", callback, bot=self.bot)

    def buttons(self):
        menu = self.bot.await_args.args[0]
        return [button.callback_data for row in menu.reply_markup.inline_keyboard for button in row]

    async def test_music_duration_limit_preserves_conversions(self):
        await self.dispatch(video=dict(VIDEO, duration=421))
        self.assertIn("7 мин", self.bot.await_args.args[0].text)
        self.assertEqual([x.split(":")[1] for x in self.buttons()], ["note", "audio", "voice"])
        await self.dispatch(audio=dict(AUDIO, duration=420))
        self.assertIn(":music:", self.buttons()[0])
        await self.dispatch(chat=GROUP, audio=dict(AUDIO, duration=421), caption="@DemoBot",
                            caption_entities=[dict(type="mention", offset=0, length=8)])
        self.assertIn("7 мин", self.bot.await_args.args[0].text)
        self.process.assert_not_awaited()

    async def test_video_offers_four_actions_and_downloads_only_after_selection(self):
        for index, action in enumerate(("note", "music", "audio", "voice")):
            await self.dispatch(video=VIDEO)
            buttons = self.buttons()
            self.assertEqual(len(buttons), 4)
            self.assertTrue(all(len(item.encode()) <= 64 and "clip" not in item for item in buttons))
            self.process.assert_not_awaited()
            await self.click(buttons[index])
            self.assertEqual(self.process.await_args.args[2:], ("clip", action))
            self.assertEqual(self.process.await_args.kwargs["user_id"], 42)
            self.process.reset_mock()

    async def test_private_audio_and_media_documents(self):
        for fields, file_id in [
            (dict(audio=AUDIO), "song"),
            (dict(document=dict(DOCUMENT, mime_type="audio/mpeg")), "doc"),
            (dict(document=dict(DOCUMENT, file_name="SONG.FLAC")), "doc"),
        ]:
            await self.dispatch(**fields)
            self.process.assert_not_awaited()
            buttons = self.buttons()
            self.assertEqual([item.split(":")[1] for item in buttons], ["music", "voice"])
            await self.click(buttons[1])
            self.assertEqual(self.process.await_args.args[2:], (file_id, "voice"))
            self.process.reset_mock()
        await self.dispatch(document=dict(DOCUMENT, mime_type="video/mp4"))
        self.assertEqual(len(self.buttons()), 4)
        self.process.assert_not_awaited()

    async def test_only_exact_bot_mention_triggers_group_reply_in_same_topic(self):
        video = self.message(chat=GROUP, video=VIDEO, message_id=92)
        await self.dispatch(
            chat=GROUP, reply_to_message=video, is_topic_message=True, message_thread_id=17,
            text="🎬 @DEMOBlT @demobot", entities=[
                dict(type="mention", offset=3, length=8), dict(type="mention", offset=12, length=8),
            ],
        )
        menu = self.bot.await_args.args[0]
        self.assertEqual(menu.chat_id, -1001)
        self.assertEqual(menu.message_thread_id, 17)
        self.assertEqual(menu.reply_parameters.message_id, 92)
        await self.click(self.buttons()[0], chat=GROUP)
        self.assertEqual(self.process.await_args.args[2:], ("clip", "note"))

    async def test_group_mention_in_caption_and_audio_reply(self):
        mention = [dict(type="mention", offset=0, length=8)]
        await self.dispatch(chat=GROUP, video=VIDEO, caption="@DemoBot", caption_entities=mention)
        self.assertEqual(len(self.buttons()), 3)
        await self.dispatch(chat=GROUP, reply_to_message=self.message(chat=GROUP, audio=AUDIO),
                            text="@DemoBot", entities=mention)
        self.assertEqual(self.process.await_args.args[2:], ("song", "music"))

    async def test_unrelated_messages_fall_through(self):
        for fields in (
            dict(chat=GROUP, audio=AUDIO), dict(chat=GROUP, video=VIDEO),
            dict(chat=GROUP, text="@DemoBot2", entities=[dict(type="mention", offset=0, length=9)],
                 reply_to_message=self.message(chat=GROUP, video=VIDEO)),
            dict(chat=GROUP, text="hey", reply_to_message=self.message(chat=GROUP, audio=AUDIO)),
            dict(text="https://youtu.be/abcd"), dict(document=dict(DOCUMENT, mime_type="application/pdf")),
        ):
            self.assertIs(await self.dispatch(**fields), UNHANDLED)
        self.bot.assert_not_awaited()
        self.process.assert_not_awaited()

    async def test_rejects_foreign_or_replayed_click_without_consuming_valid_menu(self):
        await self.dispatch(video=VIDEO)
        data = self.buttons()[1]
        for kwargs in (dict(user_id=99), dict(chat=GROUP), dict(message_id=999)):
            await self.click(data, **kwargs)
            self.assertIsInstance(self.bot.await_args.args[0], AnswerCallbackQuery)
            self.assertTrue(self.bot.await_args.args[0].text)
        self.process.assert_not_awaited()
        await asyncio.gather(self.click(data), self.click(data))
        self.process.assert_awaited_once()

    async def test_expired_menu_does_not_process_file(self):
        with patch.object(handler, "MENU_TTL_SECONDS", 0):
            await self.dispatch(video=VIDEO)
            data = self.buttons()[2]
            await asyncio.sleep(.01)
            await self.click(data)
        self.process.assert_not_awaited()
        self.assertFalse(handler._menus)

    async def test_cloud_limit_rejected_before_download(self):
        with patch("services.queue.LOCAL_BOT_API_URL", ""):
            await self.dispatch(audio=dict(AUDIO, file_size=25_000_000))
        self.assertEqual("Не удалось загрузить материал", self.bot.await_args.args[0].text)
        self.process.assert_not_awaited()
