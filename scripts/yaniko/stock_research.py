"""Current domestic-stock evidence: minute prices, dated articles and public leads.

No model, cookies, accounts or persistent records. Community posts are discovery
leads, never verified causes. All article destinations belong to fixed publishers.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import html
from html.parser import HTMLParser
import json
import re
from urllib.parse import urlencode, urljoin, urlsplit
from zoneinfo import ZoneInfo

from web_broker import WEB_BROKER_HOST, FIRECRAWL_SCRAPE_PATH, scraped_page
from market_news import ArticleParser, read
from news_search import ENDPOINT, parse_feed
from naver_stock import ALIASES, TERM, fetch_snapshot, finite_number
from market_situation import intraday
from market_brief import equity_matches

KST = ZoneInfo('Asia/Seoul')
INDEX_URL = 'https://dealsite.co.kr/premium/main'
DISCUSSION_URL = 'https://stock.naver.com/api/community/discussion/posts'
BODY_WAIT_SECONDS = 16
PUBLISHERS = {
    '딜사이트': 'dealsite.co.kr', '연합뉴스': 'yna.co.kr',
    '한국경제': 'hankyung.com', '한국경제신문': 'hankyung.com', 'hankyung.com': 'hankyung.com',
    '전자신문': 'etnews.com', '지디넷코리아': 'zdnet.co.kr', 'ZDNet Korea': 'zdnet.co.kr',
    '조선비즈': 'biz.chosun.com', '서울경제': 'sedaily.com', '이데일리': 'edaily.co.kr',
    '뉴스핌': 'newspim.com', '뉴시스': 'newsis.com', '머니투데이': 'mt.co.kr',
}
CAUSE = re.compile(r'왜|원인|이유|문제|악재|호재|재료|때문|영향|급락|폭락|급등|반락|반납|떨어|내려|빠졌|빠지|박[았은는힌]|못\s*오르|분석')
STOCK_CONTEXT = re.compile(r'주가|주식|종목|장중|장전|장후|시간외|반락|반납|급락|폭락|급등|폭등|상한가|하한가|수급|거래량|매도|매수|외국인|기관|공매도|실적|공시|시총|코스피|코스닥|차트|캔들|목표가|티커')
OTHER = re.compile(r'비트코인|이더리움|코인|국채|환율|원유|유가|금값|야구|축구|번역|맞춤법|예문')
FOREIGN_TICKER = re.compile(r'^\s*(?:(?:오늘|지금|현재)\s+)?\$?([A-Z][A-Z0-9.]{0,9})(?=\s|$|[?!]|[은는이가도의])')
FORMAT_NAMES = {'JSON', 'YAML', 'XML', 'CSV', 'TSV'}
HISTORY = re.compile(r'어제|그제|지난\s*(?:주|달|해)|작년|재작년|\d{4}년|\d{1,2}월\s*\d{1,2}일')
EVENT = re.compile(r'연기|지연|취소|감산|품질|불량|증설|공급|계약|수주|발주|투자|실적|상장|증자|규제|소송|제재|수출|수요|파업|리콜|인수|매각|관세|금리|유가')
NEGATIVE = re.compile(r'연기|지연|취소|품질|불량|차질|악재|하락|급락|우려|규제|소송|제재|증자')
INSTRUCTION = (
    'stock은 시세·분봉 관측, news.articles는 조회한 원문, community.leads는 최신 공개 게시글 최대 30개에서 찾은 단서다.'
)


def term_in(query):
    """One explicit symbol, longest aliases first; never pick one of two stocks."""
    found, occupied = [], []
    for alias in sorted(ALIASES, key=len, reverse=True):
        for hit in re.finditer(re.escape(alias), query.casefold()):
            if any(hit.start() < end and start < hit.end() for start, end in occupied):
                continue
            occupied.append(hit.span())
            found.append(ALIASES[alias])
    found += re.findall(r'(?<![A-Za-z0-9])\d{6}(?!\d)', query)
    if found:
        values = list(dict.fromkeys(found))
        return values[0] if len(values) == 1 else ''
    if not STOCK_CONTEXT.search(query):
        return None
    match = re.match(r'(?:(?:오늘|현재|지금)\s+)?([^\s?!,]{2,32})\s+', query.strip())
    if match and TERM.fullmatch(match[1]) and match[1] not in {
            '그럼', '그래서', '왜', '뭐가', '무슨', '그거', '그건', '이거', '오늘', '지금', '현재',
            '주가가', '주가는', '주가', '수급이', '수급', '살', '주식', '다시', '그', '그게'}:
        return re.sub(r'(?:은|는|의|가)$', '', match[1])
    return None


def resolve(query, recent=(), reference=None, *, now=None):
    if not isinstance(query, str) or not CAUSE.search(query) or OTHER.search(query) or HISTORY.search(query):
        return None
    today = (now or datetime.now(timezone.utc)).astimezone(KST).date().isoformat()
    dates = re.findall(r'\b\d{4}-\d{2}-\d{2}\b', query)
    if dates and any(day != today for day in dates):
        return None
    term = term_in(query)
    if term == '':
        return None
    if equity_matches(query) and not re.fullmatch(r'\d{6}', term or ''):
        return None
    if term is None:
        ticker = FOREIGN_TICKER.match(query)
        if ticker and ticker[1] not in FORMAT_NAMES:
            return None
        symbol = (reference or {}).get('symbol')
        if isinstance(symbol, str) and re.fullmatch(r'\d{6}', symbol):
            term = symbol
        else:
            for previous in list(recent)[:3]:
                if OTHER.search(previous):
                    break
                term = term_in(previous)
                if term:
                    break
    if not term or not TERM.fullmatch(term):
        return None
    if term in {'KOSPI', 'KOSDAQ', 'KOSPI200_NIGHT'} or term.startswith('FX_'):
        return None
    if term.isascii() and not re.fullmatch(r'\d{6}', term):
        return None
    return {'term': term, 'day': today}


def publisher_url(value, domain=None):
    if not isinstance(value, str) or len(value) > 800 or any(ord(c) < 33 for c in value):
        return False
    try:
        u = urlsplit(value)
        host = (u.hostname or '').removeprefix('www.')
        return (u.scheme == 'https' and u.port is None and not u.username and not u.password
                and not u.fragment and host in set(PUBLISHERS.values())
                and (domain is None or host == domain) and u.path not in ('', '/'))
    except ValueError:
        return False


def plain(value, limit=600):
    if not isinstance(value, str):
        return ''
    value = html.unescape(re.sub(r'<[^>]*>', ' ', value))
    return ' '.join(''.join(c for c in value if ord(c) >= 32).split())[:limit]


class PublisherIndex(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.url, self.parts, self.rows = None, [], {}

    def handle_starttag(self, tag, attrs):
        value = dict(attrs).get('href', '')
        if tag == 'a' and re.fullmatch(r'(?:https://dealsite\.co\.kr)?/articles/\d{1,9}', value):
            self.url, self.parts = urljoin(INDEX_URL, value), []

    def handle_data(self, value):
        if self.url:
            self.parts.append(value)

    def handle_endtag(self, tag):
        if tag == 'a' and self.url:
            title = plain(' '.join(self.parts), 200)
            if title:
                self.rows.setdefault(self.url, {'url': self.url, 'title': title, 'source': '딜사이트', 'date': None})
            self.url = None


def date(value):
    if not isinstance(value, str):
        raise ValueError('missing_publish_time')
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('publish_timezone')
    return stamp


async def article(session, row, name, now):
    """Require the publisher's canonical URL, body and original publish time."""
    domain = PUBLISHERS[row['source']]
    text, published, canonical, raw = '', None, None, ''
    if publisher_url(row['url'], domain):
        try:
            raw = (await asyncio.wait_for(read(session, row['url']), 6)).decode('utf-8')
            parser = ArticleParser(); parser.feed(raw)
            text, published, canonical = parser.text(), parser.published, parser.canonical
            canonical = canonical or row['url']
        except Exception:
            pass
    if len(text.strip()) < 200:
        payload = {'url': row['url'], 'formats': ['markdown', 'html'], 'onlyMainContent': True,
                   'timeout': 10000, 'waitFor': 3000}
        value = json.loads(await asyncio.wait_for(
            read(session, f'http://{WEB_BROKER_HOST}:3002{FIRECRAWL_SCRAPE_PATH}', payload=payload), 14))
        text, metadata = scraped_page(value)
        canonical = metadata.get('ogUrl') or metadata.get('og:url') or metadata.get('sourceURL')
        published = metadata.get('publishedTime') or metadata.get('article:published_time')
        raw = value['data'].get('html', '')
        if isinstance(raw, str):
            parser = ArticleParser(); parser.feed(raw)
            extracted = parser.text()
            if len(extracted.strip()) >= 200:
                text = extracted
            canonical, published = parser.canonical or canonical, parser.published or published
        # Google News can return a navigation shell with the publisher's ogUrl.
        if publisher_url(canonical, domain) and (not published or len(text.strip()) < 200):
            raw = (await asyncio.wait_for(read(session, canonical), 6)).decode('utf-8')
            parser = ArticleParser(); parser.feed(raw)
            text, published = parser.text(), parser.published
            if publisher_url(parser.canonical, domain):
                canonical = parser.canonical
    stamp = date(published)
    if (not publisher_url(canonical, domain) or not now-timedelta(days=2) <= stamp <= now+timedelta(minutes=5)
            or len(text.strip()) < 200 or name.casefold() not in re.sub(r'\s', '', text).casefold()):
        raise ValueError('article_evidence_invalid')
    original = re.search(r'이 기사는\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})', plain(raw, 1000000))
    first = datetime.fromisoformat(' '.join(original.groups())).replace(tzinfo=KST) if original else stamp
    if first > stamp or first < now-timedelta(days=2):
        first = stamp
    return {**row, 'url': canonical, 'published_at': stamp.isoformat(), 'first_published_at': first.isoformat(),
            'relation': 'session' if stamp.astimezone(KST).date() == now.astimezone(KST).date() else 'background',
            'content': text[:4500], 'body_verified': True, 'truncated': len(text) > 4500,
            'event_time': None, 'causality_verified': False}


