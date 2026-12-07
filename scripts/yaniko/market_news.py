"""Bounded, trading-session market evidence from operator-selected publishers.

Public feeds/articles only; no model, credential, cache or conversation store.
Direct publisher HTML is preferred. The web broker's Firecrawl is used when
a publisher/feed requires rendering. Article text remains quoted evidence.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import html
from html.parser import HTMLParser
import json
import re
from urllib.parse import urlencode, urlsplit
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo

from web_broker import WEB_BROKER_HOST, FIRECRAWL_SCRAPE_PATH, scraped_page
from news_search import ENDPOINT, parse_feed
from market_brief import INSTRUMENTS, MARKETS

KST = ZoneInfo('Asia/Seoul')
MAX_BYTES = 1024 * 1024
PUBLISHERS = (
    ('연합뉴스', 'https://www.yna.co.kr/rss/market.xml', 'yna.co.kr'),
    ('한국경제', 'https://www.hankyung.com/feed/finance', 'hankyung.com'),
)
INDEX_NAMES = {code: row['name'] for code, row in INSTRUMENTS.items()}


def market_windows(codes, quotes, now, sessions=None):
    """Bound source publication to the requested exchange date or extended session."""
    result = {}
    for code in codes:
        row = INSTRUMENTS[code]
        zone = ZoneInfo(row['timezone'])
        local_now = now.astimezone(zone)
        phase = (sessions or {}).get(row['market'])
        day = (quotes.get(code) or {}).get('trade_date') or local_now.date().isoformat()
        if phase in ('PRE', 'AFTER'):
            day = local_now.date().isoformat()
        start = datetime.fromisoformat(day).replace(tzinfo=zone)
        if phase == 'PRE':
            start -= timedelta(hours=6)
        limit = datetime.fromisoformat(day).replace(tzinfo=zone) + timedelta(days=1)
        end = min(limit, now + timedelta(minutes=5))
        start = max(start, now - timedelta(days=7))
        if start <= end:
            window = (start, end)
            windows = result.setdefault(row['market'], [])
            if window not in windows:
                windows.append(window)
    return result


def session_windows(codes, quotes, now):
    return [window for windows in market_windows(codes, quotes, now).values() for window in windows]


def session_date(stamp, now, windows=None):
    if stamp.tzinfo is None or stamp > now+timedelta(minutes=5):
        return False
    return (any(start <= stamp <= end for start, end in windows) if windows is not None
            else stamp.astimezone(KST).date() == now.astimezone(KST).date())


def article_url(value, domain):
    if not isinstance(value, str) or len(value) > 800:
        return False
    parsed = urlsplit(value)
    pattern = r'/view/AKR\d{14,22}' if domain == 'yna.co.kr' else r'/article/\d{10,20}'
    return (parsed.scheme == 'https' and parsed.netloc in (domain, 'www.' + domain)
            and re.fullmatch(pattern, parsed.path) is not None and not parsed.fragment)


def parse_publisher_feed(raw, name, domain, now, *, windows=None):
    if len(raw) > MAX_BYTES or b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
        raise ValueError('feed_shape')
    root = ET.fromstring(raw)
    rows = []
    for item in root.findall('./channel/item')[:200]:
        try:
            stamp = parsedate_to_datetime(item.findtext('pubDate', ''))
            url = item.findtext('link', '').strip()
            title = ' '.join(html.unescape(item.findtext('title', '')).split())[:200]
            if (not session_date(stamp, now, windows)
                    or not title or not article_url(url, domain)):
                continue
            rows.append({'title': title, 'source': name, 'date': stamp.isoformat(), 'url': url})
        except (ValueError, TypeError, OverflowError):
            continue
    return rows


class ArticleParser(HTMLParser):
    """Extract publisher body containers, never the whole navigation page."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.body = []
        self.published = None
        self.canonical = None
        self.jsonld = []
        self.ld_blocks = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        classes = set((values.get('class') or '').split())
        body = (values.get('itemprop') == 'articleBody'
                or values.get('id') in ('articletxt', 'article-body', 'article_body')
                or bool(classes & {'story-news', 'article-body', 'article_body', 'article-txt'}))
        parent = self.stack[-1] if self.stack else (False, False, False, '')
        active = parent[0] or body
        ignored = parent[1] or tag in ('script', 'style', 'nav', 'aside', 'figure', 'button')
        ld = tag == 'script' and values.get('type') == 'application/ld+json'
        if tag == 'meta' and values.get('property') == 'article:published_time':
            self.published = values.get('content')
        if tag == 'link' and 'canonical' in (values.get('rel') or '').split():
            self.canonical = values.get('href')
        if tag == 'meta' and values.get('property') == 'og:url':
            self.canonical = self.canonical or values.get('content')
        if tag not in ('meta', 'link', 'br', 'img', 'hr', 'input', 'source', 'wbr', 'area', 'embed'):
            self.stack.append((active, ignored, ld, tag))
        if active and not ignored and tag in ('p', 'br', 'tr', 'h2', 'h3'):
            self.body.append('\n')

    def handle_endtag(self, tag):
        if self.stack and self.stack[-1][2] and tag == 'script':
            self.ld_blocks.append(''.join(self.jsonld))
            self.jsonld.clear()
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][3] == tag:
                del self.stack[i:]
                break
        if tag in ('p', 'tr', 'h2', 'h3'):
            self.body.append('\n')

    def handle_data(self, data):
        if self.stack and self.stack[-1][2]:
            self.jsonld.append(data)
        elif self.stack and self.stack[-1][0] and not self.stack[-1][1]:
            self.body.append(data)

    def text(self):
        text = '\n'.join(' '.join(row.split()) for row in ''.join(self.body).splitlines() if row.strip())
        for raw in self.ld_blocks:
            try:
                value = json.loads(raw)
                entries = value if isinstance(value, list) else [value]
                entries += [node for entry in entries if isinstance(entry, dict)
                            for node in entry.get('@graph', []) if isinstance(node, dict)]
                for entry in entries:
                    if not isinstance(entry, dict) or entry.get('@type') not in ('NewsArticle', 'Article'):
                        continue
                    self.published = self.published or entry.get('datePublished')
                    body = entry.get('articleBody')
                    if len(text) < 200 and isinstance(body, str):
                        text = body
            except (ValueError, TypeError):
                continue
        return text


