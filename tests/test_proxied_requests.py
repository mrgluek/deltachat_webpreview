"""
URL handling for requests that go through a configured proxy: which URLs are accepted, which route
they take, and what the proxy is asked to connect to. A real local proxy records the requests.
"""
import os
import socket
import socketserver
import sys
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot
import netsafe

ADDR = "93.184.216.34"
ADDR2 = "151.101.1.69"
ADDR6 = "2606:2800:220:1:248:1893:25c8:1946"
PRIVATE = "10.1.2.3"
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"


class FakeProxy:
    """Records what a proxy is asked for. ``heads``: requests sent to the proxy itself;
    ``inner``: the first bytes sent through a tunnel (an HTTP request or a TLS ClientHello)."""

    def __init__(self, reply=None, refuse_connect=False):
        self.heads, self.inner = [], []
        self.reply = reply or (lambda request: OK)
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(3)
                try:
                    head = outer._read_head(self.request)
                    outer.heads.append(head.decode("latin-1"))
                    if not head.startswith(b"CONNECT "):
                        self.request.sendall(outer.reply(head.decode("latin-1")))
                        return
                    if refuse_connect:
                        self.request.sendall(b"HTTP/1.0 403 Access violation\r\n\r\n")
                        return
                    self.request.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                    data = self.request.recv(65536)
                    if data.startswith(b"\x16"):
                        outer.inner.append(data)
                        return  # a TLS ClientHello: recorded, the handshake is not continued
                    while b"\r\n\r\n" not in data:
                        data += self.request.recv(65536)
                    outer.inner.append(data)
                    self.request.sendall(outer.reply(data.decode("latin-1")))
                except OSError:
                    pass

        socketserver.ThreadingTCPServer.daemon_threads = True
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.hostport = f"127.0.0.1:{self.server.server_address[1]}"
        self.url = f"http://{self.hostport}"

    @staticmethod
    def _read_head(sock):
        data = b""
        while b"\r\n\r\n" not in data:
            part = sock.recv(65536)
            if not part:
                break
            data += part
        return data

    @property
    def lines(self):
        return [h.split("\r\n", 1)[0] for h in self.heads]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Base(unittest.TestCase):
    def setUp(self):
        netsafe.clear_dns_cache()
        self.dns = {}
        self.direct = []
        real = socket.getaddrinfo

        def lookup(host, port, *a, **k):
            if host not in self.dns:
                return real(host, port, *a, **k)
            answer = self.dns[host]
            if answer and isinstance(answer[0], list):  # successive answers for successive lookups
                answer = answer.pop(0) if len(answer) > 1 else answer[0]
            return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                    for ip in answer]

        def direct(req, timeout=None):
            self.direct.append(req)
            raise urllib.error.URLError("no direct connections in this test")

        for p in (patch("socket.getaddrinfo", side_effect=lookup),
                  patch("urllib.request.urlopen", side_effect=direct),
                  patch.object(bot, "PROXY_URL", ""), patch.object(bot, "INSTAGRAM_PROXY_URL", ""),
                  patch.object(bot, "JINA_PROXY_URL", ""), patch.object(bot, "ARCHIVE_TODAY_PROXY_URL", ""),
                  patch.object(bot, "PROXY_DOMAINS", [".ru"]),
                  patch.object(bot, "OGINSTAGRAM_HOST", "oginstagram.com")):
            p.start()
            self.addCleanup(p.stop)

    def proxy(self, setting="PROXY_URL", auth="", **kw):
        fake = FakeProxy(**kw)
        self.addCleanup(fake.close)
        p = patch.object(bot, setting, f"http://{auth}@{fake.hostport}" if auth else fake.url)
        p.start()
        self.addCleanup(p.stop)
        return fake

    def fetch(self, url):
        """Body of the answer, or None when the request failed or was refused."""
        req = urllib.request.Request(url, headers={"User-Agent": "test"})
        try:
            with bot._urlopen(req, timeout=3) as response:
                return response.read()
        except (OSError, ValueError):
            return None


