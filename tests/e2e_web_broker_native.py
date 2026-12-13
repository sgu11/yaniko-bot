"""Native provider HTTP and Exa fallback acceptance in the pinned Hermes image.

An operator can supply candidate source strings as CANDIDATE_WEB and
CANDIDATE_KEYLESS in the exec namespace. Otherwise use installed artifacts.
Only loopback synthetic I/O; no model call, private memory or Discord send.
"""
import importlib.util
from concurrent.futures import ThreadPoolExecutor
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading
import types

if '--fresh-cache' in sys.argv:
    sys.path.insert(0, '/opt/hermes')
    from tools.web_result_cache import cache_enabled, search_memo
    assert not cache_enabled()
    search_memo.store('web_broker', 'synthetic-freshness-fixture', 5,
                      {'success': True, 'data': {'web': [{'url': 'https://example.com/'}]}})
    assert search_memo.lookup('web_broker', 'synthetic-freshness-fixture', 5) is None

sys.path.insert(0, '/opt/hermes')
from plugins.web import keyless_mcp
if 'CANDIDATE_KEYLESS' in globals():
    exec(compile(CANDIDATE_KEYLESS, 'keyless_mcp.py', 'exec'), keyless_mcp.__dict__)
web = types.ModuleType('web_broker_native')
source = globals().get('CANDIDATE_WEB') or Path('/opt/yaniko-bot/bundled-plugins/web-broker/__init__.py').read_text()
exec(compile(source, 'web_broker.py', 'exec'), web.__dict__)


class Context:
    def register_web_search_provider(self, provider):
        self.provider = provider


observed = []
official = {'url': 'https://docs.python.org/3/library/asyncio-task.html', 'title': 'TaskGroup',
            'description': 'Python standard library', 'position': 1, 'engines': ['deepseek']}
