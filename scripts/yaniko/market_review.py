"""Market analysis priorities, source selection and bounded cross-asset evidence."""
import asyncio
from datetime import date, datetime, timedelta, timezone
import re
from zoneinfo import ZoneInfo

from market_brief import INSTRUMENTS, MARKETS
from naver_stock import finite_number

KST = ZoneInfo('Asia/Seoul')
DATES = re.compile(r'(?<!\d)(20\d{2})[-./년]\s*(\d{1,2})[-./월]\s*(\d{1,2})(?:일)?(?!\d)')
PAST = re.compile(r'어제(?!\s*(?:보다|대비))|그제|지난\s*(?:주|달|해|분기)|작년|재작년|\d{4}년\s*\d{1,2}월|\d{1,2}월\s*\d{1,2}일')
HOURS = re.compile(r'휴장|조기\s*폐장|거래\s*시간|개장\s*시간|서킷\s*브레이커|사이드카|거래\s*정지')
FUTURE = re.compile(r'내일|모레|다음\s*(?:주|달|거래일|장)|향후')
CHECKS = (
    ('cause', r'왜|이유|원인|급락|급등|폭락|폭등|악재|호재|때문|영향',
     '시세 움직임과 최초 발표·보도 시각을 대조한다. 확인된 촉매와 시장 참가자의 설명을 구분하고 반대로 움직인 지표나 시간도 한 번 점검한다.',
     ('급락', '급등', '반락', '반납', '실적', '정책')),
    ('intraday', r'장중|개장\s*초반|오프닝|밀렸|올랐.*내렸|내렸.*올랐|되돌|따라잡|급반등|반등|반납|낙폭.*(?:줄|축소|확대)|고점|저점',
     '같은 세션의 시작 관측→고점·저점→최신 관측 순서와 시각을 먼저 답한다. 관측 두 점이나 체결 하나로 중간 경로를 추정하지 않는다.',
     ('장중', '반등', '반락', '낙폭', '고점', '저점')),
    ('breadth', r'시장폭|시장\s*전반|종목\s*대부분|같이\s*올|같이\s*빠|대형주\s*쏠림|종목\s*분포|동일\s*가중|쏠림',
     '지수와 같은 범위·시각의 상승/하락 개수 또는 구성종목 중앙값으로 확산을 확인한다. 동일가중 지수는 보조 지표로 쓰고 실제 종목 개수와 구분한다.',
     ('상승 종목', '하락 종목', '시장폭', '대형주', '동일가중')),
    ('sectors', r'업종|섹터|테마|주도주|로테이션|반도체만|기술주만|주도\s*종목',
     '강한 업종과 약한 업종을 동일 분류·세션으로 비교한다. 지수 기여도는 구성·가중치 자료가 있을 때만 말하고 업종 수익률과 구분한다.',
     ('업종', '섹터', '반도체', '기술주', '금융주')),
    ('flows', r'수급|외국인|기관\s*(?:매수|매도)|개인\s*(?:매수|매도)|거래대금|거래량|유동성|순매[수도]',
     '시장·상품·누적/순매수 단위·집계 시각을 맞춘다. 거래대금 평소 비교는 동시각 표본이 있을 때만 하고, 투자자 집계만으로 매도 원인을 확정하지 않는다.',
     ('외국인', '기관', '수급', '거래대금', '순매수', '순매도')),
    ('cross_asset', r'금리|국채|채권|환율|원.?달러|달러.?원|엔.?원|엔화|원유|유가|WTI|VIX|변동성|공포지수|CPI|PCE|FOMC|고용\s*지표',
     '국채는 수익률과 bp, 환율은 방향·단위와 고시시각, 선물은 계약과 기준값을 밝힌다. 지수와 자산의 관측시각을 맞추고 같은 방향이라는 이유만으로 인과를 붙이지 않는다.',
     ('금리', '국채', '환율', '달러', '유가', '물가', '고용')),
    ('market_hours', HOURS.pattern,
     '휴장·조기 폐장·정지는 해당 거래소 공지에서 대상일·시각·시장·재개 상태를 확인한다. 현물과 선물의 거래일정은 따로 확인한다.',
     ('휴장', '조기 폐장', '거래정지', '사이드카')),
    ('outlook', r'전망|앞으로|내일|모레|다음\s*(?:주|거래일|장)|지켜볼|예정|이벤트|발표\s*일정',
     '확인한 직전 관측을 배경으로 제한하고 다음 거래일, 발표기관·발표시각·무엇을 확인할지부터 답한다. 전망은 관측 조건이 붙은 시나리오로 표현한다.',
     ('전망', '예정', '실적', '고용', '물가', '금리')),
)
REGIONAL_SOURCES = {
    'KR': ('data.krx.co.kr', 'dart.fss.or.kr', 'bok.or.kr'),
    'US': ('nyse.com', 'spglobal.com/spdji', 'sec.gov/edgar'),
    'JP': ('jpx.co.jp', 'indexes.nikkei.co.jp', 'boj.or.jp'),
    'HK': ('hkex.com.hk', 'hsi.com.hk'),
    'CN': ('sse.com.cn', 'csindex.com.cn', 'pbc.gov.cn'),
    'EU': ('stoxx.com', 'deutsche-boerse.com', 'euronext.com', 'londonstockexchange.com'),
    'EZ': ('stoxx.com', 'ecb.europa.eu'),
}
CROSS_ASSETS = (
    ('US10Y', r'미국(?:\s*국)?채(?!\s*\d)|미국\s*금리(?!\s*\d+\s*년)|(?:국채|금리).{0,5}10\s*년|\b(?:US10Y|Treasury)\b', 'US10YT=RR'),
    ('US2Y', r'(?:미국\s*)?(?:국채|채|금리)\s*2(?:\s*년)?(?!\d)|미국\s*2\s*년물|\bUS2Y\b', 'US2YT=RR'),
    ('US30Y', r'(?:미국\s*)?(?:국채|채|금리)\s*30(?:\s*년)?(?!\d)|미국\s*30\s*년물|\bUS30Y\b', 'US30YT=RR'),
    ('USDKRW', r'원\s*[/·-]?\s*달러|달러\s*[/·-]?\s*원|\bUSDKRW\b', 'FX_USDKRW'),
    ('JPYKRW', r'엔\s*[/·-]?\s*원|\bJPYKRW\b', 'FX_JPYKRW'),
    ('WTI', r'\bWTI\b|유가|원유', 'CLcv1'),
    ('VIX', r'\bVIX\b|공포지수|변동성\s*지수', 'VIX'),
)


