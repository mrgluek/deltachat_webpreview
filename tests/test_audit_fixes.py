"""Security and load audit of 2.32.6 (findings 3-15). Finding 1, 2 and the proxy: test_netsafe.py."""
import io
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest.mock import MagicMock, patch

_TEST_DB = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
os.environ["DB_PATH"] = _TEST_DB
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot
import database
import netsafe
from PIL import Image

from tests.fakes import FakeBot, Msg, Event

database.DB_PATH = _TEST_DB
database.init_db()


def fresh_db(testcase):
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    old = database.DB_PATH
    database.DB_PATH = tmp.name
    database.init_db()

    def undo():
        database.DB_PATH = old
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(tmp.name + suffix)
            except OSError:
                pass
    testcase.addCleanup(undo)


class DbConnCounter:
    """Counts database connections (database._connect) while active."""
    def __enter__(self):
        self.count = 0
        self._orig = database._connect

        def counting(*a, **k):
            self.count += 1
            return self._orig(*a, **k)
        database._connect = counting
        return self

    def __exit__(self, *exc):
        database._connect = self._orig


class Setup(unittest.TestCase):
    def setUp(self):
        fresh_db(self)
        bot.dc_accid = 1
        bot._processed_msg_ids.clear()
        bot._user_rate_limits.clear()
        bot._forget_admin_cache()
        bot._forget_chat_bots()
        netsafe.clear_dns_cache()


# ── #3: direct image links are handled on a worker, after exclusion and rate limit ──
class DirectImage(Setup):
    def _run(self, url, **flags):
        b = FakeBot(private_chats={1})
        database.set_greeted(100)
        ev = Event(Msg(url, chat_id=1, from_id=100))
        started = []
        with patch.object(bot, "_start_job", side_effect=lambda *a, **k: started.append(a[0]) or True), \
                patch.object(bot, "_download_and_compress_image", side_effect=AssertionError("download on the event thread")), \
                patch.object(bot, "_is_bot_blocked", return_value=False), \
                patch("socket.getaddrinfo", side_effect=AssertionError("DNS on the event thread")):
            bot.on_new_message(b, 1, ev)
        return started

    def test_image_link_starts_a_job_and_does_not_download_inline(self):
        self.assertEqual(self._run("https://img.example.org/a.png"), [bot._do_direct_image])

    def test_excluded_image_link_is_not_fetched(self):
        database.add_exclusion("img.example.org")
        self.assertEqual(self._run("https://img.example.org/a.png"), [])

    def test_rate_limited_user_gets_no_image_fetch(self):
        bot._user_rate_limits[100] = time.time()
        self.assertEqual(self._run("https://img.example.org/a.png"), [])

    def test_oversize_image_is_refused_by_byte_cap(self):
        class Resp:
            headers = {"Content-Type": "image/png"}
            status = 200
            def __init__(self): self.n = 0
            def read(self, n=-1):
                self.n += n
                return b"x" * n
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with patch.object(bot, "_urlopen", return_value=Resp()):
            ok, msg, _ = bot._download_and_compress_image("https://img.example.org/a.png", 1)
        self.assertFalse(ok)
        self.assertIn("10 MB", msg)

    def test_trickling_image_hits_the_deadline(self):
        class Slow:
            headers = {"Content-Type": "image/png"}
            status = 200
            def read(self, n=-1):
                time.sleep(0.2)
                return b"x"
            def __enter__(self): return self
            def __exit__(self, *a): return False
        t0 = time.monotonic()
        with patch.object(bot, "_urlopen", return_value=Slow()), patch.object(bot, "FETCH_DEADLINE", 0.8):
            ok, msg, _ = bot._download_and_compress_image("https://img.example.org/a.png", 1)
        self.assertFalse(ok)
        self.assertLess(time.monotonic() - t0, 4)

    def test_temp_dir_is_removed_after_sending(self):
        d = tempfile.mkdtemp(prefix="image_webp_")
        p = os.path.join(d, "compressed.webp")
        open(p, "wb").write(b"x")
        with patch.object(bot, "_send"):
            bot._send_image_to_chat(MagicMock(), 1, 1, p, "info", "https://x.org/a.png")
        self.assertFalse(os.path.exists(d))

    def test_failed_compression_removes_temp_dir(self):
        before = {e for e in os.listdir(tempfile.gettempdir()) if e.startswith("image_")}

        class Resp:
            headers = {"Content-Type": "image/png"}
            status = 200
            def __init__(self): self.d = b"not an image at all"
            def read(self, n=-1):
                d, self.d = self.d, b""
                return d
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with patch.object(bot, "_urlopen", return_value=Resp()):
            ok, *_ = bot._download_and_compress_image("https://img.example.org/a.png", 1)
        after = {e for e in os.listdir(tempfile.gettempdir()) if e.startswith("image_")}
        self.assertFalse(ok)
        self.assertEqual(before, after)


