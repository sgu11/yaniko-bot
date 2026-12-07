import copy
import http.client
import importlib.util
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts/yaniko'))
import generated_image
import image_tasks
import cpa_x_search as search
import x_post

spec = importlib.util.spec_from_file_location('cpa_x_proxy', Path(__file__).parents[1] / 'scripts/yaniko/model-proxy.py')
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)
URL = 'https://x.com/NASA/status/2098520709056065990'
REQUEST = {'query': 'Crew-12', 'allowed_x_handles': ['NASA'], 'from_date': '2026-09-01', 'to_date': '2026-09-12'}


def response():
    return {'status': 'completed', 'model': 'grok-4.7-build',
            'usage': {'input_tokens': 100, 'output_tokens': 20,
                      'server_side_tool_usage_details': {'x_search_calls': 1}},
            'output': [{'type': 'reasoning', 'encrypted_content': 'never-forward'},
                       {'type': 'message', 'role': 'assistant', 'content': [
                           {'type': 'output_text', 'text': '공개 검색 요약', 'annotations': [
                               {'type': 'url_citation', 'url': URL}]}]}]}


class ContractTests(unittest.TestCase):
    def test_id_citations_fail_closed_on_missing_or_wrong_identity(self):
        item = response()
        item['output'][1]['content'][0]['annotations'][0]['url'] = URL.replace('/NASA/', '/i/')
        for request, resolver in [
                ({'query': 'NASA'}, None),
                (REQUEST, mock.Mock(return_value=URL.replace('/NASA/', '/Other/'))),
                (REQUEST, mock.Mock(return_value=URL.replace('2098520709056065990', '123'))),
                (REQUEST, mock.Mock(return_value=URL.replace('/NASA/', '/i/'))),
                (dict(REQUEST, to_date='2026-09-02'), mock.Mock(return_value=URL)),
                (REQUEST, mock.Mock(side_effect=ValueError('post_unavailable')))]:
            with self.subTest(request=request, resolver=resolver), self.assertRaises(ValueError):
                search.project_result(item, request, resolve_post=resolver)

    def test_briefing_maps_kst_day_to_wider_utc_window(self):
        self.assertIn('UTC+9', search.BRIEFING)
        body = search.provider_request({'query': 'tibo 리셋'})
        self.assertIn('UTC+9', body['input'][0]['content'])

    def test_single_utc_day_window_still_rejects_out_of_window_citation(self):
        import datetime
        item = response()
        created = datetime.datetime.fromtimestamp(
            ((2098520709056065990 >> 22) + 1288834974657) / 1000,
            datetime.timezone.utc).date()
        request = dict(REQUEST, from_date=(created + datetime.timedelta(days=1)).isoformat(),
                       to_date=(created + datetime.timedelta(days=1)).isoformat())
        with self.assertRaises(ValueError):
            search.project_result(item, request, resolve_post=mock.Mock(return_value=URL))

    def test_invalid_requests_never_call_network(self):
        for args in ({}, {'query': ''}, {'query': 'x\ny'}, {'query': 'x' * 801},
                     {'query': 'x', 'model': 'another'}, {'query': 'x', 'tools': []},
                     {'query': 'x', 'allowed_x_handles': ['@NASA']},
                     {'query': 'x', 'from_date': '2026-02-30'},
                     {'query': 'x', 'from_date': '2026-09-12', 'to_date': '2026-09-01'}):
            with mock.patch.object(search.http.client, 'HTTPConnection') as connection:
                self.assertFalse(json.loads(search.handle_search(args))['ok'])
                connection.assert_not_called()

