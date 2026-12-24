import unittest
from unittest.mock import patch
from types import SimpleNamespace
from services import music_context

class MusicContextTests(unittest.TestCase):
    def tearDown(self): music_context._contexts.clear()
    def test_expiry(self):
        with patch.object(music_context, 'monotonic', return_value=100):
            music_context.put(SimpleNamespace(token='a', user_id='123'))
            self.assertEqual(music_context.get('a').user_id, '123')
        with patch.object(music_context, 'monotonic', return_value=100 + music_context.MUSIC_CONTEXT_TTL):
            self.assertIsNone(music_context.get('a'))

class FinalizationPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_and_retry_clear_identity_and_keep_temporary_context(self):
        from unittest.mock import AsyncMock, patch
        from services import queue
        from db.models import MusicRequest
        for retry in (False, True):
            token = 'r' * 32 if retry else 's' * 32
            request = MusicRequest(token=token, user_id='123', chat_id='456', status_message_id=7,
                                   inline_message_id='inline', tiktok_link='https://example.com',
                                   format_id='22', state='queued')
            job = object()
            session = SimpleNamespace(get=AsyncMock(side_effect=[request, job]),
                                      delete=AsyncMock(), commit=AsyncMock())
            async def transaction(job_id, name, op): return await op(session)
            with patch.object(queue, '_retry_finalization_transaction', side_effect=transaction):
                snapshot = await queue._finish_music_job(1, token, 'track', retry)
            self.assertEqual((request.user_id, request.chat_id, request.status_message_id, request.inline_message_id), ('', '', None, None))
            self.assertEqual((snapshot.user_id, snapshot.chat_id, snapshot.inline_message_id), ('123', '456', 'inline'))
            self.assertIs(music_context.get(token), snapshot)
            if retry: self.assertEqual(request.format_id, 'music-retry:22')
            session.commit.assert_awaited_once()
        music_context._contexts.clear()

class DatabasePrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import tempfile
        from pathlib import Path
        from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
        from db.base import Base
        from services import queue
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = create_async_engine(f'sqlite+aiosqlite:///{Path(self.tmp.name) / "music.db"}')
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn: await conn.run_sync(Base.metadata.create_all)
        self.session_patch = patch.object(queue, 'SessionLocal', self.factory)
        self.session_patch.start()
    async def asyncTearDown(self):
        self.session_patch.stop()
        await self.engine.dispose()
        self.tmp.cleanup()
        music_context._contexts.clear()
    async def test_old_rows_scrubbed_and_unclaimed_link_preserved(self):
        from db.models import MusicRequest
        from services import queue
        async with self.factory() as session:
            for token, state, user in [('done', 'done', '42'), ('ready', 'ready', '42'), ('fresh', 'ready', ''), ('active', 'queued', '42')]:
                session.add(MusicRequest(token=token, state=state, user_id=user, chat_id=user,
                    status_message_id=7 if user else None, tiktok_link='https://example.com'))
            await session.commit()
        await queue.scrub_finished_music_requests()
        async with self.factory() as session:
            done = await session.get(MusicRequest, 'done')
            ready = await session.get(MusicRequest, 'ready')
            fresh = await session.get(MusicRequest, 'fresh')
            active = await session.get(MusicRequest, 'active')
            self.assertEqual((done.user_id, done.chat_id, done.status_message_id), ('', '', None))
            self.assertEqual((ready.state, ready.user_id), ('expired', ''))
            self.assertEqual((fresh.state, fresh.user_id), ('ready', ''))
            self.assertEqual((active.state, active.user_id), ('queued', '42'))
    async def test_retry_cannot_be_reclaimed_as_deep_link(self):
        from db.models import MusicRequest
        from services import queue
        async with self.factory() as session:
            session.add(MusicRequest(token='retry', state='ready', user_id='', chat_id='',
                format_id='music-retry:', tiktok_link='https://example.com'))
            await session.commit()
            self.assertFalse(await queue.queue_music_deep_link(session, 'retry', '2', '2', 1))
    async def test_button_identity_is_not_persisted_before_enqueue(self):
        from db.models import MusicRequest
        from routers import inline_router
        from unittest.mock import AsyncMock
        result = SimpleNamespace(query="query", inline_message_id="inline", from_user=SimpleNamespace(id=42))
        bot = SimpleNamespace(edit_message_text=AsyncMock())
        music_context._contexts.clear()
        fake_url = patch.object(inline_router, "_canonical_url", AsyncMock(return_value="https://x.com/demo/status/123"))
        fake_url.start()
        self.addCleanup(fake_url.stop)
        async with self.factory() as session:
            await inline_router.chosen_music(result, session, bot)
            token = next(iter(music_context._contexts))
            row = await session.get(MusicRequest, token)
            self.assertEqual((row.user_id, row.chat_id, row.inline_message_id), ("", "", None))
            self.assertEqual(music_context.get(token).user_id, "42")
            from services import queue
            self.assertFalse(await queue.queue_music_deep_link(session, token, "2", "2", 1))

class MusicSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_pending_music_does_not_consume_request(self):
        from unittest.mock import AsyncMock
        from handlers import link as link_module
        token = 'a' * 32
        pending = link_module.PendingDownload(user_id=42, url='https://www.tiktok.com/@a/video/1')
        callback = SimpleNamespace(data='music:' + token, from_user=SimpleNamespace(id=42),
                                   message=SimpleNamespace(), inline_message_id=None, answer=AsyncMock())
        session = SimpleNamespace(get=AsyncMock(return_value=None))
        with patch.dict(link_module._pending, {token: pending}), patch.object(link_module.settings, 'blocked', return_value='Отключено') as blocked:
            await link_module.handle_music_recognition(callback, session, SimpleNamespace())
            self.assertIs(link_module._pending[token], pending)
            blocked.assert_called_once_with('tiktok', inline=False, music=True)
            callback.answer.assert_awaited_once_with('Отключено', show_alert=True)