# ── #4: image bombs ──
class ImageBombs(unittest.TestCase):
    def test_pixel_limit(self):
        buf = io.BytesIO()
        Image.new("1", (8000, 8000)).save(buf, "PNG")  # 64 Mpixel, a few KB
        self.assertLess(len(buf.getvalue()), 100_000)
        with self.assertRaises(ValueError):
            bot._open_image(buf.getvalue())
        # compress_image falls back to the original bytes instead of decoding
        self.assertEqual(bot.compress_image(buf.getvalue()), buf.getvalue())

    def test_normal_image_passes(self):
        buf = io.BytesIO()
        Image.new("RGB", (400, 300), "red").save(buf, "PNG")
        self.assertEqual(bot._open_image(buf.getvalue()).size, (400, 300))

    def test_long_animation_keeps_one_frame(self):
        frames = [Image.new("RGB", (16, 16), (i * 3 % 255, 0, 0)) for i in range(bot.MAX_ANIMATION_FRAMES + 10)]
        buf = io.BytesIO()
        frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=50)
        img = bot._open_image(buf.getvalue())
        out = io.BytesIO()
        w, h, animated = bot._save_image_as_webp(img, out, max_dim=800, quality=70)
        self.assertFalse(animated)
        self.assertEqual(Image.open(io.BytesIO(out.getvalue())).n_frames, 1)

    def test_short_animation_is_kept(self):
        frames = [Image.new("RGB", (16, 16), (i * 40, 0, 0)) for i in range(5)]
        buf = io.BytesIO()
        frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=50)
        out = io.BytesIO()
        _, _, animated = bot._save_image_as_webp(bot._open_image(buf.getvalue()), out, max_dim=800, quality=70)
        self.assertTrue(animated)

    def test_page_html_is_capped(self):
        class Resp:
            headers = {"Content-Type": "text/html"}
            def __init__(self): self.sent = 0
            def read(self, n=-1):
                self.sent += n
                return (b"<p>x</p>" * (n // 8 + 1))[:n]
            def __enter__(self): return self
            def __exit__(self, *a): return False
        r = Resp()
        with patch.object(bot, "_urlopen", return_value=r):
            html, err = bot._download_page_html("https://news.example.org/")
        self.assertIsNone(html)
        self.assertLessEqual(r.sent, 2 * (bot.MAX_HTML_BYTES + 70_000))


# ── #5: global limits ──
class Limits(Setup):
    def test_job_queue_is_bounded(self):
        gate = threading.Event()
        started = []
        with patch.object(bot, "JOB_QUEUE_LIMIT", 5), patch.object(bot, "_pool_pending", {"auto": 0, "heavy": 0, "archive": 0}):
            results = [bot._start_job(lambda: (started.append(1), gate.wait(5))) for _ in range(20)]
            gate.set()
        self.assertEqual(results.count(True), 5)
        self.assertEqual(results.count(False), 15)

    def test_concurrency_is_capped(self):
        running, peak = [0], [0]
        lock = threading.Lock()
        done = threading.Semaphore(0)

        def work():
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            time.sleep(0.05)
            with lock:
                running[0] -= 1
            done.release()
        with patch.object(bot, "_pools", {"auto": threading.BoundedSemaphore(2), "heavy": threading.BoundedSemaphore(2), "archive": threading.BoundedSemaphore(1)}), patch.object(bot, "JOB_QUEUE_LIMIT", 50), \
                patch.object(bot, "_pool_pending", {"auto": 0, "heavy": 0, "archive": 0}):
            for _ in range(10):
                self.assertTrue(bot._start_job(work))
            for _ in range(10):
                done.acquire(timeout=5)
        self.assertLessEqual(peak[0], 2)

    def test_hourly_budget_per_chat_and_global(self):
        with patch.object(bot, "_heavy_log", {}), patch.object(bot, "HEAVY_HOURLY_CHAT", 3), patch.object(bot, "HEAVY_HOURLY_GLOBAL", 5), \
                patch.object(bot, "_pool_pending", {"auto": 0, "heavy": 0, "archive": 0}):
            res = [bot._start_job(lambda: None, chat_id=1, heavy=True) for _ in range(5)]
            self.assertEqual(res, [True, True, True, False, False])  # chat budget
            res2 = [bot._start_job(lambda: None, chat_id=2, heavy=True) for _ in range(5)]
            self.assertEqual(res2.count(True), 2)  # 3 of 5 global used, 2 left

    def test_keep_command_is_rate_limited(self):
        b = FakeBot()
        bot._user_rate_limits[100] = time.time()
        ev = Event(Msg("/keep https://news.example.org/a", from_id=100), payload="https://news.example.org/a")
        with patch.object(bot, "_start_job_or_react") as sj, patch.object(bot, "_react") as react:
            bot._handle_keep_command(b, 1, ev)
        sj.assert_not_called()
        react.assert_called_with(b, 1, 1, "⏱")

    def test_download_refused_when_cache_is_full(self):
        with patch.object(bot, "CACHE_MAX_BYTES", 10), patch.object(bot, "_cache_dir_bytes", return_value=11):
            self.assertFalse(bot._disk_has_room(0))
        with patch.object(bot, "_cache_dir_bytes", return_value=0), \
                patch("shutil.disk_usage", return_value=MagicMock(free=5, total=100)):
            self.assertFalse(bot._disk_has_room(0))  # under 10 % free
        with patch.object(bot, "_cache_dir_bytes", return_value=0), \
                patch("shutil.disk_usage", return_value=MagicMock(free=50, total=100)):
            self.assertTrue(bot._disk_has_room(0))

    def test_download_flow_refuses_when_full(self):
        b = FakeBot()
        with patch.object(bot, "_disk_has_room", return_value=False), patch.object(bot, "_detect_and_get_file_info", return_value=(True, "a.pdf", 100)), \
                patch.object(bot, "_download_file") as dl, patch.object(bot, "_is_internal_or_invalid_url", return_value=False):
            bot._do_download(b, 1, 1, 7, 100, "https://files.example.org/a.pdf")
        dl.assert_not_called()

    def test_cache_pruned_to_size_cap_oldest_first(self):
        with tempfile.TemporaryDirectory() as d, patch.object(bot, "CACHE_DIR", d), patch.object(bot, "CACHE_MAX_BYTES", 1000):
            now = time.time()
            for i in range(10):
                p = os.path.join(d, f"f{i}")
                open(p, "wb").write(b"x" * 300)
                os.utime(p, (now - 100 + i, now - 100 + i))
            removed, left = bot._prune_cache_dir(now)
            self.assertLessEqual(left, 800)
            self.assertFalse(os.path.exists(os.path.join(d, "f0")))
            self.assertTrue(os.path.exists(os.path.join(d, "f9")))

    def test_stale_temp_dirs_are_pruned(self):
        d = tempfile.mkdtemp(prefix="webdownload_")
        old = time.time() - 7200
        os.utime(d, (old, old))
        fresh = tempfile.mkdtemp(prefix="webdownload_")
        self.addCleanup(lambda: __import__("shutil").rmtree(fresh, ignore_errors=True))
        bot._prune_temp_dirs()
        self.assertFalse(os.path.exists(d))
        self.assertTrue(os.path.exists(fresh))


# ── #6: amplification ──
class Amplification(Setup):
    def test_images_per_document_are_capped_and_deduplicated(self):
        from bs4 import BeautifulSoup
        html = "".join(f'<img src="https://victim.example.org/s?q={i}">' for i in range(500))
        html += '<img src="https://victim.example.org/same.png">' * 20
        soup = BeautifulSoup(html, "html.parser")
        calls = []
        with patch.object(bot, "_download_image_bytes", side_effect=lambda u, d=None: calls.append(u) or None):
            bot._inline_soup_images(soup, "https://page.example.org/")
        self.assertLessEqual(len(calls), bot.MAX_INLINE_IMAGES)
        self.assertEqual(len(calls), len(set(calls)))

    def test_same_image_is_fetched_once(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup('<img src="https://c.example.org/a.png">' * 10, "html.parser")
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), "blue").save(buf, "PNG")
        with patch.object(bot, "_download_image_bytes", return_value=buf.getvalue()) as dl:
            bot._inline_soup_images(soup, "https://page.example.org/")
        self.assertEqual(dl.call_count, 1)
        self.assertEqual(len([i for i in soup.find_all("img") if i.get("src", "").startswith("data:")]), 10)

    def test_404_does_not_retry_other_user_agents(self):
        import urllib.error
        err = urllib.error.HTTPError("https://c.example.org/a.png", 404, "nf", {}, None)
        with patch.object(bot, "_urlopen", side_effect=err) as uo:
            self.assertIsNone(bot._download_image_bytes("https://c.example.org/a.png"))
        self.assertEqual(uo.call_count, 1)

    def test_403_still_tries_next_user_agent(self):
        import urllib.error
        err = urllib.error.HTTPError("https://c.example.org/a.png", 403, "no", {}, None)
        with patch.object(bot, "_urlopen", side_effect=err) as uo:
            bot._download_image_bytes("https://c.example.org/a.png")
        self.assertEqual(uo.call_count, 3)


# ── #7: Jina ──
class JinaBudget(Setup):
    def test_user_budget(self):
        with patch.object(bot, "JINA_USER_DAILY_LIMIT", 3), patch.object(bot, "JINA_DAILY_LIMIT", 100), \
                patch.object(bot, "_urlopen", side_effect=OSError("down")), patch.object(bot, "_check_jina_balance"):
            bot._job_ctx.user_id = 7
            self.addCleanup(lambda: setattr(bot._job_ctx, "user_id", None))
            for _ in range(10):
                bot._fetch_from_jina("https://a.example.org/x")
        self.assertEqual(database.count_api_calls_since("jina:7", 86400), 3)
        self.assertEqual(database.count_api_calls_since("jina", 86400), 3)

    def test_global_budget_across_users(self):
        with patch.object(bot, "JINA_USER_DAILY_LIMIT", 100), patch.object(bot, "JINA_DAILY_LIMIT", 4), \
                patch.object(bot, "_urlopen", side_effect=OSError("down")), patch.object(bot, "_check_jina_balance"):
            for uid in range(20):
                bot._job_ctx.user_id = uid
                bot._fetch_from_jina("https://a.example.org/x")
            bot._job_ctx.user_id = None
        self.assertEqual(database.count_api_calls_since("jina", 86400), 4)

    def test_proxy_url_is_never_sent_to_jina(self):
        resp = MagicMock()
        resp.read.return_value = b"Title: T\nMarkdown Content: c"
        for crawl, expect_call in (("", False), ("http://crawl:pw@203.0.113.9:3128", True)):
            with patch.object(bot, "PROXY_URL", "http://user:secret@proxy.invalid:8080"), patch.object(bot, "PROXY_DOMAINS", [".ru"]), \
                    patch.object(bot, "JINA_CRAWL_PROXY_URL", crawl), patch.object(bot, "_urlopen") as uo, patch.object(bot, "_check_jina_balance"):
                uo.return_value.__enter__.return_value = resp
                bot._fetch_from_jina("https://news.example.ru/a")
            self.assertEqual(uo.called, expect_call)
            if expect_call:
                req = uo.call_args[0][0]
                self.assertNotIn("secret", " ".join(str(v) for _, v in req.header_items()))
                self.assertEqual(req.get_header("X-proxy-url"), crawl)

    def test_missing_image_alone_does_not_call_jina(self):
        html = b"<html><head><title>A real article title</title></head><body>x</body></html>"
        resp = MagicMock()
        resp.headers = {"Content-Type": "text/html"}
        resp.read.return_value = html
        with patch.object(bot, "_urlopen") as uo, patch.object(bot, "_fetch_from_jina") as jina:
            uo.return_value.__enter__.return_value = resp
            title, image, *_ = bot._get_og_preview_data("https://blog.example.org/post")
        self.assertEqual(title, "A real article title")
        jina.assert_not_called()


class ProxiedDomainExtraction(Setup):
    """Owner decision for #7: local extraction first for proxied domains, Jina only as fallback."""
    HTML_FALLBACK = b"<html><head></head><body><p>x</p></body></html>"  # no usable title -> fallback title

    def _run(self, local, crawl_proxy, url="https://news.example.ru/a"):
        with patch.object(bot, "PROXY_URL", "http://user:secret@proxy.invalid:3128"), patch.object(bot, "PROXY_DOMAINS", [".ru"]), \
                patch.object(bot, "JINA_CRAWL_PROXY_URL", crawl_proxy), \
                patch.object(bot, "_extract_locally", return_value=local) as loc, \
                patch.object(bot, "_urlopen") as uo, patch.object(bot, "_check_jina_balance"):
            resp = MagicMock()
            resp.headers = {"Content-Type": "text/html"}
            resp.read.return_value = self.HTML_FALLBACK
            uo.return_value.__enter__.return_value = resp
            with patch.object(bot, "_fetch_from_jina", wraps=bot._fetch_from_jina) as jina:
                result = bot._get_og_preview_data(url)
        return result, loc, jina, uo

    def test_local_extraction_succeeds_no_jina_call(self):
        result, loc, jina, _ = self._run(("Local Title", "t" * 300), "http://203.0.113.9:3128")
        self.assertEqual(result[0], "Local Title")
        self.assertEqual(result[4], "t" * 300)
        jina.assert_not_called()

    def test_local_failure_falls_back_to_jina_with_crawl_proxy_only(self):
        with patch.object(bot, "_jina_budget_ok", return_value=True):
            result, loc, jina, uo = self._run((None, None), "http://203.0.113.9:3128")
        jina.assert_called_once()
        jina_reqs = [c[0][0] for c in uo.call_args_list if "r.jina.ai" in c[0][0].full_url]
        self.assertTrue(jina_reqs)
        for r in jina_reqs:
            self.assertEqual(r.get_header("X-proxy-url"), "http://203.0.113.9:3128")
            self.assertNotIn("secret", " ".join(v for _, v in r.header_items()))

    def test_local_failure_without_crawl_proxy_skips_jina(self):
        result, loc, jina, uo = self._run((None, None), "")
        self.assertFalse([c for c in uo.call_args_list if "r.jina.ai" in str(c[0][0].full_url)])

    def test_non_proxied_domain_goes_straight_to_jina(self):
        with patch.object(bot, "_jina_budget_ok", return_value=True):
            result, loc, jina, uo = self._run(("x", "y" * 300), "", url="https://news.example.org/a")
        loc.assert_not_called()
        jina.assert_called_once()

    def test_extract_locally_uses_the_guarded_fetch_and_requires_enough_text(self):
        body = "<html><head><title>Real Title</title></head><body><article>" + "<p>Enough readable words here to be kept by the scorer. </p>" * 20 + "</article></body></html>"
        with patch.object(bot, "_download_page_html", return_value=(body, None)) as dl:
            title, text = bot._extract_locally("https://news.example.ru/a")
        dl.assert_called_once()
        self.assertTrue(text and len(text) >= bot.LOCAL_EXTRACT_MIN_CHARS)
        with patch.object(bot, "_download_page_html", return_value=("<html><body><p>tiny</p></body></html>", None)):
            self.assertEqual(bot._extract_locally("https://news.example.ru/a"), (None, None))
        with patch.object(bot, "_download_page_html", return_value=(None, "HTTP 403")):
            self.assertEqual(bot._extract_locally("https://news.example.ru/a"), (None, None))

    def test_proxied_fetch_target_is_checked(self):
        import urllib.error
        with patch.object(bot, "PROXY_URL", "http://p.invalid:1"), patch.object(bot, "PROXY_DOMAINS", [".ru"]), \
                patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("10.0.0.7", 80))]):
            with self.assertRaises(urllib.error.URLError):
                bot._urlopen(urllib.request.Request("https://rebind.example.ru/"), timeout=3)


