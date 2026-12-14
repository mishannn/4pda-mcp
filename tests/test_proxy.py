"""FOURPDA_PROXY configuration and error handling."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import impit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fourpda_mcp import forum, server  # noqa: E402


class _FailingClient:
    def __init__(self, error: BaseException):
        self.error = error
        self.calls: list[str] = []

    def get(self, url: str):
        self.calls.append(url)
        raise self.error


class ProxyClientTests(unittest.TestCase):
    def setUp(self):
        self._client = forum._client
        self._proxy = forum.PROXY
        self._interval = forum.MIN_INTERVAL
        forum._client = None
        forum.MIN_INTERVAL = 0

    def tearDown(self):
        forum._client = self._client
        forum.PROXY = self._proxy
        forum.MIN_INTERVAL = self._interval

    def test_client_is_created_with_configured_proxy(self):
        forum.PROXY = "socks5://user:secret@proxy:1080"
        with patch.object(forum.impit, "Client") as make_client:
            client = forum.client()
            self.assertIs(forum.client(), client)
        make_client.assert_called_once_with(
            browser="chrome",
            follow_redirects=True,
            timeout=45,
            proxy="socks5://user:secret@proxy:1080",
        )

    def test_proxy_transport_error_never_falls_back_to_direct(self):
        forum.PROXY = "http://proxy:8080"
        failing = _FailingClient(impit.ConnectError("proxy down"))
        with patch.object(forum, "client", return_value=failing):
            with self.assertRaises(forum.ProxyUnavailable) as ctx:
                forum._q("https://example.com/")
        self.assertEqual(ctx.exception.proxy, "http://proxy:8080")
        self.assertEqual(failing.calls, ["https://example.com/"])

    def test_direct_transport_error_is_not_wrapped(self):
        forum.PROXY = None
        failing = _FailingClient(impit.ConnectError("target down"))
        with patch.object(forum, "client", return_value=failing):
            with self.assertRaises(impit.ConnectError):
                forum._q("https://example.com/")

    def test_credentials_are_redacted(self):
        self.assertEqual(
            forum.redact_proxy("socks5://user:secret@host:1080"),
            "socks5://***@host:1080",
        )
        self.assertEqual(forum.redact_proxy("http://host:8080"), "http://host:8080")


class ServerProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_tools_have_no_proxy_arguments(self):
        result = await server._list_tools(None, None)
        for tool in result.tools:
            props = tool.input_schema["properties"]
            self.assertNotIn("proxy", props)
            self.assertNotIn("proxy_fallback", props)

    async def test_proxy_unavailable_is_a_tool_error(self):
        from mcp.types import CallToolRequestParams

        error = forum.ProxyUnavailable(
            "socks5://user:secret@host:1",
            "https://example.com/",
            impit.ConnectError("refused"),
        )
        with patch.object(forum, "parse_categories", side_effect=error):
            result = await server._call_tool(
                None,
                CallToolRequestParams(name="list_forums", arguments={}),
            )
        self.assertTrue(result.is_error)
        text = result.content[0].text
        self.assertIn("socks5://***@host:1", text)
        self.assertNotIn("secret", text)


if __name__ == "__main__":
    unittest.main()
