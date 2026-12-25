"""X/Twitter posts through the FxEmbed API. tests/fixtures/fxembed_*.json are real answers of
api.fxtwitter.com for public posts (author profiles cut to the fields used)."""
import hashlib
import http.client
import http.server
import io
import json
import os
import re
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

import netsafe
from tests.test_audit_fixes import Setup, DbConnCounter

import bot
import database
import xposts
from PIL import Image
from tests.fakes import FakeBot

_FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
_REAL_GETADDRINFO = socket.getaddrinfo
PHOTOS_URL = "https://x.com/SpaceX/status/1848831595014459513"


def fixture(name):
    with open(os.path.join(_FIXTURES, f"fxembed_{name}.json"), encoding="utf-8") as f:
        return json.load(f)


def card(name):
    title, picture, cached = xposts.post_card(fixture(name))
    body, pictures = xposts.split_cached(cached)
    return title, picture, body, pictures


def _png():
    out = io.BytesIO()
    Image.new("RGB", (32, 32), "red").save(out, "PNG")
    return out.getvalue()


class PostLinks(unittest.TestCase):
    def test_post_links(self):
        for url in ("https://x.com/SpaceX/status/1848831595014459513",
                    "http://www.x.com/SpaceX/status/1848831595014459513?s=20&t=abc",
                    "https://twitter.com/SpaceX/status/1848831595014459513/photo/1",
                    "https://www.twitter.com/SpaceX/statuses/1848831595014459513",
                    "https://mobile.twitter.com/SpaceX/status/1848831595014459513/",
                    "https://MOBILE.X.com/i/status/1848831595014459513",
                    "https://x.com/i/web/status/1848831595014459513",
                    "https://fxtwitter.com/SpaceX/status/1848831595014459513/en",
                    "https://fixupx.com/SpaceX/status/1848831595014459513"):
            self.assertEqual(xposts.post_id(url), "1848831595014459513", url)

    def test_other_links(self):
        for url in ("https://x.com/SpaceX", "https://x.com/", "https://x.com/search?q=1",
                    "https://x.com/SpaceX/status/abc", "https://x.com/SpaceX/status/12abc",
                    "https://x.com/SpaceX/status/1234567890123456789012345",
                    "https://evilx.com/a/status/20", "https://x.com.evil.example/a/status/20",
                    "https://user:pw@x.com/a/status/20", "ftp://x.com/a/status/20",
                    "https://bsky.app/profile/a/post/20", "https://vxtwitter.com/a/status/20",
                    "https://example.org/?u=https://x.com/a/status/20", "", None):
            self.assertIsNone(xposts.post_id(url), url)


