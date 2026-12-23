"""Findings 1, 2, 3, 4: destination filtering, pinned connections, capped and time-limited reads."""
import http.server
import io
import os
import socket
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import netsafe

PUBLIC_IP = "93.184.216.34"


def _info(ip, family=socket.AF_INET):
    return [(family, socket.SOCK_STREAM, 6, "", (ip, 0))]


class IpRules(unittest.TestCase):
    BLOCKED = [
        "127.0.0.1", "10.1.2.3", "172.16.0.1", "172.21.0.1", "192.168.1.1", "169.254.169.254", "0.0.0.0",
        "100.64.0.1", "100.127.255.254",  # CGNAT / Tailscale (finding 2.2)
        "198.18.0.1", "224.0.0.1", "255.255.255.255", "192.0.0.8",
        "::1", "::", "fe80::1", "fc00::1", "fd12:3456::1", "ff02::1", "2001:db8::1", "2002:7f00:1::1",
        "::7f00:1", "::a9fe:a9fe", "::ffff:0:7f00:1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:100.64.0.1", "64:ff9b::7f00:1", "64:ff9b::a00:1",
    ]
    ALLOWED = ["93.184.216.34", "8.8.8.8", "1.1.1.1", "100.63.255.255", "100.128.0.1", "2606:4700:4700::1111",
               "::ffff:8.8.8.8"]

    def test_blocked(self):
        for ip in self.BLOCKED:
            self.assertTrue(netsafe.ip_is_blocked(ip), ip)

    def test_allowed(self):
        for ip in self.ALLOWED:
            self.assertFalse(netsafe.ip_is_blocked(ip), ip)

    def test_garbage_is_blocked(self):
        self.assertTrue(netsafe.ip_is_blocked("not an ip"))

    def test_static_host_rules(self):
        for h in ("localhost", "foo.local", "a.internal", "intranet.corp", "nas", "2130706433", "0x7f.1", "127.1.2.3", "[::1]",
                  "100.64.0.9", "foo.localhost", "x.home.arpa"):
            self.assertTrue(netsafe.static_host_blocked(h), h)
        for h in ("example.org", "sub.domain.co.uk", "93.184.216.34"):
            self.assertFalse(netsafe.static_host_blocked(h, block_example=False), h)


class Resolve(unittest.TestCase):
    def setUp(self):
        netsafe.clear_dns_cache()
        self.addCleanup(netsafe.clear_dns_cache)

    def test_dns_error_fails_closed(self):
        with patch("socket.getaddrinfo", side_effect=socket.gaierror("nope")):
            with self.assertRaises(netsafe.BlockedAddressError):
                netsafe.resolve_public("dead.invalid-tld-test.org", 80)

    def test_dns_timeout_fails_closed(self):
        def slow(*a, **k):
            time.sleep(1.0)
            return _info(PUBLIC_IP)
        with patch("socket.getaddrinfo", side_effect=slow):
            with self.assertRaises(netsafe.BlockedAddressError):
                netsafe.resolve_public("slow.example.org", 80, timeout=0.1)

    def test_mixed_answer_is_blocked(self):
        with patch("socket.getaddrinfo", return_value=_info(PUBLIC_IP) + _info("10.0.0.5")):
            with self.assertRaises(netsafe.BlockedAddressError):
                netsafe.resolve_public("mixed.example.org", 80)

    def test_example_hosts_are_not_special_at_connect_time(self):
        with patch("socket.getaddrinfo", return_value=_info(PUBLIC_IP)):
            self.assertEqual(netsafe.resolve_public("example.org", 443)[0][1], PUBLIC_IP)

    def test_cgnat_answer_is_blocked(self):
        with patch("socket.getaddrinfo", return_value=_info("100.64.0.7")):
            with self.assertRaises(netsafe.BlockedAddressError):
                netsafe.resolve_public("ts.example.org", 80)

    def test_exempt_host_may_be_private(self):
        with netsafe.private_origin("oginstagram.internal", 80), \
                patch("socket.getaddrinfo", return_value=_info("172.21.0.9")):
            self.assertEqual(netsafe.resolve_public("oginstagram.internal", 80)[0][1], "172.21.0.9")