class RefusedUrls(Base):
    def assert_not_sent(self, fake, url):
        self.assertIsNone(self.fetch(url))
        self.assertEqual(fake.heads, [], url)

    def test_userinfo_on_the_instagram_route(self):
        fake = self.proxy("INSTAGRAM_PROXY_URL")
        self.dns["other.site-name.net"] = [ADDR]
        self.assert_not_sent(fake, "http://instagram.com:80@other.site-name.net/x")

    def test_userinfo_on_the_proxy_domains_route(self):
        fake = self.proxy("PROXY_URL")
        self.dns["other.site-name.net"] = [ADDR]
        self.assert_not_sent(fake, "http://x.ru:80@other.site-name.net/x")

    def test_userinfo_on_the_jina_route(self):
        fake = self.proxy("JINA_PROXY_URL")
        self.dns["other.site-name.net"] = [PRIVATE]
        self.assert_not_sent(fake, "http://r.jina.ai:80@other.site-name.net/x")

    def test_backslash(self):
        fake = self.proxy("PROXY_URL")
        self.dns["x.ru"] = [ADDR]
        self.dns["site-name.ru\\path"] = [ADDR]
        self.assert_not_sent(fake, "http://other.site-name.net\\@x.ru/")
        self.assert_not_sent(fake, "http://site-name.ru\\path")

    def test_encoded_authority(self):
        fake = self.proxy("PROXY_URL")
        self.dns["x.ru%40other.site-name.ru"] = [ADDR]
        self.assert_not_sent(fake, "http://x.ru%40other.site-name.ru/")

    def test_early_url_check(self):
        self.dns["other.site-name.net"] = [ADDR]
        for url in ("http://x.ru:80@other.site-name.net/", "http://user@other.site-name.net/",
                    "http://other.site-name.net\\@x.ru/", "http://other.site-name.net/a\\b",
                    "http://x.ru%40other.site-name.net/"):
            self.assertTrue(bot._is_internal_or_invalid_url(url, resolve=False), url)
            self.assertFalse(bot._is_valid_image_url(url, resolve=False), url)

    def test_ordinary_urls_are_accepted(self):
        for url in ("https://medium.com/@user/post", "https://site-name.ru:8443/a?mail=a@b.ru#x@y",
                    "https://президент.рф/news", "http://[2606:2800:220:1::1]:8080/",
                    "HTTPS://Site-Name.RU./"):
            self.assertFalse(bot._is_internal_or_invalid_url(url, resolve=False), url)

    def test_route_is_chosen_by_host(self):
        with patch.object(bot, "PROXY_URL", "http://127.0.0.1:9"), \
                patch.object(bot, "JINA_PROXY_URL", "http://127.0.0.1:9"):
            for url in ("http://x.ru:80@other.site-name.net/", "http://r.jina.ai:80@other.site-name.net/"):
                self.assertFalse(bot._should_use_proxy(url), url)
                self.assertIsNone(bot._monolith_upstream_proxy(url), url)
            self.assertEqual(bot._monolith_upstream_proxy("https://site-name.ru:443/"), "http://127.0.0.1:9")


