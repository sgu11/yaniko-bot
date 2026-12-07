"""Validate query/response boundaries without cookies or network requests."""
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SOURCE = Path(__file__).parents[1] / "config/yaniko/bundled-plugins/x-cookie-search/__init__.py"
plugin = ModuleType("x_cookie_search_plugin")
exec(compile(SOURCE.read_text(), str(SOURCE), "exec"), plugin.__dict__)


class XPluginTests(unittest.TestCase):
    def response(self, payload, status=200, content_type="application/json"):
        wire = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        connection = Mock()
        connection.getresponse.return_value = SimpleNamespace(status=status, getheader=lambda *_args: content_type, read=lambda limit: wire[:limit])
        return connection

    def test_fixed_route_and_public_projection(self):
        post = {"text": "공개 게시물", "date": "2026-09-09", "url": "https://x.com/example/status/123", "author": "example", "kst": "2010-11-04T10:42:54+09:00", "is_quote": False, "quoted_post": None}
        connection = self.response({"ok": True, "posts": [post], "debug": "must not be returned"})
        with patch.object(plugin.http.client, "HTTPConnection", return_value=connection) as connect:
            result = json.loads(plugin.handle_search({"query": "공개 검색"}))
        connect.assert_called_once_with("127.0.0.1", 18080, timeout=60)
        args, kwargs = connection.request.call_args
        self.assertEqual(args, ("POST", "/v1/x/search"))
        self.assertEqual(json.loads(kwargs["body"]), {"query": "공개 검색"})
        self.assertNotIn("Cookie", kwargs["headers"])
        self.assertNotIn("Authorization", kwargs["headers"])
        self.assertEqual(set(result["posts"][0]), {"text", "date", "url", "author", "kst", "is_quote", "quoted_post"})
        self.assertEqual(result["posts"][0]["kst"], "2010-11-04T10:42:54+09:00")
        self.assertNotIn("must not be returned", json.dumps(result))
        self.assertFalse(result["source_complete"])
        self.assertEqual(result["result_count"], 1)
        connection.close.assert_called_once()

    def test_account_timeline_pins_from_handle_and_fails_closed(self):
        source = Path(__file__).parents[1] / "config/yaniko/bundled-plugins/cpa-x-search/__init__.py"
        module = ModuleType("cpa_x_search_plugin")
        exec(compile(source.read_text(), str(source), "exec"), module.__dict__)
        import sys
        sys.path.insert(0, str(Path(__file__).parents[1] / "scripts/yaniko"))
        registered = {}
        class Ctx:
            def register_tool(self, **kwargs):
                registered[kwargs["name"]] = kwargs["toolset"]
        module.register(Ctx())
        self.assertEqual(registered["x_account_timeline"], "cpa_x_search")
        inner = {"text": "리셋 예고", "date": "Thu Oct 22", "url": "https://x.com/thsottiaux/status/2113162277688070445", "author": "thsottiaux", "kst": "2026-10-22T15:55:22+09:00"}
        post = dict(inner, is_quote=False, quoted_post=None)
        connection = self.response({"ok": True, "posts": [post], "result_count": 1, "empty": False, "source_complete": False, "source": "x_search", "page_limit": 1})
        with patch.object(module.http.client, "HTTPConnection", return_value=connection) as connect:
            result = json.loads(module.handle_timeline({"handle": "thsottiaux"}))
        connect.assert_called_once_with("127.0.0.1", 18080, timeout=60)
        args, kwargs = connection.request.call_args
        self.assertEqual(args[:2], ("POST", "/v1/x/search"))
        self.assertEqual(json.loads(args[2]), {"query": "from:thsottiaux"})
        self.assertEqual(result["posts"][0]["kst"], "2026-10-22T15:55:22+09:00")
        self.assertEqual(result["result_count"], 1)
        for bad in ({}, {"handle": ""}, {"handle": "a" * 16}, {"handle": "bad/name"},
                    {"handle": "thsottiaux", "query": "x"}, {"query": "from:thsottiaux"}, {"handle": 1}):
            with patch.object(module.http.client, "HTTPConnection", return_value=connection) as connect:
                result = json.loads(module.handle_timeline(bad))
            self.assertEqual(result, {"ok": False, "error_category": "invalid_query"})
            connect.assert_not_called()
        down = self.response({"ok": False, "error_category": "hourly_limit"}, status=502)
        with patch.object(module.http.client, "HTTPConnection", return_value=down):
            result = json.loads(module.handle_timeline({"handle": "thsottiaux"}))
        self.assertFalse(result["ok"])
        self.assertEqual(down.request.call_count, 1)

    def test_malformed_large_and_redirect_responses_fail_closed(self):
        for connection in (
            self.response({"ok": True, "posts": []}, status=302),
            self.response({"ok": True, "posts": []}, content_type="text/html"),
            self.response(b"x" * (plugin.MAX_RESPONSE + 1)),
            self.response({"ok": True, "posts": [None]}),
            self.response({"ok": False, "private_diagnostic": "must not be returned"}),
            self.response({"ok": True, "posts": [{"text": "x", "date": "", "url": "http://127.0.0.1/secret", "author": "example"}]}),
        ):
            with patch.object(plugin.http.client, "HTTPConnection", return_value=connection):
                result = json.loads(plugin.handle_search({"query": "x"}))
            self.assertFalse(result["ok"])
            self.assertEqual(set(result), {"ok", "error_category"})
            self.assertEqual(connection.request.call_count, 1)

if __name__ == "__main__":
    unittest.main()
