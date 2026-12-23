"""Network safety helpers for the WebPreview bot.

Everything that fetches an address chosen by a chat user goes through here:

* ``url_host``: the one reading of a URL's host, used for checks and for choosing a proxy.
* ``ip_is_blocked`` / ``static_host_blocked``: which destinations are never allowed
  (private, loopback, link-local, CGNAT 100.64.0.0/10, Docker and every other non-global range,
  IPv4-mapped / NAT64 / 6to4 forms of those).
* ``safe_create_connection`` and ``SafeHTTPHandler`` / ``SafeHTTPSHandler``: resolve the host
  once, validate every address and connect to the validated IP (no second lookup, so DNS
  rebinding cannot swap the address). A DNS error blocks the request (fail closed). TLS still
  uses the original host name for SNI and certificate checks.
* ``read_limited``: read a response body with a byte cap and a wall-clock deadline.
* ``ProxyHTTPHandler`` / ``ProxyHTTPSHandler``: for requests through a configured proxy; the
  host is resolved and validated here and the proxy is asked to CONNECT to that address.
* ``SafeProxy``: a tiny local forward proxy (CONNECT and plain HTTP GET) that applies the
  same rules; used for the monolith subprocess, which fetches page assets by itself.
"""
import base64
import contextlib
import http.client
import ipaddress
import logging
import re
import select
import socket
import socketserver
import threading
import time
import urllib.parse
import urllib.request
import weakref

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
    "::/96", "::ffff:0:0:0/96", "::1/128", "64:ff9b:1::/48", "100::/64", "2001::/23", "2001:db8::/32",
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


# One host and port that may be on a private address on purpose, e.g. an OGInstagram instance run
# as a container next to the bot. Allowed per thread and only for the duration of a block, so that
# only the requests made for that service can use it.
_allowed = threading.local()


@contextlib.contextmanager
def private_origin(host: str, port: int):
    """with netsafe.private_origin(host, port): direct connections of this thread may reach it."""
    old = getattr(_allowed, "origin", None)
    _allowed.origin = (host.lower().rstrip("."), port)
    try:
        yield
    finally:
        _allowed.origin = old


def is_exempt(host: str, port: int | None = None) -> bool:
    origin = getattr(_allowed, "origin", None)
    return origin is not None and origin == ((host or "").lower().rstrip("."), port)


_STATIC_BAD_HOSTS = ("localhost", "example", "example.com", "example.org", "example.net", "example.edu")
_LOCAL_SUFFIXES = (".local", ".lan", ".home", ".internal", ".onion", ".test", ".invalid", ".localhost",
                   ".localdomain", ".corp", ".intranet", ".private", ".home.arpa")


def static_host_blocked(host: str | None, block_example: bool = True, port: int | None = None) -> bool:
    """Checks that need no DNS: literal IPs, local-looking names, single-label names."""
    if not host:
        return True
    host = host.lower().rstrip(".")
    if is_exempt(host, port):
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


def url_host(url: str) -> str | None:
    """Host of an http(s) URL (lowercase, no port, brackets or trailing dot), or None for a URL
    the bot does not accept: another scheme, user:password@, a backslash, an encoded or control
    character in the host part, a bad port."""
    if any(c in url for c in "\t\r\n"):
        return None
    try:
        u = urllib.parse.urlsplit(url.strip())
        netloc = u.netloc
        if u.scheme not in ("http", "https") or "@" in netloc or "%" in netloc or "\\" in netloc:
            return None
        if any(c.isspace() or c < " " or c == "\x7f" for c in netloc):
            return None
        if ("[" in netloc or "]" in netloc) and not re.fullmatch(r"\[[^\[\]]+\](:\d*)?", netloc):
            return None
        u.port  # raises ValueError for a bad port
    except ValueError:
        return None
    return (u.hostname or "").rstrip(".") or None


# DNS ---------------------------------------------------------------------------------------

DNS_TIMEOUT = 5.0
_DNS_CACHE_TTL = 60.0
_DNS_NEG_TTL = 30.0
_dns_cache: dict[tuple[str, int], tuple[float, list]] = {}
_dns_neg: dict[tuple[str, int], float] = {}
_dns_cache_lock = threading.Lock()
_dns_slots = threading.BoundedSemaphore(32)  # lookups in flight (a stuck lookup keeps its slot until it ends)
dns_lookups = 0  # counter used by the load tests


def _getaddrinfo(host, port):
    return socket.getaddrinfo(host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)


