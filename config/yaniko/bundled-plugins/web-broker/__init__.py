"""Fixed host broker and native web provider. No credentials or general proxy.

The same reviewed file is installed as the host's web_broker helper. Hermes
imports only the native provider; upstream networking runs on the host.
"""
import http.client
import ipaddress
import json
import os
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

WEB_BROKER_HOST = os.environ.get('YANIKO_WEB_HOST', '127.0.0.1')
FIRECRAWL_SCRAPE_PATH = '/v2/scrape'
SEARCH_ENGINES = ('google cse', 'naver')
MAX_REQUEST = 4096
MAX_UPSTREAM = 2 * 1024 * 1024
MAX_RESPONSE = 512 * 1024
MAX_CHARS = 40000
TRUNCATION_NOTICE = '\n\n[Source text truncated at 40,000 characters; the remainder was not included.]'
SEARCH_ENGINE_TIMEOUT = 4
SEARCH_TIMEOUT = 5
SEARCH_BUDGET = 6
COMPLEX_SEARCH_BUDGET = 7.5
EXTRACT_TIMEOUT = 18
FLIGHT_EXTRACT_TIMEOUT = 30
EXTRACT_CONCURRENCY = 5
EXTRACT_BATCH_BUDGET = 8
FAST_SCRAPE_TIMEOUT = 7
QUICK_EXA_TIMEOUT = 2
THIN_CONTENT = 200
NAVER_FLIGHT_PATH = re.compile(
    r'/flights/international/[A-Z]{3}:(?:city|airport)-[A-Z]{3}:(?:city|airport)-\d{8}'
    r'/[A-Z]{3}:(?:city|airport)-[A-Z]{3}:(?:city|airport)-\d{8}/?')
NAVER_ROUND_TRIP_FARE = re.compile(r'왕복\s*[_*]*[0-9][0-9,]*[_*]*\s*원')
NAVER_FLIGHT_LEG = re.compile(r'\d{2}:\d{2}\*\*_[A-Z]{3}_\*\*\d{2}:\d{2}\*\*_[A-Z]{3}_')
BROKER_HOST = '127.0.0.1'
BROKER_PORT = 18080
TOPIC_LOOKUP_WINDOW = 65
TOPIC_LOOKUP_COUNTS = {'search': 8, 'extract': 6}
COVERAGE_LOOKUP_WINDOW = 130
COVERAGE_LOOKUP_COUNTS = {'search': 14, 'extract': 10}
TRAVEL_LOOKUP_WINDOW = 120
TRAVEL_LOOKUP_COUNTS = {'search': 8, 'extract': 8}
QUICK_LOOKUP_WINDOW = 28
QUICK_LOOKUP_COUNTS = {'search': 4, 'extract': 3}
QUICK_EXCERPT_LIMIT = 2
MAX_SEARCH_REFUNDS = 2
SEARCH_REFUND_ERRORS = (
    'engines_unavailable', 'upstream_timeout', 'upstream_unavailable', 'broker_unavailable',
)
LIMIT_NOTE = '조회 예산 또는 시간 한도에 도달했습니다(대상 사이트 차단이 아님). 지금까지 확보한 자료로 답하고 미확인 항목만 밝히세요.'
SEARCH_LIMIT_NOTE = ('검색 횟수 또는 시간 한도에 도달했습니다(대상 사이트 차단이 아님). 본문 조회 도구가 남아 있으면 '
                     '이미 찾은 핵심 원문을 확인하고, 확보한 자료를 바탕으로 답하세요.')
KMA_ALIASES = {
    'https://www.weather.go.kr/w/typhoon/typ-now.do': 'https://www.weather.go.kr/w/hazard/typhoon.do',
    'https://www.weather.go.kr/w/weather/warning/status.do': 'https://www.weather.go.kr/w/special-report/overall.do',
}


def source_error_page(url, content):
    return (urlsplit(url).hostname == 'www.weather.go.kr'
            and isinstance(content, str) and '서비스 이용에 불편' in content)


class WebError(ValueError):
    def __init__(self, category, status=None):
        self.category = category
        self.status = status
        super().__init__(category)


