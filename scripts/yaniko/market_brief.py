"""Fixed public index identities, session-aware quotes and a model-free first reply.

No autocomplete, caller URL, credentials, cookies or runtime state. Quote
failure preserves the requested market; it never selects a different market.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import json
import re
from urllib.parse import quote
from zoneinfo import ZoneInfo

from naver_stock import (BASIC_URL, CANDLE_URL, get_json, get_list,
                         parse_basic_quote, parse_daily_candles, finite_number)

MARKETS = {
    'KR': {'name': '한국 증시', 'codes': ('KOSPI', 'KOSDAQ'),
           'aliases': ('한국 증시', '한국증시', '국내 증시', '국내증시', '국장', '한국장', '한국'),
           'topics': ('코스피', '코스닥'), 'focus': '시장폭·외국인/기관 수급·업종·원/달러'},
    'US': {'name': '미국 증시', 'codes': ('SPX', 'IXIC', 'DJI'),
           'aliases': ('미국 증시', '미국증시', '미국장', '미장', '미국', '뉴욕증시', '뉴욕 증시', '미 증시'),
           'topics': ('뉴욕증시', '미국 증시', 'S&P', '나스닥'), 'focus': '대형 기술주 집중/상승 확산·업종/중소형주·미국 금리·실적/경제지표'},
    'JP': {'name': '일본 증시', 'codes': ('N225', 'TOPX'),
           'aliases': ('일본 증시', '일본증시', '일본장', '일장', '일본', '도쿄증시'),
           'topics': ('일본증시', '일본 증시', '닛케이', '니케이', '토픽스'), 'focus': '닛케이/TOPIX 차이·수출주/은행주·USD/JPY·BOJ/실적'},
    'HK': {'name': '홍콩 증시', 'codes': ('HSI', 'HSTECH'),
           'aliases': ('홍콩 증시', '홍콩증시', '홍콩장', '홍콩', '항셍'),
           'topics': ('홍콩증시', '홍콩 증시', '항셍'), 'focus': '기술주/금융주·중국 정책/실적·본토와의 차이'},
    'CN': {'name': '중국 본토 증시', 'codes': ('CSI300', 'SSEC'),
           'aliases': ('중국 본토', '중국 증시', '중국증시', '중국장', '중장', '중국', '본토 증시'),
           'topics': ('중국증시', '중국 증시', '상하이', '상해종합', 'CSI300'), 'focus': '대형주/성장주·업종/거래대금·정책/위안화·확인 가능한 자금 흐름'},
    'EU': {'name': '유럽 증시', 'codes': ('STOXX600', 'GDAXI', 'FCHI', 'FTSE'),
           'aliases': ('유럽 증시', '유럽증시', '유럽장', '유장', '유럽'),
           'topics': ('유럽증시', '유럽 증시', '스톡스', 'STOXX', 'DAX', 'CAC', 'FTSE'), 'focus': '국가별/업종별 차이·ECB/BOE·금리/환율/에너지'},
    'EZ': {'name': '유로존 증시', 'codes': ('SX5E',),
           'aliases': ('유로존', '유로 존', '유로지역'),
           'topics': ('유로존', '유럽증시', '유로스톡스'), 'focus': '유로존 업종·ECB·유로화·확인된 기업 재료'},
}

ROWS = (
    ('KOSPI', '코스피', 'KR', 'KOSPI', 'Asia/Seoul', 'naver', 'index', ('코스피', 'kospi')),
    ('KOSDAQ', '코스닥', 'KR', 'KOSDAQ', 'Asia/Seoul', 'naver', 'index', ('코스닥', 'kosdaq')),
    ('KPI100', '코스피100', 'KR', 'KPI100', 'Asia/Seoul', 'naver', 'index', ('코스피100',)),
    ('KPI200', '코스피200', 'KR', 'KPI200', 'Asia/Seoul', 'naver', 'index', ('코스피200',)),
    ('SPX', 'S&P 500', 'US', '.INX', 'America/New_York', 'naver', 'index', ('s&p 500', 's&p500', 's&p', 'sp500', 'spx', 'inx', '슨피', 'snp')),
    ('IXIC', '나스닥종합', 'US', '.IXIC', 'America/New_York', 'naver', 'index', ('나스닥종합', '나스닥 종합', '나스닥', 'ixic', 'nasdaq')),
    ('NDX', '나스닥100', 'US', '.NDX', 'America/New_York', 'naver', 'index', ('나스닥100', '나스닥 100', 'ndx', 'nasdaq100')),
    ('DJI', '다우', 'US', '.DJI', 'America/New_York', 'naver', 'index', ('다우존스', '다우', 'dji', 'dow')),
    ('SOX', '필라델피아 반도체', 'US', '.SOX', 'America/New_York', 'naver', 'index', ('필라델피아 반도체', '필라델피아반도체', '필라반도체', 'sox')),
    ('VIX', 'VIX', 'US', '.VIX', 'America/New_York', 'naver', 'index', ('vix', '변동성지수', '공포지수')),
    ('N225', '닛케이225', 'JP', '.N225', 'Asia/Tokyo', 'naver', 'index', ('닛케이225', '닛케이', '니케이225', '니케이', 'nikkei', 'n225')),
    ('TOPX', 'TOPIX', 'JP', '.TOPX', 'Asia/Tokyo', 'naver', 'index', ('topix', '토픽스', 'topx')),
    ('HSI', '항셍', 'HK', '.HSI', 'Asia/Hong_Kong', 'naver', 'index', ('항셍지수', '항셍', 'hsi', 'hang seng')),
    ('HSTECH', '항셍테크', 'HK', 'HSTECH.HK', 'Asia/Hong_Kong', 'yahoo', 'index', ('항셍테크', '항셍 테크', '항셍기술', '항셍 기술', 'hstech')),
    ('CSI300', 'CSI300', 'CN', '.CSI300', 'Asia/Shanghai', 'naver', 'index', ('csi300', 'csi 300', '沪深300')),
    ('SSEC', '상하이종합', 'CN', '.SSEC', 'Asia/Shanghai', 'naver', 'index', ('상하이종합', '상하이 종합', '상해종합', '상해 종합', 'ssec')),
    ('STOXX600', 'STOXX Europe 600', 'EU', '^STOXX', 'Europe/Zurich', 'yahoo', 'index', ('stoxx europe 600', 'stoxx600', 'stoxx 600', '스톡스600', '스톡스 600')),
    ('GDAXI', 'DAX', 'EU', '.GDAXI', 'Europe/Berlin', 'naver', 'index', ('dax', '닥스', '독일 증시', '독일증시')),
    ('FCHI', 'CAC40', 'EU', '.FCHI', 'Europe/Paris', 'naver', 'index', ('cac40', 'cac 40', '프랑스 증시', '프랑스증시')),
    ('FTSE', 'FTSE100', 'EU', '.FTSE', 'Europe/London', 'naver', 'index', ('ftse100', 'ftse 100', '영국 증시', '영국증시')),
    ('SX5E', 'EURO STOXX 50', 'EZ', '^STOXX50E', 'Europe/Zurich', 'yahoo', 'index', ('euro stoxx 50', 'eurostoxx50', '유로스톡스50', '유로스톡스 50')),
    ('EScv1', 'S&P 500 선물', 'US', 'EScv1', 'America/Chicago', 'naver', 'futures', ('s&p500선물', 's&p 500 선물', 's&p500 선물', 'es 선물', 'escv1')),
    ('NQcv1', '나스닥100 선물', 'US', 'NQcv1', 'America/Chicago', 'naver', 'futures', ('나스닥선물', '나스닥 선물', '나스닥100 선물', '나스닥100선물', 'nq 선물', 'nqcv1')),
    ('YMcv1', '다우 선물', 'US', 'YMcv1', 'America/Chicago', 'naver', 'futures', ('다우선물', '다우 선물', 'ym 선물', 'ymcv1')),
)
INSTRUMENTS = {code: dict(name=name, market=market, symbol=symbol, timezone=zone,
                         provider=provider, kind=kind, aliases=aliases)
               for code, name, market, symbol, zone, provider, kind, aliases in ROWS}
SITUATION = re.compile(r'시황|증시|지수|시세|수치|등락률|낙폭|종가|주식\s*시장|마감|장전|장후|프리\s*마켓|애프터\s*마켓|시간외|개장|장중|현황|전망|리포트|요약|브리핑|정리|폭락|폭등|급등|급락|상승|하락|오른|내린|얼마|지금|오늘|어제|그제|내일|지난|현재|선물|숫자|수급|시장폭|업종|섹터|장세|휴장|조기\s*폐장|거래\s*시간|서킷\s*브레이커|사이드카|거래\s*정지|어때|어떻|왜|원인|이유')
BARE = re.compile(r'시황|증시|주식\s*시장|장세|장\s*마감|장전\s*브리핑')
NON_EQUITY = re.compile(r'코인|비트코인|이더리움|가상화폐|암호화폐|\bbtc\b|\beth\b|국채|채권|환율|원유|유가|금값|소비자\s*물가|생산자\s*물가|\bcpi\b|\bppi\b')
UNSUPPORTED = re.compile(r'대만|인도|베트남|해외|글로벌|세계|호주|캐나다')
QUOTE_ONLY = re.compile(r'(?:지수|숫자|시세|수치|가격|등락률|종가)\s*만|분석\s*(?:없이|말고)|설명\s*없이')
RANKING = re.compile(r'(?:낙폭|하락|떨어|빠진|내린).{0,30}(?:제일|가장|최대|1위|순위)|(?:제일|가장|최대|1위|순위).{0,30}(?:낙폭|하락|떨어|빠진|내린)', re.I)
NAMED_ONLY = re.compile(r'(?:말한|얘기한|이야기한|언급한|나온|위의|저\s*종목).{0,15}(?:중|끼리|만)')


def matches(query):
    """Longest aliases consume spans, including 시장 names inside 중국장/미국장."""
    entries = [(alias, 'market', market) for market, row in MARKETS.items() for alias in row['aliases']]
    entries += [(alias, 'index', code) for code, row in INSTRUMENTS.items() for alias in row['aliases']]
    found, occupied = [], []
    for alias, kind, value in sorted(entries, key=lambda row: (-len(row[0]), row[1] != 'market')):
        pattern = re.escape(alias).replace(r'\ ', r'\s*')
        if alias in ('한국', '미국', '일본', '중국', '홍콩', '유럽'):
            pattern += r'(?!어)'
        if alias.isascii():
            pattern = r'(?<![a-z0-9])' + pattern + r'(?![a-z0-9])'
        for hit in re.finditer(pattern, query.casefold()):
            if any(hit.start() < end and start < hit.end() for start, end in occupied):
                continue
            occupied.append(hit.span())
            found.append((hit.start(), kind, value, alias))
    return sorted(found)


FUTURES_INTENT = re.compile(
    r'(?:지수|미국|미장|나스닥|다우|에스앤피|s&p\s*500?|코스피|국장|야간|주가지수|es|nq|ym)\s*선물'
    r'|선물\s*(?:시장|지수|시세|급등|급락|상승|하락|흐름|가격|매도|매수|계약|거래)', re.I)


def equity_matches(query):
    found = matches(query)
    stock_intent = (re.search(r'시황|증시|지수|시세|등락률|종가|주식|주가|장전|장후|프리\s*마켓|애프터\s*마켓|시간외|마감|개장|장중|수급|시장폭|주도\s*업종|증권\s*휴장|조기\s*폐장|서킷\s*브레이커|사이드카', query, re.I)
                    or FUTURES_INTENT.search(query))
    found = [row for row in found if row[3] not in ('한국', '미국', '일본', '중국', '홍콩', '유럽') or stock_intent]
    return found


def resolve(query, recent=()):
    if not isinstance(query, str) or not SITUATION.search(query.casefold()):
        return None
    found = equity_matches(query)
    if NON_EQUITY.search(query.casefold()) and not any(
            word in query for word in ('증시', '주식', '미장', '국장', '일장', '중장')) and not any(row[1] == 'index' for row in found):
        return None
    ranking = bool(RANKING.search(query) and not NAMED_ONLY.search(query))
    inherited = None
    inferred = False
    if not found:
        if not (BARE.search(query) or ranking) or NON_EQUITY.search(query.casefold()) or UNSUPPORTED.search(query):
            return None
        for previous in (recent[:1] if ranking else recent):
            if NON_EQUITY.search(previous.casefold()):
                return None
            found = equity_matches(previous)
            if found:
                inherited = previous
                break
        if not found:
            if ranking:
                return None
            found = [(0, 'market', 'KR', '국장')]
            inferred = True
    markets, codes = [], []
    for _, kind, value, _ in found:
        market = value if kind == 'market' else INSTRUMENTS[value]['market']
        if market not in markets:
            markets.append(market)
        selected = MARKETS[market]['codes'] if kind == 'market' else (value,)
        for code in selected:
            if code not in codes:
                codes.append(code)
    sessions = {}
    for phase in re.finditer(r'프리\s*마켓|애프터\s*마켓|장전|장후|시간외', query, re.I):
        choices = [(abs(phase.start() - pos), value if kind == 'market' else INSTRUMENTS[value]['market'])
                   for pos, kind, value, _ in found]
        if choices:
            market = min(choices)[1]
            sessions[market] = 'PRE' if re.search(r'프리|장전', phase.group(), re.I) else 'AFTER'
    if ranking and inherited and len(markets) == 1 and not sessions:
        if re.search(r'프리\s*마켓|장전', inherited, re.I):
            sessions[markets[0]] = 'PRE'
        elif re.search(r'애프터\s*마켓|장후', inherited, re.I):
            sessions[markets[0]] = 'AFTER'
    return {'markets': markets, 'codes': codes, 'default_market': inferred, 'session_intents': sessions,
            'decline_ranking': ranking,
            'quote_only': bool(QUOTE_ONLY.search(query)),
            'closing_requested': bool(re.search(r'마감|종가', query)),
            'futures_requested': bool(re.search(r'장전|장후|프리\s*마켓', query, re.I) or FUTURES_INTENT.search(query))}


def source_url(code):
    row = INSTRUMENTS[code]
    symbol = quote(row['symbol'], safe='')
    if row['provider'] == 'yahoo':
        return 'https://finance.yahoo.com/quote/' + symbol + '/'
    scope = 'domestic' if row['market'] == 'KR' else 'worldstock'
    return f'https://m.stock.naver.com/{scope}/{row["kind"]}/{symbol}/total'


def stamp(value, zone, now):
    when = datetime.fromisoformat(value)
    if when.tzinfo is None or when.utcoffset() != when.astimezone(ZoneInfo(zone)).utcoffset():
        raise ValueError('quote_timezone')
    if when > now + timedelta(seconds=60) or now - when > timedelta(days=45):
        raise ValueError('quote_date')
    return when


def make_snapshot(code, value, previous, when, status, delay, **extra):
    row = INSTRUMENTS[code]
    if finite_number(value, positive=True) is None or finite_number(previous, positive=True) is None:
        raise ValueError('quote_value')
    if delay is not None and (type(delay) is not int or not 0 <= delay <= 1440):
        raise ValueError('quote_delay')
    return {'name': row['name'], 'code': code, 'kind': row['kind'], 'market': row['market'],
            'timezone': row['timezone'], 'source_url': source_url(code), 'provider': row['provider'],
            'market_status': status, 'delay_minutes': delay, 'decimal_unit': 2,
            'as_of': when.isoformat(), 'trade_date': when.astimezone(ZoneInfo(row['timezone'])).date().isoformat(),
            'points': [{'time': when.isoformat(), 'price': value}], 'current_price': value,
            'previous_close': previous, 'change_percent': (value / previous - 1) * 100,
            'change_basis': '공급자 전일 기준값 대비' if row['kind'] == 'futures' else '전일 종가 대비', **extra}


async def naver_quote(session, code, now):
    row = INSTRUMENTS[code]
    scope = 'domestic' if row['market'] == 'KR' else 'foreign'
    payload = await get_json(session, BASIC_URL.format(scope=scope), {'code': row['symbol'], 'endType': row['kind']})
    basic = parse_basic_quote(payload, row['symbol'])
    result = payload['result']
    exchange = result.get('stockExchangeType') or {}
    expected_zone = {'EST5EDT': 'America/New_York', 'CST6CDT': 'America/Chicago', 'CET': 'Europe/Berlin'}.get(exchange.get('zoneId'), exchange.get('zoneId'))
    if result.get('stockEndType') != row['kind'] or expected_zone != row['timezone']:
        raise ValueError('quote_identity')
    when = stamp(basic['as_of'], row['timezone'], now)
    status = result.get('marketStatus')
    status = {'PREOPEN': 'PRE', 'PRE_MARKET': 'PRE', 'CLOSED': 'CLOSE',
              'AFTER': 'CLOSE', 'AFTER_MARKET': 'CLOSE', 'POST': 'CLOSE'}.get(status, status)
    if status not in ('OPEN', 'CLOSE', 'PRE', 'BREAK'):
        status = 'UNKNOWN'
    snap = make_snapshot(code, basic['current'], basic['previous'], when, status, result.get('delayTime'))
    reported = finite_number(str(result.get('fluctuationsRatio', '')).replace(',', ''), signed=True)
    if reported is None or abs(reported - snap['change_percent']) > .03:
        raise ValueError('quote_change')
    if row['kind'] == 'futures':
        month = result.get('month')
        if not isinstance(month, str) or re.fullmatch(r'\d{2}\.\d{2}\.', month) is None:
            raise ValueError('futures_month')
        snap['contract_month'] = '20' + month[:2] + '-' + month[3:5]
    if status == 'PRE' and row['kind'] == 'index':
        # Naver PREOPEN can reset the change to zero and timestamp yesterday's close as today.
        end = now.astimezone(ZoneInfo(row['timezone'])).date()
        candles = parse_daily_candles(await get_list(session,
            CANDLE_URL.format(scope=scope, segment='index', code=row['symbol']),
            {'startDateTime': (end-timedelta(days=21)).strftime('%Y%m%d'), 'endDateTime': end.strftime('%Y%m%d')}))
        candles = [c for c in candles if c['date'] < end.strftime('%Y%m%d')]
        if len(candles) < 2 or abs(candles[-1]['close'] - basic['current']) > .02:
            raise ValueError('previous_session')
        close_at = datetime.strptime(candles[-1]['date'], '%Y%m%d').replace(tzinfo=ZoneInfo(row['timezone']))
        snap = make_snapshot(code, candles[-1]['close'], candles[-2]['close'], close_at, 'CLOSE', result.get('delayTime'),
                             phase='PRE', date_only=True, observed_at=when.isoformat())
    return snap


async def yahoo_quote(session, code, now):
    row = INSTRUMENTS[code]
    url = 'https://query1.finance.yahoo.com/v8/finance/chart/' + quote(row['symbol'], safe='')
    async with session.get(url, params={'interval': '1m', 'range': '1d'}, allow_redirects=False) as response:
        if response.status != 200:
            raise ValueError('quote_http')
        raw = bytearray()
        async for chunk in response.content.iter_chunked(16384):
            raw.extend(chunk)
            if len(raw) > 2 * 1024 * 1024:
                raise ValueError('quote_size')
    payload = json.loads(raw)
    chart = payload.get('chart') or {}
    results = chart.get('result')
    if chart.get('error') or not isinstance(results, list) or len(results) != 1:
        raise ValueError('quote_shape')
    meta = results[0].get('meta') or {}
    if (meta.get('symbol') != row['symbol'] or meta.get('instrumentType') != 'INDEX'
            or meta.get('exchangeTimezoneName') != row['timezone']):
        raise ValueError('quote_identity')
    epoch = finite_number(meta.get('regularMarketTime'), positive=True)
    if epoch is None:
        raise ValueError('quote_date')
    when = stamp(datetime.fromtimestamp(epoch, ZoneInfo(row['timezone'])).isoformat(), row['timezone'], now)
    period = (meta.get('currentTradingPeriod') or {}).get('regular') or {}
    start, end = (finite_number(period.get(key), positive=True) for key in ('start', 'end'))
    if start is None or end is None or not start < end:
        raise ValueError('quote_session')
    status = 'OPEN' if start <= now.timestamp() < end and start <= epoch <= end else 'CLOSE'
    return make_snapshot(code, finite_number(meta.get('regularMarketPrice'), positive=True),
                         finite_number(meta.get('previousClose'), positive=True), when, status, None)


async def fetch_index_snapshot(code):
    if code not in INSTRUMENTS:
        return None
    import aiohttp
    try:
        async with asyncio.timeout(3):
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2.8), trust_env=False,
                    cookie_jar=aiohttp.DummyCookieJar(), headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json',
                    'Referer': 'https://m.stock.naver.com/'}) as session:
                now = datetime.now(timezone.utc)
                func = naver_quote if INSTRUMENTS[code]['provider'] == 'naver' else yahoo_quote
                snapshot = await func(session, code, now)
                return {'text': '', 'snapshot': snapshot}
    except Exception:
        return None


def block(item):
    snapshot = item['snapshot']
    code = snapshot['code']
    row = INSTRUMENTS[code]
    value = finite_number(snapshot['points'][-1].get('price'), positive=True)
    previous = finite_number(snapshot.get('previous_close'), positive=True)
    if value is None or previous is None:
        raise ValueError('quote_value')
    return {'name': row['name'], 'market': row['market'], 'kind': row['kind'],
            'value': value, 'change_percent': (value / previous - 1) * 100,
            'as_of': snapshot['as_of'], 'timezone': row['timezone'], 'source': source_url(code),
            'market_status': snapshot['market_status'], 'delay_minutes': snapshot.get('delay_minutes'),
            'trade_date': snapshot.get('trade_date') or datetime.fromisoformat(snapshot['as_of']).astimezone(ZoneInfo(row['timezone'])).date().isoformat(),
            **{key: snapshot[key] for key in ('phase', 'date_only', 'contract_month', 'change_basis') if key in snapshot}}


def quote_label(code, data, now):
    when = datetime.fromisoformat(data['as_of']).astimezone(ZoneInfo(INSTRUMENTS[code]['timezone']))
    local = now.astimezone(when.tzinfo)
    age = (now - when).total_seconds()
    delay = data.get('delay_minutes')
    current_day = when.date() == local.date()
    status = data['market_status']
    lunch = {'JP': (690, 750), 'HK': (720, 780), 'CN': (690, 780)}.get(INSTRUMENTS[code]['market'])
    if status == 'OPEN' and current_day and lunch and lunch[0] <= local.hour * 60 + local.minute < lunch[1]:
        state = '점심 휴장·최근 관측'
    elif status == 'BREAK' and current_day:
        state = '휴장·최근 관측'
    elif status == 'CLOSE':
        state = '정규장 마감' if data.get('kind') != 'futures' else '선물 최근 마감'
    elif status == 'OPEN' and current_day and -60 <= age <= (delay or 0) * 60 + 300:
        state = '장중' if data.get('kind') != 'futures' else '선물 거래중'
    else:
        state = '최근 관측·현재 거래 미확인'
    timing = ''
    if state != '장중' or delay != 0:
        timing = '현지 ' + when.strftime('%m/%d' if data.get('date_only') else '%m/%d %H:%M') + ' · '
    delayed = f' · {delay}분 지연' if delay else ' · 지연 여부 미확인' if delay is None else ''
    return timing + state + delayed


def format_reference(reference, now=None):
    now = now or datetime.now(timezone.utc)
    quotes = reference.get('quotes') or {}
    lines = []
    requested_sessions = reference.get('session_intents') or {}
    stocks = reference.get('session_stocks') or []
    if requested_sessions:
        for market, phase in requested_sessions.items():
            name = MARKETS[market]['name'] + (' 프리마켓' if phase == 'PRE' else ' 애프터마켓')
            selected_stocks = [row for row in stocks if row['market'] == market]
            lines.append('**' + name + ' · 개별 종목 참고**')
            if not selected_stocks:
                lines.append('해당 시간외 종목 시세 조회 실패 또는 미확인')
            for row in selected_stocks:
                lines.append(f'[{row["name"]}]({row["source"]}) {row["value"]:,.2f} · {row["change_percent"]:+.2f}% · {row["basis"]} · {row["as_of"]} · {row["venue"]} · {row["delay"]}')
            lines.append('')
        if reference.get('futures'):
            lines.append('**미국 지수 선물 · 전일 기준값 대비**')
            for code, data in reference['futures'].items():
                month = ' (' + data['contract_month'] + ')' if data.get('contract_month') else ''
                lines.append(f'[{data["name"]}]({data["source"]}){month} {data["change_percent"]:+.2f}% · {quote_label(code, data, now)}')
            lines.append('')
    for market in reference.get('markets', []):
        if market in requested_sessions:
            continue
        selected = [(code, data) for code, data in quotes.items() if INSTRUMENTS[code]['market'] == market]
        if not selected:
            continue
        changes = [data['change_percent'] for _, data in selected if data.get('kind') != 'futures']
        direction = ('주요 지수 동반 상승' if changes and all(p > .05 for p in changes) else
                     '주요 지수 동반 하락' if changes and all(p < -.05 for p in changes) else
                     '주요 지수 보합권' if changes and all(abs(p) <= .05 for p in changes) else '주요 지수 혼조')
        if len(changes) == 1:
            direction = '지수 상승' if changes[0] > .05 else '지수 하락' if changes[0] < -.05 else '지수 보합권'
        elif not changes:
            direction = '선물 시세'
        if any(INSTRUMENTS[code]['market'] == market for code in reference.get('missing_quotes', [])):
            direction = direction.replace('주요 지수', '조회된 지수')
        phase = (' · 정규장 배경' if market in requested_sessions else
                 ' · 장전·직전 현물' if any(data.get('phase') == 'PRE' for _, data in selected) else '')
        default = ' · 기본 시장' if reference.get('default_market') else ''
        lines.append(f'**{MARKETS[market]["name"]}{phase}{default} · {direction}**')
        for code, data in selected:
            month = ' (' + data['contract_month'] + ')' if data.get('contract_month') else ''
            basis = ' · 전일 기준값 대비' if data.get('kind') == 'futures' else ''
            lines.append(f'[{data["name"]}]({data["source"]}){month} **{data["value"]:,.2f} · {data["change_percent"]:+.2f}%** · {quote_label(code, data, now)}{basis}')
        lines.append('')
    futures = reference.get('futures') or {}
    if futures and not requested_sessions:
        lines.append('**장전·장후 선물 참고 · 공급자 전일 기준값 대비**')
        for code, data in futures.items():
            month = ' (' + data['contract_month'] + ')' if data.get('contract_month') else ''
            lines.append(f'[{data["name"]}]({data["source"]}){month} **{data["value"]:,.2f} · {data["change_percent"]:+.2f}%** · {quote_label(code, data, now)}')
    if lines:
        missing = reference.get('missing_quotes') or []
        if missing:
            lines.append('조회 누락: ' + ', '.join(INSTRUMENTS[code]['name'] for code in missing))
    return '\n'.join(lines).strip()


ANALYSIS_INSTRUCTION = (
    'quotes의 키는 조회한 지수 코드다. market_review와 research_targets에서 요청별 확인 순서와 우선 출처를 읽는다. '
    'context_omissions는 입력 한도로 생략된 자료이며 truncated 본문은 발췌다. '
    'preliminary_sent가 true이면 앞선 숫자를 반복하지 않고 추가 해석을 완성한다. '
    'quote_only가 true이면 지수·장 상태·시세 근거만 답하며 원인 조사는 하지 않는다.'
)
