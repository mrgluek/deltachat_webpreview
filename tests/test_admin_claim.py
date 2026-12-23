"""The administrator is a key fingerprint; a bot without one is claimed with a token."""
import unittest
from unittest.mock import MagicMock, patch

from tests.fakes import FakeBot, Msg, Event, SELF_FP
from tests.test_audit_fixes import Setup

import bot
import database
import set_admin

KEY = "%040X" % (0x1000 + 100)  # FakeRpc's fingerprint of contact 100


class Claim(Setup):
    def _initadmin(self, payload="", b=None):
        b = b or FakeBot(private_chats={1})
        event = Event(Msg(f"/initadmin {payload}".strip(), chat_id=1, from_id=100), payload)
        with patch.object(bot, "_send") as send:
            bot.initadmin_command(b, 1, event)
        return send.call_args[0][3]

    def test_without_the_token_nothing_changes(self):
        for payload in ("", "wrong", "ключ"):
            with self.subTest(payload):
                self.assertNotIn("You are now the admin", self._initadmin(payload))
        self.assertFalse(database.get_admin_fingerprint())
        self.assertFalse(database.get_config("admin_dc_email"))

    def test_with_the_token_the_sender_key_becomes_admin(self):
        token = database.get_or_create_admin_token()
        self.assertEqual(token, database.get_or_create_admin_token())
        self.assertIn("You are now the admin", self._initadmin(token))
        self.assertEqual(database.get_admin_fingerprint(), KEY)
        self.assertFalse(database.get_config("admin_init_token"))
        self.assertIn("already set", self._initadmin(token))

    def test_a_sender_without_a_key_is_not_stored(self):
        b = FakeBot(private_chats={1})
        b.rpc.get_contact_encryption_info = lambda accid, cid: "No encryption."
        self._initadmin(database.get_or_create_admin_token(), b)
        self.assertFalse(database.get_admin_fingerprint())
        self.assertFalse(database.get_config("admin_dc_email"))

    def test_the_token_from_the_environment(self):
        with patch.object(bot, "ADMIN_INIT_TOKEN", "a-long-chosen-token"):
            self.assertNotIn("now the admin", self._initadmin(database.get_or_create_admin_token()))
            self.assertIn("now the admin", self._initadmin("a-long-chosen-token"))

    def test_a_short_environment_token_is_not_used(self):
        with patch.object(bot, "ADMIN_INIT_TOKEN", "1234"):
            self.assertNotIn("now the admin", self._initadmin("1234"))

    def test_an_address_alone_is_not_the_admin(self):
        database.set_config("admin_dc_email", "user100@example.net")
        self.assertFalse(bot._is_dc_admin(FakeBot(), 1, 100))
        self.assertFalse(database.get_admin_fingerprint())
        self.assertIn("now the admin", self._initadmin(database.get_or_create_admin_token()))
        bot._forget_admin_cache()
        self.assertTrue(bot._is_dc_admin(FakeBot(), 1, 100))

    def test_help_names_the_claim_command_until_a_key_is_stored(self):
        database.set_config("admin_dc_email", "user100@example.net")
        self.assertIn("/initadmin <token>", bot.get_help_text(FakeBot(), 1, 100))
        database.set_admin_fingerprint(KEY)
        bot._forget_admin_cache()
        self.assertNotIn("/initadmin", bot.get_help_text(FakeBot(), 1, 101))

    def test_the_token_is_logged_while_there_is_no_admin(self):
        with self.assertLogs("webpreview_bot", "WARNING") as log:
            bot._announce_admin_claim()
        self.assertIn(f"/initadmin {database.get_or_create_admin_token()}", "\n".join(log.output))
        database.set_admin_fingerprint(KEY)
        with self.assertNoLogs("webpreview_bot"):
            bot._announce_admin_claim()


class ServerScript(Setup):
    def _run(self, *answers):
        with patch("builtins.input", side_effect=answers), patch("builtins.print") as out:
            set_admin.main()
        return "\n".join(str(c[0][0]) for c in out.call_args_list if c[0])

    def test_an_address_needs_a_fingerprint(self):
        out = self._run("admin@example.net", "")
        self.assertFalse(database.get_config("admin_dc_email"))
        self.assertIn(f"/initadmin {database.get_or_create_admin_token()}", out)
        self._run("admin@example.net", "not a fingerprint")
        self.assertFalse(database.get_config("admin_dc_email"))
        self.assertFalse(database.get_admin_fingerprint())

    def test_address_and_fingerprint(self):
        self._run("admin@example.net", " ".join(KEY[i:i + 4] for i in range(0, 40, 4)).lower())
        self.assertEqual(database.get_config("admin_dc_email"), "admin@example.net")
        self.assertEqual(database.get_admin_fingerprint(), KEY)

    def test_clear(self):
        database.set_config("admin_dc_email", "admin@example.net")
        database.set_admin_fingerprint(KEY)
        self._run("clear", "clear")
        self.assertFalse(database.get_config("admin_dc_email"))
        self.assertFalse(database.get_admin_fingerprint())


if __name__ == "__main__":
    unittest.main()
