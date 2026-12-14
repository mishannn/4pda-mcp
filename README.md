# 4PDA MCP

MCP server exposing the [4PDA](https://4pda.to) forum **lofi (text) version** without a
browser. Uses [`impit`](https://github.com/zimmski/impit) to pass Cloudflare's TLS
challenge.

## Why lofi?

The lofi/text version is ~50x smaller than the full page and has stable, simple
markup — ideal for LLM consumption. The full version (`?act=idx`, `?showforum=`,
`?showtopic=`) is JS-heavy and Cloudflare-gated.

## URL conventions (discovered)

4PDA changed the lofi entry. `lofiversion/index.php?index.html` now 404s. The
live format is:

- `lofiversion/index.php?f{forum_id}.html` — a forum page (subforums + topics list)
- `lofiversion/index.php?f{forum_id}-{offset}.html` — forum topic-list page N, step **150**
- `lofiversion/index.php?t{topic_id}.html` — topic page 1
- `lofiversion/index.php?t{topic_id}-{offset}.html` — topic page N, step **20**
- `index.php?act=idx` — full index, used only to enumerate top categories

The pinned header post repeats on every topic page; this server drops it on page ≥ 2.

## Tools

- `list_forums(forum_id?)` — top categories when `forum_id` omitted, else the subforums
  (and topics summary) of a forum as a flat list. Returns a tree the client can nest.
- `list_topics(forum_id, page=1)` — topics in a forum, 150 per page, with page/page_count.
- `list_posts(topic_id, page=1)` — posts on a page plus topic title/forum/page metadata.
  Posts include `author`, `date`, `date_iso` and `html`. Header post dropped on page ≥ 2.
- `get_topic(topic_id)` — topic metadata: title, forum, page_count, first post, URLs.
- `get_post(post_id)` — one post by ID (pid) with topic context, author, date, HTML,
  plain text and a list of internal links.
- `resolve_url(url)` — resolves a 4PDA URL or internal ref to structured data.

Internal 4PDA links in post bodies are rewritten to compact refs:

- `4pda://post/123` — a post;
- `4pda://topic/123?page=2` — a topic (page optional);
- `4pda://forum/1256` — a forum.

Pass those refs to `resolve_url`, or use the numeric ID with `get_post`/`get_topic`.

## Run

The easiest way to run the server is with [`uv`](https://docs.astral.sh/uv/):

```bash
# Run the published package without a global install
uvx 4pda-mcp                 # stdio MCP server (default)
uvx 4pda-mcp --http          # streamable HTTP at 127.0.0.1:8000/mcp

# Or from a checkout: uv creates .venv and installs dependencies
uv run 4pda-mcp
uv run 4pda-mcp --http
```

Pin a specific version with `uvx 4pda-mcp@0.3.0`. For a local stdio MCP client:

```json
{
  "mcpServers": {
    "4pda": {
      "command": "uvx",
      "args": ["4pda-mcp"]
    }
  }
}
```

With plain `pip`:

```bash
pip install 4pda-mcp
4pda-mcp
```

HTTP mode options: `--host` (default `127.0.0.1`), `--port` (default `8000`).
The HTTP endpoint serves stateless JSON-mode MCP at `/mcp` (GET is not
supported — the server sends no notifications; DELETE/PUT return 405).

No browser, no auth needed (read-only public content). impit impersonates Chrome to
clear Cloudflare.

### Environment variables

| Variable                 | Default | Meaning                                                                 |
| ------------------------ | ------- | ----------------------------------------------------------------------- |
| `FOURPDA_MIN_INTERVAL`   | `2.0`   | Minimum seconds between upstream 4PDA requests (proactive throttle).   |
| `FOURPDA_API_KEY`        | unset   | When set, HTTP requests must carry `Authorization: Bearer <key>`.      |
| `FOURPDA_PROXY`          | unset   | Proxy URL (`http://`, `https://` or `socks5://`) for all upstream requests. |

`FOURPDA_API_KEY` applies only to `--http` mode (stdio has no headers and is
trusted). Without it the HTTP endpoint accepts unauthenticated requests.
Wrong or missing token → `401` with `WWW-Authenticate: Bearer realm="4pda-mcp"`.

### Proxy

Set `FOURPDA_PROXY` to route every upstream request through a proxy (credentials
may be embedded in the URL):

```bash
FOURPDA_PROXY=socks5://user:password@127.0.0.1:1080 uvx 4pda-mcp
```

For a local (stdio) MCP server, set the same variable in the client's server
config:

```json
{
  "mcpServers": {
    "4pda": {
      "command": "uvx",
      "args": ["4pda-mcp"],
      "env": { "FOURPDA_PROXY": "socks5://127.0.0.1:1080" }
    }
  }
}
```

When a proxy is configured, all requests go through it. There is no per-call
override and no direct fallback: if the proxy is unreachable, the tool call
fails.

Client config example (streamable HTTP + bearer):

```json
{
  "mcpServers": {
    "4pda": {
      "type": "http",
      "url": "http://localhost:8000/mcp",
      "headers": { "Authorization": "Bearer <your-key>" }
    }
  }
}
```

### Docker

```bash
# build locally
docker build -t 4pda-mcp .

# run without auth on port 8000
docker run -p 8000:8000 4pda-mcp

# run with a bearer key
docker run -p 8000:8000 -e FOURPDA_API_KEY=your-secret 4pda-mcp
```

Prebuilt multi-arch images (linux/amd64, linux/arm64) are published to GHCR:
`ghcr.io/mishannn/4pda-mcp` — tagged with the full version, `major.minor`, `major`
and `latest` on releases, and `main` on every push to main.

## Rate limiting

4PDA fronts the lofi endpoint with Cloudflare; it is uncached, so every request
hits origin and Cloudflare rate-limits it. The limit is not published; measured
empirically (Aug 2026):

| Request rate            | Result                                   |
| ---------------------- | ---------------------------------------- |
| 1 req / 2s             | clean (10/10)                            |
| 1 req / s              | clean (20/20)                            |
| 2 req / s (0.5s gap)   | clean (30/30)                            |
| 5 req / s (0.2s gap)   | **429 on ~20th request, `Retry-After: 3600` (1h block)** |

The server stays well below the trip point by enforcing a minimum interval
between requests (`FOURPDA_MIN_INTERVAL`, default `1.0` — i.e. 1 req/s, a 2x
margin under the confirmed-safe 2 req/s). If a 429 still occurs, the server
records the `Retry-After` cooldown and, **without sending further requests**,
returns a structured `rate_limited` payload from every tool call:

```json
{"rate_limited": true, "retry_after_seconds": 3600,
 "retry_at_utc": "2026-08-24T23:00:00Z",
 "hint": "4PDA is rate-limiting requests. Retry after 3600s."}
```

This is returned as a normal (non-error) result, so the agent can read
`retry_after_seconds` and wait rather than hammering a blocked endpoint. The
cooldown is capped at one hour so an anomalous `Retry-After` can't freeze the
process.