"""Measured market breadth, constituent returns, flows and intraday evolution.

Public Naver endpoints only. Partial pagination never becomes a market median;
sector rankings cover all domestic markets, not a claimed index attribution.
"""
import asyncio
from datetime import datetime, timezone
import re
import statistics
import time
from zoneinfo import ZoneInfo

from naver_market import get_json, numeric, fetch_snapshot, format_summary

BASE = 'https://stock.naver.com/api/securityFe/api/index'
CODES = {'KOSPI', 'KOSDAQ', 'KPI100', 'KPI200'}
KST = ZoneInfo('Asia/Seoul')
_medians = {}


def intraday(snapshot):
    """Describe the observed same-day minute series, without forecasting it."""
    points = snapshot.get('points') or []
    regular = []
    for row in points:
        try:
            when = datetime.fromisoformat(row['time']).astimezone(KST)
            minutes = when.hour * 60 + when.minute
            if 9 * 60 <= minutes <= 15 * 60 + 30:
                regular.append((when, numeric(row['price'], positive=True)))
        except (ValueError, KeyError, TypeError):
            continue
    if len(regular) < 2 or len({when.date() for when, _ in regular}) != 1:
        return None
    values = [price for _, price in regular]
    low_at, high_at = values.index(min(values)), values.index(max(values))
    first, latest, low, high = values[0], values[-1], min(values), max(values)
    previous = snapshot.get('previous_close')
    def move(base):
        return (latest / base - 1) * 100 if base and base > 0 else None
    threshold = regular[-1][0].timestamp() - 30 * 60
    recent = next((price for when, price in regular if when.timestamp() >= threshold), first)
    return {'day': regular[-1][0].date().isoformat(), 'as_of': regular[-1][0].isoformat(),
            'first_observation': first, 'first_time': regular[0][0].strftime('%H:%M'),
            'latest': latest, 'low': low, 'low_time': regular[low_at][0].strftime('%H:%M'),
            'high': high, 'high_time': regular[high_at][0].strftime('%H:%M'),
            'from_first_percent': move(first), 'from_low_percent': move(low),
            'from_high_percent': move(high), 'recent_30m_percent': move(recent),
            'recent_window_minutes': round((regular[-1][0].timestamp() - max(threshold, regular[0][0].timestamp())) / 60),
            'range_position_percent': (latest-low)/(high-low)*100 if high > low else None,
            'previous_close': previous,
            'crossed_previous_close': bool(previous and low < previous < high),
            'observation_count': len(regular), 'source': snapshot.get('source_url')}


def integration(payload, code, day, *, regular_close=False):
    if not isinstance(payload, dict) or payload.get('itemCode') != code:
        raise ValueError('index_identity')
    counts = payload.get('upDownStockInfo') or {}
    breadth = {}
    for key, dest in (('riseCount','advancing'),('fallCount','declining'),('steadyCount','unchanged'),
                      ('upperCount','limit_up'),('lowerCount','limit_down')):
        value = numeric(counts.get(key))
        if value < 0 or value > 5000 or not value.is_integer():
            raise ValueError('breadth_shape')
        breadth[dest] = int(value)
    total = sum(breadth[key] for key in ('advancing','declining','unchanged'))
    if not total or breadth['limit_up'] > breadth['advancing'] or breadth['limit_down'] > breadth['declining']:
        raise ValueError('breadth_shape')
    breadth.update(total=total, advancing_percent=breadth['advancing']/total*100)
    flows = payload.get('dealTrendInfo') or {}
    flow_day = flows.get('bizdate')
    flow = None
    if flow_day == day.replace('-', ''):
        try:
            flow = {'day': day, 'unit': '억원',
                    **{dest: numeric(flows.get(key)) for key, dest in
                       (('personalValue','individual'),('foreignValue','foreign'),('institutionalValue','institution'))}}
        except ValueError:
            pass
    totals = {row.get('code'): row.get('value') for row in payload.get('totalInfos', []) if isinstance(row,dict)}
    leaders = []
    for row in payload.get('enrollStocks', [])[:5]:
        try:
            when = datetime.fromisoformat(row['localTradedAt'])
            if when.tzinfo is None:
                continue
            when = when.astimezone(KST)
            if when.date().isoformat() != day or (regular_close and (when.hour, when.minute) > (15, 30)):
                continue
            leaders.append({'code': row['itemCode'], 'name': row['stockName'],
                            'change_percent': numeric(row['fluctuationsRatio']),
                            'as_of': row['localTradedAt']})
        except (ValueError, KeyError, TypeError):
            continue
    return {'breadth': breadth, 'flows': flow, 'turnover': totals.get('accumulatedTradingValue'),
            'volume': totals.get('accumulatedTradingVolume'), 'open': totals.get('openPrice'),
            'high': totals.get('highPrice'), 'low': totals.get('lowPrice'),
            'largest_constituents': leaders}


