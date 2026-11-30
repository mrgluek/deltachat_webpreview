"""Network safety helpers for the WebPreview bot.

Everything that fetches an address chosen by a chat user goes through here:

* ``ip_is_blocked`` / ``static_host_blocked``: which destinations are never allowed
  (private, loopback, link-local, CGNAT 100.64.0.0/10, Docker and every other non-global range,
  IPv4-mapped / NAT64 / 6to4 forms of those).
* ``safe_create_connection`` and ``SafeHTTPHandler`` / ``SafeHTTPSHandler``: resolve the host
  once, validate every address and connect to the validated IP (no second lookup, so DNS
  rebinding cannot swap the address). A DNS error blocks the request (fail closed). TLS still
  uses the original host name for SNI and certificate checks.
* ``read_limited``: read a response body with a byte cap and a wall-clock deadline.
* ``SafeProxy``: a tiny local forward proxy (CONNECT and plain HTTP GET) that applies the
  same rules; used for the monolith subprocess, which fetches page assets by itself.
"""
import base64
import http.client
import ipaddress
import logging
import select
import socket
import socketserver
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout

logger = logging.getLogger("webpreview_bot")


class BlockedAddressError(OSError):
    """The destination is not a public internet address (or could not be verified)."""


class ResponseTooLarge(OSError):
    """A response body went over the byte cap."""


class DeadlineExceeded(OSError):
    """A response was not finished before the total deadline."""


_BLOCKED_NETS = [ipaddress.ip_network(n) for n in (
    # IPv4
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16",
    "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    # IPv6
    "::/128", "::1/128", "64:ff9b:1::/48", "100::/64", "2001::/23", "2001:db8::/32",
    "2002::/16", "3fff::/20", "fc00::/7", "fe80::/10", "fec0::/10", "ff00::/8",
)]


def _embedded_v4(ip):
    """IPv4 address hidden inside an IPv6 one (mapped, NAT64), or None."""
    if ip.version != 6:
        return None
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip in ipaddress.ip_network("64:ff9b::/96"):
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def ip_is_blocked(ip) -> bool:
    """True for every address that is not a normal public internet address."""
    if isinstance(ip, str):
        try:
            ip = ipaddress.ip_address(ip.strip("[]").split("%", 1)[0])
        except ValueError:
            return True
    inner = _embedded_v4(ip)
    if inner is not None:
        return ip_is_blocked(inner)
    if not ip.is_global:
        return True
    return any(ip in net for net in _BLOCKED_NETS if net.version == ip.version)


# Hosts (and their subdomains) that may resolve to private addresses on purpose, e.g. an
# OGInstagram instance run as a container next to the bot. Set from the environment by bot.py.
EXEMPT_HOSTS: set[str] = set()


def is_exempt(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == h or host.endswith("." + h) for h in EXEMPT_HOSTS)


_STATIC_BAD_HOSTS = ("localhost", "example", "example.com", "example.org", "example.net", "example.edu")
_LOCAL_SUFFIXES = (".local", ".lan", ".home", ".internal", ".onion", ".test", ".invalid", ".localhost",
                   ".localdomain", ".corp", ".intranet", ".private", ".home.arpa")


def static_host_blocked(host: str | None, block_example: bool = True) -> bool:
    """Checks that need no DNS: literal IPs, local-looking names, single-label names."""
    if not host:
        return True
    host = host.lower().rstrip(".")
    if is_exempt(host):
        return False
    if (block_example and host in _STATIC_BAD_HOSTS) or host in ("localhost",) or host.endswith(_LOCAL_SUFFIXES):
        return True
    bare = host.strip("[]")
    try:
        ip = ipaddress.ip_address(bare.split("%", 1)[0])
    except ValueError:
        # Names that look like numbers ("2130706433", "0x7f.1") are parsed by some resolvers
        # as IP addresses: refuse anything with no letters besides hex prefixes.
        if "." not in host:
            return True
        labels = host.split(".")
        if all(l.isdigit() or l.lower().startswith("0x") for l in labels):
            return True
        return False
    return ip_is_blocked(ip)


# DNS ---------------------------------------------------------------------------------------

_dns_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="dns")
DNS_TIMEOUT = 5.0
_DNS_CACHE_TTL = 60.0
_dns_cache: dict[tuple[str, int], tuple[float, list]] = {}
_dns_cache_lock = threading.Lock()
dns_lookups = 0  # counter used by the load tests


def _getaddrinfo(host, port):
    return socket.getaddrinfo(host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)