def failure(category, status=None):
    value = {'success': False, 'error': category, 'error_category': category}
    if type(status) is int and 100 <= status <= 599:
        value['upstream_status'] = status
    return value


def public_url(value, *, resolve=False):
    if not isinstance(value, str) or not 1 <= len(value) <= 2048 or any(ord(c) < 33 for c in value):
        raise WebError('url_not_public')
    try:
        u = urlsplit(value)
        host = u.hostname
        if (u.scheme not in ('https', 'http') or not host or u.username is not None
                or u.password is not None or u.port not in (None, 80, 443)
                or host.lower().endswith(('.localhost', '.local', '.internal', '.netbird.cloud'))):
            raise ValueError()
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            if not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?', host) or '.' not in host:
                raise ValueError()
        else:
            if not address.is_global:
                raise ValueError()
        if resolve:
            addresses = socket.getaddrinfo(host, u.port or (443 if u.scheme == 'https' else 80), type=socket.SOCK_STREAM)
            if not addresses or any(not ipaddress.ip_address(x[4][0]).is_global for x in addresses):
                raise ValueError()
    except (ValueError, OSError):
        raise WebError('url_not_public') from None
    return value


def validate(operation, value):
    if not isinstance(value, dict):
        raise WebError('invalid_request')
    if operation == 'search':
        if (set(value) != {'query', 'limit'} or not isinstance(value['query'], str)
                or not value['query'].strip() or len(value['query']) > 800
                or any(ord(c) < 32 and c not in '\n\t' for c in value['query'])
                or type(value['limit']) is not int or not 1 <= value['limit'] <= 5):
            raise WebError('invalid_request')
    elif operation == 'extract':
        if set(value) != {'url'} and (set(value) != {'url', 'fast'} or value['fast'] is not True):
            raise WebError('invalid_request')
        public_url(value['url'])
    else:
        raise WebError('invalid_request')
    return value


def upstream(port, method, path, payload=None, timeout=SEARCH_TIMEOUT):
    """Connect to one pinned overlay host/port; never follow HTTP redirects."""
    connection = http.client.HTTPConnection(WEB_BROKER_HOST, port, timeout=timeout)
    try:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
        connection.request(method, path, body=body, headers={'Content-Type': 'application/json', 'Accept': 'application/json'})
        response = connection.getresponse()
        raw = response.read(MAX_UPSTREAM + 1)
        if response.status != 200:
            raise WebError('upstream_http', response.status)
        if len(raw) > MAX_UPSTREAM:
            raise WebError('response_limit')
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (socket.timeout, TimeoutError):
        raise WebError('upstream_timeout') from None
    except (OSError, http.client.HTTPException):
        raise WebError('upstream_unavailable') from None
    except WebError:
        raise
    except (ValueError, UnicodeError):
        raise WebError('invalid_response') from None
    finally:
        connection.close()


def search(value):
    validate('search', value)
    language = 'ko-KR' if re.search(r'[가-힣]', value['query']) else 'en'
    # SearXNG categories add their engines to the explicit engine list.
    params = {'q': value['query'], 'format': 'json', 'engines': ','.join(SEARCH_ENGINES),
              'language': language, 'safesearch': 0, 'pageno': 1, 'timeout_limit': SEARCH_ENGINE_TIMEOUT}
    data = upstream(8888, 'GET', '/search?' + urlencode(params), timeout=SEARCH_TIMEOUT)
    if not isinstance(data.get('results'), list) or not isinstance(data.get('unresponsive_engines', []), list):
        raise WebError('invalid_response')
    errors = [{'engine': row[0], 'reason': str(row[1])[:120]}
              for row in data.get('unresponsive_engines', [])
              if isinstance(row, list) and len(row) >= 2 and row[0] in SEARCH_ENGINES]
    rows = []
    for row in data['results']:
        if not isinstance(row, dict):
            raise WebError('invalid_response')
        try:
            url = public_url(row.get('url'))
        except WebError:
            continue
        engines = [x for x in row.get('engines', []) if x in SEARCH_ENGINES]
        if not engines:
            raise WebError('engine_policy_mismatch')
        published = row.get('publishedDate') or row.get('pubdate')
        if isinstance(published, datetime):
            published = published.isoformat()
        published = published[:80] if isinstance(published, str) and published else None
        rows.append({'url': url, 'title': str(row.get('title') or '')[:500],
                     'description': str(row.get('content') or '')[:2000],
                     'published_at': published, 'date_source': 'search_engine' if published else 'unavailable',
                     'position': len(rows) + 1, 'engines': engines})
        if len(rows) == value['limit']:
            break
    metadata = {'backend': 'searxng', 'engines': list(SEARCH_ENGINES), 'engine_errors': errors,
                'outcome': 'results' if rows else ('engines_unavailable' if errors else 'no_results')}
    if not rows and errors:
        return {**failure('engines_unavailable'), 'metadata': metadata}
    return {'success': True, 'data': {'web': rows}, 'metadata': metadata}