async def median_returns(session, code, total, day, gate, *, regular_close=False):
    cached = _medians.get(code)
    if cached and cached[1]['day'] == day and cached[1].get('regular_close') == regular_close and time.monotonic()-cached[0] < 60:
        return cached[1]
    if not 1 <= total <= 2500:
        raise ValueError('universe_size')
    # Naver breadth counts omit some suspended issues.
    async def page(number):
        async with gate:
            rows = await get_json(session, BASE+'/'+code+'/enrollStocks',
                                  {'page':number,'pageSize':50,'type':'list'})
        if not isinstance(rows,list) or len(rows)>50:
            raise ValueError('universe_shape')
        return rows
    parts=[]
    complete=False
    for first in range(1,61,4):
        batch=await asyncio.gather(*(page(number) for number in range(first,first+4)))
        for part in batch:
            parts.append(part)
            if len(part)<50:
                complete=True
                break
        if complete:
            break
    if not complete:
        raise ValueError('universe_incomplete')
    rows = [row for part in parts for row in part]
    ids, returns, dates, duplicates = set(), [], set(), 0
    for row in rows:
        code_id = row.get('itemCode') if isinstance(row,dict) else None
        if not isinstance(code_id,str):
            raise ValueError('universe_shape')
        if code_id in ids:
            duplicates+=1
            continue
        ids.add(code_id)
        try:
            when = datetime.fromisoformat(row['localTradedAt'])
            value = numeric(row.get('fluctuationsRatio'))
            if when.tzinfo is None or when.astimezone(KST).date().isoformat() != day:
                continue
            local = when.astimezone(KST)
            if regular_close and (local.hour, local.minute) > (15, 30):
                raise ValueError('mixed_sessions')
        except (ValueError,TypeError,KeyError):
            if regular_close:
                raise
            continue
        dates.add(when.astimezone(KST).date().isoformat())
        returns.append(value)
    if not returns or dates != {day}:
        raise ValueError('universe_date')
    data = {'day':day,'median_percent':statistics.median(returns),'observed_count':len(returns),
            'constituent_count':len(ids),'excluded_old_quotes':len(ids)-len(returns),
            'duplicate_rows_during_live_ranking':duplicates,
            'complete_pagination':True,'regular_close':regular_close,'universe':'네이버 지수 구성종목(우선주 포함)',
            'source':'https://stock.naver.com/domestic/index/'+code}
    _medians[code] = (time.monotonic(), data)
    return data


async def sectors(session):
    url='https://m.stock.naver.com/front-api/stock/sectors/all'
    params={'sectorType':'upjong','sectorSortType':'CHANGE_RATE','nationType':'domestic',
            'businessDayCategory':'daily','pageSize':50}
    rows, cursors = [], set()
    for _ in range(3):
        payload=await get_json(session,url,params)
        result=payload.get('result') if isinstance(payload,dict) and payload.get('isSuccess') is True else None
        if not isinstance(result,dict) or not isinstance(result.get('sectors'),list):
            raise ValueError('sector_shape')
        rows.extend(result['sectors'])
        if not result.get('hasNext'):
            break
        cursor=result.get('cursor')
        if not isinstance(cursor,str) or not 1<=len(cursor)<=500 or cursor in cursors:
            raise ValueError('sector_cursor')
        cursors.add(cursor); params={**params,'cursor':cursor}
    else:
        raise ValueError('sector_incomplete')
    clean=[]
    for row in rows:
        rise,flat,fall=[numeric(row.get(key)) for key in ('risingCount','unchangedCount','fallingCount')]
        count=rise+flat+fall
        if count < 5:
            continue
        clean.append({'name':row['name'],'change_percent':numeric(row['changeRate']),
                      'count':int(count),'advancing':int(rise),'declining':int(fall),
                      'examples':[i['name'] for i in row.get('topItems',[])[:2]]})
    clean.sort(key=lambda row:row['change_percent'],reverse=True)
    return {'scope':'국내 전체 시장 업종, 코스피/코스닥별 업종 수익률 아님',
            'basis':'네이버 일간 업종 등락률, 원본에 자료 시각 미제공',
            'strongest':clean[:3],'weakest':list(reversed(clean[-3:])),
            'source':'https://m.stock.naver.com/domestic/home/industry/daily'}