async def read(session, url, *, payload=None):
    async with session.request('GET' if payload is None else 'POST', url,
            json=payload, allow_redirects=False) as response:
        if response.status != 200:
            raise ValueError('source_http')
        raw = bytearray()
        async for chunk in response.content.iter_chunked(16384):
            raw.extend(chunk)
            if len(raw) > MAX_BYTES:
                raise ValueError('response_limit')
        return bytes(raw)


async def collect(codes, *, quotes=None, sessions=None, focus=()):
    """Two publisher feeds and up to three relevant session bodies."""
    import aiohttp
    now = datetime.now(timezone.utc)
    codes = [code for code in codes if code in INSTRUMENTS]
    markets = list(dict.fromkeys(INSTRUMENTS[code]['market'] for code in codes))
    if not codes:
        return None
    names = list(dict.fromkeys(topic for market in markets for topic in MARKETS[market]['topics']))
    market_dates = market_windows(codes, quotes or {}, now, sessions)
    windows = [window for dates in market_dates.values() for window in dates]
    def relevant(text, market=None):
        topics = MARKETS[market]['topics'] if market else names
        return any(topic.casefold() in text.casefold() for topic in topics)
    def covered(text, stamp):
        return [market for market in markets if relevant(text, market)
                and session_date(stamp, now, market_dates.get(market, []))]
    errors = []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=14), trust_env=False) as session:
        async def feed(publisher):
            name, url, domain = publisher
            direct = []
            try:
                raw = await asyncio.wait_for(read(session, url), 6)
                direct = parse_publisher_feed(raw, name, domain, now, windows=windows)
                if markets == ['KR'] and any(relevant(row['title']) for row in direct):
                    return direct
            except (aiohttp.ClientError, ValueError, TimeoutError, ET.ParseError):
                errors.append({'source': name, 'phase': 'feed'})
            try:
                params = {'q': 'site:' + domain + ' (' + ' OR '.join('"' + name + '"' for name in names) + ') when:7d',
                          'hl': 'ko', 'gl': 'KR', 'ceid': 'KR:ko'}
                rows = parse_feed(await asyncio.wait_for(read(session, ENDPOINT + '?' + urlencode(params)), 6), now, limit=100)
                accepted = {'연합뉴스'} if domain == 'yna.co.kr' else {'한국경제', '한국경제신문', 'hankyung.com'}
                return direct + [{**row, 'source': name} for row in rows if row['source'] in accepted
                                 and session_date(datetime.fromisoformat(row['date']), now, windows)]
            except (aiohttp.ClientError, ValueError, TimeoutError, ET.ParseError):
                errors.append({'source': name, 'phase': 'feed_fallback'})
                return direct

        feeds = await asyncio.gather(*(feed(publisher) for publisher in PUBLISHERS))
        cash = [row for row in (quotes or {}).values() if row.get('kind') != 'futures']
        closing = (not sessions and bool(cash) and all(row.get('market_status') == 'CLOSE' for row in cash))
        phase_terms = r'프리마켓|장전|선물|시간외|장후' if sessions else r'마감|장종료|급등|하락|상승|반납|탈환'
        def score(row):
            title = row['title']
            coverage = len(covered(title, datetime.fromisoformat(row['date'])))
            if (not coverage or re.match(r'(?:\\?\[표|\\?\[코스피\]|\\?\[코스닥\])', title)
                    or re.search(r'상장\s*첫날|신규\s*상장|공모가', title)):
                return -1
            phase = bool(re.search(phase_terms, title)) if closing or sessions else not bool(re.search(r'마감|장종료', title))
            focus_hits = min(4, sum(word in title for word in focus))
            return coverage * 10 + int(phase) * 3 + focus_hits
        selected = []
        candidates = {row['url']: row for rows in feeds for row in rows if score(row) >= 0}
        for market in markets:
            eligible = [row for row in candidates.values()
                        if market in covered(row['title'], datetime.fromisoformat(row['date']))]
            if eligible and len(selected) < 3:
                chosen = max(eligible, key=lambda row: (score(row), row['date']))
                if chosen not in selected:
                    selected.append(chosen)
        for rows in feeds:
            candidates = [row for row in rows if score(row) >= 0 and row not in selected]
            if candidates:
                chosen = max(candidates, key=lambda row: (score(row), row['date']))
                if len(selected) < 3 and chosen['source'] not in {row['source'] for row in selected}:
                    selected.append(chosen)

        async def body(row):
            text, published, method, canonical = '', None, 'html', row['url']
            publisher_domain = 'yna.co.kr' if row['source'] == '연합뉴스' else 'hankyung.com'
            try:
                domain = urlsplit(row['url']).hostname.removeprefix('www.')
                if domain in ('yna.co.kr', 'hankyung.com'):
                    try:
                        raw = await asyncio.wait_for(read(session, row['url']), 6)
                        parser = ArticleParser(); parser.feed(raw.decode('utf-8'))
                        text, published = parser.text(), parser.published
                        if article_url(parser.canonical, publisher_domain):
                            canonical = parser.canonical
                    except (aiohttp.ClientError, ValueError, TimeoutError, UnicodeError):
                        pass
                if len(text.strip()) < 200:
                    payload = {'url': row['url'], 'formats': ['markdown', 'html'], 'onlyMainContent': True,
                               'timeout': 10000, 'waitFor': 3000}
                    value = json.loads(await read(session, f'http://{WEB_BROKER_HOST}:3002{FIRECRAWL_SCRAPE_PATH}', payload=payload))
                    text, metadata = scraped_page(value)
                    candidate = metadata.get('ogUrl') or metadata.get('og:url')
                    if article_url(candidate, publisher_domain):
                        canonical = candidate
                    published = published or metadata.get('publishedTime') or metadata.get('article:published_time')
                    rendered = value['data'].get('html')
                    if isinstance(rendered, str):
                        parser = ArticleParser(); parser.feed(rendered)
                        extracted = parser.text()
                        if len(extracted.strip()) >= 200:
                            text, published = extracted, parser.published or published
                        if article_url(parser.canonical, publisher_domain):
                            canonical = parser.canonical
                    method = 'firecrawl'
                stamp = (datetime.fromisoformat(published.replace('Z', '+00:00')) if published
                         else datetime.fromisoformat(row['date']))
                coverage = covered(text, stamp)
                if len(text.strip()) < 200 or not coverage:
                    raise ValueError('article_body_or_session')
                if not article_url(canonical, publisher_domain):
                    raise ValueError('article_source_url')
                return {**row, 'url': canonical, 'discovery_url': row['url'], 'content': text[:4300], 'body_verified': True,
                        'fetch_method': method, 'published_at': published, 'markets': coverage,
                        'truncated': len(text) > 4300}
            except (aiohttp.ClientError, ValueError, TimeoutError, UnicodeError, KeyError):
                errors.append({'source': row['source'], 'phase': 'body'})
                return None

        collected = await asyncio.gather(*(body(row) for row in selected))
        articles = list({row['url']: row for row in collected if row is not None}.values())
    return {'source': '연합뉴스·한국경제', 'day': now.astimezone(KST).date().isoformat(),
            'articles': articles, 'items': [{key: row[key] for key in ('title', 'source', 'date')} for row in selected], 'errors': errors,
            'session_windows': [[start.isoformat(), end.isoformat()] for start, end in windows],
            'coverage_basis': 'market/topic mention, not cause verification',
            'coverage': {code: any(INSTRUMENTS[code]['market'] in row['markets'] for row in articles) for code in codes}}