class UnixClient(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(3)
        self.sock.connect(self.host)


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.server = proxy.Server(self.temp.name + '/proxy.sock', proxy.Handler)
        self.server.image_credential = 'fixture-cpa-credential'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.thread.join(); self.temp.cleanup()

    def call(self, payload=REQUEST, headers=None):
        client = UnixClient(self.server.server_address)
        client.request('POST', search.PATH, json.dumps(payload), headers or {'Content-Type': 'application/json'})
        reply = client.getresponse(); result = reply.status, json.loads(reply.read()); client.close()
        return result

    def upstream(self, value=None):
        reply = mock.Mock(status=200)
        reply.getheader.return_value = 'application/json'
        reply.read1 = io.BytesIO(json.dumps(value if value is not None else response()).encode()).read1
        connection = mock.Mock(); connection.getresponse.return_value = reply
        return connection

    def test_fixed_route_credentials_usage_and_plugin_boundary(self):
        connection = self.upstream()
        with mock.patch.object(proxy.http.client, 'HTTPSConnection', return_value=connection) as make, \
                mock.patch.object(proxy, 'record_usage', return_value=True) as ledger:
            code, result = self.call(headers={'Content-Type': 'application/json', 'Authorization': 'untrusted', 'Cookie': 'untrusted'})
        self.assertEqual(code, 200)
        self.assertEqual(make.call_args.args[0], 'cpa.example.invalid')
        self.assertEqual(make.call_args.kwargs['timeout'], 90)
        args = connection.request.call_args.args
        self.assertEqual(args[:2], ('POST', '/v1/responses'))
        self.assertEqual(args[3], {'Content-Type': 'application/json', 'Authorization': 'Bearer fixture-cpa-credential'})
        self.assertEqual(ledger.call_args.args[1], 'grok-4.7')
        self.assertEqual(ledger.call_args.args[2]['input'], 100)
        local = mock.Mock(); local.getresponse.return_value.status = 200
        local.getresponse.return_value.getheader.return_value = 'application/json'
        local.getresponse.return_value.read.return_value = json.dumps(result).encode()
        with mock.patch.object(search.http.client, 'HTTPConnection', return_value=local):
            self.assertEqual(json.loads(search.handle_search(REQUEST))['citations'], [URL])
        self.assertEqual(local.request.call_args.args[1], search.PATH)
        self.assertEqual(search.SEARCH_TIMEOUT + 5, 95)

    def test_cookie_identity_resolution_and_failure_boundary(self):
        generic = URL.replace('/NASA/', '/i/')
        for failure in (None, ValueError('post_unavailable'), TimeoutError()):
            item = response()
            item['output'][1]['content'][0]['annotations'][0]['url'] = generic
            connection = self.upstream(item)
            with mock.patch.object(proxy.http.client, 'HTTPSConnection', return_value=connection), \
                    mock.patch.object(proxy, 'record_usage', return_value=True), \
                    mock.patch.object(proxy.x_post, 'fetch_post', return_value={'post': {'url': URL}}, side_effect=failure) as fetch:
                code, result = self.call()
            connection.request.assert_called_once()
            fetch.assert_called_once()
            self.assertEqual(fetch.call_args.args, ({'url': generic, 'include_replies': False},))
            self.assertEqual(fetch.call_args.kwargs['unix_socket'], proxy.X_SOCKET)
            self.assertTrue(fetch.call_args.kwargs['cookie_only'])
            self.assertGreater(fetch.call_args.kwargs['timeout'], 0)
            self.assertLessEqual(fetch.call_args.kwargs['timeout'], 60)
            if failure is None:
                self.assertEqual((code, result['citations']), (200, [URL]))
            else:
                self.assertEqual(code, 502)
                self.assertEqual(result['error_category'], 'x_research_timeout' if isinstance(failure, TimeoutError) else 'x_research_sources_unverified')
            self.assertTrue(self.server.x_research_slot.acquire(blocking=False))
            self.server.x_research_slot.release()

    def test_bad_framing_and_model_expansion_are_rejected(self):
        with mock.patch.object(proxy.http.client, 'HTTPSConnection') as make:
            self.assertEqual(self.call(dict(REQUEST, model='other'))[0], 400)
            self.assertEqual(self.call(headers={'Content-Type': 'text/plain'})[0], 400)
            self.assertEqual(self.call(headers={'Content-Type': 'application/json', 'Transfer-Encoding': 'chunked'})[0], 400)
            make.assert_not_called()

    def test_single_slot_and_hourly_limit(self):
        self.server.x_research_slot.acquire()
        self.assertEqual(self.call()[0], 429)
        self.server.x_research_slot.release()
        for _ in range(20):
            self.assertTrue(self.server.reserve_x_research())
        self.assertEqual(self.call()[0], 429)

    def test_failed_source_check_counts_tokens_but_does_not_retry(self):
        value = response(); value['output'][1]['content'][0]['annotations'] = []
        connection = self.upstream(value)
        with mock.patch.object(proxy.http.client, 'HTTPSConnection', return_value=connection), \
                mock.patch.object(proxy, 'record_usage', return_value=True) as ledger:
            code, result = self.call()
        self.assertEqual(code, 502)
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_category'], 'x_research_sources_unverified')
        connection.request.assert_called_once()
        ledger.assert_called_once()
        self.assertTrue(self.server.x_research_slot.acquire(blocking=False))
        self.server.x_research_slot.release()

    def test_upstream_error_body_is_not_exposed(self):
        for mode, category in (('http', 'x_research_upstream_unavailable'),
                               ('timeout', 'x_research_timeout'),
                               ('json', 'x_research_invalid_response')):
            with self.subTest(mode=mode):
                connection = self.upstream()
                if mode == 'http':
                    connection.getresponse.return_value.status = 401
                elif mode == 'timeout':
                    connection.getresponse.side_effect = TimeoutError('do not expose provider detail')
                else:
                    connection.getresponse.return_value.read1 = io.BytesIO(b'not JSON').read1
                with mock.patch.object(proxy.http.client, 'HTTPSConnection', return_value=connection), \
                        mock.patch.object(proxy, 'safe_diagnostic') as log:
                    code, result = self.call()
                self.assertEqual((code, result), (502, {'ok': False, 'error_category': category}))
                log.assert_any_call(category)
                connection.request.assert_called_once()
        for category in (*search.ERRORS, 'untrusted upstream detail'):
            local = mock.Mock()
            local.getresponse.return_value.status = 502
            local.getresponse.return_value.getheader.return_value = 'application/json'
            local.getresponse.return_value.read.return_value = json.dumps(
                {'ok': False, 'error_category': category, 'detail': 'never forward'}).encode()
            with mock.patch.object(search.http.client, 'HTTPConnection', return_value=local) as factory:
                result = json.loads(search.handle_search(REQUEST))
            self.assertEqual(result, {'ok': False, 'error_category':
                category if category in search.ERRORS else 'x_research_unavailable'})
            self.assertEqual(factory.call_args.kwargs['timeout'], 95)
            local.request.assert_called_once()


if __name__ == '__main__':
    unittest.main()