def resolve_public(host: str, port: int, timeout: float = DNS_TIMEOUT) -> list[tuple]:
    """Resolve host once and return [(family, ip_str)] with every address validated.

    Raises BlockedAddressError if the name is blocked, does not resolve, resolves to nothing
    allowed, or resolves to even one blocked address (a mixed answer is a rebinding signal).
    """
    global dns_lookups
    host = host.strip("[]").rstrip(".")
    exempt = is_exempt(host)
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        literal = None
    if literal is not None:
        if not exempt and ip_is_blocked(literal):
            raise BlockedAddressError(f"blocked address {literal}")
        return [(socket.AF_INET6 if literal.version == 6 else socket.AF_INET, str(literal))]
    if static_host_blocked(host):
        raise BlockedAddressError(f"blocked host {host}")
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError as e:
        raise BlockedAddressError(f"invalid host name: {e}")
    key = (ascii_host, port)
    now = time.monotonic()
    with _dns_cache_lock:
        hit = _dns_cache.get(key)
        if hit and now - hit[0] < _DNS_CACHE_TTL:
            return list(hit[1])
    dns_lookups += 1
    fut = _dns_pool.submit(_getaddrinfo, ascii_host, port)
    try:
        infos = fut.result(timeout=timeout)
    except FutureTimeout:
        raise BlockedAddressError(f"DNS timeout for {ascii_host}")
    except OSError as e:
        raise BlockedAddressError(f"DNS error for {ascii_host}: {e}")
    out = []
    for family, _t, _p, _c, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0].split("%", 1)[0])
        if not exempt and ip_is_blocked(ip):
            raise BlockedAddressError(f"{ascii_host} resolves to a blocked address")
        out.append((family, sockaddr[0]))
    if not out:
        raise BlockedAddressError(f"no address for {ascii_host}")
    with _dns_cache_lock:
        if len(_dns_cache) > 512:
            _dns_cache.clear()
        _dns_cache[key] = (now, out)
    return list(out)


def clear_dns_cache():
    with _dns_cache_lock:
        _dns_cache.clear()


def connect_validated(host: str, port: int, timeout=None, source_address=None) -> socket.socket:
    """Open a TCP connection to a validated address of host (no second lookup)."""
    addrs = resolve_public(host, port)
    last_err = None
    for family, ip in addrs:
        sock = None
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
            if timeout is not None and timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect((ip, port))
            return sock
        except OSError as e:
            last_err = e
            if sock is not None:
                sock.close()
    raise last_err or BlockedAddressError(f"cannot connect to {host}")


def safe_create_connection(address, timeout=None, source_address=None):
    """Drop-in for socket.create_connection used by the HTTP(S) connection classes."""
    host, port = address
    return connect_validated(host, port, timeout, source_address)


class SafeHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = safe_create_connection


class SafeHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = safe_create_connection


class SafeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(SafeHTTPConnection, req)


class SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(SafeHTTPSConnection, req, context=self._context)


# Bodies ------------------------------------------------------------------------------------

def read_limited(response, max_bytes: int, deadline: float | None = None, chunk: int = 64 * 1024,
                 strict: bool = True) -> bytes:
    """Read at most max_bytes from a response, giving up at the monotonic time `deadline`.

    strict=True raises ResponseTooLarge when the body is longer than max_bytes (or the
    declared Content-Length is); strict=False returns the first max_bytes (for previews that
    only need the head of a page). A passed deadline always raises DeadlineExceeded.
    """
    try:
        declared = int(response.headers.get("Content-Length", "") or -1)
    except (ValueError, AttributeError):
        declared = -1
    if strict and declared > max_bytes:
        raise ResponseTooLarge(f"body of {declared} bytes exceeds the {max_bytes} byte limit")
    buf = bytearray()
    real = isinstance(response, http.client.HTTPResponse)
    # read1 returns after one socket read, so the deadline is checked every few KB even when a
    # server trickles bytes; read(n) on a buffered stream would wait for n bytes first.
    reader = response.read1 if real else response.read
    while len(buf) <= max_bytes:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DeadlineExceeded("download took too long")
            _shrink_socket_timeout(response, remaining)
        want = min(chunk, max_bytes + 1 - len(buf))
        part = reader(want)
        if not part:
            break
        buf += part
        if not real and len(part) < want:
            break  # file-like objects (and test doubles) give a short read only at the end
    if len(buf) > max_bytes:
        if strict:
            raise ResponseTooLarge(f"body exceeds the {max_bytes} byte limit")
        del buf[max_bytes:]
    return bytes(buf)


def _shrink_socket_timeout(response, remaining: float):
    """Best effort: make the next blocking read wait no longer than the time left."""
    try:
        sock = response.fp.raw._sock
        cur = sock.gettimeout()
        want = max(0.5, remaining)
        if cur is None or cur > want:
            sock.settimeout(want)
    except Exception:
        pass


# Local filtering forward proxy (for monolith) ------------------------------------------------

def _split_hostport(target: str, default_port: int):
    if target.startswith("["):
        host, _, rest = target[1:].partition("]")
        port = int(rest[1:]) if rest.startswith(":") and rest[1:] else default_port
        return host, port
    if target.count(":") == 1:
        host, port = target.split(":")
        return host, int(port) if port else default_port
    return target, default_port


