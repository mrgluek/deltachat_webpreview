import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import bot


class _Probe:
    """A fake _urlopen that records how many calls run at the same time."""

    def __init__(self, hold=0.15, fail=False):
        self.hold = hold
        self.fail = fail
        self.lock = threading.Lock()
        self.running = 0
        self.max_running = 0
        self.calls = 0

    def __call__(self, req, timeout=None):
        with self.lock:
            self.running += 1
            self.calls += 1
            self.max_running = max(self.max_running, self.running)
        try:
            time.sleep(self.hold)
            if self.fail:
                raise OSError("boom")
            resp = MagicMock()
            resp.__enter__.return_value = resp
            resp.headers = {}
            resp.read.side_effect = [b"Title: T\n\nMarkdown Content:\nbody", b""]
            return resp
        finally:
            with self.lock:
                self.running -= 1


def _patches(probe, slots, timeout=45.0, wait=5.0):
    return [
        patch.object(bot, "_jina_slots", threading.BoundedSemaphore(slots), create=True),
        patch.object(bot, "JINA_MAX_CONCURRENT", slots, create=True),
        patch.object(bot, "JINA_TIMEOUT_SECONDS", timeout),
        patch.object(bot, "JINA_QUEUE_WAIT_SECONDS", wait, create=True),
        patch.object(bot, "_urlopen", side_effect=probe),
        patch("bot._jina_budget_ok", return_value=True),
        patch("bot._check_jina_balance"),
        patch("bot.database.log_api_call"),
    ]


class _Ctx:
    def __init__(self, patches):
        self.patches = patches
        self.mocks = []

    def __enter__(self):
        self.mocks = [p.start() for p in self.patches]
        return self

    def __exit__(self, *a):
        for p in reversed(self.patches):
            p.stop()


def _slot_free(sem) -> bool:
    """True if every slot of the semaphore can be taken (nothing leaked)."""
    taken = 0
    while sem.acquire(blocking=False):
        taken += 1
    for _ in range(taken):
        sem.release()
    return taken


class TestJinaConcurrency(unittest.TestCase):
    def _burst(self, slots, n=8):
        probe = _Probe()
        with _Ctx(_patches(probe, slots, wait=30.0)):
            with ThreadPoolExecutor(max_workers=n) as ex:
                results = list(ex.map(lambda i: bot._fetch_from_jina(f"https://example.org/{i}"), range(n)))
        return probe, results

    def test_default_is_two(self):
        self.assertEqual(bot._parse_jina_max_concurrent(None), 2)
        self.assertEqual(bot.JINA_MAX_CONCURRENT, 2)

    def test_parse_clamps_and_falls_back(self):
        p = bot._parse_jina_max_concurrent
        self.assertEqual(p("3"), 3)
        self.assertEqual(p("0"), 1)
        self.assertEqual(p("-5"), 1)
        self.assertEqual(p("99"), 4)
        for bad in ("", "abc", "1.5", "nan"):
            self.assertEqual(p(bad), 2, bad)

    def test_default_limit_observed(self):
        probe, results = self._burst(bot.JINA_MAX_CONCURRENT)
        self.assertEqual(probe.calls, 8)
        self.assertLessEqual(probe.max_running, 2)
        self.assertEqual(probe.max_running, 2)
        self.assertTrue(all(r[2] for r in results))

    def test_env_override_observed(self):
        with patch.dict("os.environ", {"JINA_MAX_CONCURRENT": "3"}):
            slots = bot._parse_jina_max_concurrent(__import__("os").environ.get("JINA_MAX_CONCURRENT"))
        probe, _ = self._burst(slots)
        self.assertEqual(slots, 3)
        self.assertEqual(probe.max_running, 3)

    def test_one_slot_serialises(self):
        probe, _ = self._burst(1, n=4)
        self.assertEqual(probe.max_running, 1)


