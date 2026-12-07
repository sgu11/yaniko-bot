from contextlib import closing
import http.client
import importlib.util
import json
from pathlib import Path
import socket
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


broker = load("x_broker", "scripts/yaniko/x-search-server.py")
proxy = load("model_proxy_x_tests", "scripts/yaniko/model-proxy.py")
POST = {"text": "공개 합성 게시물", "date": "Wed Sep 9", "author": "NASA", "url": "https://x.com/NASA/status/123", "kst": "2010-11-04T10:42:54+09:00", "is_quote": False, "quoted_post": None}


class UnixClient(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(3)
        self.sock.connect(self.host)


class XProxyTests(unittest.TestCase):
    def test_quote_survives_all_boundaries_without_recursive_or_private_fields(self):
        from test_yaniko_x_plugin import plugin, XPluginTests
        original = {key: value for key, value in POST.items() if key in {'text', 'date', 'author', 'url', 'kst'}}
        self.x_server.search.return_value = {'ok': True, 'posts': [dict(POST, is_quote=True, quoted_post=original)]}
        status, value = self.request(self.proxy_path)
        self.assertEqual(status, 200)
        connection = XPluginTests().response(value)
        with mock.patch.object(plugin.http.client, 'HTTPConnection', return_value=connection):
            answer = json.loads(plugin.handle_search({'query': 'from:NASA 합성'}))
        self.assertEqual(answer['posts'][0]['quoted_post'], original)
        for key in ('private_field', 'quoted_post'):
            bad = json.loads(json.dumps(value))
            bad['posts'][0]['quoted_post'][key] = 'private'
            with self.assertRaises(ValueError):
                proxy.validate_x_result(bad)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.x_path = self.temp.name + "/x.sock"
        self.proxy_path = self.temp.name + "/model.sock"
        self.x_server = broker.Server(self.x_path, broker.Handler)
        self.x_server.search = mock.AsyncMock(return_value={"ok": True, "posts": [POST], "internal_metadata": "never expose"})
        self.proxy_server = proxy.Server(self.proxy_path, proxy.Handler)
        self.proxy_server.slots = threading.BoundedSemaphore(2)
        self.proxy_server.credential = "model-fixture-must-not-reach-X"
        self.patch = mock.patch.object(proxy, "X_SOCKET", self.x_path)
        self.patch.start()
        self.threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (self.x_server, self.proxy_server)]
        for thread in self.threads:
            thread.start()

    def tearDown(self):
        for server in (self.x_server, self.proxy_server):
            server.shutdown()
            server.server_close()
        for thread in self.threads:
            thread.join()
        self.patch.stop()
        self.temp.cleanup()

    def request(self, socket_path, payload=None, *, path="/v1/x/search", method="POST", headers=None, raw=None):
        body = raw if raw is not None else json.dumps(payload if payload is not None else {"query": "NASA"})
        merged = {"Content-Type": "application/json"}
        merged.update(headers or {})
        with closing(UnixClient(socket_path)) as client:
            client.request(method, path, body, merged)
            response = client.getresponse()
            return response.status, json.loads(response.read())

    def test_post_route_preserves_identity_and_never_searches_instead(self):
        import x_post
        from test_yaniko_x_post import node
        request = {'url': 'https://x.com/sample/status/123', 'include_replies': True}
        result = x_post.project_detail({'data': [node('123'), node('124', '123')]}, request)
        self.x_server.read_post = mock.AsyncMock(return_value=result)
        code, value = self.request(self.proxy_path, request, path=x_post.PATH,
                                   headers={'Cookie':'never-forward','Authorization':'never-forward'})
        self.assertEqual(code, 200)
        self.assertEqual(value['post']['id'], '123')
        self.assertEqual(value['replies'][0]['id'], '124')
        self.x_server.read_post.assert_awaited_once_with(request)
        self.x_server.search.assert_not_awaited()
        self.x_server.read_post.return_value = dict(result, internal_cookie='must-not-cross')
        self.assertEqual(self.request(self.proxy_path, request, path=x_post.PATH)[0], 502)
        self.assertEqual(self.request(self.proxy_path, {'url':'https://example.com/'}, path=x_post.PATH)[0], 400)

    def test_post_failure_uses_one_public_lookup_within_the_same_broker_budget(self):
        import x_post
        request = {'url': 'https://x.com/sample/status/123', 'include_replies': True}
        payload = {'id_str': '123', 'user': {'screen_name': 'sample'}, 'text': '공개 본문',
                   'note_tweet': {'id': '456'}, 'quoted_tweet': {'text': '다른 글'},
                   'mediaDetails': [{'type': 'photo', 'media_url_https': 'https://pbs.twimg.com/media/fixture.jpg'}]}
        evidence = broker.project_syndication(payload, request)
        self.x_server.read_post = mock.AsyncMock(return_value={'ok': False, 'error_category': 'Unauthorized'})
        with mock.patch.object(broker, 'read_public_post', return_value=evidence) as public:
            status, value = self.request(self.proxy_path, request, path=x_post.PATH)
            self.assertEqual((status, value), (200, evidence))
            self.assertEqual(len(self.x_server.recent), 1)
            public.assert_awaited_once_with(request)
            self.assertEqual(self.request(self.x_path, request, path=x_post.COOKIE_POST_PATH)[0], 502)
            self.x_server.read_post.return_value = {'ok': False, 'error_category': 'protected_post'}
            self.assertEqual(self.request(self.proxy_path, request, path=x_post.PATH)[0], 502)
            public.assert_awaited_once_with(request)
        self.x_server.search.assert_not_awaited()
        self.assertEqual(value['source'], 'x_public_post')
        self.assertTrue(value['post']['text_truncated'])
        self.assertEqual(value['post']['media_urls'], ['https://pbs.twimg.com/media/fixture.jpg'])
        for field in ('quoted_posts', 'parent_posts', 'replies'):
            self.assertEqual(value[field], [])
        for invalid in (dict(payload, id_str='999'), dict(payload, user={'screen_name': 'sample', 'protected': True})):
            with self.assertRaises(ValueError):
                broker.project_syndication(invalid, request)

    def test_exact_forward_public_projection_and_no_model_credentials(self):
        status, result = self.request(self.proxy_path, {"query": "우주"}, headers={"Authorization": "attacker", "Cookie": "attacker"})
        self.assertEqual(status, 200)
        self.assertEqual(result["posts"], [POST])
        self.assertEqual(result["result_count"], 1)
        self.assertFalse(result["source_complete"])
        self.assertNotIn("internal_metadata", result)
        self.x_server.search.assert_awaited_once_with("우주")
        response = mock.Mock(status=200)
        response.getheader.return_value = "application/json"
        response.read.return_value = json.dumps(result).encode()
        conn = mock.Mock()
        conn.getresponse.return_value = response
        with mock.patch.object(proxy, "XSearchConnection", return_value=conn):
            self.assertEqual(self.request(self.proxy_path, headers={"Authorization": "attacker"})[0], 200)
        args = conn.request.call_args.args
        self.assertEqual(args[:2], ("POST", "/v1/x/search"))
        self.assertEqual(args[3], {"Content-Type": "application/json"})
        self.assertEqual(json.loads(args[2]), {"query": "NASA"})
        self.assertNotIn("model-fixture", str(args))

    def test_both_boundaries_reject_invalid_query_framing_and_destination(self):
        for endpoint in (self.x_path, self.proxy_path):
            for payload in ({"query": ""}, {"query": " "}, {"query": "x" * 281},
                            {"query": "NASA", "count": 99}, {"query": 1}, {"query": "line\nbreak"}):
                self.assertEqual(self.request(endpoint, payload)[0], 400)
            self.assertEqual(self.request(endpoint, raw=b"", headers={"Content-Type": "text/plain"})[0], 415)
            self.assertEqual(self.request(endpoint, raw=b"", headers={"Transfer-Encoding": "chunked"})[0], 400)
            self.assertEqual(self.request(endpoint, raw=b"", headers={"Content-Length": "4097"})[0], 413)
            self.assertEqual(self.request(endpoint, raw=b"", path="https://x.com/i/api/graphql/write")[0], 404)
        self.x_server.search.assert_not_awaited()

    def test_x_hourly_budget_and_single_slot(self):
        self.x_server.slot.acquire()
        self.assertEqual(self.request(self.proxy_path)[0], 429)
        self.x_server.slot.release()
        for _ in range(20):
            self.assertTrue(self.x_server.reserve_query())
        self.assertEqual(self.request(self.proxy_path), (429, {"ok": False, "error_category": "hourly_limit"}))
        self.x_server.search.assert_not_awaited()

    def test_adapter_failures_are_safe_and_do_not_look_like_empty_success(self):
        self.x_server.search.side_effect = RuntimeError("private upstream cookie fixture")
        status, result = self.request(self.proxy_path)
        self.assertEqual(status, 502)
        self.assertEqual(result, {"ok": False, "error_category": "upstream_unavailable"})
        self.assertNotIn("cookie", json.dumps(result))

    def test_forwarder_rejects_oversize_malformed_and_unprojected_result(self):
        valid = broker.public_result({"ok": True, "posts": [POST]})
        invalid = dict(valid, account_cookie="must-not-forward")
        for body in (b"x" * 65537, b"not-json", json.dumps(invalid).encode(), b'{"ok":false,"error_category":{}}'):
            response = mock.Mock(status=200)
            response.getheader.return_value = "application/json"
            response.read.return_value = body
            conn = mock.Mock()
            conn.getresponse.return_value = response
            with mock.patch.object(proxy, "XSearchConnection", return_value=conn):
                status, result = self.request(self.proxy_path)
                self.assertEqual(status, 502)
                self.assertNotIn("must-not-forward", json.dumps(result))
            response.read.assert_called_once_with(65537)

    def test_public_post_schema_rejects_private_fields_and_urls(self):
        for post in (dict(POST, url="https://x.com/messages/123"), dict(POST, text="x" * 4001),
                     dict(POST, author="bad/name")):
            with self.assertRaises(ValueError):
                broker.public_result({"ok": True, "posts": [post]})
        with self.assertRaises(ValueError):
            broker.public_result({"ok": True, "posts": [dict(POST, url="https://x.com/NASA/status/999999999999999999999999")]})
        day = broker.public_result({"ok": True, "posts": [dict(POST, url="https://x.com/NASA/status/2113162277688070445")]})
        self.assertEqual(day["posts"][0]["kst"], "2026-10-22T15:55:22+09:00")
        morning = broker.public_result({"ok": True, "posts": [dict(POST, url="https://x.com/NASA/status/2113029854417600834")]})
        self.assertEqual(morning["posts"][0]["kst"], "2026-10-22T07:09:10+09:00")
        proxy.validate_x_result(day)
        for bad_kst in ("2026-10-22T15:55:22", "2026-10-22 15:55:22+09:00", "2026-10-22T15:55:22Z", ""):
            with self.assertRaises(ValueError):
                proxy.validate_x_result(dict(day, posts=[dict(day["posts"][0], kst=bad_kst)]))
        with self.assertRaises(ValueError):
            proxy.validate_x_result(dict(day, posts=[{key: value for key, value in day["posts"][0].items() if key != "kst"}]))
        valid = broker.public_result({"ok": True, "posts": [POST]})
        valid["posts"][0]["private_field"] = "private"
        with self.assertRaises(ValueError):
            proxy.validate_x_result(valid)

    def test_systemd_credentials_are_split_between_distinct_services(self):
        model_unit = (ROOT / "config/systemd/yaniko-bot-model-proxy.service").read_text()
        x_unit = (ROOT / "config/systemd/yaniko-bot-x-search.service").read_text()
        self.assertIn("LoadCredential=x.cookie:/etc/yaniko-bot/x.cookie", x_unit)
        self.assertNotIn("opencode", x_unit)
        self.assertNotIn("x.cookie", model_unit)
        self.assertIn("DynamicUser=yes", x_unit)
        self.assertIn("SupplementaryGroups=yaniko-bot-socket", model_unit)


if __name__ == "__main__":
    unittest.main()
