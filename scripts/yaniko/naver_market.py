"""Fixed, keyless Naver market-index JSON and provider-owned PNGs.

Quotes, units, futures months and dates retain the provider's meaning. No
caller URL, redirect, cookie, credential or model-generated symbol is fetched.
"""
import asyncio
import copy
from datetime import datetime, timezone
import math
import re
import time
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

BASE = 'https://stock.naver.com/api/securityService/marketindex'
MAX_BYTES = 2 * 1024 * 1024
PERIOD_NAMES = {'week': '주', 'month': '월', 'year': '연'}
PERIOD_COUNT = 20
PRICE_PAGE_SIZE = 60
MAX_PERIOD_PAGES = 123
PAGE_CONCURRENCY = 5
PERIOD_TIMEOUT = 10
KST = ZoneInfo('Asia/Seoul')
ZONE_ALIASES = {'CST6CDT': 'America/Chicago', 'EST5EDT': 'America/New_York'}
ROWS = (
    ('energy', 'CLcv1', 'USD/BBL', 'wti 서부텍사스유'),
    ('energy', 'LCOcv1', 'USD/BBL', '브렌트 브렌트유 brent'),
    ('energy', 'DCBc1', 'USD/BBL', '두바이 두바이유 dubai'),
    ('energy', 'RBcv1', 'USD/U GAL', '가솔린 rbob'),
    ('energy', 'HOcv1', 'USD/U GAL', '난방유'),
    ('energy', 'NGcv1', 'USD/MMBTU', '천연가스 천가'),
    ('energy', 'OIL_GSL', '원/리터', '휘발유'),
    ('energy', 'OIL_LO', '원/리터', '경유'),
    ('energy', 'OIL_HGSL', '원/리터', '고급휘발유'),
    ('energy', 'QMcv1', 'USD/BBL', '미니원유'),
    ('energy', 'QHc1', 'USD/U GAL', '미니난방유'),
    ('energy', 'QGcv1', 'USD/MMBTU', '미니천연가스'),
    ('energy', 'LGOcv1', 'USD/TONNE', '가스오일'),
    ('metals', 'GCcv1', 'USD/OZS', '금 국제금 골드 gold'),
    ('metals', 'M04020000', '원/g', '국내금 krx금'),
    ('metals', 'SIcv1', 'USD/OZS', '은 silver'),
    ('metals', 'HGcv1', 'USD/LBS', '구리 구리선물 copper'),
    ('metals', 'CMCU0', 'USD/TONNE', '구리현물'),
    ('metals', 'PLcv1', 'USD/OZS', '백금 platinum'),
    ('metals', 'PAcv1', 'USD/OZS', '팔라듐'),
    ('metals', 'TIOc1', 'USD/DMT', '철광석'),
    ('metals', 'CMAA0', 'USD/TONNE', '알루미늄 알루미늄합금'),
    ('metals', 'CMPB0', 'USD/TONNE', '납'),
    ('metals', 'CMZN0', 'USD/TONNE', '아연'),
    ('metals', 'CMNI0', 'USD/TONNE', '니켈'),
    ('metals', 'CMSN0', 'USD/TONNE', '주석'),
    ('agricultural', 'Ccv1', 'USc/BSH', '옥수수 corn'),
    ('agricultural', 'Scv1', 'USc/BSH', '대두 콩'),
    ('agricultural', 'Wcv1', 'USc/BSH', '소맥 밀 wheat'),
    ('agricultural', 'LHcv1', 'USc/LBS', '돈육 돼지고기'),
    ('agricultural', 'KCcv1', 'USc/LBS', '커피 coffee'),
    ('agricultural', 'SBcv1', 'USc/LBS', '설탕 sugar'),
    ('agricultural', 'SMcv1', 'USD/TONS', '대두박'),
    ('agricultural', 'BOcv1', 'USc/LBS', '대두유'),
    ('agricultural', 'RRcv1', 'USD/CWT', '현미 쌀'),
    ('agricultural', 'CTcv1', 'USc/LBS', '면화'),
    ('agricultural', 'OJcv1', 'USc/LBS', '오렌지주스'),
    ('agricultural', 'CCcv1', 'USD/TONNE', '코코아'),
    ('agricultural', 'LCcv1', 'USc/LBS', '생우'),
    ('agricultural', 'FCcv1', 'USc/LBS', '비육우'),
    ('transport', '.BADI', None, 'bdi 운임 운임지수 운송지수 건화물선'),
    ('transport', '.BACI', None, 'bci 케이프사이즈'),
    ('transport', '.BPNI', None, 'bpi 파나막스'),
    ('transport', '.BSIS', None, 'bsi 수프라막스 슈프라막스'),
    ('transport', '.BHSI', None, 'bhi 핸디사이즈'),
    ('transport', '.BAID', None, 'bdti 원유유조선'),
    ('transport', '.BAIT', None, 'bcti 석유제품선'),
    ('transport', '.SCFIDXSSE', None, 'scfi 상하이운임 상하이컨테이너'),
    ('transport', '.CCFIDXSSE', None, 'ccfi 중국운임 중국컨테이너'),
    ('exchange', 'FX_USDKRW', 'KRW', '환율 달러 달러원 원달러 usd usdkrw'),
    ('exchange', 'FX_JPYKRW', 'KRW', '엔 엔화 엔원 jpy jpykrw'),
    ('exchange', 'FX_CNYKRW', 'KRW', '위안 위안화 cny cnykrw'),
    ('exchange', 'FX_EURKRW', 'KRW', '유로 eur eurkrw'),
    ('exchange', 'FX_GBPKRW', 'KRW', '파운드 gbp gbpkrw'),
    ('bond', 'US1MT=RR', None, '미국채1개월 미국국채1개월 us1m ust1m'),
    ('bond', 'US2MT=RR', None, '미국채2개월 미국국채2개월 us2m ust2m'),
    ('bond', 'US3MT=RR', None, '미국채3개월 미국국채3개월 us3m ust3m'),
    ('bond', 'US6MT=RR', None, '미국채6개월 미국국채6개월 us6m ust6m'),
    ('bond', 'US1YT=RR', None, '미국채1 미국채1년 미국국채1 미국국채1년 미국1년물 us1y ust1y'),
    ('bond', 'US2YT=RR', None, '미국채2 미국채2년 미국국채2 미국국채2년 미국2년물 미2년 us2y ust2y'),
    ('bond', 'US3YT=RR', None, '미국채3 미국채3년 미국국채3 미국국채3년 미국3년물 us3y ust3y'),
    ('bond', 'US5YT=RR', None, '미국채5 미국채5년 미국국채5 미국국채5년 미국5년물 미5년 us5y ust5y'),
    ('bond', 'US7YT=RR', None, '미국채7 미국채7년 미국국채7 미국국채7년 미국7년물 us7y ust7y'),
    ('bond', 'US10YT=RR', None, '미국채10 미국채10년 미국국채10 미국국채10년 미국10년물 미10년 us10y ust10y 미국채 미국국채'),
    ('bond', 'US20YT=RR', None, '미국채20 미국채20년 미국국채20 미국국채20년 미국20년물 us20y ust20y'),
    ('bond', 'US30YT=RR', None, '미국채30 미국채30년 미국국채30 미국국채30년 미국30년물 미30년 us30y ust30y'),
)
INSTRUMENTS = {code: (category, unit) for category, code, unit, _ in ROWS}
ALIASES = {alias.casefold(): code for _, code, _, names in ROWS for alias in names.split()}
ALIASES.update({code.casefold(): code for code in INSTRUMENTS})
OIL_TERMS = {'유가', '원유', '국제유가', '기름값'}
OIL_CODES = ('CLcv1', 'OIL_GSL', 'LCOcv1', 'DCBc1')
OIL_LABELS = dict(zip(OIL_CODES, ('WTI', '국내 휘발유', '브렌트유', '두바이유')))
PRICE_END = re.compile(
    r'(.+?)\s*(?:(?:의|는|은)\s*)?(?:(?:시세|현재가|가격|현황|시황|환율|값)\s*(?:만\s*)?'
    r'(?:좀\s*)?(?:알려\s*줘|조회해\s*줘|보여\s*줘|어때|어떻게\s*됐어|얼마(?:야|니)?)?'
    r'|얼마(?:야|니)?|어때|어떻게\s*됐어)[?!.]*', re.I)