class TestJinaWaitBound(unittest.TestCase):
    def test_waiter_gives_up_within_bound_and_is_not_counted(self):
        probe = _Probe(hold=1.0)
        logged = []
        with _Ctx(_patches(probe, 1, timeout=45.0, wait=0.2)) as c:
            sem = bot._jina_slots
            with patch("bot.database.log_api_call", side_effect=logged.append):
                holder = threading.Thread(target=bot._fetch_from_jina, args=("https://example.org/slow",))
                holder.start()
                time.sleep(0.1)
                bot._job_ctx.jina_gave_up = False
                t0 = time.monotonic()
                result = bot._fetch_from_jina("https://example.org/waiter")
                waited = time.monotonic() - t0
                holder.join()
            self.assertEqual(result, (None, None, None, None))
            self.assertLess(waited, 0.6)  # about the queue wait, far below the 45 s request timeout
            self.assertEqual(probe.calls, 1)          # the waiter never reached the network
            self.assertEqual(logged.count("jina"), 1)  # and was not counted in the budget
            self.assertTrue(bot._jina_gave_up())
            self.assertEqual(_slot_free(sem), 1)       # released after the slow call

    def test_zero_wait_fails_at_once(self):
        probe = _Probe(hold=0.6)
        with _Ctx(_patches(probe, 1, wait=0.0)):
            holder = threading.Thread(target=bot._fetch_from_jina, args=("https://example.org/slow",))
            holder.start()
            time.sleep(0.1)
            t0 = time.monotonic()
            result = bot._fetch_from_jina("https://example.org/waiter")
            self.assertLess(time.monotonic() - t0, 0.3)
            holder.join()
        self.assertEqual(result, (None, None, None, None))
        self.assertEqual(probe.calls, 1)

    def test_queue_wait_parsing(self):
        p = bot._parse_jina_queue_wait
        self.assertEqual(p(None, 45.0), 5.0)
        self.assertEqual(p("", 45.0), 5.0)
        self.assertEqual(p("2.5", 45.0), 2.5)
        self.assertEqual(p("0", 45.0), 0.0)
        for bad in ("abc", "-1", "nan", "inf"):
            self.assertEqual(p(bad, 45.0), 5.0, bad)
        self.assertEqual(p("100", 45.0), 45.0)
        self.assertEqual(p(None, 3.0), 3.0)  # default never exceeds the request timeout
        self.assertEqual(bot.JINA_QUEUE_WAIT_SECONDS, 5.0)

    def test_give_up_flag_does_not_leak_into_next_job(self):
        seen = []
        done = threading.Event()

        def first():
            bot._job_ctx.jina_gave_up = True  # what a give-up inside this job leaves behind

        def second():
            seen.append(bot._jina_gave_up())
            done.set()

        with patch.dict(bot._pools, {"auto": threading.BoundedSemaphore(1)}):
            ev = threading.Event()
            def first_job():
                first()
                ev.set()
            self.assertTrue(bot._start_job(first_job))
            ev.wait(5)
            time.sleep(0.1)
            self.assertTrue(bot._start_job(second))
            done.wait(5)
        self.assertEqual(seen, [False])

    def test_released_after_success_error_and_timeout(self):
        for fail in (False, True):
            probe = _Probe(hold=0.0, fail=fail)
            with _Ctx(_patches(probe, 2)):
                bot._fetch_from_jina("https://example.org/a")
                self.assertEqual(_slot_free(bot._jina_slots), 2, f"fail={fail}")
        probe = _Probe(hold=0.0)
        with _Ctx(_patches(probe, 2)), patch.object(bot, "_urlopen", side_effect=TimeoutError("t")):
            bot._fetch_from_jina("https://example.org/a")
            self.assertEqual(_slot_free(bot._jina_slots), 2)

    def test_gave_up_writes_no_cache_entry(self):
        bot._job_ctx.jina_gave_up = True
        with patch("bot.database.add_cached_og") as add:
            bot._cache_og("h", "__FAILED_BLOCK__", "HTTP 403")
        add.assert_not_called()
        bot._job_ctx.jina_gave_up = False
        with patch("bot.database.add_cached_og") as add:
            bot._cache_og("h", "T", None)
        add.assert_called_once()


if __name__ == "__main__":
    unittest.main()