class _ProxyHandler(socketserver.BaseRequestHandler):
    def handle(self):
        srv = self.server
        client = self.request
        remote = None
        try:
            if not srv.slots.acquire(blocking=False):
                client.sendall(b"HTTP/1.1 503 Busy\r\nConnection: close\r\n\r\n")
                return
            try:
                client.settimeout(10)
                head = b""
                while b"\r\n\r\n" not in head:
                    data = client.recv(8192)
                    if not data:
                        return
                    head += data
                    if len(head) > 65536:
                        client.sendall(b"HTTP/1.1 431 Too Large\r\nConnection: close\r\n\r\n")
                        return
                header_block, _, leftover = head.partition(b"\r\n\r\n")
                lines = header_block.decode("latin-1").split("\r\n")
                parts = lines[0].split(" ")
                if len(parts) != 3:
                    client.sendall(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                    return
                method, target, _version = parts
                try:
                    if method == "CONNECT":
                        host, port = _split_hostport(target, 443)
                        remote = self._open_remote(host, port)
                        if srv.upstream:
                            self._upstream_connect(remote, host, port)
                        client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                        if leftover:
                            remote.sendall(leftover)
                    elif method in ("GET", "HEAD"):
                        u = urllib.parse.urlsplit(target)
                        if u.scheme != "http" or not u.hostname:
                            raise BlockedAddressError("only absolute http:// URLs are proxied")
                        host, port = u.hostname, u.port or 80
                        remote = self._open_remote(host, port)
                        path = (u.path or "/") + (("?" + u.query) if u.query else "")
                        req_target = target if srv.upstream else path
                        out = [f"{method} {req_target} HTTP/1.1"]
                        for ln in lines[1:]:
                            name = ln.split(":", 1)[0].strip().lower()
                            if name in ("proxy-connection", "connection", "proxy-authorization", "keep-alive"):
                                continue
                            out.append(ln)
                        out.append("Connection: close")
                        if srv.upstream:
                            out.append(srv.upstream_auth_header())
                        remote.sendall(("\r\n".join(x for x in out if x) + "\r\n\r\n").encode("latin-1"))
                    else:
                        client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\nConnection: close\r\n\r\n")
                        return
                except BlockedAddressError as e:
                    logger.warning(f"Proxy blocked {target[:200]}: {e}")
                    client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                    return
                except (OSError, ValueError) as e:
                    client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                    return
                self._relay(client, remote)
            finally:
                srv.slots.release()
        except OSError:
            pass
        finally:
            if remote is not None:
                try:
                    remote.close()
                except OSError:
                    pass

    def _open_remote(self, host, port):
        srv = self.server
        # The destination is validated here in both modes. Without an upstream proxy we also
        # connect to exactly the validated address; with one, the upstream resolves again.
        addrs = resolve_public(host, port)
        if srv.upstream:
            u = urllib.parse.urlsplit(srv.upstream)
            return socket.create_connection((u.hostname, u.port or 8080), timeout=10)
        last = None
        for family, ip in addrs:
            try:
                s = socket.socket(family, socket.SOCK_STREAM)
                s.settimeout(10)
                s.connect((ip, port))
                return s
            except OSError as e:
                last = e
                s.close()
        raise last or OSError("connect failed")

    def _upstream_connect(self, remote, host, port):
        srv = self.server
        auth = srv.upstream_auth_header()
        remote.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n{auth}\r\n\r\n".encode("latin-1"))
        remote.settimeout(15)
        resp = b""
        while b"\r\n\r\n" not in resp:
            d = remote.recv(4096)
            if not d:
                raise OSError("upstream closed")
            resp += d
            if len(resp) > 65536:
                raise OSError("upstream response too large")
        status = resp.split(b"\r\n", 1)[0].split(b" ")
        if len(status) < 2 or status[1] != b"200":
            raise OSError("upstream refused CONNECT")

    def _relay(self, a, b):
        srv = self.server
        a.settimeout(None)
        b.settimeout(None)
        socks = [a, b]
        idle = 30
        while True:
            left = srv.deadline - time.monotonic()
            if left <= 0:
                return
            r, _, _ = select.select(socks, [], [], min(idle, left))
            if not r:
                return
            for s in r:
                try:
                    data = s.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                with srv.lock:
                    srv.relayed += len(data)
                    over = srv.relayed > srv.max_bytes
                if over:
                    return
                try:
                    (b if s is a else a).sendall(data)
                except OSError:
                    return


class SafeProxy(socketserver.ThreadingTCPServer):
    """Per-job local proxy: use as a context manager, point http(s)_proxy at ``self.url``."""
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, upstream: str | None = None, max_bytes: int = 64 * 1024 * 1024,
                 lifetime: float = 90.0, max_conns: int = 16):
        super().__init__(("127.0.0.1", 0), _ProxyHandler)
        self.upstream = upstream or None
        self.max_bytes = max_bytes
        self.deadline = time.monotonic() + lifetime
        self.slots = threading.BoundedSemaphore(max_conns)
        self.lock = threading.Lock()
        self.relayed = 0
        self._thread = None

    def upstream_auth_header(self) -> str:
        u = urllib.parse.urlsplit(self.upstream or "")
        if u.username is None:
            return ""
        cred = f"{urllib.parse.unquote(u.username)}:{urllib.parse.unquote(u.password or '')}"
        return "Proxy-Authorization: Basic " + base64.b64encode(cred.encode()).decode()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def __enter__(self):
        self._thread = threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.shutdown()
        self.server_close()
        return False