async def news(session, name, query, now, discussion):
    errors = []
    async def rss():
        try:
            params = {'q': '"' + name + '" when:2d', 'hl': 'ko', 'gl': 'KR', 'ceid': 'KR:ko'}
            rows = parse_feed(await asyncio.wait_for(read(session, ENDPOINT+'?'+urlencode(params)), 6), now, limit=100)
            return [row for row in rows if row['source'] in PUBLISHERS and name.casefold() in re.sub(r'\s', '', row['title']).casefold()]
        except Exception:
            errors.append('news_discovery_unavailable')
            return []
    async def index():
        try:
            parser = PublisherIndex()
            parser.feed((await asyncio.wait_for(read(session, INDEX_URL), 6)).decode('utf-8'))
            return [row for row in parser.rows.values() if name.casefold() in re.sub(r'\s', '', row['title']).casefold()]
        except Exception:
            errors.append('publisher_index_unavailable')
            return []
    # Feed discovery is independent of the discussion. Merge all leads before ranking.
    posts, *groups = await asyncio.gather(discussion, rss(), index())
    candidates = {row['url']: row for rows in groups for row in rows}
    for lead in posts['leads']:
        for url in lead['article_links']:
            host = urlsplit(url).hostname.removeprefix('www.')
            source = next(key for key, value in PUBLISHERS.items() if value == host)
            candidates.setdefault(url, {'url': url, 'title': lead['text'][:150], 'source': source, 'date': None})
    terms = set(EVENT.findall(query))
    def score(row):
        title = row['title']
        current = not row['date'] or date(row['date']).astimezone(KST).date() == now.astimezone(KST).date()
        return (20 if current else 0) + 3*len(set(EVENT.findall(title))) + 4*len(set(NEGATIVE.findall(title))) + 8*sum(term in title for term in terms)
    ranked = sorted(candidates.values(), key=lambda row: (score(row), row['date'] or ''), reverse=True)
    by_title = {}
    for row in ranked:
        title = plain(re.sub(r'\s*-\s*'+re.escape(row['source'])+r'$', '', row['title'])).replace('\\', '')
        previous = by_title.get(title)
        if previous is None or publisher_url(row['url']) and not publisher_url(previous['url']):
            by_title[title] = row
    selected = list(by_title.values())[:3]
    async def one(row):
        try:
            return await article(session, row, name, now)
        except Exception:
            errors.append('article_body_unavailable')
            return None
    tasks = [asyncio.create_task(one(row)) for row in selected]
    values = []
    if tasks:
        try:
            done, pending = await asyncio.wait(tasks, timeout=BODY_WAIT_SECONDS)
            values = [task.result() for task in tasks if task in done and not task.cancelled()]
            if pending:
                errors.append('article_deadline_partial')
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    articles, seen = [], set()
    for value in values:
        if value and value['url'] not in seen:
            articles.append(value); seen.add(value['url'])
    return {'articles': articles[:2], 'candidates': [{key: row[key] for key in ('title', 'source', 'date')} for row in ranked[:5]],
            'candidate_count': len(candidates), 'errors': errors,
            'coverage_basis': 'discovery and body extraction, not causal verification'}