PRICE_CAUSE = re.compile(
    r'(?:왜\s*(?:올랐|내렸|떨어졌|오르|내리|급등|급락|변했)|원인|이유|분석)', re.I)
UNITS = {'USD/BBL': '달러/배럴', 'USD/OZS': '달러/온스', 'USD/LBS': '달러/파운드',
         'USD/TONNE': '달러/톤', 'USD/TONS': '달러/미국톤', 'USD/DMT': '달러/건톤',
         'USD/CWT': '달러/100파운드', 'USD/U GAL': '달러/갤런',
         'USD/MMBTU': '달러/MMBtu', 'USc/BSH': '센트/부셸', 'USc/LBS': '센트/파운드',
         'KRW': '원', '원/리터': '원/리터', '원/g': '원/g', None: '포인트'}
_cache = {}
_period_cache = {}


def resolve(term):
    return ALIASES.get(term.casefold()) if isinstance(term, str) else None


def is_market_term(term):
    return isinstance(term, str) and (term.casefold() in OIL_TERMS or resolve(term) is not None)


def quote_term(query, *, analysis=False):
    """Accept current prices for registered market instruments only."""
    text = re.sub(r'^(?:지금|현재|오늘|요즘)\s*', '', query.strip())
    if analysis:
        match = PRICE_CAUSE.search(text)
        text = text[:match.start()].strip() if match else ''
        text = re.sub(r'\s*(?:시세|가격|현황|시황|값)(?:이|가|은|는)?$', '', text) if not (text in OIL_TERMS or resolve(text)) else text
    elif match := PRICE_END.fullmatch(text):
        text = match[1]
    elif text.rstrip('?!.').casefold() not in OIL_TERMS | {'wti', '브렌트유', '두바이유'}:
        return None
    key = re.sub(r'\s+', '', text.strip().rstrip('?!.')).casefold()
    if key not in OIL_TERMS and resolve(key) is None and analysis:
        key = re.sub(r'(?:이|가|은|는)$', '', key)
    return '유가' if key in OIL_TERMS else resolve(key)