class Pinning(unittest.TestCase):
    """Finding 2: one lookup, and the connection goes to the address that was validated."""

    def setUp(self):
        netsafe.clear_dns_cache()
        self.addCleanup(netsafe.clear_dns_cache)

    def test_rebinding_dns_cannot_redirect_the_connection(self):
        answers = [_info(PUBLIC_IP), _info("127.0.0.1")]  # TTL-0 server: public first, loopback after
        calls = []

        def fake_getaddrinfo(*a, **k):
            calls.append(a)
            return answers[min(len(calls) - 1, 1)]

        connected = []

        class FakeSock:
            def __init__(self, *a, **k): pass
            def settimeout(self, t): pass
            def connect(self, addr):
                connected.append(addr)
                raise ConnectionRefusedError("test")
            def close(self): pass

        with patch("socket.getaddrinfo", side_effect=fake_getaddrinfo), patch("netsafe.socket.socket", FakeSock):
            for _ in range(3):  # several requests in a row, like _do_preview
                with self.assertRaises(OSError):
                    netsafe.connect_validated("rebind.example.org", 80, timeout=1)
        self.assertEqual(len(calls), 1, "the name must be resolved once")
        self.assertEqual({c[0] for c in connected}, {PUBLIC_IP})

    def test_opener_refuses_loopback_literal(self):
        opener = urllib.request.build_opener(netsafe.SafeHTTPHandler, netsafe.SafeHTTPSHandler)
        with self.assertRaises(urllib.error.URLError) as cm:
            opener.open("http://127.0.0.1:9/", timeout=2)
        self.assertIsInstance(cm.exception.reason, netsafe.BlockedAddressError)

    def test_opener_refuses_name_resolving_to_private(self):
        opener = urllib.request.build_opener(netsafe.SafeHTTPHandler, netsafe.SafeHTTPSHandler)
        with patch("socket.getaddrinfo", return_value=_info("172.21.0.1")):
            with self.assertRaises(urllib.error.URLError):
                opener.open("https://gateway.example.org/", timeout=2)

    def test_opener_connects_to_exempt_local_server(self):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
            def log_message(self, *a): pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        opener = urllib.request.build_opener(netsafe.SafeHTTPHandler)
        with netsafe.private_origin("localhost", srv.server_port), patch("socket.getaddrinfo", return_value=_info("127.0.0.1")):
            self.assertEqual(opener.open(f"http://localhost:{srv.server_port}/", timeout=3).read(), b"ok")


def _plain_open(url, timeout):
    """A plain opener: bot.py installs the filtering opener globally, and these servers are on loopback."""
    return urllib.request.build_opener().open(url, timeout=timeout)


class Deadlines(unittest.TestCase):
    """Review finding: a tarpit in connect/headers must not hold a worker forever."""

    def test_header_tarpit_is_cut_off(self):
        srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(5)
        port = srv.getsockname()[1]
        stop = threading.Event()

        def tarpit():
            c, _ = srv.accept()
            try:
                c.sendall(b"HTTP/1.1 200 OK\r\nX-A: ")
                while not stop.is_set():
                    c.sendall(b"a"); time.sleep(0.3)
            except OSError:
                pass
        threading.Thread(target=tarpit, daemon=True).start()
        self.addCleanup(lambda: (stop.set(), srv.close()))
        class Handler(urllib.request.HTTPHandler):  # deadlines only, the server is on loopback
            def http_open(self, req):
                return self.do_open(netsafe.DeadlineHTTPConnection, req)
        opener = urllib.request.build_opener(Handler)
        t0 = time.monotonic()
        with netsafe.limits(header=1.5, total=5):
            try:
                opener.open(f"http://127.0.0.1:{port}/", timeout=5)  # may return a truncated response or raise
            except Exception:
                pass
        self.assertLess(time.monotonic() - t0, 4)  # without the reaper this blocks for as long as the server dribbles

    def test_iter_chunks_deadline_and_cap(self):
        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            def do_GET(self):
                self.send_response(200); self.end_headers()
                try:
                    for _ in range(100):
                        self.wfile.write(b"x"); self.wfile.flush(); time.sleep(0.2)
                except OSError:
                    pass
            def log_message(self, *a): pass
        s = _Server(H); self.addCleanup(s.close)
        t0 = time.monotonic()
        with _plain_open(s.url, 10) as r:
            with self.assertRaises(netsafe.DeadlineExceeded):
                for _ in netsafe.iter_chunks(r, 1_000_000, time.monotonic() + 1.0):
                    pass
        self.assertLess(time.monotonic() - t0, 3.0)