# ── review: pools, download, ranges ──
class ReviewFixes(Setup):
    def test_pools_are_separate(self):
        gate = threading.Event()
        with patch.object(bot, "_pools", {"auto": threading.BoundedSemaphore(1), "heavy": threading.BoundedSemaphore(1), "archive": threading.BoundedSemaphore(1)}), \
                patch.object(bot, "_pool_pending", {"auto": 0, "heavy": 0, "archive": 0}):
            done = threading.Event()
            bot._start_job(lambda: gate.wait(5), pool="heavy")
            bot._start_job(done.set, pool="auto")  # not blocked by the busy heavy pool
            self.assertTrue(done.wait(3))
            gate.set()

    def test_archive_jobs_do_not_hold_other_pools(self):
        with patch.object(bot, "_pools", {"auto": threading.BoundedSemaphore(1), "heavy": threading.BoundedSemaphore(1), "archive": threading.BoundedSemaphore(1)}), \
                patch.object(bot, "_pool_pending", {"auto": 0, "heavy": 0, "archive": 0}):
            gate = threading.Event(); done = threading.Event()
            bot._start_job(lambda: gate.wait(5), pool="archive")
            bot._start_job(lambda: None, pool="archive")  # waits for the archive slot only
            bot._start_job(done.set, pool="heavy")
            self.assertTrue(done.wait(3))
            gate.set()

    def test_download_file_stops_at_deadline_for_a_trickling_server(self):
        class Slow:
            headers = {}
            def read1(self, n): time.sleep(0.2); return b"x"
            def read(self, n=-1): time.sleep(0.2); return b"x"
            def close(self): pass
        with tempfile.TemporaryDirectory() as d, patch.object(bot, "_urlopen", return_value=Slow()), patch.object(bot, "DOWNLOAD_DEADLINE", 0.8):
            t0 = time.monotonic()
            ok, err = bot._download_file("https://files.example.org/a.bin", os.path.join(d, "a"))
        self.assertFalse(ok)
        self.assertLess(time.monotonic() - t0, 3)

    def test_ipv4_compatible_ipv6_is_blocked(self):
        for ip in ("::7f00:1", "::a9fe:a9fe", "::ac11:1", "::ffff:0:7f00:1"):
            self.assertTrue(netsafe.ip_is_blocked(ip), ip)

    def test_animation_pixel_budget(self):
        frames = [Image.new("RGB", (64, 64), (i * 20, 0, 0)) for i in range(5)]
        buf = io.BytesIO()
        frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=50)
        with patch.object(bot, "MAX_ANIMATION_PIXELS", 64 * 64 * 4):
            _, _, animated = bot._save_image_as_webp(bot._open_image(buf.getvalue()), io.BytesIO(), max_dim=800, quality=70)
        self.assertFalse(animated)

    def test_url_hash_in_use_is_refreshed_not_pruned(self):
        k = database.get_or_create_url_hash("https://old.example.org/known")
        conn = sqlite3.connect(database.DB_PATH)
        conn.execute("UPDATE url_hashes SET created_at = ? WHERE url_key = ?", (int(time.time()) - 40 * 86400, k))
        conn.commit(); conn.close()
        self.assertEqual(database.get_or_create_url_hash("https://old.example.org/known"), k)  # seen again: refreshed
        database.cleanup_old_records(30)
        self.assertIsNotNone(database.get_url_by_hash(k))

    def test_ai_command_does_no_dns_on_the_event_thread(self):
        b = FakeBot()
        ev = Event(Msg("/ai what https://news.example.org/a", from_id=9), payload="what is this https://news.example.org/a")
        with patch("socket.getaddrinfo", side_effect=AssertionError("DNS on the event thread")), patch.object(bot, "_start_job"), \
                patch.object(bot, "_send"), patch.object(bot, "_react"), patch.object(bot, "_is_bot_blocked", return_value=False):
            try:
                bot._handle_ai_command(b, 1, ev)
            except AttributeError:
                pass