def plan(query, resolved, now):
    """Interpret only the current request; the base resolver owns market selection."""
    checks = [check for check, pattern, _, _ in CHECKS if re.search(pattern, query, re.I)]
    if len(resolved['markets']) > 1 or re.search(r'비교|괴리|엇갈', query):
        checks.append('compare')
    dates = []
    for match in DATES.finditer(query):
        try:
            dates.append(date(*map(int, match.groups())))
        except ValueError:
            continue
    dated = bool(DATES.search(query) or PAST.search(query) or FUTURE.search(query))
    phase = ('dated' if dated and (DATES.search(query) or PAST.search(query))
             else 'ahead' if FUTURE.search(query) else 'current')
    if phase == 'current' and HOURS.search(query) and not re.search(r'시황|지수|시세|등락', query):
        phase = 'calendar'
    day = None
    if len(set(dates)) == 1 and not (PAST.search(DATES.sub('', query)) or FUTURE.search(query)):
        day = dates[0].isoformat()
    elif phase == 'dated' and not dates:
        rel = re.findall(r'어제(?!\s*(?:보다|대비))|그제', query)
        if len(set(rel)) == 1 and not re.search(r'오늘|내일|모레', query):
            day = (now.astimezone(KST).date() - timedelta(days=1 if rel[0] == '어제' else 2)).isoformat()
    cross = [key for key, pattern, _ in CROSS_ASSETS if re.search(pattern, query, re.I)]
    if (resolved['markets'] == ['KR'] and 'USDKRW' not in cross and '환율' in query
            and not re.search(r'엔|위안|유로|파운드|\b(?:JPY|CNY|EUR|GBP)\b', query, re.I)):
        cross.append('USDKRW')
    return {'scope': phase, 'date': day, 'checks': checks, 'cross': cross[:3]}


def focus_words(review):
    return tuple(dict.fromkeys(word for check, _, _, words in CHECKS if check in review['checks'] for word in words))


def instruction(review, sessions, *, numbers_only=False):
    if review['scope'] != 'current':
        result = ('요청 시장별 현지 거래일·휴장·지수 관측시각을 공식 거래소/지수 자료에서 확인한다. '
                  '같은 한국 날짜라도 시장별 거래 세션이 다를 수 있다. 확인 가능한 해당 날짜의 자료만 답한다. ')
        if review['date']:
            result += '요청의 달력 날짜는 ' + review['date'] + '이다. '
        if numbers_only:
            return result + '요청한 숫자와 기준만 확인한다. 지정 거래일이 휴장이면 해당 날짜의 종가가 없다고 답한다.'
    else:
        result = ('첫 문장에 요청 시장·거래 세션의 핵심 방향과 확인된 기준시각을 답한다. '
                  '검증된 시세와 사용자가 묻는 확인 항목부터 배치한다. ')
    if sessions:
        result += '현물 종가·시간외 개별 주식·선물은 대상과 비교 기준이 각각 다르므로 시각과 함께 분리한다. '
    if 'compare' in review['checks']:
        result += '시장별 현지 거래일과 정규/장외를 남기고, 시각이 다르면 각각의 관측으로 비교한다. '
    if review['checks']:
        result += ' '.join(text for check, _, text, _ in CHECKS if check in review['checks'])
    return result


