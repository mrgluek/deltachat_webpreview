"""What `COPY . .` puts into the image."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _ignored(path, patterns):
    """.dockerignore matching, for the forms this file uses: names, *, **/ and a trailing slash."""
    parts = path.split("/")
    for pattern in patterns:
        rx = re.escape(pattern.rstrip("/")).replace(r"\*\*/", "(?:.*/)?").replace(r"\*", "[^/]*")
        if any(re.fullmatch(rx, "/".join(parts[:i])) for i in range(1, len(parts) + 1)):
            return True
    return False


class BuildContext(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, ".dockerignore"), encoding="utf-8") as f:
            self.patterns = [line.strip() for line in f if line.strip() and not line.startswith("#")]

    def test_settings_and_development_files_stay_out(self):
        for path in (".env", ".env.local", ".env.bak-20260101", ".env.example", "sub/.env", "bot.py.bak",
                     "old.env.bak-1", "docker-compose.yml.bak-20260101", "bot.py.bak-old", "update.log", ".update.lock",
                     "tests/test_x.py", ".pi/taskplane.json", "data/webpreview.db"):
            with self.subTest(path):
                self.assertTrue(_ignored(path, self.patterns))

    def test_the_bot_goes_in(self):
        for path in ("bot.py", "netsafe.py", "database.py", "dc_fingerprint.py", "transports_view.py", "set_admin.py",
                     "entrypoint.sh", "requirements.txt", "icon.png"):
            with self.subTest(path):
                self.assertFalse(_ignored(path, self.patterns))


if __name__ == "__main__":
    unittest.main()
