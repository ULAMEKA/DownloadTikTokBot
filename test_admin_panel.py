import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from datetime import date

from services import admin_access
from routers import admin_router


class AdminAccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patcher = patch.object(admin_access, 'DB_PATH', Path(self.tmp.name) / 'access.db')
        self.patcher.start()

    async def asyncTearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    async def test_owner_controls_access_and_subscriptions(self):
        owner = admin_access.OWNER_ID
        self.assertTrue(await admin_access.is_admin(owner))
        self.assertIn(owner, await admin_access.subscribers('daily'))
        self.assertFalse(await admin_access.grant(123, 123))
        self.assertTrue(await admin_access.grant(owner, 123))
        self.assertTrue(await admin_access.is_admin(123))
        await admin_access.set_subscription(123, 'weekly', True)
        self.assertIn(123, await admin_access.subscribers('weekly'))
        self.assertTrue(await admin_access.revoke(owner, 123))
        self.assertNotIn(123, await admin_access.subscribers('weekly'))
        self.assertFalse(await admin_access.revoke(owner, owner))

    async def test_dates_are_inclusive_and_validate(self):
        self.assertEqual(admin_router.parse_custom_period('2026-01-02 2026-01-05'), (date(2026,1,2), date(2026,1,5)))
        with self.assertRaises(ValueError):
            admin_router.parse_custom_period('2026-01-05 2026-01-02')

    async def test_private_authorization(self):
        self.assertFalse(await admin_router._authorized(123, 'group'))
        self.assertFalse(await admin_router._authorized(123, 'private'))
        self.assertTrue(await admin_router._authorized(admin_access.OWNER_ID, 'private'))

class RouterSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def test_revoked_callback_and_group_command_do_not_show_report(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock
        from aiogram.types import Message, Chat
        message = Message.model_construct(message_id=1, date=None, chat=Chat(id=123, type='private'))
        callback = SimpleNamespace(message=message, from_user=SimpleNamespace(id=123), data='adm:home', answer=AsyncMock())
        state = Mock()
        state.clear = AsyncMock()
        with patch.object(admin_router.admin_access, 'is_admin', AsyncMock(return_value=False)), patch.object(admin_router, '_show', AsyncMock()) as show:
            await admin_router.admin_callback(callback, state)
            show.assert_not_awaited()
            callback.answer.assert_awaited_once()
        group_message = SimpleNamespace(from_user=SimpleNamespace(id=admin_access.OWNER_ID), chat=SimpleNamespace(type='group'))
        with patch.object(admin_router, '_show', AsyncMock()) as show:
            await admin_router.admin_command(group_message, state)
            show.assert_not_awaited()

    async def test_revoked_pending_input_is_cleared(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock
        message = SimpleNamespace(from_user=SimpleNamespace(id=123), chat=SimpleNamespace(type='private'))
        state = Mock(clear=AsyncMock())
        with patch.object(admin_router.admin_access, 'is_admin', AsyncMock(return_value=False)):
            await admin_router.admin_input(message, state)
        state.clear.assert_awaited_once()
