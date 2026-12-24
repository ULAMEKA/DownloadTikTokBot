"""Exercise the actual routers without polling Telegram or opening production data."""
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from aiogram.types import Update
from services import admin_access, analytics, campaigns, monitor, settings, telemetry


class AdminIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_dispatcher_roles_settings_and_anonymous_delivery(self):
        with ExitStack() as stack:
            folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            for module, name in [(analytics, "admin"), (admin_access, "access"), (campaigns, "ads")]:
                stack.enter_context(patch.object(module, "DB_PATH", folder / (name + ".db")))
            stack.enter_context(patch.object(settings, "PATH", folder / "settings.json"))
            stack.enter_context(patch.object(settings, "values", {}))
            stack.enter_context(patch.object(telemetry, "enabled", True))
            stack.enter_context(patch.object(monitor, "summary", AsyncMock(return_value="OK")))
            stack.enter_context(patch.dict(os.environ, TOKEN="123456:fake"))
            import main
            main.register_routes(main.dp)
            api = stack.enter_context(patch.object(main.bot.session, "make_request", AsyncMock(return_value=True)))
            owner = 8105928566
            uid = 234567891
            async def send(user, text, callback=False):
                api.reset_mock()
                actor = dict(id=user, is_bot=False, first_name="test")
                msg = {"message_id": 1, "date": 1234567890, "chat": {"type": "private", "id": user},
                       "from": actor, "text": text}
                payload = {"message": msg}
                if callback:
                    payload = {"callback_query": {"id": "1", "from": actor, "chat_instance": "1",
                                                  "message": msg, "data": text}}
                await main.dp.feed_update(main.bot, Update.model_validate(dict(update_id=1, **payload)))
                return [call.args[1] for call in api.await_args_list]

            self.assertFalse(await send(uid, "/admin"))
            self.assertIn("OK", (await send(owner, "/admin"))[-1].text)
            await send(owner, "adm:grant", True)
            await send(owner, str(uid))
            self.assertTrue(await admin_access.is_admin(uid))
            await send(uid, "adm:grant", True)
            await send(uid, "cfg:set:maintenance:1", True)
            self.assertTrue(settings.get("maintenance"))
            await send(uid, "ads:new", True)
            await send(owner, "adm:revoke", True)
            await send(owner, str(uid))
            await send(uid, "cfg:set:maintenance:0", True)
            self.assertTrue(settings.get("maintenance"))
            self.assertFalse(await send(uid, "old ad form"))
            self.assertIn("обслуживании", (await send(uid, "/start"))[-1].text)
            await send(owner, "cfg:set:maintenance:0", True)
            await send(uid, "/start")
            await send(owner, "cfg:set:twitter:0", True)
            await send(owner, "cfg:notice:twitter", True)
            await send(owner, "Временно отключено")
            query = {"id": "test", "from": {"id": uid, "is_bot": False, "first_name": "test"},
                     "query": "https://x.com/demo/status/123", "offset": ""}
            await main.dp.feed_update(main.bot, Update.model_validate(dict(update_id=2, inline_query=query)))
            self.assertEqual(api.await_args.args[1].button.text, "Временно отключено")
            await send(owner, "cfg:set:twitter:1", True)
            await send(owner, "cfg:set:preview:0", True)
            await send(owner, "cfg:set:music:0", True)
            await main.dp.feed_update(main.bot, Update.model_validate(dict(update_id=3, inline_query=query)))
            results = api.await_args.args[1].results
            self.assertTrue(results)
            self.assertNotIn("recognize_music", [item.id for item in results])
            await send(owner, "ads:home", True)
            self.assertIn("кампании", api.await_args.args[1].text)
            async with telemetry.track("https://x.com/secret/status/123", "private", "video_note"):
                telemetry.delivered("video", 256)
            with analytics._connect() as con:
                self.assertEqual(con.execute("select identifier from audience").fetchall(), [(uid,)])
                self.assertEqual(con.execute("select platform,mode,size from aggregates where event='success'").fetchall(),
                                 [("twitter", "video_note", 256)])
                self.assertNotIn("secret", str(con.execute("select * from aggregates").fetchall()))
                self.assertNotIn(str(uid), str(con.execute("select * from aggregates").fetchall()))

    async def test_unavailable_size_never_breaks_delivery(self):
        with patch.object(telemetry, "enabled", True), patch.object(analytics, "record_batch", AsyncMock()) as record:
            async with telemetry.track("", "attachment", "video_note"):
                telemetry.delivered("video", telemetry.file_size(Path("removed-after-upload.mp4")))
            self.assertEqual([name for name, _ in record.await_args.args[0]], ["request", "success", "video"])

    async def test_cache_error_and_success_are_separate_outcomes(self):
        from services import queue
        url = "https://x.com/test/status/123"
        session = SimpleNamespace(rollback=AsyncMock())
        cached = SimpleNamespace(is_multipart=False)
        with (patch.object(telemetry, "enabled", True),
              patch.object(analytics, "record_batch", AsyncMock()) as record,
              patch.object(queue, "find_cached_video", AsyncMock(return_value=cached)),
              patch.object(queue, "deliver_cached_video", AsyncMock(side_effect=[OSError(), None]))):
            with self.assertRaises(OSError):
                await queue.try_deliver_cached_video(None, session, url, chat_id="55", without_description=True)
            self.assertEqual(record.await_args.args[0][1][1]["reason"], "delivery")
            await queue.try_deliver_cached_video(None, session, url, chat_id="55", without_description=True)
            self.assertEqual([name for name, _ in record.await_args.args[0]], ["request", "success", "cache", "video"])

    async def test_revocation_during_report(self):
        with (patch.object(admin_access, "subscribers", AsyncMock(side_effect=[[42], []])),
              patch.object(monitor, "_marker_exists", return_value=False),
              patch.object(monitor.reports, "render", AsyncMock(return_value="report"))):
            bot = SimpleNamespace(send_message=AsyncMock())
            await monitor._send_report(bot, "daily", "today", None, None)
            bot.send_message.assert_not_awaited()
