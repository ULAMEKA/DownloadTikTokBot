import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import promo
import services.queue as queue
from db.session import engine
from utils.logging_config import configure_logging
from utils.telegram_api import _configured_local_bot_api_url, create_bot_api_session


class RuntimeConfigTests(unittest.TestCase):
    def test_api_mode_controls_whether_local_address_is_used(self):
        local_url = "http://127.0.0.1:8081"
        cases = (
            ({}, ""),
            ({"TELEGRAM_BOT_API_URL": f" {local_url}/ "}, local_url),
            ({"TELEGRAM_BOT_API_MODE": "cloud", "TELEGRAM_BOT_API_URL": local_url}, ""),
            ({"TELEGRAM_BOT_API_MODE": "local", "TELEGRAM_BOT_API_URL": local_url}, local_url),
        )
        for env, expected in cases:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                self.assertEqual(_configured_local_bot_api_url(), expected)

    def test_api_mode_reports_misconfiguration(self):
        cases = (("local", "TELEGRAM_BOT_API_URL"), ("typo", "TELEGRAM_BOT_API_MODE"))
        for mode, error in cases:
            with self.subTest(mode=mode), patch.dict(os.environ, {"TELEGRAM_BOT_API_MODE": mode}, clear=True):
                with self.assertRaisesRegex(ValueError, error):
                    _configured_local_bot_api_url()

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
    def test_bot_log_discards_old_entries_without_creating_a_backup(self, basic_config):
        with tempfile.TemporaryDirectory() as directory:
            log_path = Path(directory) / "bot.log"
            backup_path = log_path.with_suffix(".log.1")
            log_path.write_text("old entry\n", encoding="utf-8")
            backup_path.write_text("archived entry\n", encoding="utf-8")
            with patch("utils.logging_config._LOG_PATH", log_path):
                configure_logging()

            handlers = basic_config.call_args.kwargs["handlers"]
            try:
                file_handler = next(handler for handler in handlers if isinstance(handler, logging.FileHandler))
                self.assertEqual(file_handler.maxBytes, 45_000_000)
                self.assertEqual(file_handler.encoding.lower().replace("-", ""), "utf8")
                self.assertFalse(backup_path.exists())
                self.assertEqual(log_path.read_text(encoding="utf-8"), "old entry\n")

                file_handler.maxBytes = 20
                logger = logging.Logger("test_bot_log", level=logging.INFO)
                logger.addHandler(file_handler)
                logger.info("new entry")
                logger.info("next")
                self.assertEqual(log_path.read_text(encoding="utf-8"), "new entry\nnext\n")
                self.assertEqual(list(log_path.parent.iterdir()), [log_path])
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
