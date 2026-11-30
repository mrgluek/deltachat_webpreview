"""Before/after load numbers for the handler paths. Not a unit test (no test_ prefix).

Run from a checkout:  python tests/load_measure.py
Run the same script in an older checkout to compare (it only uses names that exist in 2.32.6).
It drives bot.on_new_message with a fake RPC and a fresh database and counts, per message:
RPC calls, database connections, DNS lookups and network calls on the event thread, and CPU time.
"""
import collections
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import types
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
tmpdb = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
os.environ["DB_PATH"] = tmpdb

import bot
import database
from tests.fakes import FakeBot, Msg, Event

database.DB_PATH = tmpdb
database.init_db()


class NoThread:
    """Handlers start worker threads; here they are not run, so only the event thread's own cost is measured."""
    def __init__(self, *a, **k): pass
    def start(self): pass


def conn_counter():
    counts = {"n": 0}
    orig = database._connect

    def counting(*a, **k):
        counts["n"] += 1
        return orig(*a, **k)
    database._connect = counting
    return counts, lambda: setattr(database, "_connect", orig)


def reset():
    bot._processed_msg_ids.clear()
    bot._user_rate_limits.clear()
    for name in ("_forget_admin_cache", "_forget_chat_bots"):
        if hasattr(bot, name):
            getattr(bot, name)()


def link_messages(n_messages=1000, chats=200, big_chat_members=500, avg_members=20):
    """A day-like burst: 1000 link messages over 200 chats (one of 500 members), 2 messages per user."""
    reset()
    b = FakeBot(members=avg_members)
    big = FakeBot(members=avg_members)
    members = {c: avg_members for c in range(2, 2 + chats)}
    members[2] = big_chat_members

    orig_answer = b.rpc._answer

    def answer(name, args, kwargs):
        if name == "get_chat_contacts":
            return [1] + list(range(10, 10 + members.get(args[1], avg_members)))
        return orig_answer(name, args, kwargs)
    b.rpc._answer = answer

    dns = collections.Counter()
    net = collections.Counter()
    conns, undo = conn_counter()
    database.set_greeted(1) if hasattr(database, "set_greeted") else None

    def fake_dns(host, *a, **k):
        dns[host] += 1
        return [(2, 1, 6, "", ("93.184.216.34", 80))]

    def fake_urlopen(*a, **k):
        net["urlopen"] += 1
        raise OSError("measurement: no network")

    cpu0 = time.process_time()
    wall0 = time.perf_counter()
    with patch("threading.Thread", NoThread), patch("socket.getaddrinfo", side_effect=fake_dns), \
            patch.object(bot, "_urlopen", side_effect=fake_urlopen), patch.object(bot, "dc_accid", 1):
        for i in range(n_messages):
            chat = 2 + (i % chats)
            text = f"look https://site{i % 50}.example.org/article/{i}"
            bot.on_new_message(b, 1, Event(Msg(text, chat_id=chat, from_id=1000 + (i // 2), msg_id=i + 1)))
    cpu = time.process_time() - cpu0
    wall = time.perf_counter() - wall0
    undo()
    return {
        "messages": n_messages,
        "rpc_calls_total": b.rpc.total(),
        "rpc_calls_per_message": round(b.rpc.total() / n_messages, 2),
        "rpc_breakdown": dict(b.rpc.calls),
        "db_connections_total": conns["n"],
        "db_connections_per_message": round(conns["n"] / n_messages, 2),
        "dns_lookups_on_event_thread": sum(dns.values()),
        "network_calls_on_event_thread": net["urlopen"],
        "cpu_ms_per_message": round(cpu * 1000 / n_messages, 3),
        "wall_ms_per_message": round(wall * 1000 / n_messages, 3),
    }


def big_group_per_link(members=500, links=20):
    reset()
    b = FakeBot(members=members)
    with patch("threading.Thread", NoThread), patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 80))]), \
            patch.object(bot, "dc_accid", 1):
        database.set_greeted(1) if hasattr(database, "set_greeted") else None
        for i in range(links):
            bot.on_new_message(b, 1, Event(Msg(f"https://s{i}.example.org/x", chat_id=2, from_id=5000 + i, msg_id=90000 + i)))
    return {"members": members, "links": links, "rpc_calls_total": b.rpc.total(), "rpc_calls_per_link": round(b.rpc.total() / links, 1)}