async def collect(raw):
    import aiohttp
    result={'indices':{},'sectors':None,'macro':{},'errors':[],
            'captured_at':datetime.now(timezone.utc).astimezone(KST).isoformat()}
    gate=asyncio.Semaphore(4)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=7),trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),headers={'User-Agent':'Mozilla/5.0'}) as session:
        async def index(code,item):
            snapshot=item['snapshot']
            day=datetime.fromisoformat(snapshot['as_of']).astimezone(KST).date().isoformat()
            block={'day':day,'as_of':snapshot['as_of'],'intraday':intraday(snapshot),
                   'source':'https://stock.naver.com/domestic/index/'+code}
            try:
                closed = snapshot.get('market_status') in ('CLOSE', 'CLOSED')
                data=integration(await get_json(session,BASE+'/'+code+'/integration'),code,day, regular_close=closed)
                if data['flows'] is None:
                    raise ValueError('integration_day')
                block.update(data)
                if closed:
                    block['breadth_session'] = '공급자 관측시각·거래 세션 미확인'
                try:
                    block['returns']=await median_returns(session,code,data['breadth']['total'],day,gate, regular_close=closed)
                except Exception:
                    result['errors'].append(code+':median_unavailable')
            except Exception:
                result['errors'].append(code+':breadth_flows_unavailable')
            result['indices'][code]=block
        async def sector():
            try:
                result['sectors']=await sectors(session)
            except Exception:
                result['errors'].append('sectors_unavailable')
        async def macro(term):
            value=await fetch_snapshot(term)
            if value['ok']:
                result['macro'][term]=format_summary(value['snapshot'])
        async with asyncio.timeout(18):
            await asyncio.gather(*(index(code,item) for code,item in raw.items() if code in CODES),
                                 sector(),macro('달러'),macro('wti'))
    return result


STOCK_CANDIDATES = {
    'KR': (('005930', ('삼성전자',)), ('000660', ('SK하이닉스', '하이닉스')),
           ('247540', ('에코프로비엠',)), ('086520', ('에코프로',))),
    'US': (('NVDA', ('엔비디아', 'nvidia')), ('AAPL', ('애플', 'apple')),
           ('MSFT', ('마이크로소프트', 'microsoft')), ('GOOGL', ('알파벳', 'alphabet', '구글')),
           ('AMZN', ('아마존', 'amazon')), ('META', ('메타', 'meta'))),
}


def article_candidates(news, markets, limit=4):
    """Rank known symbols by verified article mentions; no inferred causality."""
    articles = (news or {}).get('articles') or []
    rows = []
    for market in markets:
        for order, (code, aliases) in enumerate(STOCK_CANDIDATES.get(market, ())):
            score = 0
            for article in articles:
                if not article.get('body_verified'):
                    continue
                title = str(article.get('title') or '').casefold()
                body = str(article.get('content') or '').casefold()
                def contains(text):
                    return any(re.search(r'(?<![a-z0-9])' + re.escape(alias) + r'(?![a-z0-9])', text)
                               if alias.isascii() else alias.casefold() in text for alias in aliases)
                score += 3 * contains(title) + contains(body)
            rows.append((market, code, score, order))
    selected = []
    for market in markets:
        candidates = [row for row in rows if row[0] == market]
        candidates.sort(key=lambda row: (-row[2], row[3]))
        selected.extend(candidates[:limit])
    return [{'market': market, 'code': code, 'news_mentioned': score > 0}
            for market, code, score, _ in selected]


