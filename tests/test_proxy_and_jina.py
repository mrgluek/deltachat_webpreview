"""
Tests for proxy and Jina AI Reader integration:
  - _should_use_proxy
  - _urlopen proxy routing (direct / PROXY_URL / JINA_PROXY_URL)
  - _fetch_from_jina headers (Authorization, X-Proxy-Url)
  - _download_cached_image SVG skip logic
  - _check_url_headers octet-stream allow/reject
  - _save_jina_preview_to_cache
  - _get_og_preview_data Jina fallback
  - _do_preview skips network pre-checks on fresh cache hit
"""
import os
import sys
import time
import unittest
import urllib.request
from unittest.mock import MagicMock, patch

# Set env vars BEFORE importing bot
os.environ["JINA_API_KEY"] = "testjina123"
os.environ["PROXY_URL"] = "http://127.0.0.1:8080"
os.environ["PROXY_DOMAINS"] = ".ru, blocked.com"
os.environ["JINA_PROXY_URL"] = ""  # start with no Jina proxy

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot

# Override module-level constants that were already evaluated at import time
# (they may have been set by a previous test module in the same process)
bot.JINA_API_KEY = "testjina123"
bot.PROXY_URL = "http://127.0.0.1:8080"
bot.PROXY_DOMAINS = [".ru", "blocked.com"]
bot.JINA_PROXY_URL = ""


class TestShouldUseProxy(unittest.TestCase):
    """Tests for _should_use_proxy."""

    def test_matching_ru_domain(self):
        self.assertTrue(bot._should_use_proxy("https://yandex.ru/"))

    def test_matching_subdomain_of_ru(self):
        self.assertTrue(bot._should_use_proxy("http://some.rbc.ru/news"))

    def test_matching_explicit_domain(self):
        self.assertTrue(bot._should_use_proxy("http://blocked.com/path"))

    def test_non_matching_domain(self):
        self.assertFalse(bot._should_use_proxy("https://google.com/"))

    def test_jina_reader_url_not_proxied(self):
        # Jina reader URLs should never go through general PROXY_URL
        self.assertFalse(bot._should_use_proxy("https://r.jina.ai/https://yandex.ru/"))
        self.assertFalse(bot._should_use_proxy("https://r.jina.ai/http://blocked.com/path"))

    def test_cyrillic_and_punycode_domain_matching(self):
        # Test that .рф and .su written in unicode match both unicode and punycode URLs
        orig_domains = bot.PROXY_DOMAINS
        try:
            bot.PROXY_DOMAINS = bot._normalize_proxy_domains(".ru, .su, .рф")
            # Should match unicode .рф URL
            self.assertTrue(bot._should_use_proxy("https://президент.рф/news"))
            # Should match punycode .рф URL
            self.assertTrue(bot._should_use_proxy("https://xn--d1abbgf6aiiy.xn--p1ai/news"))
            # Should match .su URL
            self.assertTrue(bot._should_use_proxy("http://example.su/page"))
            # Should match .ru URL
            self.assertTrue(bot._should_use_proxy("https://tass.ru/"))
            # Should not match .com URL
            self.assertFalse(bot._should_use_proxy("https://example.com/"))
        finally:
            bot.PROXY_DOMAINS = orig_domains


