"""A self-hosted OGInstagram instance on a private address is reached by the bot's Instagram
requests (and for the pictures it names), at its own host and port."""
import http.server
import socket
import threading
import unittest
from unittest.mock import MagicMock, patch

import netsafe
from tests.test_audit_fixes import Setup

import bot

_REAL_GETADDRINFO = socket.getaddrinfo


def _getaddrinfo(host, port, *a, **k):
    if host.endswith("ig.internal"):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
    return _REAL_GETADDRINFO(host, port, *a, **k)


class Instance(Setup):
    def setUp(self):
        super().setUp()
        requested = self.requested = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requested.append(self.path)
                body, kind = (b"\x89PNG picture", "image/png") if self.path.endswith(".jpg") else (
                    b'<meta property="og:title" content="Someone"><meta property="og:image" content="/media/1.jpg">',
                    "text/html")
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_port
        bot._instance_images.clear()
        self.base = f"http://ig.internal:{self.port}"
        for p in (patch.object(bot, "OGINSTAGRAM_HOST", self.base),
                  patch.object(bot, "_OGINSTAGRAM_HOST_EXPLICIT", True),
                  patch.object(bot, "PROXY_URL", ""),
                  patch("socket.getaddrinfo", side_effect=_getaddrinfo)):
            p.start()
            self.addCleanup(p.stop)

    def test_instagram_links_are_served_by_the_instance(self):
        title, image, _ = bot._fetch_instagram_og_data("https://www.instagram.com/p/abc/")
        self.assertEqual((title, image), ("Someone", f"{self.base}/media/1.jpg"))
        self.assertTrue(bot._is_valid_image_url(image))
        self.assertEqual(bot._download_image_bytes(image), b"\x89PNG picture")
        self.assertEqual(self.requested, ["/p/abc/", "/media/1.jpg"])

    def test_only_the_instance_names_pictures_on_itself(self):
        """A fallback host that names a picture on the instance's address does not get it fetched."""
        named = f"{self.base}/media/2.jpg"
        page = f'<meta property="og:title" content="X"><meta property="og:image" content="{named}">'.encode()
        real = bot._urlopen

        def answer(req, timeout=None):
            if req.full_url.startswith(self.base):
                raise OSError("instance down")
            response = MagicMock()
            response.headers = {"Content-Type": "text/html"}
            cm = MagicMock()
            cm.__enter__.return_value = response
            return cm

        with patch.object(bot, "_urlopen", side_effect=answer), patch.object(bot, "_read_body", return_value=page):
            self.assertEqual(bot._fetch_instagram_og_data("https://instagram.com/p/abc/")[1], named)
        self.assertIs(bot._urlopen, real)
        self.assertFalse(bot._is_valid_image_url(named))
        self.assertIsNone(bot._download_image_bytes(named))
        self.assertEqual(self.requested, [])

    def test_other_links_to_the_host_are_ordinary_private_links(self):
        for url in (f"{self.base}/admin", f"{self.base}/x.jpg", "http://ig.internal:1/",
                    f"http://sub.ig.internal:{self.port}/"):
            with self.subTest(url):
                self.assertTrue(bot._is_internal_or_invalid_url(url))
                self.assertIsNone(bot._download_image_bytes(url))
                with self.assertRaises(OSError):
                    bot._urlopen(url, timeout=3)
        self.assertEqual(self.requested, [])

    def test_no_proxy_is_used_for_a_private_instance(self):
        with patch.object(bot, "INSTAGRAM_PROXY_URL", "http://127.0.0.1:9"), \
                patch.object(bot, "_proxy_opener", side_effect=AssertionError("proxy used")):
            self.assertEqual(bot._fetch_instagram_og_data("https://instagram.com/p/abc/")[0], "Someone")

    def test_the_allowance_does_not_reach_a_proxy_or_another_thread(self):
        with netsafe.private_origin("ig.internal", self.port):
            self.assertEqual(netsafe.resolve_public("ig.internal", self.port)[0][1], "127.0.0.1")
            with self.assertRaises(netsafe.BlockedAddressError):
                netsafe.checked_address("ig.internal", self.port)
            seen = []
            t = threading.Thread(target=lambda: seen.append(netsafe.static_host_blocked("ig.internal", port=self.port)))
            t.start()
            t.join()
            self.assertEqual(seen, [True])
        with self.assertRaises(netsafe.BlockedAddressError):
            netsafe.resolve_public("ig.internal", self.port)


if __name__ == "__main__":
    unittest.main()