class TargetCheck(Base):
    def test_jina_route_refuses_a_private_address(self):
        fake = self.proxy("JINA_PROXY_URL")
        self.dns["r.jina.ai"] = [PRIVATE]
        self.assertIsNone(self.fetch("https://r.jina.ai/https://site-name.ru/"))
        self.assertEqual(fake.heads, [])

    def test_name_resolving_to_a_private_address_is_refused(self):
        fake = self.proxy("PROXY_URL")
        self.dns["site-name.ru"] = [PRIVATE]
        self.assertIsNone(self.fetch("http://site-name.ru/"))
        self.assertEqual(fake.heads, [])

    def test_address_is_checked_again_at_connect_time(self):
        """The answer changes between the early check and the connection (no cache left)."""
        fake = self.proxy("PROXY_URL")
        self.dns["site-name.ru"] = [[ADDR], [PRIVATE]]
        with patch.object(netsafe, "_DNS_CACHE_TTL", 0):
            self.assertIsNone(self.fetch("http://site-name.ru/"))
        self.assertEqual(fake.heads, [])

    def test_request_that_bypasses_the_proxy_is_checked_like_a_direct_one(self):
        fake = self.proxy("PROXY_URL")
        local = FakeProxy()  # stands for a server on a local address
        self.addCleanup(local.close)
        self.dns["site-name.ru"] = [[ADDR], ["127.0.0.1"]]
        with patch.object(netsafe, "_DNS_CACHE_TTL", 0), patch.dict(os.environ, {"no_proxy": "site-name.ru"}):
            self.assertIsNone(self.fetch(f"http://site-name.ru:{local.server.server_address[1]}/"))
        self.assertEqual((fake.heads, local.heads), ([], []))

    def test_redirect_to_a_private_address(self):
        fake = self.proxy("PROXY_URL", reply=lambda r: (
            b"HTTP/1.1 302 Found\r\nLocation: http://inner-name.ru/admin\r\nContent-Length: 0\r\n"
            b"Connection: close\r\n\r\n"))
        self.dns["site-name.ru"] = [ADDR]
        self.dns["inner-name.ru"] = [PRIVATE]
        self.assertIsNone(self.fetch("http://site-name.ru/"))
        self.assertEqual(len(fake.heads), 1)

    def test_redirect_target_is_checked_again_at_connect_time(self):
        fake = self.proxy("PROXY_URL", reply=lambda r: (
            b"HTTP/1.1 302 Found\r\nLocation: http://inner-name.ru/admin\r\nContent-Length: 0\r\n"
            b"Connection: close\r\n\r\n"))
        self.dns["site-name.ru"] = [ADDR]
        self.dns["inner-name.ru"] = [[ADDR2], [PRIVATE]]
        with patch.object(netsafe, "_DNS_CACHE_TTL", 0):
            self.assertIsNone(self.fetch("http://site-name.ru/"))
        self.assertEqual(len(fake.heads), 1)

    def test_redirect_to_a_url_with_userinfo(self):
        fake = self.proxy("PROXY_URL", reply=lambda r: (
            b"HTTP/1.1 302 Found\r\nLocation: http://x.ru:80@other.site-name.net/\r\nContent-Length: 0\r\n"
            b"Connection: close\r\n\r\n"))
        self.dns["site-name.ru"] = [ADDR]
        self.dns["other.site-name.net"] = [ADDR2]
        self.assertIsNone(self.fetch("http://site-name.ru/"))
        self.assertEqual(len(fake.heads), 1)


