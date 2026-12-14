"""MCP server: 4PDA lofi forum tools (stdio and streamable HTTP transports).

HTTP mode (``4pda-mcp --http``) serves stateless JSON-mode MCP at ``/mcp``.
Set ``FOURPDA_API_KEY`` to require ``Authorization: Bearer <key>`` on every
request; without it the HTTP endpoint is unauthenticated.
"""
from __future__ import annotations

import contextlib
import hmac
import json
import os

import mcp.types as types
from mcp.server.lowlevel import Server

from . import forum

server = Server("4pda-mcp")

API_KEY = os.environ.get("FOURPDA_API_KEY", "").strip() or None

_RATE_LIMIT_NOTE = (
    "\n\nOn rate limit, returns a 'rate_limited' payload with retry_after_seconds "
    "and retry_at_utc instead of an error — wait that long before calling again."
)


class _BearerAuthMiddleware:
    """ASGI middleware: reject requests whose bearer token is not the env key.

    Installed only when FOURPDA_API_KEY is set; stdio is trusted as before.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        auth = headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else None
        if token is None or not hmac.compare_digest(token.encode(), API_KEY.encode()):
            await self._unauthorized(send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    async def _unauthorized(send):
        body = json.dumps({
            "jsonrpc": "2.0", "id": None, "error": {
                "code": -32000, "message": "Unauthorized: missing or invalid bearer token.",
            },
        }).encode()
        await send({
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"www-authenticate", b'Bearer realm="4pda-mcp"'),
            ],
        })
        await send({"type": "http.response.body", "body": body})


async def _list_tools(ctx, params):
    return types.ListToolsResult(tools=[
        types.Tool(
            name="list_forums",
            description=(
                "List 4PDA forum categories/subforums. With no forum_id, returns the "
                "top-level categories (the forum tree roots). With a forum_id, returns "
                "that forum's subforums and a summary of its topics. IDs are 4PDA forum IDs."
            ) + _RATE_LIMIT_NOTE,
            inputSchema={
                "type": "object",
                "properties": {
                    "forum_id": {
                        "type": "integer",
                        "description": "Forum ID. Omit to list top-level categories.",
                    }
                },
            },
        ),
        types.Tool(
            name="list_topics",
            description=(
                "List topics in a 4PDA forum (lofi version), 150 topics per page. Returns "
                "forum_id, page, page_count, page_url and topics with id, title, reply count "
                "and is_important (pinned topics are prefixed with (!) on the site)."
            ) + _RATE_LIMIT_NOTE,
            inputSchema={
                "type": "object",
                "properties": {
                    "forum_id": {"type": "integer", "description": "4PDA forum ID."},
                    "page": {
                        "type": "integer",
                        "description": "1-indexed topic-list page (default 1); 150 topics per page.",
                        "default": 1,
                    },
                },
                "required": ["forum_id"],
            },
        ),
        types.Tool(
            name="list_posts",
            description=(
                "List posts on a page of a 4PDA topic (lofi version). Returns topic_title, "
                "forum_id, forum_name, page, page_count, page_url and next_page, plus posts "
                "with author, date, date_iso and HTML body. Internal 4PDA links are rewritten "
                "to compact refs such as 4pda://post/123, 4pda://topic/123?page=2 and "
                "4pda://forum/123; pass them to resolve_url. The pinned header post repeats "
                "on every site page and is dropped on page >= 2. Pages are 1-indexed; each "
                "page has 20 posts."
            ) + _RATE_LIMIT_NOTE,
            inputSchema={
                "type": "object",
                "properties": {
                    "topic_id": {"type": "integer", "description": "4PDA topic ID."},
                    "page": {
                        "type": "integer",
                        "description": "1-indexed page number (default 1).",
                        "default": 1,
                    },
                },
                "required": ["topic_id"],
            },
        ),
        types.Tool(
            name="get_topic",
            description=(
                "Get metadata for a 4PDA topic without reading its posts: title, forum, "
                "page_count, first post author/date, lofi page URL and full URL. Use "
                "list_posts to read the actual posts."
            ) + _RATE_LIMIT_NOTE,
            inputSchema={
                "type": "object",
                "properties": {
                    "topic_id": {"type": "integer", "description": "4PDA topic ID."},
                },
                "required": ["topic_id"],
            },
        ),
        types.Tool(
            name="get_post",
            description=(
                "Get one 4PDA post by post ID (pid), with topic context and author/date. "
                "Fetches the full-version findpost page and returns only that post. The "
                "returned html has internal links rewritten to compact refs such as "
                "4pda://post/123, 4pda://topic/123?page=2 and 4pda://forum/123; pass them "
                "to resolve_url. Also returns a plain-text rendering and a links list."
            ) + _RATE_LIMIT_NOTE,
            inputSchema={
                "type": "object",
                "properties": {
                    "post_id": {
                        "type": "integer",
                        "description": "4PDA post ID (pid), e.g. from an act=findpost link.",
                    },
                },
                "required": ["post_id"],
            },
        ),
        types.Tool(
            name="resolve_url",
            description=(
                "Resolve a 4PDA URL or internal ref to structured data. Accepts full 4PDA "
                "URLs (showtopic, showforum, act=findpost, lofi t/f pages, showuser) and "
                "refs like 4pda://post/123, 4pda://topic/123?page=2 and 4pda://forum/123. "
                "Post URLs return get_post data, topic URLs return get_topic metadata, and "
                "forum URLs return the forum page. Use this for links found in post bodies."
            ) + _RATE_LIMIT_NOTE,
            inputSchema={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "4PDA URL or internal 4pda:// ref.",
                    },
                },
                "required": ["url"],
            },
        ),
    ])


async def _call_tool(ctx, params):
    name = params.name
    args = params.arguments or {}

    try:
        if name == "list_forums":
            fid = args.get("forum_id")
            result = forum.parse_categories() if fid is None else forum.parse_forum(int(fid))
        elif name == "list_topics":
            fid = int(args["forum_id"])
            page = int(args.get("page", 1))
            forum_page = forum.parse_forum(fid, page=page)
            result = {
                "forum_id": fid,
                "page": forum_page["page"],
                "page_count": forum_page["topic_page_count"],
                "page_url": forum_page["page_url"],
                "topics": forum_page["topics"],
            }
        elif name == "list_posts":
            tid = int(args["topic_id"])
            page = int(args.get("page", 1))
            result = forum.parse_topic(tid, page)
        elif name == "get_topic":
            result = forum.parse_topic_info(int(args["topic_id"]))
        elif name == "get_post":
            result = forum.parse_post(int(args["post_id"]))
        elif name == "resolve_url":
            result = forum.resolve_url(str(args["url"]))
        else:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"Unknown tool: {name}")],
                isError=True,
            )
    except forum.RateLimited as rl:
        # Not an error: tell the agent when to retry instead of hammering.
        payload = forum.cooldown_payload(rl.retry_after)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2))],
        )
    except forum.ProxyUnavailable as exc:
        # A proxy is configured but unreachable; never fall back to a direct request.
        return types.CallToolResult(
            content=[types.TextContent(
                type="text",
                text=(
                    f"Proxy unavailable: {forum.redact_proxy(exc.proxy)} "
                    f"({type(exc.cause).__name__}). The request was not sent to 4PDA. "
                    "Check FOURPDA_PROXY, or unset it to allow direct connections."
                ),
            )],
            isError=True,
        )
    except (forum.NotFound, ValueError) as exc:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"Invalid request: {exc}")],
            isError=True,
        )
    except RuntimeError as exc:
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"Request failed: {exc}")],
            isError=True,
        )

    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False, indent=2))],
    )


server.add_request_handler("tools/list", types.PaginatedRequestParams, _list_tools)
server.add_request_handler("tools/call", types.CallToolRequestParams, _call_tool)


def _serve_http(host: str, port: int) -> None:
    import uvicorn
    from starlette.applications import Starlette
    from starlette.routing import Route
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    manager = StreamableHTTPSessionManager(
        app=server, json_response=True, stateless=True,
    )

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    class McpEndpoint:
        async def __call__(self, scope, receive, send):
            await manager.handle_request(scope, receive, send)

    endpoint = McpEndpoint()
    if API_KEY:
        endpoint = _BearerAuthMiddleware(endpoint)  # type: ignore[assignment]

    app = Starlette(
        routes=[Route("/mcp", endpoint=endpoint, methods=["GET", "POST", "PUT", "DELETE"])],
        lifespan=lifespan,
    )

    config = uvicorn.Config(app, host=host, port=port, lifespan="on")
    uvicorn.Server(config).run()


def main() -> None:
    import argparse
    import asyncio
    from mcp.server.stdio import stdio_server

    parser = argparse.ArgumentParser(
        prog="4pda-mcp",
        description="4PDA lofi MCP server. Default transport is stdio; pass --http for streamable HTTP.",
    )
    parser.add_argument("--http", action="store_true",
                        help="serve via streamable HTTP instead of stdio")
    parser.add_argument("--host", default="127.0.0.1",
                        help="HTTP bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000,
                        help="HTTP bind port (default: 8000)")
    args = parser.parse_args()

    if args.http:
        _serve_http(args.host, args.port)
        return

    async def run():
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    asyncio.run(run())


if __name__ == "__main__":
    main()