def scraped_page(data):
    page = data.get('data')
    if data.get('success') is not True or not isinstance(page, dict):
        raise WebError('extract_failed')
    content = page.get('markdown')
    metadata = page.get('metadata') or {}
    if not isinstance(content, str) or not isinstance(metadata, dict):
        raise WebError('invalid_response')
    if type(metadata.get('statusCode')) is int and not 200 <= metadata['statusCode'] < 300:
            raise WebError('source_http', metadata['statusCode'])
    if metadata.get('sourceURL'):
        public_url(metadata['sourceURL'])
    # Firecrawl can return raw PDF bytes as markdown with HTTP 200.
    if re.match(r'%PDF-\d\.\d', content.lstrip('\ufeff \t\r\n')):
        raise WebError('binary_content')
    unreadable = content.count('\ufffd') + sum(ord(c) < 32 and c not in '\t\r\n' for c in content)
    if unreadable >= 8 and unreadable / max(1, len(content)) > 0.02:
        raise WebError('unreadable_content')
    return content, metadata


def naver_round_trip(url):
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme == 'https' and parsed.netloc == 'flight.naver.com' and bool(
        NAVER_FLIGHT_PATH.fullmatch(parsed.path))


def naver_round_trip_has_fares(content):
    previous = 0
    for fare in NAVER_ROUND_TRIP_FARE.finditer(content, 0, min(len(content), MAX_CHARS)):
        if len(NAVER_FLIGHT_LEG.findall(content, max(previous, fare.start() - 1500), fare.start())) >= 2:
            return True
        previous = fare.end()
    return False


def extract(value):
    validate('extract', value)
    requested_url = value['url']
    url = KMA_ALIASES.get(requested_url, requested_url)
    public_url(url, resolve=True)
    fast = value.get('fast', False)
    flight = naver_round_trip(url) and not fast
    timeout = FAST_SCRAPE_TIMEOUT if fast else (FLIGHT_EXTRACT_TIMEOUT if flight else EXTRACT_TIMEOUT)
    deadline = time.monotonic() + timeout
    payload = {'url': url, 'formats': ['markdown'], 'onlyMainContent': True,
               'timeout': timeout * 1000}
    if flight:
        payload.update(waitFor=7000, timeout=14000)
    content, metadata = scraped_page(upstream(3002, 'POST', FIRECRAWL_SCRAPE_PATH, payload,
                                              timeout=payload['timeout'] / 1000 + (0.5 if fast else 3)))
    if source_error_page(url, content):
        raise WebError('source_error_page')
    retried = False
    retry_error = None
    remaining = deadline - time.monotonic()
    # Firecrawl can return an unhydrated SPA shell as a successful scrape.
    needs_render = not naver_round_trip_has_fares(content) if flight else len(content.strip()) < THIN_CONTENT
    if needs_render and remaining >= (12 if flight else 7):
        retried = True
        timeout_ms = min(25000, int((remaining - 1) * 1000))
        try:
            rendered, rendered_metadata = scraped_page(upstream(3002, 'POST', FIRECRAWL_SCRAPE_PATH,
                {**payload, 'waitFor': 9000 if flight else 3000, 'timeout': timeout_ms}, timeout=remaining))
            improved = naver_round_trip_has_fares(rendered) if flight else len(rendered.strip()) > len(content.strip())
            if improved:
                content, metadata = rendered, rendered_metadata
        except WebError as exc:
            retry_error = exc.category
    if source_error_page(url, content):
        raise WebError('source_error_page')
    if not content.strip():
        raise WebError('empty_content')
    source = metadata.get('sourceURL') or url
    title = str(metadata.get('title') or '')[:500]
    projected = content[:MAX_CHARS] + (TRUNCATION_NOTICE if len(content) > MAX_CHARS else '')
    if flight and not naver_round_trip_has_fares(content):
        projected = '[네이버 항공권 왕복 운임 목록 미확인. 이 본문으로 운임을 인용할 수 없음.]'
    result = {'url': url, 'title': title, 'content': projected, 'raw_content': projected,
              'metadata': {'sourceURL': source, 'title': title, 'backend': 'firecrawl',
                           'fetched_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                           'truncated': len(content) > MAX_CHARS,
                           'render_wait_retry': retried, 'thin_content': len(content.strip()) < THIN_CONTENT}}
    if retry_error:
        result['metadata']['render_retry_error'] = retry_error
    if requested_url != url:
        result['metadata']['requested_url'] = requested_url
    return {'success': True, 'data': result}