class ProxyGetsTheCheckedAddress(Base):
    def test_plain_http(self):
        fake = self.proxy("PROXY_URL", auth="user:pa55")
        self.dns["site-name.ru"] = [ADDR]
        before = netsafe.dns_lookups
        self.assertEqual(self.fetch("http://site-name.ru/p?q=1"), b"ok")
        self.assertEqual(netsafe.dns_lookups - before, 1)  # one lookup serves the check and the connection
        self.assertEqual(fake.lines, [f"CONNECT {ADDR}:80 HTTP/1.1" if sys.version_info >= (3, 12)
                                      else f"CONNECT {ADDR}:80 HTTP/1.0"])
        self.assertNotIn("site-name.ru", fake.heads[0])
        self.assertIn("Proxy-Authorization: Basic dXNlcjpwYTU1".lower(), fake.heads[0].lower())
        inner = fake.inner[0].decode("latin-1")
        self.assertEqual(inner.split("\r\n", 1)[0], "GET /p?q=1 HTTP/1.1")
        self.assertIn("\r\nHost: site-name.ru\r\n", inner)
        self.assertNotIn("proxy-authorization", inner.lower())
        self.assertEqual(self.direct, [])

    def test_https_keeps_the_name_for_tls(self):
        fake = self.proxy("PROXY_URL", auth="user:pa55")
        self.dns["site-name.ru"] = [ADDR]
        self.fetch("https://site-name.ru/")
        self.assertTrue(fake.lines[0].startswith(f"CONNECT {ADDR}:443 "), fake.lines)
        self.assertNotIn("site-name.ru", fake.heads[0])
        self.assertIn("Proxy-Authorization: Basic dXNlcjpwYTU1".lower(), fake.heads[0].lower())
        self.assertIn(b"site-name.ru", fake.inner[0])  # SNI in the ClientHello

    def test_redirect_goes_to_the_checked_address(self):
        def reply(request):
            if "Host: site-name.ru" in request:
                return (b"HTTP/1.1 302 Found\r\nLocation: http://second-name.ru/next\r\nContent-Length: 0\r\n"
                        b"Connection: close\r\n\r\n")
            return OK
        fake = self.proxy("PROXY_URL", reply=reply)
        self.dns["site-name.ru"] = [ADDR]
        self.dns["second-name.ru"] = [ADDR2]
        self.assertEqual(self.fetch("http://site-name.ru/"), b"ok")
        self.assertEqual([line.split()[:2] for line in fake.lines],
                         [["CONNECT", f"{ADDR}:80"], ["CONNECT", f"{ADDR2}:80"]])
        self.assertIn(b"Host: second-name.ru\r\n", fake.inner[1])

    def test_instagram_route(self):
        fake = self.proxy("INSTAGRAM_PROXY_URL")
        self.dns["oginstagram.com"] = [ADDR]
        self.fetch("https://oginstagram.com/p/C7xY123")
        self.assertTrue(fake.lines[0].startswith(f"CONNECT {ADDR}:443 "), fake.lines)
        self.assertIn(b"oginstagram.com", fake.inner[0])

    def test_archive_route(self):
        fake = self.proxy("ARCHIVE_TODAY_PROXY_URL")
        self.dns["archive.ph"] = [ADDR]
        self.fetch("https://archive.ph/newest/x")
        self.assertTrue(fake.lines[0].startswith(f"CONNECT {ADDR}:443 "), fake.lines)
        self.assertIn(b"archive.ph", fake.inner[0])

    def test_jina_route(self):
        fake = self.proxy("JINA_PROXY_URL")
        self.dns["r.jina.ai"] = [ADDR]
        self.fetch("https://r.jina.ai/https://medium.com/@user/post")
        self.assertTrue(fake.lines[0].startswith(f"CONNECT {ADDR}:443 "), fake.lines)
        self.assertIn(b"r.jina.ai", fake.inner[0])

    def test_ipv4_is_preferred_and_ipv6_is_bracketed(self):
        fake = self.proxy("PROXY_URL")
        self.dns["both-name.ru"] = [ADDR6, ADDR]
        self.dns["six-name.ru"] = [ADDR6]
        self.fetch("http://both-name.ru:8080/")
        self.fetch("http://six-name.ru/")
        self.assertEqual([line.split()[1] for line in fake.lines], [f"{ADDR}:8080", f"[{ADDR6}]:80"])

    def test_refused_tunnel_falls_back_to_a_direct_request(self):
        fake = self.proxy("INSTAGRAM_PROXY_URL", refuse_connect=True)
        self.dns["instagram.com"] = [ADDR]
        self.fetch("http://instagram.com/p/x")
        self.assertEqual([line.split()[:2] for line in fake.lines], [["CONNECT", f"{ADDR}:80"]])
        self.assertEqual([r.full_url for r in self.direct], ["http://instagram.com/p/x"])

    def test_direct_retry_sends_only_the_request_headers(self):
        for url in ("http://site-name.ru/", "https://site-name.ru/"):
            self.direct.clear()
            self.proxy("PROXY_URL", auth="user:pa55", refuse_connect=True,
                       reply=lambda r: b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            self.dns["site-name.ru"] = [ADDR]
            self.fetch(url)
            self.assertEqual(len(self.direct), 1, url)
            names = [name.lower() for name, _value in self.direct[0].header_items()]
            self.assertNotIn("proxy-authorization", names, url)
            self.assertIn("user-agent", names, url)


class Redirects(Base):
    def test_proxy_settings_stay_with_the_proxy(self):
        seen = []

        class Origin(socketserver.BaseRequestHandler):
            def handle(self):
                seen.append(FakeProxy._read_head(self.request).decode("latin-1"))
                self.request.sendall(OK)

        origin = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Origin)
        threading.Thread(target=origin.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(origin.server_close)
        self.addCleanup(origin.shutdown)
        port = origin.server_address[1]
        target = f"http://direct.site-name.ru:{port}/page"
        fake = self.proxy(auth="user:pa55", reply=lambda request: (
            f"HTTP/1.1 302 Found\r\nLocation: {target}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode()))
        self.dns["site-name.ru"] = [ADDR]
        self.dns["direct.site-name.ru"] = ["127.0.0.1"]
        with patch.dict(os.environ, {"no_proxy": "direct.site-name.ru"}), \
                netsafe.private_origin("direct.site-name.ru", port):
            self.assertEqual(self.fetch("http://site-name.ru/"), b"ok")
        self.assertIn("proxy-authorization", fake.heads[0].lower())
        self.assertEqual(len(seen), 1)
        self.assertNotIn("proxy-authorization", seen[0].lower())


if __name__ == "__main__":
    unittest.main()