class TestUrlopen(unittest.TestCase):
    """Tests for _urlopen proxy routing logic."""

    @patch("urllib.request.urlopen")
    def test_direct_for_non_proxy_domain(self, mock_urlopen):
        bot._urlopen("https://google.com")
        mock_urlopen.assert_called_once_with("https://google.com", timeout=None)

    @patch("urllib.request.build_opener")
    @patch("urllib.request.urlopen")
    def test_proxied_for_proxy_domain(self, mock_urlopen, mock_build_opener):
        mock_opener = MagicMock()
        mock_build_opener.return_value = mock_opener

        bot._urlopen("https://yandex.ru", timeout=10)

        mock_build_opener.assert_called_once()
        mock_opener.open.assert_called_once_with("https://yandex.ru", timeout=10)
        mock_urlopen.assert_not_called()

    @patch("urllib.request.build_opener")
    @patch("urllib.request.urlopen")
    def test_jina_direct_when_no_jina_proxy(self, mock_urlopen, mock_build_opener):
        bot.JINA_PROXY_URL = ""
        bot._urlopen("https://r.jina.ai/https://yandex.ru", timeout=15)
        mock_urlopen.assert_called_once_with(
            "https://r.jina.ai/https://yandex.ru", timeout=15
        )
        mock_build_opener.assert_not_called()

    @patch("urllib.request.build_opener")
    @patch("urllib.request.urlopen")
    def test_jina_via_dedicated_proxy(self, mock_urlopen, mock_build_opener):
        mock_opener = MagicMock()
        mock_build_opener.return_value = mock_opener
        bot.JINA_PROXY_URL = "http://127.0.0.1:9000"
        try:
            bot._urlopen("https://r.jina.ai/https://yandex.ru", timeout=15)

            mock_build_opener.assert_called_once()
            handler = mock_build_opener.call_args[0][0]
            self.assertIsInstance(handler, urllib.request.ProxyHandler)
            self.assertEqual(
                handler.proxies,
                {
                    "http": "http://127.0.0.1:9000",
                    "https": "http://127.0.0.1:9000",
                },
            )
            mock_opener.open.assert_called_once_with(
                "https://r.jina.ai/https://yandex.ru", timeout=15
            )
            mock_urlopen.assert_not_called()
        finally:
            bot.JINA_PROXY_URL = ""

    @patch("urllib.request.build_opener")
    @patch("urllib.request.urlopen")
    def test_instagram_proxy_routing(self, mock_urlopen, mock_build_opener):
        mock_opener = MagicMock()
        mock_build_opener.return_value = mock_opener
        bot.INSTAGRAM_PROXY_URL = "http://uk-router:8080"
        try:
            # 1. oginstagram.com should be routed via INSTAGRAM_PROXY_URL
            bot._urlopen("https://oginstagram.com/p/C7xY123", timeout=8)
            mock_build_opener.assert_called_once()
            handler = mock_build_opener.call_args[0][0]
            self.assertEqual(handler.proxies, {"http": "http://uk-router:8080", "https": "http://uk-router:8080"})
            mock_opener.open.assert_called_once_with("https://oginstagram.com/p/C7xY123", timeout=8)

            mock_build_opener.reset_mock()
            mock_opener.reset_mock()

            # 2. kkinstagram.com and cdninstagram.com should also be routed
            bot._urlopen("https://scontent.cdninstagram.com/v/t51.2885-15/test.jpg", timeout=5)
            mock_build_opener.assert_called_once()
            mock_opener.open.assert_called_once_with("https://scontent.cdninstagram.com/v/t51.2885-15/test.jpg", timeout=5)

            mock_build_opener.reset_mock()
            mock_opener.reset_mock()

            # 3. Local/internal docker containers should NOT be proxied externally
            with patch.object(bot, "OGINSTAGRAM_HOST", "http://oginstagram:3000"):
                bot._urlopen("http://oginstagram:3000/p/C7xY123", timeout=8)
                mock_build_opener.assert_not_called()
                mock_urlopen.assert_called_once_with("http://oginstagram:3000/p/C7xY123", timeout=8)
        finally:
            bot.INSTAGRAM_PROXY_URL = ""

    @patch("urllib.request.build_opener")
    @patch("urllib.request.urlopen")
    def test_proxy_fallback_to_direct_on_error(self, mock_urlopen, mock_build_opener):
        """Verify that when a proxy raises an error (403, timeout, etc.), _urlopen falls back to direct connection."""
        mock_opener = MagicMock()
        mock_opener.open.side_effect = urllib.error.URLError("Tunnel connection failed: 403 Access denied")
        mock_build_opener.return_value = mock_opener

        bot.INSTAGRAM_PROXY_URL = "http://bad-proxy:8080"
        try:
            bot._urlopen("https://kkinstagram.com/p/C7xY123", timeout=8)
            # Proxy was tried first
            mock_opener.open.assert_called_once()
            # Then direct connection was attempted as fallback
            mock_urlopen.assert_called_once()
            direct_req = mock_urlopen.call_args[0][0]
            self.assertEqual(
                direct_req.full_url if isinstance(direct_req, urllib.request.Request) else direct_req,
                "https://kkinstagram.com/p/C7xY123"
            )
        finally:
            bot.INSTAGRAM_PROXY_URL = ""


