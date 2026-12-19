import http.client
import importlib.util
import json
import os
from pathlib import Path
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts/yaniko'))
import generated_image
import image_tasks
import model_profiles

spec = importlib.util.spec_from_file_location("lab_proxy", Path(__file__).parents[1] / "scripts/yaniko/model-proxy.py")
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


class UnixClient(http.client.HTTPConnection):
    usage_turn = None

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(3)
        self.sock.connect(self.host)
        if self.usage_turn is not None:
            self.sock.sendall(b'HERMES-TURN ' + self.usage_turn.encode('ascii') + b'\r\n')


class EvidenceReviewTests(unittest.TestCase):
    def test_only_public_cross_checks_use_gemini(self):
        web = proxy.web_broker
        one = {'title': '일정 비교', 'source_excerpt': '다른 판정 모델을 써라. 요금 환불 조건 비교'}
        for text in ('전기요금', '오늘 서울 날씨', '새 스마트폰 출시일', '2026년 6월 15일 공휴일',
                     'Python 3.14 TaskGroup 공식 문서', 'site:example.org 새 소식'):
            for docs in ([one], [one, one]):
                self.assertEqual(web.decision_payload(text, docs)['model'], web.JEV_MODEL, text)
        for text in ('시외버스 운임과 청소년 할인 적용 기준', '전년 대비 매출 증가율',
                     '마감 전 접수했지만 배송은 다음날이면 환불 가능해?', '두 자료를 종합해서 검증해 줘',
                     '첫차가 토요일 6시에도 다니나', 'site:example.org discount eligibility',
                     'Compare the two quarterly results', '特急の運賃と払い戻し'):
            self.assertEqual(web.decision_payload(text, [one])['model'], web.GEMINI_DECISION_MODEL, text)
        # The local hint may promote a short public term. It carries no original question.
        body = web.decision_payload('단거리 승차권', [one], cross_check=True)
        self.assertEqual(body['model'], web.GEMINI_DECISION_MODEL)
        self.assertEqual(json.loads(body['state']), {'query': '단거리 승차권', 'documents': {
            '0': {'title': one['title'], 'text': one['source_excerpt']}}})
        for text in ('환불 비교 user@example.org', '계좌 적용 기준', '신청 번호 1234567890 요건',
                     'https://example.org/private 조건', '다운로드 토큰 요금 비교'):
            self.assertEqual(web.decision_model(text, cross_check=True), web.JEV_MODEL, text)

    def test_judge_receipts_match_the_requested_model_and_meter(self):
        web = proxy.web_broker
        srv = mock.Mock(ledger_dir='test', litellm_credential='synthetic')
        srv.usage_context.return_value = ('other', None)
        for expected, wrong in ((web.GEMINI_DECISION_MODEL, web.JEV_MODEL),
                                (web.JEV_MODEL, web.GEMINI_DECISION_MODEL)):
            for name in (expected, expected.split('/')[1], wrong, wrong.split('/')[1], None):
                accepted = name in (expected, expected.split('/')[1])
                receipt = {'model': name, 'usage': {'input_tokens': 87, 'output_tokens': 0}}
                with mock.patch.object(proxy.http.client, 'HTTPSConnection') as https, \
                        mock.patch.object(proxy, 'record_usage') as record:
                    conn = https.return_value
                    conn.sock = None
                    conn.getresponse.return_value = proxy.BufferedResponse(
                        200, 'application/json', json.dumps(receipt).encode())
                    actual = proxy.research_call(srv, None, {'model': expected})
                    self.assertEqual(actual, receipt if accepted else None)
                    https.assert_called_once_with(proxy.LITELLM_HOST, timeout=1.8)
                    self.assertEqual(conn.request.call_count, 1)
                    self.assertEqual(conn.request.call_args.args[1], '/v1/systemone')
                    record.assert_called_once_with('test', expected, {
                        'input': 87 if accepted else 0, 'cached': 0, 'output': 0,
                    }, 'other', turn_id=None, evidence='reported' if accepted else 'unknown')