def instrument_label(code):
    return OIL_LABELS.get(code) or next(row[3].split()[0] for row in ROWS if row[1] == code)


async def quote_pack(term, *, timeout=4):
    requested = OIL_CODES if term in OIL_TERMS else (resolve(term),)
    if None in requested:
        return None
    return await quotes_for(requested, timeout=timeout)


async def quotes_for(requested, *, timeout=4):
    if not 0 < len(requested) <= len(OIL_CODES) or any(code not in INSTRUMENTS for code in requested):
        return None

    async def one(code):
        try:
            result = await asyncio.wait_for(fetch_snapshot(code), timeout)
        except TimeoutError:
            return None
        return result.get('snapshot') if result['ok'] else None

    values = await asyncio.gather(*(one(code) for code in requested))
    return {'codes': list(requested), 'quotes': {code: item for code, item in zip(requested, values) if item}}


def numeric(value, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError('market_shape')
    text = str(value).replace(',', '')
    if not re.fullmatch(r'[+-]?\d+(?:\.\d+)?', text):
        raise ValueError('market_shape')
    result = float(text)
    if not math.isfinite(result) or abs(result) > 1e15 or positive and result <= 0:
        raise ValueError('market_shape')
    return result


def stamp(value):
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError('market_date')
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError('market_date')
    if (moment - datetime.now(timezone.utc)).total_seconds() > 300:
        raise ValueError('market_date')
    return moment


async def get_json(session, url, params=None):
    async with session.get(url, params=params, allow_redirects=False) as response:
        if response.status != 200 or response.content_type != 'application/json':
            raise ValueError('market_http')
        raw = bytearray()
        async for chunk in response.content.iter_chunked(16384):
            raw.extend(chunk)
            if len(raw) > MAX_BYTES:
                raise ValueError('market_size')
        import json
        return json.loads(raw)


def chart_url(value, code):
    if not isinstance(value, str) or len(value) > 300:
        return False
    parsed = urlsplit(value)
    return (parsed.scheme == 'https' and parsed.netloc == 'financial-vn.pstatic.net'
            and not parsed.query and not parsed.fragment
            and re.fullmatch(r'/chart/mobile/(?:world|marketindex)/(?:day|month|area/month)/'
                             + re.escape(code) + r'_end\.png', parsed.path) is not None)


def parse_quote(payload, code):
    category, expected_unit = INSTRUMENTS[code]
    if category == 'exchange':
        payload = payload.get('exchangeInfo') if isinstance(payload, dict) else None
    if (not isinstance(payload, dict) or payload.get('reutersCode') != code
            or payload.get('categoryType') != category or payload.get('unit') != expected_unit):
        raise ValueError('market_identity')
    name = payload.get('name')
    if not isinstance(name, str) or not 1 <= len(name) <= 80 or any(ord(c) < 32 for c in name):
        raise ValueError('market_shape')
    exchange = payload.get('stockExchangeType') or {}
    if category == 'bond':
        # Naver's US Treasury list omits exchange and unit metadata.
        maturity = re.fullmatch(r'US(\d+)([MY])T=RR',code)
        expected_name = f"미국 국채 {maturity[1]}{'개월' if maturity[2]=='M' else '년'}" if maturity else None
        if payload.get('nationType') != 'USA' or name != expected_name:
            raise ValueError('market_identity')
        zone = 'America/New_York'
    else:
        zone = ZONE_ALIASES.get(exchange.get('zoneId'), exchange.get('zoneId'))
    ZoneInfo(zone)
    as_of = stamp(payload.get('localTradedAt'))
    current = numeric(payload.get('closePrice'), positive=True)
    delta = numeric(payload.get('fluctuations'))
    percent = numeric(payload.get('fluctuationsRatio'))
    previous = current - delta
    if previous <= 0 or abs(delta / previous * 100 - percent) > 0.15:
        raise ValueError('market_change')
    month = payload.get('month') or ''
    if month and not re.fullmatch(r'\d{2}\.\d{2}\.', month):
        raise ValueError('market_month')
    unit = '%' if category == 'bond' else UNITS[expected_unit]
    if code == 'FX_JPYKRW':
        name = '일본 엔/원 (100엔당)'
    elif category == 'exchange':
        name += '/원'
    kind = 'bond' if category == 'bond' else 'futures' if month else 'index' if category == 'transport' else 'stock'
    delay = payload.get('delayTime')
    if delay is not None and (type(delay) is not int or not 0 <= delay <= 1440):
        raise ValueError('market_delay')
    data_type = payload.get('priceDataType')
    status = ('CLOSE' if data_type == 'CLOSING_PRICE' else
              payload.get('marketStatus') or 'UNKNOWN')
    if category == 'exchange':
        status = 'NOTICE'
    elif category == 'transport' or code.startswith('OIL_'):
        status = 'PUBLISHED'
    elif status == 'OPEN' and delay:
        status = 'DELAYED'
    lines = (payload.get('imageChartUrlInfo') or {}).get('line') or {}
    candidates = [(period, lines.get(period)) for period in ('day', 'month')]
    chosen = next(((period, url) for period, url in candidates if chart_url(url, code)), (None, None))
    return {'provider': 'naver_market', 'name': name, 'code': code, 'category': category,
            'market': '미국 국채 수익률' if category == 'bond' else exchange.get('name') or exchange.get('nameKor') or '네이버 시장지표',
            'currency': unit, 'kind': kind, 'timezone': zone, 'market_status': status,
            'as_of': as_of.isoformat(), 'current_price': current, 'previous_close': previous,
            'change': delta, 'change_percent': percent, 'month': month,
            'delay_minutes': delay, 'price_data_type': data_type,
            'decimal_unit': min(8, len(str(payload['closePrice']).split('.')[1]) if '.' in str(payload['closePrice']) else 0),
            'points': [{'time': as_of.isoformat(), 'price': current}],
            'chart_period': chosen[0], 'chart_url': chosen[1],
            'source_url': 'https://stock.naver.com/market/marketindex/'
                          + ('exchangeRate/exchange' if category == 'exchange' else
                             'bondAndInterest/bond' if category == 'bond' else category)}


async def fetch_snapshot(term):
    code = resolve(term)
    if code is None:
        return {'ok': False, 'error_text': '그 시장지표는 아직 연결되지 않았다냐.'}
    cached = _cache.get(code)
    if cached and time.monotonic() - cached[0] < 30:
        return {'ok': True, 'snapshot': copy.deepcopy(cached[1])}
    try:
        import aiohttp
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8), trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(), headers={'User-Agent': 'Mozilla/5.0',
                'Referer': 'https://stock.naver.com/'}) as session:
            category, _ = INSTRUMENTS[code]
            if category == 'bond':
                rows = await get_json(session, BASE + '/bond/nation/USA', {'sortType':'maturityDesc'})
                if not isinstance(rows,list) or len(rows)>100:
                    raise ValueError('market_shape')
                matches = [row for row in rows if isinstance(row,dict) and row.get('reutersCode')==code]
                if len(matches)!=1:
                    raise ValueError('market_identity')
                payload = matches[0]
                for row in rows:
                    other=row.get('reutersCode') if isinstance(row,dict) else None
                    if other in INSTRUMENTS and INSTRUMENTS[other][0]=='bond':
                        try:
                            _cache[other]=(time.monotonic(),parse_quote(row,other))
                        except (ValueError,TypeError):
                            pass
            else:
                payload = await get_json(session, BASE + '/' + category + '/' + quote(code, safe=''))
        snapshot = parse_quote(payload, code)
    except Exception:
        return {'ok': False, 'error_text': '지금 네이버 시장지표를 가져오지 못했다냐. 잠시 후 다시 불러달라냐.'}
    _cache[code] = (time.monotonic(), snapshot)
    return {'ok': True, 'snapshot': copy.deepcopy(snapshot)}


