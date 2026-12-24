"""The monolith options of /archive and /previewjs."""
import contextlib
import unittest
from unittest.mock import AsyncMock, patch

import bot


class ArchiveOptions(unittest.TestCase):
    def _flags(self, **values):
        with patch.multiple(bot, create=True, **values) if values else contextlib.nullcontext(), \
                patch("shutil.which", return_value=None), \
                patch.object(bot, "_run_monolith_process", new_callable=AsyncMock, return_value=(0, "")) as run, \
                patch.object(bot, "_is_anubis_blocked", return_value=False):
            bot._run_monolith_job("https://example.org/", "/nonexistent/output.html")
        cmd = run.call_args[0][0]
        return [a for a in cmd if a in ("-I", "-j", "-e")]

    def test_defaults(self):
        self.assertEqual(self._flags(), ["-e", "-I"])

    def test_settings(self):
        self.assertEqual(self._flags(ARCHIVE_JAVASCRIPT=False), ["-e", "-I", "-j"])
        self.assertEqual(self._flags(ARCHIVE_ISOLATE=False), ["-e"])

    def test_setting_values(self):
        for raw, expected in (("", True), ("0", False), ("false", False), ("Off", False), ("1", True), ("maybe", True)):
            with self.subTest(raw), patch.dict("os.environ", {"X_FLAG": raw}):
                self.assertIs(bot._env_bool("X_FLAG", True), expected)


if __name__ == "__main__":
    unittest.main()