def _lookup_with_timeout(host, port, timeout):
    if not _dns_slots.acquire(blocking=False):
        raise BlockedAddressError("DNS busy")
    box = {}
    done = threading.Event()

    def run():
        try:
            box["r"] = _getaddrinfo(host, port)
        except BaseException as e:  # noqa: BLE001
            box["e"] = e
        finally:
            _dns_slots.release()
            done.set()
    threading.Thread(target=run, name="dns", daemon=True).start()
    if not done.wait(timeout):
        raise BlockedAddressError(f"DNS timeout for {host}")
    if "e" in box:
        raise BlockedAddressError(f"DNS error for {host}: {box['e']}")
    return box["r"]


def resolve_public(host: str, port: int, timeout: float = DNS_TIMEOUT, allow_private: bool = True) -> list[tuple]:
    """Resolve host once and return [(family, ip_str)] with every address validated.

    Raises BlockedAddressError if the name is blocked, does not resolve, resolves to nothing
    allowed, or resolves to even one blocked address (a mixed answer is a rebinding signal).
    allow_private=False ignores private_origin().
    """
    global dns_lookups
    host = host.strip("[]").rstrip(".")
    exempt = allow_private and is_exempt(host, port)
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        literal = None
    if literal is not None:
        if not exempt and ip_is_blocked(literal):
            raise BlockedAddressError(f"blocked address {literal}")
        return [(socket.AF_INET6 if literal.version == 6 else socket.AF_INET, str(literal))]
    if not exempt and static_host_blocked(host, block_example=False):  # example.* is only a heuristic of the early URL check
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
        if now - _dns_neg.get(key, -1e9) < _DNS_NEG_TTL:
            raise BlockedAddressError(f"DNS failed recently for {ascii_host}")
    dns_lookups += 1
    try:
        infos = _lookup_with_timeout(ascii_host, port, timeout)
    except BlockedAddressError:
        with _dns_cache_lock:
            if len(_dns_neg) > 512:
                _dns_neg.clear()
            _dns_neg[key] = now
        raise
    out = []
    for family, _t, _p, _c, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0].split("%", 1)[0])
        if not exempt and ip_is_blocked(ip):
            raise BlockedAddressError(f"{ascii_host} resolves to a blocked address")
        out.append((family, sockaddr[0]))
    if not out:
        raise BlockedAddressError(f"no address for {ascii_host}")
    if not exempt:  # the cache serves every caller: only validated addresses go in
        with _dns_cache_lock:
            if len(_dns_cache) > 512:
                _dns_cache.clear()
            _dns_cache[key] = (now, out)
    return list(out)


def clear_dns_cache():
    with _dns_cache_lock:
        _dns_cache.clear()
        _dns_neg.clear()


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


def checked_address(host: str, port: int) -> str:
    """One validated address of host, IPv4 first (a proxy may have no IPv6 route). A proxy is never
    asked for a private address, private_origin() or not."""
    addrs = resolve_public(host, port, allow_private=False)
    return next((ip for family, ip in addrs if family == socket.AF_INET), addrs[0][1])


def safe_create_connection(address, timeout=None, source_address=None):
    """Drop-in for socket.create_connection used by the HTTP(S) connection classes."""
    host, port = address
    return connect_validated(host, port, timeout, source_address)


# Wall-clock limits on sockets ----------------------------------------------------------------
# urllib's timeout is per socket read, so a server that sends one byte at a time can hold a
# request in connect, TLS or the header phase forever. Every socket opened here is registered with
# a deadline and a reaper thread shuts it down when the deadline passes.
HEADER_DEADLINE = 20.0   # seconds from connect start until the response headers are complete
TOTAL_DEADLINE = 90.0    # seconds from connect start until the socket is closed, whatever happens
_limits = threading.local()
_registry: dict[int, tuple] = {}
_registry_lock = threading.Lock()
_reaper_started = False
reaped = 0  # counter used by the tests


class limits:
    """with netsafe.limits(header=10, total=200): ... sets the deadlines for sockets opened by this thread."""
    def __init__(self, header=None, total=None):
        self.header, self.total = header, total

    def __enter__(self):
        self._old = (getattr(_limits, "header", None), getattr(_limits, "total", None))
        _limits.header, _limits.total = self.header, self.total

    def __exit__(self, *exc):
        _limits.header, _limits.total = self._old


def _register(sock, deadline):
    global _reaper_started
    with _registry_lock:
        _registry[id(sock)] = (weakref.ref(sock), deadline)
        if not _reaper_started:
            _reaper_started = True
            threading.Thread(target=_reaper, name="socket-reaper", daemon=True).start()


def _unregister(sock):
    with _registry_lock:
        _registry.pop(id(sock), None)