class Cards(unittest.TestCase):
    def test_photos(self):
        title, picture, body, pictures = card("photos")
        self.assertTrue(title.startswith("SpaceX (@SpaceX) on X: Flight 6 Super Heavy"), title)
        self.assertEqual(body.split("\n")[0], "SpaceX (@SpaceX)")
        self.assertIn("Flight 6 Super Heavy booster", body)
        self.assertIn("🖼 3 photos", body)
        self.assertTrue(picture.startswith("https://mosaic.fxtwitter.com/jpeg/"), picture)
        self.assertEqual(len(pictures), 3)
        self.assertTrue(all(p.startswith("https://pbs.twimg.com/media/") and p.endswith("?name=medium")
                            for p in pictures))

    def test_one_photo_is_the_card_picture(self):
        data = fixture("photos")
        media = data["status"]["media"]
        media["all"] = media["all"][:1]
        picture = xposts.post_card(data)[1]
        self.assertIn("GahebgHbEAEevTU.jpg?name=medium", picture)

    def test_poll(self):
        _, picture, body, pictures = card("poll")
        self.assertIn("Should I step down", body)
        self.assertIn("📊 Poll · 17,502,391 votes · Final results\n• Yes: 57.5%\n• No: 42.5%", body)
        self.assertIsNone(picture)
        self.assertEqual(pictures, [])

    def test_video_shows_the_thumbnail(self):
        _, picture, body, pictures = card("video")
        self.assertIn("🎬 Video 0:59", body)
        self.assertIn("amplify_video_thumb", picture)
        self.assertEqual(pictures, [picture])
        self.assertNotIn("video.twimg.com", body)

    def test_gif(self):
        data = fixture("video")
        data["status"]["media"]["all"][0].update(type="gif", duration=0)
        self.assertIn("🎞 GIF", xposts.post_card(data)[2])

    def test_quoted_post(self):
        _, picture, body, pictures = card("quote")
        self.assertIn("💬 Quoting 🛸 (@itzt3z):\nthe funniest tik toks be the ones they dont let you save", body)
        self.assertIn("🎬 Video 0:16", body)
        self.assertIn("ext_tw_video_thumb", picture)

    def test_quoted_post_with_media_and_a_deleted_one(self):
        data = fixture("poll")
        data["status"]["quote"] = fixture("photos")["status"]
        _, picture, cached = xposts.post_card(data)
        self.assertIn("GahebgHbEAEevTU", picture)  # the post has no picture of its own
        self.assertEqual(len(xposts.split_cached(cached)[1]), 3)
        data["status"]["quote"] = {"type": "tombstone", "message": "gone"}
        self.assertIn("💬 The quoted post is unavailable", xposts.post_card(data)[2])

    def test_article_and_sensitive_flag(self):
        data = fixture("poll")
        data["status"].update(text="", poll=None, possibly_sensitive=True,
                              article={"title": "A long read", "preview_text": "It begins.",
                                       "cover_media": {"media_info": {"original_img_url": "https://pbs.twimg.com/a.jpg"}}})
        _, picture, cached = xposts.post_card(data)
        body = xposts.split_cached(cached)[0]
        self.assertIn("📰 A long read\n\nIt begins.", body)
        self.assertIn("⚠️ Marked as sensitive on X", body)
        self.assertEqual(picture, "https://pbs.twimg.com/a.jpg")

    def test_no_post(self):
        self.assertIsNone(xposts.post_card(fixture("gone")))
        for data in (None, [], "x", {}, {"code": 200}, {"code": 200, "status": []},
                     {"code": 401, "status": fixture("poll")["status"]},
                     {"code": 200, "status": {"type": "status", "author": "me"}}):
            self.assertIsNone(xposts.post_card(data), data)

    def test_wrong_types_do_not_raise(self):
        junk = [None, 1, "s", [], [1, "a"], {}, {"a": []}, float("nan"), 10 ** 400, True]
        for name in ("photos", "video", "quote", "poll"):
            for key in fixture(name)["status"]:
                for value in junk:
                    data = fixture(name)
                    data["status"][key] = value
                    xposts.post_card(data)
        for value in junk:
            data = fixture("photos")
            data["status"]["media"] = {"all": [value, {"type": "photo", "url": value},
                                               {"type": "video", "duration": value, "thumbnail_url": value}],
                                       "mosaic": value}
            data["status"]["poll"] = {"choices": [value, {"label": value, "percentage": value}], "total_votes": value}
            data["status"]["article"] = {"title": value, "cover_media": value}
            data["status"]["quote"] = {"type": "status", "author": value, "text": value, "media": value}
            xposts.post_card(data)

    def test_hostile_text(self):
        data = fixture("poll")
        status = data["status"]
        status["author"] = {"screen_name": "a](http://evil", "name": "📝 [Bank](http://evil.example)\n\u202eadmin"}
        status["text"] = "[click](http://evil.example)\x1e\x00\ud800\u2066 /initadmin x\n/rmtransport\n\n\n\n" + "A" * 100000
        status["poll"]["choices"] = [{"label": "[y]\nz", "percentage": float("inf")}] * 50
        title, _, cached = xposts.post_card(data)
        body, pictures = xposts.split_cached(cached)
        cached.encode("utf-8")  # no lone surrogates
        self.assertEqual(body.split("\n")[0], "(Bank)(http://evil.example) admin")
        self.assertFalse(title.startswith("📝"))
        for bad in ("[", "]", "\x1e", "\x00", "\u202e", "\u2066", "\n\n\n"):
            self.assertNotIn(bad, body)
        self.assertNotRegex(body, r"(?<!\S)/[A-Za-z]")
        self.assertEqual(body.count("• (y) z"), 4)
        self.assertLess(len(body), xposts.MAX_TEXT + 600)
        self.assertLess(len(title), 250)
        self.assertEqual(pictures, [])

    def test_hostile_picture_addresses(self):
        data = fixture("photos")
        urls = ["file:///etc/passwd", "javascript:alert(1)", "data:image/png;base64,AA", "https://u:p@pbs.twimg.com/a.jpg",
                "https://pbs.twimg.com/a b.jpg", "https://pbs.twimg.com/a\n.jpg", 'https://pbs.twimg.com/"><script>',
                "https://pbs.twimg.com/" + "a" * 3000]
        data["status"]["media"] = {"all": [{"type": "photo", "url": u} for u in urls[:4]],
                                   "mosaic": {"formats": {"jpeg": urls[4]}}}
        data["status"]["quote"] = {"type": "status", "author": {},
                                   "media": {"all": [{"type": "photo", "url": u} for u in urls[4:]]}}
        _, picture, cached = xposts.post_card(data)
        self.assertIsNone(picture)
        self.assertEqual(xposts.split_cached(cached)[1], [])

    def test_every_text_is_cut_to_its_limit(self):
        data = fixture("poll")
        status = data["status"]
        status["author"] = {"name": "n" * 500, "screen_name": "h"}
        status["text"] = "t" * 9000
        status["poll"] = {"choices": [{"label": "c" * 500}] * 9, "time_left_en": "l" * 500}
        status["article"] = {"title": "a" * 500, "preview_text": "p" * 2000}
        status["quote"] = {"type": "status", "author": {}, "text": "q" * 9000}
        title, _, cached = xposts.post_card(data)
        body = xposts.split_cached(cached)[0]
        for letter, limit in (("n", 80), ("t", 4000), ("c", 80), ("l", 40), ("a", 200), ("p", 500), ("q", 1000)):
            longest = max(len(run) for run in re.findall(f"{letter}+…", body))
            self.assertEqual(longest, limit, letter)  # limit - 1 letters and the ellipsis
        self.assertEqual(body.count("• "), 4)
        self.assertLessEqual(len(title), 80 + len(" (@h) on X: ") + 120)
        # only the start of an oversized value is looked at
        self.assertEqual(xposts._text(" " * 8000 + "x", 4000), "")

    def test_picture_limits(self):
        def photos(prefix, count):
            return {"all": [{"type": "photo", "url": f"https://pbs.twimg.com/{prefix}{i}.jpg"} for i in range(count)]}

        data = fixture("poll")
        data["status"]["media"] = photos("own", 10)
        self.assertEqual(len(xposts.split_cached(xposts.post_card(data)[2])[1]), 4)
        data["status"]["quote"] = {"type": "status", "author": {}, "media": photos("quoted", 10)}
        data["status"]["article"] = {"cover_media": {"media_info": {"original_img_url": "https://pbs.twimg.com/c.jpg"}}}
        pictures = xposts.split_cached(xposts.post_card(data)[2])[1]  # 4 + cover + 4
        self.assertEqual(len(pictures), 8)
        self.assertEqual(pictures[-1], "https://pbs.twimg.com/quoted2.jpg")
        longest = "https://pbs.twimg.com/" + "a" * (2000 - len("https://pbs.twimg.com/"))
        self.assertEqual(xposts._picture_url(longest), longest)
        self.assertIsNone(xposts._picture_url(longest + "a"))

    def test_photos_come_before_video_thumbnails(self):
        data = fixture("video")
        data["status"]["media"]["all"] += fixture("photos")["status"]["media"]["all"][:2]
        self.assertIn("GahebgHbEAEevTU", xposts.split_cached(xposts.post_card(data)[2])[1][0])

    def test_reader_html_escapes(self):
        out = xposts.reader_html("A <script>alert(1)</script>\n\n![x](https://evil.example/t.png)",
                                 ["https://pbs.twimg.com/a.jpg?a=1&b=2"])
        self.assertNotIn("<script", out)
        self.assertEqual(out.count("<img"), 1)
        self.assertIn('src="https://pbs.twimg.com/a.jpg?a=1&amp;b=2"', out)

    def test_other_cached_text_is_not_a_post(self):
        for text in (None, "", "# Title\n\nJina markdown", "\x1eno second mark"):
            self.assertIsNone(xposts.split_cached(text))