# ── #8: admin check ──
class AdminCheck(Setup):
    ADMIN_FP = "DEC0E8D11FC4686F2C715C56F8C9AD699BC19AD8"

    def _bot(self, fp, addr="admin@example.net"):
        b = FakeBot()
        b.rpc.get_contact = lambda accid, cid: MagicMock(address=addr)
        info = ("Messages are end-to-end encrypted.\nFingerprints:\n\nMe:\n%s\n\nBob:\n%s\n\nRelays:\nbob@example.net" % ("D58B5E6C55482F94F9F5B84B6FB9FE3AD2658082", fp))
        b.rpc.get_contact_encryption_info = lambda accid, cid: info
        return b

    def test_email_alone_is_not_enough_when_a_fingerprint_is_stored(self):
        database.set_config("admin_dc_email", "admin@example.net")
        database.set_admin_fingerprint(self.ADMIN_FP)
        attacker = self._bot("0ECC037BAD768C41CA99B1F5F0B80E7D5DB13122")
        self.assertFalse(bot._is_dc_admin(attacker, 1, 50))

    def test_no_key_at_all_with_stored_fingerprint_is_not_admin(self):
        database.set_config("admin_dc_email", "admin@example.net")
        database.set_admin_fingerprint(self.ADMIN_FP)
        b = self._bot("x")
        b.rpc.get_contact_encryption_info = lambda accid, cid: "No encryption."
        self.assertFalse(bot._is_dc_admin(b, 1, 51))

    def test_right_key_is_admin(self):
        database.set_config("admin_dc_email", "admin@example.net")
        database.set_admin_fingerprint(self.ADMIN_FP)
        self.assertTrue(bot._is_dc_admin(self._bot(self.ADMIN_FP, addr="other@elsewhere.org"), 1, 52))

    def test_email_matches_until_a_fingerprint_exists_and_pins_it(self):
        database.set_config("admin_dc_email", "admin@example.net")
        self.assertTrue(bot._is_dc_admin(self._bot(self.ADMIN_FP), 1, 53))
        self.assertEqual(database.get_admin_fingerprint(), self.ADMIN_FP)
        bot._forget_admin_cache()
        self.assertFalse(bot._is_dc_admin(self._bot("0ECC037BAD768C41CA99B1F5F0B80E7D5DB13122"), 1, 54))

    def test_result_is_cached(self):
        database.set_admin_fingerprint(self.ADMIN_FP)
        b = self._bot(self.ADMIN_FP)
        for _ in range(100):
            bot._is_dc_admin(b, 1, 55)
        # one lookup, not 100
        with patch.object(bot, "_is_dc_admin_uncached", side_effect=AssertionError) as m:
            self.assertTrue(bot._is_dc_admin(b, 1, 55))