def _reaper():
    global reaped
    while True:
        time.sleep(0.5)
        now = time.monotonic()
        victims = []
        with _registry_lock:
            for key, (ref, deadline) in list(_registry.items()):
                sock = ref()
                if sock is None:
                    del _registry[key]
                elif deadline <= now:
                    del _registry[key]
                    victims.append(sock)
        for sock in victims:
            reaped += 1
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _deadlines():
    start = time.monotonic()
    header = getattr(_limits, "header", None) or HEADER_DEADLINE
    total = getattr(_limits, "total", None) or TOTAL_DEADLINE
    return start, start + header, start + max(total, header)


def deadline_create_connection(address, timeout=None, source_address=None):
    """socket.create_connection that also registers the wall-clock deadlines (no address check:
    used for the configured upstream proxies)."""
    kw = {} if timeout is None else {"timeout": timeout}
    sock = socket.create_connection(address, source_address=source_address, **kw)
    _register(sock, _deadlines()[1])
    return sock


def _make_connection_classes(create):
    class Conn(http.client.HTTPConnection):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._create_connection = create
            self._total_deadline = None

        def connect(self):
            start, header_dl, total_dl = _deadlines()
            self._total_deadline = total_dl
            super().connect()
            if self.sock is not None:
                _register(self.sock, header_dl)

        def getresponse(self):
            resp = super().getresponse()
            if self.sock is not None and self._total_deadline is not None:
                _register(self.sock, self._total_deadline)  # headers are in: the body gets the total limit
            return resp

        def close(self):
            if self.sock is not None:
                _unregister(self.sock)
            super().close()

    class SConn(http.client.HTTPSConnection):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._create_connection = create
            self._total_deadline = None

        def connect(self):
            start, header_dl, total_dl = _deadlines()
            self._total_deadline = total_dl
            http.client.HTTPConnection.connect(self)  # TCP (validated) and, for proxies, CONNECT
            raw = self.sock
            server_hostname = self._tunnel_host or self.host
            # Handshake after registering the wrapped socket, so a stalled handshake is covered too
            self.sock = self._context.wrap_socket(raw, server_hostname=server_hostname, do_handshake_on_connect=False)
            _register(self.sock, header_dl)
            self.sock.do_handshake()

        def getresponse(self):
            resp = http.client.HTTPSConnection.getresponse(self)
            if self.sock is not None and self._total_deadline is not None:
                _register(self.sock, self._total_deadline)
            return resp

        def close(self):
            if self.sock is not None:
                _unregister(self.sock)
            super().close()
    return Conn, SConn


SafeHTTPConnection, SafeHTTPSConnection = _make_connection_classes(safe_create_connection)
DeadlineHTTPConnection, DeadlineHTTPSConnection = _make_connection_classes(deadline_create_connection)


class _TunnelToCheckedAddress:
    """For a connection to a configured proxy: CONNECT names the validated address of the target, so
    the proxy does not look the name up. TLS (SNI, certificate) and the Host header keep the name."""

    def connect(self):
        if not self._tunnel_host:
            raise BlockedAddressError("a proxy is used through CONNECT only")
        # before the connection to the proxy is opened (cached, so the early URL check is not repeated)
        self._checked = checked_address(self._tunnel_host, self._tunnel_port)
        super().connect()

    def _tunnel(self):
        name, headers = self._tunnel_host, self._tunnel_headers
        address = f"[{self._checked}]" if ":" in self._checked else self._checked
        self._tunnel_host = address
        if "Host" in headers:  # Python 3.12+ adds it to CONNECT
            self._tunnel_headers = {**headers, "Host": f"{address}:{self._tunnel_port}"}
        try:
            super()._tunnel()
        finally:
            self._tunnel_host, self._tunnel_headers = name, headers


class PinnedHTTPConnection(_TunnelToCheckedAddress, DeadlineHTTPConnection):
    pass


class PinnedHTTPSConnection(_TunnelToCheckedAddress, DeadlineHTTPSConnection):
    pass


class SafeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(SafeHTTPConnection, req)


class SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(SafeHTTPSConnection, req, context=self._context)


def _tunnel_plain_request(req):
    """Turn the "GET http://name/..." that ProxyHandler prepares for a plain http request into a
    tunneled request like an https one: CONNECT, then "GET /..." with Host: name."""
    host = url_host(req.full_url)
    if not host:
        raise BlockedAddressError("URL not accepted")
    u = urllib.parse.urlsplit(req.full_url)
    req._tunnel_host = f"[{host}]:{u.port or 80}" if ":" in host else f"{host}:{u.port or 80}"
    req.selector = (u.path or "/") + (("?" + u.query) if u.query else "")


