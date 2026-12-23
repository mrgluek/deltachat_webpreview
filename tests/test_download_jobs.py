"""/download <url> runs within the same pools and hourly budgets as the other heavy commands."""
import unittest
from unittest.mock import patch

from tests.fakes import FakeBot, Msg, Event
from tests.test_audit_fixes import Setup

import bot


class DownloadCommand(Setup):
    def _send_command(self, msg_id=1, from_id=100):
        event = Event(Msg("/download https://example.org/a.pdf", chat_id=2, from_id=from_id, msg_id=msg_id),
                      "https://example.org/a.pdf")
        bot.download_command(FakeBot(), 1, event)

    def test_it_is_a_heavy_job(self):
        with patch.object(bot, "_start_job", return_value=True) as start, patch.object(bot, "_do_download") as download:
            self._send_command()
        download.assert_not_called()
        target, args = start.call_args[0][:2]
        self.assertIs(target, download)
        self.assertEqual(args[5], "https://example.org/a.pdf")
        self.assertEqual((start.call_args[1]["heavy"], start.call_args[1]["chat_id"], start.call_args[1]["user_id"]),
                         (True, 2, 100))

    def test_a_refused_job_is_answered_with_a_clock(self):
        bot._heavy_log.clear()
        self.addCleanup(bot._heavy_log.clear)
        with patch.object(bot, "HEAVY_HOURLY_CHAT", 1), patch.object(bot, "_do_download"), \
                patch.object(bot, "_react") as react:
            self._send_command(msg_id=1, from_id=101)
            self._send_command(msg_id=2, from_id=102)
        self.assertEqual([c[0][2:] for c in react.call_args_list], [(2, "⏱")])


if __name__ == "__main__":
    unittest.main()
