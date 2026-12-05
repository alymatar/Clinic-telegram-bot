import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")
os.environ.setdefault("DOCUMENT_PATH", "clinic_faq.md")

from app.handlers import bot


class FakeMessage:
    def __init__(self):
        self.replies = []

    async def reply_text(self, text):
        self.replies.append(text)


class BotAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    def make_update(self, chat_type="private"):
        message = FakeMessage()
        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=12345),
            effective_chat=SimpleNamespace(type=chat_type),
            effective_message=message,
        )
        return update, message

    async def test_private_active_account_is_authorized(self):
        update, message = self.make_update()
        with patch.object(bot, "ensure_telegram_account", return_value={"status": "active", "account_id": 1}):
            self.assertTrue(await bot.is_authorized(update))
        self.assertEqual(message.replies, [])

    async def test_revoked_account_gets_generic_safe_message(self):
        update, message = self.make_update()
        with patch.object(bot, "ensure_telegram_account", return_value={"status": "revoked", "account_id": 1}):
            self.assertFalse(await bot.is_authorized(update))
        self.assertEqual(len(message.replies), 1)
        self.assertIn("cannot access", message.replies[0].lower())
        self.assertNotIn("revoked", message.replies[0].lower())

    async def test_database_failure_gets_generic_message_without_exception_details(self):
        update, message = self.make_update()
        with patch.object(bot, "ensure_telegram_account", side_effect=RuntimeError("SQLITE_SECRET_DETAIL")):
            self.assertFalse(await bot.is_authorized(update))
        self.assertEqual(len(message.replies), 1)
        self.assertNotIn("SQLITE_SECRET_DETAIL", message.replies[0])
        self.assertIn("try again later", message.replies[0].lower())

    async def test_group_chat_is_rejected_without_creating_account(self):
        update, message = self.make_update(chat_type="group")
        with patch.object(bot, "ensure_telegram_account") as ensure:
            self.assertFalse(await bot.is_authorized(update))
        ensure.assert_not_called()
        self.assertEqual(message.replies, [])


if __name__ == "__main__":
    unittest.main()
