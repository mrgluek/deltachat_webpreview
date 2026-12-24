"""Every environment variable the bot reads must be passed by docker-compose.yml (it has no env_file)."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Read by the code but intentionally not passed through compose (name -> reason).
NOT_PASSED = {}

_READ = re.compile(
    r"""(?:os\.environ\.get|os\.getenv|os\.environ\[|_env_int\(|_env_bool\()\s*\(?\s*["']([A-Z][A-Z0-9_]*)["']"""
)


def _read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


def _code_vars():
    found = set()
    for name in os.listdir(ROOT):
        if name.endswith(".py"):
            found.update(_READ.findall(_read(name)))
    return found


def _compose_vars():
    block = _read("docker-compose.yml").split("    environment:\n", 1)[1]
    names = set()
    for line in block.splitlines():
        m = re.match(r"\s+- ([A-Z][A-Z0-9_]*)=", line)
        if not m:
            break
        names.add(m.group(1))
    return names


def _example_vars():
    return set(re.findall(r"^([A-Z][A-Z0-9_]*)=", _read(".env.example"), re.M))


class ComposeEnvTest(unittest.TestCase):
    def test_parsers_find_variables(self):
        self.assertIn("JINA_API_KEY", _code_vars())
        self.assertIn("WEB_JOB_SLOTS", _code_vars())
        self.assertIn("DB_PATH", _compose_vars())
        self.assertIn("JINA_API_KEY", _example_vars())

    def test_code_variables_are_passed_by_compose(self):
        missing = _code_vars() - _compose_vars() - set(NOT_PASSED)
        self.assertEqual(sorted(missing), [], "read by the code, not in the compose environment list")

    def test_example_variables_are_passed_by_compose(self):
        missing = _example_vars() - _compose_vars() - set(NOT_PASSED)
        self.assertEqual(sorted(missing), [], "in .env.example, not in the compose environment list")


if __name__ == "__main__":
    unittest.main()