extract_barrier = threading.Barrier(5, timeout=5)
release_slow_extract = threading.Event()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        value = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        observed.append(self.path)
        if self.path == '/mcp':
            args = value['params']['arguments']
            quota = args.get('query') == 'quota' or 'urls' in args
            text = ("You've hit Exa's free MCP rate limit." if quota else
                    'Title: Official\nURL: https://example.com/\nHighlights:\nverified')
            result = {'jsonrpc': '2.0', 'id': 1, 'result': {'content': [{'type': 'text', 'text': text}]}}
        elif self.path.endswith('/search-supplement'):
            assert 0 < value['timeout_ms'] <= 2000
            if value['query'] in ('fallback', 'quota'):
                result = {'success': False, 'error_category': 'upstream_timeout'}
            else:
                assert value['reason'] == ('source_gap' if 'site:' in value['query'] else 'no_results')
                result = {'success': True, 'data': {'web': [official, dict(official, url=official['url'] + '#task-groups')]}}
        elif self.path.endswith('/search'):
            query = value['query']
            empty = query in ('empty', 'x' * 129)
            result = {'success': False, 'error_category': 'upstream_timeout'} if query in ('fallback', 'quota') else {
                'success': True, 'data': {'web': [] if empty else [{'url': 'https://example.com/', 'title': '한국어', 'description': '공식', 'position': 1, 'engines': ['naver']}]},
                'metadata': {'backend': 'searxng', 'outcome': 'no_results' if empty else 'results'}}
        else:
            url = value['url']
            if '/parallel-' in url:
                extract_barrier.wait()
            if url.endswith('/deadline-slow'):
                assert value.get('fast') is True
                assert release_slow_extract.wait(5)
            category = 'binary_content' if url.endswith('/binary') else 'upstream_timeout'
            result = {'success': False, 'error_category': category} if url.endswith(('/fallback', '/binary', '/parallel-fallback')) else {
                'success': True, 'data': {'url': url, 'title': '요금표', 'content': '일반용 전력',
                                        'raw_content': '일반용 전력', 'metadata': {'backend': 'firecrawl'}}}
        body = json.dumps(result, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            if not value.get('url', '').endswith('/deadline-slow'):
                raise


server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    web.BROKER_PORT = server.server_port
    keyless_mcp.EXA_MCP_URL = f'http://127.0.0.1:{server.server_port}/mcp'
    context = Context()
    web.register(context)
    provider = context.provider
    assert provider.name == 'web_broker' and provider.supports_extract()
    result = provider.search('한국 전기요금')
    assert result['success'] and result['data']['web'][0]['title'] == '한국어'
    before = len(observed)
    result = provider.search('empty')
    assert result['success'] and result['data']['web'] == [official]
    assert result['metadata']['backend'] == 'deepseek' and result['metadata']['supplement_reason'] == 'no_results'
    assert observed[before:] == ['/v1/web/search', '/v1/web/search-supplement']
    before = len(observed)
    result = provider.search('x' * 129)
    assert result['success'] and not result['data']['web'] and observed[before:] == ['/v1/web/search']
    result = provider.search('TaskGroup site:docs.python.org')
    assert [row['engines'] for row in result['data']['web']] == [['deepseek'], ['naver']]
    assert result['metadata']['supplement_reason'] == 'source_gap'
    before = len(observed)
    assert provider.search('example site:example.com')['success']
    assert observed[before:] == ['/v1/web/search']
    result = provider.search('fallback')
    assert result['success'] and result['metadata']['backend'] == 'exa' and result['data']['web'][0]['url'] == 'https://example.com/'
    before = len(observed)
    result = provider.search_brief('fallback', timeout=1)
    assert result['error_category'] == 'upstream_timeout' and observed[before:] == ['/v1/web/search', '/v1/web/search-supplement']
    result = provider.search('quota')
    assert not result['success'] and result['error_category'] == 'exa_rate_limited'
    result = provider.extract(['https://example.com/'])
    assert result[0]['content'] == '일반용 전력' and result[0]['metadata']['backend'] == 'firecrawl'
    # Hermes web-tool projection drops metadata.
    from tools import web_tools_truncate as truncate
    long_page = '長文🙂' * 10000
    metrics = {'pages_truncated': 0, 'truncation_metrics': []}
    rows = [{'url': 'https://example.com/long', 'title': '', 'content': long_page, 'raw_content': long_page}]
    truncate._truncate_results(rows, 40000, metrics)
    assert truncate._trim_results(rows)[0]['content'] == long_page and metrics['pages_truncated'] == 0
    capped = '長' * 40000 + web.TRUNCATION_NOTICE
    rows = [{'url': 'https://example.com/long', 'title': '', 'content': capped, 'raw_content': capped}]
    old_store = truncate._store_full_text
    try:
        truncate._store_full_text = lambda *_: None
        truncate._truncate_results(rows, 40000, metrics)
    finally:
        truncate._store_full_text = old_store
    assert web.TRUNCATION_NOTICE.strip() in truncate._trim_results(rows)[0]['content']
    result = provider.extract(['https://example.com/fallback'])
    assert result[0]['error'] == 'exa_rate_limited' and not result[0]['content']
    before = len(observed)
    result = provider.extract(['https://example.com/binary'])
    assert observed[before:] == ['/v1/web/extract', '/mcp']
    assert result[0]['error'] == 'exa_rate_limited' and not result[0]['content']
    assert result[0]['metadata']['fallback_reason'] == 'binary_content'
    urls = [f'https://example.com/parallel-{name}' for name in ('first', 'second', 'fallback', 'fourth', 'fifth')]
    before = len(observed)
    pages = provider.extract(urls)
    assert [page['url'] for page in pages] == urls
    assert [bool(page.get('content')) for page in pages] == [True, True, False, True, True]
    assert pages[2]['error'] == 'exa_rate_limited' and pages[2]['metadata']['fallback_reason'] == 'upstream_timeout'
    assert observed[before:].count('/v1/web/extract') == 5 and observed[before:].count('/mcp') == 1
    original_budget = web.EXTRACT_BATCH_BUDGET
    try:
        web.EXTRACT_BATCH_BUDGET = 0.5
        urls = ['https://example.com/deadline-slow', 'https://example.com/deadline-ready']
        pages = provider.extract(urls)
        assert not release_slow_extract.is_set()
        assert [page['url'] for page in pages] == urls
        assert pages[0]['error'] == 'extract_deadline' and pages[1]['content']
    finally:
        release_slow_extract.set()
        web.EXTRACT_BATCH_BUDGET = original_budget
    original_search, original_extract = keyless_mcp.exa_search_keyless, keyless_mcp.exa_extract_keyless
    def unavailable(*args, **kwargs):
        raise TimeoutError('synthetic private upstream error')
    try:
        keyless_mcp.exa_search_keyless = unavailable
        keyless_mcp.exa_extract_keyless = unavailable
        failed_context = Context()
        web.register(failed_context)
        result = failed_context.provider.search('fallback')
        assert not result['success'] and result['error_category'] == 'exa_unavailable'
        assert result['metadata']['fallback_reason'] == 'upstream_timeout'
        result = failed_context.provider.extract(['https://example.com/fallback'])
        assert result[0]['error'] == 'exa_unavailable' and 'synthetic private' not in json.dumps(result)
    finally:
        keyless_mcp.exa_search_keyless, keyless_mcp.exa_extract_keyless = original_search, original_extract
    before = len(observed)
    result = provider.extract(['http://127.0.0.1/', 'file:///etc/passwd'])
    assert all(page['error'] == 'url_not_public' for page in result) and len(observed) == before
    provider.set_topic_research(True)
    with ThreadPoolExecutor(max_workers=6) as pool:
        first_results = list(pool.map(provider.search, [f'initial {index}' for index in range(3)]))
        assert all(row['success'] for row in first_results)
        assert provider.available_topic_lookups() == {'search', 'extract'}
        results = list(pool.map(provider.search, [f'follow-up {index}' for index in range(6)]))
    assert sum(row['success'] for row in results) == 5
    assert all(row.get('error_category') == 'topic_research_limit' for row in results if not row['success'])
    assert any('본문 조회 도구가 남아 있으면' in row.get('note', '') for row in results)
    assert observed[before:] == ['/v1/web/search'] * 8
    assert provider.available_topic_lookups() == {'extract'}
    before = len(observed)
    pages = provider.extract([f'https://example.com/page{index}' for index in range(8)])
    assert all(page['content'] for page in pages[:6])
    assert all(page['error'] == 'topic_research_limit' for page in pages[6:])
    assert observed[before:] == ['/v1/web/extract'] * 6
    before = len(observed)
    original_time = web.time
    try:
        web.time = types.SimpleNamespace(monotonic=lambda: 0)
        provider.set_topic_research(True)
        web.time = types.SimpleNamespace(monotonic=lambda: web.TOPIC_LOOKUP_WINDOW)
        late = provider.search('late')
        assert late['error_category'] == 'topic_research_limit' and late['note'] == web.LIMIT_NOTE
        assert provider.extract(['https://example.com/page'])[0]['error'] == 'topic_research_limit'
    finally:
        web.time = original_time
        provider.set_topic_research(False)
    assert len(observed) == before
    assert provider.search('later turn')['success']
    assert provider.extract(['https://example.com/page'])[0]['content']
    provider.set_topic_research(True, review=True)
    original_request = web.request
    reviewed = []
    def reviewed_request(operation, payload, *, timeout):
        reviewed.append(payload.get('review'))
        result = original_request(operation, payload, timeout=timeout)
        if payload.get('prefetch'):
            assert payload == {'query': 'Python TaskGroup 공식', 'limit': 3, 'prefetch': True}
            result['metadata'].update(searches=2, review={'reads': 1})
        if payload.get('review'):
            result['metadata']['review'] = {'reads': 1, 'judged': True, 'gap': False, 'supplemented': False}
            result['data']['web'][0]['source_excerpt'] = '판정된 발췌'
        return result
    try:
        web.request = reviewed_request
        assert provider.search('전기요금')['data']['web'][0]['source_excerpt'] == '판정된 발췌'
        assert provider.search('another')['success']
        assert reviewed == [True, None]
        provider.set_topic_research(True, review=True, assist_reads=True)
        assert not provider.prefetch('내 이메일 hello@example.com')
        assert provider.prefetch('Python TaskGroup 공식 검색해줘')['success']
        assert not provider.prefetch('Python TaskGroup 공식')
        assert provider._topic_remaining['search'] == web.TOPIC_LOOKUP_COUNTS['search'] - 2
        assert provider._topic_remaining['extract'] == web.TOPIC_LOOKUP_COUNTS['extract'] - 1
    finally:
        web.request = original_request
    provider.set_topic_research(True, assist_reads=True)
    before = len(observed)
    assisted = provider.search('TaskGroup site:docs.python.org')['data']['web']
    assert len(assisted) == 2 and all(row.get('source_excerpt') == '일반용 전력' for row in assisted)
    assert observed[before:].count('/v1/web/extract') == 2
    assert provider._topic_remaining['extract'] == web.TOPIC_LOOKUP_COUNTS['extract'] - 2
    assert 'source_excerpt' not in provider.search('another')['data']['web'][0]
    assert provider.extract([assisted[0]['url']])[0]['content']
    assert observed[before:].count('/v1/web/extract') == 3
    provider.set_topic_research(True)
    assert 'source_excerpt' not in provider.search('another')['data']['web'][0]
    provider.set_topic_research(True, quick=True)
    before = len(observed)
    with ThreadPoolExecutor(max_workers=5) as pool:
        quick = list(pool.map(provider.search, [f'quick {index}' for index in range(5)]))
    assert sum(row['success'] for row in quick) == 4
    assert sum(bool(row['data']['web'][0].get('source_excerpt')) for row in quick if row['success']) == 2
    assert any(row.get('error_category') == 'topic_research_limit' and '대상 사이트 차단이 아님' in row.get('note', '')
               for row in quick if not row['success'])
    assert observed[before:].count('/v1/web/search') == 4
    assert observed[before:].count('/v1/web/extract') == 2
    explicit = provider.extract(['https://example.com/a', 'https://example.com/b', 'https://example.com/c', 'https://example.com/extra'])
    assert all(page.get('content') for page in explicit[:3])
    assert explicit[3]['error'] == 'topic_research_limit' and '대상 사이트 차단이 아님' in explicit[3].get('note', '')
    provider.set_topic_research(False)
    before = len(observed)
    provider.set_topic_research(True, coverage=True)
    assert provider.available_topic_lookups() == {'search', 'extract'}
    assert all(provider.search(f'coverage query {index}')['success'] for index in range(14))
    over = provider.search('one more')
    assert over['error_category'] == 'topic_research_limit' and '본문 조회 도구가 남아 있으면' in over.get('note', '')
    assert provider.available_topic_lookups() == {'extract'}
    fixtures = [f'https://example.com/page{index}' for index in range(11)]
    assert all(page['content'] for page in provider.extract(fixtures[:5]))
    pages = provider.extract(fixtures[5:])
    assert all(page['content'] for page in pages[:5]) and pages[-1]['error'] == 'topic_research_limit'
    assert observed[before:].count('/v1/web/search') == 14
    assert observed[before:].count('/v1/web/extract') == 10
    assert not provider.available_topic_lookups()
    before = len(observed)
    provider.set_topic_research(True, coverage=True, travel=True)
    assert all(provider.search(f'travel query {index}')['success'] for index in range(8))
    assert provider.search('travel limit')['error_category'] == 'topic_research_limit'
    travel_pages = provider.extract([f'https://example.com/travel{index}' for index in range(9)])
    assert all(page['content'] for page in travel_pages[:8]) and travel_pages[8]['error'] == 'topic_research_limit'
    assert observed[before:].count('/v1/web/search') == 8
    assert observed[before:].count('/v1/web/extract') == 8
    saved_time = web.time
    try:
        web.time = types.SimpleNamespace(monotonic=lambda: 100)
        provider.set_topic_research(True, coverage=True)
        web.time = types.SimpleNamespace(monotonic=lambda: 100 + web.COVERAGE_LOOKUP_WINDOW - 0.1)
        assert provider.available_topic_lookups() == {'search', 'extract'}
        web.time = types.SimpleNamespace(monotonic=lambda: 100 + web.COVERAGE_LOOKUP_WINDOW)
        assert not provider.available_topic_lookups()
    finally:
        web.time = saved_time
    provider.set_topic_research(True)
    assert all(provider.search(f'next ordinary query {index}')['success'] for index in range(8))
    assert provider.search('ordinary limit')['error_category'] == 'topic_research_limit'
    before = len(observed)
    assert provider.search('next ordinary query 0')['success']
    url = 'https://example.com/turn-cache'
    pages = provider.extract([url, url])
    assert pages[0]['content'] and pages[1] == pages[0]
    pages[0]['content'] = ''
    assert provider.extract([url])[0]['content']
    assert len(observed) == before + 1
    provider.set_topic_research(True)
    assert provider.search('next ordinary query 0')['success']
    assert provider.extract([url])[0]['content']
    assert len(observed) == before + 3
    provider.set_topic_research(False)
    print(json.dumps({'passed': True, 'provider': provider.name,
          'contracts': ['primary_search', 'primary_fetch', 'deepseek_empty_and_site_gap', 'exa_fallback',
                        'quota_without_iserror', 'extract_quota_rejected', 'binary_fallback_once', 'private_url_no_fallback',
                        'native_long_content', 'native_truncation_disclosed',
                        'five_parallel_extractions_with_ordered_partial_result',
                        'slow_page_omitted_without_delaying_ready_page',
                        'concurrent_topic_limit', 'topic_deadline', 'topic_budget_reset',
                        'assisted_reads_budget_and_full_extract', 'quick_search_parallel_source_excerpt_and_limit']}))
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
