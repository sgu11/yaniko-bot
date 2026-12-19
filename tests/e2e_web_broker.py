"""Real Unix HTTP framing and fixed web-broker contracts; stub upstream I/O only.

Run with Oracle's pinned Python and --source for a reviewed source directory.
No model invocation, Discord send, credential access or public network request.
"""
import argparse
import http.client
import importlib.util
import json
from pathlib import Path
import select
import socket
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from importlib.machinery import SourceFileLoader
from unittest.mock import patch


def load(name, filename):
    spec = importlib.util.spec_from_loader(name, SourceFileLoader(name, str(filename)))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    args = parser.parse_args()
    helpers = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(helpers))
    import generated_image, image_profiles, model_profiles, generated_video, video_analysis, x_post, usage_ledger
    cpa = args.source / 'config/yaniko/bundled-plugins/cpa-x-search/__init__.py' if args.source else helpers / 'cpa_x_search.py'
    load('cpa_x_search', cpa)
    web = load('web_broker', args.source / 'config/yaniko/bundled-plugins/web-broker/__init__.py' if args.source else helpers / 'web_broker.py')
    proxy = load('web_broker_proxy', helpers / 'model-proxy.py' if args.source else Path('/usr/local/libexec/yaniko-bot-model-proxy'))
    assert proxy.web_broker is web
    for limit in (1800, 2800):
        for question, clause in (('청소년은 얼마야 site:example.org', '청소년 운임은 800원으로 동결. 정기권은 제외.'),
                                 ('child fare', 'The child fare remains 800 won. Season passes are excluded.')):
            assert web.evidence_excerpt(question, clause, limit) == clause
            for offset in (-18, -5, 0, 10):
                # Move a word or its condition across a fixed excerpt boundary.
                body = ('가' * (limit * 3 + offset) + clause + '나' * limit)
                excerpt = web.evidence_excerpt(question, body, limit)
                assert len(excerpt) <= limit and excerpt.count(clause) == 1
    hit = {'url': 'https://api-docs.deepseek.com/quick_start/pricing/', 'title': '가격표',
           'content': 'DeepSeek V4.1 Flash 가격', 'engines': ['google cse']}
    observed = []
    slots = {operation: threading.Barrier(9, timeout=4) for operation in ('search', 'extract')}
    release_slots = threading.Event()

    def upstream(port, method, path, payload=None, timeout=15):
        observed.append((port, method, path, payload, timeout))
        if port == 8888:
            assert method == 'GET' and path.startswith('/search?') and 'categories=' not in path
            assert f'timeout_limit={web.SEARCH_ENGINE_TIMEOUT}' in path and timeout == web.SEARCH_TIMEOUT
            if 'hold-search-' in path:
                slots['search'].wait()
                assert release_slots.wait(4)
            if 'no-results' in path:
                return {'results': [], 'unresponsive_engines': []}
            if 'engine-error' in path:
                return {'results': [], 'unresponsive_engines': [['google cse', 'CAPTCHA']]}
            if 'partial-search' in path:
                return {'results': [dict(hit, engines=['yahoo', 'duckduckgo'])],
                        'unresponsive_engines': [['naver', 'timeout']]}
            if 'http-error' in path:
                raise web.WebError('upstream_http', 429)
            return {'results': [hit], 'unresponsive_engines': []}
        assert port == 3002 and method == 'POST' and path == '/v2/scrape'
        assert payload['formats'] == ['markdown'] and 'maxAge' not in payload
        assert payload['onlyMainContent'] is True
        if '/hold-extract-' in payload['url']:
            slots['extract'].wait()
            assert release_slots.wait(4)
        if payload['url'].endswith('/source-denied'):
            return {'success': True, 'data': {'markdown': 'Forbidden', 'metadata': {'statusCode': 403}}}
        if payload['url'].endswith('/unsupported-kma'):
            return {'success': True, 'data': {'markdown': '서비스 이용에 불편을 드려 죄송합니다. ' * 30,
                    'metadata': {'statusCode': 200, 'sourceURL': payload['url']}}}
        if payload['url'].endswith('/raw-pdf'):
            content = '%PDF-1.7\n1 0 obj\nstream\n' + '\ufffd' * 80
        elif payload['url'].endswith('/unreadable'):
            content = '깨진 본문 ' + '\ufffd' * 30
        elif payload['url'].endswith('/control-bytes'):
            content = '바이너리 본문 ' + '\x01' * 30
        elif payload['url'].endswith('/long-exact'):
            content = '😀' * web.MAX_CHARS
        elif payload['url'].endswith('/long-over'):
            content = '😀' * (web.MAX_CHARS + 1)
        elif payload['url'].endswith('/parsed-pdf'):
            content = '# 일반용 전력 요금표\n\n| 기본요금 | 6,160원/kW |\n' + '문서 본문. ' * 40 + '\ufffd'
        elif payload['url'].endswith('/spa') and 'waitFor' not in payload:
            content = '한전ON 로딩 중'
        elif payload['url'].endswith('/thin'):
            content = '짧은 안내문'
        elif payload['url'].endswith('/retry-failed'):
            if 'waitFor' in payload:
                raise web.WebError('upstream_timeout')
            content = '원래 안내문'
        else:
            content = '일반용 전력\n\n| 기본요금 | 원/kW |\n' + '본문 근거. ' * 40
        if 'waitFor' in payload:
            assert payload['waitFor'] == 3000 and 6000 <= payload['timeout'] <= 25000
        return {'success': True, 'data': {'markdown': content,
                'metadata': {'title': '전기요금', 'sourceURL': payload['url'], 'statusCode': 200}}}

    with tempfile.TemporaryDirectory(prefix='web-broker-') as temp, patch.object(web, 'upstream', side_effect=upstream), \
            patch.object(web.socket, 'getaddrinfo', return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('1.1.1.1', 443))]):
        server = proxy.Server(temp + '/proxy.sock', proxy.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(endpoint, value, *, split=False, expected=200, incomplete=False, extra=b'', prefix=b''):
            body = json.dumps(value, ensure_ascii=False).encode()
            before = len(observed)
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(5)
                client.connect(temp + '/proxy.sock')
                header = prefix + (f'POST {endpoint} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n'
                          f'Content-Length: {len(body)}\r\nConnection: close\r\n').encode() + extra + b'\r\n'
                if split:
                    client.sendall(header)
                    cut = body.index('한'.encode()) + 1
                    client.sendall(body[:cut])
                    assert not select.select([client], [], [], 0.15)[0], 'answered before complete UTF-8 body'
                    client.sendall(body[cut:])
                else:
                    client.sendall(header + (body[:-1] if incomplete else body))
                client.shutdown(socket.SHUT_WR)
                reply = http.client.HTTPResponse(client)
                reply.begin()
                data = json.loads(reply.read())
                assert reply.status == expected, (reply.status, expected)
            if expected != 200:
                assert len(observed) == before, 'invalid request reached upstream'
            return data

        try:
            data = request('/v1/web/search', {'query': '한국 일반용 전기요금', 'limit': 5}, split=True)
            assert data['success'] and data['data']['web'][0]['engines'] == ['google cse']
            assert 'language=ko-KR' in observed[-1][2]
            assert 'engines=google+cse%2Cnaver%2Cyahoo%2Cduckduckgo' in observed[-1][2]
            assert data['data']['web'][0]['published_at'] is None
            assert data['data']['web'][0]['date_source'] == 'unavailable'
            data = request('/v1/web/search', {'query': 'partial-search', 'limit': 5})
            assert data['success'] and data['data']['web'][0]['engines'] == ['yahoo', 'duckduckgo']
            assert data['metadata']['engine_errors'] == [{'engine': 'naver', 'reason': 'timeout'}]
            data = request('/v1/web/search', {'query': 'http-error', 'limit': 5})
            assert data['error_category'] == 'upstream_http' and data['upstream_status'] == 429
            data = request('/v1/web/search', {'query': 'no-results', 'limit': 5})
            assert data['success'] and data['metadata']['outcome'] == 'no_results'
            data = request('/v1/web/search', {'query': 'engine-error', 'limit': 5})
            assert not data['success'] and data['error_category'] == 'engines_unavailable'
            supplement = {'query': 'Python TaskGroup', 'limit': 5, 'reason': 'source_gap', 'timeout_ms': 1200}
            turn = 'a' * 32
            prefix = b'HERMES-TURN ' + turn.encode() + b'\r\n'
            assert server.register_usage_turn(turn, 'other')
            server.litellm_credential = 'synthetic-key'
            with patch.object(proxy.http.client, 'HTTPSConnection') as https:
                connection = https.return_value
                connection.sock = None
                connection.getresponse.return_value = proxy.BufferedResponse(200, 'application/json', json.dumps({
                    'results': [{'url': 'http://127.0.0.1/', 'title': 'private'},
                                {'url': 'https://docs.python.org/3/library/asyncio-task.html',
                                 'title': 'TaskGroup', 'snippet': 'Structured concurrency', 'date': '2026-12-01'}]}).encode())
                request('/v1/web/search-supplement', supplement, expected=429)
                request('/v1/web/search-supplement', {**supplement, 'query': 'x' * 129}, expected=400, prefix=prefix)
                data = request('/v1/web/search-supplement', supplement, prefix=prefix)
                assert data['success'] and len(data['data']['web']) == 1
                assert data['data']['web'][0]['engines'] == ['deepseek']
                assert data['data']['web'][0]['published_at'] == '2026-12-01'
                data = request('/v1/web/search-supplement', supplement, expected=429, prefix=prefix)
                assert data['error_category'] == 'turn_limit'
                https.assert_called_once_with(proxy.LITELLM_HOST, timeout=1.2)
                method, route, body, headers = connection.request.call_args.args
                assert (method, route) == ('POST', '/v1/search/deepseek-search')
                assert json.loads(body) == {'query': 'Python TaskGroup', 'max_results': 5, 'need_content': False}
                assert headers['Authorization'] == 'Bearer synthetic-key'
            server.release_usage_turn(turn)
            review = {'query': '전기요금', 'limit': 3, 'review': True}
            request('/v1/web/search', {**review, 'review': 1}, expected=400)
            request('/v1/web/search', {**review, 'documents': ['untrusted']}, expected=400)
            request('/v1/web/search', {**review, 'model': web.GEMINI_DECISION_MODEL}, expected=400)
            request('/v1/web/search', {**review, 'cross_check': 1}, expected=400)
            request('/v1/web/search', {'query': '운임', 'limit': 3, 'cross_check': True}, expected=400)
            with patch.object(proxy.http.client, 'HTTPSConnection') as https:
                conn = https.return_value
                conn.sock = None
                conn.getresponse.side_effect = [
                    proxy.BufferedResponse(200, 'application/json', json.dumps({
                        'model': 'jev-1.14', 'answers': {
                            '0': {'type': 'noul', 'noul': 0.9}, 'enough': {'type': 'noul', 'noul': 0.2}}
                    }).encode()),
                    proxy.BufferedResponse(200, 'application/json', json.dumps({'results': [
                        {'url': 'http://127.0.0.1/', 'content': 'untrusted'},
                        {'url': 'https://example.org/rates', 'title': '조건', 'content': '주말 요금'}
                    ]}).encode()),
                ]
                assert not request('/v1/web/search', review)['metadata'].get('review')
                assert server.register_usage_turn(turn, 'other')
                data = request('/v1/web/search', review, prefix=prefix)
                assert data['metadata']['review'] == {'judged': True, 'gap': True, 'supplemented': True, 'reads': 1}
                assert [r['source_excerpt'][:2] for r in data['data']['web']] == ['일반', '주말']
                assert [c.args[1] for c in conn.request.call_args_list] == ['/v1/systemone', '/v1/search/deepseek-search']
                judge, extra = [json.loads(c.args[2]) for c in conn.request.call_args_list]
                assert judge['model'] == web.JEV_MODEL and set(judge['questions']) == {'0', 'enough'}
                assert '일반용' in judge['state'] and extra['need_content'] is True
                assert not request('/v1/web/search', review, prefix=prefix)['metadata'].get('review')
                request('/v1/web/search-supplement', supplement, expected=429, prefix=prefix)
                assert conn.request.call_count == 2
                server.release_usage_turn(turn)
                # A shortened search retains the turn's constraints. Reject Jev receipts for Gemini.
                for model in ('gemini-decision-2', 'jev-1.14'):
                    assert server.register_usage_turn(turn, 'other')
                    conn.reset_mock()
                    conn.getresponse.side_effect = [proxy.BufferedResponse(200, 'application/json', json.dumps({
                        'model': model, 'answers': {'0': {'type': 'noul', 'noul': 0.9},
                                                    'enough': {'type': 'noul', 'noul': 0.9}}
                    }).encode())]
                    data = request('/v1/web/search', {**review, 'cross_check': True}, prefix=prefix)
                    assert data['metadata']['review']['judged'] == (model == 'gemini-decision-2')
                    assert not data['metadata']['review']['gap'] and data['data']['web'][0]['source_excerpt']
                    assert conn.request.call_count == 1
                    body = json.loads(conn.request.call_args.args[2])
                    assert body['model'] == web.GEMINI_DECISION_MODEL and body['state'] == judge['state']
                    server.release_usage_turn(turn)
                assert server.register_usage_turn(turn, 'other')
                conn.getresponse.side_effect = TimeoutError()
                data = request('/v1/web/search', {**review, 'query': '전기요금 분기별 비교'}, prefix=prefix)
                assert not data['metadata']['review']['judged'] and data['data']['web'][0]['source_excerpt']
                assert json.loads(conn.request.call_args.args[2])['model'] == web.GEMINI_DECISION_MODEL
                server.release_usage_turn(turn)
            batch = {'query': 'Python TaskGroup 공식', 'limit': 3, 'prefetch': True}
            request('/v1/web/search', batch, expected=429)
            request('/v1/web/search', {**batch, 'query': 'https://example.com/'}, expected=400)
            request('/v1/web/search', {**batch, 'review': True}, expected=400)
            with patch.object(proxy.http.client, 'HTTPSConnection') as https:
                conn = https.return_value
                conn.sock = None
                conn.getresponse.side_effect = [
                    proxy.BufferedResponse(200, 'application/json', json.dumps({
                        'model': web.PLANNER_MODEL, 'status': 'completed',
                        'output': [{'type': 'message', 'content': [{'type': 'output_text',
                            'text': json.dumps({'queries': ['Python task groups', 'http://localhost/']})}]}],
                        'usage': {'input_tokens': 40, 'output_tokens': 12,
                                  'output_tokens_details': {'reasoning_tokens': 0}},
                    }).encode()),
                    proxy.BufferedResponse(200, 'application/json', json.dumps({
                        'model': 'jev-1.14', 'answers': {
                            '0': {'type': 'noul', 'noul': 0.9}, 'enough': {'type': 'noul', 'noul': 0.9}}
                    }).encode()),
                ]
                assert server.register_usage_turn(turn, 'other')
                data = request('/v1/web/search', batch, prefix=prefix)
                assert data['metadata']['searches'] == 2 and data['metadata']['review']['judged']
                assert data['data']['web'][0]['source_excerpt']
                assert [c.args[1] for c in conn.request.call_args_list] == ['/v1/responses', '/v1/systemone']
                planner_body = json.loads(conn.request.call_args_list[0].args[2])
                assert planner_body['reasoning'] == {'effort': 'none'} and planner_body['store'] is False
                assert planner_body['text'] == {'format': {'type': 'json_object'}}
                request('/v1/web/search', batch, expected=429, prefix=prefix)
                server.release_usage_turn(turn)
                assert server.register_usage_turn(turn, 'other')
                conn.getresponse.side_effect = TimeoutError()
                data = request('/v1/web/search', batch, prefix=prefix)
                assert data['metadata']['searches'] == 1 and data['data']['web'][0]['source_excerpt']
                server.release_usage_turn(turn)
            for value in ({'query': 'x', 'limit': 5, 'host': 'localhost'}, {'query': 'x', 'limit': True}, {'query': '', 'limit': 5}):
                request('/v1/web/search', value, expected=400)
            for url in ('http://127.0.0.1/', 'http://169.254.169.254/', 'http://100.64.0.1/',
                        'http://[::1]/', 'file:///etc/passwd', 'https://user:password@example.com/', 'https://example.com:3002/'):
                request('/v1/web/extract', {'url': url}, expected=400)
            data = request('/v1/web/extract', {'url': 'https://example.com/'})
            assert data['success'] and data['data']['metadata']['backend'] == 'firecrawl'
            assert '일반용' in data['data']['content'] and '\ufffd' not in data['data']['content']
            assert not data['data']['metadata']['render_wait_retry']
            data = request('/v1/web/extract', {'url': 'https://example.com/', 'fast': True})
            assert data['success'] and observed[-1][3]['timeout'] == web.FAST_SCRAPE_TIMEOUT * 1000
            request('/v1/web/extract', {'url': 'https://example.com/', 'fast': 1}, expected=400)
            data = request('/v1/web/extract', {'url': 'https://www.weather.go.kr/w/typhoon/typ-now.do'})
            assert data['success'] and observed[-1][3]['url'] == 'https://www.weather.go.kr/w/hazard/typhoon.do'
            assert data['data']['url'] == 'https://www.weather.go.kr/w/hazard/typhoon.do'
            data = request('/v1/web/extract', {'url': 'https://www.weather.go.kr/unsupported-kma'})
            assert not data['success'] and data['error_category'] == 'source_error_page'
            data = request('/v1/web/extract', {'url': 'https://example.com/long-exact'})
            assert data['success'] and len(data['data']['content']) == web.MAX_CHARS
            assert data['data']['content'] == data['data']['raw_content'] and not data['data']['metadata']['truncated']
            data = request('/v1/web/extract', {'url': 'https://example.com/long-over'})
            assert data['success'] and data['data']['content'].endswith(web.TRUNCATION_NOTICE)
            assert data['data']['content'] == data['data']['raw_content'] and data['data']['metadata']['truncated']
            for suffix, category in (('raw-pdf', 'binary_content'), ('unreadable', 'unreadable_content'),
                                     ('control-bytes', 'unreadable_content')):
                before = len(observed)
                data = request('/v1/web/extract', {'url': 'https://example.com/' + suffix})
                assert len(observed) == before + 1 and data['error_category'] == category
                assert not data['success'] and 'data' not in data
            data = request('/v1/web/extract', {'url': 'https://example.com/parsed-pdf'})
            assert data['success'] and '6,160' in data['data']['content']
            before = len(observed)
            data = request('/v1/web/extract', {'url': 'https://example.com/spa'})
            assert len(observed) == before + 2 and data['success']
            assert data['data']['metadata']['render_wait_retry'] and not data['data']['metadata']['thin_content']
            before = len(observed)
            data = request('/v1/web/extract', {'url': 'https://example.com/thin'})
            assert len(observed) == before + 2 and data['data']['metadata']['thin_content']
            before = len(observed)
            data = request('/v1/web/extract', {'url': 'https://example.com/retry-failed'})
            assert len(observed) == before + 2 and data['data']['content'] == '원래 안내문'
            assert data['data']['metadata']['render_retry_error'] == 'upstream_timeout'
            before = len(observed)
            data = request('/v1/web/extract', {'url': 'https://example.com/source-denied'})
            assert len(observed) == before + 1 and data['error_category'] == 'source_http'
            before = len(observed)
            with patch.object(web, 'EXTRACT_TIMEOUT', 6):
                data = request('/v1/web/extract', {'url': 'https://example.com/thin'})
            assert len(observed) == before + 1 and not data['data']['metadata']['render_wait_retry']
            request('/v1/web/search', {'query': '한국', 'limit': 5}, expected=400, incomplete=True)
            request('/v1/web/search', {'query': 'x', 'limit': 5}, expected=400, extra=b'Content-Length: 2\r\n')
            request('/v1/web/search', {'query': 'x', 'limit': 5}, expected=400, extra=b'Transfer-Encoding: chunked\r\n')
            with patch.object(web.socket, 'getaddrinfo', return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))]):
                data = request('/v1/web/extract', {'url': 'https://example.com/'})
                assert not data['success'] and data['error_category'] == 'url_not_public'
            with ThreadPoolExecutor(max_workers=16) as pool:
                try:
                    searches = [pool.submit(request, '/v1/web/search', {'query': f'hold-search-{index}', 'limit': 5})
                                for index in range(8)]
                    slots['search'].wait()
                    extracts = [pool.submit(request, '/v1/web/extract', {'url': f'https://example.com/hold-extract-{index}'})
                                for index in range(8)]
                    slots['extract'].wait()
                    busy_search = request('/v1/web/search', {'query': 'overflow', 'limit': 5}, expected=429)
                    busy_extract = request('/v1/web/extract', {'url': 'https://example.com/overflow'}, expected=429)
                    assert busy_search['error_category'] == busy_extract['error_category'] == 'busy'
                finally:
                    release_slots.set()
                assert all(call.result()['success'] for call in searches + extracts)
            server.web_calls.extend([__import__('time').monotonic()] * proxy.WEB_REQUESTS_PER_HOUR)
            request('/v1/web/search', {'query': 'x', 'limit': 5}, expected=429)
            print(json.dumps({'passed': True, 'contracts': ['fragmented_utf8', 'fixed_engines', 'normal_empty',
                  'engine_failure', 'registered_turn_supplement', 'parallel_prefetch', 'fetch_markdown', 'thin_spa_retry', 'thin_flag', 'retry_failure_preserved',
                  'source_failure_no_retry', 'retry_budget', 'binary_content_rejected', 'unreadable_content_rejected',
                  'parsed_pdf_preserved', 'long_unicode_envelope', 'truncation_disclosed',
                  'public_urls', 'dns_private', 'framing', 'independent_eight_search_and_extract_slots', 'hourly_budget']}))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == '__main__':
    main()
