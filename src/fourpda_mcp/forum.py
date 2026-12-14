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

Links inside post bodies are rewritten to compact internal refs such as
``4pda://post/123``, ``4pda://topic/123?page=2`` and ``4pda://forum/123``.
``resolve_url`` accepts those refs as well as ordinary 4PDA URLs.
"""
from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qsl, urlsplit, urlunsplit

import impit

BASE = "https://4pda.to/forum"
LOFI = f"{BASE}/lofiversion/index.php"
FULL_IDX = f"{BASE}/index.php?act=idx"

# Step between lofi topic pages (posts per page).
PAGE_STEP = 20
# Step between lofi forum pages (topics per page).
FORUM_PAGE_STEP = 150

# --- rate limiting -----------------------------------------------------------
# Cloudflare rate-limits the uncached lofi endpoint. No public quota is
# published, so we stay conservative: enforce a minimum gap between requests
# (env FOURPDA_MIN_INTERVAL, default 2.0s) and honour any 429's Retry-After.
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


class NotFound(Exception):
    """Raised when a requested 4PDA object cannot be found or parsed."""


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


def _fetch(url: str) -> impit.Response:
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
    return r


def _q(url: str) -> str:
    """Fetch a URL with throttling and return its text body."""
    return _fetch(url).text


def _strip(text: str) -> str:
    return unescape(text).strip()


_DATE_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{2}),\s*(\d{2}):(\d{2})")


def _date_iso(value: str | None) -> str | None:
    """Convert 4PDA's DD.MM.YY, HH:MM site-local date to a naive ISO string."""
    if not value:
        return None
    m = _DATE_RE.search(value)
    if not m:
        return None
    day, month, year, hour, minute = (int(part) for part in m.groups())
    return f"20{year:02d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:00"


# --- internal refs and link rewriting ------------------------------------------
_REF_KINDS = ("post", "topic", "forum", "user")


def _page_param(query: str) -> int | None:
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key == "page" and value.isdigit():
            return max(int(value), 1)
    return None


def _ref_uri(ref: dict) -> str:
    uri = f"4pda://{ref['kind']}/{ref['id']}"
    page = ref.get("page")
    if page is not None and page > 1 and ref["kind"] in ("topic", "forum"):
        uri += f"?page={page}"
    return uri


def _parse_ref(value: str) -> dict | None:
    """Parse a 4PDA URL or a 4pda:// ref into {kind, id, page?}."""
    if not isinstance(value, str):
        return None
    value = unescape(value).strip()
    if not value or value.startswith("#"):
        return None
    if value.lower().startswith(("mailto:", "javascript:")):
        return None

    if value.lower().startswith("4pda://"):
        body = value[len("4pda://"):]
        kind, _, rest = body.partition("/")
        kind = kind.lower()
        if kind not in _REF_KINDS:
            return None
        id_part, _, query = rest.partition("?")
        m = re.search(r"(\d+)", id_part)
        if not m:
            return None
        ref = {"kind": kind, "id": int(m.group(1))}
        page = _page_param(query)
        if page is not None:
            ref["page"] = page
        return ref

    if value.startswith("//"):
        value = "https:" + value
    elif "://" not in value:
        if value.startswith("/"):
            value = "https://4pda.to" + value
        elif value.startswith("?"):
            value = f"{BASE}/index.php{value}"
        elif value.startswith(("4pda.to/", "4pda.ru/", "www.4pda.to/", "www.4pda.ru/")):
            value = "https://" + value
        else:
            value = f"{BASE}/{value}"

    parts = urlsplit(value)
    host = parts.netloc.lower()
    if host and "4pda.to" not in host and "4pda.ru" not in host:
        return None

    # Lofi encodes t{id}.html / t{id}-{offset}.html in the query string.
    raw_query = parts.query
    m = re.fullmatch(r"t(\d+)(?:-(\d+))?\.html=?", raw_query)
    if m:
        ref = {"kind": "topic", "id": int(m.group(1))}
        if m.group(2):
            ref["page"] = int(m.group(2)) // PAGE_STEP + 1
        return ref
    m = re.fullmatch(r"f(\d+)(?:-(\d+))?\.html=?", raw_query)
    if m:
        ref = {"kind": "forum", "id": int(m.group(1))}
        if m.group(2):
            ref["page"] = int(m.group(2)) // FORUM_PAGE_STEP + 1
        return ref

    params = dict(parse_qsl(raw_query, keep_blank_values=True))
    pid = params.get("pid", "")
    if params.get("act", "").lower() == "findpost" and pid.isdigit():
        return {"kind": "post", "id": int(pid)}

    showtopic = params.get("showtopic", "")
    if showtopic.isdigit():
        p = params.get("p", "")
        if p.isdigit():
            return {"kind": "post", "id": int(p)}
        ref = {"kind": "topic", "id": int(showtopic)}
        st = params.get("st", "")
        if st.isdigit():
            page = int(st) // PAGE_STEP + 1
            if page > 1:
                ref["page"] = page
        return ref

    showforum = params.get("showforum", "")
    if showforum.isdigit():
        ref = {"kind": "forum", "id": int(showforum)}
        st = params.get("st", "")
        if st.isdigit():
            page = int(st) // FORUM_PAGE_STEP + 1
            if page > 1:
                ref["page"] = page
        return ref

    showuser = params.get("showuser", "")
    if showuser.isdigit():
        return {"kind": "user", "id": int(showuser)}
    return None