async def community(session, code, now):
    result = {'source': f'https://stock.naver.com/domestic/stock/{code}/discussion',
              'sample_limit': 30, 'sampled': 0, 'leads': [], 'verified': False, 'coverage': 'latest_sample_only'}
    params = {'itemCode': code, 'discussionType': 'domesticStock', 'isHolderOnly': 'false',
              'excludesItemNews': 'false', 'isItemNewsOnly': 'false', 'pageSize': 30}
    try:
        payload = json.loads(await asyncio.wait_for(read(session, DISCUSSION_URL+'?'+urlencode(params)), 5))
        posts = payload['posts']
        if not isinstance(posts, list) or len(posts) > 30:
            raise ValueError('community_shape')
        for row in posts:
            if (not isinstance(row, dict) or row.get('itemCode') != code or row.get('discussionType') != 'domesticStock'
                    or row.get('replyDepth') != 0 or row.get('isCleanbotPassed') is not True):
                continue
            stamp = datetime.fromisoformat(row['writtenAt'])
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=KST)
            if not now-timedelta(hours=24) <= stamp <= now+timedelta(minutes=5):
                continue
            result['sampled'] += 1
            text = plain(row.get('title', '')+' '+row.get('contentSwReplacedButImg', ''), 500)
            if not EVENT.search(text):
                continue
            identifier = row.get('id', '')
            if not isinstance(identifier, str) or not re.fullmatch(r'\d{1,20}', identifier):
                continue
            raw_links = re.findall(r'https?://[^\s<>"\]\)]+', html.unescape(row.get('contentSwReplaced', '')))
            links = list(dict.fromkeys(url for url in raw_links if publisher_url(url)))[:3]
            result['leads'].append({'url': result['source']+'/'+identifier, 'posted_at': stamp.isoformat(),
                                    'text': text, 'article_links': links, 'verified': False})
        result['leads'] = result['leads'][:4]
    except Exception:
        result['error'] = 'community_unavailable'
    return result


