"""4PDA lofi forum MCP server.

Cloudflare blocks plain HTTP clients; impit (Chrome TLS fingerprint) clears it.
The lofi entry moved off `?index.html` — see README for the live URL format.

Rate limiting: 4PDA fronts lofi with Cloudflare. The lofi endpoint is uncached,
so each request hits origin and Cloudflare rate-limits it. When the limit trips
the server returns HTTP 429 with a ``Retry-After`` header (seconds) — that is
the authoritative "when can I ask again" signal. We layer a lightweight
throttle on top so we rarely hit 429: a minimum interval between requests and a
process-wide cooldown recorded from any 429 we do see. A 429 is *not* raised;
the tool returns a structured ``rate_limited`` payload so the agent can wait and
retry instead of hammering a blocked endpoint.

Proxy: an optional proxy comes from ``FOURPDA_PROXY`` and is used for every
upstream request. There is no direct fallback: if the configured proxy is
unreachable, the request fails.
"""
from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime, timezone
from html import unescape
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import impit

BASE = "https://4pda.to/forum"
LOFI = f"{BASE}/lofiversion/index.php"
FULL_IDX = f"{BASE}/index.php?act=idx"

# Step between lofi topic pages (posts per page).
PAGE_STEP = 20

# --- rate limiting -----------------------------------------------------------
# Cloudflare rate-limits the uncached lofi endpoint. No public quota is
# published, so we stay conservative: enforce a minimum gap between requests
# (env FOURPDA_MIN_INTERVAL, default 1.0s) and honour any 429's Retry-After.
# Cap the cooldown at one hour so a pathological Retry-After can't freeze the
# server process indefinitely.
MIN_INTERVAL = float(os.environ.get("FOURPDA_MIN_INTERVAL", "2.0"))
MAX_COOLDOWN = 3600  # seconds; cap a hostile/anomalous Retry-After

# --- proxy -------------------------------------------------------------------
# FOURPDA_PROXY is used for every upstream request when set. There is no
# per-call override and no direct fallback: if the proxy is unreachable the
# request fails.
PROXY = os.environ.get("FOURPDA_PROXY", "").strip() or None

# Transport errors that mean the configured proxy could not be reached or
# stopped responding. A response from the upstream itself is handled separately.
PROXY_ERRORS = (impit.ProxyError, impit.ConnectError, impit.TimeoutException)

_client: impit.Client | None = None
_lock = threading.Lock()
_last_request_ts: float = 0.0
_cooldown_until: float = 0.0  # epoch seconds; 0 = no active cooldown


def redact_proxy(proxy: str) -> str:
    """Hide credentials embedded in a proxy URL before showing it to users."""
    try:
        candidate = proxy if "://" in proxy else "//" + proxy
        parts = urlsplit(candidate)
        if parts.username is None and parts.password is None:
            return proxy
        host = parts.hostname or ""
        if parts.port is not None:
            host = f"{host}:{parts.port}"
        return urlunsplit(
            (parts.scheme, f"***@{host}", parts.path, parts.query, parts.fragment)
        )
    except ValueError:
        return "<invalid proxy URL>"


def client() -> impit.Client:
    global _client
    if _client is None:
        _client = impit.Client(
            browser="chrome",
            follow_redirects=True,
            timeout=45,
            proxy=PROXY,
        )
    return _client


class RateLimited(Exception):
    """Raised when the upstream 429'd us; carries retry-after seconds."""

    def __init__(self, retry_after: int, url: str):
        self.retry_after = retry_after
        self.url = url
        super().__init__(f"4PDA rate-limited; retry in {retry_after}s")


class ProxyUnavailable(RuntimeError):
    """Raised when the configured proxy is unreachable."""

    def __init__(self, proxy: str, url: str, cause: BaseException):
        self.proxy = proxy
        self.url = url
        self.cause = cause
        super().__init__(
            f"proxy {redact_proxy(proxy)} unreachable for {url}: {cause}"
        )


def rate_limited_until() -> float:
    """Epoch seconds until which requests should not be attempted (0 = free)."""
    return _cooldown_until