def rewrite_links(html: str) -> str:
    """Turn internal 4PDA links into compact agent-usable refs.

    Post/topic/forum links become ``4pda://post/N``,
    ``4pda://topic/N?page=K`` or ``4pda://forum/N``. User links and external
    links are left as ordinary URLs; relative links are made absolute.
    """
    def fix_href(m: re.Match[str]) -> str:
        quote = m.group(1)
        raw = m.group(2)
        ref = _parse_ref(raw)
        if ref is not None and ref["kind"] in ("post", "topic", "forum"):
            return f"href={quote}{_ref_uri(ref)}{quote}"
        url = unescape(raw)
        if url.startswith("//"):
            url = "https:" + url
        elif url.startswith("/"):
            url = "https://4pda.to" + url
        if url != raw:
            return f"href={quote}{url}{quote}"
        return m.group(0)

    return re.sub(r'href=(["\'])([^"\']+)\1', fix_href, html)


def _extract_links(html: str) -> list[dict]:
    """Collect unique internal refs from already-rewritten post HTML."""
    out: list[dict] = []
    seen: set[str] = set()
    for m in re.finditer(
        r'<a\b[^>]*\bhref=(["\'])(.*?)\1[^>]*>(.*?)</a>',
        html,
        re.S | re.I,
    ):
        ref = _parse_ref(m.group(2))
        if ref is None or ref["kind"] not in ("post", "topic", "forum"):
            continue
        uri = _ref_uri(ref)
        if uri in seen:
            continue
        seen.add(uri)
        text = _strip(re.sub(r"<[^>]+>", " ", m.group(3)))
        text = re.sub(r"\s+", " ", text).strip()
        item = {"kind": ref["kind"], "id": ref["id"], "ref": uri}
        if ref.get("page") is not None:
            item["page"] = ref["page"]
        if text:
            item["text"] = text
        out.append(item)
    return out