def direct_image_on_event_thread():
    """Does a direct image link download on the event thread?"""
    reset()
    b = FakeBot(members=5, private_chats={1})
    seen = {"download_inline": 0}
    main = threading.current_thread()

    def fake_dl(url, chat_id):
        if threading.current_thread() is main:
            seen["download_inline"] += 1
        return False, "measurement", ""
    with patch("threading.Thread", NoThread), patch.object(bot, "_download_and_compress_image", side_effect=fake_dl), \
            patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 80))]), patch.object(bot, "dc_accid", 1):
        database.set_greeted(100) if hasattr(database, "set_greeted") else database.set_config("greeted_100", "1")
        bot.on_new_message(b, 1, Event(Msg("https://img.example.org/a.png", chat_id=1, from_id=100, msg_id=777001)))
    return {"image_download_on_event_thread": seen["download_inline"]}


def rate_limit_and_admin():
    reset()
    b = FakeBot()
    conns, undo = conn_counter()
    for uid in range(2000, 3000):
        bot._is_rate_limited(b, 1, uid)
    out = {"rate_limit_1000_users_rpc": b.rpc.total(), "rate_limit_1000_users_db_connections": conns["n"]}
    b2 = FakeBot()
    database.set_admin_fingerprint("DEC0E8D11FC4686F2C715C56F8C9AD699BC19AD8")
    conns["n"] = 0
    for _ in range(1000):
        bot._is_dc_admin(b2, 1, 77)
    out["admin_check_1000_calls_rpc"] = b2.rpc.total()
    out["admin_check_1000_calls_db_connections"] = conns["n"]
    undo()
    return out


def body_caps():
    """Bytes read from a hostile server that streams 300 MB (page and image fetch)."""
    class Stream:
        def __init__(self): self.sent = 0; self.headers = {"Content-Type": "text/html"}; self.status = 200
        def read(self, n=-1):
            if n is None or n < 0:
                n = 300 * 1024 * 1024 - self.sent
            n = max(0, min(n, 300 * 1024 * 1024 - self.sent))
            self.sent += n
            return b"<p>x</p>" * (n // 8) + b"x" * (n % 8)
        def __enter__(self): return self
        def __exit__(self, *a): return False
    out = {}
    s = Stream()
    with patch.object(bot, "_urlopen", return_value=s):
        bot._download_page_html("https://news.example.org/")
    out["page_bytes_read_of_300MB_stream"] = s.sent
    s = Stream(); s.headers = {"Content-Type": "image/png"}
    with patch.object(bot, "_urlopen", return_value=s):
        bot._download_image_bytes("https://img.example.org/a.png")
    out["image_bytes_read_of_300MB_stream"] = s.sent
    return out


def hash_collisions():
    """11 URLs whose hash starts with the same 8 hex digits (found offline in the attack): does the 11th insert return?"""
    result = {}
    code = r'''
import os, sys, tempfile, hashlib
sys.path.insert(0, %r)
os.environ["DB_PATH"] = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
import database
class Fixed:
    def __init__(self, data=b""): pass
    def hexdigest(self): return "deadbeef" + "0" * 56
hashlib.md5 = Fixed
hashlib.sha256 = Fixed
for i in range(12):
    try:
        database.get_or_create_url_hash("https://c.example.org/%%d" %% i)
    except RuntimeError:
        print("gave up cleanly at url", i); break
else:
    print("all 12 stored")
''' % ROOT
    import subprocess
    t0 = time.monotonic()
    try:
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=10)
        result["colliding_urls_outcome"] = (r.stdout.strip() or r.stderr.strip()[-200:]) + f" ({time.monotonic() - t0:.2f}s)"
    except subprocess.TimeoutExpired:
        result["colliding_urls_outcome"] = "NEVER RETURNS (killed after 10 s; holds the global database lock)"
    return result


if __name__ == "__main__":
    out = {"version": getattr(bot, "VERSION", "?")}
    out["link_messages"] = link_messages()
    out["group_of_500"] = big_group_per_link()
    out["direct_image"] = direct_image_on_event_thread()
    out["rate_limit_admin"] = rate_limit_and_admin()
    out["body_caps"] = body_caps()
    out["hash_collisions"] = hash_collisions()
    print(json.dumps(out, indent=2))