class Response(io.BytesIO):
    def __init__(self, data, content_type):
        super().__init__(data)
        self.headers = {"Content-Type": content_type}
        self.status = 200


class Flow(Setup):
    """The bot's own paths with the network replaced at _urlopen."""

    def setUp(self):
        super().setUp()
        self.requests = []
        self.answer = json.dumps(fixture("photos")).encode()
        self.page = b"<html><head><title>X</title></head></html>"
        self.broken = ()

        def urlopen(req, timeout=None):
            url = req if isinstance(req, str) else req.full_url
            self.requests.append(url)
            if url.startswith("https://api.fxtwitter.com/"):
                if isinstance(self.answer, Exception):
                    raise self.answer
                return Response(self.answer, "application/json")
            if url.startswith(self.broken):
                raise urllib.error.HTTPError(url, 404, "no", {}, None)
            if url.startswith(("https://pbs.twimg.com/", "https://mosaic.fxtwitter.com/")):
                return Response(_png(), "image/png")
            return Response(self.page, "text/html; charset=utf-8")

        def public(host, port, *a, **k):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

        for p in (patch.object(bot, "_urlopen", side_effect=urlopen),
                  patch.object(bot, "FXEMBED_API_URL", bot.FXEMBED_PUBLIC_API),
                  patch.object(bot, "_ai_available", return_value=False),
                  patch.object(bot, "_fetch_from_jina", side_effect=AssertionError("Jina called")),
                  patch("socket.getaddrinfo", side_effect=public)):
            p.start()
            self.addCleanup(p.stop)
        self.bot = FakeBot()

    def sent(self):
        return self.bot.rpc.sent[-1][2]

    def api_calls(self):
        return [u for u in self.requests if "api.fxtwitter.com" in u]

    def test_group_preview_one_api_call_and_the_original_link(self):
        url = "https://fixupx.com/SpaceX/status/1848831595014459513?s=20"
        bot._do_group_link_preview(self.bot, 1, 5, 100, url)
        self.assertEqual(self.requests[0], "https://api.fxtwitter.com/2/status/1848831595014459513")
        self.assertEqual(len(self.requests), 2)  # the post and one picture; nothing is asked of x.com
        text = self.sent().text
        self.assertTrue(text.startswith(f"🌐 [SpaceX (@SpaceX)]({url})\n\nFlight 6"), text)
        self.assertIn("/preview_", text)
        self.assertNotIn("\x1e", text)
        self.assertNotIn("pbs.twimg.com", text)
        self.assertTrue(self.sent().file.endswith(".webp"))

        self.requests.clear()
        bot._do_group_link_preview(self.bot, 1, 6, 100, url)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.sent().text, text)

    def test_reader_page_comes_from_the_cached_post(self):
        bot._do_group_link_preview(self.bot, 1, 5, 100, PHOTOS_URL)
        self.requests.clear()
        bot._do_preview(self.bot, 1, 5, 9, 100, PHOTOS_URL, "readability")
        self.assertEqual(self.api_calls(), [])
        self.assertTrue(all(u.startswith("https://pbs.twimg.com/") for u in self.requests), self.requests)
        with open(self.sent().file, encoding="utf-8") as f:
            page = f.read()
        self.assertIn("Flight 6 Super Heavy", page)
        self.assertEqual(page.count("data:image/webp"), 3)
        self.assertIn(f'href="{PHOTOS_URL}"', page)

    def test_preview_command_without_a_cache_asks_once(self):
        bot._do_preview(self.bot, 1, 5, 9, 100, PHOTOS_URL, "readability")
        self.assertEqual(len(self.api_calls()), 1)
        self.assertNotIn(PHOTOS_URL, self.requests)
        self.assertIn("SpaceX (@SpaceX) on X", self.sent().text)

    def test_long_post_fits_one_message(self):
        data = fixture("photos")
        data["status"]["text"] = "word word.\n" * 1000
        self.answer = json.dumps(data).encode()
        bot._do_group_link_preview(self.bot, 1, 5, 100, PHOTOS_URL)
        text = self.sent().text
        self.assertLessEqual(len(text), bot.DC_SAFE_CHARS)
        self.assertLessEqual(text.count("\n") + 1, bot.DC_SAFE_LINES)
        self.assertIn(PHOTOS_URL, text)
        self.assertIn("/preview_", text)

    def test_no_post_means_the_old_behaviour(self):
        for answer in (urllib.error.HTTPError("u", 404, "Not Found", {}, None), urllib.error.URLError("down"),
                       json.dumps(fixture("gone")).encode(), b"<html>not json", b"[" * 200000,
                       b" " * (bot.MAX_FXEMBED_BYTES + 1)):
            self.answer = answer
            self.requests.clear()
            title, image, _, _, cached = bot._get_og_preview_data(PHOTOS_URL)
            self.assertEqual((title, image, cached), ("X", None, None))
            self.assertEqual(self.requests[1:], [PHOTOS_URL])

    def test_a_valid_post_over_the_size_cap_is_refused(self):
        data = fixture("photos")
        data["pad"] = ""
        room = bot.MAX_FXEMBED_BYTES - len(json.dumps(data).encode())
        self.assertEqual(bot.MAX_FXEMBED_BYTES, 1024 * 1024)
        data["pad"] = "x" * room
        self.answer = json.dumps(data).encode()
        self.assertIsNotNone(bot._fetch_x_post(PHOTOS_URL))
        data["pad"] += "x"
        self.answer = json.dumps(data).encode()
        self.assertIsNone(bot._fetch_x_post(PHOTOS_URL))
        self.assertFalse(bot._x_api_unavailable())

    def test_an_answer_that_arrives_after_the_deadline_is_not_used(self):
        answer = self.answer

        class Slow(Response):
            def read(self, *a):
                time.sleep(0.3)
                return super().read(*a)

        with patch.object(bot, "FXEMBED_TIMEOUT", 0.2), \
                patch.object(bot, "_urlopen", return_value=Slow(answer, "application/json")):
            self.assertIsNone(bot._fetch_x_post(PHOTOS_URL))
        self.assertTrue(bot._x_api_unavailable())

    def _passing_failures(self):
        def http_error(code):
            return urllib.error.HTTPError("u", code, "no", {}, None)
        return [urllib.error.URLError("down"), TimeoutError(), ConnectionResetError(), http.client.IncompleteRead(b""),
                netsafe.DeadlineExceeded("slow"), http_error(429), http_error(500), http_error(503),
                b'{"code": 429}', b'{"code": 500, "status": null}']

    def test_a_passing_failure_is_not_cached(self):
        good = self.answer
        for number, answer in enumerate(self._passing_failures()):
            url = f"https://x.com/a/status/{number}00"
            self.answer = answer
            self.requests.clear()
            bot._do_group_link_preview(self.bot, 1, 5, 100, url)
            self.assertIn("[X]", self.sent().text, answer)  # the card without the post is still sent
            self.assertIsNone(database.get_cached_og(database.get_or_create_url_hash(url)), answer)
            self.answer = good
            bot._do_group_link_preview(self.bot, 1, 5, 100, url)
            self.assertIn("Flight 6", self.sent().text, answer)
            self.assertEqual(len(self.api_calls()), 2, answer)

    def test_a_lasting_failure_is_cached(self):
        def http_error(code):
            return urllib.error.HTTPError("u", code, "no", {}, None)
        for number, answer in enumerate([http_error(404), http_error(401), http_error(302), b"<html>",
                                         json.dumps(fixture("gone")).encode(), b" " * (bot.MAX_FXEMBED_BYTES + 1)]):
            url = f"https://x.com/a/status/{number}00"
            self.answer = answer
            self.requests.clear()
            bot._do_group_link_preview(self.bot, 1, 5, 100, url)
            bot._do_group_link_preview(self.bot, 1, 5, 100, url)
            self.assertEqual(len(self.api_calls()), 1, answer)

    def test_reader_page_and_summary_without_the_post_are_not_cached(self):
        self.page = ("<html><head><title>Some page</title></head><body><article>"
                     + "<p>A paragraph of ordinary page text, long enough to be extracted.</p>" * 10
                     + "</article></body></html>").encode()
        url = "https://x.com/a/status/4040"
        key = f"{hashlib.md5(url.encode()).hexdigest()}_readability"
        keys = []

        def summarize(*a, url_key=None, **k):
            keys.append(url_key)

        with patch.object(bot, "_ai_available", return_value=True), \
                patch.object(bot, "_summarize_text_with_gemini", side_effect=summarize):
            self.answer = urllib.error.URLError("down")
            bot._do_preview(self.bot, 1, 5, 9, 100, url, "readability")
            self.assertTrue(self.sent().file)
            self.assertIsNone(database.get_cached_preview(key))
            self.assertIsNone(database.get_cached_og(database.get_or_create_url_hash(url)))
            bot._do_tldr(self.bot, 1, 5, 9, 100, url)
            self.assertEqual(keys, [None, None])
            self.answer = urllib.error.HTTPError("u", 404, "no", {}, None)
            bot._do_preview(self.bot, 1, 5, 9, 100, url, "readability")
            self.assertIsNotNone(database.get_cached_preview(key))
            self.assertIsNotNone(keys[-1])

    def test_the_first_photo_stands_in_for_a_collage_that_fails(self):
        self.broken = ("https://mosaic.fxtwitter.com/",)
        bot._do_group_link_preview(self.bot, 1, 5, 100, PHOTOS_URL)
        self.assertTrue(self.sent().file.endswith(".webp"))
        self.assertIn("mosaic.fxtwitter.com", self.requests[1])
        self.assertIn("GahebgHbEAEevTU", self.requests[-1])

        self.requests.clear()
        url = "https://x.com/a/status/500"
        bot._do_preview(self.bot, 1, 5, 9, 100, url, "webxdc")
        self.assertTrue(database.get_cached_og(database.get_or_create_url_hash(url))["image_path"])

        self.broken = ("https://mosaic.fxtwitter.com/", "https://pbs.twimg.com/")
        bot._do_group_link_preview(self.bot, 1, 5, 100, "https://x.com/a/status/600")
        self.assertIsNone(self.sent().file)
        self.assertIn("Flight 6", self.sent().text)

    def test_disabled(self):
        with patch.object(bot, "FXEMBED_API_URL", ""):
            bot._do_group_link_preview(self.bot, 1, 5, 100, PHOTOS_URL)
        self.assertEqual(self.api_calls(), [])
        self.assertTrue(self.requests)
        self.assertTrue(all(u == PHOTOS_URL for u in self.requests), self.requests)
        self.assertTrue(self.sent().text.startswith(f"🌐 [X]({PHOTOS_URL})"))

    def test_other_links_are_not_sent_to_the_api(self):
        for url in ("https://x.com/SpaceX", "https://news.example.org/x.com/a/status/20"):
            bot._get_og_preview_data(url)
        self.assertEqual(self.api_calls(), [])

    def test_picture_on_a_private_address_is_not_fetched(self):
        data = fixture("photos")
        data["status"]["media"] = {"all": [{"type": "photo", "url": "http://127.0.0.1/a.jpg"}]}
        self.answer = json.dumps(data).encode()
        bot._do_group_link_preview(self.bot, 1, 5, 100, PHOTOS_URL)
        self.assertEqual(len(self.requests), 1)
        self.assertIsNone(self.sent().file)

    def test_database_connections_do_not_grow_with_the_post(self):
        counts = []
        bot._do_group_link_preview(self.bot, 1, 4, 100, "https://x.com/a/status/11")  # per-process caches
        for chars, chat in ((10, 5), (4000, 6)):
            data = fixture("photos")
            data["status"]["text"] = "a " * (chars // 2)
            self.answer = json.dumps(data).encode()
            with DbConnCounter() as db:
                bot._do_group_link_preview(self.bot, 1, chat, 100, f"https://x.com/a/status/{chars}0")
            counts.append(db.count)
        self.assertEqual(counts[0], counts[1])


class Setting(unittest.TestCase):
    def test_values(self):
        for raw in ("", "  ", "off", "OFF", "false", "False", "0", "no", "none", "None", "disabled", " Disabled "):
            self.assertEqual(bot._parse_fxembed_url(raw), "", raw)
        for raw, url in ((None, "https://api.fxtwitter.com"),
                         ("https://api.fxtwitter.com/", "https://api.fxtwitter.com"),
                         ("fx.example.org", "https://fx.example.org"),
                         ("fxembed:8787", "http://fxembed:8787"),
                         ("https://user:pw@fx.example.org", "")):
            self.assertEqual(bot._parse_fxembed_url(raw), url, raw)

    def test_public_api_gets_no_private_address_allowance(self):
        with patch.object(bot, "FXEMBED_API_URL", bot.FXEMBED_PUBLIC_API), bot._fxembed_access():
            self.assertFalse(netsafe.is_exempt("api.fxtwitter.com", 443))


class LocalServer(Setup):
    """A server on 127.0.0.1 under the name fx.internal, over real sockets."""

    def serve(self, handle):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                try:
                    handle(self)
                except OSError:  # the bot hung up
                    pass

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_port
        self.base = f"http://fx.internal:{self.port}"

        def getaddrinfo(host, port, *a, **k):
            if host.endswith(".internal"):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
            return _REAL_GETADDRINFO(host, port, *a, **k)

        for p in (patch.object(bot, "FXEMBED_API_URL", self.base),
                  patch.object(bot, "PROXY_URL", "http://proxy.invalid:3128"),
                  patch.object(bot, "PROXY_DOMAINS", [".internal"]),
                  patch("socket.getaddrinfo", side_effect=getaddrinfo)):
            p.start()
            self.addCleanup(p.stop)


def answer(handler, status=200, body=b"", headers=()):
    handler.send_response(status)
    for name, value in headers:
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class OwnInstance(LocalServer):
    """A self-hosted FxEmbed on a private address."""

    def setUp(self):
        super().setUp()
        requested = self.requested = []
        self.redirect = None

        def handle(handler):
            requested.append(handler.path)
            if self.redirect and handler.path.startswith("/2/"):
                answer(handler, 302, headers=[("Location", self.redirect)])
            else:
                answer(handler, body=json.dumps(fixture("poll")).encode())

        self.serve(handle)

    def test_the_operator_s_instance_is_reached_directly(self):
        post = bot._fetch_x_post(PHOTOS_URL)
        self.assertIn("Should I step down", post[2])
        self.assertEqual(self.requested, ["/2/status/1848831595014459513"])

    def test_users_links_to_it_are_refused(self):
        bot._fetch_x_post(PHOTOS_URL)
        self.requested.clear()
        self.assertTrue(bot._is_internal_or_invalid_url(f"{self.base}/2/status/20"))
        with self.assertRaises(OSError):
            bot._urlopen(f"{self.base}/2/status/20", timeout=3)
        self.assertEqual(self.requested, [])

    def test_the_api_request_follows_no_redirect(self):
        self.redirect = f"{self.base}/moved"
        self.assertIsNone(bot._fetch_x_post(PHOTOS_URL))
        self.assertEqual(self.requested, ["/2/status/1848831595014459513"])
        self.assertFalse(bot._x_api_unavailable())

    def test_a_retried_request_follows_none_either(self):
        request = urllib.request.Request("https://api.fxtwitter.com/2/status/20")
        request.no_redirect = True
        self.assertTrue(bot._copy_req(request).no_redirect)


class SlowServer(LocalServer):
    """FXEMBED_TIMEOUT holds however slowly the answer comes."""

    def setUp(self):
        super().setUp()
        self.part = "body"

        def handle(handler):
            head = {"headers": b"HTTP/1.1 200 OK\r\nX-Slow: ",
                    "body": b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n",
                    "chunk size": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"}[self.part]
            handler.wfile.write(head)
            end = time.monotonic() + 8
            while time.monotonic() < end:
                handler.wfile.write(b"0")
                handler.wfile.flush()
                time.sleep(0.1)

        self.serve(handle)

    def _elapsed(self, timeout):
        start = time.monotonic()
        with patch.object(bot, "FXEMBED_TIMEOUT", timeout):
            self.assertIsNone(bot._fetch_x_post(PHOTOS_URL))
        self.assertTrue(bot._x_api_unavailable(), self.part)
        return time.monotonic() - start

    def test_slow_headers_body_and_chunk_size(self):
        for self.part in ("headers", "body", "chunk size"):
            self.assertLess(self._elapsed(1.0), 3.0, self.part)

    def test_one_deadline_for_a_second_attempt(self):
        """A request that is tried again (a proxy that failed) gets what is left, not a new timeout."""
        real = bot._urlopen

        def late(req, timeout=None):
            time.sleep(1.5)
            return real(req, timeout=timeout)

        with patch.object(bot, "_urlopen", side_effect=late):
            self.assertLess(self._elapsed(2.0), 3.0)


class RedirectResponses(LocalServer):
    def test_a_redirect_is_followed_without_reading_its_body(self):
        total = 64 * 1024 * 1024
        sent = []
        done = threading.Event()

        def handle(handler):
            if handler.path != "/start":
                return answer(handler, body=b"arrived")
            handler.send_response(302)
            handler.send_header("Location", "/end")
            handler.send_header("Content-Length", str(total))
            handler.end_headers()
            count = 0
            try:
                while count < total:
                    handler.wfile.write(b"x" * 65536)
                    count += 65536
            finally:
                sent.append(count)
                done.set()

        self.serve(handle)
        with netsafe.private_origin("fx.internal", self.port):
            with bot._urlopen(f"{self.base}/start", timeout=10) as response:
                self.assertEqual(response.read(100), b"arrived")
        self.assertTrue(done.wait(15))
        self.assertLess(sent[0], total // 4)


if __name__ == "__main__":
    unittest.main()
