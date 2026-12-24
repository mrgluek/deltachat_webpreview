"""The local proxy for monolith: a plain request is one request, answered on one connection."""
import socket
import threading
import unittest
from unittest.mock import patch

import netsafe

PUBLIC_IP = "93.184.216.34"
_REAL_GETADDRINFO = socket.getaddrinfo


def _getaddrinfo(host, port, *a, **k):
    if host.endswith(".example.ru"):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port))]
    return _REAL_GETADDRINFO(host, port, *a, **k)


class KeepAliveUpstream:
    """An upstream proxy that ignores "Connection: close" and reads whatever else arrives."""

    def __init__(self, response):
        self.received = b""
        self.done = threading.Event()
        self.response = response
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        conn, _ = self.sock.accept()
        conn.settimeout(3)
        answered = False
        try:
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                self.received += data
                if not answered and b"\r\n\r\n" in self.received:
                    answered = True
                    for part in self.response:
                        conn.sendall(part)
        except OSError:
            pass
        finally:
            conn.close()
            self.done.set()


class PlainRequests(unittest.TestCase):
    def setUp(self):
        netsafe.clear_dns_cache()
        self.addCleanup(netsafe.clear_dns_cache)

    def _exchange(self, response, pipelined=b""):
        upstream = KeepAliveUpstream(response)
        self.addCleanup(upstream.sock.close)
        second = b"GET http://other.example.ru/2 HTTP/1.1\r\nHost: other.example.ru\r\n\r\n"
        with patch("socket.getaddrinfo", side_effect=_getaddrinfo), netsafe.SafeProxy(upstream=upstream.url) as p:
            with socket.create_connection(("127.0.0.1", p.server_address[1]), timeout=5) as client:
                client.sendall(b"GET http://news.example.ru/1 HTTP/1.1\r\nHost: news.example.ru\r\n\r\n" + pipelined)
                got = b""
                while b"first" not in got:
                    got += client.recv(4096)
                try:
                    client.sendall(second)
                    while client.recv(4096):
                        pass
                except OSError:
                    pass
            self.assertTrue(upstream.done.wait(5))
        return got, upstream.received

    def test_only_the_first_request_goes_out_and_the_client_is_told_to_close(self):
        response = [b"HTTP/1.1 200 OK\r\nContent-Le", b"ngth: 5\r\nConnection: keep-alive\r\nKeep-Alive: timeout=5\r\n\r\nfirst"]
        got, received = self._exchange(response)
        self.assertEqual(received.count(b"HTTP/1.1"), 1, received)
        self.assertNotIn(b"other.example.ru", received)
        head = got.split(b"\r\n\r\n")[0].lower().split(b"\r\n")
        self.assertIn(b"connection: close", head)
        self.assertNotIn(b"connection: keep-alive", head)
        self.assertNotIn(b"keep-alive: timeout=5", head)
        self.assertIn(b"content-length: 5", head)
        self.assertTrue(got.endswith(b"\r\n\r\nfirst"))


if __name__ == "__main__":
    unittest.main()
