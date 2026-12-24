import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from services import settings, monitor
from utils.logging_config import PrivacyFilter


class OperationsTests(unittest.TestCase):
    def test_persistent_limits_and_platform_gate(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(settings, "PATH", Path(folder) / "settings.json"), patch.object(settings, "values", {}):
            settings.change("note", 30)
            settings.change("youtube", False)
            settings.values.clear()
            settings.load()
            self.assertEqual(settings.get("note"), 30)
            self.assertTrue(settings.blocked("youtube"))
            self.assertFalse(settings.blocked("tiktok"))
            with self.assertRaises(ValueError):
                settings.change("note", 90)

    def test_removed_services_do_not_break_existing_settings(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(settings, "PATH", Path(folder) / "settings.json"), patch.object(settings, "values", {}):
            settings.PATH.write_text('{"youtube":false,"facebook":true,"notice_reddit":"old","vimeo":false}')
            settings.load()
            self.assertEqual(settings.values, {"youtube": False})
            self.assertEqual(set(settings.PLATFORMS), set(monitor.PLATFORM_HOSTS))
            for name in ("facebook", "reddit", "vimeo"):
                self.assertNotIn(name, settings.SWITCHES)
                self.assertFalse(settings.valid(name, True))

    def test_logs_do_not_link_chats_to_content(self):
        record = logging.LogRecord("root", 40, "", 1, "Ошибка: chat=%s url=%s", (123, "https://example.org"), None)
        PrivacyFilter().filter(record)
        self.assertNotIn("123", record.getMessage())
        self.assertNotIn("example.org", record.getMessage())

    def test_alert_deduplication_and_recovery(self):
        alerts = monitor.AlertState()
        self.assertFalse(alerts.update({"disk": "диск"}))
        self.assertEqual(len(alerts.update({"disk": "диск"})), 1)
        self.assertFalse(alerts.update({"disk": "диск"}))
        self.assertEqual(len(alerts.update({})), 1)
        self.assertFalse(alerts.update({}))