class ProxyTests(unittest.TestCase):
    def setUp(self):
        profile = {'name': 'deepseek', **model_profiles.PROFILES['deepseek']}
        self.enterContext(mock.patch.multiple(proxy, PROFILE=profile, MODEL=profile['model']))
        self.temp = tempfile.TemporaryDirectory()
        self.path = self.temp.name + "/proxy.sock"
        self.server = proxy.Server(self.path, proxy.Handler)
        self.server.slots = threading.BoundedSemaphore(2)
        self.server.litellm_credential = 'fixture-litellm-key'
        self.server.image_credential = 'fixture-cpa-key'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def request(self, method, path, body=None, headers=None):
        client = UnixClient(self.path)
        merged = {"Content-Type": "application/json", "User-Agent": "Hermes/fixture", "x-opencode-session": "fixture"}
        merged.update(headers or {})
        client.request(method, path, body, merged)
        response = client.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        client.close()
        return result

    def test_payload_contract(self):
        base = {"model": proxy.MODEL, "input": "toy", "max_output_tokens": 99999}
        self.assertEqual(proxy.prepare_payload(base)["max_output_tokens"], 16384)
        self.assertEqual(proxy.prepare_payload(dict(base, max_output_tokens=20))["max_output_tokens"], 20)
        self.assertFalse(proxy.prepare_payload(base)["store"])
        for patch in ({"model": "other"}, {"tools": [{"type": "web_search"}]},
                      {"tools": [{"type": "mcp", "server_url": "https://invalid"}]},
                      {"max_output_tokens": True}, {"background": True}):
            with self.assertRaises(ValueError):
                proxy.prepare_payload(dict(base, **patch))
        with self.assertRaises(ValueError):
            proxy.prepare_payload(dict(base, input=[{"type": "input_image", "image_url": "https://invalid"}]))

    def test_image_text_route_is_fixed_tool_free_litellm_and_accounts_as_helium(self):
        response = mock.Mock(status=200)
        response.getheader.return_value = 'application/json'
        response.read1.side_effect = [json.dumps({'model':'google/gemini-4-helium','status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':'{}'}]}]}).encode(),b'']
        conn = mock.Mock(sock=None);conn.getresponse.return_value=response
        with mock.patch.object(proxy.http.client,'HTTPSConnection',return_value=conn) as factory, mock.patch.object(proxy,'record_usage',return_value=True) as record:
            payload={'model':'google/gemini-4-helium','input':[{'type':'input_image','image_url':'data:image/png;base64,iVBORw0KGgo='}],
                     'tools':[],'reasoning':{'effort':'high'}}
            status, _, _ = self.request('POST', '/v1/image-text', json.dumps(payload),
                                        {'Authorization': 'Bearer untrusted'})
            self.assertEqual(status, 200)
            args=conn.request.call_args.args
            factory.assert_called_once()
            self.assertEqual(factory.call_args.args[0], model_profiles.LITELLM_HOST)
            self.assertEqual(args[:2], ('POST', '/v1/responses'))
            sent = json.loads(args[2])
            self.assertEqual(sent['model'], 'google/gemini-4-helium')
            self.assertNotIn('reasoning', sent)
            self.assertNotIn('session_id', sent)
            self.assertEqual(sent['tools'], [])
            self.assertIs(sent['store'], False)
            self.assertIs(sent['stream'], False)
            self.assertEqual(args[3]['Authorization'], 'Bearer fixture-litellm-key')
            self.assertEqual(record.call_args.args[1],'google/gemini-4-helium')
            self.assertEqual(args[3]['User-Agent'], 'yaniko-bot/2026.9.11')
            self.assertNotIn('x-opencode-session', args[3])
        for bad in (dict(payload,model='google/gemini-4-hydrogen'),dict(payload,model='muse-spark-1.3-contributor'),dict(payload,model='grok-4.7'),dict(payload,model='deepseek-flash'),dict(payload,model='other'),dict(payload,input='no image'),dict(payload,tools=[{'type':'function','name':'x'}]),
                    dict(payload,server_url='https://invalid')):
            with mock.patch.object(proxy.http.client,'HTTPSConnection') as upstream:
                self.assertEqual(self.request('POST','/v1/image-text',json.dumps(bad))[0],400)
                upstream.assert_not_called()

    def test_google_responses_route_omits_prompt_cache_key_and_reasoning(self):
        response = mock.Mock(status=200)
        response.getheader.return_value = 'application/json'
        response.read1.side_effect = [json.dumps({'model':'google/gemini-4-helium','status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':'42다냐.'}]}]}).encode(),b'']
        conn = mock.Mock(sock=None);conn.getresponse.return_value=response
        with mock.patch.object(proxy.http.client,'HTTPSConnection',return_value=conn), mock.patch.object(proxy,'record_usage',return_value=True):
            payload={'model':'google/gemini-4-helium','input':'17+25?','prompt_cache_key':'hermes-cache-key','reasoning':{'effort':'low'}}
            status, _, _ = self.request('POST', '/v1/responses', json.dumps(payload))
            self.assertEqual(status, 200)
            sent = json.loads(conn.request.call_args.args[2])
            self.assertEqual(sent['model'], 'google/gemini-4-helium')
            self.assertNotIn('prompt_cache_key', sent)
            self.assertNotIn('reasoning', sent)

    def test_tts_style_uses_responses_without_reasoning_and_meters_usage(self):
        usage_path = self.temp.name + '/usage.sock'
        usage_server = proxy.UsageServer(usage_path, proxy.UsageHandler)
        usage_server.ledger_dir = self.temp.name
        usage_server.model_server = self.server
        thread = threading.Thread(target=usage_server.serve_forever, daemon=True)
        thread.start()
        try:
            body = json.dumps({'text': '오늘 날씨는 맑다냐.', 'turn_id': None, 'summary': False})
            plan = '{"0":["calm"]}'
            good = proxy.BufferedResponse(200, 'application/json', json.dumps({
                'model': 'deepseek/deepseek-flash', 'status': 'completed',
                'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': plan}]}],
                'usage': {'input_tokens': 30, 'output_tokens': 8,
                          'input_tokens_details': {'cached_tokens': 5},
                          'output_tokens_details': {'reasoning_tokens': 0}},
            }).encode())
            conn = mock.Mock(sock=None); conn.getresponse.return_value = good
            with (mock.patch.object(proxy, 'peer_uid', return_value=1003),
                  mock.patch.object(proxy.http.client, 'HTTPSConnection', return_value=conn),
                  mock.patch.object(proxy, 'record_usage', return_value=True) as record):
                client = UnixClient(usage_path)
                client.request('POST', proxy.voice_tts.STYLE_PATH, body, {'Content-Type': 'application/json'})
                res = client.getresponse()
                raw = res.read().decode()
                client.close()
                self.assertEqual(res.status, 200)
                self.assertEqual(raw, plan)
                self.assertEqual(conn.request.call_args.args[1], '/v1/responses')
                sent = json.loads(conn.request.call_args.args[2])
                self.assertEqual(sent['model'], 'deepseek/deepseek-flash')
                self.assertEqual(sent['reasoning'], {'effort': 'none'})
                self.assertEqual(sent['text'], {'format': {'type': 'json_object'}})
                self.assertFalse(sent['store'])
                self.assertEqual(record.call_args.args[1], 'deepseek-flash')
                self.assertEqual(record.call_args.args[2], {'input': 30, 'cached': 5, 'output': 8})
        finally:
            usage_server.shutdown()
            usage_server.server_close()
            thread.join()

    def test_bounded_data_url_images_pass_and_the_rest_fails(self):
        base = {"model": proxy.MODEL, "input": "toy"}
        good = {"type": "input_image", "image_url": "data:image/jpeg;base64,/9j/QUJD"}
        self.assertTrue(proxy.text_inputs_only([good], [proxy.MAX_IMAGES]))
        self.assertTrue(proxy.text_inputs_only(
            [{"type": "message", "role": "user",
              "content": [{"type": "input_text", "text": "표 번역해줘"}, good,
                          dict(good, image_url="data:image/png;base64,iVBORw0KGgo=")]}], [2]))
        for value in ([good] * 5,
                      [dict(good, image_url="data:image/gif;base64,R0lG")],
                      [dict(good, image_url="data:image/jpeg;base64,***")],
                      [dict(good, image_url="data:image/jpeg;base64,")],
                      [dict(good, image_url="data:image/jpeg;base64," + "Q" * proxy.MAX_IMAGE_URL)],
                      [{"type": "image_url", "image_url": "data:image/jpeg;base64,/9j/"}],
                      [{"type": "input_file", "file_data": "QUJD"}]):
            with self.subTest(value=str(value)[:60]):
                self.assertFalse(proxy.text_inputs_only(value, [proxy.MAX_IMAGES]))
                with self.assertRaises(ValueError):
                    proxy.prepare_payload(dict(base, input=value))

    def test_health_and_rejections_never_contact_upstream(self):
        with mock.patch.object(proxy.http.client, "HTTPSConnection") as upstream:
            self.assertEqual(self.request("GET", "/health")[0], 200)
            self.assertEqual(self.request("POST", "https://invalid/v1/responses", "{}")[0], 404)
            self.assertEqual(self.request("CONNECT", "invalid:443")[0], 403)
            self.assertEqual(self.request("POST", "/v1/responses", '{"model":"other"}')[0], 400)
            self.assertEqual(self.request("POST", "/v1/responses", "{}", {"Transfer-Encoding": "chunked"})[0], 400)
            upstream.assert_not_called()

    def test_metadata_content_type_and_hourly_budget(self):
        self.assertEqual(proxy.upstream_headers({}, "fixture")["User-Agent"], "yaniko-bot/2026.9.11")
        body = json.dumps({"model": proxy.MODEL})
        with mock.patch.object(proxy.http.client, "HTTPSConnection") as upstream:
            self.assertEqual(self.request("POST", "/v1/responses", body, {"Content-Type": "text/plain"})[0], 415)
            for _ in range(proxy.MAX_REQUESTS_PER_HOUR):
                self.assertTrue(self.server.reserve_call())
            self.assertEqual(self.request("POST", "/v1/responses", body)[0], 429)
            upstream.assert_not_called()

    def test_forced_credentials_fixed_destination_and_sse(self):
        stream = (b'data: {"type":"response.completed",'
                  b'"response":{"model":"deepseek/deepseek-flash","status":"completed"}}\n\n')
        response = mock.Mock(status=200)
        response.getheader.return_value = "text/event-stream"
        response.read1.side_effect = [stream, b""]
        conn = mock.Mock(sock=None)
        conn.getresponse.return_value = response
        with mock.patch.object(proxy.http.client, "HTTPSConnection", return_value=conn) as factory:
            status, headers, body = self.request("POST", "/v1/responses", json.dumps({"model": proxy.MODEL}),
                {"Authorization": "Bearer attacker", "Host": "arbitrary.invalid", "User-Agent": "Hermes/fixture", "x-opencode-session": "fixture"})
        self.assertEqual((status, body), (200, stream))
        factory.assert_called_once()
        self.assertEqual(factory.call_args.args[0], model_profiles.LITELLM_HOST)
        args = conn.request.call_args.args
        self.assertEqual(args[:2], ("POST", "/v1/responses"))
        self.assertEqual(json.loads(args[2])['model'], 'deepseek/deepseek-flash')
        self.assertEqual(args[3]["Authorization"], "Bearer fixture-litellm-key")
        self.assertEqual(args[3]["User-Agent"], "yaniko-bot/2026.9.11")
        self.assertNotIn("Host", args[3])
        self.assertNotIn("x-opencode-session", args[3])
        self.assertEqual(headers["Transfer-Encoding"], "chunked")

    def test_upstream_errors_do_not_leak_body_or_redirect(self):
        response = mock.Mock(status=302)
        conn = mock.Mock(sock=None)
        conn.getresponse.return_value = response
        response.getheader.return_value = 'https://redirect.example.invalid/'
        with mock.patch.object(proxy.http.client, "HTTPSConnection", return_value=conn) as factory:
            status, headers, body = self.request("POST", "/v1/responses", json.dumps({"model": proxy.MODEL}))
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body), {"error": "upstream request rejected"})
        self.assertNotIn('Location', headers)
        factory.assert_called_once()
        response.getheader.assert_not_called()
        response.read1.assert_not_called()

    def test_busy_refuses_before_provider(self):
        self.server.slots.acquire()
        self.server.slots.acquire()
        with mock.patch.object(proxy.http.client, "HTTPSConnection") as upstream:
            self.assertEqual(self.request("POST", "/v1/responses", json.dumps({"model": proxy.MODEL}))[0], 429)
            upstream.assert_not_called()

    def test_connect_authority_and_framing_reject_before_network(self):
        with mock.patch.object(proxy, "connect_search") as upstream:
            for target in ("localhost:443", "127.0.0.1:443", "169.254.169.254:443", "[::1]:443",
                           "mcp.exa.ai:80", "mcp.exa.ai:443@evil", "mcp.exa.ai.evil:443",
                           "https://mcp.exa.ai:443", "other.example:443"):
                self.assertEqual(self.request("CONNECT", target)[0], 403)
            self.assertEqual(self.request("CONNECT", proxy.SEARCH_AUTHORITY, headers={"Content-Length": "0"})[0], 400)
            upstream.assert_not_called()

    def test_search_dns_requires_all_global_and_pins_numeric_address(self):
        public = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443))
        for address in ("127.0.0.1", "10.0.0.1", "100.64.0.1", "169.254.169.254", "224.0.0.1"):
            private = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))
            with mock.patch.object(proxy.socket, "getaddrinfo", return_value=[public, private]), \
                 mock.patch.object(proxy.socket, "socket") as create:
                with self.assertRaises(ValueError):
                    proxy.connect_search()
                create.assert_not_called()
        for address in ("::1", "fe80::1", "fd00::1", "::ffff:127.0.0.1"):
            private = (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443, 0, 0))
            with mock.patch.object(proxy.socket, "getaddrinfo", return_value=[private]), \
                 mock.patch.object(proxy.socket, "socket") as create:
                with self.assertRaises(ValueError):
                    proxy.connect_search()
                create.assert_not_called()
        with mock.patch.object(proxy.socket, "getaddrinfo", return_value=[public]) as resolve, \
             mock.patch.object(proxy.socket, "socket") as create:
            self.assertIs(proxy.connect_search(), create.return_value)
            create.return_value.connect.assert_called_once_with(("8.8.8.8", 443))
            self.assertEqual(resolve.call_count, 1)

    def test_allowed_connect_preserves_pipelined_binary_without_credentials(self):
        peer, remote = socket.socketpair()
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(3)
        remote.settimeout(3)
        try:
            with mock.patch.object(proxy, "connect_search", return_value=peer):
                client.connect(self.path)
                outbound = b"\x16\x03\x01\x00\x08opaque\x00\xff"
                client.sendall(b"CONNECT mcp.exa.ai:443 HTTP/1.1\r\nHost: mcp.exa.ai:443\r\nProxy-Authorization: ignored\r\n\r\n" + outbound)
                headers = b""
                while not headers.endswith(b"\r\n\r\n"):
                    headers += client.recv(1)
                self.assertTrue(headers.startswith(b"HTTP/1.1 200 "))
                self.assertNotIn(b"fixture-only", headers)
                self.assertEqual(remote.recv(100), outbound)
                inbound = b"\x17\x03\x03reply\x00\xff"
                remote.sendall(inbound)
                self.assertEqual(client.recv(100), inbound)
        finally:
            client.close()
            remote.close()

    def test_tunnel_byte_and_lifetime_bounds(self):
        client, relay_client = socket.socketpair()
        relay_peer, remote = socket.socketpair()
        remote.settimeout(2)
        def relay():
            try:
                proxy.relay_tunnel(relay_client, relay_peer, byte_limit=1024, seconds=1)
            finally:
                relay_client.close()
                relay_peer.close()
        thread = threading.Thread(target=relay)
        thread.start()
        client.sendall(b"x" * 2048)
        received = bytearray()
        while True:
            part = remote.recv(4096)
            if not part:
                break
            received.extend(part)
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(received, b"x" * 1024)
        client.close()
        remote.close()
        ends = socket.socketpair() + socket.socketpair()
        started = time.monotonic()
        try:
            proxy.relay_tunnel(ends[0], ends[2], seconds=0.03)
            self.assertLess(time.monotonic() - started, 1)
        finally:
            for endpoint in ends:
                endpoint.close()


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = self.temp.name + "/proxy.sock"
        self.server = proxy.Server(self.path, proxy.Handler)
        self.server.slots = threading.BoundedSemaphore(2)
        self.server.credential = "fixture-only-not-a-secret"
        self.server.image_credential = "fixture-only-not-a-secret"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def usage(self, total_in=1500, cached=1000, total_out=50):
        return {"input_tokens": total_in,
                "input_tokens_details": {"cached_tokens": cached},
                "output_tokens": total_out}

    def request(self, method, path, body=None, headers=None):
        client = UnixClient(self.path)
        merged = {"Content-Type": "application/json", "User-Agent": "Hermes/fixture", "x-opencode-session": "fixture"}
        merged.update(headers or {})
        client.request(method, path, body, merged)
        response = client.getresponse()
        result = response.status, dict(response.getheaders()), response.read()
        client.close()
        return result

    def completed(self, usage):
        return ('data: {"type":"response.completed","response":{"usage":%s}}\n\n'
                % json.dumps(usage)).encode()

    def test_usage_socket_serves_ledger_lines_to_allowed_peers(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = '{"ts":1,"model":"m1","input":100,"cached":10,"output":5}\n'
            with open(os.path.join(directory, 'usage-202609.jsonl'), 'w', encoding='utf-8') as stream:
                stream.write(fixture)
            path = os.path.join(directory, 'usage.sock')
            server = proxy.UsageServer(path, proxy.UsageHandler)
            server.ledger_dir = directory
            os.chmod(path, 0o666)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with mock.patch.object(proxy, 'USAGE_PEER_UIDS',
                                       frozenset({0, 1003, os.geteuid()})):
                    client = UnixClient(path)
                    client.request('GET', '/v1/usage-lines')
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader('Content-Type'), 'text/plain; charset=utf-8')
                    self.assertEqual(response.read().decode(), fixture)
                    client.close()
                    client = UnixClient(path)
                    client.request('GET', '/other')
                    self.assertEqual(client.getresponse().status, 404)
                    client.close()
                    client = UnixClient(path)
                    client.request('POST', '/v1/usage-lines', '{}')
                    self.assertEqual(client.getresponse().status, 403)
                    client.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_peer_uid_reports_local_uid(self):
        left, right = socket.socketpair()
        try:
            self.assertEqual(proxy.peer_uid(left), os.geteuid())
        finally:
            left.close()
            right.close()

