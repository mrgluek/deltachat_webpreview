"""Archived pages lose the link types that make a browser contact another server by itself."""
import base64
import os
import tempfile
import time
import unittest
import urllib.parse
from unittest.mock import patch

from tests.fakes import FakeBot
from tests.test_audit_fixes import Setup

import bot
import database

HINT = b'<link rel="preconnect" href="https://other.site-name.net/">'
QUIET = b'<link rel="" href="https://other.site-name.net/">'


def _frame(page: bytes, form="base64") -> bytes:
    if form == "base64":
        return b'<iframe src="data:text/html;base64,' + base64.b64encode(page) + b'"></iframe>'
    return b'<iframe src="data:text/html;charset=utf-8,' + urllib.parse.quote(page, safe=" =<>/:").encode() + b'"></iframe>'


def _inner(framed: bytes) -> bytes:
    uri = framed.split(b'src="', 1)[1].split(b'"', 1)[0]
    header, body = uri.split(b",", 1)
    return base64.b64decode(body) if header.endswith(b";base64") else urllib.parse.unquote_to_bytes(body)


class ConnectionHints(unittest.TestCase):
    def test_hints_are_emptied_and_other_links_stay(self):
        for tag, expected in (
                (HINT, QUIET),
                (b"<LINK REL='DNS-Prefetch' HREF=//x.site-name.net>", b"<LINK REL='' HREF=//x.site-name.net>"),
                (b"<link rel=prefetch href=a>", b"<link rel=none href=a>"),
                (b'<link data-a="b>c" rel="prerender" href="a">', b'<link data-a="b>c" rel="" href="a">'),
                (b'<link href="a" rel="preconnect stylesheet">', b'<link href="a" rel="stylesheet">')):
            with self.subTest(tag):
                self.assertEqual(bot._without_connection_hints(b"<head>" + tag + b"</head>"), b"<head>" + expected + b"</head>")

    def test_everything_else_is_left_byte_for_byte(self):
        page = (b'\xff<link rel="stylesheet" href="data:text/css;base64,YQ=="><link rel="icon" href="data:,">'
                b'<a rel="prefetch" href="x">x</a><script>var s = "<link rel=" + r + ">";</script>'
                b'<link data-rel="preconnect" title="rel=preconnect">'
                + _frame(b"<p>plain</p>") + _frame(b"<p>plain</p>", "percent")
                + b'<iframe srcdoc="<p>&quot;a&quot; &amp; b</p>"></iframe>')
        self.assertEqual(bot._without_connection_hints(page), page)

    def test_frames(self):
        for form in ("base64", "percent"):
            with self.subTest(form):
                out = bot._without_connection_hints(_frame(b"<head>" + HINT + b"</head>", form))
                self.assertEqual(_inner(out), b"<head>" + QUIET + b"</head>")
        nested = bot._without_connection_hints(_frame(_frame(HINT), "percent"))
        self.assertEqual(_inner(_inner(nested)), QUIET)

    def test_srcdoc(self):
        for doc in (b"<link rel=preconnect href=x>", b"&lt;link rel=preconnect href=x&gt;",
                    b"<link rel=&quot;preconnect&quot; href=x>"):
            with self.subTest(doc):
                out = bot._without_connection_hints(b'<iframe srcdoc="' + doc + b'"></iframe>')
                self.assertNotIn(b"preconnect", out)
                self.assertTrue(out.startswith(b'<iframe srcdoc="') and out.endswith(b'"></iframe>'))

    def test_very_deep_frames_are_emptied(self):
        page = HINT
        for _ in range(12):
            page = _frame(page)
        out = bot._without_connection_hints(page)
        for _ in range(12):
            if b"data:," in out:
                break
            out = _inner(out)
        self.assertIn(b'"data:,"', out)

    def test_the_cost_stays_linear(self):
        for page in (b"<link " * 200_000, b'<link "' * 200_000, b"<link a='" * 100_000 + b'">',
                     b"srcdoc=\"" * 100_000, b'src="data:text/html,' * 100_000):
            start = time.monotonic()
            bot._without_connection_hints(page)
            self.assertLess(time.monotonic() - start, 3.0, page[:30])


class ArchiveJob(Setup):
    def _archive(self):
        def monolith(url, output_path):
            with open(output_path, "wb") as f:
                f.write(b"<html><head><title>T</title>" + HINT + b"</head></html>")
            return 0, ""

        sent = []
        with patch.object(bot, "_run_monolith_job", side_effect=monolith), \
                patch.object(bot, "_is_internal_or_invalid_url", return_value=False), \
                patch.object(bot, "_detect_and_get_file_info", return_value=(False, "", 0)), \
                patch.object(bot, "_get_og_preview_data", return_value=("T", None, False, None, None)), \
                patch.object(bot, "_check_url_headers", return_value=(None, None, None)), \
                patch.object(bot, "_format_preview_caption", return_value="c"), \
                patch.object(bot, "_react"), patch.object(bot, "_send", side_effect=lambda *a, **k: sent.append(k.get("file"))):
            bot._do_preview(FakeBot(), 1, 1, 7, 100, "https://site-name.net/hints", "archive")
        self.addCleanup(os.remove, sent[0])
        with open(sent[0], "rb") as f:
            return f.read()

    def test_the_sent_archive(self):
        self.assertNotIn(b"preconnect", self._archive())

    def test_without_isolation_the_page_is_left_alone(self):
        with patch.object(bot, "ARCHIVE_ISOLATE", False):
            self.assertIn(HINT, self._archive())


if __name__ == "__main__":
    unittest.main()
