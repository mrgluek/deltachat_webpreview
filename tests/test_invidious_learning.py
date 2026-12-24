"""An instance is added to the list by the administrator; pages that look like one are suggested."""
import unittest
from unittest.mock import MagicMock, patch

from tests.fakes import FakeBot, Msg, Event
from tests.test_audit_fixes import Setup

import bot
import database

PAGE = b"<title>Video</title><meta name='description' content='An alternative front-end to YouTube'>"


def _response():
    response = MagicMock()
    response.headers = {"Content-Type": "text/html"}
    cm = MagicMock()
    cm.__enter__.return_value = response
    return cm


class Learning(Setup):
    def setUp(self):
        super().setUp()
        getattr(bot, "_invidious_seen", {}).clear()

    def _fetch(self, host):
        with patch.object(bot, "_urlopen", return_value=_response()), patch.object(bot, "_read_body", return_value=PAGE):
            return bot._get_og_preview_data(f"https://{host}/watch?v=dQw4w9WgXcQ")

    def _list(self):
        with patch.object(bot, "_is_dc_admin", return_value=True), patch.object(bot, "_send") as send:
            bot.invidious_list_command(FakeBot(), 1, Event(Msg("/invidious_list")))
        return send.call_args[0][3]

    def test_the_page_is_still_recognised(self):
        self.assertTrue(self._fetch("yt.example.org")[2])

    def test_it_is_suggested_and_not_stored(self):
        self._fetch("yt.example.org")
        self.assertEqual(database.list_invidious_domains(), [])
        self.assertIn("/invidious_add yt.example.org", self._list())
        database.add_invidious_domain("yt.example.org")
        self.assertNotIn("/invidious_add yt.example.org", self._list())

    def test_the_suggestions_are_bounded(self):
        for i in range(50):
            self._fetch(f"yt{i}.example.org")
        self.assertEqual(self._list().count("/invidious_add "), bot.MAX_INVIDIOUS_SUGGESTIONS)

    def test_learning_can_be_switched_back_on(self):
        with patch.object(bot, "INVIDIOUS_AUTO_LEARN", True):
            self._fetch("yt.example.org")
        self.assertEqual(database.list_invidious_domains(), ["yt.example.org"])


if __name__ == "__main__":
    unittest.main()