def format_summary(snapshot):
    value = f"{snapshot['current_price']:,.{snapshot['decimal_unit']}f}"
    month = f" · {snapshot['month']} 최근월물 선물" if snapshot['month'] else ''
    when = stamp(snapshot['as_of']).astimezone(KST)
    age = (datetime.now(timezone.utc) - when).total_seconds()
    delayed = snapshot['delay_minutes']
    status = (f'{delayed}분 지연' if delayed else '고시환율' if snapshot['category'] == 'exchange'
              else '발표값' if snapshot['category'] == 'transport' or snapshot['code'].startswith('OIL_')
              else '장중' if snapshot['market_status'] == 'OPEN' else '마감값' if snapshot['market_status'] == 'CLOSE'
              else '최근 관측·장 상태 미확인')
    basis = '' if snapshot['market_status'] == 'OPEN' and delayed == 0 and -60 <= age <= 300 and status == '장중' else when.strftime('%m/%d %H:%M 기준 · ')
    move = (f"{snapshot['change']:+.4f}%p, {snapshot['change']*100:+.2f}bp" if snapshot['kind']=='bond'
            else f"{snapshot['change']:+g}, {snapshot['change_percent']:+.2f}%")
    descriptor = ' 수익률' if snapshot['kind']=='bond' else ''
    return (f"{snapshot['name']}{descriptor} {value} {snapshot['currency']}"
            f" (전일비 {move})이다냐.\n"
            f"{basis}{status}{month} · [네이버 시장지표]({snapshot['source_url']})")


