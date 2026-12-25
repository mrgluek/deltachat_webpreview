"""X/Twitter posts read through the FxEmbed API (https://github.com/FxEmbed/FxEmbed).

This module only recognises post links and turns the API's JSON into text; it fetches nothing (bot.py
does). The whole answer is untrusted: every value is checked for its type, control and direction
characters are removed, texts and lists are cut to fixed sizes, and picture addresses must be plain
http(s) URLs (they are fetched with the same address checks as any other picture).

A post is cached as one string in the preview cache: MARK, the text, MARK, the picture addresses of
the reader page, one per line. The text never contains MARK, so the two parts cannot be confused.
"""
import html
import math
import re
import urllib.parse

import netsafe

_HOSTS = ("x.com", "twitter.com", "fxtwitter.com", "fixupx.com")
_PATH = re.compile(r"^/(?:i/web|[A-Za-z0-9_]{1,20})/status(?:es)?/([0-9]{2,20})(?:/|$)")

MARK = "\x1e"

MAX_TEXT = 4000            # characters of the post's own text
MAX_QUOTE_TEXT = 1000      # of the quoted post
MAX_NAME = 80
MAX_POLL_CHOICES = 4       # X allows four
MAX_CHOICE_LABEL = 80
MAX_PHOTOS = 4             # per post; X allows four
MAX_PICTURES = 8           # reader page: post and quoted post together
MAX_URL = 2000

# Everything below space except the line break, DEL, C1 controls, direction marks and overrides,
# line/paragraph separators and lone surrogates (JSON can carry them, UTF-8 cannot)
_UNSAFE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069\ud800-\udfff]")
# A word that Delta Chat would turn into a tappable bot command
_COMMAND = re.compile(r"(?<!\S)/(?=[A-Za-z])")
_HANDLE = re.compile(r"[A-Za-z0-9_]{1,20}\Z")


def post_id(url: str) -> str | None:
    """The post's numeric ID if url is a link to one X/Twitter post (or its fxtwitter/fixupx form)."""
    host = netsafe.url_host(url or "")
    if not host or host.removeprefix("www.").removeprefix("mobile.") not in _HOSTS:
        return None
    match = _PATH.match(urllib.parse.urlsplit(url.strip()).path)
    return match.group(1) if match else None


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _text(value, limit: int, one_line: bool = False) -> str:
    """Untrusted text made safe for a chat message: no control characters, [ and ] become ( and ) so
    it cannot form a link with a hidden address, no tappable /commands, at most `limit` characters."""
    if not isinstance(value, str):
        return ""
    text = value[:limit * 2].replace("\r\n", "\n").replace("\u2028", "\n")
    text = _UNSAFE.sub(" ", text).replace("[", "(").replace("]", ")")
    if one_line:
        text = " ".join(text.split())
    else:
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in text.split("\n"))).strip()
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return _COMMAND.sub("\u2060/", text)


def _number(value, high: float = 1e12) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= high or not math.isfinite(value):
        return None
    return value


def _picture_url(value) -> str | None:
    if not isinstance(value, str) or len(value) > MAX_URL:
        return None
    if _UNSAFE.search(value) or any(c in value for c in " \n\"<>\\") or not netsafe.url_host(value):
        return None
    # X serves the original upload (often 4096 px) by default; the bot keeps 800 px
    if value.startswith("https://pbs.twimg.com/media/") and value.endswith("?name=orig"):
        value = value[:-len("orig")] + "medium"
    return value


def _author(status: dict) -> str:
    author = _dict(status.get("author"))
    handle = author.get("screen_name")
    handle = handle if isinstance(handle, str) and _HANDLE.match(handle) else ""
    name = _text(author.get("name"), MAX_NAME, one_line=True).lstrip("📝 ")  # 📝 marks a file in the cache
    if handle:
        return f"{name} (@{handle})" if name else f"@{handle}"
    return name or "Unknown author"


def _body(status: dict, limit: int) -> str:
    """The text of a post; for an X article, its title and opening."""
    parts = [_text(status.get("text"), limit)]
    article = _dict(status.get("article"))
    title = _text(article.get("title"), 200, one_line=True)
    if title:
        parts.append(f"📰 {title}")
        parts.append(_text(article.get("preview_text"), min(limit, 500)))
    return "\n\n".join(p for p in parts if p)