def cooldown_payload(retry_after: int) -> dict:
    """Structured payload a tool returns when the upstream is rate-limited."""
    retry_at = datetime.fromtimestamp(time.time() + retry_after, tz=timezone.utc)
    return {
        "rate_limited": True,
        "retry_after_seconds": retry_after,
        "retry_at_utc": retry_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "hint": f"4PDA is rate-limiting requests. Retry after {retry_after}s.",
    }


def _q(url: str) -> str:
    """Fetch a URL with throttling. Raises RateLimited on HTTP 429.

    Enforces a minimum interval between requests and refuses to send while a
    429 cooldown is active (returning the cached cooldown as a RateLimited so
    the caller surfaces it without burning a request).

    When FOURPDA_PROXY is set, every request goes through that proxy. There is
    no direct fallback: proxy transport errors are raised as ProxyUnavailable.
    """
    global _last_request_ts, _cooldown_until
    with _lock:
        now = time.time()
        # If we're in a known cooldown, don't even ask the server.
        if _cooldown_until > now:
            remaining = int(_cooldown_until - now)
            raise RateLimited(max(remaining, 1), url)
        # Minimum interval between requests (proactive throttle).
        wait = MIN_INTERVAL - (now - _last_request_ts)
        if wait > 0:
            time.sleep(wait)
        _last_request_ts = time.time()

    try:
        r = client().get(url)
    except PROXY_ERRORS as exc:
        if PROXY is None:
            raise
        raise ProxyUnavailable(PROXY, url, exc) from exc

    if r.status_code == 429:
        # Retry-After is authoritative; default to a sane fallback if absent.
        try:
            retry_after = int(r.headers.get("retry-after", "60"))
        except ValueError:
            retry_after = 60
        retry_after = min(max(retry_after, 1), MAX_COOLDOWN)
        with _lock:
            _cooldown_until = time.time() + retry_after
        raise RateLimited(retry_after, url)

    if r.status_code != 200:
        raise RuntimeError(f"4PDA returned {r.status_code} for {url}")
    return r.text


def _strip(text: str) -> str:
    return unescape(text).strip()


# --- link rewriting: push full-version links onto their lofi equivalent ---------
def rewrite_links(html: str) -> str:
    """Rewrite full-version links inside post HTML to lofi where possible.

    showforum=X -> lofi ?fX.html ; showtopic=X -> lofi ?tX.html (page 1, drops
    view= hints which have no lofi equivalent). showuser= / act= left as-is.
    """
    def fix_href(m: re.Match[str]) -> str:
        quote = m.group(1)
        url = m.group(2)
        parts = urlsplit(url)
        if parts.netloc and "4pda.to" not in parts.netloc:
            return m.group(0)
        if "lofiversion" in parts.path:
            return m.group(0)  # already lofi
        qs = parse_qsl(parts.query, keep_blank_values=True)
        if not qs:
            return m.group(0)
        out: list[tuple[str, str]] = []
        rewrote = False
        for k, v in qs:
            if k == "showforum":
                rewrote = True
                out = [("f" + v + ".html", "")]  # lofi uses f{N}.html pseudo-path
                break
            if k == "showtopic":
                rewrote = True
                out = [("t" + v + ".html", "")]
                break
            out.append((k, v))
        if not rewrote:
            return m.group(0)
        # Build a lofi URL: path = lofiversion/index.php, query = "fN.html" / "tN.html"
        new_query = out[0][0]
        # preserve extra params after the first lofi token (rare)
        for k, v in out[1:]:
            new_query += "&" + urlencode([(k, v)])
        new = urlunsplit(("https", "4pda.to", "/forum/lofiversion/index.php", new_query, ""))
        return f'href={quote}{new}{quote}'

    return re.sub(r'href=(["\'])([^"\']+)\1', fix_href, html)


# --- parsers -------------------------------------------------------------------