async def fetch_chart(snapshot, *, daily=False):
    """One official PNG, or 20 observed daily rows. Never fabricate OHLC."""
    import aiohttp
    code, category = snapshot['code'], snapshot['category']
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8), trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(), headers={'User-Agent': 'Mozilla/5.0'}) as session:
        if not daily and chart_url(snapshot.get('chart_url'), code):
            try:
                async with session.get(snapshot['chart_url'], allow_redirects=False) as response:
                    if response.status != 200 or response.content_type != 'image/png':
                        raise ValueError('chart_http')
                    raw = bytearray()
                    async for chunk in response.content.iter_chunked(16384):
                        raw.extend(chunk)
                        if len(raw) > MAX_BYTES:
                            raise ValueError('chart_size')
                from stock_chart import decode_chart
                decode_chart(bytes(raw))
                return 'official', bytes(raw), '당일' if snapshot['chart_period'] == 'day' else '최근 1개월'
            except (ValueError, OSError, aiohttp.ClientError, TimeoutError):
                pass
        rows = await get_json(session, BASE + '/' + category + '/' + quote(code, safe='') + '/prices',
                              {'page': 1, 'pageSize': 20})
    if not isinstance(rows, list) or not 2 <= len(rows) <= 20:
        raise ValueError('chart_shape')
    points, candles, seen = [], [], set()
    for row in reversed(rows):
        if not isinstance(row, dict):
            raise ValueError('chart_shape')
        raw_date = row.get('localTradedAt')
        when = (datetime.fromisoformat(raw_date).replace(tzinfo=ZoneInfo(snapshot['timezone']))
                if isinstance(raw_date, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw_date)
                else stamp(raw_date))
        date = when.strftime('%Y%m%d')
        if date in seen or points and when <= datetime.fromisoformat(points[-1]['time']):
            raise ValueError('chart_date')
        seen.add(date)
        close = numeric(row.get('closePrice'), positive=True)
        points.append({'time': when.isoformat(), 'price': close})
        try:
            opened, high, low = [numeric(row.get(key), positive=True) for key in ('openPrice', 'highPrice', 'lowPrice')]
            if not low <= min(opened, close) <= max(opened, close) <= high:
                raise ValueError('chart_ohlc')
            candles.append({'date': date, 'open': opened, 'high': high, 'low': low, 'close': close, 'volume': None})
        except ValueError:
            pass
    snapshot['points'] = points
    # Naver shipping rows can carry OHLC-shaped fields for weekly observations.
    if daily and category != 'transport' and len(candles) == len(points):
        snapshot['candles'] = candles
        return 'candles', None, f'최근 {len(candles)}거래일 일봉'
    snapshot['series_period'] = 'daily'
    return 'line', None, f'최근 {len(points)}개 발표값 추이'