def source_targets(resolved, review, quotes):
    targets = []
    for market in resolved['markets']:
        days = sorted({row['trade_date'] for row in quotes.values() if row['market'] == market})
        if review['date']:
            days = [review['date']]
        hosts = list(REGIONAL_SOURCES[market])
        if 'outlook' in review['checks'] and market == 'EU':
            hosts += ['ecb.europa.eu', 'bankofengland.co.uk']
        if market == 'US' and resolved['session_intents'].get('US'):
            hosts.append('cmegroup.com')
        if market == 'US' and set(review['checks']) & {'cross_asset', 'outlook'}:
            hosts += ['federalreserve.gov', 'bls.gov/schedule', 'bea.gov/news/schedule', 'cboe.com']
        focus = ' '.join(focus_words(review)[:5]) or MARKETS[market]['focus']
        targets.append({'market': market, 'trade_dates': days,
                        'query': ' '.join(filter(None, (MARKETS[market]['name'], ','.join(days), focus))),
                        'primary_sources': hosts})
    return targets


def observations(quotes):
    """Describe only the requested cash snapshots with a common trade date and state."""
    result = {}
    for market in dict.fromkeys(row['market'] for row in quotes.values()):
        rows = [row for row in quotes.values() if row['market'] == market and row['kind'] == 'index']
        if (len(rows) < 2 or rows[0]['market_status'] not in {'OPEN', 'CLOSE', 'BREAK'}
                or len({(row['trade_date'], row['market_status']) for row in rows}) != 1):
            continue
        if rows[0]['market_status'] != 'CLOSE':
            stamps = [datetime.fromisoformat(row['as_of']) for row in rows]
            if max(stamps) - min(stamps) > timedelta(minutes=20):
                continue
        high = max(rows, key=lambda row: row['change_percent'])
        low = min(rows, key=lambda row: row['change_percent'])
        changes = [row['change_percent'] for row in rows]
        direction = ('diverged' if max(changes) > .05 and min(changes) < -.05 else
                     'up' if min(changes) > .05 else 'down' if max(changes) < -.05 else
                     'flat' if max(map(abs, changes)) <= .05 else 'uneven')
        result[market] = {'trade_date': rows[0]['trade_date'], 'state': rows[0]['market_status'],
                          'direction_of_requested_indices': direction, 'stronger': high['name'],
                          'weaker': low['name'], 'spread_pp': round(high['change_percent'] - low['change_percent'], 2)}
    return result


async def cross_asset_evidence(keys, index_fetch, *, now=None):
    """Re-use the registered quote providers; retain each source's own clock."""
    from naver_market import fetch_snapshot
    now = now or datetime.now(timezone.utc)
    known = {key: code for key, _, code in CROSS_ASSETS}

    async def one(key):
        code = known[key]
        try:
            item = await asyncio.wait_for(index_fetch(code) if code == 'VIX' else fetch_snapshot(code), 4)
            snap = (item or {}).get('snapshot') or {}
            if snap.get('code') != code:
                return key, None
            stamp = datetime.fromisoformat(snap['as_of'])
            zone = ZoneInfo(snap['timezone'])
            if (stamp.tzinfo is None or stamp.utcoffset() != stamp.astimezone(zone).utcoffset()
                    or not now - timedelta(days=7) <= stamp <= now + timedelta(minutes=2)):
                return key, None
            value = finite_number(snap.get('current_price'), positive=True)
            previous = finite_number(snap.get('previous_close'), positive=True)
            if value is None or previous is None:
                return key, None
            result = {'name': snap['name'], 'as_of': stamp.isoformat(), 'value': value,
                      'unit': '지수' if code == 'VIX' else snap['currency'],
                      'previous': previous, 'source': snap['source_url'],
                      'state': snap['market_status'], 'delay_minutes': snap.get('delay_minutes')}
            if code in ('US2YT=RR', 'US10YT=RR', 'US30YT=RR'):
                result['change_bp'] = round((value - previous) * 100, 4)
            else:
                result['change_percent'] = round((value / previous - 1) * 100, 4)
            if snap.get('month'):
                result['contract_month'] = snap['month']
                result['basis'] = '공급자 전일 기준값'
            return key, result
        except (TimeoutError, ValueError, KeyError, TypeError, OSError):
            return key, None

    return dict(await asyncio.gather(*(one(key) for key in keys)))