class _Server:
    def __init__(self, handler):
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}/"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class ReadLimited(unittest.TestCase):
    """Findings 3 and 4: byte cap and total deadline."""

    def test_cap_declared_length(self):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.send_header("Content-Length", "5000000"); self.end_headers()
            def log_message(self, *a): pass
        s = _Server(H); self.addCleanup(s.close)
        with _plain_open(s.url, 3) as r:
            with self.assertRaises(netsafe.ResponseTooLarge):
                netsafe.read_limited(r, 1_000_000)

    def test_cap_stream_without_length(self):
        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            def do_GET(self):
                self.send_response(200); self.end_headers()
                try:
                    for _ in range(100):
                        self.wfile.write(b"x" * 65536)
                except OSError:
                    pass
            def log_message(self, *a): pass
        s = _Server(H); self.addCleanup(s.close)
        with _plain_open(s.url, 3) as r:
            with self.assertRaises(netsafe.ResponseTooLarge):
                netsafe.read_limited(r, 1_000_000)
        with _plain_open(s.url, 3) as r:
            self.assertEqual(len(netsafe.read_limited(r, 100_000, strict=False)), 100_000)

    def test_trickle_hits_the_total_deadline(self):
        """A server sending one byte at a time must not hold the worker beyond the deadline."""
        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            def do_GET(self):
                self.send_response(200); self.end_headers()
                try:
                    for _ in range(100):
                        self.wfile.write(b"x"); self.wfile.flush(); time.sleep(0.2)
                except OSError:
                    pass
            def log_message(self, *a): pass
        s = _Server(H); self.addCleanup(s.close)
        t0 = time.monotonic()
        with _plain_open(s.url, 10) as r:
            with self.assertRaises(netsafe.DeadlineExceeded):
                netsafe.read_limited(r, 1_000_000, time.monotonic() + 1.0)
        self.assertLess(time.monotonic() - t0, 3.0)

    def test_small_body_is_returned_whole(self):
        r = io.BytesIO(b"hello")
        r.headers = {}
        self.assertEqual(netsafe.read_limited(r, 100), b"hello")