def period_index(day, period):
    if period == 'week':
        return (day.toordinal() - 1) // 7
    if period == 'month':
        return day.year * 12 + day.month - 1
    return day.year


def period_observation(row, zone, today):
    if not isinstance(row, dict):
        raise ValueError('chart_shape')
    raw_date = row.get('localTradedAt')
    when = (datetime.fromisoformat(raw_date).replace(tzinfo=zone)
            if isinstance(raw_date, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw_date)
            else stamp(raw_date).astimezone(zone))
    if when.date() > today:
        raise ValueError('chart_date')
    return when, numeric(row.get('closePrice'))


def period_ohlc(row, close):
    try:
        opened, high, low = (numeric(row.get(key)) for key in ('openPrice', 'highPrice', 'lowPrice'))
    except ValueError:
        return None
    if low <= min(opened, close) <= max(opened, close) <= high:
        return opened, high, low
    return None


async def collect_periods(session, snapshot, period):
    code, category = snapshot['code'], snapshot['category']
    if INSTRUMENTS[code][0] != category or period not in PERIOD_NAMES:
        raise ValueError('chart_target')
    url = BASE + '/' + category + '/' + quote(code, safe='') + '/prices'
    zone = ZoneInfo(snapshot['timezone'])
    today = datetime.now(zone).date()
    read_ohlc = category not in {'exchange', 'transport'} and not code.startswith('OIL_')
    periods = {}
    previous = None
    newest = None

    async def page(number):
        return await get_json(session, url, {'page': number, 'pageSize': PRICE_PAGE_SIZE})

    batch_start, batch_size = 1, 1
    while batch_start <= MAX_PERIOD_PAGES:
        batch_end = min(batch_start + batch_size, MAX_PERIOD_PAGES + 1)
        responses = await asyncio.gather(*(page(n) for n in range(batch_start, batch_end)),
                                         return_exceptions=True)
        for rows in responses:
            if isinstance(rows, Exception):
                raise rows
            if not isinstance(rows, list) or len(rows) > PRICE_PAGE_SIZE:
                raise ValueError('chart_shape')
            for row in rows:
                when, close = period_observation(row, zone, today)
                day = when.date()
                if previous is not None and day >= previous:
                    raise ValueError('chart_date')
                previous = day
                index = period_index(day, period)
                if newest is None:
                    newest = index
                if index <= newest - PERIOD_COUNT:
                    return periods
                ohlc = period_ohlc(row, close) if read_ohlc else None
                if index not in periods:
                    periods[index] = {'time': when.isoformat(), 'first_day': day, 'close': close, 'ohlc': ohlc}
                else:
                    bucket = periods[index]
                    bucket['first_day'] = day
                    if ohlc is None or bucket['ohlc'] is None:
                        bucket['ohlc'] = None
                    else:
                        _, high, low = bucket['ohlc']
                        bucket['ohlc'] = (ohlc[0], max(high, ohlc[1]), min(low, ohlc[2]))
            if len(rows) < PRICE_PAGE_SIZE:
                return periods
        batch_start, batch_size = batch_end, PAGE_CONCURRENCY
    raise ValueError('chart_page_limit')


