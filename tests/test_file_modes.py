"""Modes of the files the bot keeps: its own user only."""
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class NewFiles(unittest.TestCase):
    def test_database_and_cache_are_created_for_the_bot_user_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "bot.db")
            code = ("import os, sys; os.umask(0o022); sys.path.insert(0, sys.argv[1]); import bot;"
                    "open('later.txt', 'w').close()")
            subprocess.run([sys.executable, "-c", code, ROOT], cwd=tmp, check=True, capture_output=True,
                           env={**os.environ, "DB_PATH": db}, timeout=120)
            self.assertEqual(_mode(db), 0o600)
            self.assertEqual(_mode(os.path.join(tmp, "data", "cache")), 0o700)
            self.assertEqual(_mode(os.path.join(tmp, "later.txt")), 0o600)


@unittest.skipIf(os.getuid() == 0, "the test runs the entrypoint's unprivileged branch")
class ExistingFiles(unittest.TestCase):
    def test_entrypoint_tightens_existing_files(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        data, accounts = os.path.join(tmp, "data"), os.path.join(tmp, "accounts")
        files = [os.path.join(data, "cache", "a.html"), os.path.join(accounts, "x", "dc.db")]
        for path in files:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w"):
                pass
            os.chmod(path, 0o644)
            os.chmod(os.path.dirname(path), 0o755)
        with open(os.path.join(ROOT, "entrypoint.sh"), encoding="utf-8") as f:
            script = f.read()
        self.assertIn("/home/app/.config/webpreview", script)
        script = script.replace("/home/app/.config/webpreview", accounts).replace("/app/data", data)
        subprocess.run(["sh", "-c", script, "entrypoint", "true"], check=True, timeout=60)
        for path in files:
            self.assertEqual(_mode(path), 0o600, path)
            self.assertEqual(_mode(os.path.dirname(path)), 0o700, path)
        self.assertEqual(_mode(data), 0o700)


if __name__ == "__main__":
    unittest.main()