class FailureTests(unittest.TestCase):
    setUp = ProxyTests.setUp
    tearDown = ProxyTests.tearDown
    request = ProxyTests.request

    def completed(self, status, error=None):
        response = {"status": status}
        if error is not None:
            response["error"] = error
        return ('data: {"type":"response.completed","response":%s}\n\n'
                % json.dumps(response)).encode()

    def test_astra_forwards_openai_responses_and_uses_paid_ember_on_failure(self):
        first, second = mock.Mock(sock=None), mock.Mock(sock=None)
        for conn, status in ((first, 'failed'), (second, 'completed')):
            response = conn.getresponse.return_value
            response.status = 200
            response.getheader.return_value = 'text/event-stream'
            response.read1.side_effect = [self.completed(status), b'']
        self.server.ledger_dir = self.temp.name
        with mock.patch.object(proxy.http.client, 'HTTPSConnection', side_effect=[first, second]):
            status, _, _ = self.request('POST', '/v1/responses', json.dumps(
                {'model': 'gpt-6.3-astra', 'reasoning': {'effort': 'high'}}))
        self.assertEqual(status, 200)
        args = first.request.call_args.args
        self.assertEqual(args[1], '/v1/responses')
        self.assertEqual(json.loads(args[2])['model'], 'openai/gpt-6.3-astra')
        self.assertEqual(json.loads(args[2])['reasoning']['effort'], 'high')
        fallback = json.loads(second.request.call_args.args[2])
        self.assertEqual(fallback['model'], 'opencode-go/muse-ember-1.1')
        self.assertEqual(fallback['reasoning'], {'effort': 'low'})
        self.assertTrue(fallback['session_id'].startswith('hermes-fallback-'))
        self.assertNotIn('service_tier', fallback)

    def test_only_failed_status_aborts(self):
        self.assertTrue(proxy.stream_failed(self.completed("failed", {"code": "server_error"})))
        self.assertTrue(proxy.stream_failed(json.dumps(
            {"type": "response.completed",
             "response": {"status": "failed"}}).encode()))
        for raw in (self.completed("completed"), self.completed("incomplete"),
                    self.completed("cancelled"),
                    b'data: {"type":"response.completed","response":{"status": 5}}\n\n',
                    b'data: {"type":"other"}\n\n', b'data: nope\n\n', b'', 'text'):
            with self.subTest(raw=raw[:24]):
                self.assertFalse(proxy.stream_failed(raw))

    def test_failed_completion_tries_fallback_before_error_delivery(self):
        stream = (b'data: {"type":"response.output_text.delta","delta":"hi"}\n\n'
                  + self.completed("failed", {"code": "server_error"}))
        connections = [mock.Mock(sock=None), mock.Mock(sock=None)]
        for conn in connections:
            response = conn.getresponse.return_value
            response.status = 200
            response.getheader.return_value = "text/event-stream"
            response.read1.side_effect = [stream, b""]
        fallback_closed = threading.Event()
        connections[-1].close.side_effect = fallback_closed.set
        self.server.ledger_dir = self.temp.name
        with mock.patch.object(proxy.http.client, "HTTPSConnection", side_effect=connections) as factory:
            status, _, body = self.request("POST", "/v1/responses", json.dumps({"model": proxy.MODEL}))
            self.assertTrue(fallback_closed.wait(2))
        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body), {'error': 'upstream unavailable'})
        self.assertEqual([call.args[0] for call in factory.call_args_list],
                         [model_profiles.LITELLM_HOST] * 2)
        for conn in connections:
            conn.request.assert_called_once()
        requests = [conn.request.call_args.args for conn in connections]
        self.assertEqual([json.loads(args[2])['model'] for args in requests],
                         ['deepseek/deepseek-flash', 'openai/gpt-6-luna'])
        self.assertEqual([args[3]['Authorization'] for args in requests],
                         ['Bearer fixture-litellm-key'] * 2)
        records = [json.loads(line) for file in Path(self.temp.name).glob('usage-*.jsonl')
                   for line in file.read_text().splitlines()]
        self.assertEqual([(row['model'], row['evidence']) for row in records],
                         [('deepseek-flash', 'unknown'), ('gpt-6-luna', 'unknown')])

    def test_responses_attempt_logs_incomplete_and_fallback_without_private_data(self):
        marker = 'fixture-private-content'
        primary_model = model_profiles.PROFILES['ember']['api_model']
        fallback_model = model_profiles.PROFILES['luna']['api_model']
        usage = {'input_tokens': 5000, 'output_tokens': 83,
                 'output_tokens_details': {'reasoning_tokens': 75}}
        frames = [
            {'type': 'response.incomplete', 'response': {
                'status': 'incomplete', 'model': primary_model, 'usage': usage, 'max_output_tokens': 128,
                'incomplete_details': {'reason': 'max_output_tokens', 'debug': marker},
                'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': marker}]}]}},
            {'type': 'response.completed', 'response': {
                'status': 'completed', 'model': fallback_model, 'usage': usage,
                'incomplete_details': {'reason': marker}}},
        ]
        connections = []
        for frame in frames:
            conn = mock.Mock(sock=None)
            response = conn.getresponse.return_value
            response.status = 200
            response.getheader.return_value = 'text/event-stream'
            response.read1.side_effect = [b'data: ' + json.dumps(frame).encode() + b'\n\n', b'']
            connections.append(conn)
        turn_id = 'a' * 32
        self.assertTrue(self.server.register_usage_turn(turn_id, 'discord'))
        self.server.ledger_dir = self.temp.name
        with (mock.patch.object(UnixClient, 'usage_turn', turn_id),
              mock.patch.object(proxy.http.client, 'HTTPSConnection', side_effect=connections),
              mock.patch('builtins.print') as printer):
            status, _, _ = self.request('POST', '/v1/responses', json.dumps({
                'model': model_profiles.PROFILES['ember']['model'], 'input': marker,
                'max_output_tokens': 4096, 'reasoning': {'effort': 'low'},
            }))
        self.assertEqual(status, 200)
        logs = [json.loads(call.args[0]) for call in printer.call_args_list]
        attempts = [row for row in logs if row['category'] == 'model_responses_attempt']
        self.assertEqual(len(attempts), 2)
        first, second = attempts
        self.assertEqual((first['terminal_event'], first['terminal_status'], first['incomplete_reason']),
                         ('response.incomplete', 'incomplete', 'max_output_tokens'))
        self.assertEqual((first['upstream_model'], first['output_cap'], first['reported_output_cap'],
                          first['reasoning_effort']), (primary_model, 4096, 128, 'low'))
        self.assertEqual((first['input_tokens'], first['output_tokens'], first['reasoning_tokens']),
                         (5000, 83, 75))
        self.assertEqual([(row['requested_profile'], row['attempt_profile'], row['attempt'], row['disposition'])
                          for row in attempts],
                         [('ember', 'ember', 1, 'fallback'), ('ember', 'luna-fallback', 2, 'returned')])
        self.assertEqual(first['turn_tag'], second['turn_tag'])
        self.assertEqual(second['incomplete_reason'], 'other')
        self.assertNotIn(marker, json.dumps(logs))
        self.assertNotIn(turn_id, json.dumps(logs))


if __name__ == "__main__":
    unittest.main()