async def fetch_period_chart(snapshot, period):
    import aiohttp

    code = snapshot['code']
    key = (code, period)
    cached = _period_cache.get(key)
    if cached and time.monotonic() - cached[0] < 300:
        periods = cached[1]
    else:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4), trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(), headers={'User-Agent': 'Mozilla/5.0',
                'Referer': 'https://stock.naver.com/'}) as session:
            periods = await collect_periods(session, snapshot, period)
        if not periods:
            raise ValueError('chart_shape')
        _period_cache[key] = (time.monotonic(), periods)
    buckets = list(reversed(periods.values()))
    first, last = buckets[0]['first_day'], buckets[-1]['time'][:10]
    name = PERIOD_NAMES[period]
    contiguous = max(periods) - min(periods) + 1 == len(periods)
    if contiguous and all(bucket['ohlc'] is not None for bucket in buckets):
        snapshot['candles'] = [
            {'date': bucket['time'][:10].replace('-', ''), 'open': bucket['ohlc'][0],
             'high': bucket['ohlc'][1], 'low': bucket['ohlc'][2], 'close': bucket['close'],
             'volume': None} for bucket in buckets]
        style, label = 'candles', f'{name}봉'
    else:
        snapshot['points'] = [{'time': bucket['time'], 'price': bucket['close']} for bucket in buckets]
        style, label = 'line', f'{name}별 마지막 관측값'
    detail = f'{label} {len(buckets)}개 ({first}~{last})'
    today = datetime.now(ZoneInfo(snapshot['timezone'])).date()
    if max(periods) == period_index(today, period):
        detail += ' · 진행 중인 기간 포함'
    return style, detail


async def market_reply(term, daily=False, *, period=None):
    aggregate = term.casefold() in OIL_TERMS
    quotes = await asyncio.gather(*(fetch_snapshot(code) for code in OIL_CODES)) if aggregate else None
    result = quotes[0] if aggregate else await fetch_snapshot(term)
    if not result['ok']:
        return {'ok': False, 'text': result['error_text']}
    snapshot = result['snapshot']
    summary = format_summary(snapshot)
    if aggregate:
        extra = quotes[1:]
        summary = '\n\n'.join([summary] + [format_summary(row['snapshot']) if row['ok'] else row['error_text'] for row in extra])
    png = None
    try:
        from stock_chart import render_chart, render_candles, render_ticks
        if period is None:
            style, asset, detail = await asyncio.wait_for(fetch_chart(snapshot, daily=daily), 9)
            renderer = {'official': render_chart, 'candles': render_candles, 'line': render_ticks}[style]
            png = await asyncio.to_thread(renderer, snapshot, asset) if style == 'official' else await asyncio.to_thread(renderer, snapshot)
        else:
            style, detail = await asyncio.wait_for(fetch_period_chart(snapshot, period), PERIOD_TIMEOUT)
            if aggregate:
                detail = 'WTI ' + detail
            renderer = render_candles if style == 'candles' else render_ticks
            png = await asyncio.to_thread(renderer, snapshot, period=period)
        summary += '\n차트: ' + detail + '이다냐.'
    except Exception:
        prefix = PERIOD_NAMES[period] + ' 단위 ' if period in PERIOD_NAMES else ''
        summary += f'\n{prefix}차트 자료는 가져오지 못했다냐.'
    return {'ok': True, 'png': png, 'text': summary, 'context': summary,
            'reference': {'symbol': snapshot['code'], 'market': snapshot['market'],
                          'as_of': snapshot['as_of'], 'summary': summary[:1500]}}