class ProxyHTTPHandler(urllib.request.HTTPHandler):
    """For openers with a ProxyHandler. A request it did not proxy (no_proxy) is checked like a direct one."""
    def http_open(self, req):
        if req.has_proxy():
            _tunnel_plain_request(req)
        return self.do_open(PinnedHTTPConnection if req._tunnel_host else SafeHTTPConnection, req)


class ProxyHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        if req.has_proxy():  # a plain http URL and an https:// proxy setting
            _tunnel_plain_request(req)
            return self.do_open(PinnedHTTPConnection, req)
        return self.do_open(PinnedHTTPSConnection if req._tunnel_host else SafeHTTPSConnection, req,
                            context=self._context)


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


def iter_chunks(response, max_bytes: int, deadline: float | None = None, chunk: int = 64 * 1024):
    """Yield body chunks (read1 based, deadline checked between them). Raises ResponseTooLarge / DeadlineExceeded."""
    real = isinstance(response, http.client.HTTPResponse)
    reader = response.read1 if real else response.read
    total = 0
    while True:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DeadlineExceeded("download took too long")
            _shrink_socket_timeout(response, remaining)
        part = reader(chunk)
        if not part:
            return
        total += len(part)
        if total > max_bytes:
            raise ResponseTooLarge(f"body exceeds the {max_bytes} byte limit")
        yield part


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


def _closing_head(buf: bytes) -> tuple[bytes, bytes | None]:
    """Mark the response head in buf "Connection: close", so the client opens a new connection for its
    next request. Returns (bytes to send now, bytes of an unfinished head or None once it is done)."""
    out = b""
    while True:
        block, sep, rest = buf.partition(b"\r\n\r\n")
        if not sep:
            return (out + buf, None) if len(buf) > 65536 else (out, buf)
        lines = block.split(b"\r\n")
        status = lines[0].split(b" ")
        if len(status) > 1 and status[1].startswith(b"1") and status[1] != b"101":  # interim, e.g. 103
            out, buf = out + block + sep, rest
            continue
        kept = [ln for ln in lines[1:]
                if ln.split(b":", 1)[0].strip().lower() not in (b"connection", b"keep-alive", b"proxy-connection")]
        return out + b"\r\n".join([lines[0], *kept, b"Connection: close"]) + sep + rest, None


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
                        remote, ip = self._open_remote(host, port)
                        if srv.upstream:
                            # tell the upstream the validated address, not the name: it cannot resolve it differently
                            self._upstream_connect(remote, ip, port)
                        client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                        if leftover:
                            remote.sendall(leftover)
                    elif method in ("GET", "HEAD"):
                        u = urllib.parse.urlsplit(target)
                        if u.scheme != "http" or not u.hostname:
                            raise BlockedAddressError("only absolute http:// URLs are proxied")
                        host, port = u.hostname, u.port or 80
                        remote, ip = self._open_remote(host, port)
                        path = (u.path or "/") + (("?" + u.query) if u.query else "")
                        ip_host = f"[{ip}]" if ":" in ip else ip
                        req_target = f"http://{ip_host}:{port}{path}" if srv.upstream else path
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
                # A tunnel goes to one checked address. A plain request is forwarded alone: a further one on
                # this connection would be read by the other side without any check.
                self._relay(client, remote, one_response=method != "CONNECT")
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
            return socket.create_connection((u.hostname, u.port or 8080), timeout=10), addrs[0][1]
        last = None
        for family, ip in addrs:
            try:
                s = socket.socket(family, socket.SOCK_STREAM)
                s.settimeout(10)
                s.connect((ip, port))
                return s, ip
            except OSError as e:
                last = e
                s.close()
        raise last or OSError("connect failed")

    def _upstream_connect(self, remote, host, port):
        srv = self.server
        auth = srv.upstream_auth_header()
        hp = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        remote.sendall(f"CONNECT {hp} HTTP/1.1\r\nHost: {hp}\r\n{auth}\r\n\r\n".encode("latin-1"))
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

    def _relay(self, a, b, one_response: bool = False):
        """Relay between the client a and the other side b. With one_response only b is relayed, and
        anything more from the client ends the connection."""
        srv = self.server
        a.settimeout(None)
        b.settimeout(None)
        socks = [a, b]
        idle = 30
        head = b"" if one_response else None  # the response head while it is incomplete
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
                if one_response and s is a:
                    return
                if not data:
                    if head:
                        with contextlib.suppress(OSError):
                            a.sendall(head)
                    return
                with srv.lock:
                    srv.relayed += len(data)
                    over = srv.relayed > srv.max_bytes
                if over:
                    return
                if head is not None:
                    data, head = _closing_head(head + data)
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