def stock_block(item, market, phase, *, now=None):
    """Validate one observed session; never turn the prior close into a live quote."""
    from naver_stock import finite_number
    now = now or datetime.now(timezone.utc)
    s = item.get('snapshot') if isinstance(item, dict) and item.get('ok') is True else None
    if not isinstance(s, dict) or s.get('kind') != 'stock':
        return None
    if market == 'KR' and phase == 'AFTER':
        if s.get('scope') != 'domestic' or s.get('session') != 'KRX_AFTERMARKET':
            return None
        value, base, stamp = s.get('current_price'), s.get('regular_close'), s.get('as_of')
        venue, basis = 'KRX 애프터마켓', '정규장 종가 대비'
    elif market == 'US' and phase == 'PRE':
        extra = s.get('premarket') or {}
        if s.get('scope') != 'foreign' or extra.get('session') != 'PRE_MARKET':
            return None
        value, delta, stamp = extra.get('price'), extra.get('delta'), extra.get('as_of')
        if finite_number(delta, signed=True) is None:
            return None
        base = value - delta if isinstance(value, (int, float)) else None
        venue, basis = '미국 프리마켓', '전일 종가 대비'
    elif phase is None:
        if (market == 'KR' and s.get('scope') != 'domestic') or (market == 'US' and s.get('scope') != 'foreign'):
            return None
        if s.get('session') == 'KRX_AFTERMARKET':
            return None
        value, base, stamp = s.get('current_price'), s.get('previous_close'), s.get('as_of')
        venue = '정규장' if s.get('market_status') == 'OPEN' else '정규장 최근 관측'
        basis = '전일 종가 대비'
    else:
        return None
    value, base = finite_number(value, positive=True), finite_number(base, positive=True)
    try:
        when = datetime.fromisoformat(stamp)
        age = (now - when).total_seconds()
        age_limit = 7 * 86400 if phase is None and s.get('market_status') in ('CLOSE', 'CLOSED') else 1800
        if when.tzinfo is None or not -60 <= age <= age_limit or value is None or base is None:
            return None
    except (TypeError, ValueError):
        return None
    block = {'market': market, 'code': s.get('code'), 'name': s.get('name'),
            'value': value, 'change_percent': (value/base-1)*100, 'basis': basis,
            'as_of': when.isoformat(), 'venue': venue, 'source': s.get('source_url'),
            'delay': '지연 여부 미확인'}
    if market == 'KR' and phase == 'AFTER':
        points = []
        for row in s.get('points') or []:
            try:
                moment = datetime.fromisoformat(row['time'])
                if moment.tzinfo is None:
                    continue
                local = moment.astimezone(KST)
                price = finite_number(row.get('price'), positive=True)
                if (local.date() == when.astimezone(KST).date() and (16, 0) <= (local.hour, local.minute) < (20, 0)
                        and moment <= when and price is not None):
                    points.append((moment, price))
            except (ValueError, TypeError, KeyError):
                continue
        if len(points) >= 2:
            first, last = points[0], points[-1]
            low, high = min(points, key=lambda x:x[1]), max(points, key=lambda x:x[1])
            after_low = max(points[points.index(low):], key=lambda x:x[1])
            block['session_range'] = {'first_at': first[0].isoformat(), 'first': first[1],
                'low_at':low[0].isoformat(), 'low':low[1], 'high_at':high[0].isoformat(), 'high':high[1],
                'after_low_high_at':after_low[0].isoformat(), 'after_low_high':after_low[1],
                'last_at':last[0].isoformat(), 'last':last[1], 'points':len(points)}
    return block


async def session_stocks(candidates, sessions, *, timeout=3.0):
    from naver_stock import fetch_snapshot
    async def one(candidate):
        try:
            async with asyncio.timeout(timeout):
                result = await fetch_snapshot(candidate['code'])
            snapshot = result.get('snapshot') if isinstance(result, dict) else None
            api_code = snapshot.get('api_code') if isinstance(snapshot, dict) else None
            code = candidate['code']
            if api_code not in (code, code + '.O', code + '.N'):
                return None
            block = stock_block(result, candidate['market'], sessions.get(candidate['market']))
            if block:
                block['news_mentioned'] = candidate.get('news_mentioned', False)
            return block
        except Exception:
            return None
    return [block for block in await asyncio.gather(*(one(row) for row in candidates)) if block]


