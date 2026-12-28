import asyncio
import collections
from datetime import datetime, timezone
import http.client
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import contextlib
import urllib
import urllib.request
import urllib.parse
import urllib.error
import hashlib
import hmac
import ipaddress
import socket

from deltachat2 import events, MsgData
from deltachat2 import EventType
from deltachat2.events import RawEvent
from deltabot_cli import BotCli

# Databases, account keys and cache files are for the bot's own user. Set before `database` creates
# its file; the core's RPC server inherits it.
os.umask(0o077)

import database
import dc_fingerprint
import netsafe
import transports_view
import xposts
from bs4 import BeautifulSoup
from readability import Document
from PIL import Image
import io
import itertools
import base64

try:
    import lxml
    BS_PARSER = "lxml"
except ImportError:
    BS_PARSER = "html.parser"


logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("webpreview_bot")

dc_cli = BotCli("webpreview")

# Global references
dc_bot_instance = None
dc_accid = None

# Delta Chat constants
DC_CONTACT_ID_SELF = 1

# Rate limiting: {from_id: last_request_timestamp}
_user_rate_limits: dict[int, float] = {}
_rate_limit_lock = threading.Lock()
RATE_LIMIT_SECONDS = 15

# A fixed token for /initadmin (at least 8 characters). Empty: a random one is made and logged.
ADMIN_INIT_TOKEN = os.environ.get("ADMIN_INIT_TOKEN", "").strip()
ADMIN_INIT_TOKEN_MIN_CHARS = 8

# Cache settings
CACHE_DIR = os.path.join("data", "cache")
os.makedirs(CACHE_DIR, exist_ok=True)
CACHE_MAX_AGE = 86400  # 24 hours
 
VERSION = "2.36.0"
STANDARD_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
BOT_USER_AGENT = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
NON_MOZILLA_USER_AGENT = "AppleWebKit/605.1.15 (KHTML, like Gecko) Safari/605.1.15 deltachat-webpreview/1.0"

# KaraKeep integration (opt-in via env)
KARAKEEP_URL = os.environ.get("KARAKEEP_URL", "").rstrip("/")
KARAKEEP_API_KEY = os.environ.get("KARAKEEP_API_KEY", "")
KARAKEEP_TAGS = [t.strip() for t in os.environ.get("KARAKEEP_TAGS", "").split(",") if t.strip()]

# Archive.today mirrors & proxy (fallback/concurrent archiving)
ARCHIVE_TODAY_DEFAULT_MIRRORS = [
    "https://archive.ph",
    "https://archive.is",
    "https://archive.today",
    "https://archive.li",
    "https://archive.vn",
    "https://archive.md",
]
_raw_archive_today_mirrors = os.environ.get("ARCHIVE_TODAY_MIRRORS", "")
ARCHIVE_TODAY_MIRRORS = [
    m.strip().rstrip("/") for m in _raw_archive_today_mirrors.split(",") if m.strip()
] if _raw_archive_today_mirrors else ARCHIVE_TODAY_DEFAULT_MIRRORS
ARCHIVE_TODAY_PROXY_URL = os.environ.get("ARCHIVE_TODAY_PROXY_URL", "").strip()

# Internet Archive SPN2 API keys (opt-in via env, https://archive.org/account/s3.php)
WAYBACK_ACCESS_KEY = os.environ.get("WAYBACK_ACCESS_KEY", "").strip()
WAYBACK_SECRET_KEY = os.environ.get("WAYBACK_SECRET_KEY", "").strip()

# Jina AI key (opt-in via env)
JINA_API_KEY = os.environ.get("JINA_API_KEY", "").strip()
JINA_PROXY_URL = os.environ.get("JINA_PROXY_URL", "").strip()
# Jina is paid per token: daily budgets (0 = no limit) so that one user cannot drain the balance
JINA_DAILY_LIMIT = int(os.environ.get("JINA_DAILY_LIMIT", "") or 400)
JINA_USER_DAILY_LIMIT = int(os.environ.get("JINA_USER_DAILY_LIMIT", "") or 40)
# Optional proxy for the pages Jina itself crawls (sent as X-Proxy-Url). PROXY_URL is never sent to Jina.
JINA_CRAWL_PROXY_URL = os.environ.get("JINA_CRAWL_PROXY_URL", "").strip()
# Seconds one Jina Reader request may take (Jina crawling through a proxy can need ~20 s)
JINA_TIMEOUT_DEFAULT = 45.0
JINA_TIMEOUT_MAX = 120.0


def _parse_jina_timeout(raw) -> float:
    """JINA_TIMEOUT_SECONDS: a positive finite number, clamped to JINA_TIMEOUT_MAX; anything else gives the default."""
    try:
        value = float(str(raw or "").strip())
    except ValueError:
        return JINA_TIMEOUT_DEFAULT
    if not (value > 0) or value == float("inf"):
        return JINA_TIMEOUT_DEFAULT
    return min(value, JINA_TIMEOUT_MAX)


JINA_TIMEOUT_SECONDS = _parse_jina_timeout(os.environ.get("JINA_TIMEOUT_SECONDS"))
# At most this many Jina Reader requests run at once (all users, all paths), so a burst of slow calls
# cannot fill the worker pools shared with other chats' previews
JINA_MAX_CONCURRENT_DEFAULT = 2
JINA_MAX_CONCURRENT_MAX = 4


def _parse_jina_max_concurrent(raw) -> int:
    """JINA_MAX_CONCURRENT: an integer, clamped to 1..4; anything else gives the default."""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return JINA_MAX_CONCURRENT_DEFAULT
    return max(1, min(JINA_MAX_CONCURRENT_MAX, value))


JINA_MAX_CONCURRENT = _parse_jina_max_concurrent(os.environ.get("JINA_MAX_CONCURRENT"))
_jina_slots = threading.BoundedSemaphore(JINA_MAX_CONCURRENT)
# A call waits this long for a free Jina slot, then fails at once (the user can retry). 0 = do not wait.
JINA_QUEUE_WAIT_DEFAULT = 5.0


def _parse_jina_queue_wait(raw, timeout: float | None = None) -> float:
    """JINA_QUEUE_WAIT_SECONDS: 0..JINA_TIMEOUT_SECONDS; a bad, non-finite or negative value gives the default,
    too large is clamped."""
    limit = JINA_TIMEOUT_SECONDS if timeout is None else timeout
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return min(JINA_QUEUE_WAIT_DEFAULT, limit)
    if value != value or value in (float("inf"), float("-inf")) or value < 0:
        return min(JINA_QUEUE_WAIT_DEFAULT, limit)
    return min(value, limit)


JINA_QUEUE_WAIT_SECONDS = _parse_jina_queue_wait(os.environ.get("JINA_QUEUE_WAIT_SECONDS"))
JINA_BALANCE_ALERT_INTERVAL = 86400  # At most one private warning per day, across restarts
_jina_balance_alert_lock = threading.Lock()
_jina_balance_check_lock = threading.Lock()
_jina_balance_last_check = None
_jina_balance_value = None  # last balance the hourly check saw
JINA_LOW_BALANCE_THRESHOLD = 1_000_000
JINA_BALANCE_CHECK_INTERVAL = 3600

# Gemini AI key & fallback models (opt-in via env)
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip().strip("'\"")
# Optional paid key used only by /google (Gemini with Google Search); everything else stays on GEMINI_API_KEY
GEMINI_SEARCH_API_KEY = os.environ.get("GEMINI_SEARCH_API_KEY", "").strip().strip("'\"")
# key tag -> time until which that key is not tried (credits depleted or key rejected)
_GEMINI_KEY_BACKOFF: dict[str, float] = {}
_SEARCH_KEY_TAG = "search:"
# A grounded answer needs a search round, so /google gets more time than the other AI commands
GEMINI_SEARCH_TIME_BUDGET = 45.0
# PDF and video requests (up to 14 MB, processed by the model) get a longer budget too
GEMINI_HEAVY_TIME_BUDGET = 90.0
_raw_models = os.environ.get("GEMINI_MODELS") or os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen,gemini-3.8-flash,gemini-3.7-flash,gemini-3.6-flash,gemini-3.5-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemma-4-31b-it,gemma-4-26b-a4b-it")
GEMINI_MODELS = [m.strip().strip("'\"").removeprefix("models/").strip("/") for m in _raw_models.split(",") if m.strip()]
if not GEMINI_MODELS:
    GEMINI_MODELS = ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemma-4-31b-it", "gemma-4-26b-a4b-it"]
GEMINI_MODEL = GEMINI_MODELS[0]
_GEMINI_MODEL_COOLDOWNS: dict[str, float] = {}

def _env_int(name: str, default: int, low: int, high: int) -> int:
    """Integer setting from the environment, clamped to [low, high]; the default if unset or not a number."""
    try:
        return max(low, min(high, int(os.environ.get(name, "") or default)))
    except ValueError:
        return default

def _env_bool(name: str, default: bool) -> bool:
    """A yes/no setting; anything that is neither keeps the default."""
    raw = os.environ.get(name, "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


# /archive and /previewjs: keep the saved page from loading its parts from the internet when it is
# opened, and keep or drop its JavaScript.
ARCHIVE_ISOLATE = _env_bool("ARCHIVE_ISOLATE", True)
ARCHIVE_JAVASCRIPT = _env_bool("ARCHIVE_JAVASCRIPT", True)

# /ai limits: characters of article/quoted text sent as context, and the Gemini output cap
# (thinking models spend part of it on reasoning, so very low values give empty answers)
AI_CONTEXT_CHARS = _env_int("AI_CONTEXT_CHARS", 16000, 1000, 200000)
AI_MAX_OUTPUT_TOKENS = _env_int("AI_MAX_OUTPUT_TOKENS", 4096, 512, 16384)
# Output limits of the other requests (thinking models spend part of the limit on reasoning, so keep headroom: Gemini 4 Hydrogen
# averaged about 700 answer + 1200 thinking tokens per request in google_usage) and the page text a summary may read
AI_SUMMARY_TOKENS = _env_int("AI_SUMMARY_TOKENS", 4096, 512, 16384)              # /tldr full summaries and voice-message summaries
AI_SHORT_SUMMARY_TOKENS = _env_int("AI_SHORT_SUMMARY_TOKENS", 2048, 512, 16384)  # the one-paragraph TL;DR in previews
AI_SUMMARY_CONTEXT_CHARS = _env_int("AI_SUMMARY_CONTEXT_CHARS", 20000, 1000, 200000)
# A cut-off answer (finish reason MAX_TOKENS / length) or an empty one (reasoning ate the limit) is retried once per request
# with twice the limit, at most this many tokens
AI_RETRY_MAX_TOKENS = _env_int("AI_RETRY_MAX_TOKENS", 16384, 1024, 65536)
# Optional reasoning depth for Gemini answers other than /google: minimal, low, medium, high (empty = the model's default)
_raw_ai_think = (os.environ.get("AI_THINKING", "") or "").strip().lower()
AI_THINKING = _raw_ai_think if _raw_ai_think in ("minimal", "low", "medium", "high") else ""
# How long and how deep /ai and /google answers are; this sentence goes into the prompt as is
_DEFAULT_AI_ANSWER_STYLE = (
    "Match the answer to the question. For a simple or factual question, answer directly in a word, a number or one or two sentences, "
    "with no filler or background nobody asked for. For a complex question, give a reasoned answer: the key considerations "
    "and steps of the reasoning, then the conclusion, using as much space as it really needs but staying focused. "
    "The whole answer must stay under about 2800 characters and 30 lines, because longer chat messages get cut off."
)
AI_ANSWER_STYLE = " ".join((os.environ.get("AI_ANSWER_STYLE", "") or "").split())[:1500] or _DEFAULT_AI_ANSWER_STYLE

# /google cost controls (it runs on the paid key): reasoning depth, answer cache, and usage limits
_raw_think = (os.environ.get("GEMINI_SEARCH_THINKING", "low") or "").strip().lower()
GEMINI_SEARCH_THINKING = _raw_think if _raw_think in ("minimal", "low", "medium", "high") else ("low" if _raw_think else "")
# Models /google tries, in order (empty = the same chain as everything else, minus Gemma which cannot search)
GEMINI_SEARCH_MODELS = [m.strip().strip("'\"").removeprefix("models/").strip("/")
                        for m in (os.environ.get("GEMINI_SEARCH_MODELS", "") or "").split(",") if m.strip()]
GOOGLE_CACHE_MINUTES = _env_int("GOOGLE_CACHE_MINUTES", 60, 0, 1440)
GOOGLE_DAILY_LIMIT = _env_int("GOOGLE_DAILY_LIMIT", 100, 0, 100000)        # all users together, 0 = no limit
GOOGLE_USER_DAILY_LIMIT = _env_int("GOOGLE_USER_DAILY_LIMIT", 10, 0, 10000)  # per user (the admin is exempt), 0 = no limit
# AI requests that reach a provider (/ai, /tldr, preview summaries; cached answers are free) per 24 hours.
# The admin is exempt from both, 0 = no limit.
AI_DAILY_LIMIT = _env_int("AI_DAILY_LIMIT", 300, 0, 100000)            # all users together
AI_USER_DAILY_LIMIT = _env_int("AI_USER_DAILY_LIMIT", 50, 0, 10000)    # per user
_google_cache: dict[str, tuple[float, "AIText"]] = {}
_google_user_calls: dict[int, list[float]] = {}
_google_lock = threading.Lock()

# Optional built-in Gemini tools for /ai only (all off by default; switch on one at a time)
_GEMINI_TOOL_NAMES = ("google_search", "url_context", "code_execution")
GEMINI_TOOLS = []
for _t in (os.environ.get("GEMINI_TOOLS", "") or "").split(","):
    _t = _t.strip().strip("'\"").lower()
    if _t in _GEMINI_TOOL_NAMES and _t not in GEMINI_TOOLS:
        GEMINI_TOOLS.append(_t)
    elif _t:
        logging.getLogger("webpreview_bot").warning(f"Ignoring unknown GEMINI_TOOLS entry '{_t}' (allowed: {', '.join(_GEMINI_TOOL_NAMES)})")
# model -> time until which tools are skipped for it (the model or the API key rejected them)
_GEMINI_TOOLS_BACKOFF: dict[str, float] = {}

# Total seconds the whole Gemini chain may spend before handing over to OpenRouter
GEMINI_TIME_BUDGET = float(os.environ.get("GEMINI_TIME_BUDGET", "30") or 30)
# Consecutive Gemini timeouts that mean Google is overloaded, so the rest of the chain is skipped
GEMINI_MAX_TIMEOUTS = 2

# AI_CHAIN: one ordered list of "provider:model" steps (providers: gemini, openrouter; mixing and repeating are allowed),
# e.g. "openrouter:anthropic/claude-haiku-5.5,gemini:gemini-4-hydrogen,openrouter:qwen/qwen3.8-27b:free".
# Empty = the old behaviour: every model of GEMINI_MODELS, then every model of OPENROUTER_MODELS.
# /google (Google Search) never uses it: it has its own key, its own models and no fallback.
_AI_CHAIN_PROVIDERS = ("gemini", "openrouter")

def _parse_ai_chain(raw: str) -> list[tuple[str, str]]:
    steps: list[tuple[str, str]] = []
    for item in (raw or "").split(","):
        item = item.strip().strip("'\"")
        if not item:
            continue
        provider, sep, model = item.partition(":")  # the model may contain ":" (e.g. ":free")
        provider = provider.strip().lower()
        model = model.strip()
        if provider == "gemini":
            model = model.removeprefix("models/").strip("/")
        if not sep or provider not in _AI_CHAIN_PROVIDERS or not model:
            logging.getLogger("webpreview_bot").warning(
                f"Ignoring invalid AI_CHAIN entry '{item[:80]}' (expected provider:model, provider one of {', '.join(_AI_CHAIN_PROVIDERS)})")
            continue
        steps.append((provider, model))
    return steps

AI_CHAIN = _parse_ai_chain(os.environ.get("AI_CHAIN", ""))
# Cooldown of a failed model in chain mode: overload (5xx) is short, a timeout or a rate limit is longer
AI_COOLDOWN_5XX = 90
AI_COOLDOWN_TIMEOUT = 300
AI_COOLDOWN_RATE_LIMIT = 3600

# OpenRouter fallback (opt-in via env), queried after all Gemini models fail
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip().strip("'\"")
_DEFAULT_OPENROUTER_MODELS = "nvidia/nemotron-3-ultra-550b-a55b:free,nvidia/nemotron-3-super-120b-a12b:free,qwen/qwen3.8-27b:free,google/gemma-4-31b-it:free,dots-studio/dots-3-note-preview:free,openrouter/free"
OPENROUTER_MODELS = [m.strip().strip("'\"") for m in (os.environ.get("OPENROUTER_MODELS") or _DEFAULT_OPENROUTER_MODELS).split(",") if m.strip()]
# Total seconds the OpenRouter fallback chain may spend
OPENROUTER_TIME_BUDGET = _env_int("OPENROUTER_TIME_BUDGET", 60, 5, 600)
# Extra tokens added to every OpenRouter request on top of the answer limit, for models that reason before answering
OPENROUTER_EXTRA_TOKENS = _env_int("OPENROUTER_EXTRA_TOKENS", 2048, 0, 16384)
_OPENROUTER_COOLDOWNS: dict[str, float] = {}
# openrouter/free can route to moderation classifiers that answer "User Safety: safe" instead of the question
_OPENROUTER_REJECT_MODEL_RE = re.compile(r"safety|guard", re.IGNORECASE)

def _ai_available() -> bool:
    return bool(GEMINI_API_KEY or OPENROUTER_API_KEY)

# OGInstagram embed proxy settings (opt-in via env, https://github.com/seirenkr/OGInstagram)
OGINSTAGRAM_HOST = os.environ.get("OGINSTAGRAM_HOST", "oginstagram.com").strip().rstrip("/")
# Only a host the operator named explicitly may skip the private-address checks (it can be a
# container on the Docker network); the built-in default is public and gets no exemption.
_OGINSTAGRAM_HOST_EXPLICIT = bool(os.environ.get("OGINSTAGRAM_HOST", "").strip())
if not OGINSTAGRAM_HOST:
    OGINSTAGRAM_HOST = "oginstagram.com"

# Proxy settings (opt-in via env)
PROXY_URL = (os.environ.get("PROXY_URL") or os.environ.get("RU_PROXY", "")).strip()
INSTAGRAM_PROXY_URL = os.environ.get("INSTAGRAM_PROXY_URL", "").strip()

def _normalize_proxy_domains(raw_domains_str: str) -> list[str]:
    """Parse comma-separated proxy domains, automatically expanding IDNA punycode and unicode variants."""
    domains = []
    for item in raw_domains_str.split(","):
        d = item.strip().lower()
        if not d:
            continue
        if d not in domains:
            domains.append(d)
        # Add punycode representation for internationalized domains (e.g. .рф -> .xn--p1ai)
        try:
            idna_d = d.encode("idna").decode("ascii")
            if idna_d not in domains:
                domains.append(idna_d)
        except Exception:
            pass
        # Add unicode representation if input was already punycode (e.g. .xn--p1ai -> .рф)
        if "xn--" in d:
            try:
                unicode_d = d.encode("ascii").decode("idna")
                if unicode_d not in domains:
                    domains.append(unicode_d)
            except Exception:
                pass
    return domains

PROXY_DOMAINS = _normalize_proxy_domains(os.environ.get("PROXY_DOMAINS", ".ru"))

# Characters that are never legitimate at the end of a URL when extracted from
# natural-language text.  We also handle unbalanced parentheses separately below.
_URL_TRAILING_JUNK = set('.,;:!?"\'\u00ab\u00bb\u2018\u2019\u201c\u201d\u2039\u203a\u300c\u300d')

def _strip_url_trailing_junk(url: str) -> str:
    """
    Remove trailing punctuation that is never part of a URL when the URL is
    embedded in natural-language text:
      - Standard ASCII junk: . , ; : ! ? " '
      - Unicode quotation marks: « » " " ' ' ‹ ›
      - Unbalanced closing parentheses/brackets ) ] }
    Balanced parentheses inside the path (e.g. Wikipedia) are preserved.
    """
    while url:
        ch = url[-1]
        if ch in _URL_TRAILING_JUNK:
            url = url[:-1]
            continue
        # Strip unbalanced closing bracket/paren/brace
        pairs = {'(': ')', '[': ']', '{': '}'}
        matched = False
        for open_ch, close_ch in pairs.items():
            if ch == close_ch and url.count(open_ch) < url.count(close_ch):
                url = url[:-1]
                matched = True
                break
        if not matched:
            break
    return url


def _clean_url_params(url: str) -> str:
    """
    Remove ad and metric parameters from URL query string.
    Removes parameters like: ysclid=, utm_*, fbclid=, gclid=, gclsrc=, dclid=, srsltid=, etc.
    """
    try:
        parsed = urllib.parse.urlparse(url)
        if not parsed.query:
            return url
        
        # Parse query parameters
        query_params = urllib.parse.parse_qs(parsed.query)
        
        # Parse query parameters
        query_params = urllib.parse.parse_qs(parsed.query)
        
        # Parameters to remove
        params_to_remove = []
        for param in query_params.keys():
            param_lower = param.lower()
            # Remove utm_* parameters
            if param_lower.startswith('utm_'):
                params_to_remove.append(param)
            # Remove yandex metrica
            elif param_lower in ('ysclid', 'ym_retargeting', 'yz_referer'):
                params_to_remove.append(param)
            # Remove Facebook click ID
            elif param_lower in ('fbclid', 'fbc'):
                params_to_remove.append(param)
            # Remove Google ads IDs
            elif param_lower in ('gclid', 'gclsrc', 'dclid', 'gbraid', 'wbraid'):
                params_to_remove.append(param)
            # Remove Shopify referral
            elif param_lower == 'srsltid':
                params_to_remove.append(param)
            # Remove referral/referrer parameters
            elif param_lower in ('referral', 'referrer', 'source', 'src'):
                # Only remove if value looks like a tracking ID (not a legitimate source name)
                values = query_params[param]
                if any(v and ('click' in v.lower() or 'track' in v.lower() or 
                             'campaign' in v.lower() or len(v) > 20 for v in values if isinstance(v, str))):
                    params_to_remove.append(param)
            # Remove other common tracking patterns
            elif any(pattern in param_lower for pattern in ['track', 'click', 'campaign', 'medium', 'term']):
                params_to_remove.append(param)
        
        # Rebuild query string without removed parameters
        remaining_params = {k: v for k, v in query_params.items() if k not in params_to_remove}
        new_query = urllib.parse.urlencode(remaining_params, doseq=True)
        
        # Reconstruct URL
        new_parsed = parsed._replace(query=new_query if new_query else '')
        return urllib.parse.urlunparse(new_parsed)
    except Exception:
        # Fallback to original URL if parsing fails
        return url


_USERINFO_IN_TEXT_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)[^\s/?#]*@")


def redact_url(url) -> str:
    """Return url with any user:password@ replaced by ***@, safe for logging.

    Keeps scheme, host, port, path. Never returns the raw userinfo, even for
    unparsable input (falls back to regex scrubbing, then a fixed placeholder).
    """
    text = str(url) if url is not None else ""
    if "@" not in text:
        return text
    try:
        if _USERINFO_IN_TEXT_RE.search(text):
            return _USERINFO_IN_TEXT_RE.sub(r"\1***@", text)
        # userinfo without a scheme, or anything odd: mask everything before the last @
        return "***@" + text.rsplit("@", 1)[1]
    except Exception:
        return "<redacted-url>"


def redact_text(text) -> str:
    """Scrub scheme://user:pass@ occurrences from free text (e.g. exception messages)."""
    try:
        return _USERINFO_IN_TEXT_RE.sub(r"\1***@", str(text))
    except Exception:
        return "<redacted>"


def _should_use_proxy(url: str) -> bool:
    """Return True if the URL should be routed through the proxy."""
    if not PROXY_URL:
        return False
    try:
        domain = netsafe.url_host(url) or ""

        # Jina requests are handled separately via JINA_PROXY_URL, never via PROXY_URL
        if domain == "r.jina.ai":
            return False

        domains_to_check = [domain]
        if "xn--" in domain:
            try:
                unicode_d = domain.encode("ascii").decode("idna")
                if unicode_d not in domains_to_check:
                    domains_to_check.append(unicode_d)
            except Exception:
                pass

        for proxy_domain in PROXY_DOMAINS:
            clean_pd = proxy_domain.lstrip(".")
            for d in domains_to_check:
                if d == clean_pd or d.endswith("." + clean_pd) or d.endswith(proxy_domain):
                    return True
    except Exception:
        pass
    return False

def _instance_base_url(host: str) -> str:
    """Base URL of an Instagram embed host: http for a container name or an explicit port."""
    if host.startswith(("http://", "https://")):
        return host.rstrip("/")
    if ":" in host or host.startswith("localhost") or "." not in host:
        return f"http://{host.rstrip('/')}"
    return f"https://{host.rstrip('/')}"


def _url_origin(url: str) -> tuple[str, int] | None:
    host = netsafe.url_host(url)
    if not host:
        return None
    u = urllib.parse.urlsplit(url.strip())
    return host, u.port or (443 if u.scheme.lower() == "https" else 80)


# X/Twitter posts are read through the FxEmbed API (https://github.com/FxEmbed/FxEmbed): the public one,
# or an own instance named in FXEMBED_API_URL. Empty or one of _SETTING_OFF disables it.
FXEMBED_PUBLIC_API = "https://api.fxtwitter.com"
_SETTING_OFF = ("", "off", "false", "0", "no", "none", "disabled")


def _parse_fxembed_url(raw: str | None) -> str:
    """Base URL of the FxEmbed API from the setting (None = not set), "" for disabled or unusable."""
    value = (FXEMBED_PUBLIC_API if raw is None else raw).strip()
    if value.lower() in _SETTING_OFF:
        return ""
    base = _instance_base_url(value)
    if not netsafe.url_host(base):
        logger.warning("FXEMBED_API_URL is not a usable http(s) address: X posts are handled as ordinary pages")
        return ""
    return base


FXEMBED_API_URL = _parse_fxembed_url(os.environ.get("FXEMBED_API_URL"))


def _fxembed_access():
    """Allow requests to the operator's own FxEmbed instance, which may be on a private address."""
    origin = _url_origin(FXEMBED_API_URL)
    if not origin or origin[0] == "api.fxtwitter.com":
        return contextlib.nullcontext()
    return netsafe.private_origin(*origin)


def _x_post_id(url: str) -> str | None:
    """The post ID if url is an X post the bot reads through FxEmbed."""
    return xposts.post_id(url) if FXEMBED_API_URL else None


def _og_instance_origin() -> tuple[str, int] | None:
    """Host and port of OGINSTAGRAM_HOST when the operator set it (it may be a private container)."""
    if not _OGINSTAGRAM_HOST_EXPLICIT:
        return None
    origin = _url_origin(_instance_base_url(OGINSTAGRAM_HOST))
    # The public default (also what .env.example names) needs no allowance
    return None if not origin or origin[0] == "oginstagram.com" else origin


# Pictures the instance itself named on its own host and port: the only other URLs allowed there.
_instance_images: collections.OrderedDict[str, None] = collections.OrderedDict()
_instance_images_lock = threading.Lock()


def _remember_instance_image(url: str, answered_by: str):
    """Keep a picture URL on the instance, if it is the instance that named it (not a fallback host)."""
    origin = _og_instance_origin()
    if origin and url and _url_origin(answered_by) == origin and _url_origin(url) == origin:
        with _instance_images_lock:
            _instance_images[url] = None
            while len(_instance_images) > 256:
                _instance_images.popitem(last=False)


def _instance_access(url: str, request: bool = False):
    """Allow the configured instance for a request made to it (request=True) or for a picture it named."""
    origin = _og_instance_origin()
    if origin and url and _url_origin(url) == origin:
        with _instance_images_lock:
            known = url in _instance_images
        if request or known:
            return netsafe.private_origin(*origin)
    return contextlib.nullcontext()


def _resolves_privately(host: str, port: int) -> bool:
    try:
        netsafe.resolve_public(host, port, allow_private=False)
    except netsafe.BlockedAddressError:
        return True
    return False


def _is_internal_or_invalid_url(url: str, resolve: bool = True) -> bool:
    """
    True if the URL must not be fetched: invalid, local-looking, a private/loopback/link-local/CGNAT/
    other non-global address, or (with resolve=True) a name that resolves to one or does not resolve.

    resolve=False does no DNS and is the only form allowed on the event thread. Every real
    connection is pinned to a validated address by netsafe anyway, so this is an early, friendly
    refusal and not the security boundary.
    """
    try:
        host = netsafe.url_host(url)
        if not host:
            return True
        parsed = urllib.parse.urlparse(url)
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        if netsafe.static_host_blocked(host, port=port):
            return True
        if resolve:
            try:
                netsafe.resolve_public(host, port)
            except netsafe.BlockedAddressError as e:
                logger.debug(f"Blocked {redact_url(url)}: {e}")
                return True
    except ValueError as e:
        logger.debug(f"Invalid URL hostname syntax {url}: {e}")
        return True
    except Exception as e:
        logger.warning(f"Error checking internal/invalid URL {url}: {e}")
        return True  # Treat as invalid if parsing failed
    return False

class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """
    HTTP redirect handler that validates target redirect locations against SSRF.
    Rejects redirects to private, loopback, or internal networks.
    """
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if fp is not None:
            fp.close()  # its body is not used: urllib would read all of it before following
        if getattr(req, "no_redirect", False) is True:
            return None  # the request fails with this status
        target_url = urllib.parse.urljoin(req.full_url, newurl)
        if _is_internal_or_invalid_url(target_url):
            logger.warning(f"Blocked redirect to internal/invalid URL: {target_url}")
            raise urllib.error.HTTPError(target_url, 403, "Redirect to internal/invalid URL forbidden", headers, fp)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            # urllib copies every header of the old request; what a proxy opener added stays behind
            # (it is added again if the new request goes through a proxy)
            for name, _ in new.header_items():
                if name.lower().startswith("proxy-"):
                    new.remove_header(name)
        return new

# Install SafeRedirectHandler as default global opener for urllib.request.urlopen
urllib.request.install_opener(urllib.request.build_opener(
    SafeRedirectHandler, netsafe.SafeHTTPHandler, netsafe.SafeHTTPSHandler))

def _proxy_opener(proxy_handler):
    """Opener for requests that go through a configured proxy: redirect checks, wall-clock deadlines,
    and CONNECT to the address validated here (see netsafe.ProxyHTTPHandler)."""
    return urllib.request.build_opener(proxy_handler, SafeRedirectHandler,
                                       netsafe.ProxyHTTPHandler, netsafe.ProxyHTTPSHandler)


def _check_proxied_target(url: str):
    """Refuse a target before the proxy is tried (no direct retry either): fail closed on DNS errors.
    The connection through the proxy is checked and pinned again in netsafe, redirects included."""
    if _is_internal_or_invalid_url(url):
        raise urllib.error.URLError(netsafe.BlockedAddressError(f"blocked destination {redact_url(url)}"))


def _copy_req(req_or_url):
    """Create a fresh Request copy without any attached proxy tunneling state."""
    if isinstance(req_or_url, urllib.request.Request):
        copy = urllib.request.Request(
            req_or_url.full_url,
            data=req_or_url.data,
            # the request's own headers only: proxy settings belong to the opener that adds them
            headers={k: v for k, v in req_or_url.header_items() if not k.lower().startswith("proxy-")}
        )
        copy.no_redirect = getattr(req_or_url, "no_redirect", False)
        return copy
    return req_or_url

def _urlopen(req_or_url, timeout=None):
    """
    urlopen wrapper that dynamically routes specific domains through a proxy.
    Falls back to direct connection if the configured proxy fails (e.g. 403, timeout, connection refused).
    Enforces SSRF validation against internal targets on redirects.
    """
    url = req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else req_or_url
    domain = netsafe.url_host(url)
    if not domain:
        raise urllib.error.URLError(netsafe.BlockedAddressError(f"URL not accepted: {redact_url(url)}"))

    # A private OGInstagram instance is reached directly: no proxy is asked for a private address
    port = _url_origin(url)[1]
    if netsafe.is_exempt(domain, port) and _resolves_privately(domain, port):
        return urllib.request.urlopen(req_or_url, timeout=timeout)

    # Jina AI Reader requests
    if domain == "r.jina.ai":
        if JINA_PROXY_URL:
            _check_proxied_target(url)
            logger.info(f"Routing Jina request for {url} through Jina proxy: {redact_url(JINA_PROXY_URL)}")
            proxy_handler = urllib.request.ProxyHandler({'http': JINA_PROXY_URL, 'https': JINA_PROXY_URL})
            opener = _proxy_opener(proxy_handler)
            try:
                return opener.open(req_or_url, timeout=timeout)
            except Exception as e:
                logger.warning(f"Jina proxy {redact_url(JINA_PROXY_URL)} failed for {url}: {redact_text(e)}. Retrying direct connection...")
                return urllib.request.urlopen(_copy_req(req_or_url), timeout=timeout)
        else:
            return urllib.request.urlopen(req_or_url, timeout=timeout)

    # Instagram and gateway requests (opt-in via INSTAGRAM_PROXY_URL)
    if INSTAGRAM_PROXY_URL:
        ig_domains = (
            "instagram.com", "instagr.am", "cdninstagram.com", "fbcdn.net",
            "oginstagram.com", "kkinstagram.com", "vxinstagram.com", "kkclip.com",
            "rapidcdn.app"
        )
        custom_og_host = ""
        if OGINSTAGRAM_HOST:
            try:
                custom_og_host = netsafe.url_host(OGINSTAGRAM_HOST if "://" in OGINSTAGRAM_HOST else f"http://{OGINSTAGRAM_HOST}") or ""
            except Exception:
                pass

        is_ig = any(domain == d or domain.endswith("." + d) for d in ig_domains)
        if not is_ig and custom_og_host and (domain == custom_og_host or domain.endswith("." + custom_og_host)):
            if not (custom_og_host in ("localhost", "127.0.0.1") or "." not in custom_og_host):
                is_ig = True

        if is_ig:
            _check_proxied_target(url)
            logger.info(f"Routing Instagram request for {url} through Instagram proxy: {redact_url(INSTAGRAM_PROXY_URL)}")
            proxy_handler = urllib.request.ProxyHandler({'http': INSTAGRAM_PROXY_URL, 'https': INSTAGRAM_PROXY_URL})
            opener = _proxy_opener(proxy_handler)
            try:
                return opener.open(req_or_url, timeout=timeout)
            except Exception as e:
                logger.warning(f"Instagram proxy {redact_url(INSTAGRAM_PROXY_URL)} failed for {url}: {redact_text(e)}. Retrying direct connection...")
                return urllib.request.urlopen(_copy_req(req_or_url), timeout=timeout)

    # Archive.today and Ghostarchive requests
    archive_domains = ("archive.ph", "archive.is", "archive.today", "archive.li", "archive.vn", "archive.md", "archive.fo", "ghostarchive.org")
    if any(domain == d or domain.endswith("." + d) for d in archive_domains):
        proxy = ARCHIVE_TODAY_PROXY_URL or PROXY_URL
        if proxy:
            _check_proxied_target(url)
            logger.info(f"Routing archive request for {url} through proxy: {redact_url(proxy)}")
            proxy_handler = urllib.request.ProxyHandler({'http': proxy, 'https': proxy})
            opener = _proxy_opener(proxy_handler)
            try:
                return opener.open(req_or_url, timeout=timeout)
            except Exception as e:
                logger.warning(f"Archive proxy {redact_url(proxy)} failed for {url}: {redact_text(e)}. Retrying direct connection...")
                return urllib.request.urlopen(_copy_req(req_or_url), timeout=timeout)

    # Standard requests matching PROXY_DOMAINS
    if _should_use_proxy(url):
        _check_proxied_target(url)
        logger.info(f"Routing request for {url} through proxy: {redact_url(PROXY_URL)}")
        proxy_handler = urllib.request.ProxyHandler({'http': PROXY_URL, 'https': PROXY_URL})
        opener = _proxy_opener(proxy_handler)
        try:
            return opener.open(req_or_url, timeout=timeout)
        except Exception as e:
            logger.warning(f"Proxy {redact_url(PROXY_URL)} failed for {url}: {redact_text(e)}. Retrying direct connection...")
            return urllib.request.urlopen(_copy_req(req_or_url), timeout=timeout)

    return urllib.request.urlopen(req_or_url, timeout=timeout)

# ── Fetch limits (security audit 2.33.0): every body has a byte cap and a total deadline ──
MAX_HTML_BYTES = 2 * 1024 * 1024        # pages for reader mode, /tldr, /ai, captions
MAX_IMAGE_BYTES = 10 * 1024 * 1024      # one image
MAX_API_BYTES = 4 * 1024 * 1024         # JSON answers of Gemini, KaraKeep, Wayback, ...
MAX_PROBE_BYTES = 512 * 1024            # OG / metadata probes (head of a page)
MAX_FXEMBED_BYTES = 1024 * 1024         # one post from the FxEmbed API
FXEMBED_TIMEOUT = 10.0                  # seconds for it, connect to last byte
FETCH_DEADLINE = 20.0                   # seconds for one page or one image, connect to last byte
DOWNLOAD_DEADLINE = 180.0              # seconds for one /download file
# Decoded size guard (decompression bombs) and peak memory per image job: one decoded frame is
# width x height x 4 bytes (RGBA) and the resize path holds a second copy of it. 2.33.0 to 2.33.3
# allowed 40 MP (about 320 MB per job); 20 MP lets 8 jobs share the 2 GB container.
MAX_IMAGE_PIXELS = _env_int("MAX_IMAGE_PIXELS", 20_000_000, 4_000_000, 100_000_000)
MAX_JPEG_SOURCE_PIXELS = 200_000_000    # a JPEG may be this large in the header if draft() can reduce it
# A progressive (or otherwise multi-scan) JPEG is different: the decoder holds every coefficient of the
# full picture, 2 to 8 bytes per pixel, even when draft() reduces the output. So its limit is much lower
# than MAX_JPEG_SOURCE_PIXELS: 25 MP is about 200 MB for one job, and several jobs run at once.
MAX_MULTISCAN_JPEG_PIXELS = _env_int("MAX_PROGRESSIVE_JPEG_PIXELS", 25_000_000, 4_000_000, MAX_JPEG_SOURCE_PIXELS)
MAX_ANIMATION_PIXELS = 200_000_000      # width x height x frames of one animation
MAX_ANIMATION_FRAMES = 60               # more frames than this: only the first frame is kept
# Pillow's WebP encoder takes all frames as a list, so every resized frame is held until the file is
# written. Frames x output width x output height is capped at 20 MP (80 MB as RGBA); a longer or
# larger animation is scaled down to fit, and kept as a still first frame below MIN_ANIMATION_DIM.
MAX_ANIMATION_OUTPUT_PIXELS = 20_000_000
# Source side: GIF/WebP/APNG frames are decoded one at a time (ImageSequence), but the decoder keeps
# the canvas and the previous frame too, and an RGBA resize makes a premultiplied copy: about 5 full
# frames at once. A frame above this size is not animated (still first frame).
MAX_ANIMATION_FRAME_PIXELS = 6_000_000
MIN_ANIMATION_DIM = 240
MAX_INLINE_IMAGES = 30                  # images fetched per generated document
MAX_INLINE_IMAGE_TOTAL = 20 * 1024 * 1024
INLINE_IMAGES_DEADLINE = 60.0
# Pillow raises DecompressionBombError at Image.open() above 2x its limit and only warns below that, so
# its limit follows the setting but must leave room for large JPEGs that draft() can reduce. The
# explicit check in _open_image is what refuses an image.
Image.MAX_IMAGE_PIXELS = max(MAX_IMAGE_PIXELS, MAX_JPEG_SOURCE_PIXELS // 2)


def _deadline(seconds: float = FETCH_DEADLINE) -> float:
    return time.monotonic() + seconds


def _read_body(response, max_bytes: int, deadline: float | None = None, strict: bool = True) -> bytes:
    """Read a response body with a byte cap and a total deadline (see netsafe.read_limited)."""
    return netsafe.read_limited(response, max_bytes, deadline if deadline is not None else _deadline(), strict=strict)


def _read_api(response) -> bytes:
    """Body of a JSON / small text answer from a configured service: capped at MAX_API_BYTES."""
    data = response.read(MAX_API_BYTES + 1)
    if len(data) > MAX_API_BYTES:
        raise netsafe.ResponseTooLarge(f"answer exceeds {MAX_API_BYTES} bytes")
    return data


class ImageRefused(ValueError):
    """An image the bot does not decode: another format, unreadable, or over the pixel limits."""


# Only these are decoded (MPO files are read as JPEG). For them the size in the header is the size the
# decoder works with, which is what the limits are checked against.
_PICTURE_FORMATS = ("JPEG", "PNG", "GIF", "WEBP", "BMP")


def _jpeg_needs_full_buffer(fp) -> bool:
    """True when the decoder has to hold the whole picture at once: a progressive JPEG, or a
    sequential one written as several scans. Read from the marker segments, skipping what libjpeg
    skips; a header that cannot be followed counts as True."""
    fp.seek(0)
    if fp.read(2) != b"\xff\xd8":
        return True
    components = 0
    while True:
        byte = fp.read(1)
        while byte and byte != b"\xff":
            byte = fp.read(1)
        while byte == b"\xff":
            byte = fp.read(1)
        if not byte:
            return True
        marker = byte[0]
        if marker in (0x00, 0x01) or 0xD0 <= marker <= 0xD8:  # no segment follows
            continue
        length = int.from_bytes(fp.read(2), "big")
        if length < 2 or marker in (0xC2, 0xC6, 0xCA, 0xCE):  # progressive start of frame
            return True
        if marker == 0xDA:  # start of the first scan
            scanned = fp.read(1)
            return not scanned or scanned[0] < components
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):  # start of frame
            segment = fp.read(length - 2)
            if len(segment) < 6:
                return True
            components = segment[5]
        else:
            fp.seek(length - 2, 1)


def _open_image(source) -> "Image.Image":
    """Open a picture (bytes or a path) in one of the _PICTURE_FORMATS and refuse one over
    MAX_IMAGE_PIXELS before any pixel is decoded.

    A JPEG over the limit is reduced to 1/2, 1/4 or 1/8 by the decoder (Image.draft) when that gets it
    under the limit; img.original_size then holds the real dimensions. Every other format is refused.
    A multi-scan JPEG over MAX_MULTISCAN_JPEG_PIXELS is refused as well. Refusals raise ImageRefused.
    """
    try:
        img = Image.open(io.BytesIO(source) if isinstance(source, (bytes, bytearray)) else source,
                         formats=_PICTURE_FORMATS)
    except Exception as e:  # another format, broken data, or far over the limit
        raise ImageRefused(f"not a picture the bot decodes: {e}") from e
    try:
        w, h = img.size
        img.original_size = (w, h)
        if w * h > MAX_MULTISCAN_JPEG_PIXELS and img.format in ("JPEG", "MPO"):
            position = img.fp.tell()
            buffered = _jpeg_needs_full_buffer(img.fp)
            img.fp.seek(position)
            if buffered:
                raise ImageRefused(f"progressive image too large to process ({w}x{h} pixels)")
        if w * h > MAX_IMAGE_PIXELS and w * h <= MAX_JPEG_SOURCE_PIXELS and img.format in ("JPEG", "MPO"):
            for scale in (2, 4, 8):
                if -(-w // scale) * -(-h // scale) <= MAX_IMAGE_PIXELS:
                    img.draft(img.mode, (w // scale, h // scale))
                    break  # draft() may pick a smaller scale or none: the size is checked below
        rw, rh = img.size
        if rw * rh > MAX_IMAGE_PIXELS:
            raise ImageRefused(f"image too large to process ({w}x{h} pixels)")
    except Exception:
        img.close()
        raise
    return img


def _karakeep_enabled() -> bool:
    """Return True if KaraKeep integration is configured."""
    return bool(KARAKEEP_URL and KARAKEEP_API_KEY)

def _detect_image_mime(data: bytes, filename: str = "") -> str | None:
    """Detect image MIME type from magic header bytes or file extension."""
    if not data:
        return None
    if data.startswith(b'\xff\xd8\xff'):
        return "image/jpeg"
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return "image/png"
    if data.startswith(b'RIFF') and len(data) >= 12 and data[8:12] == b'WEBP':
        return "image/webp"
    if data.startswith(b'GIF87a') or data.startswith(b'GIF89a'):
        return "image/gif"
    if data.startswith(b'BM'):
        return "image/bmp"

    if filename:
        ext = os.path.splitext(filename)[1].lower()
        if ext in ('.jpg', '.jpeg'):
            return "image/jpeg"
        if ext == '.png':
            return "image/png"
        if ext == '.webp':
            return "image/webp"
        if ext == '.gif':
            return "image/gif"
        if ext in ('.heic', '.heif'):
            return "image/heic"
        if ext == '.bmp':
            return "image/bmp"
    return None

def _detect_audio_mime(data: bytes, filename: str = "", declared_mime: str = "") -> str | None:
    """Detect audio MIME type from magic header bytes, file extension, or declared MIME."""
    if declared_mime:
        dm = declared_mime.lower().strip().split(';')[0].strip()
        if dm in ("audio/ogg", "audio/opus", "application/ogg"):
            return "audio/ogg"
        if dm in ("audio/mp3", "audio/mpeg", "audio/mpg"):
            return "audio/mp3"
        if dm in ("audio/wav", "audio/x-wav", "audio/wave"):
            return "audio/wav"
        if dm in ("audio/aac", "audio/x-aac"):
            return "audio/aac"
        if dm in ("audio/mp4", "audio/m4a", "audio/x-m4a", "audio/x-mp4"):
            return "audio/mp4"
        if dm in ("audio/flac", "audio/x-flac"):
            return "audio/flac"
        if dm in ("audio/webm", "audio/weba"):
            return "audio/webm"
        if dm in ("audio/aiff", "audio/x-aiff"):
            return "audio/aiff"
        if dm.startswith("audio/"):
            return dm

    if data:
        if data.startswith(b'OggS'):
            return "audio/ogg"
        if data.startswith(b'ID3') or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0 and (data[1] & 0x06) != 0):
            return "audio/mp3"
        if data.startswith(b'RIFF') and len(data) >= 12 and data[8:12] == b'WAVE':
            return "audio/wav"
        if data.startswith(b'fLaC'):
            return "audio/flac"
        if len(data) >= 8 and data[4:8] == b'ftyp':
            brand = data[8:12]
            if brand in (b'M4A ', b'M4B ', b'mp41', b'mp42', b'isom', b'dash'):
                return "audio/mp4"
        if len(data) >= 4 and data[:4] == b'\x1a\x45\xdf\xa3':
            return "audio/webm"
        if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xF6) == 0xF0:
            return "audio/aac"

    if filename:
        ext = os.path.splitext(filename)[1].lower()
        if ext in ('.ogg', '.opus', '.oga', '.spx'):
            return "audio/ogg"
        if ext in ('.mp3', '.mp2', '.mp1'):
            return "audio/mp3"
        if ext in ('.m4a', '.mp4a'):
            return "audio/mp4"
        if ext in ('.aac',):
            return "audio/aac"
        if ext in ('.wav', '.wave'):
            return "audio/wav"
        if ext in ('.flac',):
            return "audio/flac"
        if ext in ('.weba',):
            return "audio/webm"
        if ext in ('.aiff', '.aif', '.aifc'):
            return "audio/aiff"
        if ext in ('.wma',):
            return "audio/x-ms-wma"

    return None

MAX_MEDIA_BYTES = 20 * 1024 * 1024  # 20 MB limit
# PDF and video are sent inline (base64, +33%), and Gemini accepts about 20 MB per request in total
MAX_DOC_VIDEO_BYTES = 14 * 1024 * 1024
MEDIA_TOO_LARGE_TEXT = "❌ Media file is too large to process (up to 14 MB for PDF and video, 20 MB for photos and audio)."

# Video types Gemini accepts, by file extension
_VIDEO_EXT_MIME = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mov", ".webm": "video/webm",
    ".mpeg": "video/mpeg", ".mpg": "video/mpeg", ".avi": "video/avi", ".3gp": "video/3gpp",
    ".flv": "video/x-flv", ".wmv": "video/wmv",
}
_VIDEO_DECLARED_MIME = {
    "video/mp4": "video/mp4", "video/quicktime": "video/mov", "video/mov": "video/mov", "video/webm": "video/webm",
    "video/mpeg": "video/mpeg", "video/avi": "video/avi", "video/x-msvideo": "video/avi",
    "video/3gpp": "video/3gpp", "video/x-flv": "video/x-flv", "video/x-ms-wmv": "video/wmv", "video/wmv": "video/wmv",
}

def _detect_pdf_or_video(data: bytes, filename: str = "", declared_mime: str = "") -> tuple[str, str] | None:
    """Returns (mime, media_type) with media_type 'document' for a PDF or 'video' for a video Gemini accepts, else None.
    A PDF is recognised by its header. A video needs an explicit signal (declared video/* type or a video file
    extension), because the byte signature of an MP4 video is the same as an MP4 voice recording."""
    dm = (declared_mime or "").lower().split(";")[0].strip()
    ext = os.path.splitext(filename or "")[1].lower()
    if data and data[:5] == b"%PDF-":
        return "application/pdf", "document"
    if dm == "application/pdf" or (ext == ".pdf" and not data):
        return "application/pdf", "document"
    if dm.startswith("audio/"):
        return None
    if dm in _VIDEO_DECLARED_MIME:
        return _VIDEO_DECLARED_MIME[dm], "video"
    if dm.startswith("video/"):
        return None  # a video type Gemini does not take (for example Matroska)
    if ext in _VIDEO_EXT_MIME:
        return _VIDEO_EXT_MIME[ext], "video"
    return None

def _check_doc_video_size(data: bytes, mtype: str):
    if mtype in ("document", "video") and len(data) > MAX_DOC_VIDEO_BYTES:
        raise MediaTooLargeError(f"PDF or video size ({len(data)} bytes) exceeds the 14 MB limit.")

class MediaTooLargeError(Exception):
    """Raised when an audio or image attachment exceeds the 20 MB limit."""
    pass

def _get_int_field(obj, *keys) -> int | None:
    """Safely extract integer field from object or dict."""
    if not obj:
        return None
    for k in keys:
        val = getattr(obj, k, None) if not isinstance(obj, dict) else obj.get(k)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
        if isinstance(val, str) and val.isdigit():
            return int(val)
    return None

def _download_pending(msg) -> bool:
    """True while the core still has to fetch (part of) the message."""
    raw = getattr(msg, "download_state", None) if not isinstance(msg, dict) else msg.get("download_state")
    return isinstance(raw, str) and raw.lower() in ("available", "inprogress")


def _download_and_read_media_file(bot, accid, msg, timeout: float = 30.0) -> tuple[bytes | None, str | None, str | None]:
    """Ensures a message's attachment (image or audio) is downloaded and reads its bytes.
    Returns: (data, mime, media_type) where media_type is 'image', 'audio', or None.
    Raises MediaTooLargeError if the file exceeds MAX_MEDIA_BYTES (20 MB).
    """
    if not msg:
        return None, None, None

    # Fast size rejection if message already knows file_bytes
    raw_fb = getattr(msg, "file_bytes", None) if not isinstance(msg, dict) else msg.get("file_bytes")
    file_bytes = raw_fb if isinstance(raw_fb, int) and not isinstance(raw_fb, bool) else 0
    if file_bytes > MAX_MEDIA_BYTES:
        raise MediaTooLargeError(f"Attachment size ({file_bytes} bytes) exceeds the 20 MB limit.")

    raw_declared_mime = getattr(msg, "file_mime", None) if not isinstance(msg, dict) else msg.get("file_mime")
    declared_mime = raw_declared_mime if isinstance(raw_declared_mime, str) else ""

    # 1. If file path is already present and exists, read it
    file_path = getattr(msg, "file", None) if not isinstance(msg, dict) else msg.get("file")
    if isinstance(file_path, (str, bytes, os.PathLike)) and os.path.exists(file_path):
        try:
            sz = os.path.getsize(file_path)
            if sz > MAX_MEDIA_BYTES:
                raise MediaTooLargeError(f"Attachment size ({sz} bytes) exceeds the 20 MB limit.")
            with open(file_path, "rb") as f:
                data = f.read(MAX_MEDIA_BYTES + 1)
            if len(data) > MAX_MEDIA_BYTES:
                raise MediaTooLargeError("Attachment size exceeds the 20 MB limit.")

            img_mime = _detect_image_mime(data, str(file_path))
            if img_mime:
                return data, img_mime, "image"
            dv = _detect_pdf_or_video(data, str(file_path), declared_mime)
            if dv:
                _check_doc_video_size(data, dv[1])
                return data, dv[0], dv[1]
            aud_mime = _detect_audio_mime(data, str(file_path), declared_mime=declared_mime)
            if aud_mime:
                return data, aud_mime, "audio"
            if data and not _download_pending(msg):
                return None, None, None  # the whole file is here and is of another type
        except MediaTooLargeError:
            raise
        except Exception as e:
            logger.warning(f"Failed to read media file from message: {e}")

    # 2. Check if we can trigger an on-demand download via RPC
    msg_id = _get_int_field(msg, "id", "message_id", "messageId")
    if not msg_id or not bot or not hasattr(bot, "rpc"):
        return None, None, None

    raw_vt = getattr(msg, "view_type", None) if not isinstance(msg, dict) else msg.get("view_type")
    if isinstance(raw_vt, str):
        view_type = raw_vt.lower()
    elif isinstance(raw_vt, int) and not isinstance(raw_vt, bool):
        view_type = str(raw_vt)
    else:
        view_type = ""

    raw_fn = getattr(msg, "file_name", None) if not isinstance(msg, dict) else msg.get("file_name")
    file_name = raw_fn.lower() if isinstance(raw_fn, str) else ""

    raw_ds = getattr(msg, "download_state", None) if not isinstance(msg, dict) else msg.get("download_state")
    d_state = raw_ds.lower() if isinstance(raw_ds, str) else ""

    has_potential_media = (
        any(t in view_type for t in ("image", "gif", "sticker", "file", "audio", "voice", "2", "3", "4", "5", "40", "50", "51", "60"))
        or any(file_name.endswith(ext) for ext in (
            ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic",
            ".mp3", ".ogg", ".opus", ".m4a", ".aac", ".wav", ".flac", ".weba", ".oga", ".aiff", ".pdf"
        ) + tuple(_VIDEO_EXT_MIME))
        or "video" in view_type
        or file_bytes > 0
        or d_state in ("available", "inprogress")
        or isinstance(file_path, (str, bytes, os.PathLike))
    )

    if not has_potential_media:
        return None, None, None

    try:
        if hasattr(bot.rpc, "download_full_message"):
            bot.rpc.download_full_message(accid, msg_id)
        elif hasattr(bot.rpc, "download_msg"):
            bot.rpc.download_msg(accid, msg_id)
    except Exception as e:
        logger.warning(f"Could not trigger download_full_message for msg {msg_id}: {e}")

    start_time = time.time()
    while time.time() - start_time < timeout:
        try:
            curr_msg = bot.rpc.get_message(accid, msg_id)
            cur_fb = getattr(curr_msg, "file_bytes", None) if not isinstance(curr_msg, dict) else curr_msg.get("file_bytes")
            if isinstance(cur_fb, int) and not isinstance(cur_fb, bool) and cur_fb > MAX_MEDIA_BYTES:
                raise MediaTooLargeError(f"Attachment size ({cur_fb} bytes) exceeds the 20 MB limit.")

            cur_path = getattr(curr_msg, "file", None) if not isinstance(curr_msg, dict) else curr_msg.get("file")
            if isinstance(cur_path, (str, bytes, os.PathLike)) and os.path.exists(cur_path):
                sz = os.path.getsize(cur_path)
                if sz > MAX_MEDIA_BYTES:
                    raise MediaTooLargeError(f"Attachment size ({sz} bytes) exceeds the 20 MB limit.")
                with open(cur_path, "rb") as f:
                    data = f.read(MAX_MEDIA_BYTES + 1)
                if len(data) > MAX_MEDIA_BYTES:
                    raise MediaTooLargeError("Attachment size exceeds the 20 MB limit.")

                cur_dec_mime = getattr(curr_msg, "file_mime", None) if not isinstance(curr_msg, dict) else curr_msg.get("file_mime")
                img_mime = _detect_image_mime(data, str(cur_path))
                if img_mime:
                    return data, img_mime, "image"
                dv = _detect_pdf_or_video(data, str(cur_path), cur_dec_mime or declared_mime)
                if dv:
                    _check_doc_video_size(data, dv[1])
                    return data, dv[0], dv[1]
                aud_mime = _detect_audio_mime(data, str(cur_path), declared_mime=cur_dec_mime or declared_mime)
                if aud_mime:
                    return data, aud_mime, "audio"
                if data and not _download_pending(curr_msg):
                    break  # the whole file is here and is of another type: waiting will not change it

            raw_cur_ds = getattr(curr_msg, "download_state", None) if not isinstance(curr_msg, dict) else curr_msg.get("download_state")
            cur_d_state = raw_cur_ds.lower() if isinstance(raw_cur_ds, str) else ""
            if cur_d_state == "failure":
                logger.warning(f"Download failed for msg {msg_id}")
                break
        except MediaTooLargeError:
            raise
        except Exception as e:
            logger.warning(f"Error while polling downloaded msg {msg_id}: {e}")
            break
        time.sleep(0.3)

    return None, None, None

def _download_and_read_msg_file(bot, accid, msg, timeout: float = 30.0) -> tuple[bytes | None, str]:
    """Backward-compatible helper ensuring attachment is downloaded and returning image tuple."""
    try:
        data, mime, mtype = _download_and_read_media_file(bot, accid, msg, timeout=timeout)
        if data and mtype == "image":
            return data, mime or "image/jpeg"
    except MediaTooLargeError:
        raise
    except Exception:
        pass
    return None, "image/jpeg"

def _extract_media_from_msg_or_quote(bot, accid, msg) -> tuple[bytes | None, str | None, str | None]:
    """Extract media bytes, mime type, and media type ('image' or 'audio') from direct attachment, quote, or parent reply.
    Raises MediaTooLargeError if media exceeds MAX_MEDIA_BYTES.
    """
    # 1. Check direct message attachment
    data, mime, mtype = _download_and_read_media_file(bot, accid, msg, timeout=30.0)
    if data:
        return data, mime, mtype

    # 2. Check quote image or quoted message
    quote = getattr(msg, "quote", None) or (msg.get("quote") if isinstance(msg, dict) else None)
    if quote:
        quote_img = getattr(quote, "image", None) or (quote.get("image") if isinstance(quote, dict) else None)
        if quote_img and isinstance(quote_img, (str, bytes, os.PathLike)) and os.path.exists(quote_img):
            try:
                sz = os.path.getsize(quote_img)
                if sz > MAX_MEDIA_BYTES:
                    raise MediaTooLargeError("Quoted attachment size exceeds 20 MB limit.")
                with open(quote_img, "rb") as f:
                    data = f.read(MAX_MEDIA_BYTES + 1)
                if len(data) > MAX_MEDIA_BYTES:
                    raise MediaTooLargeError("Quoted attachment size exceeds 20 MB limit.")
                mime = _detect_image_mime(data, str(quote_img))
                if mime:
                    return data, mime, "image"
            except MediaTooLargeError:
                raise
            except Exception as e:
                logger.warning(f"Failed to read image file from quote: {e}")

        # Check quoted message ID via RPC
        quote_msg_id = _get_int_field(quote, "message_id", "messageId")
        if quote_msg_id and bot and hasattr(bot, "rpc"):
            try:
                q_msg = bot.rpc.get_message(accid, quote_msg_id)
                data, mime, mtype = _download_and_read_media_file(bot, accid, q_msg, timeout=30.0)
                if data:
                    return data, mime, mtype
            except MediaTooLargeError:
                raise
            except Exception as e:
                logger.warning(f"Failed to fetch quoted message for media extraction: {e}")

    # 3. Fallback: check parent message if message is a reply
    parent_id = _get_int_field(msg, "parent_id", "parentId")
    if parent_id and bot and hasattr(bot, "rpc"):
        try:
            p_msg = bot.rpc.get_message(accid, parent_id)
            data, mime, mtype = _download_and_read_media_file(bot, accid, p_msg, timeout=30.0)
            if data:
                return data, mime, mtype
        except MediaTooLargeError:
            raise
        except Exception as e:
            logger.warning(f"Failed to fetch parent message for media extraction: {e}")

    return None, None, None

def _extract_image_from_msg_or_quote(bot, accid, msg) -> tuple[bytes | None, str]:
    """Extract image bytes and mime type from direct message attachment, quoted message, or parent reply."""
    try:
        data, mime, mtype = _extract_media_from_msg_or_quote(bot, accid, msg)
        if data and mtype == "image":
            return data, mime or "image/jpeg"
    except MediaTooLargeError:
        raise
    except Exception:
        pass
    return None, "image/jpeg"

def _extract_audio_from_msg_or_quote(bot, accid, msg) -> tuple[bytes | None, str | None]:
    """Extract audio bytes and mime type from direct message attachment, quoted message, or parent reply."""
    try:
        data, mime, mtype = _extract_media_from_msg_or_quote(bot, accid, msg)
        if data and mtype in ("audio", "video"):
            return data, mime or "audio/ogg"
    except MediaTooLargeError:
        raise
    except Exception:
        pass
    return None, None

class AIText(str):
    """AI answer text that remembers which model produced it."""
    model: str | None = None
    usage: dict | None = None  # token counts and search queries of a /google answer, for the cost estimate

    def __new__(cls, text: str, model: str | None = None):
        obj = super().__new__(cls, text)
        obj.model = model
        return obj

def _refuse_ai(bot, accid, chat_id, req_msg_id, reason: Exception):
    _react(bot, accid, req_msg_id, "⏱")
    _send(bot, accid, chat_id, str(reason))


def _ai_model_tag(text) -> str:
    """Markdown suffix naming the model that produced an AI answer, e.g. ' *(gemini-3.8-flash)*'."""
    model = getattr(text, "model", None)
    return f" *({model})*" if model else ""

def _get_cached_ai(cache_key: str) -> "AIText | None":
    entry = database.get_cached_tldr_entry(cache_key)
    return AIText(entry[0], entry[1]) if entry else None

def _cache_ai(cache_key: str, text: str):
    database.add_cached_tldr(cache_key, text, getattr(text, "model", None))

class AIBudgetExceeded(Exception):
    """A daily AI limit is reached; the text is for the user."""


def _reserve_ai_request():
    """Count one AI request for the current job's user, or raise AIBudgetExceeded."""
    user = _current_user_id()
    if not AI_DAILY_LIMIT and not AI_USER_DAILY_LIMIT:
        return
    if user is not None and dc_bot_instance is not None and _is_dc_admin(dc_bot_instance, dc_accid, user):
        return
    reached = database.reserve_ai_request(user, AI_DAILY_LIMIT, AI_USER_DAILY_LIMIT)
    if reached == "user":
        raise AIBudgetExceeded(f"❌ You have used your {AI_USER_DAILY_LIMIT} AI requests (/ai, /tldr, preview summaries) for the last 24 hours. Please try again later.")
    if reached == "global":
        raise AIBudgetExceeded("❌ The bot has reached its daily limit of AI requests. Please try again later.")


def _call_gemini_api(
    prompt: str,
    max_tokens: int = 4096,
    temperature: float = 0.3,
    image_bytes: bytes | None = None,
    image_mime: str = "image/jpeg",
    media_bytes: bytes | None = None,
    media_mime: str | None = None,
    for_ai: bool = False,
    search: bool = False,
) -> AIText | None:
    """Invokes Google Gemini API with multi-model fallback, rate-limit cooldowns, and API logging.
    Falls back to OpenRouter (OPENROUTER_MODELS) when every Gemini model fails."""
    target_media_bytes = media_bytes if media_bytes is not None else image_bytes
    target_media_mime = media_mime or image_mime or "image/jpeg"

    if search:
        # Google Search only works on the paid /google key: no fallback to the free key or OpenRouter,
        # which would answer without searching and pass that off as a search result.
        if not GEMINI_SEARCH_API_KEY or not prompt or _GEMINI_KEY_BACKOFF.get(_SEARCH_KEY_TAG, 0) > time.time():
            return None
        return _call_gemini_models(prompt, max_tokens, temperature, None, "image/jpeg", False,
                                   GEMINI_SEARCH_API_KEY, _SEARCH_KEY_TAG, None, True)

    if not _ai_available() or (not prompt and not target_media_bytes):
        return None
    _reserve_ai_request()

    trace: list[tuple[str, str, str]] = []
    state = _new_ai_state()
    answer = None
    if AI_CHAIN:
        answer = _run_ai_chain(AI_CHAIN, prompt, max_tokens, temperature, target_media_bytes, target_media_mime, for_ai, trace, state)
    else:
        if GEMINI_API_KEY:
            answer = _call_gemini_models(prompt, max_tokens, temperature, target_media_bytes, target_media_mime, for_ai, trace=trace, state=state)
        if not answer and OPENROUTER_API_KEY:
            answer = _call_openrouter_api(prompt, max_tokens, temperature, target_media_bytes, target_media_mime, trace=trace, state=state)
        answer = answer or state["partial"]
    _report_ai_trace(trace, bool(answer), bool(AI_CHAIN))
    return answer or None

def _new_ai_state() -> dict:
    """Per-request state shared by all steps: consecutive Gemini timeouts, the one allowed retry with a larger
    output limit (so a request makes at most one call more than the chain lists), and the best cut-off answer."""
    return {"timeouts": 0, "retried": False, "partial": None}

def _format_ai_trace(trace: list[tuple[str, str, str]], answered: bool) -> str:
    """One line: who answered, and which steps failed or were skipped, and why. Model names only, no user text."""
    ok = next((f"{p}:{m}" for p, m, o in trace if o == "ok"), None)
    bad = [f"{p}:{m}={o}" for p, m, o in trace if o != "ok"]
    head = f"answered by {ok}" if ok else "no answer"
    return head + (f"; not used: {', '.join(bad)}" if bad else "")

def _report_ai_trace(trace: list[tuple[str, str, str]], answered: bool, chain_mode: bool) -> None:
    """Logs one INFO line per request and stores success/failure per model (one connection for all rows)."""
    if not trace:
        return
    logger.info(("AI chain (AI_CHAIN): " if chain_mode else "AI chain (default): ") + _format_ai_trace(trace, answered))
    # skipped steps (no key, audio, cooldown, budget) never reached the provider, so they are not counted as failures
    rows = [(p, m, o) for p, m, o in trace if o not in _AI_NOT_TRIED]
    if rows:
        try:
            database.log_ai_chain(rows)
        except Exception as e:
            logger.warning(f"Could not store AI chain stats: {e}")

_AI_NOT_TRIED = ("no_key", "cooldown", "unsupported_media", "budget", "timeouts_in_row")

def _retry_budget(current: int) -> int:
    return min(current * 2, AI_RETRY_MAX_TOKENS)

def _ai_media_is_heavy(media_bytes: bytes | None, mime: str) -> bool:
    return bool(media_bytes) and mime.startswith(("video/", "application/pdf"))

def _run_ai_chain(chain, prompt, max_tokens, temperature, media_bytes, media_mime, for_ai, trace, state):
    """Runs the AI_CHAIN steps in order. Consecutive steps of one provider are sent as one group.
    Each provider has one time budget per request (Gemini GEMINI_TIME_BUDGET, OpenRouter OPENROUTER_TIME_BUDGET),
    a model in cooldown is skipped without waiting, and no step is tried more than once."""
    gemini_deadline = None
    openrouter_deadline = None
    for provider, group in itertools.groupby(chain, key=lambda step: step[0]):
        models = [m for _, m in group]
        if provider == "gemini":
            if not GEMINI_API_KEY:
                trace.extend(("gemini", m, "no_key") for m in models)
                continue
            if gemini_deadline is None:
                heavy = _ai_media_is_heavy(media_bytes, media_mime)
                gemini_deadline = time.time() + (GEMINI_HEAVY_TIME_BUDGET if heavy else GEMINI_TIME_BUDGET)
            answer = _call_gemini_models(prompt, max_tokens, temperature, media_bytes, media_mime, for_ai,
                                         deadline=gemini_deadline, models=models, trace=trace, state=state)
        else:
            if not OPENROUTER_API_KEY:
                trace.extend(("openrouter", m, "no_key") for m in models)
                continue
            if media_bytes and not media_mime.startswith("image/"):
                trace.extend(("openrouter", m, "unsupported_media") for m in models)
                continue
            if openrouter_deadline is None:
                openrouter_deadline = time.time() + OPENROUTER_TIME_BUDGET
            answer = _call_openrouter_api(prompt, max_tokens, temperature, media_bytes, media_mime,
                                          deadline=openrouter_deadline, models=models, trace=trace, state=state)
        if answer:
            return answer
    return state["partial"]

def _trim_incomplete_sentence(res_text: str) -> str:
    if not res_text.rstrip().endswith(('.', '!', '?', '"', "'", ')', '»', '”')):
        last_p = max(res_text.rfind('.'), res_text.rfind('!'), res_text.rfind('?'))
        if last_p > 50:
            res_text = res_text[:last_p + 1].strip()
    return res_text

_GROUNDING_REDIRECT_HOST = "vertexaisearch.cloud.google.com"

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Makes urllib return the 3xx answer instead of following it, so its Location header can be read."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def _resolve_grounding_url(uri: str, timeout: float = 4.0) -> str:
    """Gemini's grounding links are Google redirects (vertexaisearch.cloud.google.com/grounding-api-redirect/...).
    Reads the redirect's Location header to get the real page URL; the page itself is never fetched.
    Only Google's own redirect host is contacted. On any failure the original link is kept."""
    try:
        parsed = urllib.parse.urlparse(uri)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != _GROUNDING_REDIRECT_HOST:
            return uri
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            resp = opener.open(urllib.request.Request(uri, headers={"User-Agent": "Mozilla/5.0"}), timeout=timeout)
            resp.close()
            return uri
        except urllib.error.HTTPError as e:
            target = (e.headers.get("Location") or "").strip()
            if e.code in (301, 302, 303, 307, 308) and re.match(r"^https?://", target, re.IGNORECASE):
                return target
    except Exception as e:
        logger.info(f"Could not resolve grounding link: {e}")
    return uri

def _extract_google_usage(body: dict, candidate: dict) -> dict:
    """Token counts and number of search queries of a Gemini answer. Tool-use prompt tokens are billed as input."""
    u = body.get("usageMetadata") or {}
    return {
        "prompt": int(u.get("promptTokenCount") or 0) + int(u.get("toolUsePromptTokenCount") or 0),
        "output": int(u.get("candidatesTokenCount") or 0),
        "thoughts": int(u.get("thoughtsTokenCount") or 0),
        "queries": len((candidate.get("groundingMetadata") or {}).get("webSearchQueries") or []),
    }

# USD per 1M tokens (input, output incl. reasoning) from Google's price list, checked 2026-11-15.
# Some models have an introductory price that ends on a set date: (until_unix, intro_prices, later_prices).
def _ts(y, m, d):
    return int(datetime(y, m, d, tzinfo=timezone.utc).timestamp())
_GEMINI_PRICES = {
    "gemini-4-hydrogen": ((1.50, 7.50),),
    "gemini-3.8-flash": (_ts(2027, 1, 1), (0.75, 3.75), (1.50, 7.50)),
    "gemini-3.6-flash": (_ts(2027, 1, 1), (0.75, 3.75), (1.50, 7.50)),
    "gemini-3.5-flash-lite": ((0.30, 2.50),),
    "gemini-3.1-flash-lite": ((0.25, 1.50),),
    "gemini-4-argon": (_ts(2026, 12, 1), (2.00, 10.00), (4.00, 20.00)),
    "gemini-4-carbon": (_ts(2026, 12, 1), (2.00, 10.00), (4.00, 20.00)),
}
GOOGLE_SEARCH_FREE_PER_MONTH = 5000
GOOGLE_SEARCH_USD_PER_QUERY = 14 / 1000

def _model_price(model: str, ts: float) -> tuple[float, float]:
    """(input, output) USD per 1M tokens for a model at a time; an unknown model is priced like Hydrogen."""
    entry = _GEMINI_PRICES.get(model) or _GEMINI_PRICES["gemini-4-hydrogen"]
    if len(entry) == 1:
        return entry[0]
    until, intro, later = entry
    return intro if ts < until else later

def _google_token_cost(rows) -> tuple[float, int, int, int]:
    """(USD for tokens, prompt tokens, output tokens incl. reasoning, search queries) over usage rows."""
    usd = 0.0
    p_tot = o_tot = q_tot = 0
    for created_at, model, p, o, th, q in rows:
        price_in, price_out = _model_price(model, created_at)
        usd += (p * price_in + (o + th) * price_out) / 1_000_000
        p_tot += p
        o_tot += o + th
        q_tot += q
    return usd, p_tot, o_tot, q_tot

def _google_cost_report(now: float | None = None) -> str:
    """Admin-only /stats block: /google usage and an estimated cost from the logged token counts."""
    now = now or time.time()
    month_start = datetime.fromtimestamp(now, timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rows_30d = database.get_google_usage(int(now) - 30 * 86400)
    rows_month = database.get_google_usage(int(month_start.timestamp()))
    rows_24h = [r for r in rows_30d if r[0] >= now - 86400]

    def line(label, rows):
        usd, p, o, q = _google_token_cost(rows)
        return f"{label}: {len(rows)} searches, {p:,} in / {o:,} out tokens, {q} search queries, tokens about ${usd:.2f}\n"

    q_month = sum(r[5] for r in rows_month)
    billable = max(0, q_month - GOOGLE_SEARCH_FREE_PER_MONTH)
    out = "\n🔎 **/google cost estimate (Admin only)**\n"
    out += line("Last 24h", rows_24h)
    out += line("Last 30 days", rows_30d)
    out += (f"This month: {q_month} of {GOOGLE_SEARCH_FREE_PER_MONTH} free search queries used"
            f"{f', about ${billable * GOOGLE_SEARCH_USD_PER_QUERY:.2f} for the rest' if billable else ''}\n")
    out += "Estimate from logged token counts and list prices; the real bill is in AI Studio.\n"
    return out

def _format_grounding_sources(candidate: dict, limit: int = 3) -> str:
    """Markdown list of the web pages Gemini's Google Search grounding used, or "" when it did not search.
    Redirect links are resolved to the real page URLs (in parallel, a few seconds at most)."""
    chunks = (candidate.get("groundingMetadata") or {}).get("groundingChunks") or []
    picked = []
    seen = set()
    for chunk in chunks:
        web = chunk.get("web") or {}
        uri = web.get("uri")
        if not uri or uri in seen:
            continue
        seen.add(uri)
        picked.append((web.get("title") or "source", uri))
        if len(picked) >= limit:
            break
    if not picked:
        return ""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=len(picked)) as pool:
        real_urls = list(pool.map(lambda item: _resolve_grounding_url(item[1]), picked))
    lines = []
    seen_real = set()
    for (title, _), url in zip(picked, real_urls):
        if url in seen_real:
            continue
        seen_real.add(url)
        title = title.replace("[", "(").replace("]", ")")
        lines.append(f"{len(lines) + 1}. [{title}]({url})")
    return "\n\nSources:\n" + "\n".join(lines)

def _call_gemini_models(
    prompt: str,
    max_tokens: int,
    temperature: float,
    target_media_bytes: bytes | None,
    target_media_mime: str,
    for_ai: bool = False,
    api_key: str | None = None,
    key_tag: str = "",
    deadline: float | None = None,
    search: bool = False,
    models: list[str] | None = None,
    trace: list | None = None,
    state: dict | None = None,
) -> str | None:
    """models (AI_CHAIN mode) is an explicit list of steps: no fallback to other models, a model in cooldown is skipped
    at once, and a 5xx cooldown is short. state shares the timeout counter between groups of one request.
    trace collects (provider, model, outcome) for the one-line log and the stats table.
    key_tag separates the cooldowns of the /google key ("search:") from the main key (""), so a limit on one key never blocks the other.
    search=True is the /google mode: only the google_search tool, a longer time budget, sources appended to the answer."""
    api_key = api_key or GEMINI_API_KEY
    now = time.time()
    strict = models is not None
    cooldown_5xx = AI_COOLDOWN_5XX if strict else 300
    if trace is None:
        trace = []
    if state is None:
        state = _new_ai_state()
    budgets: dict[str, int] = {}
    chain = models if strict else ((GEMINI_SEARCH_MODELS or GEMINI_MODELS) if search else GEMINI_MODELS)
    active_models = [m for m in chain if _GEMINI_MODEL_COOLDOWNS.get(key_tag + m, 0) <= now]
    if strict:
        trace.extend(("gemini", m, "cooldown") for m in chain if m not in active_models)
        if not active_models:
            return None
    elif not active_models:
        active_models = list(chain)

    # Gemma cannot use Google Search: asking it would give an unsearched answer under a "Google" label
    if search:
        active_models = [m for m in active_models if not m.startswith("gemma-")]

    # When media (image or audio) is present, only query multimodal models (skip text-only Gemma models)
    if target_media_bytes:
        mm_active = [m for m in active_models if not m.startswith("gemma-")]
        if strict:
            trace.extend(("gemini", m, "unsupported_media") for m in active_models if m.startswith("gemma-"))
            active_models = mm_active
        elif mm_active:
            active_models = mm_active
        else:
            active_models = [m for m in GEMINI_MODELS if not m.startswith("gemma-")]

    # A PDF or video takes Gemini much longer than text, so those requests get a longer budget
    heavy = bool(target_media_bytes) and target_media_mime.startswith(("video/", "application/pdf"))
    if deadline is None:
        deadline = time.time() + (GEMINI_SEARCH_TIME_BUDGET if search else (GEMINI_HEAVY_TIME_BUDGET if heavy else GEMINI_TIME_BUDGET))
    # Gemma models take no tools. When a model or key rejects the tools, the same model is retried
    # at once without them, so a free-tier key (no Search) never knocks the model out of the chain.
    tools_cfg = [{"google_search": {}}] if search else ([{name: {}} for name in GEMINI_TOOLS] if for_ai else [])
    if heavy and not search:
        tools_cfg = []  # code execution rejects PDF and video input (HTTP 400), so skip the doomed first try
    queue = [
        (m, bool(tools_cfg) and not m.startswith("gemma-") and _GEMINI_TOOLS_BACKOFF.get(key_tag + m, 0) <= now)
        for m in active_models
    ]
    while queue:
        model_name, tools_on = queue.pop(0)
        remaining = deadline - time.time()
        if remaining < 3:
            logger.warning(f"Gemini time budget exhausted before '{model_name}', giving up on Gemini.")
            trace.extend(("gemini", m, "budget") for m, _ in [(model_name, 0)] + queue)
            break
        if state["timeouts"] >= GEMINI_MAX_TIMEOUTS:
            logger.warning(f"Gemini timed out {state['timeouts']} times in a row, skipping the rest of the chain.")
            trace.extend(("gemini", m, "timeouts_in_row") for m, _ in [(model_name, 0)] + queue)
            break
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        
        parts = []
        if prompt:
            parts.append({"text": prompt})
        if target_media_bytes:
            b64_data = base64.b64encode(target_media_bytes).decode("utf-8")
            parts.append({
                "inline_data": {
                    "mime_type": target_media_mime,
                    "data": b64_data
                }
            })

        payload = {
            "contents": [{
                "parts": parts
            }],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": budgets.get(model_name, max_tokens)
            }
        }
        if tools_on:
            payload["tools"] = tools_cfg
        if search and GEMINI_SEARCH_THINKING:
            payload["generationConfig"]["thinkingConfig"] = {"thinkingLevel": GEMINI_SEARCH_THINKING}
        elif AI_THINKING and not search and not model_name.startswith("gemma-"):
            payload["generationConfig"]["thinkingConfig"] = {"thinkingLevel": AI_THINKING}
        
        try:
            database.log_api_call("gemini")
            data_bytes = json.dumps(payload).encode('utf-8')
            req = urllib.request.Request(
                url,
                data=data_bytes,
                headers={
                    'Content-Type': 'application/json',
                    'x-goog-api-key': api_key
                }
            )
            with _urlopen(req, timeout=min(40 if search else (60 if heavy else 20), remaining)) as resp:
                body = json.loads(_read_api(resp).decode('utf-8'))
                state["timeouts"] = 0
                candidates = body.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    # Thinking models (e.g. Gemma 4) return their reasoning as separate parts flagged "thought"
                    res_text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                    if not search and candidates[0].get("finishReason") == "MAX_TOKENS":
                        cur_max = budgets.get(model_name, max_tokens)
                        usage = body.get("usageMetadata") or {}
                        logger.warning(
                            f"Gemini model '{model_name}' hit its output limit (finishReason=MAX_TOKENS, maxOutputTokens={cur_max}, "
                            f"prompt_tokens={usage.get('promptTokenCount')}, output_tokens={usage.get('candidatesTokenCount')}, "
                            f"thought_tokens={usage.get('thoughtsTokenCount')}, answer_chars={len(res_text)})")
                        if res_text and not state["partial"]:
                            state["partial"] = AIText(_trim_incomplete_sentence(res_text), model_name)
                        if not state["retried"] and _retry_budget(cur_max) > cur_max:
                            state["retried"] = True
                            budgets[model_name] = _retry_budget(cur_max)
                            trace.append(("gemini", model_name, "truncated" if res_text else "empty_limit"))
                            queue.insert(0, (model_name, tools_on))
                            continue
                        if not res_text:
                            trace.append(("gemini", model_name, "empty_limit"))
                            continue
                    if res_text:
                        res_text = _trim_incomplete_sentence(res_text)
                        if search:
                            res_text += _format_grounding_sources(candidates[0])
                        answer = AIText(res_text, model_name)
                        if search:
                            answer.usage = _extract_google_usage(body, candidates[0])
                        trace.append(("gemini", model_name, "ok"))
                        return answer
                trace.append(("gemini", model_name, "empty"))
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read(65536).decode('utf-8', errors='ignore')
            except Exception:
                pass
            if tools_on and not search and e.code in (400, 403, 429):
                logger.warning(f"Gemini API model '{model_name}' rejected tools {GEMINI_TOOLS} (HTTP {e.code}). Retrying without tools; tools skipped for this model for 1 hour. Details: {err_body[:200]}")
                _GEMINI_TOOLS_BACKOFF[key_tag + model_name] = time.time() + 3600
                queue.insert(0, (model_name, False))
                continue
            trace.append(("gemini", model_name, f"http_{e.code}"))
            if key_tag and e.code in (401, 402, 403):
                logger.warning(f"Gemini /google key rejected (HTTP {e.code}), e.g. credits depleted. /google is paused for 1 hour. Details: {err_body[:200]}")
                _GEMINI_KEY_BACKOFF[key_tag] = time.time() + 3600
                return None
            if e.code == 429:
                logger.warning(f"Gemini API model '{model_name}' rate limited (HTTP 429). Placing on 1-hour cooldown and falling back...")
                _GEMINI_MODEL_COOLDOWNS[key_tag + model_name] = time.time() + 3600
                continue
            elif e.code in (503, 500, 502, 504):
                logger.warning(f"Gemini API model '{model_name}' unavailable or high demand (HTTP {e.code}). Placing on {'5-minute' if cooldown_5xx == 300 else f'{cooldown_5xx}-second'} cooldown and falling back...")
                _GEMINI_MODEL_COOLDOWNS[key_tag + model_name] = time.time() + cooldown_5xx
                continue
            elif e.code == 404:
                logger.error(f"Gemini API model '{model_name}' not found (HTTP 404). Placing on 24-hour cooldown. Details: {err_body}")
                _GEMINI_MODEL_COOLDOWNS[key_tag + model_name] = time.time() + 86400
                continue
            else:
                logger.error(f"Gemini API HTTP Error {e.code}: {e.reason} for model '{model_name}'. Details: {err_body}")
                continue
        except Exception as e:
            logger.warning(f"Gemini API call timed out or failed for model '{model_name}': {e}. Placing on 5-minute cooldown and falling back...")
            _GEMINI_MODEL_COOLDOWNS[key_tag + model_name] = time.time() + 300
            if isinstance(e, TimeoutError) or "timed out" in str(e):
                state["timeouts"] += 1
                trace.append(("gemini", model_name, "timeout"))
            else:
                trace.append(("gemini", model_name, "error"))
            continue

    return None

def _call_openrouter_api(
    prompt: str,
    max_tokens: int,
    temperature: float,
    target_media_bytes: bytes | None,
    target_media_mime: str,
    deadline: float | None = None,
    models: list[str] | None = None,
    trace: list | None = None,
    state: dict | None = None,
) -> str | None:
    """Invokes OpenRouter chat completions (OpenAI-compatible). Images only, no audio.
    Without `models` it is the old last-resort fallback (OPENROUTER_MODELS, each tried twice, no cooldowns).
    With `models` (AI_CHAIN mode) each step is tried once, a model in cooldown is skipped at once, and failures set a cooldown."""
    strict = models is not None
    if trace is None:
        trace = []
    if state is None:
        state = _new_ai_state()
    budgets: dict[str, int] = {}
    if target_media_bytes and not target_media_mime.startswith("image/"):
        logger.warning(f"OpenRouter fallback skipped: media type '{target_media_mime}' is not supported.")
        trace.extend(("openrouter", m, "unsupported_media") for m in (models if strict else OPENROUTER_MODELS))
        return None
    if strict and _GEMINI_KEY_BACKOFF.get("openrouter:", 0) > time.time():
        trace.extend(("openrouter", m, "cooldown") for m in models)
        return None

    if target_media_bytes:
        b64_data = base64.b64encode(target_media_bytes).decode("utf-8")
        content = [{"type": "image_url", "image_url": {"url": f"data:{target_media_mime};base64,{b64_data}"}}]
        if prompt:
            content.insert(0, {"type": "text", "text": prompt})
    else:
        content = prompt

    # openrouter/free may route to a reasoning model that burns the whole token budget on thinking,
    # so keep reasoning short, add headroom, and retry an empty answer once (it is re-routed each time)
    if strict:
        now = time.time()
        attempts = [m for m in models if _OPENROUTER_COOLDOWNS.get(m, 0) <= now]
        trace.extend(("openrouter", m, "cooldown") for m in models if m not in attempts)
    else:
        attempts = [m for m in OPENROUTER_MODELS for _ in range(2)]
    failed: set[str] = set()
    if deadline is None:
        deadline = time.time() + OPENROUTER_TIME_BUDGET

    def _fail(model_name: str, outcome: str, cooldown: float = 0) -> None:
        failed.add(model_name)
        trace.append(("openrouter", model_name, outcome))
        if strict and cooldown:
            _OPENROUTER_COOLDOWNS[model_name] = time.time() + cooldown

    for i, model_name in enumerate(attempts):
        if model_name in failed:
            continue
        remaining = deadline - time.time()
        if remaining < 3:
            logger.warning(f"OpenRouter time budget ({OPENROUTER_TIME_BUDGET}s) exhausted before '{model_name}'.")
            trace.extend(("openrouter", m, "budget") for m in dict.fromkeys(attempts[i:]) if m not in failed)
            break
        payload = {
            "model": model_name,
            "messages": [{"role": "user", "content": content}],
            "temperature": temperature,
            "max_tokens": budgets.get(model_name, max_tokens) + OPENROUTER_EXTRA_TOKENS,
            "reasoning": {"effort": "low", "exclude": True},
        }
        try:
            database.log_api_call("openrouter")
            req = urllib.request.Request(
                "https://openrouter.ai/api/v1/chat/completions",
                data=json.dumps(payload).encode('utf-8'),
                headers={
                    'Content-Type': 'application/json',
                    'Authorization': f'Bearer {OPENROUTER_API_KEY}',
                    'HTTP-Referer': 'https://github.com/mrgluek/deltachat_webpreview',
                    'X-Title': 'Delta Chat WebPreview Bot',
                }
            )
            with _urlopen(req, timeout=min(30, remaining)) as resp:
                body = json.loads(_read_api(resp).decode('utf-8'))
            choices = body.get("choices") or []
            res_text = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
            if choices and choices[0].get("finish_reason") == "length":
                cur_max = budgets.get(model_name, max_tokens)
                usage = body.get("usage") or {}
                logger.warning(
                    f"OpenRouter model '{body.get('model') or model_name}' hit its output limit (finish_reason=length, "
                    f"max_tokens={cur_max + OPENROUTER_EXTRA_TOKENS}, prompt_tokens={usage.get('prompt_tokens')}, "
                    f"completion_tokens={usage.get('completion_tokens')}, answer_chars={len(res_text)})")
                if res_text and not state["partial"] and not _OPENROUTER_REJECT_MODEL_RE.search(body.get("model") or ""):
                    state["partial"] = AIText(_trim_incomplete_sentence(res_text), body.get("model") or model_name)
                if not state["retried"] and _retry_budget(cur_max) > cur_max:
                    state["retried"] = True
                    budgets[model_name] = _retry_budget(cur_max)
                    trace.append(("openrouter", model_name, "truncated" if res_text else "empty_limit"))
                    attempts.insert(i + 1, model_name)
                    continue
                if not res_text:
                    trace.append(("openrouter", model_name, "empty_limit"))
                    continue
            if res_text and _OPENROUTER_REJECT_MODEL_RE.search(body.get("model") or ""):
                logger.warning(f"OpenRouter routed '{model_name}' to classifier '{body.get('model')}', discarding: {res_text[:100]}")
                trace.append(("openrouter", model_name, "rejected"))
                continue
            if res_text:
                logger.info(f"OpenRouter fallback answered via '{body.get('model', model_name)}'")
                trace.append(("openrouter", model_name, "ok"))
                return AIText(_trim_incomplete_sentence(res_text), body.get("model") or model_name)
            logger.warning(f"OpenRouter model '{model_name}' returned an empty response: {str(body)[:300]}")
            trace.append(("openrouter", model_name, "empty"))
            continue
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read(65536).decode('utf-8', errors='ignore')
            except Exception:
                pass
            logger.warning(f"OpenRouter HTTP Error {e.code} for model '{model_name}'. Details: {err_body[:500]}")
            if e.code in (401, 402):
                trace.append(("openrouter", model_name, f"http_{e.code}"))
                if strict:
                    # the key is rejected or out of credit: every model fails the same way, so pause the provider
                    _GEMINI_KEY_BACKOFF["openrouter:"] = time.time() + AI_COOLDOWN_TIMEOUT
                    trace.extend(("openrouter", m, "cooldown") for m in dict.fromkeys(attempts[i + 1:]) if m not in failed and m != model_name)
                return None
            _fail(model_name, f"http_{e.code}",
                  AI_COOLDOWN_5XX if e.code >= 500 else (86400 if e.code == 404 else (AI_COOLDOWN_RATE_LIMIT if e.code == 429 else AI_COOLDOWN_5XX)))
        except Exception as e:
            logger.warning(f"OpenRouter call timed out or failed for model '{model_name}': {e}")
            timed_out = isinstance(e, TimeoutError) or "timed out" in str(e)
            _fail(model_name, "timeout" if timed_out else "error", AI_COOLDOWN_TIMEOUT)

    return None

def _summarize_text_with_gemini(text: str, title: str | None = None, target_lang: str = "EN", short_paragraph: bool = False, url_key: str | None = None) -> str | None:
    """Summarizes text using Google Gemini API with 24h caching."""
    if not _ai_available() or not text or not text.strip():
        return None
    
    clean_text = text.strip()
    if len(clean_text) < 50:
        return None
        
    lang_str = target_lang.strip().upper()
    cache_key = None
    if url_key:
        cache_key = f"{url_key}_{lang_str.lower()}_{'short' if short_paragraph else 'full'}"
        cached = _get_cached_ai(cache_key)
        if cached:
            logger.info(f"Returning cached TL;DR summary for {cache_key}")
            database.log_cache_event("tldr", True)
            return cached
        database.log_cache_event("tldr", False)

    truncated = clean_text[:AI_SUMMARY_CONTEXT_CHARS]
    if lang_str in ("AUTO", ""):
        lang_str = "the language of the text"
        
    title_prefix = f"Title: {title}\n\n" if title else ""
    if short_paragraph:
        prompt = (
            f"Summarize the following text in 1 concise paragraph (2-3 clear sentences) in {lang_str}. "
            "Cover the main event, key details, and why it matters. Do not include introductory words or meta-commentary, output the summary directly:\n\n"
            f"{title_prefix}{truncated}"
        )
        max_tokens = AI_SHORT_SUMMARY_TOKENS
    else:
        prompt = (
            f"Summarize the key points of the following text in 2-3 informative paragraphs (or key bullet points) in {lang_str}. "
            "Provide a comprehensive overview covering what happened, key points, and context. Do not include meta-commentary, output the summary text directly:\n\n"
            f"{title_prefix}{truncated}"
        )
        max_tokens = AI_SUMMARY_TOKENS

    res_text = _call_gemini_api(prompt, max_tokens=max_tokens, temperature=0.3)
    if res_text and cache_key:
        _cache_ai(cache_key, res_text)
    return res_text

def _summarize_audio_with_gemini(
    audio_bytes: bytes,
    audio_mime: str = "audio/ogg",
    target_lang: str = "AUTO",
    user_prompt: str | None = None,
    cache_key: str | None = None,
) -> str | None:
    """Summarizes audio/voice message using Google Gemini API with 24h caching."""
    if not _ai_available() or not audio_bytes:
        return None

    lang_str = target_lang.strip().upper()
    full_cache_key = None
    if cache_key:
        full_cache_key = f"tldr_{cache_key}_{lang_str.lower()}"
        cached = _get_cached_ai(full_cache_key)
        if cached:
            logger.info(f"Returning cached audio TL;DR summary for {full_cache_key}")
            database.log_cache_event("tldr", True)
            return cached
        database.log_cache_event("tldr", False)

    if lang_str in ("AUTO", ""):
        lang_instruction = "the language spoken in the audio"
    else:
        lang_instruction = lang_str

    if user_prompt and user_prompt.strip():
        prompt = (
            f"Listen to the provided audio / voice message and summarize it in {lang_instruction} according to the following instruction: {user_prompt.strip()}\n"
            "Highlight the key points, decisions, questions, or action items clearly and concisely (in 1-3 paragraphs or key bullet points). "
            "Do not include meta-commentary, introductory filler, or conversational preamble, output the summary directly."
        )
    else:
        prompt = (
            f"Listen to the provided audio / voice message and provide a concise, informative summary (TL;DR) of its content in {lang_instruction}. "
            "Highlight the main topic, key points, decisions, questions, or action items (in 1-3 concise paragraphs or key bullet points). "
            "Do not include meta-commentary, introductory filler, or conversational preamble, output the summary directly."
        )

    res_text = _call_gemini_api(
        prompt,
        max_tokens=AI_SUMMARY_TOKENS,
        temperature=0.3,
        media_bytes=audio_bytes,
        media_mime=audio_mime,
    )
    if res_text and full_cache_key:
        _cache_ai(full_cache_key, res_text)
    return res_text

def _ask_gemini_ai(
    query: str,
    context: str | None = None,
    target_lang: str = "AUTO",
    query_key: str | None = None,
    image_bytes: bytes | None = None,
    image_mime: str = "image/jpeg",
    media_bytes: bytes | None = None,
    media_mime: str | None = None,
    media_type: str | None = None,
    audio_bytes: bytes | None = None,
    audio_mime: str = "audio/ogg",
) -> str | None:
    """Answers a question, explains a topic, analyzes an image, or transcribes audio using Google Gemini API with 24h caching."""
    if not _ai_available():
        return None

    target_media_bytes = media_bytes if media_bytes is not None else (audio_bytes if audio_bytes is not None else image_bytes)
    target_media_mime = media_mime or (audio_mime if audio_bytes is not None else image_mime) or "image/jpeg"
    target_media_type = media_type or ("audio" if audio_bytes is not None else ("image" if image_bytes is not None else None))

    if not query and not target_media_bytes and not context:
        return None

    clean_query = query.strip() if query else ""
    clean_context = context.strip() if context and context.strip() else None

    lang_str = target_lang.strip().upper()
    cache_key = None
    if query_key:
        cache_key = f"ai_{query_key}_{lang_str.lower()}"
        cached = _get_cached_ai(cache_key)
        if cached:
            logger.info(f"Returning cached AI answer for {cache_key}")
            database.log_cache_event("tldr", True)
            return cached
        database.log_cache_event("tldr", False)

    if lang_str in ("AUTO", ""):
        lang_instruction = "the language of the question/topic or spoken in the audio"
    else:
        lang_instruction = lang_str

    if target_media_type == "audio":
        if not clean_query or len(clean_query) < 2:
            prompt = (
                f"Listen to the provided audio / voice message and provide a clear transcription and concise overview of what is said in {lang_instruction}.\n"
                "If the speech is short, provide the full transcription; if it is longer, provide the transcription along with key points.\n"
                "Provide a direct, accurate response without meta-commentary, introductory filler, or conversational preamble. Output the answer directly."
            )
            if clean_context:
                prompt += f"\n\nAdditional Context:\n{clean_context[:AI_CONTEXT_CHARS // 2]}"
        else:
            prompt = (
                f"Listen to the provided audio / voice message and answer the following question or explain the topic in {lang_instruction}.\n"
                f"{AI_ANSWER_STYLE}\n"
                "Provide a direct, accurate response without meta-commentary, conversational preamble, or introductory filler. Output the answer directly:\n\n"
                f"Question / Request:\n{clean_query}"
            )
            if clean_context:
                prompt += f"\n\nContext:\n{clean_context[:AI_CONTEXT_CHARS // 2]}"
    elif target_media_type == "image":
        if not clean_query or len(clean_query) < 2:
            prompt = (
                f"Analyze what is depicted in this image in {lang_instruction}.\n"
                "Provide a clear and concise description of the main subject, extract any visible text, and highlight key visual details (from a brief answer up to 2-3 paragraphs maximum).\n"
                "Provide a direct, accurate response without meta-commentary, introductory filler, or conversational preamble. Output the answer directly."
            )
            if clean_context:
                prompt += f"\n\nAdditional Context:\n{clean_context[:AI_CONTEXT_CHARS // 2]}"
        else:
            prompt = (
                f"Analyze the provided image and answer the following question or explain the topic in {lang_instruction}.\n"
                f"{AI_ANSWER_STYLE}\n"
                "Provide a direct, accurate response without meta-commentary, conversational preamble, or introductory filler. Output the answer directly:\n\n"
                f"Question / Request:\n{clean_query}"
            )
            if clean_context:
                prompt += f"\n\nContext:\n{clean_context[:AI_CONTEXT_CHARS // 2]}"
    elif target_media_type in ("document", "video"):
        what = "PDF document" if target_media_type == "document" else "video"
        if not clean_query or len(clean_query) < 2:
            if target_media_type == "document":
                task = ("Summarize this document: what it is, its main points, key figures, decisions or action items, and extract the most important details.\n")
            else:
                task = ("Describe what happens in this video and summarize anything said in it: the main subject, key events, any visible text, and the main points.\n")
            prompt = (
                f"Analyze the provided {what} in {lang_instruction}.\n"
                f"{task}"
                f"{AI_ANSWER_STYLE}\n"
                "Provide a direct, accurate response without meta-commentary, introductory filler, or conversational preamble. Output the answer directly."
            )
            if clean_context:
                prompt += f"\n\nAdditional Context:\n{clean_context[:AI_CONTEXT_CHARS // 2]}"
        else:
            prompt = (
                f"Analyze the provided {what} and answer the following question or explain the topic in {lang_instruction}.\n"
                f"{AI_ANSWER_STYLE}\n"
                "Provide a direct, accurate response without meta-commentary, conversational preamble, or introductory filler. Output the answer directly:\n\n"
                f"Question / Request:\n{clean_query}"
            )
            if clean_context:
                prompt += f"\n\nContext:\n{clean_context[:AI_CONTEXT_CHARS // 2]}"
    elif clean_context:
        truncated_ctx = clean_context[:AI_CONTEXT_CHARS]
        prompt = (
            f"Answer the following question or explain the topic based on the provided context in {lang_instruction}.\n"
            f"{AI_ANSWER_STYLE}\n"
            "Provide a direct, accurate response without meta-commentary, conversational preamble, or introductory filler (such as 'Here is...', 'Sure', etc.). Output the answer directly:\n\n"
            f"Context:\n{truncated_ctx}\n\n"
            f"Question / Topic:\n{clean_query}"
        )
    else:
        prompt = (
            f"Answer the following question or explain the topic in {lang_instruction}.\n"
            f"{AI_ANSWER_STYLE}\n"
            "Provide a direct, accurate response without meta-commentary, conversational preamble, or introductory filler (such as 'Here is...', 'Sure', etc.). Output the answer directly:\n\n"
            f"Question / Topic:\n{clean_query}"
        )

    res_text = _call_gemini_api(
        prompt,
        max_tokens=AI_MAX_OUTPUT_TOKENS,
        temperature=0.4,
        media_bytes=target_media_bytes,
        media_mime=target_media_mime,
        for_ai=True,
    )
    # Search answers go stale, so they are not cached for 24h
    if res_text and cache_key and "google_search" not in GEMINI_TOOLS:
        _cache_ai(cache_key, res_text)
    return res_text

def _search_available() -> bool:
    return bool(GEMINI_SEARCH_API_KEY)

def _google_answer(query: str, target_lang: str = "AUTO") -> AIText | None:
    """Answers a question with Gemini grounded in Google Search (paid key only, never cached)."""
    query = (query or "").strip()
    if not query or not _search_available():
        return None
    lang_str = (target_lang or "AUTO").strip().upper()
    lang_instruction = "the language of the question" if lang_str in ("AUTO", "") else lang_str
    prompt = (
        f"Search the web and answer the following question in {lang_instruction}, using current information.\n"
        f"{AI_ANSWER_STYLE}\n"
        "Provide a direct, accurate response without meta-commentary, conversational preamble, or introductory filler (such as 'Here is...', 'Sure', etc.). Output the answer directly:\n\n"
        f"Question:\n{query[:4000]}"
    )
    return _call_gemini_api(prompt, max_tokens=4096, temperature=0.3, search=True)

def _google_cache_key(query: str, lang: str) -> str:
    norm = " ".join(query.lower().split())
    return hashlib.sha256(f"{lang.upper()}|{norm}".encode("utf-8")).hexdigest()[:24]

def _google_cache_get(key: str):
    if not GOOGLE_CACHE_MINUTES:
        return None
    with _google_lock:
        hit = _google_cache.get(key)
        if hit and hit[0] > time.time():
            return hit[1]
        _google_cache.pop(key, None)
    return None

def _google_cache_put(key: str, answer):
    if not GOOGLE_CACHE_MINUTES or not answer:
        return
    with _google_lock:
        if len(_google_cache) >= 200:
            now = time.time()
            for k in [k for k, v in _google_cache.items() if v[0] <= now] or [next(iter(_google_cache))]:
                _google_cache.pop(k, None)
        _google_cache[key] = (time.time() + GOOGLE_CACHE_MINUTES * 60, answer)

def _google_limit_reached(user_id: int, is_admin: bool) -> str | None:
    """Returns a user-facing reason when /google may not run now, else records the call for this user and returns None."""
    now = time.time()
    if GOOGLE_DAILY_LIMIT and database.count_api_calls_since("google", 86400) >= GOOGLE_DAILY_LIMIT:
        return "❌ `/google` has reached its daily limit for all users. Please try again tomorrow, or use `/ai` for questions that do not need live search."
    if GOOGLE_USER_DAILY_LIMIT and not is_admin:
        with _google_lock:
            calls = [t for t in _google_user_calls.get(user_id, []) if t > now - 86400]
            if len(calls) >= GOOGLE_USER_DAILY_LIMIT:
                _google_user_calls[user_id] = calls
                return f"❌ You have used your {GOOGLE_USER_DAILY_LIMIT} `/google` searches for today. Please try again tomorrow, or use `/ai`."
            calls.append(now)
            _google_user_calls[user_id] = calls
            if len(_google_user_calls) > 2000:
                for uid in [u for u, c in _google_user_calls.items() if not c or c[-1] <= now - 86400]:
                    _google_user_calls.pop(uid, None)
    return None

def _extract_url_from_msg_or_payload(payload: str, msg) -> str | None:
    """Extract first HTTP/HTTPS URL from payload or quoted message text."""
    if payload:
        url_match = re.search(r'(https?://[^\s<>"]+)', payload)
        if url_match:
            return _clean_url_params(_strip_url_trailing_junk(url_match.group(1)))
    
    quote = getattr(msg, "quote", None) or (msg.get("quote") if isinstance(msg, dict) else None)
    if quote:
        quoted_text = ""
        if isinstance(quote, dict):
            quoted_text = quote.get("text", "")
        else:
            quoted_text = getattr(quote, "text", "")
            
        if quoted_text:
            url_match = re.search(r'(https?://[^\s<>"]+)', quoted_text)
            if url_match:
                return _clean_url_params(_strip_url_trailing_junk(url_match.group(1)))
    return None

def _format_preview_caption(title: str, url: str, mode: str, chat_id: int, jina_markdown: str | None = None) -> str:
    """Format caption for /preview and /webxdc, including 1-paragraph TL;DR if Gemini API is available."""
    clean_title = _caption_text(title or "Webpage")
    tldr = None
    if _ai_available():
        article_text = jina_markdown
        if not article_text or not article_text.strip():
            try:
                html_str, _ = _download_page_html(url)
                if html_str:
                    doc = Document(html_str)
                    soup = BeautifulSoup(doc.summary(), BS_PARSER)
                    article_text = soup.get_text(separator="\n", strip=True)
            except Exception:
                pass

        if article_text and article_text.strip():
            lang = database.get_chat_lang(chat_id)
            url_key = None if _x_api_unavailable() else database.get_or_create_url_hash(url)
            try:
                tldr = _summarize_text_with_gemini(article_text, title=clean_title, target_lang=lang, short_paragraph=True, url_key=url_key)
            except AIBudgetExceeded:
                logger.info("Preview sent without a summary: daily AI limit reached")
        
    if tldr:
        return f"⚡ TL;DR{_ai_model_tag(tldr)}: {tldr}\n\n🔗 [{clean_title}]({url})"
    
    if mode == "webxdc":
        return f"📱 [{clean_title}]({url})"
    return f"🔗 [{clean_title}]({url})"

def _save_jina_preview_to_cache(url: str, urlhash: str, title: str, jina_markdown: str):
    """
    Translates Jina markdown to HTML, inlines images, saves to cache directory, 
    and registers in previews cache database under readability mode.
    """
    try:
        from bs4 import BeautifulSoup
        import base64
        import urllib.parse
        import datetime

        cleaned_md = _clean_jina_markdown(jina_markdown, title)
        summary = markdown_to_html(cleaned_md)
        soup = BeautifulSoup(summary, BS_PARSER)
        
        _inline_soup_images(soup, url)
        _process_soup_links(soup)

        downloaded_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M GMT")
        domain = urllib.parse.urlparse(url).netloc or "webpage"
        final_html = _render_reader_html(
            title=title,
            url=url,
            domain=domain,
            content=str(soup),
            downloaded_at=downloaded_at
        )

        safe_fname = _safe_filename(domain, False, f"{urlhash}readability")
        cache_path = os.path.join(CACHE_DIR, safe_fname)
        with open(cache_path, "w", encoding="utf-8") as f:
            f.write(final_html)
            
        filesize = os.path.getsize(cache_path)
        cache_key = f"{urlhash}_readability"
        database.add_cached_preview(cache_key, cache_path, title, filesize)
        logger.info(f"Successfully cached readability preview to {cache_path} for {url} under key {cache_key}")
    except Exception as e:
        logger.error(f"Failed to save readability preview to cache for {url}: {e}")

SAFE_FILE_EXTENSIONS = {
    # PDF
    "pdf",
    # EPUB/DjVu
    "epub", "djvu",
    # Office documents (MS Office, OpenOffice, RTF)
    "doc", "docx", "xls", "xlsx", "ppt", "pptx",
    "odt", "ods", "odp",
    "rtf",
    # Text and Data documents
    "txt", "csv", "tsv", "md", "log", "json", "yaml", "yml", "xml"
}

def _get_url_file_info_by_ext(url: str) -> tuple[bool, str, str]:
    """
    Check if the URL path ends with one of the safe file extensions.
    Returns (is_file, filename, extension).
    """
    try:
        parsed = urllib.parse.urlparse(url)
        path = urllib.parse.unquote(parsed.path)
        filename = os.path.basename(path)
        if not filename:
            return False, "", ""
        if "." in filename:
            ext = filename.rsplit(".", 1)[-1].lower()
            if ext in SAFE_FILE_EXTENSIONS:
                return True, filename, ext
    except Exception as e:
        logger.warning(f"Error parsing URL path for extension: {e}")
    return False, "", ""

# Image extensions to auto-download and convert
IMAGE_EXTENSIONS = {
    'jpg', 'jpeg', 'png', 'gif', 'bmp', 'webp', 'svg'
}

IMAGE_CONTENT_TYPES = {
    'image/jpeg', 'image/png', 'image/gif', 'image/bmp', 'image/webp', 'image/svg+xml'
}

def _is_image_url(url: str) -> bool:
    """
    Check if the URL points to an image file.
    """
    try:
        parsed = urllib.parse.urlparse(url)
        path = urllib.parse.unquote(parsed.path).lower()
        
        # Check by extension
        if '.' in path:
            ext = path.rsplit('.', 1)[-1]
            if ext in IMAGE_EXTENSIONS:
                return True
        
        # Check by content-type pattern (will be verified via headers)
        if 'image/' in path or '.jpg' in path or '.jpeg' in path or '.png' in path or '.gif' in path or '.bmp' in path:
            return True
    except Exception:
        pass
    return False

# Formats saved as animations. Frames of other multi-picture files (MPO, TIFF) are separate pictures
# of any size, so only the first one is used.
_ANIMATION_FORMATS = ("GIF", "WEBP", "PNG")


class _CanvasGrew(Exception):
    pass


def _hold_gif_canvas(img):
    """Keep the canvas of this GIF at its first size: raise _CanvasGrew on a frame that asks for another."""
    canvas = img.__dict__.pop("_size")

    class HeldCanvas(type(img)):
        @property
        def _size(self):
            return canvas

        @_size.setter
        def _size(self, value):
            if value != canvas:
                raise _CanvasGrew

    img.__class__ = HeldCanvas


def _save_image_as_webp(img, dest, max_dim: int = 800, quality: int = 80, still: bool = False) -> tuple[int, int, bool]:
    """
    Resizes (max_dim on longer side) and saves a PIL Image as WebP to dest (filepath or BytesIO).
    Preserves animation if the source image is an animated GIF/WebP.
    Returns (new_width, new_height, is_animated).
    """
    from PIL import Image, ImageSequence

    orig_width, orig_height = img.size
    new_width, new_height = orig_width, orig_height
    if orig_width > max_dim or orig_height > max_dim:
        if orig_width > orig_height:
            new_width = max_dim
            new_height = int(orig_height * (max_dim / orig_width))
        else:
            new_height = max_dim
            new_width = int(orig_width * (max_dim / orig_height))

    animatable = not still and getattr(img, "format", None) in _ANIMATION_FORMATS
    n_frames = getattr(img, "n_frames", 1) if animatable else 1
    # Animations with too many frames would need n_frames * pixels of memory: keep the first frame only
    is_animated = (animatable and getattr(img, "is_animated", False) and 1 < n_frames <= MAX_ANIMATION_FRAMES
                   and orig_width * orig_height <= MAX_ANIMATION_FRAME_PIXELS
                   and orig_width * orig_height * n_frames <= MAX_ANIMATION_PIXELS)

    anim_width, anim_height = new_width, new_height
    if is_animated and n_frames * new_width * new_height > MAX_ANIMATION_OUTPUT_PIXELS:
        scale = (MAX_ANIMATION_OUTPUT_PIXELS / (n_frames * new_width * new_height)) ** 0.5
        anim_width, anim_height = max(1, int(new_width * scale)), max(1, int(new_height * scale))
        if max(anim_width, anim_height) < MIN_ANIMATION_DIM:
            is_animated = False  # too many frames to keep at a useful size: still first frame
        else:
            new_width, new_height = anim_width, anim_height

    if is_animated:
        frames = []
        durations = []
        if img.format == "GIF":
            _hold_gif_canvas(img)
        try:
            for frame in ImageSequence.Iterator(img):
                dur = frame.info.get("duration", 100)
                durations.append(dur if isinstance(dur, int) and dur > 0 else 100)

                if new_width != orig_width or new_height != orig_height:
                    f = frame.resize((new_width, new_height), Image.Resampling.LANCZOS)  # a new image: no full-size copy first
                else:
                    f = frame.copy()  # the iterator reuses its frame object

                has_alpha = "transparency" in f.info or f.mode in ("RGBA", "LA", "P")
                target_mode = "RGBA" if has_alpha else "RGB"
                if f.mode != target_mode:
                    f = f.convert(target_mode)
                frames.append(f)
        except _CanvasGrew:
            # start again from the file and keep the first frame only
            img.fp.seek(0)
            with Image.open(img.fp, formats=("GIF",)) as first:
                return _save_image_as_webp(first, dest, max_dim, quality, still=True)

        loop = img.info.get("loop", 0)
        loop_val = loop if isinstance(loop, int) else 0

        frames[0].save(
            dest,
            format="WEBP",
            save_all=True,
            append_images=frames[1:],
            duration=durations,
            loop=loop_val,
            quality=quality,
            method=4,
        )
    else:
        if n_frames > 1:
            img.seek(0)
        f = img
        if new_width != orig_width or new_height != orig_height:
            f = f.resize((new_width, new_height), Image.Resampling.LANCZOS)  # no full-size copy first: resize() makes the new image

        has_alpha = "transparency" in f.info or f.mode in ("RGBA", "LA", "P")
        target_mode = "RGBA" if has_alpha else "RGB"
        if f.mode != target_mode:
            f = f.convert(target_mode)

        f.save(dest, format="WEBP", quality=quality)

    return new_width, new_height, is_animated

def _download_and_compress_image(url: str, chat_id: int) -> tuple[bool, str, str]:
    """
    Download an image from URL, check size (max 10MB), compress to WebP with max 800px on longer side.
    Preserves animation for GIFs and animated WebPs.
    Returns (success, cached_filepath_or_error, compress_info_string).
    """
    max_size = MAX_IMAGE_BYTES
    deadline = _deadline()
    tmpdir = None
    
    # Initialize fallback variables
    orig_width, orig_height = 0, 0
    orig_size_str = "0 B"
    filename = "image"
    ext_format = "JPG"
    
    try:
        req = urllib.request.Request(url, headers={'User-Agent': STANDARD_USER_AGENT})
        with _urlopen(req, timeout=10) as response:
            content_type = response.headers.get('Content-Type', '')
            
            # Check if it's an image
            is_image = any(ct in content_type.lower() for ct in IMAGE_CONTENT_TYPES)
            if not is_image:
                # Try to detect from URL extension
                parsed = urllib.parse.urlparse(url)
                path = urllib.parse.unquote(parsed.path).lower()
                if not any(path.endswith(f'.{ext}') for ext in IMAGE_EXTENSIONS):
                    return False, "Not an image", ""
            
            # Check Content-Length
            cl_str = response.headers.get('Content-Length')
            if cl_str:
                try:
                    size = int(cl_str)
                    if size > max_size:
                        return False, f"Image size exceeds 10 MB limit ({_format_size(size)})", ""
                except ValueError:
                    pass
            
            # Download image bytes (byte cap and total deadline)
            try:
                img_bytes = _read_body(response, max_size, deadline)
            except netsafe.ResponseTooLarge:
                return False, "Image size exceeds 10 MB limit", ""
            
        # Compress and convert to WebP
        try:
            img = _open_image(img_bytes)
            orig_width, orig_height = getattr(img, "original_size", img.size)  # the file's size, not the draft's
            orig_size_str = _format_size(len(img_bytes))
            
            # Determine original format
            content_type_lower = ''
            try:
                if 'Content-Type' in response.headers:
                    content_type_lower = response.headers['Content-Type'].lower()
                elif 'content-type' in response.headers:
                    content_type_lower = response.headers['content-type'].lower()
            except Exception:
                pass
            
            if 'png' in content_type_lower or url.lower().endswith('.png'):
                ext_format = 'PNG'
            elif 'gif' in content_type_lower or url.lower().endswith('.gif'):
                ext_format = 'GIF'
            elif 'webp' in content_type_lower or url.lower().endswith('.webp'):
                ext_format = 'WEBP'
            elif 'bmp' in content_type_lower or url.lower().endswith('.bmp'):
                ext_format = 'BMP'
            else:
                ext_format = 'JPG'
            
            # Get filename from URL
            parsed = urllib.parse.urlparse(url)
            path = urllib.parse.unquote(parsed.path)
            filename = os.path.basename(path) or 'image'
            
            # Save as WebP (preserving animation if animated)
            tmpdir = tempfile.mkdtemp(prefix="image_webp_")
            cached_path = os.path.join(tmpdir, "compressed.webp")
            
            new_width, new_height, is_anim = _save_image_as_webp(img, cached_path, max_dim=800, quality=80)
            
            comp_size_str = _format_size(os.path.getsize(cached_path))
            anim_tag = " Animated" if is_anim else ""
            
            # Build compress info: "file.jpg preview: 952x635 (JPG, 133 KB) -> 800x533 (WebP, 56 KB)"
            compress_info = f"{filename} preview: {orig_width}x{orig_height} ({ext_format}, {orig_size_str}) -> {new_width}x{new_height} (WebP{anim_tag}, {comp_size_str})"
            
            return True, cached_path, compress_info
        except Exception as pillow_err:
            logger.warning(f"Pillow image compression failed: {pillow_err}. Falling back to original.")
            # Fallback: save original as is
            if tmpdir:
                shutil.rmtree(tmpdir, ignore_errors=True)
            if orig_width * orig_height > MAX_IMAGE_PIXELS or not orig_width:
                # Not a decodable image (or a decompression bomb): do not forward the raw bytes
                return False, "Not a usable image", ""
            tmpdir = tempfile.mkdtemp(prefix="image_orig_")
            cached_path = os.path.join(tmpdir, f"image.{ext_format.lower()}")
            with open(cached_path, "wb") as f:
                f.write(img_bytes)
            
            return True, cached_path, f"{filename} preview: {orig_width}x{orig_height} ({ext_format}, {orig_size_str}) -> saved as-is"
            
    except Exception as e:
        logger.error(f"Failed to download/compress image {url}: {e}")
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
        return False, str(e), ""


def _send_image_to_chat(bot, accid, chat_id: int, image_path: str, compress_info: str = "", original_url: str = ""):
    """
    Send an image file to chat as attachment.
    """
    try:
        if not os.path.exists(image_path):
            logger.error(f"Image file not found: {image_path}")
            return
        
        # Send as file/attachment with info
        msg = ""
        if compress_info:
            msg += f"🖼️ {compress_info}"
        
        if original_url:
            msg += f"\n\n🔗 {original_url}"
        
        _send(bot, accid, chat_id, msg, file=image_path)
        
    except Exception as e:
        logger.error(f"Failed to send image to chat: {e}")
    finally:
        # The core copied the file when the message was sent; do not leave it in /tmp
        parent = os.path.dirname(image_path)
        if os.path.basename(parent).startswith(("image_webp_", "image_orig_")):
            shutil.rmtree(parent, ignore_errors=True)


def _do_direct_image(bot, accid, chat_id: int, url: str):
    """Worker: download, compress and send a directly linked image (never on the event thread)."""
    success, result_path, compress_info = _download_and_compress_image(url, chat_id)
    if success:
        _send_image_to_chat(bot, accid, chat_id, result_path, compress_info, url)
    else:
        logger.warning(f"Failed to download/compress image {url}: {result_path}")


def _is_safe_file(filename: str, content_type: str) -> bool:
    """
    Checks if the filename or Content-Type is a safe file.
    """
    if filename:
        if "." in filename:
            ext = filename.rsplit(".", 1)[-1].lower()
            if ext in SAFE_FILE_EXTENSIONS:
                return True
                
    ct = content_type.lower()
    safe_mime_keywords = [
        "application/pdf",
        "application/msword",
        "application/vnd.openxmlformats-officedocument",
        "application/vnd.ms-excel",
        "application/vnd.ms-powerpoint",
        "application/vnd.oasis.opendocument",
        "application/rtf",
        "text/rtf",
        "text/plain",
        "text/csv",
        "text/tab-separated-values",
        "text/markdown",
        "application/json",
        "application/x-yaml",
        "text/yaml",
        "text/xml",
        "application/xml"
    ]
    if any(keyword in ct for keyword in safe_mime_keywords):
        return True
        
    return False

def _fetch_file_headers_info(url: str) -> tuple[str, int, str]:
    """
    Fetches the headers for the URL to get filename, size, and Content-Type.
    Returns (filename, content_length, content_type).
    """
    response = None
    for ua in [STANDARD_USER_AGENT, NON_MOZILLA_USER_AGENT]:
        try:
            req = urllib.request.Request(url, headers={'User-Agent': ua})
            response = _urlopen(req, timeout=5)
            break
        except Exception as e:
            logger.warning(f"Failed to fetch headers for {url} with UA: {e}")
            
    if not response:
        return "", 0, ""
        
    try:
        headers = response.headers
        content_type = headers.get('Content-Type', '').lower()
        content_length = 0
        cl_str = headers.get('Content-Length')
        if cl_str:
            try:
                content_length = int(cl_str)
            except ValueError:
                pass
                
        # Try to extract filename from Content-Disposition
        filename = ""
        cd = headers.get('Content-Disposition')
        if cd:
            m = re.search(r'filename=["\']?(.*?)["\']?$', cd, re.IGNORECASE)
            if m:
                filename = m.group(1).split(';')[0].strip()
                filename = os.path.basename(filename)
                
        # Fallback to URL path
        if not filename:
            parsed = urllib.parse.urlparse(url)
            path = urllib.parse.unquote(parsed.path)
            filename = os.path.basename(path)
            
        if not filename:
            filename = "file"
            
        return filename, content_length, content_type
    except Exception as e:
        logger.warning(f"Error parsing headers for {url}: {e}")
        return "", 0, ""
    finally:
        try:
            response.close()
        except:
            pass

def _detect_and_get_file_info(url: str) -> tuple[bool, str, int]:
    """
    Determines if the URL is a safe file, and returns (is_file, filename, size_bytes).
    """
    # 1. Fast check by extension
    is_file_ext, filename, ext = _get_url_file_info_by_ext(url)
    
    # 2. Fetch headers to get/validate content-type and size
    fname, size, ctype = _fetch_file_headers_info(url)
    
    if is_file_ext or _is_safe_file(fname or filename, ctype):
        final_filename = fname or filename or "file"
        return True, final_filename, size
        
    return False, "", 0

_CAPTION_UNSAFE = re.compile(r"[\x00-\x1f\x7f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


def _caption_text(text, limit: int = 200) -> str:
    """Text taken from a web page, made safe for a chat caption: [ and ] become ( and ) so it
    cannot end a link label, no line breaks or bidi controls, one line of at most `limit` characters."""
    cleaned = _CAPTION_UNSAFE.sub(" ", str(text or "")).replace("[", "(").replace("]", ")")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        cleaned = cleaned[:limit - 1].rstrip() + "…"
    return cleaned


def _clean_filename(filename: str) -> str:
    cleaned = re.sub(r'[^a-zA-Z0-9._-]', '_', filename)
    cleaned = cleaned.strip('_')
    return cleaned or "file"

def _download_file(url: str, output_path: str) -> tuple[bool, str]:
    """
    Downloads the file from URL to output_path.
    Enforces a maximum size limit of 50 MB during download.
    Returns (success, error_message).
    """
    max_size = 50 * 1024 * 1024 # 50 MB
    
    response = None
    for ua in [STANDARD_USER_AGENT, NON_MOZILLA_USER_AGENT]:
        try:
            req = urllib.request.Request(url, headers={'User-Agent': ua})
            with netsafe.limits(header=30, total=DOWNLOAD_DEADLINE + 30):
                response = _urlopen(req, timeout=15)
            break
        except Exception as e:
            logger.warning(f"Download attempt failed for {url} with UA: {e}")
            
    if not response:
        return False, "Failed to connect to the remote server."
        
    try:
        cl = response.headers.get('Content-Length')
        if cl:
            try:
                if int(cl) > max_size:
                    return False, f"File size exceeds the 50 MB limit."
            except ValueError:
                pass
                
        download_deadline = _deadline(DOWNLOAD_DEADLINE)
        try:
            with open(output_path, 'wb') as f:
                for chunk in netsafe.iter_chunks(response, max_size, download_deadline):
                    f.write(chunk)
        except netsafe.ResponseTooLarge:
            return False, "File size exceeds the 50 MB limit."
        except netsafe.DeadlineExceeded:
            return False, "The download took too long."
                
        return True, ""
    except Exception as e:
        logger.error(f"Error downloading file {url}: {e}")
        return False, str(e)
    finally:
        try:
            response.close()
        except:
            pass

def _is_valid_image_url(image_url: str | None, resolve: bool = False) -> bool:
    """
    Checks if an image URL is a valid, downloadable public HTTP/HTTPS URL.
    Rejects:
      - None, empty, or non-string values
      - Non-HTTP/HTTPS schemes (blob:, data:, javascript:, file:, about:, etc.)
      - URLs without a valid hostname
      - Localhost, loopback, private, CGNAT, reserved, or internal hosts/IPs
        (except a picture the configured OGINSTAGRAM_HOST instance named on itself)
      - With resolve=True also names that resolve to such addresses or do not resolve
      - SVG vector images
    Without resolve there is no DNS lookup; the download itself is pinned to a validated address.
    """
    if not image_url or not isinstance(image_url, str):
        return False

    url_clean = image_url.strip()
    url_lower = url_clean.lower()

    if url_lower.startswith(("blob:", "data:", "javascript:", "file:", "about:")):
        return False

    try:
        host = netsafe.url_host(url_clean)
        if not host:
            return False
        parsed = urllib.parse.urlparse(url_clean)
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        with _instance_access(url_clean):
            if netsafe.static_host_blocked(host, block_example=False, port=port):
                return False
            if resolve:
                try:
                    netsafe.resolve_public(host, port)
                except netsafe.BlockedAddressError:
                    return False

        # Reject SVG images
        path = urllib.parse.unquote(parsed.path).lower()
        if path.endswith(".svg"):
            return False

        return True
    except Exception:
        return False

def _decode_html(html_bytes: bytes, response_headers=None) -> str:
    """
    Decodes html_bytes by detecting the charset from response headers or
    meta tags in HTML. Fallback to utf-8.
    """
    charset = None
    
    # 1. Try to get charset from response headers
    if response_headers:
        try:
            charset = response_headers.get_content_charset()
        except Exception:
            pass

    # 2. If not found in headers, check first 8KB of html_bytes for meta tags
    if not charset:
        try:
            # Decode a prefix using latin-1 (safe for all bytes) to inspect HTML
            chunk = html_bytes[:8192].decode('latin-1', errors='ignore')
            
            # Match <meta charset="...">
            m = re.search(r'<meta\s+charset=["\']?([a-zA-Z0-9_-]+)', chunk, re.IGNORECASE)
            if m:
                charset = m.group(1)
            else:
                # Match <meta http-equiv="Content-Type" content="...; charset=...">
                m = re.search(r'http-equiv=["\']Content-Type["\'][^>]*content=["\'][^"\']*charset=([a-zA-Z0-9_-]+)', chunk, re.IGNORECASE)
                if not m:
                    m = re.search(r'content=["\'][^"\']*charset=([a-zA-Z0-9_-]+)["\'][^>]*http-equiv=["\']Content-Type["\']', chunk, re.IGNORECASE)
                if m:
                    charset = m.group(1)
        except Exception as e:
            logger.debug(f"Failed to extract charset from meta tags: {e}")

    # Fallback to utf-8 if still not found
    if not charset:
        charset = 'utf-8'

    # Try decoding
    try:
        return html_bytes.decode(charset, errors='ignore')
    except Exception as e:
        logger.debug(f"Failed decoding HTML using {charset}: {e}")
        try:
            return html_bytes.decode('utf-8', errors='ignore')
        except Exception:
            return html_bytes.decode('latin-1', errors='ignore')

def compress_image(image_bytes: bytes, max_width=800, quality=70) -> bytes:
    """Compresses an image to WebP, resizing if wider than max_width, preserving animation if present."""
    try:
        img = _open_image(image_bytes)
        out_io = io.BytesIO()
        _save_image_as_webp(img, out_io, max_dim=max_width, quality=quality)
        return out_io.getvalue()
    except Exception as e:
        logger.warning(f"Failed to compress image: {e}")
        return image_bytes

def _download_image_bytes(image_url: str, deadline: float | None = None) -> bytes | None:
    """Downloads image bytes (at most 10 MB, within a total deadline), trying fallback User-Agents."""
    with _instance_access(image_url):
        return _fetch_image_bytes(image_url, deadline)


def _fetch_image_bytes(image_url: str, deadline: float | None) -> bytes | None:
    if not _is_valid_image_url(image_url):
        logger.debug(f"Skipping invalid or non-fetchable image URL: {image_url}")
        return None
    if deadline is None:
        deadline = _deadline()
    is_bot_service = any(k in image_url.lower() for k in ("instagram", "kkclip", "vxinsta", "tiktok", "twitter", "x.com", "fxtwitter", "vxtwitter", "rapidcdn"))
    user_agents = [BOT_USER_AGENT, STANDARD_USER_AGENT, NON_MOZILLA_USER_AGENT] if is_bot_service else [STANDARD_USER_AGENT, BOT_USER_AGENT, NON_MOZILLA_USER_AGENT]
    for ua in user_agents:
        if time.monotonic() >= deadline:
            break
        try:
            req = urllib.request.Request(image_url, headers={'User-Agent': ua})
            with _urlopen(req, timeout=8) as response:
                content_type = response.headers.get('Content-Type', '')
                if 'image' in content_type.lower() or response.status == 200:
                    return _read_body(response, MAX_IMAGE_BYTES, deadline)
        except urllib.error.HTTPError as e:
            logger.debug(f"Failed to fetch image {image_url} with UA {ua}: {e}")
            if 400 <= e.code < 500 and e.code != 403:
                break  # 404, 410, 429, ...: another User-Agent will not help; do not hammer the host
        except netsafe.ResponseTooLarge as e:
            logger.debug(f"Image {image_url} too large: {e}")
            break
        except Exception as e:
            logger.debug(f"Failed to fetch image {image_url} with UA {ua}: {e}")
    return None

def _inline_soup_images(soup, url: str):
    """
    Finds all img tags in soup, downloads, compresses, and inlines them as Base64.
    Removes responsive attributes (srcset, sizes, lazy-loading data-src) to force browser
    to render the inlined src data URL.
    """
    import base64
    import urllib.parse

    fetched = 0
    fetched_bytes = 0
    results: dict[str, str | None] = {}
    inline_deadline = _deadline(INLINE_IMAGES_DEADLINE)
    for img in list(soup.find_all('img')):
        # Support lazy loading placeholders by checking data-src
        img_src = img.get('src') or img.get('data-src')
        if not img_src:
            img.decompose()
            continue
        if img_src.lower().startswith(('blob:', 'javascript:')):
            img.decompose()
            continue
        if img_src.startswith('data:'):
            # Clean up responsive attributes anyway
            for attr in ['srcset', 'sizes', 'data-src', 'data-srcset']:
                if attr in img.attrs:
                    del img[attr]
            continue
            
        absolute_img_url = urllib.parse.urljoin(url, img_src)
        if not _is_valid_image_url(absolute_img_url):
            img.decompose()
            continue
        success = False
        try:
            if absolute_img_url in results:  # the same image twice: reuse the first result
                data_uri = results[absolute_img_url]
            elif (fetched >= MAX_INLINE_IMAGES or fetched_bytes >= MAX_INLINE_IMAGE_TOTAL
                  or time.monotonic() >= inline_deadline):
                data_uri = None  # budget used up: the rest of the images are dropped, not fetched
            else:
                fetched += 1
                data_uri = None
                img_bytes = _download_image_bytes(absolute_img_url, inline_deadline)
                if img_bytes:
                    fetched_bytes += len(img_bytes)
                    compressed = compress_image(img_bytes, max_width=800, quality=70)
                    mime_type = "image/webp" if compressed.startswith(b"RIFF") else "image/jpeg"
                    b64_str = base64.b64encode(compressed).decode('utf-8')
                    data_uri = f"data:{mime_type};base64,{b64_str}"
                results[absolute_img_url] = data_uri
            if data_uri:
                img['src'] = data_uri
                success = True
        except Exception as img_err:
            logger.warning(f"Could not inline/compress image {absolute_img_url}: {img_err}")
            
        if success:
            # Clean up responsive attributes that can bypass/override the inlined src
            for attr in ['srcset', 'sizes', 'data-src', 'data-srcset']:
                if attr in img.attrs:
                    del img[attr]
        else:
            img.decompose()

_ACTIVE_TAGS = ("script", "iframe", "frame", "frameset", "object", "embed", "applet", "form", "base", "meta", "link", "noscript")


def _process_soup_links(soup):
    """
    Finds all a tags in soup and sets target='_blank' and rel='noopener noreferrer'
    so external links open in system browser without triggering WebXDC CSP errors.
    Also drops active content from the page body: script-like tags, on* event attributes
    and javascript:/data: link targets (the reader template adds a CSP as a second layer).
    """
    for tag in soup.find_all(_ACTIVE_TAGS):
        tag.decompose()
    for el in soup.find_all(True):
        for attr in list(el.attrs):
            name = attr.lower()
            if name.startswith("on") or name in ("srcdoc", "formaction"):
                del el.attrs[attr]
            elif name in ("href", "src", "xlink:href", "action") and isinstance(el.attrs.get(attr), str):
                val = re.sub(r"[\x00-\x20]+", "", el.attrs[attr]).lower()
                if val.startswith(("javascript:", "vbscript:")) or (name == "href" and val.startswith("data:")):
                    del el.attrs[attr]
    for a in soup.find_all('a', href=True):
        a['target'] = '_blank'
        a['rel'] = 'noopener noreferrer'

def _download_page_html(url: str) -> tuple[str | None, str | None]:
    """
    Downloads page HTML using standard and fallback User-Agents.
    Returns (html_str, error_msg).
    """
    import urllib.request
    import urllib.error
    
    html_str = None
    error_msg = None
    deadline = _deadline(30)
    
    for ua in [STANDARD_USER_AGENT, NON_MOZILLA_USER_AGENT]:
        if time.monotonic() >= deadline:
            break
        try:
            req = urllib.request.Request(url, headers={'User-Agent': ua})
            with _urlopen(req, timeout=15) as response:
                content_type = response.headers.get('Content-Type', '')
                if 'text/html' not in content_type.lower():
                    continue
                html_bytes = _read_body(response, MAX_HTML_BYTES, deadline)
                decoded = _decode_html(html_bytes, response.headers)
                
                # Check for Anubis
                if "Protected by Anubis" in decoded or "anubis.techaro.lol" in decoded:
                    logger.warning(f"Anubis challenge detected in HTML with User-Agent: {ua}")
                    error_msg = "Blocked by Anubis protection"
                    continue
                    
                html_str = decoded
                error_msg = None
                break
        except urllib.error.HTTPError as e:
            error_msg = f"HTTP Error {e.code}: {e.reason}"
        except netsafe.ResponseTooLarge:
            error_msg = "The page is too large"
            break  # another User-Agent gets the same page
        except Exception as e:
            error_msg = str(e)
            
    return html_str, error_msg

READABILITY_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">
    <title>{title}</title>
    <style>
        :root {{
            --bg-color: #f7f9fa;
            --text-color: #1a1a1a;
            --card-bg: #ffffff;
            --link-color: #0076ff;
            --border-color: #e1e8ed;
            --muted-color: #657786;
            --font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
        }}
        @media (prefers-color-scheme: dark) {{
            :root {{
                --bg-color: #15202b;
                --text-color: #f7f9fa;
                --card-bg: #192734;
                --link-color: #1b95e0;
                --border-color: #38444d;
                --muted-color: #8899a6;
            }}
        }}
        body {{
            background-color: var(--bg-color);
            color: var(--text-color);
            font-family: var(--font-family);
            line-height: 1.6;
            margin: 0;
            padding: 0;
            display: flex;
            justify-content: center;
        }}
        .container {{
            max-width: 700px;
            width: 100%;
            margin: 40px 20px;
            background: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 16px;
            padding: 40px;
            box-shadow: 0 4px 12px rgba(0,0,0,0.05);
            box-sizing: border-box;
        }}
        @media (max-width: 600px) {{
            .container {{
                margin: 0;
                border-radius: 0;
                border: none;
                padding: 20px;
            }}
        }}
        header {{
            margin-bottom: 30px;
            border-bottom: 1px solid var(--border-color);
            padding-bottom: 20px;
        }}
        h1 {{
            font-size: 2.2rem;
            margin-top: 0;
            margin-bottom: 10px;
            line-height: 1.25;
        }}
        .meta {{
            font-size: 0.9rem;
            color: var(--muted-color);
        }}
        .meta a {{
            color: var(--link-color);
            text-decoration: none;
        }}
        .meta a:hover {{
            text-decoration: underline;
        }}
        .content img {{
            max-width: 100%;
            height: auto;
            border-radius: 8px;
            margin: 20px 0;
            display: block;
        }}
        .content a {{
            color: var(--link-color);
            text-decoration: none;
        }}
        .content a:hover {{
            text-decoration: underline;
        }}
        .content p {{
            margin-bottom: 1.5em;
        }}
        .content blockquote {{
            border-left: 4px solid var(--link-color);
            padding-left: 20px;
            margin: 20px 0;
            color: var(--muted-color);
            font-style: italic;
        }}
        .content pre {{
            background-color: var(--bg-color);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 15px;
            overflow-x: auto;
            font-family: SFMono-Regular, Consolas, "Liberation Mono", Menlo, monospace;
            font-size: 0.9rem;
        }}
        .content code {{
            font-family: SFMono-Regular, Consolas, "Liberation Mono", Menlo, monospace;
            background-color: var(--bg-color);
            padding: 2px 6px;
            border-radius: 4px;
            font-size: 0.9rem;
        }}
        .content pre code {{
            padding: 0;
            background-color: transparent;
            border-radius: 0;
        }}
    </style>
</head>
<body>
    <article class="container">
        <header>
            <h1>{title}</h1>
            <div class="meta">
                Original URL: <a href="{url}" target="_blank" rel="noopener noreferrer">{domain}</a>
            </div>
        </header>
        <div class="content">
            {content}
        </div>
        <hr style="border: none; border-top: 1px solid var(--border-color); margin-top: 30px; margin-bottom: 20px;">
        <footer style="font-size: 0.85rem; color: var(--muted-color); text-align: center;">
            Page downloaded at {downloaded_at} by <a href="https://git.gluek.info/gluek/deltachat_webpreview" target="_blank" rel="noopener noreferrer" style="color: var(--link-color); text-decoration: none;">Delta Chat WebPreview Bot</a>.
        </footer>
    </article>
</body>
</html>
"""

def _render_reader_html(title, url, domain, content, downloaded_at) -> str:
    """Fill the reader template. Title, URL and domain come from the web page, so they are escaped."""
    import html as _html
    return READABILITY_HTML_TEMPLATE.format(
        title=_html.escape(str(title or ""), quote=True),
        url=_html.escape(str(url or ""), quote=True),
        domain=_html.escape(str(domain or ""), quote=True),
        content=content,
        downloaded_at=downloaded_at,
    )


def _generate_readability_preview(url: str, output_path: str) -> tuple[bool, str]:
    """
    Generates a readability preview file at output_path.
    Returns (success, error_msg_or_title).
    """
    try:
        from readability import Document
        from bs4 import BeautifulSoup
        import base64
        import urllib.parse
        
        widget_patterns = [
            re.compile(r"\bpoll\b|poll-container|article-poll", re.I),
            re.compile(r"comment|disqus|shoutbox", re.I),
            re.compile(r"social|share|recommend|related", re.I),
            re.compile(r"promo|banner|sponsor|advertising|advert", re.I),
            re.compile(r"\bfoot\b|\bheader\b|\bmenu\b|\bnav\b", re.I),
        ]
        
        html_str, err = _download_page_html(url)
        success = False
        title = "Webpage Preview"
        summary = ""

        if html_str:
            try:
                # Pre-clean the HTML of obvious boilerplate/non-content widgets to improve readability extraction
                try:
                    soup_clean = BeautifulSoup(html_str, BS_PARSER)
                    # 1. Drop structural tags
                    for tag_name in ["header", "footer", "nav", "aside"]:
                        for el in list(soup_clean.find_all(tag_name)):
                            el.decompose()
                    
                    to_decompose = []
                    for pattern in widget_patterns:
                        for el in soup_clean.find_all(class_=pattern):
                            to_decompose.append(el)
                        for el in soup_clean.find_all(id=pattern):
                            to_decompose.append(el)
                            
                    for el in to_decompose:
                        if el.parent is not None:
                            el.decompose()
                    
                    # 3. Unwrap namespace wrapper divs (e.g. <div xmlns="http://www.w3.org/1999/xhtml">)
                    # that can confuse readability scoring or cause it to delete the wrapper
                    for el in list(soup_clean.find_all("div")):
                        if el.parent is not None and el.has_attr('xmlns'):
                            el.unwrap()
                    
                    html_str = str(soup_clean)
                except Exception as clean_err:
                    logger.warning(f"Failed to pre-clean HTML: {clean_err}")

                doc = Document(html_str)
                title = doc.title() or "Webpage Preview"
                summary = doc.summary(html_partial=True)
                if summary:
                    text_content = BeautifulSoup(summary, BS_PARSER).get_text().strip()
                    if len(text_content) >= 150:
                        success = True
            except Exception as e:
                logger.warning(f"Standard readability failed: {e}")

        if not success:
            logger.info(f"Standard readability failed or was empty for {url}. Attempting Jina Reader HTML fallback...")
            _, _, jina_html, _ = _fetch_from_jina(url, return_html=True)
            if jina_html:
                try:
                    soup_clean = BeautifulSoup(jina_html, BS_PARSER)
                    # 1. Drop structural tags
                    for tag_name in ["header", "footer", "nav", "aside"]:
                        for el in list(soup_clean.find_all(tag_name)):
                            el.decompose()
                    
                    # 2. Decompose widgets matching common non-content patterns in class/id
                    to_decompose = []
                    for pattern in widget_patterns:
                        for el in soup_clean.find_all(class_=pattern):
                            to_decompose.append(el)
                        for el in soup_clean.find_all(id=pattern):
                            to_decompose.append(el)
                            
                    for el in to_decompose:
                        if el.parent is not None:
                            el.decompose()
                    
                    # 3. Unwrap namespace wrapper divs
                    for el in list(soup_clean.find_all("div")):
                        if el.parent is not None and el.has_attr('xmlns'):
                            el.unwrap()
                    
                    jina_html_cleaned = str(soup_clean)
                    doc = Document(jina_html_cleaned)
                    title = doc.title() or "Webpage Preview"
                    summary = doc.summary(html_partial=True)
                    if summary:
                        text_content = BeautifulSoup(summary, BS_PARSER).get_text().strip()
                        if len(text_content) >= 150:
                            success = True
                except Exception as jina_html_err:
                    logger.warning(f"Readability failed on Jina HTML: {jina_html_err}")

        if not success:
            logger.info(f"Jina Reader HTML fallback failed or was empty. Attempting Jina Reader Markdown fallback...")
            jina_title, _, jina_markdown, jina_warning = _fetch_from_jina(url, return_html=False)
            if jina_markdown:
                title = jina_title or "Webpage Preview"
                cleaned_md = _clean_jina_markdown(jina_markdown, title)
                summary = markdown_to_html(cleaned_md)
                success = True

        if not success:
            return False, err or "Readability failed to extract meaningful content from this page"
            
        soup = BeautifulSoup(summary, BS_PARSER)
        
        _inline_soup_images(soup, url)
        _process_soup_links(soup)
                
        # Format templates
        import datetime
        downloaded_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M GMT")
        domain = urllib.parse.urlparse(url).netloc or "webpage"
        final_html = _render_reader_html(
            title=title,
            url=url,
            domain=domain,
            content=str(soup),
            downloaded_at=downloaded_at
        )
        
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(final_html)
            
        return True, title
    except Exception as e:
        logger.error(f"Error in _generate_readability_preview: {e}")
        return False, str(e)

# A base64 image in a src attribute, as monolith writes it. Searched for in the raw bytes: the page
# is not parsed into a tree, which costs many times its size in memory.
_INLINE_IMAGE_SRC = re.compile(
    rb"""(?<![\w-])src\s*=\s*(["'])(data:image/[\w.+-]+(?:;[\w.+=-]+){0,3};base64,)([A-Za-z0-9+/=\s]+)\1""",
    re.IGNORECASE)


def compress_monolith_html(filepath: str):
    """
    Reads monolith HTML, finds all base64-encoded img tags,
    compresses the images, and writes them back. Everything else is copied byte for byte.
    """
    tmp_path = filepath + ".tmp"
    try:
        if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
            return

        with open(filepath, "rb") as f:
            content = f.read()

        view = memoryview(content)
        done = 0        # bytes of content already written out
        tag_start = -1  # the last "<" before the current match
        searched = 0
        changed = False
        with open(tmp_path, "wb") as out:
            for match in _INLINE_IMAGE_SRC.finditer(content):
                lt = content.rfind(b"<", searched, match.start())
                if lt >= 0:
                    tag_start = lt
                searched = match.start()
                if tag_start < 0 or content[tag_start:tag_start + 4].lower() != b"<img":
                    continue
                try:
                    img_bytes = base64.b64decode(match.group(3))
                    # Only compress if it is reasonably large, e.g. > 10KB
                    if len(img_bytes) <= 10 * 1024:
                        continue
                    compressed = compress_image(img_bytes, max_width=800, quality=70)
                    if len(compressed) >= len(img_bytes):
                        continue
                    mime_type = b"image/webp" if compressed.startswith(b"RIFF") else b"image/jpeg"
                    out.write(view[done:match.start(2)])
                    out.write(b"data:" + mime_type + b";base64,")
                    out.write(base64.b64encode(compressed))
                    done = match.end(3)
                    changed = True
                except Exception as e:
                    logger.warning(f"Error compressing monolith base64 image: {e}")
            if changed:
                out.write(view[done:])

        if changed:
            orig_size = len(content)
            os.replace(tmp_path, filepath)
            comp_size = os.path.getsize(filepath)
            logger.info(f"Successfully compressed images in monolith HTML file {filepath} ({_format_size(orig_size)} -> {_format_size(comp_size)})")
    except Exception as e:
        logger.error(f"Error post-processing monolith file {filepath}: {e}")
    finally:
        with contextlib.suppress(OSError):
            os.remove(tmp_path)

# Link types that make a browser contact another server by itself; a Content-Security-Policy does not
# stop them.
_CONNECTION_HINTS = (b"preconnect", b"dns-prefetch", b"prefetch", b"prerender")
_MAX_FRAME_DEPTH = 6
# Tags and attributes as monolith writes them (it puts each frame into a data: URL or srcdoc).
_LINK_TAG = re.compile(rb"""<link(?=[\s/>])(?:[^<>"']+|"[^"]*"|'[^']*')*+>""", re.IGNORECASE)
_TAG_ATTRIBUTE = re.compile(rb"""([^\s"'<>/=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'<>]+))?""")
_FRAME_URL = re.compile(rb"""(?<![\w-])(src|data)\s*=\s*"data:text/html([^",]*),([^"]*)\"""", re.IGNORECASE)
_FRAME_SRCDOC = re.compile(rb"""(?<![\w-])srcdoc\s*=\s*"([^"]*)\"""", re.IGNORECASE)


def _unescape_attribute(value: bytes) -> bytes:
    for entity, char in ((b"&quot;", b'"'), (b"&lt;", b"<"), (b"&gt;", b">"), (b"&nbsp;", b"\xc2\xa0"), (b"&amp;", b"&")):
        value = value.replace(entity, char)
    return value


def _link_without_hints(match) -> bytes:
    """The <link> tag with the connection hints taken out of its rel; the tag itself stays."""
    tag = match[0]
    for attribute in _TAG_ATTRIBUTE.finditer(tag, len(b"<link")):
        value = attribute[2]
        if attribute[1].lower() != b"rel" or value is None:
            continue
        quote = value[:1] if value[:1] in (b'"', b"'") else b""
        words = _unescape_attribute(value[1:-1] if quote else value).replace(b'"', b"").replace(b"'", b"").split()
        kept = [w for w in words if w.lower() not in _CONNECTION_HINTS]
        if len(kept) == len(words):
            break
        new = quote + b" ".join(kept) + quote if quote else b" ".join(kept) or b"none"
        return tag[:attribute.start(2)] + new + tag[attribute.end(2):]
    return tag


def _without_connection_hints(page: bytes, depth: int = 0) -> bytes:
    """A monolith page and the frames inside it, without connection hints. Other bytes stay as they are."""
    def frame_url(match):
        attribute, header, body = match[1], match[2], _unescape_attribute(match[3])
        if depth >= _MAX_FRAME_DEPTH:
            return attribute + b'="data:,"'
        encoded = header.lower().endswith(b";base64")
        try:
            inner = base64.b64decode(body) if encoded else urllib.parse.unquote_to_bytes(body)
        except ValueError:
            return attribute + b'="data:,"'
        cleaned = _without_connection_hints(inner, depth + 1)
        if cleaned == inner:
            return match[0]
        if encoded:
            header = header[:-len(b";base64")]
        return attribute + b'="data:text/html' + header + b";base64," + base64.b64encode(cleaned) + b'"'

    def srcdoc(match):
        if depth >= _MAX_FRAME_DEPTH:
            return b'srcdoc=""'
        inner = _unescape_attribute(match[1])
        cleaned = _without_connection_hints(inner, depth + 1)
        if cleaned == inner:
            return match[0]
        return b'srcdoc="' + cleaned.replace(b"&", b"&amp;").replace(b'"', b"&quot;") + b'"'

    page = _FRAME_SRCDOC.sub(srcdoc, page)
    page = _FRAME_URL.sub(frame_url, page)
    return _LINK_TAG.sub(_link_without_hints, page)


def drop_connection_hints(filepath: str):
    """Rewrite a monolith output file without connection hints."""
    try:
        with open(filepath, "rb") as f:
            content = f.read()
        cleaned = _without_connection_hints(content)
        if cleaned != content:
            with open(filepath, "wb") as f:
                f.write(cleaned)
    except Exception as e:
        logger.error(f"Error post-processing monolith file {filepath}: {e}")


def _is_anubis_blocked(filepath: str) -> bool:

    """Check if the downloaded page is an Anubis challenge/block page."""
    try:
        if not os.path.exists(filepath) or os.path.getsize(filepath) == 0:
            return False
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            # Read first 128KB to detect Anubis signature
            content = f.read(128 * 1024)
            signatures = [
                "Protected by Anubis",
                "Testing to determine if you are a bot!",
                "anubis.techaro.lol"
            ]
            for sig in signatures:
                if sig in content:
                    return True
    except Exception as e:
        logger.warning(f"Error checking Anubis status on file {filepath}: {e}")
    return False

_processed_msg_ids = collections.OrderedDict()
_processed_msg_lock = threading.Lock()

def _is_duplicate_msg(msg_id: int, handler: str) -> bool:
    with _processed_msg_lock:
        key = f"{handler}_{msg_id}"
        if key in _processed_msg_ids:
            return True
        _processed_msg_ids[key] = True
        while len(_processed_msg_ids) > 1000:
            _processed_msg_ids.popitem(last=False)
        return False

def _is_bot_blocked(bot, accid, msg) -> bool:
    """Return True if the message is from a bot and that bot is NOT whitelisted in ALLOWED_BOT_EMAILS."""
    is_bot = getattr(msg, 'is_bot', False) is True
    if not is_bot:
        try:
            c = bot.rpc.get_contact(accid, msg.from_id)
            if getattr(c, 'is_bot', False) is True:
                is_bot = True
        except Exception:
            pass
    if not is_bot:
        return False
        
    allowed_bots_env = os.environ.get("ALLOWED_BOT_EMAILS", "")
    allowed_bots = [e.strip().lower() for e in allowed_bots_env.split(",") if e.strip()]
    
    try:
        contact = bot.rpc.get_contact(accid, msg.from_id)
        sender_email = contact.address.lower().strip() if contact and contact.address else ""
    except Exception:
        sender_email = ""
        
    if sender_email and sender_email in allowed_bots:
        return False  # Allowed
        
    return True  # Blocked

# ── Admin helpers (matching other bots) ──

def _get_contact_fingerprint(bot, accid, contact_id, contact=None):
    """The contact's key fingerprint, or None; see dc_fingerprint. `contact` is unused, kept for callers."""
    return dc_fingerprint.get_contact_fingerprint(bot.rpc, accid, contact_id)

_ADMIN_CACHE_TTL = 60.0
_admin_cache: dict[int, tuple[float, bool]] = {}
_admin_cache_lock = threading.Lock()


def _forget_admin_cache():
    """Call after the admin settings change (initadmin, set_admin)."""
    with _admin_cache_lock:
        _admin_cache.clear()


def _is_dc_admin(bot, accid, contact_id) -> bool:
    """Check if the given contact is the bot administrator.

    Only the key fingerprint counts, never the address: without a stored fingerprint there is no
    admin until one is claimed with /initadmin or entered with set_admin.py.
    The answer is cached for a minute per contact: this runs for almost every message.
    """
    if contact_id <= 9:  # System contacts are never admin
        return False
    now = time.monotonic()
    with _admin_cache_lock:
        hit = _admin_cache.get(contact_id)
        if hit and now - hit[0] < _ADMIN_CACHE_TTL:
            return hit[1]
    result = _is_dc_admin_uncached(bot, accid, contact_id)
    with _admin_cache_lock:
        if len(_admin_cache) > 2000:
            _admin_cache.clear()
        _admin_cache[contact_id] = (now, result)
    return result


def _is_dc_admin_uncached(bot, accid, contact_id) -> bool:
    try:
        admin_fp = database.get_admin_fingerprint()
        if admin_fp:
            c_fp = _get_contact_fingerprint(bot, accid, contact_id)
            return bool(c_fp) and admin_fp.upper() in c_fp.upper().split(',')
    except Exception as e:
        logger.error(f"Critical error in admin check: {e}")
    return False

def _is_rate_limited(bot, accid, from_id) -> bool:
    """Return True if the user is rate-limited, otherwise record request and return False.

    The in-memory table is looked at first; the admin check (RPC, database) is only needed for
    a user who would be limited.
    """
    now = time.time()
    with _rate_limit_lock:
        last = _user_rate_limits.get(from_id, 0)
        limited = now - last < RATE_LIMIT_SECONDS
        if not limited:
            _user_rate_limits[from_id] = now
            if len(_user_rate_limits) > 1000:
                cutoff = now - 3600
                expired = [uid for uid, ts in _user_rate_limits.items() if ts < cutoff]
                for uid in expired:
                    _user_rate_limits.pop(uid, None)
    if limited and _is_dc_admin(bot, accid, from_id):
        return False
    return limited


# ── Work limits: concurrency, queue length, hourly budgets (audit finding 5) ──
WEB_JOB_SLOTS = _env_int("WEB_JOB_SLOTS", 4, 1, 32)              # fetch/preview jobs running at once
MONOLITH_SLOTS = _env_int("MONOLITH_SLOTS", 1, 1, 8)             # /archive and /previewjs at once
JOB_QUEUE_LIMIT = _env_int("JOB_QUEUE_LIMIT", 24, 1, 1000)       # running + waiting jobs; more are refused
JOB_WAIT_SECONDS = 300
HEAVY_HOURLY_GLOBAL = _env_int("HEAVY_HOURLY_GLOBAL", 200, 1, 100000)   # /preview /archive /webxdc /download /keep, all chats
HEAVY_HOURLY_CHAT = _env_int("HEAVY_HOURLY_CHAT", 40, 1, 100000)        # the same, per chat
KEEP_HOURLY_LIMIT = _env_int("KEEP_HOURLY_LIMIT", 30, 1, 100000)        # archive.org / archive.today submissions per hour
CACHE_MAX_BYTES = _env_int("CACHE_MAX_MB", 1024, 16, 1_000_000) * 1024 * 1024
MIN_FREE_DISK_PERCENT = _env_int("MIN_FREE_DISK_PERCENT", 10, 0, 90)

HEAVY_JOB_SLOTS = _env_int("HEAVY_JOB_SLOTS", 3, 1, 32)         # /preview /webxdc /download /keep /tldr /ai at once
# Three pools, so that one kind of slow work cannot starve the others: automatic link previews
# and direct images ("auto"), commands ("heavy"), and one monolith run at a time ("archive").
_pools = {
    "auto": threading.BoundedSemaphore(WEB_JOB_SLOTS),
    "heavy": threading.BoundedSemaphore(HEAVY_JOB_SLOTS),
    "archive": threading.BoundedSemaphore(MONOLITH_SLOTS),
}
_pool_pending = {"auto": 0, "heavy": 0, "archive": 0}
_jobs_lock = threading.Lock()
_job_ctx = threading.local()
_heavy_log: dict[str, collections.deque] = {}
_heavy_lock = threading.Lock()


def _current_user_id():
    return getattr(_job_ctx, "user_id", None)


def _hourly_budget_ok(key: str, limit: int, now: float | None = None) -> bool:
    """Sliding one-hour window for one key; records the use when it is allowed."""
    return _hourly_budgets_ok([(key, limit)], now)


def _hourly_budgets_ok(keys_limits, now: float | None = None) -> bool:
    """Sliding one-hour windows: allowed only if every key has room, and then recorded in all of them
    (a refusal by one budget does not use up the others)."""
    now = time.time() if now is None else now
    with _heavy_lock:
        windows = []
        for key, limit in keys_limits:
            dq = _heavy_log.setdefault(key, collections.deque())
            while dq and dq[0] < now - 3600:
                dq.popleft()
            if len(dq) >= limit:
                return False
            windows.append(dq)
        for dq in windows:
            dq.append(now)
        if len(_heavy_log) > 2000:
            for k in [k for k, v in _heavy_log.items() if not v or v[-1] < now - 3600]:
                _heavy_log.pop(k, None)
        return True


def _start_job(target, args=(), user_id=None, chat_id=None, heavy: bool = False, pool: str | None = None) -> bool:
    """Run target(*args) on a worker thread, within the global limits. False means refused.

    Each pool runs a fixed number of jobs at once; running plus waiting jobs per pool are capped at
    JOB_QUEUE_LIMIT (a flood is refused, not queued without end); `heavy` jobs also count against
    an hourly budget for all chats and for their chat. Default pool: "heavy" for heavy jobs, else "auto".
    """
    pool = pool or ("heavy" if heavy else "auto")
    if heavy:
        budgets = [("heavy:*", HEAVY_HOURLY_GLOBAL)]
        if chat_id is not None:
            budgets.append((f"heavy:{chat_id}", HEAVY_HOURLY_CHAT))
        if not _hourly_budgets_ok(budgets):
            return False
    with _jobs_lock:
        if _pool_pending[pool] >= JOB_QUEUE_LIMIT:
            return False
        _pool_pending[pool] += 1
    slots = _pools[pool]

    def run():
        try:
            if not slots.acquire(timeout=JOB_WAIT_SECONDS):
                logger.warning(f"Job dropped: waited too long for a free {pool} slot")
                return
            try:
                _job_ctx.user_id = user_id
                _job_ctx.jina_gave_up = False
                target(*args)
            except Exception as e:
                logger.error(f"Job {getattr(target, '__name__', target)} failed: {e}")
            finally:
                _job_ctx.user_id = None
                _job_ctx.jina_gave_up = False  # a give-up in this job must not leak into the next one on this thread
                slots.release()
        finally:
            with _jobs_lock:
                _pool_pending[pool] -= 1

    threading.Thread(target=run, daemon=True).start()
    return True


def _start_job_or_react(bot, accid, msg_id, target, args=(), user_id=None, chat_id=None, heavy: bool = False, pool: str | None = None) -> bool:
    ok = _start_job(target, args, user_id=user_id, chat_id=chat_id, heavy=heavy, pool=pool)
    if not ok:
        logger.warning(f"Job {getattr(target, '__name__', target)} refused (queue full or hourly budget used)")
        if msg_id:
            _react(bot, accid, msg_id, "⏱")
    return ok


def _cache_dir_bytes() -> int:
    total = 0
    try:
        with os.scandir(CACHE_DIR) as it:
            for e in it:
                try:
                    if e.is_file(follow_symlinks=False):
                        total += e.stat(follow_symlinks=False).st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _disk_has_room(extra_bytes: int = 0) -> bool:
    """False when the cache is over its size cap or the disk is nearly full."""
    if _cache_dir_bytes() + extra_bytes > CACHE_MAX_BYTES:
        return False
    if MIN_FREE_DISK_PERCENT:
        try:
            du = shutil.disk_usage(CACHE_DIR)
            if (du.free - extra_bytes) * 100 < du.total * MIN_FREE_DISK_PERCENT:
                return False
        except OSError:
            pass
    return True


# Chats that contain the YouTube bot or the Telegram bridge: members are read once per 10 minutes
_CHAT_BOTS_TTL = 600.0
_chat_bots_cache: dict[int, tuple[float, tuple[bool, bool]]] = {}
_chat_bots_lock = threading.Lock()
_rpc_contact_calls = 0  # counter used by the load tests


def _chat_helper_bots(bot, accid, chat_id) -> tuple[bool, bool]:
    """(YT bot present, TG bridge present) for a chat, cached; one RPC for the member list and one for all members."""
    now = time.monotonic()
    with _chat_bots_lock:
        hit = _chat_bots_cache.get(chat_id)
        if hit and now - hit[0] < _CHAT_BOTS_TTL:
            return hit[1]
    yt = tg = False
    try:
        ids = [c for c in (bot.rpc.get_chat_contacts(accid, chat_id) or []) if c > 9]
        contacts = []
        if ids:
            try:
                by_id = bot.rpc.get_contacts_by_ids(accid, ids)
                contacts = list(by_id.values()) if isinstance(by_id, dict) else list(by_id)
            except Exception:
                contacts = [bot.rpc.get_contact(accid, c) for c in ids]  # older core: one call per member
        for contact in contacts:
            display_name = getattr(contact, "display_name", "") or getattr(contact, "displayname", "")
            if not display_name and hasattr(contact, "get"):
                display_name = contact.get("display_name") or contact.get("displayname") or ""
            name = str(display_name).lower()
            yt = yt or "yt bot" in name or "youtube bot" in name
            tg = tg or "tg bridge" in name or "telegram bridge" in name
    except Exception as e:
        logger.warning(f"Error reading members of chat {chat_id}: {e}")
        return False, False  # not cached: try again on the next message
    with _chat_bots_lock:
        if len(_chat_bots_cache) > 2000:
            _chat_bots_cache.clear()
        _chat_bots_cache[chat_id] = (now, (yt, tg))
    return yt, tg


def _forget_chat_bots(chat_id=None):
    with _chat_bots_lock:
        if chat_id is None:
            _chat_bots_cache.clear()
        else:
            _chat_bots_cache.pop(chat_id, None)


def _is_yt_bot_in_chat(bot, accid, chat_id) -> bool:
    """Check if the YT bot is present in the specified chat (cached, see _chat_helper_bots)."""
    return _chat_helper_bots(bot, accid, chat_id)[0]

def _is_handled_by_yt_bot(url: str) -> bool:
    """Return True if the URL is of a media type handled by YT Bot."""
    url_lower = url.lower()
    # 1. YouTube URLs
    if "youtube.com" in url_lower or "youtu.be" in url_lower or "youtube-nocookie.com" in url_lower:
        return True
    # 2. Yandex Music URLs
    if "music.yandex." in url_lower:
        return True
    # 3. Instagram Reels and Videos (handled preferentially by YT Bot)
    if any(p in url_lower for p in ("/reel/", "/reels/", "/tv/")) and ("instagram.com" in url_lower or "instagr.am" in url_lower or "oginstagram.com" in url_lower):
        return True
    # 4. Major video/audio hosting sites supported by YT Bot
    other_media_domains = [
        "vimeo.com", "vk.com/video", "vkvideo.ru", "rutube.ru", "soundcloud.com", 
        "tiktok.com", "twitch.tv", "bilibili.com", "dzen.ru", "ok.ru", "coub.com"
    ]
    if any(domain in url_lower for domain in other_media_domains):
        return True
    return False

def _is_tg_bridge_in_chat(bot, accid, chat_id) -> bool:
    """Check if the TG bot is present in the specified chat (cached, see _chat_helper_bots)."""
    return _chat_helper_bots(bot, accid, chat_id)[1]

def _is_telegram_post_url(url: str) -> bool:
    """Return True if the URL points to a specific Telegram channel post."""
    if not _is_telegram_url(url):
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        path = parsed.path.lstrip("/")
        if path.startswith("s/"):
            path = path[2:]
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[1].isdigit() and parts[0].lower() != "c":
            return True
    except Exception:
        pass
    return False

# ── Message sending helpers with Failover and Stats ──

# Delta Chat shows only the first 3800 characters / 38 lines of a received message and hides the
# rest behind "Show Full Message" (core: DC_DESIRED_TEXT_LEN / DC_DESIRED_TEXT_LINES). Stay a little below both.
DC_SAFE_CHARS = 3750
DC_SAFE_LINES = 36

def _fit_dc_text(head: str, body: str, tail: str = "") -> str:
    """head + body + tail, with only the body shortened so the whole message fits in what Delta Chat shows
    without "Show Full Message". The cut falls on a paragraph, line or sentence end and ends with an ellipsis."""
    def too_big(b: str) -> bool:
        t = head + b + tail
        return len(t) > DC_SAFE_CHARS or t.count("\n") + 1 > DC_SAFE_LINES
    if not too_big(body):
        return head + body + tail
    cut = body[:max(0, DC_SAFE_CHARS - len(head) - len(tail) - 2)]
    while too_big(cut + "…") and "\n" in cut:
        cut = cut[:cut.rfind("\n")]
    while too_big(cut + "…") and cut:
        cut = cut[:-max(1, len(cut) // 50)]
    for sep in ("\n\n", "\n", ". ", "! ", "? "):
        i = cut.rfind(sep)
        if i > len(cut) // 2:
            cut = cut[:i + (0 if sep.startswith("\n") else 1)]
            break
    return head + cut.rstrip() + "…" + tail

def _send(bot, accid, chat_id, text, file=None, requester=None, url=None, req_msg_id=None):
    """Send a message. With `requester`, remember it so a reaction can delete or re-run it."""
    msg_data = MsgData(text=text)
    if file:
        msg_data.file = file
        
    try:
        msg_id = bot.rpc.send_msg(accid, chat_id, msg_data)
        if requester is not None and msg_id:
            try:
                database.add_bot_msg(msg_id, chat_id, requester, url, req_msg_id)
            except Exception as e:
                logger.warning(f"Failed to track bot message {msg_id}: {e}")
        return msg_id
    except Exception as e:
        logger.error(f"Failed to send message to chat {chat_id}: {e}")
        return None

def _react(bot, accid, msg_id, reaction):
    """Add a reaction to a message."""
    try:
        bot.rpc.send_reaction(accid, msg_id, [reaction] if reaction else [])
    except Exception as e:
        logger.warning(f"Failed to send reaction {reaction}: {e}")

# ── Monolith Worker Logic ──

def _extract_title(filepath: str) -> str | None:
    """Extract page title from HTML file."""
    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            # Read first 256KB to find title
            head = f.read(256 * 1024)
            m = re.search(r'<title[^>]*>(.*?)</title>', head, re.IGNORECASE | re.DOTALL)
            if m:
                import html
                return html.unescape(m.group(1).strip())
    except Exception as e:
        logger.warning(f"Error reading title from file: {e}")
    return None

def _safe_filename(domain: str, with_js: bool, key: str = "") -> str:
    """Generate a safe, filesystem-friendly filename using domain, timestamp and a key.

    The key (URL hash and mode) keeps two different pages of one domain made in the same
    second from sharing a file, which would serve the wrong article from the cache."""
    # Replace dots and non-alphanumeric characters with underscores
    clean_domain = re.sub(r'[^a-zA-Z0-9-]', "_", domain)
    clean_domain = clean_domain.strip('_')
    if not clean_domain:
        clean_domain = "page"
        
    js_suffix = "_js" if with_js else ""
    timestamp = int(time.time())
    key = re.sub(r"[^a-zA-Z0-9]", "", key)[:24]
    key_part = f"_{key}" if key else ""
    return f"webpreview_{clean_domain}{js_suffix}_{timestamp}{key_part}.html"

def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.0f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"

def _clean_toml_string(val: str) -> str:
    if not val:
        return ""
    val = val.replace("\r", " ").replace("\n", " ")
    return val.replace("\\", "\\\\").replace('"', '\\"')

def _make_square_icon(image_source_path: str | None, max_dim: int = 128, fmt: str = "JPEG") -> tuple[bytes | None, str]:
    """Helper to crop and resize an image file into a square icon bytes buffer (returns (bytes, filename))."""
    if not image_source_path or not os.path.exists(image_source_path):
        return None, ""
    try:
        from PIL import Image
        import io
        with _open_image(image_source_path) as img:
            ext = "jpg" if fmt == "JPEG" else "png"
            if fmt == "JPEG":
                img = img.convert("RGB")
            else:
                img = img.convert("RGBA")
            width, height = img.size
            min_dim = min(width, height)
            left = (width - min_dim) // 2
            top = (height - min_dim) // 2
            img = img.crop((left, top, left + min_dim, top + min_dim))
            img = img.resize((max_dim, max_dim), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            if fmt == "JPEG":
                img.save(buf, format="JPEG", quality=85, optimize=True)
            else:
                img.save(buf, format="PNG", optimize=True)
            return buf.getvalue(), f"icon.{ext}"
    except Exception as e:
        logger.warning(f"Failed to generate square icon from {image_source_path}: {e}")
        return None, ""

_DEFAULT_BOT_ICON_CACHE: tuple[bytes, str] | None = None

def _get_default_bot_icon_bytes() -> tuple[bytes | None, str]:
    """Returns cached (bytes, filename) of the default 128x128 bot icon PNG, generating it once if needed."""
    global _DEFAULT_BOT_ICON_CACHE
    if _DEFAULT_BOT_ICON_CACHE is not None:
        return _DEFAULT_BOT_ICON_CACHE

    base_dir = os.path.dirname(os.path.abspath(__file__))
    for icon_candidate in ["icon.png", os.path.join("data", "icon.png"), os.path.join(base_dir, "icon.png")]:
        if os.path.exists(icon_candidate):
            b, name = _make_square_icon(icon_candidate, max_dim=128, fmt="PNG")
            if b:
                _DEFAULT_BOT_ICON_CACHE = (b, name)
                return _DEFAULT_BOT_ICON_CACHE
    return None, ""

def _package_webxdc(html_filepath: str, xdc_filepath: str, title: str, source_url: str, og_image_path: str | None = None) -> bool:
    """Packages html_filepath into a .xdc webxdc ZIP package with manifest.toml and optimized icon."""
    try:
        import zipfile
        icon_bytes, icon_name = None, ""
        # 1. Try to generate square icon from OG preview image
        if og_image_path:
            icon_bytes, icon_name = _make_square_icon(og_image_path, max_dim=128, fmt="JPEG")

        # 2. Fallback to cached default bot icon (resized to 128x128 PNG to keep package small and fast)
        if not icon_bytes:
            icon_bytes, icon_name = _get_default_bot_icon_bytes()

        manifest_lines = [
            f'name = "{_clean_toml_string(title)}"',
            f'source_code_url = "{_clean_toml_string(source_url)}"',
        ]
        if icon_bytes and icon_name:
            manifest_lines.append(f'icon = "{icon_name}"')
        manifest_content = "\n".join(manifest_lines) + "\n"

        with zipfile.ZipFile(xdc_filepath, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            zf.write(html_filepath, arcname="index.html")
            zf.writestr("manifest.toml", manifest_content)
            if icon_bytes and icon_name:
                zf.writestr(icon_name, icon_bytes)
        return True
    except Exception as e:
        logger.error(f"Failed to package WebXDC file: {e}")
        return False


MONOLITH_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR")


def _monolith_upstream_proxy(url: str | None) -> str | None:
    """Proxy the local filtering proxy should chain to for this top-level URL (kept from before)."""
    if not url:
        return None
    domain = netsafe.url_host(url) or ""
    if domain == "r.jina.ai":
        return JINA_PROXY_URL or None
    if _should_use_proxy(url):
        return PROXY_URL or None
    return None


def _monolith_env(proxy_url: str) -> dict:
    """Minimal environment for monolith: no API keys, and every request goes through the filtering proxy."""
    env = {k: os.environ[k] for k in MONOLITH_ENV_KEYS if k in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        env[k] = proxy_url
    env["no_proxy"] = env["NO_PROXY"] = ""
    return env


async def _run_monolith_process(cmd: list, url: str | None = None) -> tuple[int | None, str]:
    """Execute monolith with a timeout, behind a local proxy that refuses private destinations.

    monolith fetches every asset and follows every redirect itself, so the destination checks
    happen in the proxy (resolve once, validate, connect to the validated address). PROXY_URL and
    the other credentials never enter its environment: the proxy chains to the upstream proxy.
    """
    upstream = _monolith_upstream_proxy(url)
    if upstream:
        logger.info(f"Routing monolith subprocess for {url} through proxy: {redact_url(upstream)}")
    with netsafe.SafeProxy(upstream=upstream) as proxy:
        return await _run_monolith_subprocess(cmd, _monolith_env(proxy.url))


async def _run_monolith_subprocess(cmd: list, env: dict) -> tuple[int | None, str]:
    proc: asyncio.subprocess.Process | None = None
    returncode: int = -99  # Default return code for exception
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=65)
        returncode = proc.returncode if proc is not None else 0
        return returncode, stderr.decode(errors='replace').strip()
    except asyncio.TimeoutError:
        if proc is not None:
            try:
                proc.kill()
                await proc.wait()
            except: pass
        return -1, "Operation timed out (60 second limit exceeded)"
    except Exception as e:
        if proc is not None:
            try:
                proc.kill()
                await proc.wait()
            except: pass
        return returncode, str(e)

def is_likely_meta(line: str) -> bool:
    line = line.strip()
    if not line:
        return True
    
    months_rx = r"(?:янв|фев|мар|апр|май|июн|июл|авг|сен|окт|ноя|дек|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)"
    if re.search(r'\b\d{1,2}\s+' + months_rx, line, re.I):
        return True
    if re.search(r'\b\d{2}:\d{2}\b', line):
        return True
    
    cat_match = re.match(r'^\[([^\]]{1,30})\]\(https?://[^\)]+\)$', line)
    if cat_match:
        return True
        
    return False

FOOTER_INDICATORS = [
    r'^(?:#+\s+|\*\*|)?Авторы(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Теги(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Персоны(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Материалы по теме(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Читайте также(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Интересное(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Новости партн(?:е|ё)ров(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Рубрики(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Новости регионов(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Социальные сети(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Подписки(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Уведомления(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Другие продукты РБК(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?РБК Новости(?:\*\*|)?$',
    r'^© ООО «БИЗНЕСПРЕСС»',
    r'^Владельцем сайта является',
    r'^Чтобы отправить редакции сообщение',
    r'^(?:#+\s+|\*\*|)?Тематические программы',
    r'^(?:#+\s+|\*\*|)?Related Articles(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Share this(?:\*\*|)?$',
    r'^(?:#+\s+|\*\*|)?Recommended for you(?:\*\*|)?$',
]

def _clean_jina_markdown(markdown_text: str, title: str | None = None) -> str:
    if not markdown_text:
        return ""
    
    lines = markdown_text.split('\n')
    
    title_idx = -1
    if title:
        norm_title = re.sub(r'\W+', '', title).lower()
        # Phase 1: Look for heading/bold lines matching the title
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if not stripped:
                continue
            is_heading = stripped.startswith('#') or (stripped.startswith('**') and stripped.endswith('**'))
            if not is_heading:
                continue
            norm_line = re.sub(r'\W+', '', stripped).lower()
            if norm_title and norm_line and (norm_title in norm_line or norm_line in norm_title):
                title_idx = idx
                break
                
        # Phase 2: Fallback to any line matching the title
        if title_idx == -1:
            for idx, line in enumerate(lines):
                stripped = line.strip()
                if not stripped:
                    continue
                norm_line = re.sub(r'\W+', '', stripped).lower()
                if norm_title and norm_line and (norm_title in norm_line or norm_line in norm_title):
                    title_idx = idx
                    break
                
    if title_idx == -1:
        for idx, line in enumerate(lines):
            if line.strip().startswith('# '):
                title_idx = idx
                break
                
    start_idx = 0
    if title_idx != -1:
        start_idx = title_idx
        for back_idx in range(title_idx - 1, max(-1, title_idx - 6), -1):
            line = lines[back_idx]
            if is_likely_meta(line):
                start_idx = back_idx
            else:
                break
                
    content_lines = lines[start_idx:]
    
    footer_idx = -1
    for idx, line in enumerate(content_lines):
        stripped = line.strip()
        for pattern in FOOTER_INDICATORS:
            if re.match(pattern, stripped, re.IGNORECASE):
                footer_idx = idx
                break
        if footer_idx != -1:
            break
            
    if footer_idx != -1:
        content_lines = content_lines[:footer_idx]
        
    return '\n'.join(content_lines).strip()

def _parse_jina_response(text: str) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Parses r.jina.ai response.
    Returns (title, image_url, markdown_content, warning).
    """
    title = None
    image_url = None
    markdown_content = None
    warning = None

    title_match = re.search(r'^Title:[ \t]*(.*)$', text, re.MULTILINE | re.IGNORECASE)
    if title_match:
        title = title_match.group(1).strip()

    warning_match = re.search(r'^Warning:[ \t]*(.*)$', text, re.MULTILINE | re.IGNORECASE)
    if warning_match:
        warning = warning_match.group(1).strip()

    md_match = re.search(r'Markdown Content:\s*(.*)', text, re.DOTALL | re.IGNORECASE)
    if md_match:
        markdown_content = md_match.group(1).strip()

    if markdown_content:
        # Match markdown image, e.g. ![alt](url) - find first valid candidate
        for img_match in re.finditer(r'!\[[^\]]*\]\(([^)\s]+)', markdown_content):
            candidate_url = img_match.group(1).strip().strip('"\'')
            if _is_valid_image_url(candidate_url):
                image_url = candidate_url
                break

    return title, image_url, markdown_content, warning

def _get_admin_chat_id() -> int | None:
    """Private chat with the bot administrator, or None if there is no admin or it cannot be reached."""
    if dc_bot_instance is None or dc_accid is None:
        return None
    admin_email = database.get_config("admin_dc_email")
    admin_fp = database.get_admin_fingerprint()
    if not admin_email and not admin_fp:
        return None

    # get_contact_ids lists key contacts. create_contact would make a keyless
    # contact with an unencrypted chat, which chatmail relays refuse, so it is
    # only the last resort for an admin known by address alone.
    contact_id = next((
        cid for cid in dc_bot_instance.rpc.get_contact_ids(dc_accid, 0, None if admin_fp else admin_email)
        if _is_dc_admin(dc_bot_instance, dc_accid, cid)
    ), None)
    if not contact_id and not admin_fp:
        contact_id = dc_bot_instance.rpc.create_contact(dc_accid, admin_email, None)
    if not contact_id or contact_id <= 9:
        return None
    return dc_bot_instance.rpc.create_chat_by_contact_id(dc_accid, contact_id)


def _notify_jina_balance(balance: int | float | None = None):
    """Warn privately about low balance, or exhaustion when balance is unknown."""
    if dc_bot_instance is None or dc_accid is None:
        return

    with _jina_balance_alert_lock:
        try:
            now = time.time()
            low_balance = balance is not None and balance > 0
            config_key = "jina_low_balance_alert_sent_at" if low_balance else "jina_balance_alert_sent_at"
            last_sent = database.get_config(config_key)
            if last_sent and now - float(last_sent) < JINA_BALANCE_ALERT_INTERVAL:
                return

            chat_id = _get_admin_chat_id()
            if not chat_id:
                return
            if low_balance:
                warning = (
                    f"⚠️ Jina AI token balance is low: {balance:,.0f} tokens "
                    f"(below {JINA_LOW_BALANCE_THRESHOLD:,})."
                )
            elif balance is not None:
                warning = f"⚠️ Jina AI token balance is exhausted: {balance:,.0f} tokens."
            else:
                warning = (
                    "⚠️ Jina AI Reader returned HTTP 402 (Payment Required). "
                    "The token balance may be exhausted; Jina previews are currently unavailable."
                )
            msg_id = _send(
                dc_bot_instance, dc_accid, chat_id,
                warning + "\n\nCheck the balance with /jina and top up at https://jina.ai/.\n"
                "This warning is sent at most once every 24 hours."
            )
            if msg_id:
                database.set_config(config_key, str(now))
        except Exception as e:
            logger.warning(f"Failed to notify administrator about Jina token balance: {e}")


def _check_jina_balance():
    """Check balance on Reader requests, at most once an hour, including failures."""
    global _jina_balance_last_check, _jina_balance_value
    if not JINA_API_KEY or dc_bot_instance is None or dc_accid is None:
        return
    if not _jina_balance_check_lock.acquire(blocking=False):
        return
    try:
        now = time.monotonic()
        if (_jina_balance_last_check is not None
                and now - _jina_balance_last_check < JINA_BALANCE_CHECK_INTERVAL):
            return
        _jina_balance_last_check = now
        check_url = "https://dash.jina.ai/api/v1/api_key/fe_user?" + urllib.parse.urlencode({"api_key": JINA_API_KEY})
        req = urllib.request.Request(check_url, headers={"User-Agent": STANDARD_USER_AGENT})
        with _urlopen(req, timeout=10) as response:
            data = json.loads(response.read(64 * 1024).decode("utf-8"))
        balance = data["wallet"]["total_balance"]
        if isinstance(balance, (int, float)) and not isinstance(balance, bool):
            _jina_balance_value = int(balance)
        if isinstance(balance, (int, float)) and not isinstance(balance, bool) and balance < JINA_LOW_BALANCE_THRESHOLD:
            _notify_jina_balance(balance)
    except Exception as e:
        # Request URLs contain the API key; do not include exception details.
        logger.warning("Failed to check Jina token balance (%s)", type(e).__name__)
    finally:
        _jina_balance_check_lock.release()


def _jina_budget_ok() -> bool:
    """False when today's Jina calls (all users, or the current user) reached their limit."""
    try:
        if JINA_DAILY_LIMIT and database.count_api_calls_since("jina", 86400) >= JINA_DAILY_LIMIT:
            return False
        user = _current_user_id()
        if JINA_USER_DAILY_LIMIT and user is not None and database.count_api_calls_since(f"jina:{user}", 86400) >= JINA_USER_DAILY_LIMIT:
            return False
    except Exception as e:
        logger.warning(f"Jina budget check failed: {e}")
    return True


LOCAL_EXTRACT_MIN_CHARS = 200


def _extract_locally(url: str) -> tuple[str | None, str | None]:
    """Fetch the page ourselves (through PROXY_URL for proxied domains, with the usual address checks,
    byte caps and deadlines) and extract title and text with readability. (None, None) if that fails or
    the text is too short (JS-rendered page)."""
    try:
        html_str, _err = _download_page_html(url)
        if not html_str:
            return None, None
        doc = Document(html_str)
        title = (doc.short_title() or doc.title() or "").strip()
        text = BeautifulSoup(doc.summary(), BS_PARSER).get_text(separator="\n", strip=True)
        if len(text) < LOCAL_EXTRACT_MIN_CHARS:
            return None, None
        return title or None, text
    except Exception as e:
        logger.warning(f"Local extraction failed for {redact_url(url)}: {e}")
        return None, None


def _fetch_from_jina(url: str, return_html: bool = False) -> tuple[str | None, str | None, str | None, str | None]:
    """
    Queries Jina AI Reader to fetch the page metadata and content.
    Returns (title, image_url, content_str, warning).
    If return_html is True, content_str is the raw HTML and other values are None.
    """
    proxied = _should_use_proxy(url)
    if proxied and not JINA_CRAWL_PROXY_URL:
        # The page needs the RU proxy and Jina has no proxy of its own to use: do not ask Jina (it would
        # fetch from its own address, usually blocked, and spend budget) and never hand PROXY_URL over.
        logger.info(f"Not calling Jina for proxied domain {redact_url(url)}: JINA_CRAWL_PROXY_URL is not set")
        return None, None, None, None
    if not _jina_budget_ok():
        logger.warning(f"Jina budget used up, not fetching {url}")
        return None, None, None, None
    # Wait for a slot for at most JINA_QUEUE_WAIT_SECONDS. A call that gives up is not counted in the budget
    # (the count is written below, after the slot is taken) and is flagged so that no failure is cached.
    if not _jina_slots.acquire(timeout=JINA_QUEUE_WAIT_SECONDS):
        _job_ctx.jina_gave_up = True
        logger.warning(f"Jina Reader busy ({JINA_MAX_CONCURRENT} calls running), gave up on {url} after waiting {JINA_QUEUE_WAIT_SECONDS:g} s for a slot")
        return None, None, None, None
    try:
        return _fetch_from_jina_slot(url, return_html)
    finally:
        _jina_slots.release()


def _jina_gave_up() -> bool:
    """True if this thread's last Jina call gave up waiting for a slot (see _get_og_preview_data)."""
    return bool(getattr(_job_ctx, "jina_gave_up", False))


def _cache_og(urlhash, *args):
    """add_cached_og, except when Jina was skipped for lack of a slot or the FxEmbed API could not be
    reached: the next attempt must really try."""
    if _jina_gave_up() or _x_api_unavailable():
        return
    database.add_cached_og(urlhash, *args)


def _fetch_from_jina_slot(url: str, return_html: bool) -> tuple[str | None, str | None, str | None, str | None]:
    # In the background: a slow balance API must not delay the reply.
    threading.Thread(target=_check_jina_balance, name="jina-balance", daemon=True).start()
    jina_url = f"https://r.jina.ai/{url}"
    try:
        logger.info(f"Querying Jina AI Reader for URL: {url} (return_html={return_html})")
        database.log_api_call("jina")
        if _current_user_id() is not None:
            database.log_api_call(f"jina:{_current_user_id()}")
        headers = {
            'User-Agent': 'curl/7.88.1'
        }
        if return_html:
            headers['X-Return-Format'] = 'html'
        else:
            headers['X-Exclude-Selector'] = 'nav, footer, header, aside, .sidebar, .ads, .ad, .promo, .comments, .related, .popup, #footer, #header, #sidebar, #nav, #menu, .header, .footer, .menu, .nav'
            
        req = urllib.request.Request(
            jina_url,
            headers=headers
        )
        if JINA_API_KEY:
            req.add_header('Authorization', f'Bearer {JINA_API_KEY}')
        if JINA_CRAWL_PROXY_URL and _should_use_proxy(url):
            logger.info(f"Adding X-Proxy-Url header for Jina crawl request to {url}: {redact_url(JINA_CRAWL_PROXY_URL)}")
            req.add_header('X-Proxy-Url', JINA_CRAWL_PROXY_URL)
        # netsafe's wall-clock deadlines (20 s for headers, 90 s total by default) would cut a slow
        # Jina crawl first, so they are raised to the Jina timeout for this request.
        jina_timeout = JINA_TIMEOUT_SECONDS
        with netsafe.limits(header=jina_timeout + 5, total=jina_timeout + 30), \
                _urlopen(req, timeout=jina_timeout) as response:
            text_bytes = _read_body(response, 1024 * 1024, _deadline(jina_timeout), strict=False)  # up to 1 MB of content
            text = _decode_html(text_bytes, response.headers)
            if return_html:
                return None, None, text, None
            return _parse_jina_response(text)
    except urllib.error.HTTPError as e:
        logger.warning(f"Jina AI Reader fetch failed for {url}: {e}")
        if e.code == 402:
            _notify_jina_balance()
        return None, None, None, None
    except Exception as e:
        logger.warning(f"Jina AI Reader fetch failed for {url}: {e}")
        return None, None, None, None

def markdown_to_html(md_text: str) -> str:
    """
    Converts a simple markdown string to HTML.
    """
    import html
    escaped = html.escape(md_text)

    # Convert images and links first, wrapping generated HTML tags in special placeholders
    # so we don't touch their contents during subsequent replacements.
    def repl_img(match):
        alt = match.group(1)
        url = match.group(2)
        return f'___HTML_TAG_START___img src="{url}" alt="{alt}" style="max-width: 100%; height: auto; display: block; margin: 10px auto; border-radius: 8px;"___HTML_TAG_END___'

    def repl_link(match):
        text = match.group(1)
        url = match.group(2)
        return f'___HTML_TAG_START___a href="{url}" style="color: var(--link-color); text-decoration: none;"___HTML_TAG_END___{text}___HTML_TAG_START___/a___HTML_TAG_END___'

    text = re.sub(
        r'!\[(.*?)\]\(([^)\s]+)(?:\s+(?:["\']|&quot;|&#x27;).*?(?:["\']|&quot;|&#x27;))?\)',
        repl_img,
        escaped
    )
    text = re.sub(
        r'\[(.*?)\]\(([^)\s]+)(?:\s+(?:["\']|&quot;|&#x27;).*?(?:["\']|&quot;|&#x27;))?\)',
        repl_link,
        text
    )

    lines = text.splitlines()
    html_lines = []
    in_list = False
    in_code = False

    for line in lines:
        stripped = line.strip()

        # Code blocks
        if stripped.startswith("```"):
            if in_code:
                html_lines.append("</pre>")
                in_code = False
            else:
                html_lines.append('<pre style="background: var(--card-bg); border: 1px solid var(--border-color); padding: 10px; border-radius: 6px; overflow-x: auto; font-family: monospace;">')
                in_code = True
            continue

        if in_code:
            html_lines.append(line)
            continue

        # Headers
        header_match = re.match(r'^(#{1,6})\s+(.*)$', line)
        if header_match:
            level = len(header_match.group(1))
            content = _process_inline_formatting(header_match.group(2))
            html_lines.append(f"<h{level}>{content}</h{level}>")
            continue

        # Lists
        list_match = re.match(r'^[-*+]\s+(.*)$', line)
        if list_match:
            if not in_list:
                html_lines.append("<ul>")
                in_list = True
            content = _process_inline_formatting(list_match.group(1))
            html_lines.append(f"<li>{content}</li>")
            continue
        else:
            if in_list:
                html_lines.append("</ul>")
                in_list = False

        # Blockquotes
        blockquote_match = re.match(r'^>\s+(.*)$', line)
        if blockquote_match:
            content = _process_inline_formatting(blockquote_match.group(1))
            html_lines.append(f'<blockquote style="border-left: 4px solid var(--border-color); padding-left: 10px; margin: 10px 0; color: var(--muted-color);">{content}</blockquote>')
            continue

        # Paragraph or empty line
        if not stripped:
            html_lines.append("<br/>")
        else:
            content = _process_inline_formatting(line)
            html_lines.append(f"<p>{content}</p>")

    if in_list:
        html_lines.append("</ul>")
    if in_code:
        html_lines.append("</pre>")

    result = "\n".join(html_lines)
    result = result.replace("___HTML_TAG_START___", "<").replace("___HTML_TAG_END___", ">")
    return result

def _process_inline_formatting(text: str) -> str:
    parts = re.split(r'(___HTML_TAG_START___.*?___HTML_TAG_END___)', text)
    processed_parts = []
    for part in parts:
        if part.startswith('___HTML_TAG_START___') and part.endswith('___HTML_TAG_END___'):
            processed_parts.append(part)
        else:
            # Bold
            part = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', part)
            part = re.sub(r'__(.*?)__', r'<strong>\1</strong>', part)
            # Italic
            part = re.sub(r'\*(.*?)\*', r'<em>\1</em>', part)
            part = re.sub(r'_(.*?)_', r'<em>\1</em>', part)
            processed_parts.append(part)
    return "".join(processed_parts)

def _extract_youtube_id_from_invidious(url: str) -> str | None:
    """Extract YouTube video ID from an Invidious URL."""
    try:
        parsed = urllib.parse.urlparse(url)
        query_params = urllib.parse.parse_qs(parsed.query)
        if 'v' in query_params:
            return query_params['v'][0]
        
        path_parts = parsed.path.strip('/').split('/')
        if len(path_parts) >= 2 and path_parts[0] in ('embed', 'v'):
            return path_parts[1]
    except Exception as e:
        logger.warning(f"Failed to extract video ID from Invidious URL {url}: {e}")
    return None

def _is_telegram_url(url: str) -> bool:
    try:
        host = url.split("//", 1)[-1].split("/")[0].lower().split(":")[0]
        return host in ("t.me", "www.t.me", "telegram.me")
    except Exception:
        return False

def _fetch_telegram_og_data(url: str) -> tuple[str | None, str | None, str | None]:
    """
    Fetch title, preview image and content for a t.me post URL from Telegram's public preview page.

    Supports:
      https://t.me/channel/123
      https://t.me/s/channel/123
      https://t.me/c/123456789/123   (private channel numeric id - will return None, None, None)

    Returns (title, thumbnail_url, markdown_content) or (None, None, None) if extraction fails.
    The title is composed as "channel_name: post_text_excerpt".
    """
    from bs4 import BeautifulSoup
    import copy

    try:
        parsed = urllib.parse.urlparse(url)
        # Normalise: strip leading slash and 's/' prefix
        path = parsed.path.lstrip("/")
        if path.startswith("s/"):
            path = path[2:]

        parts = [p for p in path.split("/") if p]
        if len(parts) < 2:
            return None, None, None

        channel = parts[0]
        post_id = parts[1]

        # Private channels (t.me/c/...) cannot be fetched via public web preview
        if channel.lower() == "c":
            return None, None, None

        # Build canonical public preview URL
        preview_url = f"https://t.me/s/{channel}/{post_id}"

        logger.info(f"Fetching Telegram public preview for {preview_url}")
        req = urllib.request.Request(
            preview_url,
            headers={"User-Agent": STANDARD_USER_AGENT}
        )
        with _urlopen(req, timeout=8) as response:
            html = _read_body(response, MAX_PROBE_BYTES, strict=False).decode("utf-8", errors="replace")

        soup = BeautifulSoup(html, BS_PARSER)
        post_attr = f"{channel}/{post_id}".lower()

        # Find the specific message wrapper
        msg_div = None
        for div in soup.find_all(class_="tgme_widget_message"):
            data_post = div.get("data-post")
            if data_post is not None:
                if isinstance(data_post, str):
                    if data_post.lower() == post_attr:
                        msg_div = div
                        break
                else:
                    # data-post is an AttributeValueList
                    if div.get("data-post") is not None:
                        msg_div = div
                        break

        if not msg_div:
            logger.warning(f"Could not find message div for data-post: {post_attr} on page {preview_url}")
            return None, None, None

        # Extract author name
        author_span = msg_div.find(class_="tgme_widget_message_owner_name")
        author = author_span.get_text().strip() if author_span else channel

        # Extract text content (preserving line breaks)
        text_div = msg_div.find(class_="tgme_widget_message_text")
        text_content = ""
        if text_div:
            text_div_copy = copy.copy(text_div)
            for br in text_div_copy.find_all("br"):
                br.replace_with("\n")
            text_content = text_div_copy.get_text().strip()

        # Build excerpt & title
        if text_content:
            clean_title_text = re.sub(r"\s+", " ", text_content).strip()
            excerpt = clean_title_text[:200] + ("…" if len(clean_title_text) > 200 else "")
            title = f"{author}: {excerpt}"
        else:
            title = author

        # Extract media/thumbnail URL from photo/video/roundvideo thumb or link preview image
        thumb_url = None
        photo_wrap = msg_div.find(class_=["tgme_widget_message_photo_wrap", "tgme_widget_message_video_thumb", "tgme_widget_message_roundvideo_thumb", "link_preview_image"])
        if photo_wrap:
            style = photo_wrap.get("style", "")
            match = re.search(r"background-image:\s*url\(['\"]?(.*?)['\"]?\)", style)
            if match:
                thumb_url = match.group(1)

        # Construct markdown content for caching/readability preview
        md_lines = []
        md_lines.append(f"# {author}")
        md_lines.append("")
        if text_content:
            md_lines.append(text_content)
            md_lines.append("")
        if thumb_url:
            md_lines.append(f"![Media]({thumb_url})")

        jina_markdown = "\n".join(md_lines).strip()
        return title, thumb_url, jina_markdown

    except Exception as e:
        logger.warning(f"Telegram preview fetch/parse failed for {url}: {e}")
        return None, None, None

def _is_instagram_url(url: str) -> bool:
    """Return True if the URL is an Instagram or OGInstagram URL."""
    try:
        host = url.split("//", 1)[-1].split("/")[0].lower().split(":")[0]
        if host in (
            "instagram.com", "www.instagram.com", "instagr.am", "www.instagr.am",
            "oginstagram.com", "www.oginstagram.com", "d.oginstagram.com", "www.d.oginstagram.com",
            "g.oginstagram.com", "www.g.oginstagram.com"
        ):
            return True
        if OGINSTAGRAM_HOST:
            og_host = OGINSTAGRAM_HOST.lower()
            if "://" in og_host:
                og_host = og_host.split("://", 1)[1]
            og_host = og_host.split("/")[0].split(":")[0]
            if og_host and (host == og_host or host.endswith("." + og_host)):
                return True
    except Exception:
        pass
    return False

def _fetch_instagram_og_data(url: str) -> tuple[str | None, str | None, str | None]:
    """
    Fetch title, preview image and content for an Instagram URL via OGInstagram / mirror embed proxy.

    Supports:
      https://instagram.com/p/SHORTCODE
      https://instagram.com/reel/SHORTCODE or /reels/SHORTCODE
      https://instagram.com/stories/username/ID
      https://instagram.com/username
      https://d.oginstagram.com/p/SHORTCODE (and other oginstagram hosts)

    Extracts author, caption, alt-text (accessibility description), and unblocked image URL.
    Returns (title, thumbnail_url, markdown_content) or (None, None, None) if extraction fails.
    The title is composed as "author: caption_or_alt_excerpt".
    """
    from bs4 import BeautifulSoup
    import html

    try:
        parsed = urllib.parse.urlparse(url)
        path = parsed.path
        if not path or path == "/":
            return None, None, None

        og_host = (OGINSTAGRAM_HOST or "oginstagram.com").strip()
        hosts_to_try = [og_host]
        for fallback_host in ("kkinstagram.com", "kkclip.com", "vxinstagram.com"):
            if fallback_host not in hosts_to_try:
                hosts_to_try.append(fallback_host)

        for host in hosts_to_try:
            base_url = _instance_base_url(host)

            target_url = f"{base_url}{path}"
            if parsed.query:
                target_url += f"?{parsed.query}"

            logger.info(f"Fetching Instagram preview from {target_url}")
            html_content = ""
            try:
                req = urllib.request.Request(
                    target_url,
                    headers={"User-Agent": "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"}
                )
                with _instance_access(target_url, request=True), _urlopen(req, timeout=8) as response:
                    content_type = response.headers.get("Content-Type", "").lower()

                    # Direct image returned by proxy
                    if "image/" in content_type:
                        logger.info(f"Direct image returned by Instagram proxy {host} for {url}")
                        image_url = target_url
                        _remember_instance_image(image_url, target_url)
                        clean_path = path.strip("/")
                        parts = clean_path.split("/")
                        if len(parts) >= 2 and parts[1] in ("p", "reel", "reels"):
                            author = f"Instagram (@{parts[0]})"
                        elif len(parts) == 1 and parts[0] not in ("p", "reel", "reels", "stories"):
                            author = f"Instagram (@{parts[0]})"
                        else:
                            author = "Instagram"
                        return author, image_url, f"# {author}\n\n![Media]({image_url})"

                    html_bytes = _read_body(response, MAX_PROBE_BYTES, strict=False)
                    html_content = _decode_html(html_bytes, response.headers)
            except Exception as host_err:
                logger.warning(f"Fetch failed for Instagram host {host}: {host_err}")
                continue

            if not html_content or "Just a moment..." in html_content or "Testing to determine if you are a bot" in html_content:
                logger.warning(f"Instagram proxy {host} returned challenge/empty content, trying next fallback...")
                continue

            soup = BeautifulSoup(html_content, BS_PARSER)

            # 1. Extract title (author name / profile)
            title = None
            for tag in soup.find_all("meta"):
                prop = tag.get("property", "") or tag.get("name", "")
                if prop.lower() in ("og:title", "twitter:title") and tag.get("content"):
                    title = html.unescape(tag["content"].strip())
                    break

            if not title and soup.title and soup.title.string:
                title = html.unescape(soup.title.string.strip())

            author = title or "Instagram"

            # 2. Extract description (post caption)
            description = None
            for tag in soup.find_all("meta"):
                prop = tag.get("property", "") or tag.get("name", "")
                if prop.lower() in ("og:description", "twitter:description") and tag.get("content"):
                    description = html.unescape(tag["content"].strip())
                    break

            # 3. Extract image alt text (accessibility caption)
            alt_text = None
            for tag in soup.find_all("meta"):
                prop = tag.get("property", "") or tag.get("name", "")
                if prop.lower() in ("og:image:alt", "twitter:image:alt") and tag.get("content"):
                    alt_text = html.unescape(tag["content"].strip())
                    break

            # 4. Extract image URL
            image_url = None
            for tag in soup.find_all("meta"):
                prop = tag.get("property", "") or tag.get("name", "")
                if prop.lower() in ("og:image", "twitter:image") and tag.get("content"):
                    image_url = html.unescape(tag["content"].strip())
                    if image_url:
                        image_url = urllib.parse.urljoin(target_url, image_url)
                    break

            # Fallback to direct media endpoint if no image meta tag found
            if not image_url and path.startswith(("/p/", "/reel/", "/reels/", "/stories/")):
                if base_url.startswith("http://") or ":" in host or "." not in host:
                    image_url = f"{base_url}/d{path}"
                else:
                    image_url = f"https://d.{host}{path}"
                if parsed.query:
                    image_url += f"?{parsed.query}"

            _remember_instance_image(image_url, target_url)

            # 5. Build formatted title / excerpt
            content_text = description or alt_text or ""
            if content_text:
                clean_text = content_text.strip()
                # Clean up excessive blank lines and repetitive horizontal spaces
                clean_text = re.sub(r"[ \t]+", " ", clean_text)
                clean_text = re.sub(r"\n{3,}", "\n\n", clean_text)
                if len(clean_text) > 500:
                    clean_text = clean_text[:500].rstrip() + "…"
                formatted_title = f"{author}: {clean_text}"
            else:
                formatted_title = author

            # 6. Build markdown representation for cache / readability / webxdc
            md_lines = []
            md_lines.append(f"# {author}")
            md_lines.append("")
            if description:
                md_lines.append(description.strip())
                md_lines.append("")
            if alt_text and alt_text.strip() != (description or "").strip():
                md_lines.append(f"*{alt_text.strip()}*")
                md_lines.append("")
            if image_url:
                md_lines.append(f"![Media]({image_url})")

            jina_markdown = "\n".join(md_lines).strip()
            return formatted_title, image_url, jina_markdown

    except Exception as e:
        logger.warning(f"Instagram preview fetch/parse failed for {url}: {e}")
        return None, None, None

    return None, None, None

# --- Google Maps links: render a real map (OpenStreetMap tiles) ---------------
MAP_PREVIEW_SCHEME = "osmmap:"
OSM_USER_AGENT = "DeltaChatWebPreviewBot/1.0 (+https://github.com/gluek/deltachat_webpreview)"
_MAPS_SHORT_HOSTS = ("maps.app.goo.gl", "goo.gl")


def _is_google_maps_url(url: str) -> bool:
    """Return True for Google Maps place/search links, including maps.app.goo.gl short links."""
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if host == "maps.app.goo.gl":
            return True
        if host in ("goo.gl", "www.goo.gl"):
            return path.startswith("/maps")
        if re.fullmatch(r"maps\.google\.[a-z.]+", host):
            return True
        if re.fullmatch(r"(www\.)?google\.[a-z.]+", host):
            return path.startswith("/maps")
    except Exception:
        pass
    return False


def _parse_google_maps_url(url: str) -> tuple[float | None, float | None, int, str | None]:
    """
    Extract (lat, lon, zoom, place_name) from a resolved Google Maps URL.
    lat/lon are None when the URL carries only a name or address.
    """
    parsed = urllib.parse.urlparse(url)
    path = urllib.parse.unquote(parsed.path)
    query = urllib.parse.parse_qs(parsed.query)
    zoom = 15
    lat = lon = None
    name = None

    pm = re.search(r"/maps/(?:place|search)/([^/@]+)", path)
    if pm:
        name = pm.group(1).replace("+", " ").strip() or None

    m = re.search(r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)", url)
    if m:
        lat, lon = float(m.group(1)), float(m.group(2))
    m = re.search(r"@(-?\d+\.\d+),(-?\d+\.\d+)(?:,(\d+(?:\.\d+)?)z)?", path)
    if m:
        if lat is None:
            lat, lon = float(m.group(1)), float(m.group(2))
        if m.group(3):
            zoom = int(float(m.group(3)))

    if lat is None:
        for key in ("q", "query", "ll", "destination", "center"):
            for val in query.get(key, []):
                cm = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", val)
                if cm:
                    lat, lon = float(cm.group(1)), float(cm.group(2))
                    break
                if not name and key in ("q", "query"):
                    name = val.strip() or None
            if lat is not None:
                break
    if "z" in query and query["z"] and query["z"][0].isdigit():
        zoom = int(query["z"][0])

    if lat is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180):
        lat = lon = None
    return lat, lon, max(3, min(zoom, 18)), name


def _geocode_place(name: str) -> tuple[float, float] | None:
    """Look up a place name or address on Nominatim. Tries the full text, then without the leading place name."""
    candidates = [name]
    if "," in name:
        candidates.append(name.split(",", 1)[1].strip())
    for cand in candidates:
        if not cand:
            continue
        try:
            api = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
                {"q": cand, "format": "json", "limit": 1}
            )
            req = urllib.request.Request(api, headers={"User-Agent": OSM_USER_AGENT})
            with _urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read(64 * 1024).decode("utf-8", "replace"))
            if data:
                return float(data[0]["lat"]), float(data[0]["lon"])
        except Exception as e:
            logger.warning(f"Nominatim lookup failed for {cand!r}: {e}")
    return None


def _fetch_google_maps_og_data(url: str) -> tuple[str | None, str | None, str | None]:
    """
    Resolve a Google Maps link to coordinates and return (title, pseudo image URL, markdown).
    The pseudo URL "osmmap:lat,lon,zoom" is rendered by _render_map_image().
    """
    try:
        final_url = url
        if (urllib.parse.urlparse(url).hostname or "").lower() in _MAPS_SHORT_HOSTS:
            req = urllib.request.Request(url, headers={"User-Agent": STANDARD_USER_AGENT})
            with _urlopen(req, timeout=10) as resp:
                final_url = resp.geturl()
        lat, lon, zoom, name = _parse_google_maps_url(final_url)
        if lat is None and name:
            coords = _geocode_place(name)
            if coords:
                lat, lon = coords
        if lat is None:
            return None, None, None
        title = f"Google Maps: {name}" if name else f"Google Maps: {lat:.5f}, {lon:.5f}"
        pseudo = f"{MAP_PREVIEW_SCHEME}{lat:.6f},{lon:.6f},{zoom}"
        md = f"# {title}\n\nCoordinates: {lat:.5f}, {lon:.5f}"
        return title, pseudo, md
    except Exception as e:
        logger.warning(f"Google Maps preview failed for {url}: {e}")
        return None, None, None


def _render_map_image(spec: str, urlhash: str) -> str | None:
    """Render "lat,lon,zoom" into a WebP map with a marker from OpenStreetMap tiles. Returns the file path."""
    try:
        import io
        import math
        from PIL import Image, ImageDraw
        lat_s, lon_s, zoom_s = spec.split(",")
        lat, lon, zoom = float(lat_s), float(lon_s), int(zoom_s)
        n = 2 ** zoom
        lat_r = math.radians(max(-85.05, min(85.05, lat)))
        px = (lon + 180.0) / 360.0 * n * 256
        py = (1.0 - math.asinh(math.tan(lat_r)) / math.pi) / 2.0 * n * 256
        out_w, out_h = 768, 512
        left, top = px - out_w / 2, py - out_h / 2
        tx0, ty0 = int(left // 256), int(top // 256)
        tx1, ty1 = int((left + out_w) // 256), int((top + out_h) // 256)
        canvas = Image.new("RGB", ((tx1 - tx0 + 1) * 256, (ty1 - ty0 + 1) * 256), (230, 230, 230))
        got_tile = False
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                if ty < 0 or ty >= n:
                    continue
                tile_url = f"https://tile.openstreetmap.org/{zoom}/{tx % n}/{ty}.png"
                try:
                    req = urllib.request.Request(tile_url, headers={"User-Agent": OSM_USER_AGENT})
                    with _urlopen(req, timeout=8) as resp:
                        tile = _open_image(_read_body(resp, 512 * 1024, _deadline(8))).convert("RGB")
                    canvas.paste(tile, ((tx - tx0) * 256, (ty - ty0) * 256))
                    got_tile = True
                except Exception as e:
                    logger.warning(f"Map tile fetch failed {tile_url}: {e}")
        if not got_tile:
            return None
        ox, oy = int(left - tx0 * 256), int(top - ty0 * 256)
        img = canvas.crop((ox, oy, ox + out_w, oy + out_h))
        draw = ImageDraw.Draw(img)
        cx, cy = out_w // 2, out_h // 2
        draw.polygon([(cx, cy), (cx - 11, cy - 26), (cx + 11, cy - 26)], fill=(214, 40, 40), outline=(255, 255, 255))
        draw.ellipse([cx - 14, cy - 44, cx + 14, cy - 16], fill=(214, 40, 40), outline=(255, 255, 255), width=3)
        draw.ellipse([cx - 5, cy - 35, cx + 5, cy - 25], fill=(255, 255, 255))
        text = "© OpenStreetMap contributors"
        tw = draw.textlength(text)
        draw.rectangle([out_w - tw - 10, out_h - 18, out_w, out_h], fill=(255, 255, 255))
        draw.text((out_w - tw - 5, out_h - 15), text, fill=(60, 60, 60))
        cached_path = os.path.join(CACHE_DIR, f"og_{urlhash}.webp")
        _save_image_as_webp(img, cached_path, max_dim=800, quality=80)
        return cached_path
    except Exception as e:
        logger.warning(f"Map rendering failed for {spec!r}: {e}")
        return None


def _x_api_unavailable() -> bool:
    """True if this job's FxEmbed request failed in a way that may pass (network, 429, 5xx): what was
    made without the post is then not cached."""
    return bool(getattr(_job_ctx, "x_api_unavailable", False))


def _fetch_x_post(url: str) -> tuple[str, str | None, str] | None:
    """(title, picture URL, cached text) of an X post from the FxEmbed API, one request. None for any
    other link and whenever the API gives no post: the link is then handled like any other page.
    The request follows no redirect and has FXEMBED_TIMEOUT seconds in all."""
    post_id = _x_post_id(url)
    if not post_id:
        return None
    unavailable = False
    try:
        req = urllib.request.Request(f"{FXEMBED_API_URL}/2/status/{post_id}",
                                     headers={"User-Agent": NON_MOZILLA_USER_AGENT, "Accept": "application/json"})
        req.no_redirect = True
        deadline = _deadline(FXEMBED_TIMEOUT)
        with _fxembed_access(), netsafe.limits(header=FXEMBED_TIMEOUT, total=FXEMBED_TIMEOUT):
            with _urlopen(req, timeout=FXEMBED_TIMEOUT) as response:
                body = _read_body(response, MAX_FXEMBED_BYTES, deadline)
        if time.monotonic() >= deadline:  # also a body cut short by the socket limit
            raise netsafe.DeadlineExceeded("the answer took too long")
        data = json.loads(body)
        post = xposts.post_card(data)
        if post:
            return post
        code = data.get("code") if isinstance(data, dict) else None
        unavailable = isinstance(code, int) and (code == 429 or code >= 500)
        logger.info(f"FxEmbed API returned no post for {redact_url(url)}")
    except urllib.error.HTTPError as e:
        unavailable = e.code == 429 or e.code >= 500
        hint = " (redirects are not followed: set FXEMBED_API_URL to the final address)" if 300 <= e.code < 400 else ""
        logger.warning(f"FxEmbed API request for {redact_url(url)} failed: HTTP {e.code}{hint}")
    except netsafe.ResponseTooLarge as e:
        logger.warning(f"FxEmbed API answer for {redact_url(url)} refused: {e}")
    except (OSError, http.client.HTTPException) as e:
        unavailable = True
        logger.warning(f"FxEmbed API request for {redact_url(url)} failed: {redact_text(e)}")
    except Exception as e:  # an answer that is not the expected JSON
        logger.warning(f"FxEmbed API answer for {redact_url(url)} not understood: {redact_text(e)}")
    _job_ctx.x_api_unavailable = unavailable
    return None


def _get_og_preview_data(url: str) -> tuple[str, str | None, bool, str | None, str | None]:
    """
    Fetches the URL and extracts og:title (or fallback title) and og:image URL.
    Returns (title, og_image_url, is_invidious, warning, jina_markdown).
    """
    _job_ctx.jina_gave_up = False
    _job_ctx.x_api_unavailable = False
    jina_markdown = None

    # --- Telegram posts: use oEmbed API directly -------------------------
    try:
        # Extract netloc without touching urllib (shadowed later by local import)
        _tg_host = url.split("//", 1)[-1].split("/")[0].lower().split(":")[0]
        if _tg_host in ("t.me", "www.t.me", "telegram.me"):
            tg_title, tg_thumb, tg_md = _fetch_telegram_og_data(url)
            if tg_title:
                return tg_title, tg_thumb, False, None, tg_md
    except Exception as _tg_err:
        logger.warning(f"Telegram early-return failed for {url}: {_tg_err}")
    # ---------------------------------------------------------------------

    # --- X/Twitter posts: FxEmbed API ------------------------------------
    post = _fetch_x_post(url)
    if post:
        title, image_url, cached_text = post
        return title, image_url, False, None, cached_text
    # ---------------------------------------------------------------------

    # --- Instagram posts: use OGInstagram embed proxy --------------------
    try:
        if _is_instagram_url(url):
            ig_title, ig_image, ig_md = _fetch_instagram_og_data(url)
            if ig_title:
                return ig_title, ig_image, False, None, ig_md
    except Exception as _ig_err:
        logger.warning(f"Instagram early-return failed for {url}: {_ig_err}")
    # ---------------------------------------------------------------------


    # --- Google Maps links: real map from OpenStreetMap tiles -------------
    try:
        if _is_google_maps_url(url):
            gm_title, gm_image, gm_md = _fetch_google_maps_og_data(url)
            if gm_title:
                return gm_title, gm_image, False, None, gm_md
    except Exception as _gm_err:
        logger.warning(f"Google Maps early-return failed for {url}: {_gm_err}")
    # ---------------------------------------------------------------------

    def parse_html(html_content: str) -> tuple[str | None, str | None]:
        # 1. Extract title
        title = None
        title_m = re.search(r'<meta[^>]*(?:property|name)=["\']og:title["\'][^>]*content=(["\'])([^>]*?)\1', html_content, re.IGNORECASE)
        if not title_m:
            title_m = re.search(r'<meta[^>]*content=(["\'])([^>]*?)\1[^>]*(?:property|name)=["\']og:title["\']', html_content, re.IGNORECASE)
        if title_m:
            import html
            title = html.unescape(title_m.group(2).strip())
        
        if not title:
            # Fallback to <title>
            title_m = re.search(r'<title[^>]*>(.*?)</title>', html_content, re.IGNORECASE | re.DOTALL)
            if title_m:
                import html
                title = html.unescape(title_m.group(1).strip())
        
        # 2. Extract og:image
        image_url = None
        img_m = re.search(r'<meta[^>]*(?:property|name)=["\']og:image["\'][^>]*content=(["\'])([^>]*?)\1', html_content, re.IGNORECASE)
        if not img_m:
            img_m = re.search(r'<meta[^>]*content=(["\'])([^>]*?)\1[^>]*(?:property|name)=["\']og:image["\']', html_content, re.IGNORECASE)
        if not img_m:
            img_m = re.search(r'<meta[^>]*(?:property|name)=["\']twitter:image["\'][^>]*content=(["\'])([^>]*?)\1', html_content, re.IGNORECASE)
        
        if img_m:
            import html
            candidate_url = html.unescape(img_m.group(2).strip())
            candidate_url = urllib.parse.urljoin(url, candidate_url)
            if _is_valid_image_url(candidate_url):
                image_url = candidate_url
                if _is_site_icon(candidate_url, url, html_content):
                    image_url = _SiteLogoURL(candidate_url)
            
        return title, image_url

    def is_anubis_html(html_content: str) -> bool:
        signatures = [
            "Protected by Anubis",
            "Testing to determine if you are a bot!",
            "anubis.techaro.lol"
        ]
        return any(sig in html_content for sig in signatures)

    import urllib.error
    
    hard_failure_code = None
    is_invidious = False
    domain = urllib.parse.urlparse(url).netloc.lower()
    try:
        if database.get_config(f"invidious_domain_{domain}") == "1":
            is_invidious = True
    except Exception:
        pass
    known_invidious = is_invidious

    # First attempt with standard User-Agent
    html_head = None
    try:
        req = urllib.request.Request(
            url, 
            headers={'User-Agent': STANDARD_USER_AGENT}
        )
        with _urlopen(req, timeout=5) as response:
            content_type = response.headers.get('Content-Type', '')
            if 'text/html' in content_type.lower():
                # Read first 512KB
                html_bytes = _read_body(response, MAX_PROBE_BYTES, strict=False)
                html_head = _decode_html(html_bytes, response.headers)
    except urllib.error.HTTPError as e:
        logger.warning(f"Standard fetch failed/blocked for {url} in OG parse: HTTP Error {e.code}: {e.reason}. Trying non-Mozilla User-Agent fallback...")
        if e.code in (401, 403, 404):
            hard_failure_code = e.code
    except Exception as e:
        logger.warning(f"Standard fetch failed/blocked for {url} in OG parse: {e}. Trying non-Mozilla User-Agent fallback...")

    # If first fetch succeeded, check if it's an Anubis block page
    if html_head is not None and is_anubis_html(html_head):
        logger.warning(f"Anubis challenge detected in OG fetch for {url} with standard User-Agent. Triggering fallback...")
        html_head = None  # Force retry

    # Retry with non-Mozilla User-Agent if standard fetch failed or was blocked
    if html_head is None:
        try:
            req = urllib.request.Request(
                url, 
                headers={'User-Agent': NON_MOZILLA_USER_AGENT}
            )
            with _urlopen(req, timeout=5) as response:
                content_type = response.headers.get('Content-Type', '')
                if 'text/html' in content_type.lower():
                    # Read first 512KB
                    html_bytes = _read_body(response, MAX_PROBE_BYTES, strict=False)
                    html_head = _decode_html(html_bytes, response.headers)
                # Succeeded, clear any recorded hard failure code
                hard_failure_code = None
        except urllib.error.HTTPError as e:
            logger.warning(f"Fallback fetch failed for {url} with non-Mozilla User-Agent: HTTP Error {e.code}: {e.reason}")
            if e.code in (401, 403, 404):
                hard_failure_code = e.code
        except Exception as e:
            logger.warning(f"Fallback fetch failed for {url} with non-Mozilla User-Agent: {e}")

    # Parse and extract
    title = None
    image_url = None
    if html_head is not None:
        title, image_url = parse_html(html_head)
        if "alternative front-end to YouTube" in html_head or "alternative frontend to YouTube" in html_head:
            is_invidious = True

    netloc = urllib.parse.urlparse(url).netloc or "Webpage"
    is_fallback_title = (not title) or (title.strip() == netloc) or (title.strip() == "Webpage")

    # If standard fetch was blocked/failed OR we got a fallback title OR we have no preview image, try Jina
    warning = None
    # (a missing preview image alone does not call Jina: it is paid per token)
    local_done = False
    jina_markdown = None
    if (is_fallback_title or hard_failure_code is not None) and _should_use_proxy(url):
        # Proxied domain: extract locally first, so no Jina call is made and no proxy credentials go anywhere
        local_title, local_text = _extract_locally(url)
        if local_text:
            local_done = True
            if local_title and (is_fallback_title or hard_failure_code is not None):
                title = local_title
            jina_markdown = local_text
            hard_failure_code = None
    if not local_done and (is_fallback_title or hard_failure_code is not None):
        logger.info(f"Standard OG parse didn't get a title for {url}. Trying Jina.ai fallback...")
        jina_title, jina_image, jina_markdown, jina_warning = _fetch_from_jina(url)
        if jina_title and jina_title.strip():
            title = jina_title
            # Clear hard failure code if Jina fetch succeeded!
            hard_failure_code = None
        elif jina_warning:
            # Empty title but warning exists: use URL Source as fallback title
            title = f"URL Source: {url}"
            hard_failure_code = None
            
        if jina_image and _is_valid_image_url(jina_image):
            image_url = jina_image
        if jina_markdown and ("alternative front-end to YouTube" in jina_markdown or "alternative frontend to YouTube" in jina_markdown):
            is_invidious = True
        if jina_warning:
            warning = jina_warning

    if is_invidious and not known_invidious:
        try:
            _note_invidious_domain(domain)
        except Exception as db_err:
            logger.warning(f"Failed to save Invidious domain {domain} to config: {db_err}")

    if hard_failure_code is not None:
        return "__FAILED_BLOCK__", f"HTTP {hard_failure_code}", is_invidious, None, None

    if title:
        return title, image_url, is_invidious, warning, jina_markdown

    return netloc, None, is_invidious, warning, None

def _check_url_headers(url: str) -> tuple[str | None, int | str | None, str | None]:
    """
    Checks Content-Length and Content-Type using a lightweight GET request.
    Does standard + fallback User-Agent attempts if needed.
    Returns (error_type, size_or_code, content_type).
    Where error_type can be:
      - "SIZE_LIMIT": Content-Length exceeds 10 MB limit
      - "BINARY_TYPE": Content-Type is a binary/media format
      - "HTTP_ERROR": Hard HTTP failure (e.g. 401, 403, 404)
      - None: check passed
    """
    def check_response(response) -> tuple[str | None, int | None, str | None]:
        content_type = response.headers.get('Content-Type', '').lower()
        
        # 1. Content-Length check (10 MB limit)
        content_length_str = response.headers.get('Content-Length')
        content_length = None
        if content_length_str:
            try:
                content_length = int(content_length_str)
            except ValueError:
                pass
                
        if content_length is not None and content_length > 10 * 1024 * 1024:
            return "SIZE_LIMIT", content_length, content_type
            
        # 2. Content-Type check
        # Non-webpage/binary files (ZIP, MP4, PDFs, audio, video, zip, rar, tar, exe, dmg, etc.)
        binary_types = [
            "application/zip", "application/x-zip-compressed",
            "video/", "audio/", "application/pdf", "application/x-rar-compressed",
            "application/x-tar", "application/x-executable", "application/x-msdownload",
            "application/x-apple-diskimage"
        ]
        if any(bt in content_type for bt in binary_types) and 'text/html' not in content_type:
            return "BINARY_TYPE", content_length, content_type
            
        # For application/octet-stream, only reject if it also looks like a binary file by extension
        if "application/octet-stream" in content_type and 'text/html' not in content_type:
            try:
                parsed_url = urllib.parse.urlparse(url)
                path = urllib.parse.unquote(parsed_url.path).lower()
                binary_extensions = (
                    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".exe", ".dmg", ".pkg", ".deb", ".rpm",
                    ".msi", ".iso", ".bin", ".pdf", ".mp4", ".mp3", ".mov", ".avi", ".mkv", ".wav", ".flac", ".ogg"
                )
                if path.endswith(binary_extensions):
                    return "BINARY_TYPE", content_length, content_type
                # Otherwise, let it pass so it can proceed to standard fetch / Jina AI fallback!
                logger.info(f"Allowing application/octet-stream for {url} because it does not match known binary extensions.")
            except Exception:
                return "BINARY_TYPE", content_length, content_type
            
        return None, content_length, content_type

    import urllib.error
    
    # Standard attempt
    try:
        req = urllib.request.Request(url, headers={'User-Agent': STANDARD_USER_AGENT})
        with _urlopen(req, timeout=5) as response:
            return check_response(response)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404):
            # Record hard block temporarily, will try fallback
            pass
        else:
            return "HTTP_ERROR", e.code, None
    except Exception:
        pass

    # Fallback attempt
    try:
        req = urllib.request.Request(url, headers={'User-Agent': NON_MOZILLA_USER_AGENT})
        with _urlopen(req, timeout=5) as response:
            return check_response(response)
    except urllib.error.HTTPError as e:
        return "HTTP_ERROR", e.code, None
    except Exception as e:
        return "HTTP_ERROR", -1, str(e)

def _download_cached_image(image_url: str, urlhash: str) -> str | None:
    with _instance_access(image_url):
        return _fetch_and_cache_image(image_url, urlhash)


def _download_card_image(image_url: str | None, urlhash: str, cached_text: str | None) -> str | None:
    """The card picture, cached. If the collage of an X post's photos cannot be had, its first photo."""
    if not image_url:
        return None
    path = _download_cached_image(image_url, urlhash)
    post = xposts.split_cached(cached_text)
    # the collage is the one card picture that is not among the pictures of the post
    if not path and post and post[1] and image_url not in post[1]:
        path = _download_cached_image(post[1][0], urlhash)
    return path


# A preview picture that is only the site's logo is drawn small on a wide canvas: clients stretch small
# pictures to a minimum bubble width, so a smaller file alone would not look smaller.
LOGO_CANVAS = (640, 260)
LOGO_SIZE = 220  # longer side of the logo on the canvas
_ICON_SIZE_SUFFIX = re.compile(r"(?:_\d+)?[-_]\d+x\d+$")  # "logo-180x180", Discourse "hash_2_180x180"


class _SiteLogoURL(str):
    """A picture URL that the page also names as its icon. Only such a picture can be drawn small."""


def _is_site_icon(image_url: str, page_url: str, html_content: str) -> bool:
    """True if a <link rel="...icon..."> of the page is this picture: the same URL, or on the same host
    the same file name apart from a size suffix. Pixels alone cannot tell a logo from a chart or a
    studio photo, so this is required as well. No request is made."""
    import html

    def name(url):
        parts = urllib.parse.urlsplit(url)
        stem = _ICON_SIZE_SUFFIX.sub("", parts.path.rsplit("/", 1)[-1].rsplit(".", 1)[0])
        # a short name or a query says too little about the file behind it
        return (parts.netloc.lower(), stem) if len(stem) >= 4 and not parts.query else None

    wanted = name(image_url)
    for tag in re.findall(r"<link\b[^<>]*>", html_content, re.IGNORECASE):
        if not re.search(r"""\brel\s*=\s*["']?[^"'>]*icon""", tag, re.IGNORECASE):
            continue
        href = re.search(r"""\bhref\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", tag, re.IGNORECASE)
        if not href:
            continue
        try:
            icon_url = urllib.parse.urljoin(page_url, html.unescape(next(g for g in href.groups() if g is not None).strip()))
            if icon_url == image_url or (wanted and name(icon_url) == wanted):
                return True
        except ValueError:  # not a URL
            continue
    return False


def _logo_background(img) -> tuple[int, int, int] | None:
    """The canvas colour if this RGBA picture is a flat graphic, else None (when unsure, None).

    Measured on a 128x128 copy of a near-square picture: the border is either transparent or one
    colour, and a few exact colours make up the foreground (photos and gradients do not).
    """
    n = 128
    small = img.resize((n, n), Image.Resampling.BOX)
    pixels = list(zip(*[iter(small.tobytes())] * 4))  # RGBA tuples

    def near(p, q, limit):
        return abs(p[0] - q[0]) <= limit and abs(p[1] - q[1]) <= limit and abs(p[2] - q[2]) <= limit

    border = [pixels[y * n + x] for y in range(n) for x in range(n) if min(x, y, n - 1 - x, n - 1 - y) < 2]
    transparent = sum(p[3] < 16 for p in border) >= 0.95 * len(border)
    if transparent:
        foreground = [p for p in pixels if p[3] >= 128]
    else:
        base = tuple(sorted(p[c] for p in border)[len(border) // 2] for c in range(3))
        if sum(p[3] >= 240 and near(p, base, 12) for p in border) < 0.95 * len(border):
            return None
        foreground = [p for p in pixels if p[3] >= 128 and not near(p, base, 32)]
    if not 0.01 * n * n <= len(foreground) <= 0.9 * n * n:
        return None

    counts = collections.Counter(p[:3] for p in foreground)
    covered = 0
    for _ in range(4):
        if not counts:
            break
        anchor = counts.most_common(1)[0][0]
        for colour in [c for c in counts if near(c, anchor, 10)]:
            covered += counts.pop(colour)
    if covered < 0.9 * len(foreground):
        return None

    if not transparent:
        return base
    light = sum(min(p[:3]) > 200 for p in foreground) > 0.6 * len(foreground)
    return (40, 40, 40) if light else (255, 255, 255)


def _shrink_logo(path: str) -> bool:
    """Redraw the cached WebP preview at `path` small on a wide canvas if it is a flat graphic.

    Runs once per download on a picture of at most 800 px; the rewritten file is the cached verdict.
    """
    temp_path = None
    try:
        with Image.open(path, formats=("WEBP",)) as source:
            width, height = source.size  # from the header: no decode unless near-square
            if getattr(source, "is_animated", False) or not 1 / 1.2 <= width / height <= 1.2:
                return False
            img = source.convert("RGBA")
        background = _logo_background(img)
        if background is None:
            return False
        img.thumbnail((LOGO_SIZE, LOGO_SIZE), Image.Resampling.LANCZOS)  # never enlarges
        canvas = Image.new("RGBA", LOGO_CANVAS, background + (255,))
        canvas.alpha_composite(img, ((LOGO_CANVAS[0] - img.width) // 2, (LOGO_CANVAS[1] - img.height) // 2))
        # a name of its own: two jobs can work on the same link at once
        handle, temp_path = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
        os.close(handle)
        canvas.convert("RGB").save(temp_path, format="WEBP", quality=90)
        os.replace(temp_path, path)
        return True
    except Exception as e:  # the preview stays as it was
        logger.warning(f"Logo check failed for {path}: {e}")
        return False
    finally:
        if temp_path and os.path.exists(temp_path):
            os.unlink(temp_path)


def _fetch_and_cache_image(image_url: str, urlhash: str) -> str | None:
    """
    Downloads an image URL and saves it in the persistent cache directory.
    Returns absolute path of the cached file, or None if failed.
    """
    if image_url and image_url.startswith(MAP_PREVIEW_SCHEME):
        return _render_map_image(image_url[len(MAP_PREVIEW_SCHEME):], urlhash)

    if not _is_valid_image_url(image_url):
        logger.info(f"Skipping invalid or non-fetchable image URL for preview: {image_url}")
        return None

    is_bot_service = any(
        k in image_url.lower() for k in ("instagram", "kkclip", "vxinsta", "tiktok", "twitter", "x.com", "fxtwitter", "vxtwitter", "rapidcdn")
    )
    user_agents = [BOT_USER_AGENT, STANDARD_USER_AGENT, NON_MOZILLA_USER_AGENT] if is_bot_service else [STANDARD_USER_AGENT, BOT_USER_AGENT, NON_MOZILLA_USER_AGENT]

    response_data = None
    content_type = ""
    deadline = _deadline()
    for ua in user_agents:
        if time.monotonic() >= deadline:
            break
        try:
            req = urllib.request.Request(
                image_url, 
                headers={'User-Agent': ua}
            )
            with _urlopen(req, timeout=8) as response:
                ct = response.headers.get('Content-Type', '')
                if 'svg' in ct.lower():
                    logger.info(f"Skipping SVG content-type as preview: {image_url}")
                    return None
                if 'image' in ct.lower():
                    data = _read_body(response, MAX_IMAGE_BYTES, deadline)
                    if data:
                        response_data = data
                        content_type = ct
                        break
        except Exception as e:
            logger.warning(f"Fetch failed for image {image_url} with UA {ua[:30]}: {e}")

    if not response_data:
        logger.warning(f"Could not download image data from {image_url} with any User-Agent")
        return None

    # Try to compress and resize the image using Pillow (max 800px on the longer side, WebP format)
    img = None
    try:
        import io
        from PIL import Image
        
        img = _open_image(response_data)
        width, height = getattr(img, "original_size", img.size)
        
        cached_filename = f"og_{urlhash}.webp"
        cached_path = os.path.join(CACHE_DIR, cached_filename)
        new_w, new_h, is_anim = _save_image_as_webp(img, cached_path, max_dim=800, quality=80)
        
        orig_size_str = _format_size(len(response_data))
        comp_size_str = _format_size(os.path.getsize(cached_path))
        logger.info(f"Compressed OG image to WebP (animated={is_anim}): {width}x{height} -> {new_w}x{new_h} ({orig_size_str} -> {comp_size_str})")
        if not is_anim and isinstance(image_url, _SiteLogoURL) and _shrink_logo(cached_path):
            logger.info(f"Preview image is a logo, drawn small: {image_url}")
        return cached_path
    except ImageRefused as refused:
        # not stored as it came either: the core would have to decode it
        logger.warning(f"No preview image from {image_url}: {refused}")
        return None
    except Exception as pillow_err:
        if img is None or img.original_size[0] * img.original_size[1] > MAX_IMAGE_PIXELS:
            logger.warning(f"No preview image from {image_url}: {pillow_err}")
            return None
        logger.warning(f"Pillow image compression failed: {pillow_err}. Falling back to original bytes.")
        try:
            ext = ".jpg"
            if "png" in content_type.lower():
                ext = ".png"
            elif "webp" in content_type.lower():
                ext = ".webp"
            elif "gif" in content_type.lower():
                ext = ".gif"
                
            cached_filename = f"og_{urlhash}{ext}"
            cached_path = os.path.join(CACHE_DIR, cached_filename)
            
            with open(cached_path, "wb") as f:
                f.write(response_data)
                
            return cached_path
        except Exception as e:
            logger.warning(f"Failed to write fallback original image to {cached_path}: {e}")
            return None
            
    return None

def _format_preview_buttons(bot, accid, from_id, urlhash: str) -> str:
    """Format action buttons shown below preview cards."""
    buttons = f"⚡\u00a0/tldr_{urlhash}   🖥️\u00a0/preview_{urlhash}   📦\u00a0/webxdc_{urlhash}"
    if _is_dc_admin(bot, accid, from_id):
        buttons += f"   🏛️\u00a0/keep_{urlhash}"
    return buttons


def _format_group_link_caption(
    url: str,
    title: str,
    urlhash: str,
    bot,
    accid,
    from_id,
    warning: str | None = None,
    jina_markdown: str | None = None,
) -> str:
    """Format caption for group/chat link preview card."""
    title = _caption_text(title)
    warning = _caption_text(warning, 300) if warning else warning
    if _is_instagram_url(url):
        # Format Instagram preview: description (if present) before author source link, no action buttons
        parts = []
        author = title
        desc = ""
        if ": " in title:
            author, desc = title.split(": ", 1)
        if desc.strip():
            parts.append(desc.strip())
        parts.append(f"🌐 [{author.strip()}]({url})")
        if warning:
            parts.append(f"Warning: {warning}")
        return "\n\n".join(parts)

    post = xposts.split_cached(jina_markdown)
    if post:
        # the post itself under the original link; the first line of its text is the author
        author, _, text = post[0].partition("\n")
        body = text.strip()
        return _fit_dc_text(f"🌐 [{author}]({url})\n\n", body,
                            ("\n\n" if body else "") + _format_preview_buttons(bot, accid, from_id, urlhash))

    emoji_prefix = "🌐" if _is_telegram_url(url) else ("🤖🌐" if jina_markdown else "🌐")
    buttons = _format_preview_buttons(bot, accid, from_id, urlhash)
    if warning:
        return f"{emoji_prefix} [{title}]({url})\n\nWarning: {warning}\n\n{buttons}"
    else:
        return f"{emoji_prefix} [{title}]({url})\n\n{buttons}"


def _do_group_link_preview(bot, accid, chat_id, from_id, url: str):
    """Fetches OG data, downloads banner image, and sends preview options to group (with 1h cache)."""
    try:
        # 1. Skip if the URL matches exclusion pattern
        if database.is_excluded(url):
            logger.info(f"URL excluded from preview: {url}")
            return

        # 2. Get or create short hash in SQLite database
        urlhash = database.get_or_create_url_hash(url)
        
        # 3. Check Cache
        cached = database.get_cached_og(urlhash)
        if cached:
            created_at = cached.get("created_at", 0)
            if time.time() - cached.get("created_at", 0) < CACHE_MAX_AGE:
                cached_title = cached.get("title", "")
                cached_image_path = cached.get("image_path")
                
                # Suppress if cached as a failed block
                if cached_title == "__INVIDIOUS__":
                    if _is_yt_bot_in_chat(bot, accid, chat_id):
                        video_id = cached_image_path
                        yt_link = f"https://youtu.be/{video_id}"
                        logger.info(f"Invidious cache hit. Forwarding to YT Bot: {yt_link}")
                        _send(bot, accid, chat_id, yt_link)
                        return
                elif cached_title == "__FAILED_BLOCK__":
                    logger.info(f"Suppressing group preview due to cached hard failure block for {url}")
                    return
                
                # If cached title starts with "📝 ", it's a file preview
                if cached_title and (cached_title.startswith("📝 ") or cached_title.startswith("📝")):
                    title_text = cached_title.lstrip("📝").strip()
                    caption = (
                        f"📝 [{title_text}]({url})\n\n"
                        f"💾 /download_{urlhash}"
                    )
                    database.log_cache_event("og", True)
                    _send(bot, accid, chat_id, caption, requester=from_id, url=url)
                    return
                  # Verify that if there is a cached image path, the file still exists on disk.
                  # If cached_image_path is missing for an Instagram URL, treat as cache miss to re-attempt image fetch.
                is_missing_ig_image = not cached_image_path and _is_instagram_url(url)
                if not is_missing_ig_image and (not cached_image_path or os.path.exists(cached_image_path)):
                    logger.info(f"OG Cache hit for group preview: {url}")
                    database.log_cache_event("og", True)
                    cached_warning = cached.get("warning")
                    cached_jina_markdown = cached.get("jina_markdown")
                    caption = _format_group_link_caption(
                        url, cached_title, urlhash, bot, accid, from_id,
                        warning=cached_warning, jina_markdown=cached_jina_markdown
                    )

                    if cached_image_path:
                        _send(bot, accid, chat_id, caption, file=cached_image_path, requester=from_id, url=url)
                    else:
                        _send(bot, accid, chat_id, caption, requester=from_id, url=url)
                    return
        
        # 4. Cache Miss - Fetch OG tags or file info
        logger.info(f"OG Cache miss for group preview: {url}. Fetching from network.")
        database.log_cache_event("og", False)
        
        # A post link is never a file, and x.com is not asked about one
        is_file, filename, size = (False, "", 0) if _x_post_id(url) else _detect_and_get_file_info(url)
        if is_file:
            filename = _caption_text(filename, 120)
            if size > 0:
                title = f"{filename} ({_format_size(size)})"
            else:
                title = f"{filename}"
                
            # Cache file preview in OG cache
            database.add_cached_og(urlhash, f"📝 {title}", None)
            
            caption = (
                f"📝 [{title}]({url})\n\n"
                f"💾 /download_{urlhash}"
            )
            _send(bot, accid, chat_id, caption, requester=from_id, url=url)
            return
 
        title, image_url, is_invidious, warning, jina_markdown = _get_og_preview_data(url)
        
        if is_invidious:
            video_id = _extract_youtube_id_from_invidious(url)
            if video_id:
                # Cache as invidious
                database.add_cached_og(urlhash, "__INVIDIOUS__", video_id)
                if _is_yt_bot_in_chat(bot, accid, chat_id):
                    yt_link = f"https://youtu.be/{video_id}"
                    logger.info(f"Invidious URL detected. Forwarding to YT Bot: {yt_link}")
                    _send(bot, accid, chat_id, yt_link)
                    return
        
        if title == "__FAILED_BLOCK__":
            # Cache failure for 1 hour to prevent redundant requests
            _cache_og(urlhash, "__FAILED_BLOCK__", image_url)
            logger.warning(f"Suppressing group preview for {url} due to hard failure block: {image_url}")
            return
        
        # 5. Format caption and compile readability HTML preview if Jina is used
        if jina_markdown and not xposts.split_cached(jina_markdown):
            _save_jina_preview_to_cache(url, urlhash, title, jina_markdown)
            
        caption = _format_group_link_caption(
            url, title, urlhash, bot, accid, from_id,
            warning=warning, jina_markdown=jina_markdown
        )
        
        # 6. Download image if exists, saving to persistent cache folder
        img_cache_path = _download_card_image(image_url, urlhash, jina_markdown)
            
        # 7. Add to SQLite cache
        _cache_og(urlhash, title, img_cache_path, warning, jina_markdown)
        
        # 8. Send to group
        if img_cache_path and os.path.exists(img_cache_path):
            _send(bot, accid, chat_id, caption, file=img_cache_path, requester=from_id, url=url)
        else:
            _send(bot, accid, chat_id, caption, requester=from_id, url=url)
            
    except Exception as e:
        logger.error(f"Error in _do_group_link_preview: {e}")


def _do_download(bot, accid, chat_id, req_msg_id, from_id, url: str):
    """Downloads the file and sends it to the chat."""
    if _is_internal_or_invalid_url(url):
        logger.info(f"Local or invalid URL check hit for download: {url} in chat {chat_id}")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, f"❌ Failed to process URL.\nReason: Local, internal, or invalid host/IP address.")
        return

    import hashlib
    url_hash = hashlib.md5(url.encode("utf-8")).hexdigest()
    cache_key = f"{url_hash}_download"
    urlhash = database.get_or_create_url_hash(url)
    
    # 0. Check cache
    cached = database.get_cached_preview(cache_key)
    if cached:
        created_at = cached.get("created_at", 0)
        filepath = cached.get("filepath", "")
        title = cached.get("title", "")
        filesize = cached.get("filesize", 0)
        
        if time.time() - created_at < CACHE_MAX_AGE and os.path.exists(filepath):
            logger.info(f"Cache hit for URL download: {url}. Sending cached file: {filepath}")
            database.log_cache_event("article", True)
            _react(bot, accid, req_msg_id, "⏳")
            
            caption = f"📝 {title}\n\n🔗 {url}"
            _send(bot, accid, chat_id, caption, file=filepath, requester=from_id, url=url, req_msg_id=req_msg_id)
            _react(bot, accid, req_msg_id, "☑️")
            database.add_preview_log(chat_id, from_id, url, title, filesize, False)
            return

    database.log_cache_event("article", False)
    # 1. React with loading icon
    _react(bot, accid, req_msg_id, "⏳")
    
    # 2. Get file info to know the filename
    cached_og = database.get_cached_og(urlhash)
    is_fresh_og = False
    if cached_og:
        created_at = cached_og.get("created_at", 0)
        if time.time() - created_at < CACHE_MAX_AGE:
            is_fresh_og = True

    size = 0
    filename = ""
    if is_fresh_og:
        title = cached_og.get("title", "")
        if title and (title.startswith("📝 ") or title.startswith("📝")):
            # Extract filename from title
            raw_title = title.lstrip("📝").strip()
            filename = raw_title
            if " (" in raw_title and raw_title.endswith(")"):
                filename = raw_title.rsplit(" (", 1)[0]
    
    if not filename:
        is_file, filename, size = _detect_and_get_file_info(url)

    if not filename:
        # Fallback to URL path
        parsed = urllib.parse.urlparse(url)
        path = urllib.parse.unquote(parsed.path)
        filename = os.path.basename(path)
        if not filename:
            filename = "downloaded_file"
        
    if not _disk_has_room(size if isinstance(size, int) else 0):
        logger.warning(f"Refusing download of {url}: cache is over its size cap or the disk is nearly full")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, "❌ Failed to download file.\nReason: The bot's storage is full right now. Please try again later.")
        return

    tmpdir = tempfile.mkdtemp(prefix="webdownload_")
    temp_filepath = os.path.join(tmpdir, _clean_filename(filename))
    
    success, err = _download_file(url, temp_filepath)
    if not success:
        logger.error(f"Download failed for URL {url}: {err}")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, f"❌ Failed to download file.\nReason: {err}")
        shutil.rmtree(tmpdir, ignore_errors=True)
        return
        
    try:
        filesize = os.path.getsize(temp_filepath)
        if not _disk_has_room(filesize):
            raise RuntimeError("cache full")
        safe_fname = f"dl_{urlhash}_{_clean_filename(filename)}"
        cache_path = os.path.join(CACHE_DIR, safe_fname)
        
        # Move to persistent cache
        shutil.move(temp_filepath, cache_path)
        
        # Cache preview in database
        database.add_cached_preview(cache_key, cache_path, filename, filesize)
        
        # Format caption
        caption = f"📝 {filename}\n\n🔗 {url}"
        
        # Send attachment
        _send(bot, accid, chat_id, caption, file=cache_path, requester=from_id, url=url, req_msg_id=req_msg_id)
        _react(bot, accid, req_msg_id, "☑️")
        
        # Store log stats
        database.add_preview_log(chat_id, from_id, url, filename, filesize, False)
        
    except Exception as e:
        logger.error(f"Error packing downloaded file: {e}")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, "❌ Error processing downloaded file. Please try again later.")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _get_og_image_filepath(urlhash: str, cached_og: dict | None) -> str | None:
    """Returns local downloaded file path of OG preview image, downloading it if necessary."""
    if not cached_og:
        return None
    img_path = cached_og.get("image_path")
    if not img_path:
        return None
    if os.path.exists(img_path):
        return img_path
    if img_path.startswith("http://") or img_path.startswith("https://"):
        downloaded = _download_cached_image(img_path, urlhash)
        if downloaded and os.path.exists(downloaded):
            title = cached_og.get("title", "")
            warning = cached_og.get("warning")
            jina_md = cached_og.get("jina_markdown")
            database.add_cached_og(urlhash, title, downloaded, warning, jina_md)
            return downloaded
    return None

MAX_MONOLITH_OUTPUT_BYTES = 50 * 1024 * 1024
# Memory monolith may allocate, so that one very large page cannot take the whole container (0 = no limit)
MONOLITH_MEMORY_MB = _env_int("MONOLITH_MEMORY_MB", 1024, 0, 16384)


def _monolith_command(args: list) -> list:
    """The monolith command line, under `prlimit` where the system has it (Linux)."""
    prlimit = shutil.which("prlimit")
    if not MONOLITH_MEMORY_MB or not prlimit:
        return ["monolith", *args]
    return [prlimit, f"--data={MONOLITH_MEMORY_MB * 1024 * 1024}", "--", "monolith", *args]


def _run_monolith_job(url: str, output_path: str) -> tuple[int | None, str]:
    """Run monolith for /archive (with one retry for Anubis pages) from a worker thread."""
    def run(user_agent):
        options = (["-I"] if ARCHIVE_ISOLATE else []) + ([] if ARCHIVE_JAVASCRIPT else ["-j"])
        cmd = _monolith_command(["-e", *options, "-t", "60", "-u", user_agent, url, "-o", output_path])
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(_run_monolith_process(cmd, url))
        finally:
            loop.close()

    code, err = run(STANDARD_USER_AGENT)
    # Self-healing retry for Anubis block
    if code == 0 and os.path.exists(output_path) and _is_anubis_blocked(output_path):
        logger.warning(f"Anubis challenge detected for {url}. Retrying with non-Mozilla user agent...")
        try:
            os.remove(output_path)
        except Exception as remove_err:
            logger.warning(f"Error removing Anubis-blocked output: {remove_err}")
        code, err = run(NON_MOZILLA_USER_AGENT)
    return code, err


def _do_preview(bot, accid, chat_id, req_msg_id, from_id, url: str, mode: str):
    """Run preview/archive generation in background thread."""
    if _is_internal_or_invalid_url(url):
        logger.info(f"Local or invalid URL check hit for preview: {url} in chat {chat_id}")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, f"❌ Failed to process URL.\nReason: Local, internal, or invalid host/IP address.")
        return

    # 0. Check exclusions first!
    if database.is_excluded(url):
        logger.info(f"Exclusion hit for URL: {url} in chat {chat_id}")
        _react(bot, accid, req_msg_id, "⚠️")
        _send(bot, accid, chat_id, f"⚠️ This URL is in the exclusion list.")
        return

    # Check cache for hard block fast rejection or redirect
    urlhash = database.get_or_create_url_hash(url)
    cached_og = database.get_cached_og(urlhash)

    is_fresh_og = False
    if cached_og:
        created_at = cached_og.get("created_at", 0)
        if time.time() - created_at < CACHE_MAX_AGE:
            is_fresh_og = True

    if is_fresh_og:
        title = cached_og.get("title", "")
        if title and (title.startswith("📝 ") or title.startswith("📝")):
            logger.info(f"URL {url} is cached as a file. Redirecting from preview/archive to download.")
            _do_download(bot, accid, chat_id, req_msg_id, from_id, url)
            return

        if title == "__INVIDIOUS__":
            if _is_yt_bot_in_chat(bot, accid, chat_id):
                video_id = cached_og.get("image_path")
                yt_link = f"https://youtu.be/{video_id}"
                logger.info(f"Manual preview Invidious cache hit. Forwarding to YT Bot: {yt_link}")
                _send(bot, accid, chat_id, yt_link)
                _react(bot, accid, req_msg_id, "☑️")
                return

        if title == "__FAILED_BLOCK__":
            reason = cached_og.get("image_path") or "HTTP 403 Forbidden"
            if "HTTP 403" in reason:
                reason = "HTTP 403 Forbidden"
            elif "HTTP 401" in reason:
                reason = "HTTP 401 Unauthorized"
            elif "HTTP 404" in reason:
                reason = "HTTP 404 Not Found"
            logger.warning(f"Fast-rejecting manual preview request for {url} because website is blocking bot requests ({reason}).")
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ Failed to generate web preview.\nReason: Website is blocking bot requests ({reason}).")
            return
    else:
        # Check if URL is a file URL (network call)
        is_file, filename, size = (False, "", 0) if _x_post_id(url) else _detect_and_get_file_info(url)
        if is_file:
            logger.info(f"URL {url} is detected as a file. Redirecting from preview/archive to download.")
            _do_download(bot, accid, chat_id, req_msg_id, from_id, url)
            return

        # If not in cache, do a fast pre-check to populate the cache and avoid network overhead on blocked sites!
        logger.info(f"Pre-checking URL status for {url}...")
        og_title, og_image, is_invidious, warning, jina_markdown = _get_og_preview_data(url)
        if is_invidious:
            video_id = _extract_youtube_id_from_invidious(url)
            if video_id:
                database.add_cached_og(urlhash, "__INVIDIOUS__", video_id)
                if _is_yt_bot_in_chat(bot, accid, chat_id):
                    yt_link = f"https://youtu.be/{video_id}"
                    logger.info(f"Manual preview Invidious URL pre-check hit. Forwarding to YT Bot: {yt_link}")
                    _send(bot, accid, chat_id, yt_link)
                    _react(bot, accid, req_msg_id, "☑️")
                    return
                cached_og = {"title": og_title, "image_path": og_image, "warning": warning, "jina_markdown": jina_markdown}
        elif og_title == "__FAILED_BLOCK__":
            _cache_og(urlhash, "__FAILED_BLOCK__", og_image)
            cached_og = {"title": "__FAILED_BLOCK__", "image_path": og_image, "warning": None, "jina_markdown": None}
        else:
            img_cache_path = _download_card_image(og_image, urlhash, jina_markdown)
            _cache_og(urlhash, og_title, img_cache_path, warning, jina_markdown)
            cached_og = {"title": og_title, "image_path": img_cache_path, "warning": warning, "jina_markdown": jina_markdown}

        if cached_og and cached_og.get("title") == "__FAILED_BLOCK__":
            reason = cached_og.get("image_path") or "HTTP 403 Forbidden"
            if "HTTP 403" in reason:
                reason = "HTTP 403 Forbidden"
            elif "HTTP 401" in reason:
                reason = "HTTP 401 Unauthorized"
            elif "HTTP 404" in reason:
                reason = "HTTP 404 Not Found"
            logger.warning(f"Fast-rejecting manual preview request for {url} because website is blocking bot requests ({reason}).")
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ Failed to generate web preview.\nReason: Website is blocking bot requests ({reason}).")
            return

    import hashlib
    url_hash = hashlib.md5(url.encode("utf-8")).hexdigest()
    cache_key = f"{url_hash}_{mode}"

    # 0. Check cache
    cached = database.get_cached_preview(cache_key)
    if cached:
        created_at = cached.get("created_at", 0)
        filepath = cached.get("filepath", "")
        title = cached.get("title", "")
        filesize = cached.get("filesize", 0)
        
        if time.time() - created_at < CACHE_MAX_AGE and os.path.exists(filepath):
            logger.info(f"Cache hit for URL: {url} (mode={mode}). Sending cached preview: {filepath}")
            database.log_cache_event("article", True)
            _react(bot, accid, req_msg_id, "⏳")
            
            jina_md = cached_og.get("jina_markdown") if cached_og else None
            caption = _format_preview_caption(title, url, mode, chat_id, jina_markdown=jina_md)
            _send(bot, accid, chat_id, caption, file=filepath, requester=from_id, url=url, req_msg_id=req_msg_id)
            _react(bot, accid, req_msg_id, "☑️")
            database.add_preview_log(chat_id, from_id, url, title, filesize, 1 if mode == "archive" else 0)
            return

    database.log_cache_event("article", False)
    # 0.5 Pre-check URL Content-Length and Content-Type to avoid downloading heavy/binary payloads
    # Only check if we don't have a fresh cached OG indicating it's a valid webpage (or an X post
    # already read from the API)
    post = xposts.split_cached(cached_og.get("jina_markdown")) if cached_og else None
    if not is_fresh_og and not post:
        err_type, val, ctype = _check_url_headers(url)
        if err_type == "SIZE_LIMIT":
            size_str = _format_size(val) if isinstance(val, int) else "unknown size"
            logger.warning(f"Rejecting manual preview for {url} because declared Content-Length {size_str} exceeds 10 MB limit.")
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ Failed to generate web preview.\nReason: The remote file size ({size_str}) exceeds the limit of 10 MB.")
            return
        elif err_type == "BINARY_TYPE":
            logger.warning(f"Rejecting manual preview for {url} because Content-Type is a binary/media format: {ctype}.")
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ Failed to generate web preview.\nReason: The target URL points to a binary or media file ({ctype or 'unknown type'}), not a webpage.")
            return
        elif err_type == "HTTP_ERROR" and isinstance(val, int) and val in (401, 403, 404):
            logger.warning(f"Rejecting manual preview for {url} due to HTTP {val} returned during headers check.")
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ Failed to generate web preview.\nReason: Website is blocking bot requests (HTTP {val}).")
            return

    logger.info(f"Starting generation for URL: {url} (mode={mode}) in chat {chat_id}")
    
    # 1. React with loading icon
    _react(bot, accid, req_msg_id, "⏳")

    domain = urllib.parse.urlparse(url).netloc or "webpage"
    tmpdir = tempfile.mkdtemp(prefix="webpreview_")
    output_path = os.path.join(tmpdir, "output.html")

    if mode in ("readability", "webxdc"):
        # Check if we already have the Jina markdown cached to avoid hitting network/Jina again
        cached_jina_markdown = cached_og.get("jina_markdown") if cached_og else None
        compiled_jina_success = False
        if cached_jina_markdown:
            try:
                from bs4 import BeautifulSoup
                import base64
                import datetime
                
                if post:
                    summary = xposts.reader_html(*post)
                else:
                    cleaned_md = _clean_jina_markdown(cached_jina_markdown, cached_og.get("title"))
                    summary = markdown_to_html(cleaned_md)
                soup = BeautifulSoup(summary, BS_PARSER)
                
                _inline_soup_images(soup, url)
                _process_soup_links(soup)

                downloaded_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M GMT")
                final_html = _render_reader_html(
                    title=cached_og.get("title") or "Webpage Preview",
                    url=url,
                    domain=domain,
                    content=str(soup),
                    downloaded_at=downloaded_at
                )
                with open(output_path, "w", encoding="utf-8") as f:
                    f.write(final_html)
                compiled_jina_success = True
                res = cached_og.get("title") or "Webpage Preview"
                logger.info(f"Successfully compiled readability preview from cached Jina markdown for {url}")
            except Exception as jina_comp_err:
                logger.warning(f"Failed to compile cached Jina markdown for {url}: {jina_comp_err}")
                
        if compiled_jina_success:
            success = True
        else:
            success, res = _generate_readability_preview(url, output_path)
            
        if not success:
            logger.error(f"Readability failed for URL {url}: {res}")
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ Failed to generate readability web preview.\nReason: {res}")
            shutil.rmtree(tmpdir, ignore_errors=True)
            return
        title = res
    else:
        # Monolith compilation: the "archive" pool runs one job at a time, each behind the filtering proxy
        code, err = _run_monolith_job(url, output_path)
        
        if code != 0 or not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
            logger.error(f"Monolith failed with code {code} for URL {url}. Error: {err}")
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ Failed to generate web archive.\nReason: {err or 'Empty or missing output file.'}")
            shutil.rmtree(tmpdir, ignore_errors=True)
            return

        # Refuse oversized output before it is parsed and re-encoded
        if os.path.getsize(output_path) > MAX_MONOLITH_OUTPUT_BYTES:
            size_str = _format_size(os.path.getsize(output_path))
            logger.warning(f"Rejecting monolith output for {url}: {size_str}")
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, f"❌ Failed to generate web preview/archive.\nReason: The generated page size ({size_str}) exceeds the maximum delivery limit of 50 MB.")
            shutil.rmtree(tmpdir, ignore_errors=True)
            return

        if ARCHIVE_ISOLATE:
            drop_connection_hints(output_path)

        # Post-compress monolith inlined images to shrink the size!
        compress_monolith_html(output_path)
        title = _extract_title(output_path) or domain

    # Check compiled/preview size limit (50 MB)
    compiled_size = os.path.getsize(output_path)
    if compiled_size > 50 * 1024 * 1024:
        size_str = _format_size(compiled_size)
        logger.warning(f"Rejecting generated output for {url} because size {size_str} exceeds 50 MB limit.")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, f"❌ Failed to generate web preview/archive.\nReason: The generated page size ({size_str}) exceeds the maximum delivery limit of 50 MB.")
        shutil.rmtree(tmpdir, ignore_errors=True)
        return

    try:
        # 4. Extract clean filename and package
        if mode == "webxdc":
            safe_fname = _safe_filename(domain, False, f"{urlhash}webxdc").replace(".html", ".xdc")
            if not safe_fname.endswith(".xdc"):
                safe_fname += ".xdc"
            cache_path = os.path.join(CACHE_DIR, safe_fname)
            og_img_path = _get_og_image_filepath(urlhash, cached_og)
            if not _package_webxdc(output_path, cache_path, title, url, og_image_path=og_img_path):
                raise RuntimeError("WebXDC packaging failed")
        else:
            safe_fname = _safe_filename(domain, mode == "archive", f"{urlhash}{mode}")
            cache_path = os.path.join(CACHE_DIR, safe_fname)
            shutil.move(output_path, cache_path)
            
        filesize = os.path.getsize(cache_path)
        
        # Cache preview in database
        if mode == "archive" or not _x_api_unavailable():  # an archive does not depend on the API
            database.add_cached_preview(cache_key, cache_path, title, filesize)
        
        # 6. Format caption
        jina_md = cached_og.get("jina_markdown") if cached_og else None
        caption = _format_preview_caption(title, url, mode, chat_id, jina_markdown=jina_md)
        
        # 7. Send attachment
        _send(bot, accid, chat_id, caption, file=cache_path, requester=from_id, url=url, req_msg_id=req_msg_id)
        _react(bot, accid, req_msg_id, "☑️")
        
        # 8. Store log stats
        database.add_preview_log(chat_id, from_id, url, title, filesize, 1 if mode == "archive" else 0)
        
    except Exception as e:
        logger.error(f"Error packing preview file: {e}")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, f"❌ Error packing preview file: {e}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ── Preview Trigger Handler ──

def _handle_preview_command(bot, accid, event, mode: str):
    """Processes `/preview`, `/previewjs`, `/archive`, and `/webxdc` triggers."""
    msg = event.msg
    
    if _is_duplicate_msg(msg.id, "preview"):
        return

    # Check Rate Limit
    if _is_rate_limited(bot, accid, msg.from_id):
        _react(bot, accid, msg.id, "⏱")
        return

    # Extract target URL
    url = ""
    payload = event.payload.strip() if event.payload else ""
    
    # 1. Check if we have an explicit URL payload
    if payload:
        url_match = re.search(r'(https?://[^\s<>"]+)', payload)
        if url_match:
            url = _clean_url_params(_strip_url_trailing_junk(url_match.group(1)))
            
    # 2. Check if this is a quote reply and no explicit payload is given
    else:
        quote = getattr(msg, "quote", None) or (msg.get("quote") if isinstance(msg, dict) else None)
        if quote:
            quoted_text = ""
            if isinstance(quote, dict):
                quoted_text = quote.get("text", "")
            else:
                quoted_text = getattr(quote, "text", "")
                
            if quoted_text:
                url_match = re.search(r'(https?://[^\s<>"]+)', quoted_text)
                if url_match:
                    url = _clean_url_params(_strip_url_trailing_junk(url_match.group(1)))

    # If no URL resolved
    if not url:
        _send(bot, accid, msg.chat_id, 
              "Usage:\n"
              "• `/preview <url>` — Save page (compressed reader-mode, recommended)\n"
              "• `/webxdc <url>` — Save page as a WebXDC app 📱\n"
              f"• `/archive <url>` — Save page (full monolith {'with JS enabled' if ARCHIVE_JAVASCRIPT else 'without JavaScript'})\n"
              "• Reply `/preview`, `/webxdc` or `/archive` to another message containing a link.")
        return

    # Run in the background, within the global limits
    _start_job_or_react(bot, accid, msg.id, _do_preview,
                        (bot, accid, msg.chat_id, msg.id, msg.from_id, url, mode),
                        user_id=msg.from_id, chat_id=msg.chat_id, heavy=True,
                        pool="archive" if mode == "archive" else "heavy")


def _save_to_karakeep(url: str) -> tuple[bool, str]:
    """Save a URL to KaraKeep via API. Returns (success, bookmark_id_or_error)."""
    endpoint = f"{KARAKEEP_URL}/api/v1/bookmarks"
    payload = {"type": "link", "url": url}
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        headers={
            "Authorization": f"Bearer {KARAKEEP_API_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with _urlopen(req, timeout=15) as resp:
            body = json.loads(_read_api(resp).decode("utf-8"))
            bookmark_id = body.get("id", "")
            if not bookmark_id:
                return False, "No ID returned in response"
    except urllib.error.HTTPError as e:
        error_body = ""
        try:
            error_body = e.read(65536).decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        logger.warning(f"KaraKeep API error {e.code}: {error_body}")
        return False, f"HTTP {e.code}: {e.reason}"
    except Exception as e:
        logger.warning(f"KaraKeep API request failed: {e}")
        return False, str(e)

    # Attach tags if configured
    if KARAKEEP_TAGS:
        tag_endpoint = f"{KARAKEEP_URL}/api/v1/bookmarks/{bookmark_id}/tags"
        tag_payload = {"tags": [{"tagName": tag} for tag in KARAKEEP_TAGS]}
        tag_data = json.dumps(tag_payload).encode("utf-8")
        tag_req = urllib.request.Request(
            tag_endpoint,
            data=tag_data,
            headers={
                "Authorization": f"Bearer {KARAKEEP_API_KEY}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with _urlopen(tag_req, timeout=10) as tag_resp:
                pass
        except Exception as e:
            logger.warning(f"Failed to attach tags to KaraKeep bookmark {bookmark_id}: {e}")
            # We still return True because the bookmark itself was saved successfully
            return True, bookmark_id

    return True, bookmark_id


def _check_wayback_availability(url: str, auth_header: str | None = None, max_age_seconds: int = 3600) -> str | None:
    """
    Check if Wayback Machine has a RECENT snapshot of the URL.
    Only snapshots created within `max_age_seconds` (default: 1 hour) are accepted,
    preventing stale historical snapshots (e.g. from years ago) from masquerading
    as successful fresh saves.
    """
    try:
        api_url = f"https://archive.org/wayback/available?url={urllib.parse.quote(url, safe='')}"
        headers = {
            "User-Agent": STANDARD_USER_AGENT,
            "Accept": "application/json",
        }
        if auth_header:
            headers["Authorization"] = auth_header
        req = urllib.request.Request(api_url, headers=headers)
        with _urlopen(req, timeout=10) as resp:
            data = json.loads(_read_api(resp).decode("utf-8"))
            snapshots = data.get("archived_snapshots", {})
            closest = snapshots.get("closest", {})
            if closest.get("available") and closest.get("url"):
                snapshot_url = closest["url"]
                ts_str = str(closest.get("timestamp", "")).strip()
                if not ts_str:
                    m = re.search(r"/web/(\d{14})", snapshot_url)
                    if m:
                        ts_str = m.group(1)

                if ts_str:
                    try:
                        snapshot_dt = datetime.strptime(ts_str[:14], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
                        now_dt = datetime.now(timezone.utc)
                        age_seconds = (now_dt - snapshot_dt).total_seconds()
                        if -300 <= age_seconds <= max_age_seconds:
                            logger.info(f"Found recent Wayback snapshot ({age_seconds:.0f}s old): {snapshot_url}")
                            return snapshot_url
                        else:
                            logger.warning(
                                f"Wayback snapshot found for {url} but is too old ({age_seconds / 86400:.1f} days old, ts={ts_str}): {snapshot_url}"
                            )
                            return None
                    except Exception as parse_err:
                        logger.warning(f"Failed to parse Wayback timestamp '{ts_str}': {parse_err}")
                        return None
                else:
                    logger.warning(f"Wayback snapshot found for {url} without valid timestamp: {snapshot_url}")
                    return None
    except Exception as e:
        logger.debug(f"Wayback availability check failed for {url}: {e}")
    return None


def _save_to_web_archive(url: str) -> tuple[bool, str]:
    """
    Save a URL to Web Archive (Wayback Machine).
    Supports authenticated SPN2 API (with WAYBACK_ACCESS_KEY / WAYBACK_SECRET_KEY),
    availability fallback (for recent snapshots only), and anonymous /save/ endpoint retry.
    Returns (success, archived_url_or_error).
    """
    if WAYBACK_ACCESS_KEY and WAYBACK_SECRET_KEY:
        logger.info(f"Saving URL to Web Archive via SPN2 API: {url}")
        post_data = urllib.parse.urlencode({
            "url": url,
            "capture_all": "1",
            "capture_outlinks": "0",
            "capture_screenshot": "0",
        }).encode("utf-8")
        auth_header = f"LOW {WAYBACK_ACCESS_KEY}:{WAYBACK_SECRET_KEY}"
        req = urllib.request.Request(
            "https://web.archive.org/save/",
            data=post_data,
            headers={
                "User-Agent": STANDARD_USER_AGENT,
                "Authorization": auth_header,
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            method="POST",
        )
        try:
            with _urlopen(req, timeout=30) as resp:
                data = json.loads(_read_api(resp).decode("utf-8"))
                job_id = data.get("job_id")
                if not job_id:
                    if "url" in data:
                        return True, data["url"]
                    avail = _check_wayback_availability(url, auth_header)
                    if avail:
                        return True, avail
                    return False, f"SPN2 error: {data}"

            # Poll status for job_id
            status_url = f"https://web.archive.org/save/status/{job_id}"
            start_time = time.time()
            while time.time() - start_time < 120:
                time.sleep(3)
                status_req = urllib.request.Request(
                    status_url,
                    headers={
                        "User-Agent": STANDARD_USER_AGENT,
                        "Authorization": auth_header,
                        "Accept": "application/json",
                    },
                )
                try:
                    with _urlopen(status_req, timeout=15) as s_resp:
                        s_data = json.loads(_read_api(s_resp).decode("utf-8"))
                        status = s_data.get("status")
                        if status == "success":
                            timestamp = s_data.get("timestamp")
                            orig_url = s_data.get("original_url", url)
                            if timestamp:
                                snapshot_url = f"https://web.archive.org/web/{timestamp}/{orig_url}"
                                logger.info(f"SPN2 save succeeded: {snapshot_url}")
                                return True, snapshot_url
                            return True, f"https://web.archive.org/web/*/{url}"
                        elif status == "error":
                            err = s_data.get("message") or s_data.get("status_ext") or "Unknown SPN2 error"
                            logger.warning(f"SPN2 job {job_id} failed: {err}")
                            avail = _check_wayback_availability(url, auth_header)
                            if avail:
                                return True, avail
                            return False, f"SPN2 error: {err}"
                except Exception as e:
                    logger.warning(f"SPN2 status check error: {e}")

            avail = _check_wayback_availability(url, auth_header)
            if avail:
                return True, avail
            return False, "SPN2 timed out waiting for snapshot"
        except urllib.error.HTTPError as e:
            error_body = ""
            try:
                error_body = e.read(65536).decode("utf-8", errors="replace")
            except Exception:
                pass
            logger.warning(f"SPN2 HTTP error {e.code}: {e.reason}. Detail: {error_body}")

            # If 503/429 (e.g. rate limit, already captured), check if recent snapshot exists
            avail = _check_wayback_availability(url, auth_header)
            if avail:
                logger.info(f"Found recent Wayback snapshot after SPN2 {e.code}: {avail}")
                return True, avail

            # Try standard save_url before giving up
            logger.info(f"SPN2 returned {e.code}. Attempting standard /save/ endpoint for {url}...")
        except Exception as e:
            logger.error(f"SPN2 request failed: {e}")

    # Fallback to anonymous save endpoint
    save_url = f"https://web.archive.org/save/{url}"
    logger.info(f"Saving URL to Web Archive: {save_url}")

    try:
        req = urllib.request.Request(
            save_url,
            headers={
                'User-Agent': STANDARD_USER_AGENT
            }
        )

        try:
            with _urlopen(req, timeout=60) as response:
                logger.info(f"Web Archive save succeeded with User-Agent: {STANDARD_USER_AGENT}")
                redirected_url = response.geturl()

                # The /save/ endpoint returns a redirect to the snapshot URL
                if "/web/" in redirected_url or "archive.org" in redirected_url:
                    if "/web/" in redirected_url:
                        m = re.search(r"/web/(\d{14})", redirected_url)
                        if m:
                            ts_str = m.group(1)
                            try:
                                snapshot_dt = datetime.strptime(ts_str, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
                                now_dt = datetime.now(timezone.utc)
                                age_seconds = (now_dt - snapshot_dt).total_seconds()
                                if -300 <= age_seconds <= 3600:
                                    return True, redirected_url
                                else:
                                    logger.warning(f"Anonymous save redirected to old snapshot: {redirected_url}")
                            except Exception:
                                pass
                        else:
                            return True, redirected_url

                avail = _check_wayback_availability(url)
                if avail:
                    return True, avail

                return False, "No fresh snapshot generated by Web Archive"
        except urllib.error.HTTPError as e:
            logger.warning(f"Web Archive HTTP error {e.code}: {e.reason}.")
            avail = _check_wayback_availability(url)
            if avail:
                return True, avail
            return False, f"HTTP {e.code}: {e.reason}"
        except urllib.error.URLError as e:
            logger.warning(f"Web Archive save URLError: {e}")
            avail = _check_wayback_availability(url)
            if avail:
                return True, avail
            return False, str(e)
    except Exception as e:
        logger.error(f"Web Archive save failed: {e}")
        return False, str(e)


def _save_to_archive_today(url: str) -> tuple[bool, str]:
    """
    Save a URL to archive.today (or its active mirror).
    Tries configured/default mirrors sequentially until one succeeds.
    Returns (success, archived_url_or_error).
    """
    errors = []
    mirrors_to_try = ARCHIVE_TODAY_MIRRORS if ARCHIVE_TODAY_MIRRORS else ARCHIVE_TODAY_DEFAULT_MIRRORS
    for mirror in mirrors_to_try:
        mirror_clean = mirror.rstrip("/")
        logger.info(f"Attempting to archive {url} via Archive.today mirror: {mirror_clean}")
        try:
            # 1. Fetch homepage to verify mirror availability and extract submitid
            submitid = None
            try:
                get_req = urllib.request.Request(
                    f"{mirror_clean}/",
                    headers={
                        "User-Agent": STANDARD_USER_AGENT,
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    }
                )
                with _urlopen(get_req, timeout=10) as resp:
                    html = _read_api(resp).decode("utf-8", errors="replace")
                    match = re.search(r'name=["\']submitid["\']\s+value=["\']([^"\']+)["\']', html) or \
                            re.search(r'value=["\']([^"\']+)["\']\s+name=["\']submitid["\']', html)
                    if match:
                        submitid = match.group(1)
            except urllib.error.HTTPError as e:
                err_msg = f"{mirror_clean} (GET): HTTP {e.code} {e.reason}"
                logger.warning(f"Archive.today mirror unavailable: {err_msg}")
                errors.append(err_msg)
                continue
            except Exception as e:
                err_msg = f"{mirror_clean} (GET): {str(e)}"
                logger.warning(f"Archive.today mirror check failed: {err_msg}")
                errors.append(err_msg)
                continue

            # 2. Submit URL via POST
            submit_url = f"{mirror_clean}/submit/"
            form_fields = {"url": url, "anyway": "1"}
            if submitid:
                form_fields["submitid"] = submitid

            data = urllib.parse.urlencode(form_fields).encode("utf-8")
            post_req = urllib.request.Request(
                submit_url,
                data=data,
                headers={
                    "User-Agent": STANDARD_USER_AGENT,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Referer": f"{mirror_clean}/",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                },
                method="POST",
            )

            with _urlopen(post_req, timeout=45) as resp:
                final_url = resp.geturl()

                # Check if final redirected URL is a valid snapshot or wip page
                if mirror_clean in final_url and final_url.rstrip("/") != submit_url.rstrip("/") and final_url.rstrip("/") != mirror_clean:
                    logger.info(f"Archive.today successfully saved {url} -> {final_url} via {mirror_clean}")
                    return True, final_url

                # Check response body for location or refresh or wip links
                body = _read_api(resp).decode("utf-8", errors="replace")

                # Look for meta refresh
                meta_match = re.search(r'<meta[^>]+http-equiv=["\']refresh["\'][^>]+content=["\'][^"\']*url=([^"\'>\s]+)', body, re.IGNORECASE)
                if meta_match:
                    target = meta_match.group(1).strip()
                    target_url = urllib.parse.urljoin(mirror_clean + "/", target)
                    return True, target_url

                # Look for JS redirection
                js_match = re.search(r'(?:location\.replace\s*\(\s*|location(?:\.href)?\s*=\s*)["\']([^"\']+)["\']', body, re.IGNORECASE)
                if js_match:
                    target = js_match.group(1).strip()
                    target_url = urllib.parse.urljoin(mirror_clean + "/", target)
                    return True, target_url

                # Look for wip link
                wip_match = re.search(r'href=["\']((?:https?://[^"\'>\s]+|/)?wip/[a-zA-Z0-9]+)["\']', body, re.IGNORECASE)
                if wip_match:
                    target = wip_match.group(1).strip()
                    target_url = urllib.parse.urljoin(mirror_clean + "/", target)
                    return True, target_url

                # Look for direct snapshot link
                link_match = re.search(r'href=["\']((?:https?://[^"\'>\s]+|/)[a-zA-Z0-9]{5,10})["\']', body, re.IGNORECASE)
                if link_match:
                    target = link_match.group(1).strip()
                    target_url = urllib.parse.urljoin(mirror_clean + "/", target)
                    return True, target_url

                # Fallback snapshot lookup link on this mirror
                fallback_url = f"{mirror_clean}/{url}"
                return True, fallback_url

        except urllib.error.HTTPError as e:
            # If server returned 301/302/303/307/308 redirect, check Location header
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                loc = e.headers.get("Location")
                target_url = urllib.parse.urljoin(mirror_clean + "/", loc)
                return True, target_url
            err_msg = f"{mirror_clean}: HTTP {e.code} {e.reason}"
            logger.warning(f"Archive.today mirror error: {err_msg}")
            errors.append(err_msg)
        except Exception as e:
            err_msg = f"{mirror_clean}: {str(e)}"
            logger.warning(f"Archive.today mirror request failed: {err_msg}")
            errors.append(err_msg)

    return False, "; ".join(errors) if errors else "No accessible mirrors"


def _save_to_ghostarchive(url: str) -> tuple[bool, str]:
    """
    Save a URL to Ghostarchive (ghostarchive.org).
    Returns (success, archived_url_or_error).
    """
    submit_url = "https://ghostarchive.org/archive"
    logger.info(f"Saving URL to Ghostarchive: {url}")
    data = urllib.parse.urlencode({"url": url}).encode("utf-8")
    req = urllib.request.Request(
        submit_url,
        data=data,
        headers={
            "User-Agent": STANDARD_USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": "https://ghostarchive.org/",
        },
        method="POST",
    )
    try:
        with _urlopen(req, timeout=45) as resp:
            final_url = resp.geturl()
            if "ghostarchive.org" in final_url and final_url.rstrip("/") != submit_url.rstrip("/"):
                logger.info(f"Ghostarchive save succeeded: {final_url}")
                return True, final_url

            body = _read_api(resp).decode("utf-8", errors="replace")

            # Look for meta refresh
            meta_match = re.search(r'<meta[^>]+http-equiv=["\']refresh["\'][^>]+content=["\'][^"\']*url=([^"\'>\s]+)', body, re.IGNORECASE)
            if meta_match:
                target = meta_match.group(1).strip()
                return True, urllib.parse.urljoin("https://ghostarchive.org/", target)

            # Look for JS redirect
            js_match = re.search(r'(?:location\.replace\s*\(\s*|location(?:\.href)?\s*=\s*)["\']([^"\']+)["\']', body, re.IGNORECASE)
            if js_match:
                target = js_match.group(1).strip()
                return True, urllib.parse.urljoin("https://ghostarchive.org/", target)

            # Look for archive link in HTML (e.g. /archive/xyz123 or /varchive/xyz123)
            link_match = re.search(r'href=["\']((?:https?://ghostarchive\.org)?/(?:v?archive)/[a-zA-Z0-9_-]{4,30})["\']', body, re.IGNORECASE)
            if link_match:
                target = link_match.group(1).strip()
                target_url = urllib.parse.urljoin("https://ghostarchive.org/", target)
                return True, target_url

            logger.warning(f"Ghostarchive response received but no snapshot URL found for {url}")
            return False, "No snapshot URL in Ghostarchive response"
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
            loc = e.headers.get("Location")
            if "/archive/" in loc or "/varchive/" in loc:
                target_url = urllib.parse.urljoin("https://ghostarchive.org/", loc)
                return True, target_url
        logger.warning(f"Ghostarchive HTTP error {e.code}: {e.reason}")
        return False, f"HTTP {e.code}: {e.reason}"
    except urllib.error.URLError as e:
        logger.warning(f"Ghostarchive URLError: {e}")
        return False, str(e)
    except Exception as e:
        logger.error(f"Ghostarchive save failed: {e}")
        return False, str(e)


def _do_keep(bot, accid, chat_id, msg_id, from_id, url: str):
    """
    Background worker:
    1. First, save URL to KaraKeep (if configured and requester is admin).
    2. Try saving to Web Archive (Wayback Machine).
    3. If Web Archive fails or is unavailable, fall back to Archive.today and Ghostarchive.
    """
    import concurrent.futures

    # 1. If requester is admin and KaraKeep is enabled, save to KaraKeep first and send confirmation to their private chat
    is_admin = _is_dc_admin(bot, accid, from_id)
    if is_admin and _karakeep_enabled():
        kk_success, kk_result = _save_to_karakeep(url)
        try:
            private_chat_id = bot.rpc.create_chat_by_contact_id(accid, from_id)
            if kk_success:
                bookmark_url = f"{KARAKEEP_URL}/dashboard/preview/{kk_result}" if kk_result else ""
                private_reply = f"🔖 Saved to KaraKeep!\n🔗 {url}"
                if bookmark_url:
                    private_reply += f"\n📎 {bookmark_url}"
                _send(bot, accid, private_chat_id, private_reply)
            else:
                _send(bot, accid, private_chat_id, f"❌ Failed to save to KaraKeep.\nReason: {kk_result}")
        except Exception as e:
            logger.error(f"Failed to send KaraKeep notification to private chat for admin {from_id}: {e}")

    # 2. Try saving to Web Archive first (submissions to archive.org / archive.today are budgeted per hour)
    if not is_admin and not _hourly_budget_ok("keep:*", KEEP_HOURLY_LIMIT):
        _react(bot, accid, msg_id, "⏱")
        _send(bot, accid, chat_id, "⏱ Too many archive requests right now. Please try again later.")
        return
    wa_success, wa_result = _save_to_web_archive(url)
    if wa_success:
        _react(bot, accid, msg_id, "☑️")
        reply = f"🏛️ Saved to Web Archive!\n🔗 {url}"
        if wa_result:
            reply += f"\n📎 {wa_result}"
        _send(bot, accid, chat_id, reply)
        return

    # 3. Fallback: Web Archive failed or is down, try Archive.today and Ghostarchive concurrently
    logger.warning(f"Web Archive save failed ({wa_result}). Falling back to Archive.today and Ghostarchive for URL: {url}")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        future_at = executor.submit(_save_to_archive_today, url)
        future_ga = executor.submit(_save_to_ghostarchive, url)

        done, not_done = concurrent.futures.wait([future_at, future_ga], timeout=15)

        at_success = False
        at_result = ""
        ga_success = False
        ga_result = ""

        if future_at in done and future_ga in done:
            at_success, at_result = future_at.result()
            ga_success, ga_result = future_ga.result()

            if at_success and ga_success:
                _react(bot, accid, msg_id, "☑️")
                reply = (
                    f"🏛️ Saved to Web Archives!\n"
                    f"🔗 {url}\n\n"
                    f"• Archive.today: {at_result}\n"
                    f"• Ghostarchive: {ga_result}"
                )
                _send(bot, accid, chat_id, reply)
                return
            elif at_success:
                _react(bot, accid, msg_id, "☑️")
                _send(bot, accid, chat_id, f"🏛️ Saved to Archive.today!\n🔗 {url}\n📎 {at_result}")
                return
            elif ga_success:
                _react(bot, accid, msg_id, "☑️")
                _send(bot, accid, chat_id, f"🏛️ Saved to Ghostarchive!\n🔗 {url}\n📎 {ga_result}")
                return
            else:
                _react(bot, accid, msg_id, "❌")
                _send(bot, accid, chat_id,
                      f"❌ Failed to archive URL.\n"
                      f"• Web Archive: {wa_result}\n"
                      f"• Archive.today: {at_result}\n"
                      f"• Ghostarchive: {ga_result}")
                return

        # If one completed in 15s and succeeded, send it right away
        sent = False
        if future_at in done:
            at_success, at_result = future_at.result()
            if at_success:
                _react(bot, accid, msg_id, "☑️")
                _send(bot, accid, chat_id, f"🏛️ Saved to Archive.today!\n🔗 {url}\n📎 {at_result}")
                sent = True

        if future_ga in done:
            ga_success, ga_result = future_ga.result()
            if ga_success:
                _react(bot, accid, msg_id, "☑️")
                _send(bot, accid, chat_id, f"🏛️ Saved to Ghostarchive!\n🔗 {url}\n📎 {ga_result}")
                sent = True

        # Wait for remaining tasks to complete
        if future_at in not_done:
            try:
                at_success, at_result = future_at.result()
                if at_success and not sent:
                    _react(bot, accid, msg_id, "☑️")
                    _send(bot, accid, chat_id, f"🏛️ Saved to Archive.today!\n🔗 {url}\n📎 {at_result}")
                    sent = True
            except Exception as e:
                at_result = str(e)

        if future_ga in not_done:
            try:
                ga_success, ga_result = future_ga.result()
                if ga_success and not sent:
                    _react(bot, accid, msg_id, "☑️")
                    _send(bot, accid, chat_id, f"🏛️ Saved to Ghostarchive!\n🔗 {url}\n📎 {ga_result}")
                    sent = True
            except Exception as e:
                ga_result = str(e)

        if not sent and not at_success and not ga_success:
            _react(bot, accid, msg_id, "❌")
            _send(bot, accid, chat_id,
                  f"❌ Failed to archive URL.\n"
                  f"• Web Archive: {wa_result}\n"
                  f"• Archive.today: {at_result or 'Timed out'}\n"
                  f"• Ghostarchive: {ga_result or 'Timed out'}")


def _handle_keep_command(bot, accid, event):
    """Processes /keep command — saves URL to KaraKeep (admin with config) or Web Archive."""
    msg = event.msg

    if _is_duplicate_msg(msg.id, "keep"):
        return

    # Extract target URL (same logic as _handle_preview_command)
    url = ""
    payload = event.payload.strip() if event.payload else ""

    if payload:
        url_match = re.search(r'(https?://[^\s<>"]+)', payload)
        if url_match:
            url = _clean_url_params(_strip_url_trailing_junk(url_match.group(1)))
    else:
        quote = getattr(msg, "quote", None) or (msg.get("quote") if isinstance(msg, dict) else None)
        if quote:
            quoted_text = ""
            if isinstance(quote, dict):
                quoted_text = quote.get("text", "")
            else:
                quoted_text = getattr(quote, "text", "")
            if quoted_text:
                url_match = re.search(r'(https?://[^\s<>"]+)', quoted_text)
                if url_match:
                    url = _clean_url_params(_strip_url_trailing_junk(url_match.group(1)))

    if not url:
        is_admin = _is_dc_admin(bot, accid, msg.from_id)
        target_service = "KaraKeep" if (is_admin and _karakeep_enabled()) else "Web Archive"
        _send(bot, accid, msg.chat_id,
              f"Usage:\n"
              f"• `/keep <url>` — Save URL to {target_service}\n"
              f"• Reply `/keep` to any message containing a link.")
        return

    if _is_internal_or_invalid_url(url, resolve=False):
        _react(bot, accid, msg.id, "❌")
        _send(bot, accid, msg.chat_id, "❌ Failed to process URL.\nReason: Local, internal, or invalid host/IP address.")
        return

    if _is_rate_limited(bot, accid, msg.from_id):
        _react(bot, accid, msg.id, "⏱")
        return

    _react(bot, accid, msg.id, "🏛️" if not (_is_dc_admin(bot, accid, msg.from_id) and _karakeep_enabled()) else "🔖")
    _start_job_or_react(bot, accid, msg.id, _do_keep,
                        (bot, accid, msg.chat_id, msg.id, msg.from_id, url),
                        user_id=msg.from_id, chat_id=msg.chat_id, heavy=True)


def _handle_jina_command(bot, accid, event):
    """Processes /jina command — checks Jina AI API key remaining tokens."""
    msg = event.msg
    
    if not _is_dc_admin(bot, accid, msg.from_id):
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can use /jina.")
        return

    # Extract target API key from payload
    api_key = event.payload.strip() if event.payload else ""
    if not api_key:
        api_key = JINA_API_KEY

    if not api_key:
        _send(bot, accid, msg.chat_id,
              "❌ `JINA_API_KEY` is not configured in the bot's environment.\n"
              "Please check a specific key by passing it as an argument:\n"
              "• `/jina <your_api_key>`")
        return

    _react(bot, accid, msg.id, "⏳")

    def _do_jina_check():
        try:
            import json
            import urllib.request
            
            check_url = f"https://dash.jina.ai/api/v1/api_key/fe_user?api_key={api_key}"
            req = urllib.request.Request(
                check_url,
                headers={"User-Agent": STANDARD_USER_AGENT}
            )
            with _urlopen(req, timeout=10) as response:
                data = json.loads(_read_api(response).decode("utf-8"))
            
            wallet = data.get("wallet", {})
            total_balance = wallet.get("total_balance", 0)
            trial_balance = wallet.get("trial_balance", 0)
            regular_balance = wallet.get("regular_balance", 0)
            
            total_str = f"{total_balance:,}"
            trial_str = f"{trial_balance:,}"
            reg_str = f"{regular_balance:,}"
            
            trial_start = wallet.get("trial_start", "")
            trial_end = wallet.get("trial_end", "")
            
            if trial_start:
                trial_start = trial_start.split("T")[0]
            if trial_end:
                trial_end = trial_end.split("T")[0]
                
            reply = (
                f"🤖 **Jina AI API Key Stats:**\n\n"
                f"• **Total Balance:** {total_str} tokens\n"
                f"• **Trial Balance:** {trial_str} tokens\n"
                f"• **Regular Balance:** {reg_str} tokens\n"
            )
            if trial_start or trial_end:
                reply += f"• **Trial Period:** {trial_start} to {trial_end}\n"
                
            _react(bot, accid, msg.id, "☑️")
            _send(bot, accid, msg.chat_id, reply)
            
        except Exception as e:
            logger.error(f"Failed to check Jina API key balance: {e}")
            _react(bot, accid, msg.id, "❌")
            _send(bot, accid, msg.chat_id, f"❌ Failed to check Jina API key balance.\nReason: {e}")

    threading.Thread(target=_do_jina_check, daemon=True).start()


def _do_tldr(bot, accid, chat_id, req_msg_id, from_id, url: str):
    """Processes TL;DR summarization for a URL in background thread."""
    if not _ai_available():
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id,
              "❌ Neither `GEMINI_API_KEY` nor `OPENROUTER_API_KEY` is configured.\n"
              "Please add a Google Gemini or OpenRouter API key to `.env` to enable summarization.")
        return

    if _is_internal_or_invalid_url(url):
        logger.info(f"Local or invalid URL check hit for tldr: {url} in chat {chat_id}")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, f"❌ Failed to process URL.\nReason: Local, internal, or invalid host/IP address.")
        return

    if database.is_excluded(url):
        _react(bot, accid, req_msg_id, "⚠️")
        _send(bot, accid, chat_id, "❌ Summarization skipped: URL domain is excluded by configuration.")
        return

    _react(bot, accid, req_msg_id, "⏳")

    try:
        urlhash = database.get_or_create_url_hash(url)
        cached_og = database.get_cached_og(urlhash)
        
        title = None
        jina_markdown = None
        
        if cached_og:
            title = cached_og.get("title")
            jina_markdown = cached_og.get("jina_markdown")
            
        if not jina_markdown:
            og_title, _, _, _, fetched_md = _get_og_preview_data(url)
            title = title or og_title
            jina_markdown = fetched_md

        if not jina_markdown or not jina_markdown.strip():
            try:
                html_str, _ = _download_page_html(url)
                if html_str:
                    doc = Document(html_str)
                    title = title or doc.title()
                    soup = BeautifulSoup(doc.summary(), BS_PARSER)
                    jina_markdown = soup.get_text(separator="\n", strip=True)
            except Exception as fallback_err:
                logger.warning(f"Local text extraction fallback failed for {url}: {fallback_err}")
            
        if not jina_markdown or not jina_markdown.strip():
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, "❌ Failed to extract readable text content from the URL for summarization.")
            return
            
        lang = database.get_chat_lang(chat_id)
        url_key = None if _x_api_unavailable() else database.get_or_create_url_hash(url)
        summary = _summarize_text_with_gemini(jina_markdown, title=title, target_lang=lang, short_paragraph=False, url_key=url_key)
        
        if not summary:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, "❌ Failed to generate summary via Gemini API.")
            return
            
        clean_title = _caption_text(title or "Article")
        lang_suffix = f" ({lang})" if lang != "AUTO" else ""
        reply = f"⚡ **TL;DR**{lang_suffix}{_ai_model_tag(summary)}:\n\n{summary}\n\n🔗 [{clean_title}]({url})"
        
        _send(bot, accid, chat_id, reply, requester=from_id, url=url, req_msg_id=req_msg_id)
        _react(bot, accid, req_msg_id, "☑️")
        database.add_preview_log(chat_id, from_id, url, title or "TL;DR", len(summary), 0)
    except AIBudgetExceeded as e:
        _refuse_ai(bot, accid, chat_id, req_msg_id, e)
    except Exception as e:
        logger.error(f"Error in /tldr command for {url}: {e}")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, f"❌ Error generating summary: {e}")


def _do_tldr_text(bot, accid, chat_id, req_msg_id, from_id, text: str):
    """Processes TL;DR summarization for plain or quoted message text in background thread."""
    if not _ai_available():
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id,
              "❌ Neither `GEMINI_API_KEY` nor `OPENROUTER_API_KEY` is configured.\n"
              "Please add a Google Gemini or OpenRouter API key to `.env` to enable summarization.")
        return

    _react(bot, accid, req_msg_id, "⏳")

    try:
        lang = database.get_chat_lang(chat_id)
        text_hash = f"msg_{hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}"
        summary = _summarize_text_with_gemini(text, title=None, target_lang=lang, short_paragraph=False, url_key=text_hash)

        if not summary:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, "❌ Failed to generate summary via Gemini API.")
            return

        lang_suffix = f" ({lang})" if lang != "AUTO" else ""
        reply = f"⚡ **TL;DR**{lang_suffix}{_ai_model_tag(summary)}:\n\n{summary}"

        _send(bot, accid, chat_id, reply, requester=from_id, req_msg_id=req_msg_id)
        _react(bot, accid, req_msg_id, "☑️")
        database.add_preview_log(chat_id, from_id, "text_message", "Quoted Message", len(summary), 0)
    except AIBudgetExceeded as e:
        _refuse_ai(bot, accid, chat_id, req_msg_id, e)
    except Exception as e:
        logger.error(f"Error in text /tldr summarization: {e}")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, f"❌ Error generating summary: {e}")


def _do_tldr_audio(
    bot,
    accid,
    chat_id,
    req_msg_id,
    from_id,
    audio_bytes: bytes,
    audio_mime: str = "audio/ogg",
    user_prompt: str | None = None,
):
    """Processes TL;DR summarization for audio/voice message in background thread."""
    if not _ai_available():
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id,
              "❌ Neither `GEMINI_API_KEY` nor `OPENROUTER_API_KEY` is configured.\n"
              "Please add a Google Gemini or OpenRouter API key to `.env` to enable summarization.")
        return

    if len(audio_bytes) > MAX_MEDIA_BYTES:
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, "❌ Audio file is too large to summarize (maximum 20 MB).")
        return

    _react(bot, accid, req_msg_id, "⏳")

    try:
        lang = database.get_chat_lang(chat_id)
        audio_hash = f"audio_{hashlib.sha256(audio_bytes).hexdigest()[:16]}"
        prompt_hash = f"_{hashlib.sha256(user_prompt.encode('utf-8')).hexdigest()[:8]}" if user_prompt else ""
        cache_key = f"{audio_hash}{prompt_hash}"

        summary = _summarize_audio_with_gemini(
            audio_bytes,
            audio_mime=audio_mime,
            target_lang=lang,
            user_prompt=user_prompt,
            cache_key=cache_key
        )

        if not summary:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, "❌ Failed to generate audio summary via Gemini API.")
            return

        lang_suffix = f" ({lang})" if lang != "AUTO" else ""
        reply = f"⚡ **TL;DR (Audio)**{lang_suffix}{_ai_model_tag(summary)}:\n\n{summary}"

        _send(bot, accid, chat_id, reply, requester=from_id, req_msg_id=req_msg_id)
        _react(bot, accid, req_msg_id, "☑️")
        database.add_preview_log(chat_id, from_id, "voice_message", "Voice/Audio Summary", len(summary), 0)
    except AIBudgetExceeded as e:
        _refuse_ai(bot, accid, chat_id, req_msg_id, e)
    except Exception as e:
        logger.error(f"Error in audio /tldr summarization: {e}")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, f"❌ Error generating summary: {e}")


def _handle_tldr_command(bot, accid, event):
    """Processes /tldr command to generate AI summary of an article, message, or voice/audio message."""
    msg = event.msg
    if _is_duplicate_msg(msg.id, "tldr"):
        return
    if _is_rate_limited(bot, accid, msg.from_id):
        _react(bot, accid, msg.id, "⏱")
        return

    payload = (event.payload or "").strip()
    if not payload and getattr(msg, "text", None):
        parts = msg.text.strip().split(maxsplit=1)
        if len(parts) > 1:
            payload = parts[1].strip()

    url = _extract_url_from_msg_or_payload(payload, msg)
    
    if url:
        _start_job_or_react(bot, accid, msg.id, _do_tldr,
                            (bot, accid, msg.chat_id, msg.id, msg.from_id, url),
                            user_id=msg.from_id, chat_id=msg.chat_id)
        return

    # Attachments are downloaded and read by a job: waiting for one must not hold the event thread
    _start_job_or_react(bot, accid, msg.id, _do_tldr_attachment_or_text, (bot, accid, msg, payload),
                        user_id=msg.from_id, chat_id=msg.chat_id, pool="heavy")

def _do_tldr_attachment_or_text(bot, accid, msg, payload: str):
    """/tldr without a link: a voice message or audio first, else the quoted or given text."""
    try:
        audio_bytes, audio_mime = _extract_audio_from_msg_or_quote(bot, accid, msg)
        if audio_bytes:
            _do_tldr_audio(bot, accid, msg.chat_id, msg.id, msg.from_id, audio_bytes, audio_mime or "audio/ogg", payload or None)
            return
    except MediaTooLargeError:
        _react(bot, accid, msg.id, "❌")
        _send(bot, accid, msg.chat_id, "❌ Audio file is too large to summarize (maximum 20 MB).")
        return

    # No URL and no audio: check for quoted text or text payload to summarize directly
    quote = getattr(msg, "quote", None) or (msg.get("quote") if isinstance(msg, dict) else None)
    text_to_summarize = ""
    if quote:
        if isinstance(quote, dict):
            text_to_summarize = quote.get("text", "")
        else:
            text_to_summarize = getattr(quote, "text", "")

    if not text_to_summarize and payload:
        text_to_summarize = payload

    if text_to_summarize and text_to_summarize.strip():
        clean_text = text_to_summarize.strip()
        if len(clean_text) < 50:
            _react(bot, accid, msg.id, "❌")
            _send(bot, accid, msg.chat_id, "❌ Message is too short to summarize (minimum 50 characters).")
            return

        _do_tldr_text(bot, accid, msg.chat_id, msg.id, msg.from_id, clean_text)
        return

    _send(bot, accid, msg.chat_id,
          "Usage:\n"
          "• `/tldr <url>` — Generate article summary (TL;DR)\n"
          "• Reply `/tldr` to any message, link, or voice/audio message to summarize it ⚡")

def _do_ai_query(
    bot,
    accid,
    chat_id,
    req_msg_id,
    from_id,
    prompt: str,
    context: str | None = None,
    url: str | None = None,
    title: str | None = None,
    image_bytes: bytes | None = None,
    image_mime: str = "image/jpeg",
    media_bytes: bytes | None = None,
    media_mime: str | None = None,
    media_type: str | None = None,
    audio_bytes: bytes | None = None,
    audio_mime: str = "audio/ogg",
):
    """Processes AI query in background thread."""
    if not _ai_available():
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id,
              "❌ Neither `GEMINI_API_KEY` nor `OPENROUTER_API_KEY` is configured.\n"
              "Please add a Google Gemini or OpenRouter API key to `.env` to enable AI queries.")
        return

    target_media_bytes = media_bytes if media_bytes is not None else (audio_bytes if audio_bytes is not None else image_bytes)
    target_media_mime = media_mime or (audio_mime if audio_bytes is not None else image_mime) or "image/jpeg"
    target_media_type = media_type or ("audio" if audio_bytes is not None else ("image" if image_bytes is not None else None))

    if target_media_bytes and (len(target_media_bytes) > MAX_MEDIA_BYTES or (
            target_media_type in ("document", "video") and len(target_media_bytes) > MAX_DOC_VIDEO_BYTES)):
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, MEDIA_TOO_LARGE_TEXT)
        return

    _react(bot, accid, req_msg_id, "⏳")

    try:
        lang = database.get_chat_lang(chat_id)
        media_hash = hashlib.sha256(target_media_bytes).hexdigest()[:16] if target_media_bytes else ""
        raw_key = f"{prompt}:{context or ''}:{url or ''}:{media_hash}:{target_media_type or ''}"
        query_key = hashlib.sha256(raw_key.encode('utf-8')).hexdigest()[:16]

        answer = _ask_gemini_ai(
            prompt,
            context=context,
            target_lang=lang,
            query_key=query_key,
            image_bytes=target_media_bytes if target_media_type == "image" else None,
            image_mime=target_media_mime,
            media_bytes=target_media_bytes,
            media_mime=target_media_mime,
            media_type=target_media_type,
        )

        if not answer:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, "❌ Failed to generate AI response via Gemini API.")
            return

        lang_suffix = f" ({lang})" if lang != "AUTO" else ""
        if url:
            clean_title = _caption_text(title or "Link")
            reply = _fit_dc_text(f"🤖 **AI**{lang_suffix}{_ai_model_tag(answer)}:\n\n", str(answer), f"\n\n🔗 [{clean_title}]({url})")
        else:
            reply = _fit_dc_text(f"🤖 **AI**{lang_suffix}{_ai_model_tag(answer)}:\n\n", str(answer))

        _send(bot, accid, chat_id, reply)
        _react(bot, accid, req_msg_id, "☑️")

        if url:
            log_url = url
            log_title = title or "AI URL Query"
        elif target_media_type == "image":
            log_url = "ai_image"
            log_title = title or "AI Vision Query"
        elif target_media_type == "audio":
            log_url = "ai_audio"
            log_title = title or "AI Audio Query"
        elif target_media_type == "document":
            log_url = "ai_pdf"
            log_title = title or "AI PDF Query"
        elif target_media_type == "video":
            log_url = "ai_video"
            log_title = title or "AI Video Query"
        else:
            log_url = "ai_query"
            log_title = title or "AI Query"

        database.add_preview_log(
            chat_id,
            from_id,
            log_url,
            log_title,
            len(answer),
            len(target_media_bytes) if target_media_bytes else 0
        )
    except AIBudgetExceeded as e:
        _refuse_ai(bot, accid, chat_id, req_msg_id, e)
    except Exception as e:
        logger.error(f"Error in /ai query: {e}")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, "❌ Error generating AI answer. Please try again later.")


def _handle_ai_command(bot, accid, event):
    """Processes /ai command to answer a question, analyze topic, inspect an image, or transcribe audio."""
    msg = event.msg
    if _is_duplicate_msg(msg.id, "ai"):
        return
    if _is_rate_limited(bot, accid, msg.from_id):
        _react(bot, accid, msg.id, "⏱")
        return

    payload = (event.payload or "").strip()
    if not payload and getattr(msg, "text", None):
        parts = msg.text.strip().split(maxsplit=1)
        if len(parts) > 1:
            payload = parts[1].strip()

    # Check for quoted text
    quote = getattr(msg, "quote", None) or (msg.get("quote") if isinstance(msg, dict) else None)
    quote_text = ""
    if quote:
        if isinstance(quote, dict):
            quote_text = quote.get("text", "")
        else:
            quote_text = getattr(quote, "text", "")
        quote_text = (quote_text or "").strip()

    url = _extract_url_from_msg_or_payload(payload, msg)

    if url:
        if _is_internal_or_invalid_url(url, resolve=False):
            logger.info(f"Local or invalid URL check hit for /ai: {url} in chat {msg.chat_id}")
            _react(bot, accid, msg.id, "❌")
            _send(bot, accid, msg.chat_id, "❌ Failed to process URL.\nReason: Local, internal, or invalid host/IP address.")
            return

        if database.is_excluded(url):
            _react(bot, accid, msg.id, "⚠️")
            _send(bot, accid, msg.chat_id, "❌ AI request skipped: URL domain is excluded by configuration.")
            return

        clean_payload_no_url = payload.replace(url, "").strip()
        if not clean_payload_no_url and not quote_text:
            prompt = "Provide a concise overview and key insights of this webpage/article in 2-3 paragraphs."
        elif clean_payload_no_url:
            prompt = clean_payload_no_url
        else:
            prompt = quote_text or "Provide a concise overview and key insights of this webpage/article in 2-3 paragraphs."

        def _do_ai_with_url():
            try:
                media_bytes, media_mime, media_type = _extract_media_from_msg_or_quote(bot, accid, msg)
                urlhash = database.get_or_create_url_hash(url)
                cached_og = database.get_cached_og(urlhash)
                title = cached_og.get("title") if cached_og else None
                jina_markdown = cached_og.get("jina_markdown") if cached_og else None

                if not jina_markdown:
                    og_title, _, _, _, fetched_md = _get_og_preview_data(url)
                    title = title or og_title
                    jina_markdown = fetched_md

                if not jina_markdown or not jina_markdown.strip():
                    try:
                        html_str, _ = _download_page_html(url)
                        if html_str:
                            doc = Document(html_str)
                            title = title or doc.title()
                            soup = BeautifulSoup(doc.summary(), BS_PARSER)
                            jina_markdown = soup.get_text(separator="\n", strip=True)
                    except Exception as fallback_err:
                        logger.warning(f"Local text extraction fallback failed for {url}: {fallback_err}")

                ctx = (jina_markdown or "").strip()
                if quote_text:
                    ctx = f"{quote_text}\n\n{ctx}" if ctx else quote_text

                _do_ai_query(
                    bot, accid, msg.chat_id, msg.id, msg.from_id,
                    prompt=prompt, context=ctx, url=url, title=title,
                    media_bytes=media_bytes, media_mime=media_mime, media_type=media_type,
                    image_bytes=media_bytes if media_type == "image" else None,
                    image_mime=media_mime if media_type == "image" else "image/jpeg",
                )
            except MediaTooLargeError:
                _react(bot, accid, msg.id, "❌")
                _send(bot, accid, msg.chat_id, MEDIA_TOO_LARGE_TEXT)
            except Exception as err:
                logger.error(f"Error in URL handling for /ai: {err}")
                _do_ai_query(
                    bot, accid, msg.chat_id, msg.id, msg.from_id,
                    prompt=prompt, context=quote_text or None, url=url,
                    media_bytes=media_bytes if 'media_bytes' in locals() else None,
                    media_mime=media_mime if 'media_mime' in locals() else None,
                    media_type=media_type if 'media_type' in locals() else None,
                    image_bytes=media_bytes if ('media_bytes' in locals() and locals().get('media_type') == "image") else None,
                    image_mime=media_mime if ('media_mime' in locals() and locals().get('media_type') == "image") else "image/jpeg",
                )

        _start_job(_do_ai_with_url, user_id=msg.from_id, chat_id=msg.chat_id, pool="heavy")
        return

    # No URL: run background thread for prompt / quote / media processing
    def _do_ai_async():
        try:
            media_bytes, media_mime, media_type = _extract_media_from_msg_or_quote(bot, accid, msg)
        except MediaTooLargeError:
            _react(bot, accid, msg.id, "❌")
            _send(bot, accid, msg.chat_id, MEDIA_TOO_LARGE_TEXT)
            return

        if payload and quote_text:
            prompt = payload
            context = quote_text
        elif payload:
            prompt = payload
            context = None
        elif quote_text:
            prompt = quote_text
            context = None
        elif media_bytes:
            prompt = ""
            context = None
        else:
            _send(bot, accid, msg.chat_id,
                  "Usage:\n"
                  "• `/ai <question or topic>` — Ask AI a question or analyze a topic 🤖\n"
                  "• Send or reply `/ai` to a photo/image to analyze or describe it 🖼️\n"
                  "• Send or reply `/ai` to a voice/audio message to transcribe or ask questions 🎙️\n"
                  "• Reply `/ai` to any message or link to answer or explain it.")
            return

        if not media_bytes and len(prompt.strip()) < 2:
            _send(bot, accid, msg.chat_id, "❌ Please provide a question or topic to ask AI.")
            return

        _do_ai_query(
            bot,
            accid,
            msg.chat_id,
            msg.id,
            msg.from_id,
            prompt,
            context,
            media_bytes=media_bytes,
            media_mime=media_mime,
            media_type=media_type,
            image_bytes=media_bytes if media_type == "image" else None,
            image_mime=media_mime if media_type == "image" else "image/jpeg",
        )

    _start_job(_do_ai_async, user_id=msg.from_id, chat_id=msg.chat_id, pool="heavy")

def _do_google_query(bot, accid, chat_id, req_msg_id, from_id, query: str):
    """Processes a /google query in a background thread."""
    try:
        lang = database.get_chat_lang(chat_id)
        cache_key = _google_cache_key(query, lang)
        answer = _google_cache_get(cache_key)
        if answer:
            logger.info("Returning cached /google answer")
        else:
            reason = _google_limit_reached(from_id, _is_dc_admin(bot, accid, from_id))
            if reason:
                _react(bot, accid, req_msg_id, "⏱")
                _send(bot, accid, chat_id, reason)
                return
            _react(bot, accid, req_msg_id, "⏳")
            database.log_api_call("google")
            answer = _google_answer(query, lang)
            _google_cache_put(cache_key, answer)
            usage = getattr(answer, "usage", None)
            if usage:
                try:
                    database.log_google_usage(answer.model, usage["prompt"], usage["output"], usage["thoughts"], usage["queries"])
                except Exception as log_err:
                    logger.warning(f"Could not log /google usage: {log_err}")
        if not answer:
            _react(bot, accid, req_msg_id, "❌")
            _send(bot, accid, chat_id, "❌ Failed to get a Google-backed answer. Please try again later.")
            return
        lang_suffix = f" ({lang})" if lang != "AUTO" else ""
        head = f"🔎 **Google**{lang_suffix}{_ai_model_tag(answer)}:\n\n"
        body, sep, sources = str(answer).partition("\n\nSources:\n")
        _send(bot, accid, chat_id, _fit_dc_text(head, body, (sep + sources) if sep else ""))
        _react(bot, accid, req_msg_id, "☑️")
        database.add_preview_log(chat_id, from_id, "google_query", "Google Search Query", len(answer), 0)
    except Exception as e:
        logger.error(f"Error in /google query: {e}")
        _react(bot, accid, req_msg_id, "❌")
        _send(bot, accid, chat_id, "❌ Error generating the answer. Please try again later.")

def _handle_google_command(bot, accid, event):
    """Processes /google: an AI answer grounded in live Google Search results."""
    msg = event.msg
    if _is_duplicate_msg(msg.id, "google"):
        return
    if _is_rate_limited(bot, accid, msg.from_id):
        _react(bot, accid, msg.id, "⏱")
        return
    if not _search_available():
        _send(bot, accid, msg.chat_id,
              "❌ `/google` is not enabled: `GEMINI_SEARCH_API_KEY` is not configured.")
        return

    payload = (event.payload or "").strip()
    if not payload and getattr(msg, "text", None):
        parts = msg.text.strip().split(maxsplit=1)
        if len(parts) > 1:
            payload = parts[1].strip()
    quote = getattr(msg, "quote", None) or (msg.get("quote") if isinstance(msg, dict) else None)
    quote_text = ""
    if quote:
        quote_text = quote.get("text", "") if isinstance(quote, dict) else getattr(quote, "text", "")
        quote_text = (quote_text or "").strip()

    if payload and quote_text:
        query = f"{payload}\n\nContext (quoted message):\n{quote_text[:2000]}"
    else:
        query = payload or quote_text
    if len(query.strip()) < 2:
        _send(bot, accid, msg.chat_id,
              "Usage:\n"
              "• `/google <question>` — Answer from live Google Search results 🔎\n"
              "• Reply `/google` to any message to look it up.")
        return

    _start_job(_do_google_query, (bot, accid, msg.chat_id, msg.id, msg.from_id, query), user_id=msg.from_id, chat_id=msg.chat_id, pool="heavy")

# Who may change per-chat settings (/webpreview on|off, /lang <code>): in a 1:1 chat the user,
# in a group the bot administrator (Delta Chat groups have no admin role; members are equal).
# CHAT_SETTINGS_POLICY=members lets every group member do it as before.
CHAT_SETTINGS_POLICY = (os.environ.get("CHAT_SETTINGS_POLICY", "admin") or "admin").strip().lower()


def _can_change_chat_settings(bot, accid, chat_id, from_id) -> bool:
    if CHAT_SETTINGS_POLICY == "members":
        return True
    if _is_dc_admin(bot, accid, from_id):
        return True
    return _is_private_chat(bot, accid, chat_id)


def _who_changed(bot, accid, from_id) -> str:
    try:
        name = bot.rpc.get_contact(accid, from_id).display_name or ""
    except Exception:
        name = ""
    return _caption_text(name, 40) or "someone"


def _handle_lang_command(bot, accid, event):
    """Processes /lang command to view or set preferred summary language for a chat."""
    msg = event.msg
    payload = (event.payload or "").strip()
    if not payload and getattr(msg, "text", None):
        parts = msg.text.strip().split(maxsplit=1)
        if len(parts) > 1:
            payload = parts[1].strip()
    
    if not payload:
        curr_lang = database.get_chat_lang(msg.chat_id)
        reply = (
            f"🌐 **Summary Language Setting**\n\n"
            f"Current summary language for this chat: **{curr_lang}**\n\n"
            f"To set a preferred language for article summaries, use:\n"
            f"• `/lang AUTO` (Automatic - match article language, default)\n"
            f"• `/lang RU` (Russian)\n"
            f"• `/lang EN` (English)\n"
            f"• `/lang DE` (German)\n"
            f"• `/lang ES` (Spanish)\n"
            f"• `/lang FR` (French)"
        )
        _send(bot, accid, msg.chat_id, reply)
        return
        
    lang_code = payload.split()[0].upper()
    if not re.match(r"^[A-Z]{2,5}(?:-[A-Z]{2,5})?$", lang_code):
        _send(bot, accid, msg.chat_id, "❌ Invalid language code format. Example: `/lang RU` or `/lang EN`.")
        return
        
    if not _can_change_chat_settings(bot, accid, msg.chat_id, msg.from_id):
        _react(bot, accid, msg.id, "❌")
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can change the summary language of a group chat.")
        return
    database.set_chat_lang(msg.chat_id, lang_code)
    _react(bot, accid, msg.id, "☑️")
    _send(bot, accid, msg.chat_id, f"✅ Preferred summary language for this chat set to **{lang_code}** (by {_who_changed(bot, accid, msg.from_id)}).")


# ── Command Listeners ──

@dc_cli.on(events.NewMessage(pattern=r"(?i)^/ai(?:@\w+)?(?:\s|$)", is_bot=None))
def ai_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    text = (event.msg.text or "").strip()
    if not re.match(r"^/ai(?:@\w+)?(?:\s|$)", text, re.IGNORECASE):
        return
    _handle_ai_command(bot, accid, event)

@dc_cli.on(events.NewMessage(pattern=r"(?i)^/google(?:@\w+)?(?:\s|$)", is_bot=None))
def google_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    text = (event.msg.text or "").strip()
    if not re.match(r"^/google(?:@\w+)?(?:\s|$)", text, re.IGNORECASE):
        return
    _handle_google_command(bot, accid, event)

@dc_cli.on(events.NewMessage(pattern=r"(?i)^/tldr(?:@\w+)?(?:\s|$)", is_bot=None))
def tldr_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    text = (event.msg.text or "").strip()
    if not re.match(r"^/tldr(?:@\w+)?(?:\s|$)", text, re.IGNORECASE):
        return
    _handle_tldr_command(bot, accid, event)

@dc_cli.on(events.NewMessage(pattern=r"(?i)^/lang(?:@\w+)?(?:\s|$)", is_bot=None))
def lang_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    text = (event.msg.text or "").strip()
    if not re.match(r"^/lang(?:@\w+)?(?:\s|$)", text, re.IGNORECASE):
        return
    _handle_lang_command(bot, accid, event)

@dc_cli.on(events.NewMessage(pattern=r"(?i)^/preview(?:@\w+)?(?:\s|$)", is_bot=None))
def preview_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    text = (event.msg.text or "").strip()
    if not re.match(r"^/preview(?:@\w+)?(?:\s|$)", text, re.IGNORECASE):
        return
    _handle_preview_command(bot, accid, event, mode="readability")

@dc_cli.on(events.NewMessage(pattern=r"(?i)^/archive(?:@\w+)?(?:\s|$)", is_bot=None))
def archive_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    text = (event.msg.text or "").strip()
    if not re.match(r"^/archive(?:@\w+)?(?:\s|$)", text, re.IGNORECASE):
        return
    _handle_preview_command(bot, accid, event, mode="archive")

@dc_cli.on(events.NewMessage(pattern=r"(?i)^/webxdc(?:@\w+)?(?:\s|$)", is_bot=None))
def webxdc_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    text = (event.msg.text or "").strip()
    if not re.match(r"^/webxdc(?:@\w+)?(?:\s|$)", text, re.IGNORECASE):
        return
    _handle_preview_command(bot, accid, event, mode="webxdc")

@dc_cli.on(events.NewMessage(pattern=r"(?i)^/keep(?:@\w+)?(?:\s|$)", is_bot=None))
def keep_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    text = (event.msg.text or "").strip()
    if not re.match(r"^/keep(?:@\w+)?(?:\s|$)", text, re.IGNORECASE):
        return
    _handle_keep_command(bot, accid, event)

@dc_cli.on(events.NewMessage(pattern=r"(?i)^/jina(?:@\w+)?(?:\s|$)", is_bot=None))
def jina_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    text = (event.msg.text or "").strip()
    if not re.match(r"^/jina(?:@\w+)?(?:\s|$)", text, re.IGNORECASE):
        return
    _handle_jina_command(bot, accid, event)

@dc_cli.on(events.NewMessage(pattern=r"(?i)^/previewjs(?:@\w+)?(?:\s|$)", is_bot=None))
def previewjs_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    text = (event.msg.text or "").strip()
    if not re.match(r"^/previewjs(?:@\w+)?(?:\s|$)", text, re.IGNORECASE):
        return
    _handle_preview_command(bot, accid, event, mode="archive")

@dc_cli.on(events.NewMessage(pattern=r"(?i)^/download(?:@\w+)?(?:\s|$)", is_bot=None))
def download_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    text = (event.msg.text or "").strip()
    if not re.match(r"^/download(?:@\w+)?(?:\s|$)", text, re.IGNORECASE):
        return
    
    msg = event.msg
    if _is_duplicate_msg(msg.id, "preview"):
        return
    if _is_rate_limited(bot, accid, msg.from_id):
        _react(bot, accid, msg.id, "⏱")
        return

    # Extract target URL
    url = ""
    payload = event.payload.strip() if event.payload else ""
    if not payload and msg.text:
        parts = msg.text.strip().split(maxsplit=1)
        if len(parts) > 1:
            payload = parts[1].strip()

    if payload:
        url_match = re.search(r'(https?://[^\s<>"]+)', payload)
        if url_match:
            url = _clean_url_params(_strip_url_trailing_junk(url_match.group(1)))
    else:
        quote = getattr(msg, "quote", None) or (msg.get("quote") if isinstance(msg, dict) else None)
        if quote:
            quoted_text = ""
            if isinstance(quote, dict):
                quoted_text = quote.get("text", "")
            else:
                quoted_text = getattr(quote, "text", "")
            if quoted_text:
                url_match = re.search(r'(https?://[^\s<>"]+)', quoted_text)
                if url_match:
                    url = _clean_url_params(_strip_url_trailing_junk(url_match.group(1)))

    if not url:
        _send(bot, accid, msg.chat_id, 
              "Usage:\n"
              "• `/download <url>` — Download file directly and send as attachment\n"
              "• Reply `/download` to another message containing a link.")
        return

    # Run in the background, within the global limits
    _start_job_or_react(bot, accid, msg.id, _do_download,
                        (bot, accid, msg.chat_id, msg.id, msg.from_id, url),
                        user_id=msg.from_id, chat_id=msg.chat_id, heavy=True)

@dc_cli.on(events.NewMessage(pattern=r"(?i)^/webpreview(?:@\w+)?(?:\s|$)", is_bot=None))
def webpreview_command(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    if accid != dc_accid:
        return
    text = (event.msg.text or "").strip()
    if not re.match(r"^/webpreview(?:\s|$)", text, re.IGNORECASE):
        return
    
    msg = event.msg
    payload = (event.payload or "").strip().lower()
    if not payload and msg.text:
        parts = msg.text.strip().split(maxsplit=1)
        if len(parts) > 1:
            payload = parts[1].strip().lower()
    
    if payload in ("off", "0", "false", "on", "1", "true") and not _can_change_chat_settings(bot, accid, msg.chat_id, msg.from_id):
        _react(bot, accid, msg.id, "❌")
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can switch automatic previews on or off in a group chat.")
        return

    if payload in ("off", "0", "false"):
        database.set_webpreview_disabled(msg.chat_id, True)
        _send(bot, accid, msg.chat_id, f"🔇 WebPreview has been disabled for this chat (by {_who_changed(bot, accid, msg.from_id)}). I will no longer preview links automatically. You can still use `/preview`, `/archive`, or `/keep` on links manually.")
    elif payload in ("on", "1", "true"):
        database.set_webpreview_disabled(msg.chat_id, False)
        _send(bot, accid, msg.chat_id, f"🔊 WebPreview has been enabled for this chat (by {_who_changed(bot, accid, msg.from_id)}). Links will be parsed automatically.")
    else:
        is_disabled = database.is_webpreview_disabled(msg.chat_id)
        status = "disabled 🔇" if is_disabled else "enabled 🔊"
        _send(bot, accid, msg.chat_id,
              f"WebPreview is currently {status} for this chat.\n\n"
              f"Usage:\n"
              f"• `/webpreview off` (or `0`, `false`) — Disable automatic link previews\n"
              f"• `/webpreview on` (or `1`, `true`) — Enable automatic link previews")


def get_help_text(bot, accid, from_id):
    contact = bot.rpc.get_contact(accid, from_id)
    sender_email = contact.address

    help_text = (
        f"👋 Hi {sender_email}!\n\n"
        f"I save web pages as single self-contained HTML files and send them back to you.\n\n"
        f"**Commands:**\n"
        f"/preview <url> — Generate compressed reader-mode page (recommended)\n"
        f"/webxdc <url> — Generate WebXDC app from webpage 📱\n"
        f"/archive <url> — Generate full page archive ({'with JS enabled' if ARCHIVE_JAVASCRIPT else 'without JavaScript'})\n"
        f"/tldr [url] — Generate AI summary of article, quoted text, or voice message ⚡\n"
        f"/ai [text] — Ask AI a question, transcribe voice, or analyze photo 🤖\n"
        f"/google <question> — Answer from live Google Search results 🔎\n"
        f"/lang [code] — Set summary language for this chat (e.g. /lang RU) 🌐\n"
        f"/download <url> — Download file directly (PDF, office, text)\n"
        f"/stats — View bot generation statistics\n"
        f"/webpreview [on|off] — Toggle automatic link previews 🔇\n"

        f"/source — Show bot source code link 🔌\n"
        f"/donate — Support bot development ❤️\n"
        f"/help — This instruction message\n\n"
        f"💡 _Tip: You can reply `/preview` to any text message to capture its first link!_\n"
    )

    admin_email = database.get_config("admin_dc_email")
    admin_fp = database.get_admin_fingerprint()
    is_actually_admin = _is_dc_admin(bot, accid, from_id)
    
    if not admin_fp:
        help_text += "\n/initadmin <token> — Claim bot ownership (the token is in the bot's log)\n"
    elif is_actually_admin:
        fp_suffix = f" ({admin_fp[-8:].upper()})" if admin_fp else ""
        help_text += f"\n👑 **Admin:** `{admin_email}`{fp_suffix}\n"
        help_text += "\n**Admin Commands:**\n"
        help_text += "/transports — Show configured mail relays & stats\n"
        help_text += "/addtransport — Add a backup mail relay\n"
        help_text += "/rmtransport <addr> — Remove a mail relay\n"
        help_text += "/preview_exclude <pattern> — Blacklist a URL pattern\n"
        help_text += "/preview_unexclude <pattern> — Remove a blacklisted pattern\n"
        help_text += "/preview_exclusions — List active URL exclusions\n"
        help_text += "/invidious_add <domain/url> — Register an Invidious server domain\n"
        help_text += "/invidious_rm <domain/url> — Deregister an Invidious server domain\n"
        help_text += "/invidious_list — List registered Invidious domains\n"
        help_text += "/jina <api_key> — Check Jina AI API key token balance\n"
        if _karakeep_enabled():
            help_text += "\n**KaraKeep & Archiving:**\n"
            help_text += "/keep <url> — Save to KaraKeep (private), Web Archive & Archive.today 🔖🏛️\n"
        else:
            help_text += "/keep <url> — Save URL to Web Archive & Archive.today fallback 🏛️\n"

    return help_text

HELP_PRIVATE_NOTE = "\n\n💬 Sent privately because you asked in a group. Use /help@web there to show it to everyone."

def _get_help_chat_id(bot, accid, msg):
    """Plain /help in a group is answered privately to the sender so several bots
    don't flood the group; /help@<bot> is still answered in the group itself."""
    cmd = msg.text.split(maxsplit=1)[0] if msg.text else ""
    if "@" in cmd or _is_private_chat(bot, accid, msg.chat_id):
        return msg.chat_id
    return bot.rpc.create_chat_by_contact_id(accid, msg.from_id)

@dc_cli.on(events.NewMessage(command="/help"))
def help_command(bot, accid, event):
    msg = event.msg
    help_text = get_help_text(bot, accid, msg.from_id)
    chat_id = _get_help_chat_id(bot, accid, msg)
    if chat_id != msg.chat_id:
        help_text += HELP_PRIVATE_NOTE
    _send(bot, accid, chat_id, help_text)

@dc_cli.on(events.NewMessage(command="/source"))
def source_command(bot, accid, event):
    msg = event.msg
    _send(bot, accid, msg.chat_id,
          "🔌 **WebPreview Bot Source Code**\n\n"
          "The source code and docker configurations for this bot are hosted at:\n"
          "👉 https://github.com/mrgluek/deltachat_webpreview\n\n"
          "Mirror: https://git.gluek.info/gluek/deltachat_webpreview")

@dc_cli.on(events.NewMessage(command="/donate"))
def donate_command(bot, accid, event):
    msg = event.msg
    _send(bot, accid, msg.chat_id,
          "❤️ **Support Bot Development**\n\n"
          "If you find this bot useful, you can support its development:\n\n"
          "☕️ Ko-fi: https://ko-fi.com/gluek (🌍 world cards, paypal)\n"
          "🚀 Tribute: https://web.tribute.tg/d/IWb (🇷🇺 russian cards, SBP)\n\n"
          "Thank you! 🙏")

@dc_cli.on(events.NewMessage(command="/stats"))
def stats_command(bot, accid, event):
    if _is_rate_limited(bot, accid, event.msg.from_id):
        _react(bot, accid, event.msg.id, "⏱")
        return
    s = database.get_stats()
    api_s = database.get_api_stats()
    c_s = database.get_cache_stats()
    usage = shutil.disk_usage(CACHE_DIR)
    free_gb = usage.free / (1024**3)
    total_gb = usage.total / (1024**3)
    free_pct = (usage.free / usage.total) * 100

    is_admin = _is_dc_admin(bot, accid, event.msg.from_id)
    
    reply = (
        f"📊 **WebPreview Bot Statistics**\n\n"
        f"Total previews generated (last 24h): {s['total']} ({s['last_24h']})\n"
    )

    if c_s["total_24h"] > 0:
        reply += f"Cache efficiency (last 24h): {c_s['hit_ratio_24h']:.1f}% ({c_s['hits_24h']}/{c_s['total_24h']})\n"
        bd = c_s.get("breakdown", {})
        if "og" in bd:
            og_info = bd["og"]
            reply += f"  • OG preview cards: {og_info['hits']}/{og_info['total']} ({og_info['ratio']:.1f}%)\n"
        if "article" in bd:
            art_info = bd["article"]
            reply += f"  • Reader & WebXDC: {art_info['hits']}/{art_info['total']} ({art_info['ratio']:.1f}%)\n"
        if "tldr" in bd:
            tldr_info = bd["tldr"]
            reply += f"  • TL;DR AI summaries: {tldr_info['hits']}/{tldr_info['total']} ({tldr_info['ratio']:.1f}%)\n"
    else:
        reply += f"Cache efficiency (last 24h): no requests\n"

    reply += (
        f"JINA AI requests (last 24h): {api_s['jina_total']} ({api_s['jina_24h']})\n"
        f"Gemini AI requests (last 24h): {api_s['gemini_total']} ({api_s['gemini_24h']})\n"
        f"OpenRouter AI requests (last 24h): {api_s['openrouter_total']} ({api_s['openrouter_24h']})\n"
        f"Total file bandwidth: {_format_size(s['total_size'])}\n"
    )

    if JINA_API_KEY:
        # Last balance seen by the hourly check; the refresh runs in the background, never in this handler
        threading.Thread(target=_check_jina_balance, name="jina-balance", daemon=True).start()
        if _jina_balance_value is not None:
            reply += f"JINA AI token balance: {_jina_balance_value:,}\n"

    if GEMINI_API_KEY:
        now = time.time()
        active_model = None
        for m in GEMINI_MODELS:
            if _GEMINI_MODEL_COOLDOWNS.get(m, 0) <= now:
                active_model = m
                break
        if not active_model:
            active_model = GEMINI_MODELS[0]

        reply += f"Gemini active model: {active_model}\n"

        cooldowns = []
        for m in GEMINI_MODELS:
            cd_until = _GEMINI_MODEL_COOLDOWNS.get(m, 0)
            if cd_until > now:
                mins_left = int((cd_until - now) / 60)
                cooldowns.append(f"{m} ({mins_left}m left)")
        if cooldowns:
            reply += f"Gemini cooling down: {', '.join(cooldowns)}\n"

    if is_admin and GEMINI_SEARCH_API_KEY:
        try:
            reply += _google_cost_report()
        except Exception as e:
            logger.warning(f"Could not build /google cost report: {e}")

    if is_admin:
        reply += (
            f"\n💾 **Disk Space (Admin only)**\n"
            f"Free: {free_gb:.1f} GB of {total_gb:.1f} GB ({free_pct:.1f}%)\n"
        )
    _send(bot, accid, event.msg.chat_id, reply)

# ── Transports / Relays Admin Command Listeners ──

@dc_cli.on(events.NewMessage(command="/transports"))
def transports_command(bot, accid, event):
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can use /transports.")
        return

    try:
        transports = bot.rpc.list_transports(accid)
    except Exception as e:
        _send(bot, accid, msg.chat_id, f"❌ Failed to list transports: {e}")
        return

    if not transports:
        _send(bot, accid, msg.chat_id, "No transports configured.")
        return

    # Which relay the core really sends through, its send queue, and per-relay
    # incoming status and storage (see transports_view.py).
    reply = transports_view.build_transports_report(bot.rpc, accid, transports)
    _send(bot, accid, msg.chat_id, reply)

def _parse_chat_info_is_private(chat_info) -> bool:
    if isinstance(chat_info, dict):
        chat_type = chat_info.get("chatType") or chat_info.get("chat_type")
        if isinstance(chat_type, str) and chat_type.lower() == "single":
            return True
        type_val = chat_info.get("type")
        if type_val in (1, "1"):
            return True
    else:
        chat_type = getattr(chat_info, "chat_type", None) or getattr(chat_info, "chatType", None)
        if isinstance(chat_type, str) and chat_type.lower() == "single":
            return True
        type_val = getattr(chat_info, "type", None)
        if type_val in (1, "1"):
            return True
    return False

def _is_private_chat(bot, accid, chat_id) -> bool:
    # 1. Try get_basic_chat_info
    try:
        chat_info = bot.rpc.get_basic_chat_info(accid, chat_id)
        if chat_info:
            return _parse_chat_info_is_private(chat_info)
    except Exception as e:
        logger.debug(f"get_basic_chat_info failed: {e}")

    # 2. Fallback to get_full_chat_by_id
    try:
        chat_info = bot.rpc.get_full_chat_by_id(accid, chat_id)
        if chat_info:
            return _parse_chat_info_is_private(chat_info)
    except Exception as e:
        logger.debug(f"get_full_chat_by_id failed: {e}")

    # 3. Ultimate fallback: get_chat_contacts length check
    try:
        contacts = bot.rpc.get_chat_contacts(accid, chat_id)
        if isinstance(contacts, list) and len(contacts) == 1:
            return True
    except Exception as e:
        logger.error(f"get_chat_contacts failed: {e}")

    return False

@dc_cli.on(events.NewMessage(command="/addtransport"))
def addtransport_command(bot, accid, event):
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can use /addtransport.")
        return

    if not _is_private_chat(bot, accid, msg.chat_id):
        _send(bot, accid, msg.chat_id, "❌ For security reasons, /addtransport can only be used in a private 1:1 chat with the bot.")
        return

    payload = event.payload.strip() if event.payload else ""
    if not payload:
        _send(bot, accid, msg.chat_id, 
            "Usage:\n"
            "/addtransport DCACCOUNT:server.example\n"
            "/addtransport user@example.com password123"
        )
        return

    try:
        if payload.startswith("DCACCOUNT:"):
            bot.rpc.add_transport_from_qr(accid, payload)
            _send(bot, accid, msg.chat_id, "✅ Backup transport added via chatmail URI.")
        else:
            parts = payload.split(None, 1)
            if len(parts) < 2:
                _send(bot, accid, msg.chat_id, 
                    "❌ For email accounts, provide both address and password:\n"
                    "/addtransport user@example.com password123"
                )
                return
            addr, password = parts[0], parts[1]
            bot.rpc.add_or_update_transport(accid, {"addr": addr, "password": password})
            _send(bot, accid, msg.chat_id, f"✅ Backup transport `{addr}` added.")
    except Exception as e:
        logger.error(f"Failed to add transport: {e}")
        _send(bot, accid, msg.chat_id, "❌ Failed to add transport. Check server logs for details.")

RELAY_SELECTION_NOTE = (
    "Since core 2.61 the core picks the sending relay itself: it tries the newest relay first "
    "and falls back to the next one if a relay is unreachable. "
    "Use /addtransport and /rmtransport to control relays."
)


@dc_cli.on(events.NewMessage(command="/setprimary"))
def setprimary_command(bot, accid, event):
    """Deprecated: the core no longer uses configured_addr to pick the SMTP relay."""
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can use /setprimary.")
        return
    _send(bot, accid, msg.chat_id, f"⚠️ /setprimary is deprecated and disabled. {RELAY_SELECTION_NOTE}")

@dc_cli.on(events.NewMessage(command="/resilient"))
def resilient_command(bot, accid, event):
    """Deprecated: relay failover is handled by the core."""
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can use /resilient.")
        return
    _send(bot, accid, msg.chat_id, f"⚠️ /resilient is deprecated and disabled. {RELAY_SELECTION_NOTE}")

@dc_cli.on(events.NewMessage(command="/rmtransport"))
def rmtransport_command(bot, accid, event):
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can use /rmtransport.")
        return

    addr = event.payload.strip() if event.payload else ""
    if not addr:
        _send(bot, accid, msg.chat_id, "Usage: /rmtransport user@example.com")
        return

    try:
        transports = bot.rpc.list_transports(accid)
        transport_addrs = []
        for t in transports:
            a = t.get('addr', '') if isinstance(t, dict) else getattr(t, 'addr', '')
            transport_addrs.append(a)
        if len(transport_addrs) <= 1:
            _send(bot, accid, msg.chat_id, "❌ Cannot remove the last transport.")
            return
        if addr not in transport_addrs:
            _send(bot, accid, msg.chat_id, f"❌ Transport `{addr}` not found.")
            return
    except Exception as e:
        logger.error(f"Failed to check transports: {e}")
        _send(bot, accid, msg.chat_id, "❌ Failed to check transports. Check server logs for details.")
        return

    try:
        bot.rpc.delete_transport(accid, addr)
        _send(bot, accid, msg.chat_id, f"✅ Transport `{addr}` removed.")
    except Exception as e:
        logger.error(f"Failed to remove transport: {e}")
        _send(bot, accid, msg.chat_id, "❌ Failed to remove transport. Check server logs for details.")

def _admin_claim_token() -> str:
    if ADMIN_INIT_TOKEN:
        if len(ADMIN_INIT_TOKEN) >= ADMIN_INIT_TOKEN_MIN_CHARS:
            return ADMIN_INIT_TOKEN
        logger.warning(f"ADMIN_INIT_TOKEN is shorter than {ADMIN_INIT_TOKEN_MIN_CHARS} characters and is not used")
    return database.get_or_create_admin_token()


def _announce_admin_claim():
    """Log how to claim the bot while no admin fingerprint is stored."""
    if database.get_admin_fingerprint():
        return
    address = database.get_config("admin_dc_email")
    if address:
        logger.warning(f"An admin address ({address}) is stored without a key fingerprint: the address alone gives no admin rights")
    token = _admin_claim_token()
    if token == ADMIN_INIT_TOKEN:
        token = "<the value of ADMIN_INIT_TOKEN>"  # chosen by the operator: not repeated in the log
    logger.warning(f"No administrator. To claim the bot, send it this in a private chat: /initadmin {token}")


@dc_cli.on(events.NewMessage(command="/initadmin"))
def initadmin_command(bot, accid, event):
    msg = event.msg
    if not _is_private_chat(bot, accid, msg.chat_id):
        _send(bot, accid, msg.chat_id, "❌ For security reasons, /initadmin can only be used in a private 1:1 chat with the bot.")
        return

    if database.get_admin_fingerprint():
        _send(bot, accid, msg.chat_id, "❌ Admin is already set. Use `set_admin.py` on the server to change.")
        return

    given = (event.payload or "").strip()
    if not given or not hmac.compare_digest(given.encode("utf-8"), _admin_claim_token().encode("utf-8")):
        _announce_admin_claim()  # the operator finds it in the log, also after a reset
        _send(bot, accid, msg.chat_id,
              "❌ Send `/initadmin <token>`. The token is in the bot's log on the server; `set_admin.py` prints it too.")
        return

    contact = bot.rpc.get_contact(accid, msg.from_id)
    email = contact.address
    fp = _get_contact_fingerprint(bot, accid, msg.from_id, contact=contact)
    if not fp:
        _send(bot, accid, msg.chat_id,
              "❌ Your key is not known to the bot yet. Add the bot with its invite link or QR code, then send the command again.")
        return

    first_fp = fp.split(',')[0]
    database.set_config("admin_dc_email", email)
    database.set_admin_fingerprint(first_fp)
    database.set_config("admin_init_token", "")
    _forget_admin_cache()
    _send(bot, accid, msg.chat_id,
          f"✅ You are now the admin!\n\nEmail: `{email}`\nFingerprint: `{first_fp[-8:]}`")

@dc_cli.on(events.NewMessage(command="/preview_exclude"))
def preview_exclude_command(bot, accid, event):
    msg = event.msg
    text = (msg.text or "").strip()
    if not re.match(r"^/preview_exclude(?:\s|$)", text):
        return
    if not _is_dc_admin(bot, accid, msg.from_id):
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can use /preview_exclude.")
        return

    pattern = event.payload.strip() if event.payload else ""
    if not pattern:
        _send(bot, accid, msg.chat_id, "Usage: `/preview_exclude <pattern>`")
        return

    try:
        database.add_exclusion(pattern)
        _send(bot, accid, msg.chat_id, f"✅ Added to exclusions: `{pattern}`")
    except Exception as e:
        _send(bot, accid, msg.chat_id, f"❌ Failed to add exclusion: {e}")

@dc_cli.on(events.NewMessage(command="/preview_unexclude"))
def preview_unexclude_command(bot, accid, event):
    msg = event.msg
    text = (msg.text or "").strip()
    if not re.match(r"^/preview_unexclude(?:\s|$)", text):
        return
    if not _is_dc_admin(bot, accid, msg.from_id):
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can use /preview_unexclude.")
        return

    pattern = event.payload.strip() if event.payload else ""
    if not pattern:
        _send(bot, accid, msg.chat_id, "Usage: `/preview_unexclude <pattern>`")
        return

    try:
        database.remove_exclusion(pattern)
        _send(bot, accid, msg.chat_id, f"✅ Removed from exclusions: `{pattern}`")
    except Exception as e:
        _send(bot, accid, msg.chat_id, f"❌ Failed to remove exclusion: {e}")

@dc_cli.on(events.NewMessage(command="/preview_exclusions"))
def preview_exclusions_command(bot, accid, event):
    msg = event.msg
    text = (msg.text or "").strip()
    if not re.match(r"^/preview_exclusions(?:\s|$)", text):
        return
    if not _is_dc_admin(bot, accid, msg.from_id):
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can use /preview_exclusions.")
        return

    try:
        exclusions = database.list_exclusions()
        if not exclusions:
            _send(bot, accid, msg.chat_id, "Exclusion list is empty.")
            return
        
        reply = "🚫 **URL Exclusions:**\n\n"
        for idx, pat in enumerate(exclusions, 1):
            reply += f"{idx}. `{pat}`\n"
        _send(bot, accid, msg.chat_id, reply)
    except Exception as e:
        _send(bot, accid, msg.chat_id, f"❌ Failed to list exclusions: {e}")

# Off: a page that describes itself as an Invidious front-end is treated as one, but its domain is only
# suggested in /invidious_list; the administrator adds it with /invidious_add. On: it is added at once.
INVIDIOUS_AUTO_LEARN = _env_bool("INVIDIOUS_AUTO_LEARN", False)
MAX_INVIDIOUS_SUGGESTIONS = 20
_invidious_seen: collections.OrderedDict[str, None] = collections.OrderedDict()  # since the last start
_invidious_seen_lock = threading.Lock()


def _note_invidious_domain(domain: str):
    if INVIDIOUS_AUTO_LEARN:
        if not database.add_invidious_domain(domain):
            logger.warning(f"Not saving Invidious domain {domain}: too many already registered")
        return
    if not re.fullmatch(r"[\w.-]{1,253}(:\d{1,5})?", domain):
        return
    with _invidious_seen_lock:
        _invidious_seen.pop(domain, None)
        _invidious_seen[domain] = None
        while len(_invidious_seen) > MAX_INVIDIOUS_SUGGESTIONS:
            _invidious_seen.popitem(last=False)


def _clean_domain(domain_or_url: str) -> str:
    """Clean a domain input, extracting it from a full URL if necessary."""
    val = domain_or_url.strip()
    if "://" in val or val.startswith("//"):
        try:
            parsed = urllib.parse.urlparse(val)
            netloc = parsed.netloc or parsed.path.split('/')[0]
            if netloc:
                val = netloc
        except Exception:
            pass
    # Strip any port number if present
    if ":" in val:
        val = val.split(":")[0]
    return val.lower().strip()

@dc_cli.on(events.NewMessage(command="/invidious_add"))
def invidious_add_command(bot, accid, event):
    msg = event.msg
    text = (msg.text or "").strip()
    if not re.match(r"^/invidious_add(?:\s|$)", text):
        return
    if not _is_dc_admin(bot, accid, msg.from_id):
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can use /invidious_add.")
        return

    arg = event.payload.strip() if event.payload else ""
    if not arg:
        _send(bot, accid, msg.chat_id, "Usage: `/invidious_add <domain_or_url>`")
        return

    domain = _clean_domain(arg)
    if not domain:
        _send(bot, accid, msg.chat_id, "❌ Invalid domain or URL.")
        return

    try:
        database.add_invidious_domain(domain)
        _send(bot, accid, msg.chat_id, f"✅ Registered Invidious domain: `{domain}`")
    except Exception as e:
        _send(bot, accid, msg.chat_id, f"❌ Failed to register Invidious domain: {e}")

def _invidious_rm_logic(bot, accid, event):
    msg = event.msg
    if not _is_dc_admin(bot, accid, msg.from_id):
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can use this command.")
        return

    arg = event.payload.strip() if event.payload else ""
    if not arg:
        _send(bot, accid, msg.chat_id, f"Usage: `{msg.text.split()[0]} <domain_or_url>`")
        return

    domain = _clean_domain(arg)
    if not domain:
        _send(bot, accid, msg.chat_id, "❌ Invalid domain or URL.")
        return

    try:
        database.remove_invidious_domain(domain)
        _send(bot, accid, msg.chat_id, f"✅ Deregistered Invidious domain: `{domain}`")
    except Exception as e:
        _send(bot, accid, msg.chat_id, f"❌ Failed to deregister Invidious domain: {e}")

@dc_cli.on(events.NewMessage(command="/invidious_rm"))
def invidious_rm_command(bot, accid, event):
    msg = event.msg
    text = (msg.text or "").strip()
    if not re.match(r"^/invidious_rm(?:\s|$)", text):
        return
    _invidious_rm_logic(bot, accid, event)

@dc_cli.on(events.NewMessage(command="/invidious_remove"))
def invidious_remove_command(bot, accid, event):
    msg = event.msg
    text = (msg.text or "").strip()
    if not re.match(r"^/invidious_remove(?:\s|$)", text):
        return
    _invidious_rm_logic(bot, accid, event)

@dc_cli.on(events.NewMessage(command="/invidious_list"))
def invidious_list_command(bot, accid, event):
    msg = event.msg
    text = (msg.text or "").strip()
    if not re.match(r"^/invidious_list(?:\s|$)", text):
        return
    if not _is_dc_admin(bot, accid, msg.from_id):
        _send(bot, accid, msg.chat_id, "❌ Only the bot administrator can use /invidious_list.")
        return

    try:
        domains = database.list_invidious_domains()
        if domains:
            reply = "📺 **Registered Invidious Domains:**\n\n"
            for idx, dom in enumerate(domains, 1):
                reply += f"{idx}. `{dom}`\n"
        else:
            reply = "No custom Invidious domains registered.\n"
        with _invidious_seen_lock:
            seen = [dom for dom in _invidious_seen if _clean_domain(dom) not in domains]
        if seen:
            reply += "\nSeen since the last start, not registered:\n"
            reply += "".join(f"• `/invidious_add {dom}`\n" for dom in seen)
        _send(bot, accid, msg.chat_id, reply)
    except Exception as e:
        logger.error(f"Failed to list Invidious domains: {e}")
        _send(bot, accid, msg.chat_id, "❌ Failed to list Invidious domains. Check server logs for details.")

# ── General Event Listener ──

# ── Emoji reactions ──
# 🗑 deletes a bot answer; 💾 KaraKeep; 🏛 Web Archive; ⚡ TL;DR; 🖥 preview; 📦 WebXDC.
_REACTION_ACTIONS = {
    "🗑": "delete",
    "💾": "karakeep",
    "🏛": "archive",
    "⚡": "tldr",
    "🖥": "preview",
    "📦": "webxdc",
}
DOWNVOTE_THRESHOLD = _env_int("DOWNVOTE_THRESHOLD", 3, 1, 100)
_DOWNVOTE_EMOJI = "👎"
_seen_reactions: dict[tuple[int, int], frozenset] = {}
_seen_reactions_lock = threading.Lock()


def _norm_reaction(emoji: str) -> str:
    return (emoji or "").replace("\ufe0f", "").strip()


def _new_reaction_actions(msg_id: int, contact_id: int, emojis) -> list[str]:
    """Return the actions for reactions added since the last event (so removing and re-adding works)."""
    current = frozenset(_norm_reaction(e) for e in emojis)
    with _seen_reactions_lock:
        previous = _seen_reactions.get((msg_id, contact_id), frozenset())
        if current:
            _seen_reactions[(msg_id, contact_id)] = current
        else:
            _seen_reactions.pop((msg_id, contact_id), None)
        if len(_seen_reactions) > 2000:
            for k in list(_seen_reactions)[:1000]:
                _seen_reactions.pop(k, None)
    return [_REACTION_ACTIONS[e] for e in sorted(current - previous) if e in _REACTION_ACTIONS]


def _count_downvotes(by_contact: dict) -> int:
    """Number of distinct contacts (not the bot) who reacted with 👎 in any skin tone."""
    n = 0
    for cid, emojis in by_contact.items():
        if str(cid) == str(DC_CONTACT_ID_SELF):
            continue
        if any(_norm_reaction(e).startswith(_DOWNVOTE_EMOJI) for e in emojis or []):
            n += 1
    return n


def _check_downvotes(bot, accid, msg_id: int, by_contact: dict):
    """At least DOWNVOTE_THRESHOLD 👎 on a bot answer: tell the admin the domain, once per message."""
    tracked = database.get_bot_msg(msg_id)
    url = (tracked or {}).get("url")
    if not url:
        return
    votes = _count_downvotes(by_contact)
    if votes < DOWNVOTE_THRESHOLD or _is_duplicate_msg(msg_id, "downvote"):
        return
    domain = urllib.parse.urlparse(url).hostname or url
    admin_chat = _get_admin_chat_id()
    if not admin_chat:
        return
    _send(bot, accid, admin_chat,
          f"👎 {votes} downvotes on a bot answer for this link:\n🔗 {url}\n\n"
          f"To block the domain:\n/preview_exclude {domain}")


_SAVE_LABELS = {
    "karakeep": ("💾", "Saved to KaraKeep!", "KaraKeep failed", "KaraKeep"),
    "archive": ("🏛️", "Saved to Web Archive!", "Web Archive failed", "Archive"),
}
_save_results: dict[int, dict[str, bool]] = {}
_save_results_lock = threading.Lock()


def _save_reaction_text(results: dict[str, bool]) -> str:
    """One reaction text for all saves on a message (the bot has a single reaction slot per message)."""
    if len(results) == 1:
        key, ok = next(iter(results.items()))
        icon, done, failed, _ = _SAVE_LABELS[key]
        return f"{icon} {done}" if ok else f"❌ {failed}"
    parts = []
    for key, ok in results.items():
        icon, _, _, short = _SAVE_LABELS[key]
        parts.append(f"{icon if ok else '❌'} {short}")
    return " · ".join(parts)


def _react_save_result(bot, accid, msg_id, key: str, ok: bool):
    with _save_results_lock:
        results = _save_results.setdefault(msg_id, {})
        results.pop(key, None)
        results[key] = ok
        if len(_save_results) > 2000:
            for k in list(_save_results)[:1000]:
                _save_results.pop(k, None)
        text = _save_reaction_text(results)
    _react(bot, accid, msg_id, text)


def _do_reaction_karakeep(bot, accid, chat_id, msg_id, contact_id, url: str):
    """Reaction-triggered save: the answer is the bot's own reaction, no message."""
    ok, result = _save_to_karakeep(url)
    if not ok:
        logger.warning(f"KaraKeep save by reaction failed for {url}: {result}")
    _react_save_result(bot, accid, msg_id, "karakeep", ok)


def _do_reaction_archive(bot, accid, chat_id, msg_id, contact_id, url: str):
    if not _is_dc_admin(bot, accid, contact_id) and not _hourly_budget_ok("keep:*", KEEP_HOURLY_LIMIT):
        _react(bot, accid, msg_id, "⏱")
        return
    ok, result = _save_to_web_archive(url)
    if not ok:
        logger.warning(f"Web Archive save by reaction failed for {url}: {result}")
    _react_save_result(bot, accid, msg_id, "archive", ok)


def _handle_reaction(bot, accid, chat_id: int, msg_id: int, contact_id: int, action: str):
    msg = bot.rpc.get_message(accid, msg_id)
    tracked = database.get_bot_msg(msg_id)
    is_admin = _is_dc_admin(bot, accid, contact_id)

    if action == "delete":
        if msg.from_id != DC_CONTACT_ID_SELF:
            return
        if not (is_admin or (tracked and tracked["requester_id"] == contact_id)):
            return
        bot.rpc.delete_messages_for_all(accid, [msg_id])
        if tracked and tracked.get("req_msg_id"):
            _react(bot, accid, tracked["req_msg_id"], "🗑️ Deleted by user request")
        return

    url = (tracked or {}).get("url")
    if not url:
        text = msg.text or ""
        m = re.search(r'(https?://[^\s<>"]+)', text)
        if m:
            url = _clean_url_params(_strip_url_trailing_junk(m.group(1)))
    if not url:
        return
    if _is_internal_or_invalid_url(url, resolve=False):
        _react(bot, accid, msg_id, "❌")
        return
    if database.is_excluded(url):
        _react(bot, accid, msg_id, "⚠️")
        return

    if action == "karakeep":
        if not (is_admin and _karakeep_enabled()):
            return
        worker, args = _do_reaction_karakeep, (bot, accid, chat_id, msg_id, contact_id, url)
    else:
        if _is_rate_limited(bot, accid, contact_id):
            _react(bot, accid, msg_id, "⏱")
            return
        if action == "archive":
            worker, args = _do_reaction_archive, (bot, accid, chat_id, msg_id, contact_id, url)
        elif action == "tldr":
            worker, args = _do_tldr, (bot, accid, chat_id, msg_id, contact_id, url)
        else:
            mode = "webxdc" if action == "webxdc" else "readability"
            worker, args = _do_preview, (bot, accid, chat_id, msg_id, contact_id, url, mode)
    _start_job_or_react(bot, accid, msg_id, worker, args, user_id=contact_id, chat_id=chat_id,
                        heavy=worker in (_do_preview, _do_reaction_archive),
                        pool="heavy")


@dc_cli.on(RawEvent(EventType.CHAT_MODIFIED))
def on_chat_modified(bot, accid, event):
    """Members may have changed: forget which helper bots (YT Bot, TG Bridge) the chat has."""
    _forget_chat_bots(getattr(event, "chat_id", None))


@dc_cli.on(RawEvent(EventType.REACTIONS_CHANGED))
def on_reactions_changed(bot, accid, event):
    if accid != dc_accid or event.contact_id == DC_CONTACT_ID_SELF:
        return
    try:
        reactions = bot.rpc.get_message_reactions(accid, event.msg_id)
        if isinstance(reactions, dict):
            by_contact = reactions.get("reactions_by_contact") or {}
        else:
            by_contact = (getattr(reactions, "reactions_by_contact", None) or {}) if reactions else {}
        emojis = by_contact.get(event.contact_id)
        if emojis is None:
            emojis = by_contact.get(str(event.contact_id), [])
        _check_downvotes(bot, accid, event.msg_id, by_contact)
        for action in _new_reaction_actions(event.msg_id, event.contact_id, emojis):
            _handle_reaction(bot, accid, event.chat_id, event.msg_id, event.contact_id, action)
    except Exception as e:
        logger.error(f"Error handling reaction on message {event.msg_id}: {e}")


@dc_cli.on(events.NewMessage(is_bot=None))
def on_new_message(bot, accid, event):
    if _is_bot_blocked(bot, accid, event.msg):
        return
    msg = event.msg
    
    if _is_duplicate_msg(msg.id, "text"):
        return
        
    # Safety checks
    if msg.is_info or accid != dc_accid:
        return

    if msg.from_id == DC_CONTACT_ID_SELF:
        return


    text = (msg.text or "").strip()
    if not text:
        return

    # 1. Intercept dynamic commands: /preview_urlhash, /previewjs_urlhash, /archive_urlhash, /webxdc_urlhash, /download_urlhash, /keep_urlhash or /tldr_urlhash
    m = re.match(r"^/(preview|previewjs|archive|webxdc|download|keep|tldr)_([0-9a-fA-F]{8})(?:@\w+)?", text, re.IGNORECASE)
    if m:
        cmd_type, urlhash = m.group(1).lower(), m.group(2).lower()
        url = database.get_url_by_hash(urlhash)
        if not url:
            _react(bot, accid, msg.id, "❌")
            _send(bot, accid, msg.chat_id, "❌ Invalid or expired preview trigger.")
            return

        # Check exclusions first!
        if database.is_excluded(url):
            logger.info(f"Exclusion hit for URL: {url} in chat {msg.chat_id} via hash command")
            _react(bot, accid, msg.id, "⚠️")
            _send(bot, accid, msg.chat_id, f"⚠️ This URL is in the exclusion list.")
            return

        # Rate limiting check
        if _is_rate_limited(bot, accid, msg.from_id):
            _react(bot, accid, msg.id, "⏱")
            return

        if cmd_type == "keep":
            _react(bot, accid, msg.id, "🏛️" if not (_is_dc_admin(bot, accid, msg.from_id) and _karakeep_enabled()) else "🔖")
            _start_job_or_react(bot, accid, msg.id, _do_keep,
                                (bot, accid, msg.chat_id, msg.id, msg.from_id, url),
                                user_id=msg.from_id, chat_id=msg.chat_id, heavy=True)
        elif cmd_type == "tldr":
            _start_job_or_react(bot, accid, msg.id, _do_tldr,
                                (bot, accid, msg.chat_id, msg.id, msg.from_id, url),
                                user_id=msg.from_id, chat_id=msg.chat_id)
        elif cmd_type == "download":
            _start_job_or_react(bot, accid, msg.id, _do_download,
                                (bot, accid, msg.chat_id, msg.id, msg.from_id, url),
                                user_id=msg.from_id, chat_id=msg.chat_id, heavy=True)
        else:
            if cmd_type == "webxdc":
                mode = "webxdc"
            elif cmd_type in ("previewjs", "archive"):
                mode = "archive"
            else:
                mode = "readability"
            _start_job_or_react(bot, accid, msg.id, _do_preview,
                                (bot, accid, msg.chat_id, msg.id, msg.from_id, url, mode),
                                user_id=msg.from_id, chat_id=msg.chat_id, heavy=True,
                                pool="archive" if mode == "archive" else "heavy")
        return

    # Automatic welcoming & auto-parsing of links in chats/groups
    try:
        is_private = _is_private_chat(bot, accid, msg.chat_id)
        if is_private:
            # 1. Greet user if not greeted yet
            if not database.is_greeted(msg.from_id):
                help_text = get_help_text(bot, accid, msg.from_id)
                _send(bot, accid, msg.chat_id, help_text)
                database.set_greeted(msg.from_id)

        # 2. Automatically parse URLs sent in chat (if not starting with a slash command or bot card prefix and previews enabled)
        if not text.startswith(("/", "📰", "🌐", "🤖", "📷", "💬")) and not database.is_webpreview_disabled(msg.chat_id):
            url_match = re.search(r'(https?://[^\s<>"]+)', text)
            if url_match:
                raw_url = _strip_url_trailing_junk(url_match.group(1))
                url = _clean_url_params(raw_url)
                
                # No DNS here: this is the event thread. The worker resolves, and every
                # connection is pinned to a validated address.
                if _is_internal_or_invalid_url(url, resolve=False):
                    return

                # Skip if the URL is in the exclusions
                if database.is_excluded(url):
                    return

                # Direct image link: handled on a worker, after the exclusion and rate limit checks
                if _is_image_url(url):
                    if _is_rate_limited(bot, accid, msg.from_id):
                        if is_private:
                            _react(bot, accid, msg.id, "⏱")
                        return
                    logger.info(f"Detected direct image URL in chat {msg.chat_id}: {url}")
                    _start_job(_do_direct_image, (bot, accid, msg.chat_id, url), user_id=msg.from_id, chat_id=msg.chat_id)
                    return

                # Skip if YT Bot is in the chat and this is a link handled by YT Bot
                if _is_yt_bot_in_chat(bot, accid, msg.chat_id):
                    if _is_handled_by_yt_bot(url):
                        logger.info(f"Skipping link auto-preview for {url} since YT Bot is present and handles it.")
                        return
                    # Check if this is a known Invidious domain
                    domain = urllib.parse.urlparse(url).netloc.lower()
                    is_invidious = False
                    try:
                        if database.get_config(f"invidious_domain_{domain}") == "1":
                            is_invidious = True
                    except Exception:
                        pass
                    
                    if is_invidious:
                        video_id = _extract_youtube_id_from_invidious(url)
                        if video_id:
                            yt_link = f"https://youtu.be/{video_id}"
                            logger.info(f"Detected known Invidious URL {url} in chat with YT Bot. Forwarding: {yt_link}")
                            _send(bot, accid, msg.chat_id, yt_link)
                            return
                    
                # Skip if TG Bridge is in the chat and this is a specific Telegram post
                if _is_telegram_post_url(url) and _is_tg_bridge_in_chat(bot, accid, msg.chat_id):
                    logger.info(f"Skipping link auto-preview for {url} since TG Bridge is present and handles it.")
                    return

                # Rate limiting check
                if _is_rate_limited(bot, accid, msg.from_id):
                    if is_private:
                        _react(bot, accid, msg.id, "⏱")
                    return
                
                # Run link preview generation in a background thread, within the global limits
                _start_job(_do_group_link_preview, (bot, accid, msg.chat_id, msg.from_id, url),
                           user_id=msg.from_id, chat_id=msg.chat_id)
    except Exception as e:
        logger.error(f"Chat processing error: {e}")


def ensure_configured_account(bot, args) -> None:
    """On `serve` without a configured account, let the core create one on a relay it picks.

    init_transports (core 2.62+) with no QR code probes the core's built-in chatmail relay list,
    configures the fastest one and later adds further relays in the background, so a new bot needs
    no `init` step. An explicit `bot.py init <addr|DCACCOUNT:...>` still works and takes precedence."""
    if getattr(getattr(args, "cmd", None), "__name__", "") != "_serve_cmd":
        return
    accids = [args.account] if getattr(args, "account", None) else bot.rpc.get_all_account_ids()
    if any(bot.rpc.is_configured(a) for a in accids):
        return
    accid = accids[0] if accids else bot.rpc.add_account()
    bot.logger.info("No configured account: creating one on a chatmail relay chosen by the core...")
    try:
        bot.rpc.set_config(accid, "bot", "1")
        bot.rpc.init_transports(accid, None)
        addr = dc_fingerprint.get_self_addr(bot.rpc, accid)
        bot.logger.info(f"Account created: {addr}")
    except Exception as e:
        # serve then exits with "no configured accounts" and the container restart retries
        bot.logger.error(f"Automatic account creation failed: {e}")


@dc_cli.on_init
def on_init(bot, args):
    global dc_bot_instance, dc_accid
    bot.logger.info(f"Initializing WebPreview Bot v{VERSION}...")
    ensure_configured_account(bot, args)
    dc_bot_instance = bot
    
    accounts = bot.rpc.get_all_account_ids()
    if accounts:
        dc_accid = accounts[0]
        bot_name = os.environ.get("DISPLAY_NAME")
        if not bot_name and os.path.exists("/data/options.json"):
            try:
                with open("/data/options.json", "r", encoding="utf-8") as f:
                    opts = json.load(f)
                    bot_name = opts.get("display_name", "").strip()
            except Exception:
                pass
        if not bot_name:
            bot_name = "WebPreview Bot"
        bot.rpc.set_config(dc_accid, "displayname", bot_name)

        status_text = os.environ.get("STATUS_TEXT")
        if not status_text and os.path.exists("/data/options.json"):
            try:
                with open("/data/options.json", "r", encoding="utf-8") as f:
                    opts = json.load(f)
                    status_text = opts.get("status_text", "").strip()
            except Exception:
                pass
        if not status_text:
            status_text = "I generate single-file HTML web previews in chats and groups.\n\nSend: /preview <url> or /archive <url>, or send /help for commands."
        bot.rpc.set_config(dc_accid, "selfstatus", status_text)
        
        # Configure storage and auto-cleanup
        delete_after = os.environ.get("DELETE_DEVICE_AFTER", "3600")
        # Attachments over 64 KB are not downloaded automatically. Not 1 byte: the core then also defers
        # every plain text message (commands, links) to a one-by-one "download later", which delays replies.
        download_limit = os.environ.get("DOWNLOAD_LIMIT", "65536")
        bot.rpc.set_config(dc_accid, "delete_device_after", delete_after)
        bot.rpc.set_config(dc_accid, "download_limit", download_limit)
        bot.logger.info(f"Storage settings configured: delete_device_after={delete_after}s, download_limit={download_limit} bytes")
        
        # Set icon if exists
        try:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            for icon_name in ["icon.png", os.path.join("data", "icon.png")]:
                icon_path = os.path.join(base_dir, icon_name)
                if os.path.exists(icon_path):
                    bot.rpc.set_config(dc_accid, "selfavatar", icon_path)
                    break
        except Exception as e:
            bot.logger.warning(f"Could not set avatar: {e}")

def setup_custom_command_parser(bot, allowed_prefixes):
    original_parse_command = bot._parse_command

    def custom_parse_command(accid: int, event) -> None:
        text = event.msg.text
        if not text:
            original_parse_command(accid, event)
            return

        parts = text.split(maxsplit=1)
        cmd = parts[0]
        
        if "@" in cmd:
            cmd_name, suffix = cmd.split("@", 1)
            suffix_lower = suffix.lower()
            
            if suffix_lower:
                try:
                    self_address = bot.rpc.get_contact(accid, 1).address.lower()
                except Exception:
                    self_address = ""
                
                matched = False
                for p in allowed_prefixes:
                    if suffix_lower.startswith(p.lower()) or p.lower().startswith(suffix_lower):
                        matched = True
                        break
                if not matched and self_address and suffix_lower == self_address:
                    matched = True
                
                if matched:
                    new_text = cmd_name
                    if len(parts) > 1:
                        new_text += " " + parts[1]
                    
                    original_text = event.msg.text
                    event.msg["text"] = new_text
                    try:
                        original_parse_command(accid, event)
                    finally:
                        event.msg["text"] = original_text
                else:
                    event.command = ""
                    event.payload = ""
            else:
                original_parse_command(accid, event)
        else:
            original_parse_command(accid, event)
            
            # /help is not suppressed: plain /help in a group is answered privately (see help_command)
            if event.command == "/stats":
                try:
                    chat = bot.rpc.get_chat(accid, event.msg.chat_id)
                    is_group = getattr(chat, "chat_type", "Single") != "Single"
                except Exception:
                    is_group = False
                
                if is_group:
                    try:
                        contacts = bot.rpc.get_chat_contacts(accid, event.msg.chat_id)
                        bot_count = 0
                        for contact_id in contacts:
                            if contact_id == 1:
                                bot_count += 1
                                continue
                            c = bot.rpc.get_contact(accid, contact_id)
                            if getattr(c, "is_bot", False):
                                bot_count += 1
                                if bot_count > 1:
                                    break
                        if bot_count > 1:
                            event.command = ""
                            event.payload = ""
                    except Exception:
                        pass

    bot._parse_command = custom_parse_command


@dc_cli.on_start
def on_start(bot, args):
    global dc_bot_instance, dc_accid
    setup_custom_command_parser(bot, ["web", "wp"])
    dc_bot_instance = bot
    
    accounts = bot.rpc.get_all_account_ids()
    if not accounts:
        logger.error("No accounts found.")
        return
        
    accid = accounts[0]
    dc_accid = accid
    
    logger.info(f"WebPreview bot v{VERSION} started with accid {accid}.")
    
    allowed_bots_env = os.environ.get("ALLOWED_BOT_EMAILS", "")
    allowed_bots = [e.strip().lower() for e in allowed_bots_env.split(",") if e.strip()]
    if allowed_bots:
        logger.info(f"Whitelisted bot emails: {', '.join(allowed_bots)}")
    else:
        logger.info("No whitelisted bot emails configured (other bots will be ignored).")
    
    # Show configured admin and transports
    admin_email = database.get_config("admin_dc_email")
    admin_fp = database.get_admin_fingerprint()
    if admin_email and admin_fp:
        print(f"Bot Administrator: {admin_email} ({admin_fp[-8:].upper()})")
    _announce_admin_claim()
    
    try:
        transports = bot.rpc.list_transports(accid)
        print("\n" + "=" * 50)
        print("Configured Bot Transports (Relays):")
        for t in transports:
            a = t.get('addr', '') if isinstance(t, dict) else getattr(t, 'addr', '')
            print(f" - {a}")
    except Exception:
        pass

    try:
        import io
        try:
            import qrcode
        except ImportError:
            qrcode = None

        qrdata = bot.rpc.get_chat_securejoin_qr_code(accid, None)
        print("\nTo add this bot, scan the QR code or copy the link:\n")
        if qrcode:
            qr = qrcode.QRCode(version=1, box_size=1, border=2)
            qr.add_data(qrdata)
            qr.make(fit=True)
            f = io.StringIO()
            qr.print_ascii(out=f)
            print(f.getvalue())
        print(qrdata)
        print("\n" + "=" * 50 + "\n")
    except Exception as e:
        bot.logger.error(f"Failed to generate QR code: {e}")

    # Start background cache cleaning task
    t = threading.Thread(target=_cache_cleaner_loop, daemon=True)
    t.start()

# ── Cache Cleanup background task ──

TEMP_DIR_PREFIXES = ("image_webp_", "image_orig_", "webdownload_", "webpreview_")


def _prune_temp_dirs(max_age: float = 3600.0) -> int:
    """Remove leftover work directories of crashed or abandoned jobs from the temp dir."""
    removed = 0
    base = tempfile.gettempdir()
    now = time.time()
    try:
        with os.scandir(base) as it:
            for e in it:
                if e.is_dir(follow_symlinks=False) and e.name.startswith(TEMP_DIR_PREFIXES):
                    try:
                        if now - e.stat(follow_symlinks=False).st_mtime > max_age:
                            shutil.rmtree(e.path, ignore_errors=True)
                            removed += 1
                    except OSError:
                        pass
    except OSError:
        pass
    return removed


def _prune_cache_dir(now: float | None = None) -> tuple[int, int]:
    """Delete cache files older than CACHE_MAX_AGE, then the oldest ones while the cache is over
    80% of CACHE_MAX_BYTES. One directory scan. Returns (files removed, bytes left)."""
    now = time.time() if now is None else now
    entries = []
    removed = 0
    try:
        with os.scandir(CACHE_DIR) as it:
            for e in it:
                try:
                    if not e.is_file(follow_symlinks=False):
                        continue
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if now - st.st_mtime > CACHE_MAX_AGE:
                    try:
                        os.remove(e.path)
                        removed += 1
                    except OSError:
                        pass
                else:
                    entries.append((st.st_mtime, st.st_size, e.path))
    except OSError:
        return 0, 0
    total = sum(sz for _, sz, _ in entries)
    if total > CACHE_MAX_BYTES:
        target = int(CACHE_MAX_BYTES * 0.8)
        for _mt, sz, path in sorted(entries):
            if total <= target:
                break
            try:
                os.remove(path)
                removed += 1
                total -= sz
            except OSError:
                pass
    return removed, total


def _cache_cleaner_loop():
    """Hourly: expire cache rows and files, enforce the cache size cap, prune old table rows and temp dirs."""
    logger.info("Cache cleaner thread started.")
    while True:
        try:
            # Clear expired cache entries from the database
            database.clear_expired_cache(CACHE_MAX_AGE)
            # Prune old preview stats, API logs, url hashes (retention 30 days) and flush buffered stats
            database.cleanup_old_records(retention_days=30)
            database.flush_transport_stats()

            removed, left = _prune_cache_dir()
            if removed:
                logger.info(f"Cache cleaner removed {removed} files, {_format_size(left)} left")
            tmp_removed = _prune_temp_dirs()
            if tmp_removed:
                logger.info(f"Cache cleaner removed {tmp_removed} stale temp directories")
        except Exception as e:
            logger.error(f"Error in cache cleaner loop: {e}")
            
        time.sleep(3600)

if __name__ == "__main__":
    import sys
    
    # Handle 'init transport' CLI command exactly like YT Bot
    if len(sys.argv) > 2 and sys.argv[1] == "init" and sys.argv[2] == "transport":
        if len(sys.argv) < 5:
            print("Usage: python bot.py init transport <email> <password>")
            sys.exit(1)
            
        addr, password = sys.argv[3], sys.argv[4]
        
        from deltachat2 import Rpc, IOTransport
        from appdirs import user_config_dir
        
        config_dir = user_config_dir("webpreview")
        accounts_dir = os.path.join(config_dir, "accounts")
        
        try:
            with IOTransport(accounts_dir=accounts_dir) as trans:
                rpc = Rpc(trans)
                accids = rpc.get_all_account_ids()
                if not accids:
                    print("Error: No accounts configured. Run 'python bot.py init addr password' first.")
                    sys.exit(1)
                    
                rpc.add_or_update_transport(accids[0], {"addr": addr, "password": password})
                print(f"Success: Backup transport {addr} added.")
        except Exception as e:
            print(f"Error adding transport: {e}")
            sys.exit(1)
        sys.exit(0)

    if len(sys.argv) == 1:
        sys.argv.append("serve")
    dc_cli.start()