class Proxy(unittest.TestCase):
    """Finding 1: the proxy monolith runs behind."""

    def _raw(self, proxy, payload: bytes) -> bytes:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)  # not create_connection: getaddrinfo is patched
        s.settimeout(5)
        s.connect(("127.0.0.1", proxy.server_address[1]))
        s.sendall(payload)
        data = b""
        try:
            while True:
                d = s.recv(65536)
                if not d:
                    break
                data += d
        except OSError:
            pass
        s.close()
        return data

    def setUp(self):
        netsafe.clear_dns_cache()

    def test_connect_to_private_targets_is_refused(self):
        with netsafe.SafeProxy() as p:
            for target in ("127.0.0.1:80", "172.21.0.1:443", "169.254.169.254:80", "100.64.0.1:443", "[::1]:80", "localhost:22"):
                resp = self._raw(p, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
                self.assertTrue(resp.startswith(b"HTTP/1.1 403"), (target, resp[:40]))

    def test_plain_get_to_private_target_is_refused(self):
        class H(http.server.BaseHTTPRequestHandler):
            hits = 0
            def do_GET(self):
                H.hits += 1
                self.send_response(200); self.end_headers(); self.wfile.write(b"SECRET")
            def log_message(self, *a): pass
        s = _Server(H); self.addCleanup(s.close)
        with netsafe.SafeProxy() as p:
            resp = self._raw(p, f"GET {s.url}secret HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        self.assertTrue(resp.startswith(b"HTTP/1.1 403"), resp[:60])
        self.assertNotIn(b"SECRET", resp)
        self.assertEqual(H.hits, 0)

    def test_dns_name_that_resolves_private_is_refused(self):
        with patch("socket.getaddrinfo", return_value=_info("10.9.9.9")), netsafe.SafeProxy() as p:
            resp = self._raw(p, b"GET http://pages.example.org/ HTTP/1.1\r\nHost: pages.example.org\r\n\r\n")
        self.assertTrue(resp.startswith(b"HTTP/1.1 403"))

    def test_non_get_method_is_refused(self):
        with netsafe.SafeProxy() as p:
            resp = self._raw(p, b"POST http://93.184.216.34/ HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n")
        self.assertTrue(resp.startswith(b"HTTP/1.1 405"))

    def test_allowed_target_is_relayed_and_private_redirect_target_is_not(self):
        """The page host is allowed (exempt for the test); the asset it names is a private address."""
        class Page(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"ok")
            def log_message(self, *a): pass
        s = _Server(Page); self.addCleanup(s.close)
        port = s.srv.server_port
        # the proxy answers on its own threads, which private_origin() does not reach
        with patch.object(netsafe, "is_exempt", lambda host, port=None: host == "page.example.org"), \
                patch("socket.getaddrinfo", return_value=_info("127.0.0.1")), netsafe.SafeProxy() as p:
            ok = self._raw(p, f"GET http://page.example.org:{port}/ HTTP/1.1\r\nHost: page.example.org\r\n\r\n".encode())
            blocked = self._raw(p, f"GET http://127.0.0.1:{port}/ HTTP/1.1\r\nHost: x\r\n\r\n".encode())
        self.assertTrue(ok.startswith(b"HTTP/1.0 200") or ok.startswith(b"HTTP/1.1 200"), ok[:40])
        self.assertTrue(ok.endswith(b"ok"))
        self.assertTrue(blocked.startswith(b"HTTP/1.1 403"))

    def test_upstream_proxy_gets_credentials_but_client_never_sees_them(self):
        seen = {}

        class Up(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen["auth"] = self.headers.get("Proxy-Authorization")
                seen["line"] = self.requestline
                self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"up")
            def log_message(self, *a): pass
        up = _Server(Up); self.addCleanup(up.close)
        upstream = f"http://user:pa55@127.0.0.1:{up.srv.server_port}"
        real = socket.getaddrinfo
        fake = lambda host, *a, **k: _info(PUBLIC_IP) if host == "news.example.ru" else real(host, *a, **k)
        with patch("socket.getaddrinfo", side_effect=fake), netsafe.SafeProxy(upstream=upstream) as p:
            self.assertNotIn("pa55", p.url)
            resp = self._raw(p, b"GET http://news.example.ru/a?b=1 HTTP/1.1\r\nHost: news.example.ru\r\n\r\n")
        self.assertTrue(resp.endswith(b"up"))
        self.assertEqual(seen["line"], f"GET http://{PUBLIC_IP}:80/a?b=1 HTTP/1.1")  # pinned to the validated address
        import base64
        self.assertEqual(seen["auth"], "Basic " + base64.b64encode(b"user:pa55").decode())

    def test_byte_budget_stops_a_download(self):
        class Big(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            def do_GET(self):
                self.send_response(200); self.end_headers()
                try:
                    for _ in range(200):
                        self.wfile.write(b"x" * 65536)
                except OSError:
                    pass
            def log_message(self, *a): pass
        s = _Server(Big); self.addCleanup(s.close)
        port = s.srv.server_port
        # the proxy answers on its own threads, which private_origin() does not reach
        with patch.object(netsafe, "is_exempt", lambda host, port=None: host == "big.example.org"), \
                patch("socket.getaddrinfo", return_value=_info("127.0.0.1")), netsafe.SafeProxy(max_bytes=1_000_000) as p:
            data = self._raw(p, f"GET http://big.example.org:{port}/ HTTP/1.1\r\nHost: big.example.org\r\n\r\n".encode())
        self.assertLess(len(data), 2_000_000)


if __name__ == "__main__":
    unittest.main()