def parse_categories() -> list[dict]:
    """Top-level categories from the full index (lofi has no root listing)."""
    html = _q(FULL_IDX)
    out: list[dict] = []
    seen: set[int] = set()
    for fid, name in re.findall(
        r'<div class="cat_name"[^>]*>.*?<a href="https://4pda\.to/forum/index\.php\?showforum=(\d+)"[^>]*>([^<]+)</a>',
        html, re.S,
    ):
        n = int(fid)
        if n in seen:
            continue
        seen.add(n)
        out.append({"id": n, "name": _strip(name), "is_category": True})
    return out


def parse_forum(forum_id: int) -> dict:
    """A lofi forum page: subforums (flat) + topics (flat)."""
    html = _q(f"{LOFI}?f{forum_id}.html=")
    # subforums: forumwrap > li > a.f{N}.html (+ optional span.desc count)
    subforums: list[dict] = []
    for m in re.finditer(
        r'<li><a href="https://4pda\.to/forum/lofiversion/index\.php\?f(\d+)\.html">([^<]+)</a>'
        r'(?:\s*<span class="desc">([^<]*)</span>)?',
        html,
    ):
        subforums.append({
            "id": int(m.group(1)),
            "name": _strip(m.group(2)),
            "posts_hint": _strip(m.group(3)) if m.group(3) else None,
        })

    # topics live in <div class="topicwrap"><ol>...</ol>; parse that block only.
    tw = re.search(r'<div class="topicwrap"><ol>(.*?)</ol>', html, re.S)
    topics: list[dict] = []
    if tw:
        for li in re.findall(r"<li>(.*?)</li>", tw.group(1), re.S):
            tm = re.search(
                r'href="https://4pda\.to/forum/lofiversion/index\.php\?t(\d+)\.html">([^<]+)</a>'
                r'(?:\s*<span class="desc">([^<]*)</span>)?',
                li,
            )
            if not tm:
                continue
            replies = None
            if tm.group(3):
                rm = re.search(r"(\d+)", tm.group(3))
                replies = int(rm.group(1)) if rm else None
            topics.append({
                "id": int(tm.group(1)),
                "title": _strip(tm.group(2)),
                "replies": replies,
                "is_important": "(!)" in li,
            })

    # pagination of the topic list (rare); lofi shows offset links f{N}-{st}.html
    pages = set(re.findall(r'\?f%d-(\d+)\.html' % forum_id, html))
    return {
        "forum_id": forum_id,
        "subforums": subforums,
        "topics": topics,
        "topic_page_count": len(pages) + 1 if pages else 1,
    }


def parse_topic(topic_id: int, page: int = 1) -> dict:
    """A lofi topic page: posts + pagination. Drops the pinned header on page>=2."""
    offset = 0 if page <= 1 else (page - 1) * PAGE_STEP
    url = f"{LOFI}?t{topic_id}.html=" if offset == 0 else f"{LOFI}?t{topic_id}-{offset}.html"
    html = _q(url)

    # Split on the post delimiter; each chunk holds one posttopbar+postcontent pair.
    chunks = html.split('<div class="postwrapper">')[1:]
    posts: list[dict] = []
    for ch in chunks:
        author = re.search(r'class="postname">([^<]+)</div>', ch)
        date = re.search(r'class="postdate">([^<]+)</div>', ch)
        # postcontent div closes with </div></div> (inner wrapper + content)
        content = re.search(r'<div class="postcontent">(.*?)</div>\s*</div>', ch, re.S)
        if not (author and content):
            continue
        posts.append({
            "author": _strip(author.group(1)),
            "date": _strip(date.group(1)) if date else None,
            "html": rewrite_links(content.group(1)).strip(),
        })

    # The pinned header (first post of the topic) repeats on every page; drop it on page>=2.
    if page >= 2 and posts:
        posts = posts[1:]

    # total pages: page-nav links use t{topic_id}-{offset}.html, offset = posts per page
    offsets = {int(x) for x in re.findall(r'\?t%d-(\d+)\.html' % topic_id, html)}
    max_off = max(offsets) if offsets else 0
    page_count = max_off // PAGE_STEP + 1 if max_off else 1

    return {
        "topic_id": topic_id,
        "page": page,
        "page_count": page_count,
        "posts": posts,
    }