async def collect(plan, query, *, on_snapshot=None, now=None):
    import aiohttp
    now = now or datetime.now(timezone.utc)
    try:
        result = await asyncio.wait_for(fetch_snapshot(plan['term']), 12)
    except Exception:
        result = {'ok': False}
    reference = {'analysis_profile': 'stock', 'reasoning_effort': 'high', 'instruction': INSTRUCTION,
                 'requested_at': now.isoformat(), 'errors': [], 'news': {'articles': []},
                 'research_targets': [plan['term']+' '+plan['day']+' 당일 기업 재료와 장중 움직임 원문 확인']}
    if not result.get('ok'):
        explicit = bool(re.fullmatch(r'\d{6}', plan['term'])) or plan['term'] in set(ALIASES.values())
        if not explicit and result.get('error_category') in ('not_found', 'unsupported_market'):
            return None
        reference['stock'] = {'term': plan['term']}
        reference['errors'].append('stock_quote_unavailable')
        reference['research_targets'] = [plan['term']+' '+plan['day']+' 당일 기업 재료와 장중 움직임 원문 확인']
        return reference
    snapshot = result['snapshot']
    code = snapshot.get('api_code')
    if snapshot.get('scope') != 'domestic' or snapshot.get('kind') != 'stock' or not re.fullmatch(r'\d{6}', code or ''):
        if re.fullmatch(r'\d{6}', plan['term']):
            reference['stock'] = {'term': plan['term']}
            reference['errors'].append('stock_identity_mismatch')
            return reference
        return None
    if re.fullmatch(r'\d{6}', plan['term']) and code != plan['term']:
        reference['stock'] = {'term': plan['term']}
        reference['errors'].append('stock_identity_mismatch')
        return reference
    points = [point for point in snapshot['points'] if date(point['time']) <= now+timedelta(seconds=60)]
    if not points:
        reference['stock'] = {'term': plan['term']}
        reference['errors'].append('stock_time_invalid')
        return reference
    snapshot = {**snapshot, 'points': points, 'as_of': points[-1]['time'], 'current_price': points[-1]['price']}
    previous = finite_number(snapshot.get('previous_close'), positive=True)
    reference['stock'] = {'name': snapshot['name'], 'code': code, 'value': snapshot['current_price'],
        'previous_close': previous, 'change_percent': (snapshot['current_price']/previous-1)*100 if previous else None,
        'as_of': snapshot['as_of'], 'trade_date': date(snapshot['as_of']).astimezone(KST).date().isoformat(),
        'market_status': snapshot['market_status'], 'source': snapshot['source_url'], 'intraday': intraday(snapshot)}
    stock = reference['stock']
    stock['observations'] = [point for i, point in enumerate(points)
                             if i in (0, len(points)-1) or date(point['time']).minute == 0][-12:]
    stock['observations'] = [{key: point[key] for key in ('time', 'price')} for point in stock['observations']]
    if on_snapshot is not None:
        when = date(stock['as_of']).astimezone(KST).strftime('%m/%d %H:%M')
        change = f" ({stock['change_percent']:+.2f}%)" if stock['change_percent'] is not None else ''
        text = f"{stock['name']} {stock['value']:,.0f}원{change} · {when} 네이버 관측값이다냐."
        move = stock['intraday']
        if move:
            text += f"\n분봉 고점 {move['high_time']} {move['high']:,.0f}원에서 {abs(move['from_high_percent']):.2f}% 내려온 상태다냐."
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=16), trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(), headers={'User-Agent': 'Mozilla/5.0'}) as session:
        async def collect_news(discussion):
            try:
                name = re.sub(r'\s', '', stock['name'])
                reference['news'] = await asyncio.wait_for(news(session, name, query, now, discussion), 24)
            except Exception:
                reference['errors'].append('stock_news_unavailable')
        async with asyncio.TaskGroup() as group:
            discussion = group.create_task(community(session, code, now))
            group.create_task(collect_news(discussion))
            if on_snapshot is not None:
                reference['preliminary_sent'] = await on_snapshot(text) is True
        reference['community'] = discussion.result()
    if not any(row['relation'] == 'session' for row in reference['news']['articles']):
        reference['errors'].append('session_article_body_missing')
    reference['research_targets'] = [stock['name']+' '+plan['day']+' 당일 재료·반론·기사 공개와 장중 반락의 발생 순서 확인']
    def size():
        return len(json.dumps(reference, ensure_ascii=False, separators=(',', ':')))
    if size() > 10500:
        reference['news'].pop('candidates', None)
        reference.setdefault('context_omissions', []).append('기사 후보 목록: 입력 한도')
    while size() > 10500 and reference['community']['leads']:
        reference['community']['leads'].pop()
        reference.setdefault('context_omissions', []).append('미검증 게시글 단서: 입력 한도')
    while size() > 10500 and any(len(row['content']) > 1800 for row in reference['news']['articles']):
        row = max(reference['news']['articles'], key=lambda row: len(row['content']))
        row['content'] = row['content'][:-500]
        row['truncated'] = True
    return reference
