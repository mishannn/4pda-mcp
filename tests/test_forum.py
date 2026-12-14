"""Parsers for topics, posts and internal 4pda:// refs."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fourpda_mcp import forum, server  # noqa: E402


LOFI_TOPIC_HTML = """
<html><head><title>Test Topic - 4PDA</title></head><body>
<div class="ipbnav"><a href="https://4pda.to/forum/lofiversion/index.php?f203.html">Прочее</a>
&gt; <a href="https://4pda.to/forum/lofiversion/index.php?f1256.html">Смартфоны / Планшеты</a></div>
<div class="ipbpagespan">Страницы: 1, <a href="https://4pda.to/forum/lofiversion/index.php?t999-20.html">2</a></div>
<div id="ipbcontent">
<div class="postwrapper">
<div class="posttopbar"><div class="postname">Alice</div><div class="postdate">21.08.26, 13:24</div></div>
<div class="postcontent"><a href="https://4pda.to/forum/index.php?showtopic=999&view=findpost&p=777">post</a>
<a href="https://4pda.to/forum/index.php?showforum=1256">forum</a></div>
</div>
<div class="postwrapper">
<div class="posttopbar"><div class="postname">Bob</div><div class="postdate">22.08.26, 05:15</div></div>
<div class="postcontent"><a href="https://4pda.to/forum/index.php?showtopic=999">topic</a></div>
</div>
</div></body></html>
"""

FORUM_HTML = """
<html><body>
<div class="forumwrap"><ul>
<li><a href="https://4pda.to/forum/lofiversion/index.php?f1257.html">Subforum</a>
<span class="desc">(10 сообщений)</span></li>
</ul></div>
<div class="topicwrap"><ol>
<li> (!) <a href="https://4pda.to/forum/lofiversion/index.php?t111.html">Pinned</a>
<span class="desc">(2 ответа)</span></li>
<li><a href="https://4pda.to/forum/lofiversion/index.php?t222.html">Topic</a>
<span class="desc">(5 сообщений)</span></li>
</ol></div>
<div class="ipbpagespan">Страницы: 1,
<a href="https://4pda.to/forum/lofiversion/index.php?f1256-150.html">2</a>,
<a href="https://4pda.to/forum/lofiversion/index.php?f1256-300.html">3</a></div>
</body></html>
"""

FULL_POST_HTML = """
<html><head><title>Test Topic - 4PDA</title></head><body>
<div data-post="777" class="">
<div class="post_header_container"><div class="post_header">
<span class="post_date">09.12.26, 00:07&nbsp;| <a href="https://4pda.to/forum/index.php?showtopic=999&view=findpost&p=777">#62</a></span>
<br/><span class="post_nick"><font color="red">&#9679;</font> <div class="dropdown">
<a data-toggle="dropdown" href="https://4pda.to/forum/index.php?showuser=42">Alice<i class="icon">x</i></a>
<ul class="dropdown-menu"><li><a href="https://4pda.to/forum/index.php?showuser=42">Профиль</a></li></ul>
</div></span><br/><span class="post_user_info">Активный</span>
</div></div>
<div class="post_body emoticons" id="post-main-777">Hello <b>world</b>
<div class="post-block spoil"><div class="block-title">Spoiler</div>
<div class="block-body">Hidden <a href="https://4pda.to/forum/index.php?act=findpost&amp;pid=888">quoted</a></div></div>
<a href="https://4pda.to/forum/index.php?showtopic=999&st=40">topic page 3</a>
</div>
</div>
<div data-post="778" class="">
<div class="post_header_container"><div class="post_header">
<span class="post_date">10.12.26, 01:02&nbsp;| <a href="https://4pda.to/forum/index.php?showtopic=999&view=findpost&p=778">#63</a></span>
<br/><span class="post_nick"><a href="https://4pda.to/forum/index.php?showuser=43">Bob</a></span>
</div></div>
<div class="post_body emoticons" id="post-main-778">SECOND POST</div>
</div>
</body></html>
"""


class _Response:
    status_code = 200
    headers = {}

    def __init__(self, text: str, url: str):
        self.text = text
        self.url = url


class RefParsingTests(unittest.TestCase):
    def test_internal_refs(self):
        self.assertEqual(forum._parse_ref("4pda://post/123"), {"kind": "post", "id": 123})
        self.assertEqual(
            forum._parse_ref("4pda://topic/123?page=2"),
            {"kind": "topic", "id": 123, "page": 2},
        )
        self.assertEqual(
            forum._parse_ref("4pda://forum/1256"),
            {"kind": "forum", "id": 1256},
        )

    def test_full_and_lofi_urls(self):
        self.assertEqual(
            forum._parse_ref(
                "https://4pda.to/forum/index.php?showtopic=123&view=findpost&p=456"
            ),
            {"kind": "post", "id": 456},
        )
        self.assertEqual(
            forum._parse_ref("https://4pda.to/forum/index.php?showtopic=123&st=40"),
            {"kind": "topic", "id": 123, "page": 3},
        )
        self.assertEqual(
            forum._parse_ref(
                "https://4pda.to/forum/lofiversion/index.php?f1256-150.html"
            ),
            {"kind": "forum", "id": 1256, "page": 2},
        )
        self.assertEqual(
            forum._parse_ref(
                "https://4pda.to/forum/lofiversion/index.php?t999-20.html"
            ),
            {"kind": "topic", "id": 999, "page": 2},
        )
        self.assertEqual(
            forum._parse_ref(
                "https://4pda.to/forum/lofiversion/index.php?t999.html="
            ),
            {"kind": "topic", "id": 999},
        )

    def test_unsupported_links(self):
        self.assertIsNone(forum._parse_ref("https://example.com/?showtopic=1"))
        self.assertIsNone(forum._parse_ref("mailto:user@example.com"))
        self.assertIsNone(forum._parse_ref("4pda://unknown/1"))


class TopicParsingTests(unittest.TestCase):
    def test_parse_topic_metadata_and_links(self):
        with patch.object(forum, "_q", return_value=LOFI_TOPIC_HTML):
            result = forum.parse_topic(999, 1)
        self.assertEqual(result["topic_title"], "Test Topic")
        self.assertEqual(result["forum_id"], 1256)
        self.assertEqual(result["forum_name"], "Смартфоны / Планшеты")
        self.assertEqual(result["page_count"], 2)
        self.assertEqual(result["next_page"], 2)
        self.assertEqual(len(result["posts"]), 2)
        self.assertEqual(result["posts"][0]["date_iso"], "2026-08-21T13:24:00")
        self.assertIn("4pda://post/777", result["posts"][0]["html"])
        self.assertIn("4pda://forum/1256", result["posts"][0]["html"])
        self.assertIn("4pda://topic/999", result["posts"][1]["html"])

    def test_parse_topic_info(self):
        with patch.object(forum, "_q", return_value=LOFI_TOPIC_HTML):
            result = forum.parse_topic_info(999)
        self.assertEqual(result["title"], "Test Topic")
        self.assertEqual(result["page_count"], 2)
        self.assertEqual(result["first_post"]["author"], "Alice")
        self.assertEqual(result["first_post"]["date_iso"], "2026-08-21T13:24:00")
        self.assertEqual(result["url"], "https://4pda.to/forum/index.php?showtopic=999")

    def test_parse_forum_page(self):
        calls: list[str] = []

        def fake_q(url: str) -> str:
            calls.append(url)
            return FORUM_HTML

        with patch.object(forum, "_q", side_effect=fake_q):
            result = forum.parse_forum(1256, page=2)
        self.assertEqual(calls, ["https://4pda.to/forum/lofiversion/index.php?f1256-150.html"])
        self.assertEqual(result["page"], 2)
        self.assertEqual(result["topic_page_count"], 3)
        self.assertEqual(result["topics"][0]["id"], 111)
        self.assertTrue(result["topics"][0]["is_important"])
        self.assertEqual(result["topics"][1]["replies"], 5)
        self.assertEqual(result["subforums"][0]["id"], 1257)


class PostParsingTests(unittest.TestCase):
    def test_parse_post_isolates_one_post_and_rewrites_links(self):
        response = _Response(
            FULL_POST_HTML,
            "https://4pda.to/forum/index.php?showtopic=999&st=60",
        )
        with patch.object(forum, "_fetch", return_value=response):
            result = forum.parse_post(777)
        self.assertEqual(result["post_id"], 777)
        self.assertEqual(result["topic_id"], 999)
        self.assertEqual(result["topic_title"], "Test Topic")
        self.assertEqual(result["page"], 4)
        self.assertEqual(result["post_number"], 62)
        self.assertEqual(result["author"], "Alice")
        self.assertEqual(result["author_id"], 42)
        self.assertEqual(result["date_iso"], "2026-12-09T00:07:00")
        self.assertIn("4pda://post/888", result["html"])
        self.assertIn("4pda://topic/999?page=3", result["html"])
        self.assertNotIn("SECOND POST", result["html"])
        self.assertIn("quoted (4pda://post/888)", result["text"])
        self.assertIn(
            {"kind": "post", "id": 888, "ref": "4pda://post/888", "text": "quoted"},
            result["links"],
        )
        self.assertIn(
            {
                "kind": "topic",
                "id": 999,
                "ref": "4pda://topic/999?page=3",
                "page": 3,
                "text": "topic page 3",
            },
            result["links"],
        )

    def test_resolve_url_dispatches(self):
        with patch.object(forum, "parse_post", return_value={"post_id": 1}) as parse_post:
            self.assertEqual(
                forum.resolve_url("4pda://post/1"),
                {"post_id": 1, "type": "post"},
            )
        parse_post.assert_called_once_with(1)

        with patch.object(
            forum, "parse_topic_info", return_value={"topic_id": 2, "page_count": 1}
        ) as parse_topic:
            self.assertEqual(
                forum.resolve_url("4pda://topic/2?page=2"),
                {
                    "topic_id": 2,
                    "page_count": 1,
                    "type": "topic",
                    "requested_page": 2,
                    "page_url": "https://4pda.to/forum/lofiversion/index.php?t2-20.html",
                },
            )
        parse_topic.assert_called_once_with(2)

        with patch.object(
            forum,
            "parse_forum",
            return_value={"forum_id": 3, "topic_page_count": 1, "topics": []},
        ) as parse_forum:
            result = forum.resolve_url("4pda://forum/3")
        self.assertEqual(result["type"], "forum")
        self.assertEqual(result["page_count"], 1)
        parse_forum.assert_called_once_with(3, page=1)

    def test_resolve_url_rejects_unknown(self):
        with self.assertRaises(ValueError):
            forum.resolve_url("https://example.com/")


class ServerDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_tools_are_listed(self):
        result = await server._list_tools(None, None)
        tools = {tool.name: tool for tool in result.tools}
        self.assertEqual(
            set(tools),
            {"list_forums", "list_topics", "list_posts", "get_topic", "get_post", "resolve_url"},
        )
        self.assertIn("page", tools["list_topics"].input_schema["properties"])

    async def test_tool_dispatch(self):
        from mcp.types import CallToolRequestParams

        with patch.object(
            forum,
            "parse_forum",
            return_value={
                "forum_id": 1,
                "page": 2,
                "page_url": "u",
                "topics": [],
                "topic_page_count": 3,
            },
        ) as parse_forum:
            result = await server._call_tool(
                None,
                CallToolRequestParams(
                    name="list_topics",
                    arguments={"forum_id": 1, "page": 2},
                ),
            )
        parse_forum.assert_called_once_with(1, page=2)
        payload = json.loads(result.content[0].text)
        self.assertEqual(payload["page_count"], 3)
        self.assertEqual(payload["topics"], [])

        with patch.object(
            forum, "parse_topic_info", return_value={"topic_id": 1}
        ) as get_topic:
            await server._call_tool(
                None,
                CallToolRequestParams(name="get_topic", arguments={"topic_id": 1}),
            )
        get_topic.assert_called_once_with(1)

        with patch.object(
            forum, "parse_post", return_value={"post_id": 2}
        ) as get_post:
            await server._call_tool(
                None,
                CallToolRequestParams(name="get_post", arguments={"post_id": 2}),
            )
        get_post.assert_called_once_with(2)

        with patch.object(
            forum, "resolve_url", return_value={"type": "user"}
        ) as resolve_url:
            await server._call_tool(
                None,
                CallToolRequestParams(
                    name="resolve_url",
                    arguments={"url": "4pda://user/3"},
                ),
            )
        resolve_url.assert_called_once_with("4pda://user/3")


if __name__ == "__main__":
    unittest.main()
