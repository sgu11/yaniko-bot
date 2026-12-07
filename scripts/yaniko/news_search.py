"""Credential-free Google News RSS lookup for the external Discord relay.

Only the fixed RSS endpoint is fetched; publisher/redirect links are never
followed. Feed dates are metadata, not verified event or original publish dates.
"""
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import html
import re
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

ENDPOINT = 'https://news.google.com/rss/search'
MAX_BYTES = 512 * 1024


def clean(value, limit):
    value = re.sub(r'<[^>]*>', '', html.unescape(value or ''))
    value = ' '.join(value.split())[:limit]
    return re.sub(r'([\\\[\]()*_`])', r'\\\1', value)


def parse_feed(raw, now=None, *, limit=5):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('feed_limit')
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
        raise ValueError('feed_size')
    text = raw.decode('utf-8-sig')
    if '<!DOCTYPE' in text.upper() or '<!ENTITY' in text.upper():
        raise ValueError('feed_declaration')
    root = ET.fromstring(text)
    if root.tag != 'rss' or root.find('channel') is None:
        raise ValueError('feed_shape')
    now = now or datetime.now(timezone.utc)
    rows, seen = [], set()
    for item in root.findall('./channel/item')[:200]:
        try:
            stamp = parsedate_to_datetime(item.findtext('pubDate', ''))
            if stamp.tzinfo is None or not now - timedelta(days=7) <= stamp <= now + timedelta(minutes=5):
                continue
            link = item.findtext('link', '').strip()
            parsed = urlsplit(link)
            if (len(link) > 800 or parsed.scheme != 'https' or parsed.netloc != 'news.google.com'
                    or not re.fullmatch(r'/(?:rss/)?articles/[A-Za-z0-9_-]+', parsed.path)
                    or not re.fullmatch(r'https://news\.google\.com/(?:rss/)?articles/[A-Za-z0-9_-]+(?:\?[A-Za-z0-9_=&%.-]*)?', link)
                    or any(ord(c) < 33 for c in link)):
                continue
            title = clean(item.findtext('title'), 160)
            source = clean(item.findtext('source'), 60)
            key = (title.casefold(), source.casefold())
            if not title or not source or key in seen:
                continue
            seen.add(key)
            rows.append({'title': title, 'source': source, 'date': stamp.isoformat(), 'url': link})
        except (ValueError, TypeError, OverflowError):
            continue
    return sorted(rows, key=lambda row: datetime.fromisoformat(row['date']), reverse=True)[:limit]


async def search_news(query):
    if (not isinstance(query, str) or not 1 <= len(query.strip()) <= 200
            or any(ord(c) < 32 for c in query)):
        return {'ok': False, 'text': '`/news 검색어`로 200자 이내의 주제를 적어달라냐.'}
    import aiohttp
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), trust_env=False) as session:
            async with session.get(ENDPOINT, params={'q': query.strip() + ' when:7d',
                    'hl': 'ko', 'gl': 'KR', 'ceid': 'KR:ko'}, allow_redirects=False) as response:
                if response.status != 200:
                    raise ValueError('feed_unavailable')
                raw = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    raw.extend(chunk)
                    if len(raw) > MAX_BYTES:
                        raise ValueError('feed_size')
        rows = parse_feed(bytes(raw))
        if not rows:
            return {'ok': True, 'items': [], 'text': 'Google News에서 최근 7일로 날짜를 확인할 수 있는 기사를 찾지 못했다냐.'}
        lines = ['Google News 최근 7일 검색 결과 중 최신순 최대 5건이다냐. 시각은 RSS 제공 기준이며 본문·사건일은 아직 확인하지 않았다냐.']
        for row in rows:
            lines.append(f"[{row['title']}]({row['url']}) — {row['source']} · {row['date']}")
        return {'ok': True, 'items': rows, 'text': '\n\n'.join(lines)}
    except Exception:
        return {'ok': False, 'text': '지금 Google News 목록을 가져오지 못했다냐. 일반 질문으로 다시 물으면 기존 웹 검색으로 조사할 수 있다냐.'}
