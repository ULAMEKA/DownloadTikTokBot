import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import promo
import services.queue as queue
from db.session import engine
from utils.logging_config import configure_logging
from utils.telegram_api import create_bot_api_session


class RuntimeConfigTests(unittest.TestCase):
    def test_local_bot_api_session_uses_configured_endpoint(self):
        self.assertIsNone(create_bot_api_session(""))
        session = create_bot_api_session("http://127.0.0.1:8081/")
        self.assertTrue(session.api.is_local)
        self.assertEqual(
            session.api.api_url("bot-token", "sendVideo"),
            "http://127.0.0.1:8081/botbot-token/sendVideo",
        )

    def test_uncached_ad_delay_is_five_seconds(self):
        self.assertEqual(promo.AD_DISPLAY_SECONDS, 5)

    def test_uncached_placeholder_requests_a_five_second_deadline(self):
        class LoopStub:
            def time(self):
                return 100.0

        queue._placeholder_ready_at.clear()
        with patch.object(queue.asyncio, "get_running_loop", return_value=LoopStub()):
            queue.hold_placeholder("123", 456)

        self.assertEqual(queue._placeholder_ready_at[("123", 456)], 105.0)

    def test_sql_echo_is_disabled(self):
        self.assertFalse(engine.echo)

    @patch("utils.logging_config.logging.basicConfig")
    def test_bot_log_uses_bounded_rotation(self, basic_config):
        configure_logging()
        handlers = basic_config.call_args.kwargs["handlers"]
        try:
            rotating = next(handler for handler in handlers if hasattr(handler, "maxBytes"))
            self.assertEqual(rotating.maxBytes, 45_000_000)
            self.assertEqual(rotating.backupCount, 1)
            self.assertEqual(rotating.encoding.lower().replace("-", ""), "utf8")
        finally:
            for handler in handlers:
                handler.close()


class CachedDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_file_upload_gets_extended_request_timeout(self):
        bot = Mock(edit_message_media=AsyncMock(return_value=Mock(video=None)))
        with patch.object(queue, "LOCAL_BOT_API_URL", "http://127.0.0.1:8081"):
            await queue._deliver_video(
                bot, "123", None, file_id=None, video_path=Path("video.mp4"),
                placeholder_message_id=12,
            )
        self.assertEqual(
            bot.edit_message_media.await_args.kwargs["request_timeout"],
            queue.LOCAL_UPLOAD_TIMEOUT_SECONDS,
        )

    async def test_cached_delivery_without_placeholder_requests_no_sleep(self):
        class BotStub:
            async def send_video(self, **kwargs):
                return None

        with patch.object(queue.asyncio, "sleep", new_callable=AsyncMock) as sleep:
            result = await queue._deliver_video(
                BotStub(),
                "123",
                None,
                file_id="cached-file-id",
                video_path=None,
            )

        self.assertEqual(result, "cached-file-id")
        sleep.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