def broker(operation, value):
    try:
        return {'search': search, 'extract': extract}[operation](value)
    except WebError as exc:
        return failure(exc.category, exc.status)
    except (ValueError, TypeError, KeyError, UnicodeError):
        return failure('invalid_response')


def request(operation, value, *, timeout=38):
    """Native plugin reaches only its existing Unix-socket loopback bridge."""
    validate(operation, value)
    connection = http.client.HTTPConnection(BROKER_HOST, BROKER_PORT, timeout=timeout)
    try:
        body = json.dumps(value, ensure_ascii=False).encode('utf-8')
        connection.request('POST', '/v1/web/' + operation, body, {'Content-Type': 'application/json'})
        response = connection.getresponse()
        raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise WebError('response_limit')
        data = json.loads(raw)
        if not isinstance(data, dict) or type(data.get('success')) is not bool:
            raise ValueError()
        return data
    except (OSError, http.client.HTTPException):
        return failure('broker_unavailable')
    except (ValueError, UnicodeError):
        return failure('invalid_response')
    finally:
        connection.close()


def register(ctx):
    from agent.web_search_provider import WebSearchProvider
    from plugins.web._common import page_error, search_fail
    from plugins.web.keyless_mcp import exa_search_keyless, exa_extract_keyless, _is_rate_limitish

    class WebBrokerProvider(WebSearchProvider):
        name = 'web_broker'
        display_name = 'SearXNG / Firecrawl Web Broker'

        def __init__(self):
            self._topic_lock = threading.Lock()
            self._topic_remaining = None
            self._topic_deadline = 0
            self._quick = False
            self._coverage = False
            self._complex = False
            self._quick_excerpts_remaining = 0
            self._search_refunds = 0
            self._topic_epoch = 1

        def set_topic_research(self, enabled, *, quick=False, coverage=False, travel=False, complex_turn=False):
            with self._topic_lock:
                self._quick = enabled and quick
                self._coverage = enabled and coverage and not self._quick
                self._complex = self._coverage and complex_turn
                counts, window = (QUICK_LOOKUP_COUNTS, QUICK_LOOKUP_WINDOW) if self._quick else (
                    (COVERAGE_LOOKUP_COUNTS, COVERAGE_LOOKUP_WINDOW) if self._coverage
                    else (TOPIC_LOOKUP_COUNTS, TOPIC_LOOKUP_WINDOW))
                if travel and self._coverage:
                    counts, window = TRAVEL_LOOKUP_COUNTS, TRAVEL_LOOKUP_WINDOW
                self._topic_remaining = counts.copy() if enabled else None
                self._topic_deadline = 0 if self._quick or not enabled else time.monotonic() + window
                self._quick_excerpts_remaining = QUICK_EXCERPT_LIMIT if self._quick else 0
                self._search_refunds = 0
                self._topic_epoch += 1

        def _refund_topic_search(self, epoch):
            with self._topic_lock:
                if (self._topic_remaining is not None and epoch == self._topic_epoch
                        and self._search_refunds < MAX_SEARCH_REFUNDS
                        and (not self._topic_deadline or time.monotonic() < self._topic_deadline)):
                    self._topic_remaining['search'] += 1
                    self._search_refunds += 1

        def available_topic_lookups(self):
            with self._topic_lock:
                if self._topic_remaining is None:
                    return frozenset(TOPIC_LOOKUP_COUNTS)
                if self._topic_deadline and time.monotonic() >= self._topic_deadline:
                    return frozenset()
                return frozenset(operation for operation, left in self._topic_remaining.items() if left)

        def _reserve_topic_lookup(self, operation):
            with self._topic_lock:
                if self._topic_remaining is None:
                    return self._topic_epoch
                if self._quick and not self._topic_deadline:
                    self._topic_deadline = time.monotonic() + QUICK_LOOKUP_WINDOW
                if (time.monotonic() >= self._topic_deadline
                        or self._topic_remaining[operation] == 0):
                    return None
                self._topic_remaining[operation] -= 1
                return self._topic_epoch

        def _reserve_quick_excerpt(self):
            with self._topic_lock:
                if (not self._quick or self._quick_excerpts_remaining <= 0
                        or (self._topic_deadline and time.monotonic() >= self._topic_deadline)):
                    return False
                self._quick_excerpts_remaining -= 1
                return True

        def is_available(self):
            return True

        def supports_extract(self):
            return True

        def search_brief(self, query, *, timeout):
            return request('search', {'query': query, 'limit': 5}, timeout=timeout)

        def extract_brief(self, url, *, timeout):
            return request('extract', {'url': url}, timeout=timeout)

        def _search_limit_note(self):
            with self._topic_lock:
                has_extract = (
                    self._topic_remaining is not None
                    and self._topic_remaining.get('extract', 0) > 0
                    and (not self._topic_deadline or time.monotonic() < self._topic_deadline)
                )
            return SEARCH_LIMIT_NOTE if has_extract else LIMIT_NOTE

        def search(self, query, limit=5):
            epoch = self._reserve_topic_lookup('search')
            if epoch is None:
                return {**failure('topic_research_limit'), 'note': self._search_limit_note()}
            deadline = time.monotonic() + (COMPLEX_SEARCH_BUDGET if self._complex else SEARCH_BUDGET)
            if self._quick or self._coverage:
                deadline = min(deadline, self._topic_deadline)
            try:
                limit = min(5, max(1, int(limit)))
                data = request('search', {'query': query, 'limit': limit},
                               timeout=max(0.01, min(SEARCH_TIMEOUT + 0.5, deadline - time.monotonic())))
            except (ValueError, TypeError):
                return search_fail('invalid_request')
            if data['success'] or data.get('error_category') in ('invalid_request', 'url_not_public'):
                return self._quick_excerpt(data)
            remaining = deadline - time.monotonic()
            infra_failure = data.get('error_category') in SEARCH_REFUND_ERRORS
            if remaining <= 0:
                if infra_failure:
                    self._refund_topic_search(epoch)
                return data
            try:
                fallback = exa_search_keyless(query, limit=limit, timeout=min(QUICK_EXA_TIMEOUT, remaining))
                if (not isinstance(fallback, dict) or type(fallback.get('success')) is not bool
                        or fallback.get('success') and not isinstance(fallback.get('data', {}).get('web'), list)):
                    fallback = failure('exa_unavailable')
            except Exception:
                fallback = failure('exa_unavailable')
            if not fallback.get('success'):
                if infra_failure:
                    self._refund_topic_search(epoch)
                error = fallback.get('error', '')
                fallback = failure('exa_rate_limited' if isinstance(error, str) and _is_rate_limitish(error) else 'exa_unavailable')
            fallback['metadata'] = {'backend': 'exa', 'fallback_reason': data.get('error_category', 'invalid_response')}
            return self._quick_excerpt(fallback)

        def _quick_excerpt(self, result):
            if not self._quick or not result.get('success'):
                return result
            for row in result.get('data', {}).get('web', []):
                url = row.get('url') if isinstance(row, dict) else None
                if not isinstance(url, str):
                    continue
                try:
                    parsed = urlsplit(public_url(url))
                except ValueError:
                    continue
                if parsed.query or parsed.fragment:
                    continue
                if not self._reserve_quick_excerpt():
                    break
                deadline = min(time.monotonic() + FAST_SCRAPE_TIMEOUT, self._topic_deadline)
                page = self._extract_page(url, deadline, fast=True)
                content = page.get('content')
                if isinstance(content, str) and content.strip() and not page.get('error'):
                    row['source_excerpt'] = content[:2800]
                break
            return result

        def _extract_page(self, url, deadline=None, *, fast=True):
            remaining = 38 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                return page_error(url, 'extract_deadline')
            payload = {'url': url}
            if deadline is not None and fast:
                payload['fast'] = True
            try:
                data = request('extract', payload, timeout=remaining)
            except WebError as exc:
                return page_error(url, exc.category)
            if data['success']:
                page = data.get('data')
                return page if isinstance(page, dict) else page_error(url, 'invalid_response')
            reason = data.get('error_category', 'invalid_response')
            if reason in ('invalid_request', 'url_not_public'):
                return page_error(url, reason)
            fallback_urls = [KMA_ALIASES.get(url, url)]
            fallback_options = {}
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return page_error(url, 'extract_deadline')
                fallback_options['timeout'] = min(QUICK_EXA_TIMEOUT, remaining)
            try:
                fallback = exa_extract_keyless(fallback_urls, **fallback_options)
                if not isinstance(fallback, list) or len(fallback) != 1 or not isinstance(fallback[0], dict):
                    fallback = [page_error(url, 'exa_unavailable')]
            except Exception:
                fallback = [page_error(url, 'exa_unavailable')]
            page = fallback[0]
            if source_error_page(url, page.get('content')):
                page.update(error='source_error_page', content='', raw_content='')
            error = page.get('error')
            if error and error != 'source_error_page':
                page['error'] = ('exa_rate_limited' if isinstance(error, str) and _is_rate_limitish(error)
                                 else 'exa_unavailable')
            if not isinstance(page.get('metadata'), dict):
                page['metadata'] = {}
            page['metadata'].update(backend='exa', fallback_reason=reason)
            return page

        def extract(self, urls, **kwargs):
            urls = tuple(urls)
            admitted = [self._reserve_topic_lookup('extract') is not None for _ in urls]
            bounded = self._quick or self._coverage
            if len(urls) == 1 and admitted[0] and self._coverage and naver_round_trip(urls[0]):
                return [self._extract_page(urls[0], min(time.monotonic() + 34, self._topic_deadline), fast=False)]
            if len(urls) == 1 and admitted[0] and not bounded:
                return [self._extract_page(urls[0])]
            pages = [{**page_error(url, 'extract_deadline' if allowed else 'topic_research_limit'), 'note': LIMIT_NOTE}
                     for url, allowed in zip(urls, admitted)]
            workers = min(EXTRACT_CONCURRENCY, sum(admitted))
            if not workers:
                return pages
            deadline = time.monotonic() + EXTRACT_BATCH_BUDGET
            if bounded:
                deadline = min(deadline, self._topic_deadline)
            pool = ThreadPoolExecutor(max_workers=workers)
            try:
                futures = {pool.submit(self._extract_page, url, deadline): index
                           for index, (url, allowed) in enumerate(zip(urls, admitted)) if allowed}
                done, _ = wait(futures, timeout=max(0, deadline - time.monotonic()))
                for future in done:
                    pages[futures[future]] = future.result()
                return pages
            finally:
                pool.shutdown(wait=False, cancel_futures=True)

    ctx.register_web_search_provider(WebBrokerProvider())