class TestFetchFromJina(unittest.TestCase):
    """Tests for _fetch_from_jina request headers."""

    @patch("bot._urlopen")
    def test_auth_header_added(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.read.return_value = b"Title: Test\nMarkdown Content: test"
        mock_urlopen.return_value.__enter__.return_value = mock_response

        bot._fetch_from_jina("https://example.com")

        req = mock_urlopen.call_args[0][0]
        self.assertIsInstance(req, urllib.request.Request)
        self.assertEqual(req.get_header("Authorization"), "Bearer testjina123")

    @patch("bot._urlopen")
    def test_x_proxy_url_header_for_proxy_domain(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.read.return_value = b"Title: Test\nMarkdown Content: test"
        mock_urlopen.return_value.__enter__.return_value = mock_response

        # PROXY_URL (which can hold credentials) is never sent to Jina. Without JINA_CRAWL_PROXY_URL
        # a proxied domain is not sent to Jina at all.
        with patch.object(bot, "JINA_CRAWL_PROXY_URL", ""):
            self.assertEqual(bot._fetch_from_jina("https://yandex.ru/news"), (None, None, None, None))
        mock_urlopen.assert_not_called()

        with patch.object(bot, "JINA_CRAWL_PROXY_URL", "http://203.0.113.9:3128"):
            bot._fetch_from_jina("https://yandex.ru/news")
        req = mock_urlopen.call_args[0][0]
        self.assertIsInstance(req, urllib.request.Request)
        self.assertEqual(req.get_header("X-proxy-url"), "http://203.0.113.9:3128")
        self.assertNotIn("127.0.0.1:8080", " ".join(v for _, v in req.header_items()))


class TestDownloadCachedImage(unittest.TestCase):
    """Tests for SVG skip logic in _download_cached_image."""

    def test_skips_svg_url_by_extension(self):
        self.assertIsNone(
            bot._download_cached_image("https://example.com/logo.svg", "testsvg")
        )

    def test_skips_svg_url_with_query_params(self):
        self.assertIsNone(
            bot._download_cached_image("https://example.com/logo.svg?v=123", "testsvg")
        )

    @patch("bot._urlopen")
    def test_skips_svg_by_content_type(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.headers = {"Content-Type": "image/svg+xml"}
        mock_response.read.return_value = b"<svg>...</svg>"
        mock_urlopen.return_value.__enter__.return_value = mock_response

        self.assertIsNone(
            bot._download_cached_image("https://example.com/logo", "testsvg")
        )

    @patch("bot._urlopen")
    def test_skips_blob_url(self, mock_urlopen):
        self.assertIsNone(
            bot._download_cached_image(
                "blob:http://localhost/d0686c8a8871ed1d43ba7d90c8ea94c6", "testblob"
            )
        )
        mock_urlopen.assert_not_called()

    @patch("bot._urlopen")
    def test_skips_blob_url_https(self, mock_urlopen):
        self.assertIsNone(
            bot._download_cached_image(
                "blob:https://chat.example.com/3f82ab7c-e092-48df-9f37-124b4249a5b6", "testblob2"
            )
        )
        mock_urlopen.assert_not_called()

    @patch("bot._urlopen")
    def test_skips_data_url(self, mock_urlopen):
        self.assertIsNone(
            bot._download_cached_image(
                "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
                "testdata",
            )
        )
        mock_urlopen.assert_not_called()

    @patch("bot._urlopen")
    def test_skips_localhost_and_internal_ips(self, mock_urlopen):
        for local_url in [
            "http://localhost/image.png",
            "http://127.0.0.1/image.png",
            "http://192.168.1.100/image.png",
            "http://10.0.0.5/image.png",
            "http://169.254.169.254/latest/meta-data",
            "http://router.home/image.png",
            "http://server.local/image.png",
        ]:
            self.assertIsNone(
                bot._download_cached_image(local_url, "testlocal"),
                msg=f"Expected {local_url} to be skipped",
            )
        mock_urlopen.assert_not_called()

    @patch("bot._urlopen")
    def test_skips_javascript_and_file_urls(self, mock_urlopen):
        for bad_url in ["javascript:alert(1)", "file:///etc/passwd", "about:blank"]:
            self.assertIsNone(
                bot._download_cached_image(bad_url, "testbad"),
                msg=f"Expected {bad_url} to be skipped",
            )
        mock_urlopen.assert_not_called()


class TestCheckUrlHeaders(unittest.TestCase):
    """Tests for _check_url_headers octet-stream allow/reject logic."""

    @patch("bot._urlopen")
    def test_allows_octet_stream_for_webpage_url(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.headers = {"Content-Type": "application/octet-stream"}
        mock_urlopen.return_value.__enter__.return_value = mock_response

        err_type, val, ctype = bot._check_url_headers(
            "https://www.rbc.ru/rbcfreenews/6a3d65df9a79476e9ceec22b"
        )
        self.assertIsNone(err_type)
        self.assertEqual(ctype, "application/octet-stream")

    @patch("bot._urlopen")
    def test_rejects_octet_stream_for_binary_extension(self, mock_urlopen):
        mock_response = MagicMock()
        mock_response.headers = {"Content-Type": "application/octet-stream"}
        mock_urlopen.return_value.__enter__.return_value = mock_response

        err_type, val, ctype = bot._check_url_headers(
            "https://example.com/files/archive.zip"
        )
        self.assertEqual(err_type, "BINARY_TYPE")


class TestSaveJinaPreviewToCache(unittest.TestCase):
    """Tests for _save_jina_preview_to_cache."""

    @patch("database.add_cached_preview")
    def test_saves_to_database(self, mock_add):
        with (
            unittest.mock.patch("builtins.open", unittest.mock.mock_open()) as mock_file,
            unittest.mock.patch("os.path.getsize", return_value=1234),
        ):
            bot._save_jina_preview_to_cache(
                "https://example.com/page",
                "testcachehash",
                "My Test Title",
                "# Header 1\nThis is a *test* article.",
            )
            mock_file.assert_called_once()
            mock_add.assert_called_once()
            self.assertEqual(mock_add.call_args[0][0], "testcachehash_readability")
            self.assertEqual(mock_add.call_args[0][2], "My Test Title")


class TestInlineSoupImages(unittest.TestCase):
    """Tests for _inline_soup_images."""

    @patch("bot._download_image_bytes")
    def test_inlines_and_removes_srcset(self, mock_download):
        from bs4 import BeautifulSoup
        mock_download.return_value = b"fake image bytes"
        
        html = '<img src="https://example.com/img.png" srcset="https://example.com/img.png 2x" sizes="100vw" data-src="https://example.com/img.png" />'
        soup = BeautifulSoup(html, "html.parser")
        
        bot._inline_soup_images(soup, "https://example.com")
        
        img = soup.find("img")
        self.assertIsNotNone(img)
        self.assertTrue(img["src"].startswith("data:image/"))
        self.assertNotIn("srcset", img.attrs)
        self.assertNotIn("sizes", img.attrs)
        self.assertNotIn("data-src", img.attrs)

    @patch("bot._download_image_bytes")
    def test_decomposes_on_failure(self, mock_download):
        from bs4 import BeautifulSoup
        mock_download.return_value = None
        
        html = '<img src="https://example.com/img.png" />'
        soup = BeautifulSoup(html, "html.parser")
        
        bot._inline_soup_images(soup, "https://example.com")
        
        self.assertIsNone(soup.find("img"))

    def test_decomposes_blob_and_javascript_images(self):
        from bs4 import BeautifulSoup

        html = (
            '<div>'
            '<img src="blob:http://localhost/d0686c8a8871ed1d43ba7d90c8ea94c6" />'
            '<img src="javascript:alert(1)" />'
            '</div>'
        )
        soup = BeautifulSoup(html, "html.parser")
        bot._inline_soup_images(soup, "https://example.com")

        self.assertEqual(len(soup.find_all("img")), 0)


class TestGetOgPreviewData(unittest.TestCase):
    """Tests for _get_og_preview_data Jina fallback."""

    @patch("bot._fetch_from_jina")
    @patch("bot._urlopen")
    def test_falls_back_to_jina_on_standard_error(
        self, mock_urlopen, mock_fetch_from_jina
    ):
        mock_fetch_from_jina.return_value = ("Jina Title", None, "Jina MD", None)
        mock_urlopen.side_effect = Exception("Standard Blocked")

        title, image_url, is_invidious, warning, jina_markdown = (
            bot._get_og_preview_data("https://example.com/article")
        )

        self.assertEqual(title, "Jina Title")
        self.assertEqual(jina_markdown, "Jina MD")
        self.assertIsNone(image_url)


class TestParseJinaResponseImages(unittest.TestCase):
    """Tests for image extraction filtering in _parse_jina_response."""

    def test_skips_blob_image_and_finds_valid_image(self):
        text = (
            "Title: Example Page\n"
            "Markdown Content:\n"
            "![Avatar](blob:http://localhost/d0686c8a8871ed1d43ba7d90c8ea94c6)\n\n"
            "# Article Title\n\n"
            "![Article Image](https://example.com/valid_image.jpg)\n"
        )
        title, image_url, md, warning = bot._parse_jina_response(text)
        self.assertEqual(title, "Example Page")
        self.assertEqual(image_url, "https://example.com/valid_image.jpg")

    def test_skips_when_only_blob_images(self):
        text = (
            "Title: Example Page\n"
            "Markdown Content:\n"
            "![Avatar](blob:http://localhost/d0686c8a8871ed1d43ba7d90c8ea94c6)\n"
        )
        title, image_url, md, warning = bot._parse_jina_response(text)
        self.assertEqual(title, "Example Page")
        self.assertIsNone(image_url)

    def test_skips_svg_and_picks_next_image(self):
        text = (
            "Title: Vector Page\n"
            "Markdown Content:\n"
            "![Icon](https://example.com/icon.svg)\n\n"
            "![Photo](https://example.com/hero.png)\n"
        )
        title, image_url, md, warning = bot._parse_jina_response(text)
        self.assertEqual(image_url, "https://example.com/hero.png")


class TestIsValidImageUrl(unittest.TestCase):
    """Tests for _is_valid_image_url validation helper."""

    def test_valid_http_https_urls(self):
        self.assertTrue(bot._is_valid_image_url("https://example.com/photo.jpg"))
        self.assertTrue(bot._is_valid_image_url("http://cdn.site.org/images/pic.webp?q=80"))
        self.assertTrue(bot._is_valid_image_url("https://kkinstagram.com/p/123/img.jpeg"))

    def test_invalid_schemes(self):
        self.assertFalse(bot._is_valid_image_url("blob:http://localhost/abc"))
        self.assertFalse(bot._is_valid_image_url("blob:https://example.com/uuid"))
        self.assertFalse(bot._is_valid_image_url("data:image/png;base64,abc"))
        self.assertFalse(bot._is_valid_image_url("javascript:alert(1)"))
        self.assertFalse(bot._is_valid_image_url("file:///etc/hosts"))
        self.assertFalse(bot._is_valid_image_url("ftp://example.com/photo.jpg"))

    def test_internal_and_localhost_urls(self):
        self.assertFalse(bot._is_valid_image_url("http://localhost/pic.jpg"))
        self.assertFalse(bot._is_valid_image_url("http://127.0.0.1/pic.jpg"))
        self.assertFalse(bot._is_valid_image_url("http://192.168.1.1/pic.jpg"))
        self.assertFalse(bot._is_valid_image_url("http://10.0.0.1/pic.jpg"))
        self.assertFalse(bot._is_valid_image_url("http://169.254.169.254/latest/meta-data"))
        self.assertFalse(bot._is_valid_image_url("http://nas.local/pic.jpg"))
        self.assertFalse(bot._is_valid_image_url("http://router.home/pic.jpg"))

    def test_svg_rejection(self):
        self.assertFalse(bot._is_valid_image_url("https://example.com/logo.svg"))
        self.assertFalse(bot._is_valid_image_url("https://example.com/logo.svg?v=123"))

    def test_none_and_empty(self):
        self.assertFalse(bot._is_valid_image_url(None))
        self.assertFalse(bot._is_valid_image_url(""))
        self.assertFalse(bot._is_valid_image_url("   "))


class TestDoPreviewCacheOptimization(unittest.TestCase):
    """Tests that _do_preview skips network pre-checks when og_cache is fresh."""

    @patch("database.get_cached_og")
    @patch("database.get_cached_preview")
    @patch("bot._detect_and_get_file_info")
    @patch("bot._check_url_headers")
    @patch("bot._send")
    @patch("bot._react")
    @patch("bot._generate_readability_preview")
    def test_skips_network_on_fresh_cache(
        self,
        mock_gen,
        mock_react,
        mock_send,
        mock_check_headers,
        mock_detect_file,
        mock_get_cached_preview,
        mock_get_cached_og,
    ):
        mock_get_cached_og.return_value = {
            "title": "Fresh Cached Webpage",
            "image_path": None,
            "warning": None,
            "jina_markdown": None,
            "created_at": time.time(),
        }
        mock_get_cached_preview.return_value = None

        def side_effect(url, out_path):
            with open(out_path, "w") as f:
                f.write("<html></html>")
            return True, "Generated Title"

        mock_gen.side_effect = side_effect

        bot._do_preview(
            MagicMock(), 1, 69, 100, 200, "https://google.com/fresh-webpage", "readability"
        )

        # Network pre-checks MUST NOT be called
        mock_detect_file.assert_not_called()
        mock_check_headers.assert_not_called()
        # Readability generation should have been called
        mock_gen.assert_called_once()


if __name__ == "__main__":
    unittest.main()
