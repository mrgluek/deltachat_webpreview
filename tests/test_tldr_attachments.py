"""/tldr with an attachment: the file is read by a job, and a finished file of another type is not waited for."""
import os
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from tests.fakes import FakeBot, Msg, Event
from tests.test_audit_fixes import Setup

import bot


class Attachments(Setup):
    def _file(self, name, data):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def _msg(self, path):
        msg = Msg("/tldr", chat_id=1, from_id=100, msg_id=7)
        msg.file = path
        msg.view_type = "file"
        return msg

    def test_the_handler_leaves_the_attachment_to_a_job(self):
        b = FakeBot(private_chats={1})
        jobs = []
        with patch.object(bot, "_start_job", side_effect=lambda target, args=(), **kw: jobs.append((target, args, kw)) or True), \
                patch.object(bot, "_extract_audio_from_msg_or_quote", return_value=(None, None)) as extract:
            bot._handle_tldr_command(b, 1, Event(self._msg(self._file("a.zip", b"PK\x03\x04" + b"x" * 100))))
            extract.assert_not_called()
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0][2]["pool"], "heavy")
            with patch.object(bot, "_send") as send:
                jobs[0][0](*jobs[0][1])
            extract.assert_called_once()
            self.assertIn("Usage", send.call_args[0][3])

    def test_a_downloaded_file_of_another_type_is_not_waited_for(self):
        b = MagicMock()
        msg = self._msg(self._file("a.zip", b"PK\x03\x04" + b"x" * 100))
        b.rpc.get_message.return_value = msg
        start = time.monotonic()
        self.assertEqual(bot._download_and_read_media_file(b, 1, msg, timeout=5.0), (None, None, None))
        self.assertLess(time.monotonic() - start, 1.0)

    def test_a_file_that_arrives_later_is_still_read(self):
        b = MagicMock()
        pending = Msg("/tldr", msg_id=8)
        pending.view_type = "voice"
        done = self._msg(self._file("a.ogg", b"OggS\x00\x02data"))
        b.rpc.get_message.side_effect = [pending, done]
        data, mime, kind = bot._download_and_read_media_file(b, 1, pending, timeout=5.0)
        self.assertEqual((mime, kind), ("audio/ogg", "audio"))


if __name__ == "__main__":
    unittest.main()