def _media(status: dict) -> tuple[list[str], list[str], str | None]:
    """(note lines, reader page pictures, card picture) of one post."""
    media = _dict(status.get("media"))
    items = [_dict(m) for m in _list(media.get("all"))[:MAX_PHOTOS]]
    notes, pictures, photos, previews = [], [], [], []
    for item in items:
        kind = item.get("type")
        if kind == "photo":
            url = _picture_url(item.get("url"))
            if url:
                photos.append(url)
                pictures.append(url)
        elif kind in ("video", "gif"):
            seconds = _number(item.get("duration"), 1e6)
            if kind == "gif":
                notes.append("🎞 GIF")
            elif seconds:
                minutes, rest = divmod(int(round(seconds)), 60)
                notes.append(f"🎬 Video {minutes}:{rest:02d}")
            else:
                notes.append("🎬 Video")
            url = _picture_url(item.get("thumbnail_url"))
            if url:
                previews.append(url)
                pictures.append(url)
    if len(photos) > 1:
        notes.insert(0, f"🖼 {len(photos)} photos")
    cover = _picture_url(_dict(_dict(_dict(status.get("article")).get("cover_media")).get("media_info")).get("original_img_url"))
    if cover:
        pictures.append(cover)
    # Several photos: the service's ready-made collage shows all of them in the one picture of a card
    collage = _picture_url(_dict(_dict(media.get("mosaic")).get("formats")).get("jpeg")) if len(photos) > 1 else None
    card = collage or next(iter(photos + previews), None) or cover
    return notes, pictures, card


def _poll(status: dict) -> str:
    poll = _dict(status.get("poll"))
    lines = []
    for choice in _list(poll.get("choices"))[:MAX_POLL_CHOICES]:
        choice = _dict(choice)
        label = _text(choice.get("label"), MAX_CHOICE_LABEL, one_line=True)
        if not label:
            continue
        percentage = _number(choice.get("percentage"), 100)
        lines.append(f"• {label}: {percentage:g}%" if percentage is not None else f"• {label}")
    if not lines:
        return ""
    head = ["📊 Poll"]
    votes = _number(poll.get("total_votes"))
    if votes is not None:
        head.append(f"{int(votes):,} votes")
    left = _text(poll.get("time_left_en"), 40, one_line=True)
    if left:
        head.append(left)
    return "\n".join([" · ".join(head)] + lines)


def _quote(status: dict) -> tuple[str, list[str], str | None]:
    """(text block, pictures, card picture) of the quoted post."""
    quote = status.get("quote")
    if not isinstance(quote, dict):
        return "", [], None
    if quote.get("type") != "status":
        return "💬 The quoted post is unavailable", [], None
    notes, pictures, card = _media(quote)
    lines = [f"💬 Quoting {_author(quote)}:", _body(quote, MAX_QUOTE_TEXT), _poll(quote)] + notes
    return "\n".join(line for line in lines if line), pictures, card


def post_card(data) -> tuple[str, str | None, str] | None:
    """(title, card picture URL, cache string) from the answer to GET /2/status/<id>; None if the
    answer holds no post (deleted, private, an error, or not the expected shape)."""
    data = _dict(data)
    status = _dict(data.get("status"))
    if data.get("code") != 200 or status.get("type") != "status" or not isinstance(status.get("author"), dict):
        return None
    author = _author(status)
    text = _body(status, MAX_TEXT)
    notes, pictures, card = _media(status)
    quote, quote_pictures, quote_card = _quote(status)
    if status.get("possibly_sensitive") is True:
        notes.append("⚠️ Marked as sensitive on X")

    blocks = [author, text, _poll(status), quote, "\n".join(notes)]
    body = "\n\n".join(block for block in blocks if block)
    pictures = list(dict.fromkeys(pictures + quote_pictures))[:MAX_PICTURES]
    excerpt = " ".join(text.split())
    if len(excerpt) > 120:
        excerpt = excerpt[:119].rstrip() + "…"
    title = f"{author} on X: {excerpt}" if excerpt else f"{author} on X"
    return title, card or quote_card, MARK + body + MARK + "\n".join(pictures)


def split_cached(cached: str | None) -> tuple[str, list[str]] | None:
    """(text, pictures) of a cached post; None for any other cached page text."""
    if not cached or not cached.startswith(MARK):
        return None
    body, separator, pictures = cached[len(MARK):].partition(MARK)
    if not separator:
        return None
    return body, [p for p in pictures.split("\n") if p]


def reader_html(body: str, pictures: list[str]) -> str:
    """The post as the content of the reader page. The bot inlines the pictures afterwards."""
    parts = ["<p>{}</p>".format(html.escape(p).replace("\n", "<br/>")) for p in body.split("\n\n") if p]
    parts += [f'<p><img src="{html.escape(url, quote=True)}" alt=""/></p>' for url in pictures]
    return "\n".join(parts)