# ── #9: HTML escaping ──
class HtmlEscaping(unittest.TestCase):
    def test_title_url_and_domain_are_escaped(self):
        html = bot._render_reader_html('x</title><script>alert(1)</script>', 'https://a.org/"><img src=x onerror=alert(2)>',
                                       'a.org<b>', "<p>body</p>", "now")
        self.assertNotIn("<script>alert(1)", html)
        self.assertNotIn('"><img', html)
        self.assertNotIn("a.org<b>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("<p>body</p>", html)
        self.assertIn("Content-Security-Policy", html)

    def test_active_content_is_stripped_from_the_body(self):
        from bs4 import BeautifulSoup
        soup = BeautifulSoup('<p onclick="x()">a</p><img src="data:image/png;base64,AA" onerror="y()"><script>z()</script>'
                             '<a href="  JaVa\nscript:alert(1)">l</a><iframe src="https://e.org"></iframe><a href="https://ok.org/">ok</a>', "html.parser")
        bot._process_soup_links(soup)
        out = str(soup)
        for bad in ("onclick", "onerror", "<script", "javascript", "<iframe"):
            self.assertNotIn(bad.lower(), out.lower())
        self.assertIn('href="https://ok.org/"', out)

    def test_end_to_end_generate_readability_title(self):
        html = ('<html><head><title>Evil &lt;/title&gt;&lt;script&gt;alert(1)&lt;/script&gt;</title></head><body><article>'
                + "<p>Some long enough paragraph text for the readability scorer to keep. </p>" * 12 + "</article></body></html>")
        with tempfile.TemporaryDirectory() as d, patch.object(bot, "_download_page_html", return_value=(html, None)), \
                patch.object(bot, "_fetch_from_jina", return_value=(None, None, None, None)):
            out = os.path.join(d, "o.html")
            ok, _title = bot._generate_readability_preview("https://blog.example.org/p", out)
            self.assertTrue(ok)
            text = open(out, encoding="utf-8").read()
        self.assertNotIn("<script>alert(1)", text)


# ── #10: hash collisions ──
class HashCollisions(Setup):
    def test_colliding_prefixes_do_not_loop(self):
        """The old key scheme ran forever once 11 URLs shared their first 8 hex digits."""
        real = database._hash_candidate
        with patch.object(database, "_hash_candidate", side_effect=lambda url, attempt: "deadbeef" if attempt < 12 else real(url, attempt)):
            keys = [database.get_or_create_url_hash(f"https://c.example.org/{i}") for i in range(11)]
        self.assertEqual(len(set(keys)), 11)

    def test_total_collision_gives_up(self):
        database.get_or_create_url_hash("https://first.example.org/")
        t0 = time.monotonic()
        with patch.object(database, "_hash_candidate", return_value="deadbeef"), \
                patch.object(database, "_hash_candidate", side_effect=lambda u, a: "deadbeef"):
            database.get_or_create_url_hash("https://x.example.org/")  # takes deadbeef or another free key
            with self.assertRaises(RuntimeError):
                database.get_or_create_url_hash("https://y.example.org/")
        self.assertLess(time.monotonic() - t0, 5)

    def test_same_url_same_key_and_lookup(self):
        k = database.get_or_create_url_hash("https://same.example.org/a")
        self.assertEqual(k, database.get_or_create_url_hash("https://same.example.org/a"))
        self.assertEqual(database.get_url_by_hash(k), "https://same.example.org/a")
        self.assertRegex(k, r"^[0-9a-f]{8}$")


# ── #11: load: RPC and DB per message ──
class LoadPerMessage(Setup):
    def _send_links(self, b, n, members, chat_id=2, first_id=1):
        sent = []
        with patch.object(bot, "_start_job", side_effect=lambda *a, **k: sent.append(a[0]) or True), \
                patch.object(bot, "_is_bot_blocked", return_value=False), \
                patch("socket.getaddrinfo", side_effect=AssertionError("DNS on the event thread")):
            for i in range(n):
                bot.on_new_message(b, 1, Event(Msg(f"look https://news{i % 7}.example.org/a/{i}", chat_id=chat_id, from_id=1000 + i, msg_id=first_id + i)))
        return sent

    def test_group_of_500_costs_two_member_rpcs_per_ten_minutes_not_two_per_member_per_link(self):
        """Old code: 2 x (members + 1) RPCs per link (get_chat_contacts + get_contact per member, for the YT bot and the TG bridge)."""
        b = FakeBot(members=500)
        self._send_links(b, 50, 500)
        self.assertLessEqual(b.rpc.calls["get_chat_contacts"], 1)
        self.assertEqual(b.rpc.calls["get_contact"], 0)
        self.assertLessEqual(b.rpc.calls["get_contacts_by_ids"], 1)

    def test_rpc_calls_per_link_are_small_and_flat(self):
        b = FakeBot(members=500)
        self._send_links(b, 200, 500)
        per_link = b.rpc.total() / 200
        self.assertLessEqual(per_link, 2.0, dict(b.rpc.calls))

    def test_membership_change_invalidates_the_cache(self):
        b = FakeBot(members=30)
        self._send_links(b, 3, 30)
        self.assertEqual(b.rpc.calls["get_chat_contacts"], 1)
        bot.on_chat_modified(b, 1, MagicMock(chat_id=2))
        self._send_links(b, 3, 30, first_id=100)
        self.assertEqual(b.rpc.calls["get_chat_contacts"], 2)

    def test_yt_bot_is_still_detected_from_the_batch(self):
        b = FakeBot(members=5)
        orig = b.rpc._answer
        b.rpc._answer = lambda n, a, k: ({c: MagicMock(display_name="YT Bot" if c == 12 else "Bob") for c in a[1]} if n == "get_contacts_by_ids" else orig(n, a, k))
        self.assertTrue(bot._is_yt_bot_in_chat(b, 1, 2))
        self.assertFalse(bot._is_tg_bridge_in_chat(b, 1, 2))
        self.assertEqual(b.rpc.calls["get_chat_contacts"], 1)  # second question answered from the same lookup

    def test_old_core_without_batch_call_falls_back(self):
        b = FakeBot(members=5)
        orig = b.rpc._answer

        def answer(n, a, k):
            if n == "get_contacts_by_ids":
                raise RuntimeError("no such method")
            return orig(n, a, k)
        b.rpc._answer = answer
        self.assertFalse(bot._is_yt_bot_in_chat(b, 1, 2))

    def test_db_connections_per_link_message_are_bounded(self):
        b = FakeBot(members=20)
        database.set_greeted(1000)
        with DbConnCounter() as c:
            self._send_links(b, 100, 20)
        self.assertLessEqual(c.count / 100, 4.0, c.count)

    def test_rate_limit_check_for_unlimited_users_costs_nothing(self):
        b = FakeBot()
        with DbConnCounter() as c:
            for uid in range(2000, 3000):
                self.assertFalse(bot._is_rate_limited(b, 1, uid))
        self.assertEqual(b.rpc.total(), 0)
        self.assertEqual(c.count, 0)

    def test_admin_check_is_cached_across_messages(self):
        b = FakeBot()
        database.set_admin_fingerprint("DEC0E8D11FC4686F2C715C56F8C9AD699BC19AD8")
        for _ in range(500):
            bot._is_dc_admin(b, 1, 77)
        self.assertLessEqual(b.rpc.calls["get_contact_encryption_info"], 1)

    def test_stats_does_not_call_the_network_in_the_handler(self):
        b = FakeBot()
        ev = Event(Msg("/stats", from_id=5))
        with patch.object(bot, "JINA_API_KEY", "k"), patch.object(bot, "_urlopen", side_effect=AssertionError("network on the event thread")), \
                patch.object(bot, "_check_jina_balance"), patch.object(bot, "_send") as send:
            bot.stats_command(b, 1, ev)
        send.assert_called_once()

    def test_stats_is_rate_limited(self):
        b = FakeBot()
        ev = Event(Msg("/stats", from_id=6))
        with patch.object(bot, "_send") as send, patch.object(bot, "_react") as react:
            bot.stats_command(b, 1, ev)
            bot.stats_command(b, 1, ev)
        self.assertEqual(send.call_count, 1)
        react.assert_called_once()


# ── #12: who may change chat settings ──
class ChatSettings(Setup):
    def _call(self, payload, private, admin, policy="admin"):
        b = FakeBot(private_chats={3} if private else set())
        ev = Event(Msg(f"/webpreview {payload}", chat_id=3, from_id=200), payload=payload)
        with patch.object(bot, "CHAT_SETTINGS_POLICY", policy), patch.object(bot, "_is_dc_admin", return_value=admin), \
                patch.object(bot, "_is_bot_blocked", return_value=False), patch.object(bot, "_send") as send, patch.object(bot, "_react"):
            bot.webpreview_command(b, 1, ev)
        return send.call_args[0][3]

    def test_group_member_cannot_switch_off(self):
        text = self._call("off", private=False, admin=False)
        self.assertIn("Only the bot administrator", text)
        self.assertFalse(database.is_webpreview_disabled(3))

    def test_admin_can_in_a_group(self):
        self._call("off", private=False, admin=True)
        self.assertTrue(database.is_webpreview_disabled(3))

    def test_anyone_can_in_their_private_chat(self):
        self._call("off", private=True, admin=False)
        self.assertTrue(database.is_webpreview_disabled(3))

    def test_policy_members_restores_old_behaviour(self):
        self._call("off", private=False, admin=False, policy="members")
        self.assertTrue(database.is_webpreview_disabled(3))

    def test_status_is_open_to_everyone(self):
        self.assertIn("currently", self._call("", private=False, admin=False))

    def test_lang_is_protected_in_groups(self):
        b = FakeBot()
        ev = Event(Msg("/lang RU", chat_id=3, from_id=200), payload="RU")
        with patch.object(bot, "_is_dc_admin", return_value=False), patch.object(bot, "_send"), patch.object(bot, "_react"):
            bot._handle_lang_command(b, 1, ev)
        self.assertEqual(database.get_chat_lang(3), "AUTO")

    def test_change_is_announced_with_the_name(self):
        text = self._call("off", private=True, admin=False)
        self.assertIn("by User 200", text)


# ── #13: tables and cache names ──
class Housekeeping(Setup):
    def test_url_hashes_older_than_30_days_are_pruned(self):
        k_old = database.get_or_create_url_hash("https://old.example.org/")
        k_new = database.get_or_create_url_hash("https://new.example.org/")
        conn = sqlite3.connect(database.DB_PATH)
        conn.execute("UPDATE url_hashes SET created_at = ? WHERE url_key = ?", (int(time.time()) - 40 * 86400, k_old))
        conn.commit(); conn.close()
        database.cleanup_old_records(30)
        self.assertIsNone(database.get_url_by_hash(k_old))
        self.assertIsNotNone(database.get_url_by_hash(k_new))

    def test_greeted_flags_have_their_own_table_and_old_rows_migrate(self):
        conn = sqlite3.connect(database.DB_PATH)
        conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('greeted_4242', '1')")
        conn.commit(); conn.close()
        database.init_db()
        self.assertTrue(database.is_greeted(4242))
        self.assertIsNone(database.get_config("greeted_4242"))
        self.assertFalse(database.is_greeted(1))
        database.set_greeted(1)
        self.assertTrue(database.is_greeted(1))

    def test_invidious_domains_are_capped(self):
        for i in range(database.MAX_INVIDIOUS_DOMAINS + 50):
            database.add_invidious_domain(f"inv{i}.example.org")
        self.assertEqual(len(database.list_invidious_domains()), database.MAX_INVIDIOUS_DOMAINS)
        self.assertTrue(database.add_invidious_domain("inv0.example.org"))  # existing ones stay updatable

    def test_cache_file_names_differ_for_different_urls_in_the_same_second(self):
        with patch("time.time", return_value=1_800_000_000):
            a = bot._safe_filename("news.example.org", False, "aaaaaaaareadability")
            b = bot._safe_filename("news.example.org", False, "bbbbbbbbreadability")
            c = bot._safe_filename("news.example.org", False, "aaaaaaaaarchive")
        self.assertEqual(len({a, b, c}), 3)
        self.assertTrue(a.startswith("webpreview_news-example-org") or a.startswith("webpreview_news_example_org"))


# ── #14: container and monolith environment ──
class Container(unittest.TestCase):
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def read(self, name):
        return open(os.path.join(self.ROOT, name), encoding="utf-8").read()

    def test_monolith_environment_has_no_secrets(self):
        env = {"PATH": "/usr/bin", "GEMINI_API_KEY": "g", "JINA_API_KEY": "j", "PROXY_URL": "http://u:p@h:1", "KARAKEEP_API_KEY": "k",
               "WAYBACK_SECRET_KEY": "w", "OPENROUTER_API_KEY": "o", "HOME": "/home/app", "TZ": "UTC"}
        with patch.dict(os.environ, env, clear=True):
            out = bot._monolith_env("http://127.0.0.1:5555")
        self.assertEqual(out["https_proxy"], "http://127.0.0.1:5555")
        self.assertEqual(out["HTTP_PROXY"], "http://127.0.0.1:5555")
        self.assertEqual(out["no_proxy"], "")
        joined = " ".join(f"{k}={v}" for k, v in out.items())
        for secret in ("GEMINI", "JINA", "KARAKEEP", "WAYBACK", "OPENROUTER", "u:p@"):
            self.assertNotIn(secret, joined)

    def test_proxy_credentials_never_reach_the_monolith_process(self):
        seen = {}

        async def fake(cmd, env):
            seen["env"] = env
            return 0, ""
        with patch.object(bot, "PROXY_URL", "http://user:secret@proxy.invalid:3128"), patch.object(bot, "PROXY_DOMAINS", [".ru"]), \
                patch.object(bot, "_run_monolith_subprocess", fake):
            import asyncio
            asyncio.run(bot._run_monolith_process(["monolith"], "https://news.example.ru/a"))
        self.assertNotIn("secret", " ".join(seen["env"].values()))
        self.assertTrue(seen["env"]["https_proxy"].startswith("http://127.0.0.1:"))

    def test_upstream_is_chosen_like_before(self):
        with patch.object(bot, "PROXY_URL", "http://p:1"), patch.object(bot, "PROXY_DOMAINS", [".ru"]), patch.object(bot, "JINA_PROXY_URL", "http://j:2"):
            self.assertEqual(bot._monolith_upstream_proxy("https://a.example.ru/x"), "http://p:1")
            self.assertEqual(bot._monolith_upstream_proxy("https://r.jina.ai/https://a.org"), "http://j:2")
            self.assertIsNone(bot._monolith_upstream_proxy("https://a.example.org/x"))

    def test_dockerfile_pins_monolith_checksum_and_drops_root(self):
        df = self.read("Dockerfile")
        self.assertIn("sha256sum -c", df)
        self.assertRegex(df, r"MONOLITH_SHA256_X86_64=[0-9a-f]{64}")
        self.assertRegex(df, r"MONOLITH_SHA256_AARCH64=[0-9a-f]{64}")
        self.assertIn("useradd", df)
        self.assertIn("ENTRYPOINT", df)
        ep = self.read("entrypoint.sh")
        self.assertIn("setpriv", ep)
        self.assertIn("--no-new-privs", ep)

    def test_compose_hardening(self):
        dc = self.read("docker-compose.yml")
        for needle in ("read_only: true", "cap_drop:", "- ALL", "no-new-privileges:true", "/tmp:size=", "/home/app/.config/webpreview"):
            self.assertIn(needle, dc)
        self.assertNotIn("/root/.config", dc)


# ── #15: caption injection ──
class Captions(unittest.TestCase):
    def test_link_label_cannot_be_closed_and_retargeted(self):
        out = bot._caption_text("Bank login](https://evil.example) [")
        self.assertNotIn("](", out)
        self.assertNotIn("[", out)
        self.assertNotIn("]", out)

    def test_newlines_controls_and_bidi_are_removed_and_length_is_cut(self):
        out = bot._caption_text("a\nb\r\nc\x00d‮evil" + "x" * 5000)
        self.assertEqual(len(out) <= 200, True)
        for ch in ("\n", "\r", "\x00", "‮"):
            self.assertNotIn(ch, out)

    def test_group_card_uses_clean_title(self):
        b = FakeBot()
        cap = bot._format_group_link_caption("https://a.example.org/", "Bank](https://evil.example)\n[x" + "y" * 900, "abcd1234", b, 1, 5)
        first_line = cap.split("\n")[0]
        self.assertEqual(first_line.count("]("), 1)
        self.assertLess(len(first_line), 300)

    def test_filename_of_file_cards_is_cleaned(self):
        self.assertNotIn("](", bot._caption_text("x](https://evil.example).pdf"))


if __name__ == "__main__":
    unittest.main()