class _TextExtractor(HTMLParser):
    _BLOCK_TAGS = {
        "p", "div", "br", "li", "tr", "table", "thead", "tbody",
        "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._links: list[list] = []

    def _emit(self, text: str) -> None:
        if self._links:
            self._links[-1][1].append(text)
        else:
            self.parts.append(text)

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip += 1
            return
        if self._skip:
            return
        if tag == "br":
            self._emit("\n")
        elif tag == "li":
            self._emit("\n- ")
        elif tag in self._BLOCK_TAGS:
            self._emit("\n")
        elif tag == "a":
            self._links.append([dict(attrs).get("href"), []])
        elif tag == "img":
            alt = dict(attrs).get("alt")
            if alt and alt not in ("Прикрепленное изображение", "Изображение"):
                self._emit(f"[{alt}]")

    def handle_startendtag(self, tag, attrs):
        if tag.lower() in ("br", "img"):
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if tag == "a" and self._links:
            href, chunks = self._links.pop()
            text = "".join(chunks).strip()
            self.parts.append(text)
            if href:
                if text and text != href:
                    self.parts.append(f" ({href})")
                elif not text:
                    self.parts.append(href)
        elif tag in self._BLOCK_TAGS:
            self._emit("\n")

    def handle_data(self, data):
        if not self._skip:
            self._emit(data)


def html_to_text(html: str) -> str:
    """Render post HTML as readable text while preserving link targets."""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    text = "".join(parser.parts).replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


_DIV_TAG_RE = re.compile(
    r'<div\b(?:[^>"\']|"[^"]*"|\'[^\']*\')*>|</div\s*>',
    re.I,
)


def _extract_div_inner(html: str, class_name: str) -> str | None:
    """Return the inner HTML of the first div whose class contains class_name."""
    start_re = re.compile(
        r'<div\b[^>]*\bclass=(["\'])[^"\']*\b'
        + re.escape(class_name)
        + r'\b[^"\']*\1[^>]*>',
        re.I,
    )
    start = start_re.search(html)
    if not start:
        return None
    depth = 0
    for tag in _DIV_TAG_RE.finditer(html, start.start()):
        if tag.group(0).lower().startswith("</div"):
            depth -= 1
            if depth == 0:
                return html[start.end():tag.start()]
        else:
            depth += 1
    return None


# --- topic metadata -------------------------------------------------------------
def _topic_title(html: str) -> str | None:
    m = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    if not m:
        return None
    title = _strip(m.group(1))
    title = re.sub(r"\s*-\s*4PDA\s*$", "", title, flags=re.I).strip()
    return title or None


def _topic_forum(html: str) -> tuple[int | None, str | None]:
    head = html.split('<div id="ipbcontent">', 1)[0]
    matches = re.findall(
        r'href="https://4pda\.to/forum/lofiversion/index\.php\?f(\d+)\.html"'
        r'[^>]*>([^<]+)</a>',
        head,
    )
    if not matches:
        return None, None
    forum_id, name = matches[-1]
    return int(forum_id), _strip(name)


def _topic_page_count(html: str, topic_id: int) -> int:
    head = html.split('<div id="ipbcontent">', 1)[0]
    offsets = {int(x) for x in re.findall(r"\?t%d-(\d+)\.html" % topic_id, head)}
    max_off = max(offsets) if offsets else 0
    return max_off // PAGE_STEP + 1 if max_off else 1


def _topic_url(topic_id: int, page: int = 1) -> str:
    offset = 0 if page <= 1 else (page - 1) * PAGE_STEP
    return (
        f"{LOFI}?t{topic_id}.html="
        if offset == 0
        else f"{LOFI}?t{topic_id}-{offset}.html"
    )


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


def parse_forum(forum_id: int, page: int = 1) -> dict:
    """A lofi forum page: subforums (flat) + topics (flat)."""
    page = max(int(page), 1)
    offset = 0 if page == 1 else (page - 1) * FORUM_PAGE_STEP
    url = (
        f"{LOFI}?f{forum_id}.html="
        if offset == 0
        else f"{LOFI}?f{forum_id}-{offset}.html"
    )
    html = _q(url)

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

    # Forum pages advance in steps of 150 topics: f{N}-{offset}.html.
    offsets = {int(x) for x in re.findall(r"\?f%d-(\d+)\.html" % forum_id, html)}
    max_off = max(offsets) if offsets else 0
    page_count = max_off // FORUM_PAGE_STEP + 1 if max_off else 1

    return {
        "forum_id": forum_id,
        "page": page,
        "page_url": url,
        "subforums": subforums,
        "topics": topics,
        "topic_page_count": page_count,
    }


def parse_topic(topic_id: int, page: int = 1) -> dict:
    """A lofi topic page: posts + pagination. Drops the pinned header on page>=2."""
    page = max(int(page), 1)
    url = _topic_url(topic_id, page)
    html = _q(url)

    # Split on the post delimiter; each chunk holds one posttopbar+postcontent pair.
    chunks = html.split('<div class="postwrapper">')[1:]
    posts: list[dict] = []
    for ch in chunks:
        author = re.search(r'class="postname">([^<]+)</div>', ch)
        date = re.search(r'class="postdate">([^<]+)</div>', ch)
        content = _extract_div_inner(ch, "postcontent")
        if not (author and content is not None):
            continue
        date_text = _strip(date.group(1)) if date else None
        posts.append({
            "author": _strip(author.group(1)),
            "date": date_text,
            "date_iso": _date_iso(date_text),
            "html": rewrite_links(content).strip(),
        })

    # The pinned header (first post of the topic) repeats on every page; drop it on page>=2.
    if page >= 2 and posts:
        posts = posts[1:]

    page_count = _topic_page_count(html, topic_id)
    forum_id, forum_name = _topic_forum(html)
    return {
        "topic_id": topic_id,
        "topic_title": _topic_title(html),
        "forum_id": forum_id,
        "forum_name": forum_name,
        "page": page,
        "page_count": page_count,
        "page_url": url,
        "next_page": page + 1 if page < page_count else None,
        "posts": posts,
    }


def parse_topic_info(topic_id: int) -> dict:
    """Topic metadata without returning the posts themselves."""
    topic = parse_topic(topic_id, 1)
    if topic["topic_title"] is None or not topic["posts"]:
        raise NotFound(f"Topic {topic_id} not found")
    first = topic["posts"][0]
    return {
        "topic_id": topic_id,
        "title": topic["topic_title"],
        "forum_id": topic["forum_id"],
        "forum_name": topic["forum_name"],
        "page_count": topic["page_count"],
        "page_url": topic["page_url"],
        "url": f"{BASE}/index.php?showtopic={topic_id}",
        "first_post": {
            "author": first.get("author"),
            "date": first.get("date"),
            "date_iso": first.get("date_iso"),
        },
    }


def parse_post(post_id: int) -> dict:
    """One post from the full version, resolved via act=findpost."""
    url = f"{BASE}/index.php?act=findpost&pid={post_id}"
    response = _fetch(url)
    html = response.text

    final = dict(parse_qsl(urlsplit(response.url).query, keep_blank_values=True))
    topic_id = (
        int(final["showtopic"]) if final.get("showtopic", "").isdigit() else None
    )
    if topic_id is None:
        m = re.search(r"showtopic=(\d+)", html)
        topic_id = int(m.group(1)) if m else None
    page = 1
    if final.get("st", "").isdigit():
        page = int(final["st"]) // PAGE_STEP + 1

    post_starts = list(re.finditer(
        r'<div\b[^>]*\bdata-post=["\']?(\d+)["\']?[^>]*>',
        html,
        re.I,
    ))
    block = None
    for i, match in enumerate(post_starts):
        if int(match.group(1)) != post_id:
            continue
        end = post_starts[i + 1].start() if i + 1 < len(post_starts) else len(html)
        block = html[match.start():end]
        break
    if block is None:
        raise NotFound(f"Post {post_id} not found")

    body = _extract_div_inner(block, "post_body")
    if body is None:
        raise NotFound(f"Post {post_id} has no readable body")
    body = rewrite_links(body)

    date_text = None
    post_number = None
    date_match = re.search(r'<span class="post_date">(.*?)</span>', block, re.S)
    if date_match:
        date_text = _strip(re.sub(r"<[^>]+>", " ", date_match.group(1)))
        date_text = re.split(r"\s*\|\s*", date_text)[0].strip() or None
        number_match = re.search(r"#(\d+)", date_match.group(1))
        if number_match:
            post_number = int(number_match.group(1))

    author = None
    author_id = None
    nick_match = re.search(
        r'class="post_nick".*?href="[^"]*showuser=(\d+)"[^>]*>([^<]+)',
        block,
        re.S,
    )
    if nick_match:
        author_id = int(nick_match.group(1))
        author = _strip(nick_match.group(2))
    else:
        nick = re.search(r'<span class="post_nick">(.*?)</span>', block, re.S)
        if nick:
            author = _strip(re.sub(r"<[^>]+>", " ", nick.group(1)))
            author = re.sub(r"\s+", " ", author).strip() or None

    permalink = (
        f"{BASE}/index.php?showtopic={topic_id}&view=findpost&p={post_id}"
        if topic_id is not None
        else url
    )
    return {
        "post_id": post_id,
        "topic_id": topic_id,
        "topic_title": _topic_title(html),
        "page": page,
        "post_number": post_number,
        "author": author,
        "author_id": author_id,
        "date": date_text,
        "date_iso": _date_iso(date_text),
        "url": permalink,
        "html": body.strip(),
        "text": html_to_text(body),
        "links": _extract_links(body),
    }


def resolve_url(value: str) -> dict:
    """Resolve a 4PDA URL or 4pda:// ref to structured data."""
    ref = _parse_ref(value)
    if ref is None:
        raise ValueError(f"Unsupported 4PDA URL or ref: {value}")

    kind = ref["kind"]
    if kind == "post":
        result = parse_post(ref["id"])
        result["type"] = "post"
        return result
    if kind == "topic":
        result = parse_topic_info(ref["id"])
        result["type"] = "topic"
        if ref.get("page") is not None:
            result["requested_page"] = ref["page"]
            if ref["page"] > 1:
                result["page_url"] = _topic_url(ref["id"], ref["page"])
        return result
    if kind == "forum":
        page = ref.get("page", 1)
        result = parse_forum(ref["id"], page=page)
        result["type"] = "forum"
        result["page_count"] = result["topic_page_count"]
        return result
    if kind == "user":
        return {
            "type": "user",
            "user_id": ref["id"],
            "url": f"{BASE}/index.php?showuser={ref['id']}",
        }
    raise ValueError(f"Unsupported 4PDA URL or ref: {value}")