async def us_premarket_leaders():
    """Read Naver's S&P 500 constituents and validate each premarket print."""
    import aiohttp
    from naver_stock import CODE, parse_over_market
    url = 'https://stock.naver.com/api/securityService/index/.INX/enrollStocks'
    result = {'universe': 'S&P 500 구성종목', 'source': url,
              'universe_size': 0, 'verified_count': 0, 'verified': [],
              'complete': False, 'reason': '일부 종목의 장전 시세 또는 체결 시각 미확인'}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5),
            cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
            headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}) as session:
        async def page(number):
            value = await get_json(session, url, {'page': number, 'pageSize': 100})
            rows = value.get('stocks') if isinstance(value, dict) and value.get('reutersCode') == '.INX' else None
            if not isinstance(rows, list) or len(rows) > 100:
                raise ValueError('index_list_invalid')
            return rows
        try:
            pages = await asyncio.gather(*(page(i) for i in range(1, 7)))
            if any(len(rows) != 100 for rows in pages[:4]) or len(pages[-1]) == 100:
                raise ValueError('index_list_incomplete')
            rows = [row for page_rows in pages for row in page_rows]
            ids = [row.get('reutersCode') for row in rows if isinstance(row, dict)]
            if not 490 <= len(rows) <= 520 or len(ids) != len(rows) or len(set(ids)) != len(rows):
                raise ValueError('list_duplicate')
            result['universe_size'] = len(rows)
            verified = []
            now = datetime.now(timezone.utc).astimezone(ZoneInfo('America/New_York'))
            for row in rows:
                code, symbol = row.get('reutersCode'), row.get('symbolCode')
                if (row.get('stockEndType') != 'stock' or row.get('nationType') != 'USA'
                        or not isinstance(code, str) or not CODE.fullmatch(code)
                        or not isinstance(symbol, str) or not re.fullmatch(r'[A-Z][A-Z0-9.]{0,9}', symbol)):
                    continue
                try:
                    q = parse_over_market(row)
                    if not q or q['session'] != 'PRE_MARKET' or q['delta'] is None or q['percent'] is None:
                        continue
                    when = datetime.fromisoformat(q['as_of']).astimezone(ZoneInfo('America/New_York'))
                    if when.date() != now.date() or not (4 * 60 <= when.hour * 60 + when.minute < 9 * 60 + 30):
                        continue
                    base = numeric(row.get('closePrice'), positive=True)
                    if abs(q['price'] - q['delta'] - base) > .03 or abs((q['price'] / base - 1) * 100 - q['percent']) > .08:
                        continue
                except (ValueError, TypeError):
                    continue
                verified.append({'code': symbol, 'name': str(row.get('stockName') or symbol)[:80],
                                 'value': q['price'], 'change_percent': (q['price'] / base - 1) * 100,
                                 'as_of': q['as_of'], 'basis': '전일 종가 대비',
                                 'source': 'https://m.stock.naver.com/worldstock/stock/' + code + '/total'})
            result['verified_count'] = len(verified)
            result['verified'] = sorted(verified, key=lambda x: x['change_percent'])[:8]
            result['complete'] = len(verified) == len(rows)
        except Exception:
            result['reason'] = '네이버 S&P 500 구성종목 목록 조회 실패 또는 불완전'
    return result


def research_targets(dashboard, quotes):
    """Observed divergences choose the next cause to verify; no guessed cause."""
    targets=[]
    for code,block in dashboard.get('indices',{}).items():
        name={'KOSPI':'코스피','KOSDAQ':'코스닥','KPI100':'코스피100','KPI200':'코스피200'}[code]
        percent=(quotes.get(code) or {}).get('change_percent')
        median=(block.get('returns') or {}).get('median_percent')
        breadth=block.get('breadth') or {}
        reasons=[]
        if percent is not None and median is not None and abs(percent-median)>=0.7:
            reasons.append('지수와 구성종목 중앙값 괴리, 대형주 집중 여부')
        if percent is not None and percent>0 and breadth.get('advancing_percent',100)<45:
            reasons.append('지수 상승 속 하락종목 우세')
        move=block.get('intraday') or {}
        if (move.get('from_low_percent') or 0)>=0.7 or (move.get('from_high_percent') or 0)<=-0.7:
            reasons.append('장중 반등 또는 상승분 반납의 발생 순서')
        reasons.append('외국인·기관 순매수 방향과 실제 주도 업종의 당일 재료')
        targets.append({'index':code,'day':block['day'],'query':name+' '+block['day']+' '+', '.join(reasons),
                        'check':'동일 거래일 본문에서 재료의 발생시점과 관측된 움직임이 일치하는지 확인'})
    return targets
