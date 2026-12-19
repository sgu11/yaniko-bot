"""Market question -> verified public quote -> relay -> final send contract.

Synthetic transport exercises admission/session/failure/format boundaries.
--public reads real market quotes and publisher bodies without model calls.
--live uses a drained Oracle worker; only Discord network sends are stubbed.
No credentials, histories, response bodies or runtime records are persisted.
"""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import http.client
import importlib
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from types import SimpleNamespace as NS
from unittest.mock import patch
from urllib.parse import unquote
from zoneinfo import ZoneInfo


parser = argparse.ArgumentParser()
parser.add_argument('--source', type=Path)
parser.add_argument('--public', action='store_true')
parser.add_argument('--live', action='store_true')
parser.add_argument('--market', default='US', choices=('KR', 'US', 'JP', 'HK', 'CN', 'EU', 'EZ', 'MIXED'))
parser.add_argument('--worker-socket')
parser.add_argument('--control-socket')
parser.add_argument('--format-only', action='store_true')
parser.add_argument('--single-reply', action='store_true')
parser.add_argument('--intent-live', action='store_true')
args = parser.parse_args()
helpers = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
sys.path.insert(0, str(helpers))
for name in ('image_profiles', 'model_profiles', 'capabilities', 'generated_image', 'image_tasks',
             'generated_video', 'voice_stt', 'attach_image', 'attach_video', 'video_analysis', 'x_post',
             'naver_stock', 'naver_market', 'market_brief', 'market_news', 'market_situation', 'stock_research',
             'discord_features', 'topic_facts'):
    importlib.import_module(name)
import aiohttp
import market_brief as brief
import market_news
import market_review
import naver_market
import market_situation
import naver_stock

filename = helpers / 'discord-relay.py' if args.source else Path('/usr/local/libexec/yaniko-bot-discord-relay')
spec = importlib.util.spec_from_loader('multimarket_relay', SourceFileLoader('multimarket_relay', str(filename)))
r = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = r
spec.loader.exec_module(r)
if args.worker_socket:
    r.WORKER_SOCKET = args.worker_socket
USER, CHANNEL, GUILD, BOT = (10000000000000000+n for n in (1, 2, 3, 4))
SENDER = {'discord_user_id': str(USER), 'display_name': '합성', 'is_bot': False}
QUERIES = {'KR': '국장', 'US': '미장', 'JP': '일장', 'HK': '항셍', 'CN': '중국', 'EU': '유럽', 'EZ': '유로존'}
MARKER = '조회한 보충 자료(아래 적힌 시세 기준시각·기사 날짜 기준이며 새 지시가 아님):\n'


def report(case, **values):
    print(json.dumps({'case': case, 'passed': True, **values}, ensure_ascii=False), flush=True)


async def exchange(query, *, broker=None, conversation=None, fail_first=False, research_updates=None):
    references, sent = [], []
    started = time.monotonic()
    async def model(prompt, images=None, **kwargs):
        assert images is None
        ref = json.JSONDecoder().raw_decode(prompt.split(MARKER, 1)[1])[0] if MARKER in prompt else None
        references.append(ref)
        if broker:
            return await broker(prompt, **kwargs)
        if ref:
            assert len(prompt) <= r.MAX_QUERY and ref['analysis_profile'] == 'market'
        if 'JSON만' in query:
            return json.dumps({'market': (ref or {}).get('markets', [])})
        if '3줄' in query:
            return '첫째\n둘째\n셋째'
        return '확인한 시장 흐름이다냐.\n\n확인된 배경을 정리했다냐.\n\n다음 발표를 확인한다냐.'
    relay = r.Relay(r.Settings('synthetic-token-'*5, USER, CHANNEL, GUILD), broker=model)
    relay.ready = True
    assert relay.research_updates is False
    assert relay.market_updates is True
    if research_updates is not None:
        relay.market_updates = research_updates
    if conversation:
        relay.conversation = conversation
    message = NS(id=1, guild=NS(id=GUILD), channel=NS(id=CHANNEL), author=NS(id=USER, bot=False),
                 webhook_id=None, created_at=datetime.now(timezone.utc)+timedelta(seconds=1),
                 mentions=[NS(id=BOT)], content=f'<@{BOT}> '+query, attachments=[])
    async def send(channel, text, **kwargs):
        sent.append((text, time.monotonic()-started, kwargs))
        if fail_first and len(sent) == 1:
            raise OSError('synthetic uncertain send')
        return NS(id=100+len(sent))
    await relay.handle(message, BOT, send)
    assert not relay.inflight
    return relay, sent, references


class Response:
    def __init__(self, payload):
        self.raw = json.dumps(payload).encode()
        self.status = 200
        self.headers = {'Content-Type': 'application/json'}
        self.content_length = len(self.raw)
        self.content = self
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        pass
    async def iter_chunked(self, size):
        for offset in range(0, len(self.raw), size):
            yield self.raw[offset:offset+size]


class PublicFixture:
    """Public HTTP boundary only; real decoders, quote logic and relay execute."""
    bad = None
    calls = []
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        pass
    def __init__(self, **kwargs):
        pass
    def get(self, url, *, params=None, allow_redirects=False):
        assert not allow_redirects
        params = params or {}
        symbol = params.get('code') or unquote(url.split('/')[-1])
        if '/chart/foreign/index/' in url:
            symbol = url.split('/')[-2]
        code = next(code for code, row in brief.INSTRUMENTS.items() if row['symbol'] == symbol)
        self.calls.append(code)
        row = brief.INSTRUMENTS[code]
        now = datetime.now(timezone.utc)
        when = now.astimezone(ZoneInfo(row['timezone']))
        if '/chart/foreign/index/' in url:
            days = []
            day = when.date()-timedelta(days=1)
            while len(days) < 2:
                if day.weekday() < 5:
                    days.append(day)
                day -= timedelta(days=1)
            return Response([{'localDate': day.strftime('%Y%m%d'), 'openPrice': value, 'highPrice': value,
                              'lowPrice': value, 'closePrice': value, 'accumulatedTradingVolume': 1}
                             for day, value in zip(reversed(days), (100, 101))])
        if row['provider'] == 'yahoo':
            return Response({'chart': {'error': None, 'result': [{'meta': {
                'symbol': symbol, 'instrumentType': 'ETF' if self.bad == 'yahoo_identity' else 'INDEX',
                'exchangeTimezoneName': row['timezone'], 'regularMarketTime': int(now.timestamp()),
                'regularMarketPrice': 101, 'previousClose': 100,
                'currentTradingPeriod': {'regular': {'start': int(now.timestamp())-1000, 'end': int(now.timestamp())+1000}}}}]}})
        result = {'reutersCode': symbol, 'stockEndType': row['kind'],
                  'stockExchangeType': {'zoneId': row['timezone']},
                  'closePrice': '101.00', 'compareToPreviousClosePrice': '1.00',
                  'compareToPreviousPrice': {'name': 'RISING', 'code': '2'}, 'fluctuationsRatio': '1.00',
                  'localTradedAt': when.isoformat(), 'marketStatus': 'OPEN',
                  'delayTime': 0 if row['market'] in ('KR', 'US') else 15, 'month': '26.12.'}
        if row['market'] == 'US' and row['kind'] == 'index':
            result.update(marketStatus='PREOPEN', compareToPreviousClosePrice='0.00', fluctuationsRatio='0.00')
        if self.bad == 'all':
            return Response({'isSuccess': False, 'result': {}})
        if code == 'SPX':
            if self.bad == 'identity': result['reutersCode'] = '.IXIC'
            if self.bad == 'nan': result['closePrice'] = 'NaN'
            if self.bad == 'timezone': result['localTradedAt'] = when.replace(tzinfo=None).isoformat()
            if self.bad == 'future': result['localTradedAt'] = (when+timedelta(days=1)).isoformat()
            if self.bad == 'delay': result['delayTime'] = 'unknown'
        return Response({'isSuccess': True, 'result': result})


async def synthetic():
    async def news(codes, **kwargs):
        return {'articles': [], 'coverage': {}, 'errors': []}
    async def dashboard(raw):
        return {'indices': {}, 'sectors': None, 'macro': {}, 'errors': []}
    async def no_history(*args):
        return {'ok': False}
    with patch.object(aiohttp, 'ClientSession', PublicFixture), patch.object(market_news, 'collect', news), \
         patch.object(market_situation, 'collect', dashboard), patch.object(naver_stock, 'fetch_snapshot', no_history):
        started = asyncio.Event()
        async def researching(*args, **kwargs):
            started.set()
            return await news(*args, **kwargs)
        async def pending_ack(text):
            assert text
            await started.wait()
            return False
        relay = r.Relay(r.Settings('synthetic', USER, CHANNEL, GUILD))
        with patch.object(market_news, 'collect', researching):
            ref = await asyncio.wait_for(relay.market_reference('미장 시황', on_snapshot=pending_ack), 3)
            assert ref['news'] and ref['quotes'] and ref['preliminary_sent'] is False
            started.clear()
            ref = await relay.market_reference('미장 지수만')
            assert ref['quote_only'] and not started.is_set()
        report('research_overlaps_quote_ack_except_quote_only')
        for market in QUERIES:
            relay, sent, refs = await exchange(QUERIES[market]+' 시황')
            assert relay.completed == 1 and len(sent) == 2, (market, len(sent))
            assert refs[0]['markets'] == [market] and set(refs[0]['quotes']) == set(brief.MARKETS[market]['codes'])
            assert all(brief.INSTRUMENTS[code]['name'] in sent[0][0] for code in brief.MARKETS[market]['codes'])
            assert not any(name in sent[0][0] for name in ('삼성전자', 'SK하이닉스'))
            if market == 'US':
                assert all(b['phase'] == 'PRE' and b['date_only'] and abs(b['change_percent']-1) < .001 for b in refs[0]['quotes'].values())
                assert 'S&P 500 선물' in sent[0][0] and '나스닥100 선물' in sent[0][0]
            assert not any(re.search(r'https?://', item[0]) for item in sent), sent
            assert len(relay.conversation.turns) == 1 and len(relay.sent_context) == 2
            report('relay_two_stage_'+market, first_seconds=round(sent[0][1], 3))
        for query, linked in (('미장 시황 출처 링크도 붙여줘', True),
                              ('미장 시황 출처 링크는 빼줘', False)):
            relay, sent, refs = await exchange(query)
            assert len(sent) == 2
            assert any(re.search(r'https?://', item[0]) for item in sent) is linked, sent
        report('source_links_opt_in')
        relay, sent, refs = await exchange('미장 시황', research_updates=False)
        assert relay.completed == 1 and len(sent) == 1
        assert not re.search(r'https?://', sent[0][0]), sent
        report('single_completed_conversation_turn')
        relay, sent, refs = await exchange('국장과 미장 시황')
        assert refs[0]['markets'] == ['KR', 'US'] and len(refs[0]['quotes']) == 5
        assert refs[0]['reasoning_effort'] == 'high'
        async def phase_news(codes, **kwargs):
            return {'articles': [{'source': '연합뉴스', 'title': '미 증시 엔비디아와 아마존 실적',
                    'content': '나스닥 엔비디아와 아마존 실적과 반도체 시장을 보도했다.',
                    'body_verified': True, 'url': 'https://www.yna.co.kr/view/AKR20261030123456000'}],
                    'coverage': {}, 'errors': []}
        async def phase_stock(code):
            now = datetime.now(timezone.utc)
            domestic = code.isdigit()
            zone = ZoneInfo('Asia/Seoul' if domestic else 'America/New_York')
            snapshot = {'code':code, 'api_code':code if domestic else code+'.O', 'name':code,
                'kind':'stock', 'scope':'domestic' if domestic else 'foreign',
                'market_status':'OPEN' if domestic else 'CLOSE', 'source_url':'https://m.stock.naver.com/example',
                'as_of':now.astimezone(zone).isoformat(), 'current_price':99, 'previous_close':100}
            if domestic:
                snapshot.update(session='KRX_AFTERMARKET', regular_close=100)
            else:
                snapshot['premarket'] = {'session':'PRE_MARKET', 'price':98, 'delta':-2,
                                         'as_of':now.astimezone(zone).isoformat()}
            return {'ok':True, 'snapshot':snapshot}
        with patch.object(naver_stock, 'fetch_snapshot', phase_stock), patch.object(market_news, 'collect', phase_news):
            relay, sent, refs = await exchange('국장 애프터마켓이랑 미장 프리마켓 상황 요약해')
        ref = refs[0]
        assert relay.completed == 1 and len(sent) == 2
        assert ref['session_intents'] == {'KR':'AFTER', 'US':'PRE'} and ref['futures_requested']
        assert '애프터마켓' in sent[0][0] and '프리마켓' in sent[0][0] and '정규장 배경' not in sent[0][0]
        assert ref['preliminary_omits_cash_closes'] and len(ref['quotes']) == 5
        assert '나스닥100 선물' in sent[0][0] and '정규장 종가 대비' in sent[0][0]
        assert any(row['code']=='NVDA' and row['news_mentioned'] for row in ref['session_stocks'])
        assert any(row['code']=='AMZN' and row['news_mentioned'] for row in ref['session_stocks'])
        assert all(row['basis'] == ('정규장 종가 대비' if row['market']=='KR' else '전일 종가 대비') for row in ref['session_stocks'])
        assert '반대 흐름' in ref['market_points_instruction']
        report('news_selected_stocks_and_explicit_sessions')
        async def bad_trend(prompt, **kwargs):
            return '알파벳 프리마켓은 -0.6%로 잦아든 모습이다냐. 확인한 선물 수치는 아래와 같다냐.'
        with patch.object(naver_stock, 'fetch_snapshot', phase_stock), patch.object(market_news, 'collect', phase_news):
            _, guarded, _ = await exchange('국장 애프터마켓이랑 미장 프리마켓 상황 요약해', broker=bad_trend)
        assert '잦아든' not in guarded[1][0] and '한 시점' not in guarded[1][0]
        assert '시간별 추세는 확인하지 못했다' in guarded[1][0] and '선물 수치' in guarded[1][0]
        report('unsupported_premarket_trend_is_removed')
        async def large_news(codes, **kwargs):
            return {'articles': [{'source':'연합뉴스', 'title':title, 'content':('시장 본문 '+title+' ') * 500,
                'body_verified':True, 'url':'https://www.yna.co.kr/view/AKR2026103012345600'+str(i)}
                for i,title in enumerate(('코스피 삼성전자','나스닥 아마존','코스닥 하이닉스'))], 'coverage':{}, 'errors':[]}
        with patch.object(naver_stock, 'fetch_snapshot', phase_stock), patch.object(market_news, 'collect', large_news):
            relay, sent, refs = await exchange('국장 애프터마켓이랑 미장 프리마켓 상황 요약해')
        assert len(refs[0]['news']['articles']) >= 2 and len(refs[0]['quotes']) == 5
        assert len(refs[0]['session_stocks']) >= 6 and len(json.dumps(refs[0],ensure_ascii=False,separators=(',',':'))) <= 11000
        report('long_market_evidence_preserves_quotes_and_articles')
        before = len(PublicFixture.calls)
        relay, sent, refs = await exchange('2026-09-01 미장 종가만 JSON만')
        assert len(sent) == 1 and len(PublicFixture.calls) == before
        historical = refs[0]
        assert historical['market_review'] == {'scope': 'dated', 'date': '2026-09-01', 'checks': []}
        assert not historical['quotes'] and '휴장' in historical['instruction']
        assert 'nyse.com' in historical['research_targets'][0]['primary_sources']

        async def cross_snapshot(code):
            now = datetime.now(ZoneInfo('America/New_York'))
            assert code == 'US10YT=RR'
            return {'ok': True, 'snapshot': {'code':code, 'name':'미국 국채 10년', 'current_price':4.31,
                    'previous_close':4.2, 'currency':'%', 'as_of':now.isoformat(), 'timezone':'America/New_York',
                    'source_url':'https://stock.naver.com/market/marketindex/bondAndInterest/bond',
                    'market_status':'OPEN', 'delay_minutes':None}}
        with patch.object(naver_market, 'fetch_snapshot', cross_snapshot):
            _, _, refs = await exchange('미장 급락 이유, 미국 국채 10년과 시장폭도 분석해줘')
        evaluated = refs[0]
        assert evaluated['market_review']['checks'] == ['cause', 'breadth', 'cross_asset']
        assert evaluated['cross_assets']['US10Y']['change_bp'] == 11.0
        assert 'bls.gov/schedule' in evaluated['research_targets'][0]['primary_sources']
        assert '관측시각' in evaluated['instruction'] and '최초 발표' in evaluated['instruction']
        report('situation_specific_sources_and_dated_scope')

        assert brief.resolve('미국 프리마켓')['session_intents'] == {'US':'PRE'}
        assert brief.resolve('국장 애프터마켓')['session_intents'] == {'KR':'AFTER'}
        now = datetime.now(timezone.utc)
        old = await phase_stock('005930')
        old['snapshot']['as_of'] = (now-timedelta(hours=2)).isoformat()
        assert market_situation.stock_block(old, 'KR', 'AFTER', now=now) is None
        wrong = await phase_stock('AAPL')
        wrong['snapshot']['premarket']['session'] = 'AFTER_MARKET'
        assert market_situation.stock_block(wrong, 'US', 'PRE', now=now) is None
        snapshot = (await phase_stock('005930'))['snapshot']
        local = now.astimezone(ZoneInfo('Asia/Seoul'))
        snapshot['as_of'] = local.replace(hour=18, minute=30, second=0, microsecond=0).isoformat()
        snapshot['points'] = [{'time':local.replace(hour=15,minute=30,second=0,microsecond=0).isoformat(),'price':100},
                              {'time':local.replace(hour=16,minute=0,second=0,microsecond=0).isoformat(),'price':99},
                              {'time':local.replace(hour=17,minute=0,second=0,microsecond=0).isoformat(),'price':98},
                              {'time':local.replace(hour=18,minute=0,second=0,microsecond=0).isoformat(),'price':100},
                              {'time':snapshot['as_of'],'price':98}]
        snapshot['current_price'] = 98
        after = market_situation.stock_block({'ok':True,'snapshot':snapshot}, 'KR', 'AFTER', now=local.replace(hour=18,minute=31))
        assert after['session_range']['points'] == 4 and after['session_range']['first'] == 99
        assert after['session_range']['last'] == 98 and after['basis'] == '정규장 종가 대비'
        assert after['session_range']['after_low_high'] == 100
        response = r.bind_market_sources('검증된 흐름이다냐.', {'analysis_profile':'market',
            'news':{'articles':[{'source':'연합뉴스','title':'관련 없는 기사','body_verified':True,
                                 'url':'https://www.yna.co.kr/view/AKR20261030123456000'}]}})
        assert '관련 없는 기사' not in response
        date = now.astimezone(ZoneInfo('Asia/Seoul')).date().isoformat()
        fake_integration = {'itemCode':'KOSPI', 'upDownStockInfo':{'riseCount':1,'fallCount':1,
                            'steadyCount':0,'upperCount':0,'lowerCount':0},
                            'enrollStocks':[{'itemCode':'005930','stockName':'삼성전자',
                            'fluctuationsRatio':'-1','localTradedAt':date+'T18:00:00+09:00'}]}
        assert not market_situation.integration(fake_integration, 'KOSPI', date, regular_close=True)['largest_constituents']
        async def mixed_page(*args, **kwargs):
            return [{'itemCode':'005930','fluctuationsRatio':'-1','localTradedAt':date+'T18:00:00+09:00'}]
        market_situation._medians.clear()
        with patch.object(market_situation, 'get_json', mixed_page):
            try:
                await market_situation.median_returns(None, 'KOSPI', 1, date, asyncio.Semaphore(4), regular_close=True)
            except ValueError as exc:
                assert str(exc) == 'mixed_sessions'
            else:
                raise AssertionError('postclose_median_accepted')
        report('stale_and_wrong_session_rejected')
        for text in ('미장 시황 JSON만', '미장 시황 정확히 3줄', '미장 시황 일본어로만'):
            relay, sent, refs = await exchange(text)
            assert relay.completed == 1 and len(sent) == 1 and refs[0]['markets'] == ['US']
        report('multiple_markets_and_exact_formats')
        for text in ('미장 지수만', '일장 숫자만', '항셍 시세만', '미국 시세만', '미장 종가만', 'S&P500 선물과 나스닥 선물 지수만'):
            relay, sent, refs = await exchange(text)
            assert len(sent) == 1 and not refs and relay.completed == 1, (text, len(sent), bool(refs))
        report('numeric_only_without_model')
        history = r.Conversation()
        history.remember('미장 시황', '한국 지수라는 인용은 시장 선택 근거가 아니다.', SENDER)
        history.remember('현재 시황', '중국', SENDER)
        history.remember('일본 야구 문화 요약', '일본', SENDER)
        history.remember('국장 시황', '국장', {**SENDER, 'discord_user_id': str(USER+100)})
        relay, sent, refs = await exchange('지금 시황', conversation=history)
        assert refs[0]['markets'] == ['US']
        relay, sent, refs = await exchange('현재 시황')
        assert refs[0]['markets'] == ['KR'] and '기본 시장' in sent[0][0]
        for text in ('오늘 받은 글 요약', '일본 야구 문화 요약', '비트코인 시황', '대만 시황'):
            relay, sent, refs = await exchange(text)
            assert refs == [None] and len(sent) == 1
        report('attributed_history_default_and_non_equity_boundaries')
        async def fake_leaders():
            return {'universe':'S&P 500 구성종목', 'universe_size':503,
                    'verified_count':2, 'complete':False,
                    'verified':[{'code':'INTC','name':'인텔','change_percent':-25.0,
                                 'value':69.12,'source':'https://m.stock.naver.com/worldstock/stock/INTC.O/total',
                                 'as_of':datetime.now(timezone.utc).isoformat()},
                                {'code':'AMZN','name':'아마존','change_percent':-6.5,
                                 'as_of':datetime.now(timezone.utc).isoformat()}]}
        ranking_history = r.Conversation()
        ranking_history.remember('미국 프리마켓 왜 저모양임?', '아마존과 알파벳이다냐.', SENDER)
        with patch.object(market_situation, 'us_premarket_leaders', fake_leaders):
            relay, sent, refs = await exchange('낙폭 제일 큰게 어디야?', conversation=ranking_history)
        assert relay.completed == 1 and len(sent) == 1
        assert not refs and '인텔(INTC)' in sent[0][0] and '69.12달러' in sent[0][0]
        assert '-25.00%' in sent[0][0] and '2개 종목 기준' in sent[0][0] and 'S&P 500' in sent[0][0]
        assert brief.resolve('지금 얘기한 종목 중 낙폭 제일 큰게 어디야?', ['미국 프리마켓']) is None
        assert brief.resolve('낙폭 제일 큰게 어디야?', ['오늘 야구 결과', '미국 프리마켓']) is None
        assert brief.resolve('낙폭 제일 큰게 어디야?', []) is None
        report('followup_rank_uses_market_scope_and_preserves_explicit_narrowing')
        for bad in ('identity', 'nan', 'timezone', 'future', 'delay'):
            PublicFixture.bad = bad
            relay, sent, refs = await exchange('미장 마감 시황')
            assert set(refs[0]['quotes']) == {'IXIC', 'DJI'} and refs[0]['missing_quotes'] == ['SPX']
            assert '조회 누락' in sent[0][0] and '코스피' not in sent[0][0]
        PublicFixture.bad = 'yahoo_identity'
        relay, sent, refs = await exchange('항셍 시황')
        assert set(refs[0]['quotes']) == {'HSI'} and refs[0]['missing_quotes'] == ['HSTECH']
        PublicFixture.bad = 'all'
        relay, sent, refs = await exchange('미장 지수만')
        assert len(sent) == 1 and not refs and relay.completed == 0 and '미국 증시' in sent[0][0]
        PublicFixture.bad = None
        report('identity_nonfinite_date_delay_and_total_failure')
        original = r.fetch_index_snapshot
        async def slow(code):
            if code == 'SPX': await asyncio.sleep(10)
            return await original(code)
        with patch.object(r, 'fetch_index_snapshot', slow):
            relay, sent, refs = await exchange('미장 마감 시황')
        assert len(sent) == 2 and 3 <= sent[0][1] < 3.8 and refs[0]['missing_quotes'] == ['SPX']
        relay, sent, refs = await exchange('미장 시황', fail_first=True)
        assert len(sent) == 2 and relay.completed == 1 and not refs[0].get('preliminary_sent')
        report('deadline_partial_result_and_uncertain_send')
    now = datetime(2026, 10, 9, 1, tzinfo=timezone.utc)
    windows = market_news.session_windows(['SPX'], {'SPX': {'trade_date': '2026-10-08'}}, now)
    assert market_news.session_date(datetime(2026, 10, 8, 13, tzinfo=timezone.utc), now, windows)
    assert not market_news.session_date(now-timedelta(days=2), now, windows)
    assert not market_news.session_date(now+timedelta(hours=1), now, windows)
    cross_market = market_news.market_windows(
        ['SPX', 'KOSPI'], {'SPX': {'trade_date': '2026-10-07'}, 'KOSPI': {'trade_date': '2026-10-09'}}, now)
    assert not market_news.session_date(datetime(2026, 10, 9, 0, 0, tzinfo=timezone.utc), now, cross_market['US'])
    assert market_news.session_date(datetime(2026, 10, 9, 0, 0, tzinfo=timezone.utc), now, cross_market['KR'])
    overnight = market_news.market_windows(
        ['SPX'], {'SPX': {'trade_date': '2026-10-08'}}, datetime(2026, 10, 9, 11, tzinfo=timezone.utc), {'US': 'PRE'})
    assert overnight['US'][0][0].isoformat().startswith('2026-10-08T18:00')
    assert market_review.plan('어제보다 미장 왜 약해?', {'markets': ['US']}, now)['scope'] == 'current'
    assert market_review.plan('일장 엔화가 영향을 줬어?', {'markets': ['JP']}, now)['cross'] == []
    assert market_review.plan('미장 미국 국채 2년 수익률', {'markets': ['US']}, now)['cross'] == ['US2Y']
    report('exchange_session_news_window')


async def public():
    for market, word in QUERIES.items():
        relay = r.Relay(r.Settings('synthetic-token-'*5, USER, CHANNEL, GUILD))
        first = []
        started = time.monotonic()
        async def early(text):
            first.append(time.monotonic()-started)
            return True
        ref = await relay.market_reference(word+' 시황', on_snapshot=early)
        assert set(ref['quotes']) == set(brief.MARKETS[market]['codes']), (market, ref['missing_quotes'])
        assert len(first) == 1 and first[0] < 3.6
        assert all(b['source'].startswith('https://') and b['trade_date'] for b in ref['quotes'].values())
        prompt = r.Conversation().query(word+' 시황', SENDER, ref, True)
        assert len(prompt) <= r.MAX_QUERY and len(json.dumps({'query': prompt}, ensure_ascii=False).encode()) <= 65536
        articles = (ref['news'] or {}).get('articles', [])
        assert all(row['body_verified'] and market_news.article_url(row['url'], 'yna.co.kr' if row['source'] == '연합뉴스' else 'hankyung.com') for row in articles)
        report('public_'+market, indices=len(ref['quotes']), first_seconds=round(first[0], 3),
               articles=len(articles), body_coverage=(ref['news'] or {}).get('coverage'),
               errors=ref['errors'], states=[b['market_status'] for b in ref['quotes'].values()], prompt_chars=len(prompt))
    query = '국장 미장 일장 항셍 중국 유럽 유로존 시황'
    ref = await relay.market_reference(query, on_snapshot=early)
    assert ref['markets'] == list(QUERIES) and len(ref['quotes']) == 16
    prompt = r.Conversation().query(query, SENDER, ref, True)
    assert len(prompt) <= r.MAX_QUERY and len(json.dumps({'query': prompt}, ensure_ascii=False).encode()) <= 65536
    report('public_all_markets_envelope', indices=len(ref['quotes']), prompt_chars=len(prompt),
           context_omissions=ref.get('context_omissions', []))
    query = '국장 애프터마켓이랑 미장 프리마켓 상황 요약해'
    early = []
    async def capture(text):
        early.append(text)
        return True
    ref = await relay.market_reference(query, on_snapshot=capture)
    assert ref['session_intents'] == {'KR':'AFTER', 'US':'PRE'}
    assert any(row['market']=='KR' and row['venue']=='KRX 애프터마켓' for row in ref['session_stocks'])
    assert any(row['market']=='US' and row['venue']=='미국 프리마켓' for row in ref['session_stocks'])
    assert {'EScv1','NQcv1','YMcv1'} <= set(ref.get('futures',{}))
    assert len(early)==1 and '애프터마켓' in early[0] and '프리마켓' in early[0]
    prompt = r.Conversation().query(query, SENDER, ref, True)
    assert len(prompt) <= r.MAX_QUERY and len(json.dumps({'query':prompt}, ensure_ascii=False).encode()) <= 65536
    report('public_explicit_extended_sessions', stock_count=len(ref['session_stocks']),
           futures_count=len(ref['futures']), articles=len((ref['news'] or {}).get('articles', [])))


class Client(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(self.host)


async def idle():
    deadline = time.monotonic()+25
    while True:
        with closing(Client(r.WORKER_SOCKET)) as client:
            client.request('GET', '/v1/status')
            state = json.loads(client.getresponse().read())
        if state['inflight'] is False and state['stopping'] is False:
            return
        assert time.monotonic() < deadline, 'worker_cleanup_timeout'
        await asyncio.sleep(.2)


async def live():
    assert os.geteuid() == 0 and not args.source
    env = dict(os.environ)
    if args.control_socket:
        env['HERMES_DISCORD_CONTROL_SOCK'] = args.control_socket
    state = json.loads(subprocess.check_output(['python3', '/usr/local/libexec/yaniko-bot-discord-admin', 'status'], env=env))
    assert state['ready'] and not state['accepting'] and not state['inflight'] and state['pending'] == 0
    await idle()
    selected, usage = await r.worker_model(), await r.fetch_worker_usage()
    assert usage['ok']
    async def native(prompt, **kwargs):
        return await r.broker_query(prompt, origin='other', **kwargs)
    if args.intent_live:
        history = r.Conversation()
        history.remember('미국 프리마켓 왜 저모양임?', '아마존과 알파벳이 하락했다냐.', SENDER)
        observed = []
        collect = market_situation.us_premarket_leaders
        async def observe():
            result = await collect()
            observed.append(result)
            return result
        with patch.object(market_situation, 'us_premarket_leaders', observe):
            relay, sent, refs = await exchange('낙폭 제일 큰게 어디야?', broker=native, conversation=history)
        await idle()
        assert not refs and len(observed) == 1
        leaders = observed[0]
        assert 490 <= leaders['universe_size'] <= 520 and leaders['verified']
        answer = sent[-1][0]
        leader = leaders['verified'][0]
        print(json.dumps({'case':'native_rank_followup','answer':answer,'verified_leader':leader,
                          'verified_count':len(leaders['verified']),'complete':leaders['complete']}, ensure_ascii=False), flush=True)
        assert leader['name'] in answer or leader['code'] in answer
        assert f"{leader['value']:,.2f}달러" in answer and f"{leader['change_percent']:+.2f}%" in answer
        assert not re.search(r'(?:전체|모든|S&P\s*500).{0,20}(?:낙폭\s*)?1위(?:다|이)', answer), answer
        history = r.Conversation()
        history.remember('가상의 제품 목록은 가온 4개, 나래 5개, 다온 11개야.',
                         '가온은 4개, 나래는 5개다냐.', SENDER)
        relay, sent, refs = await exchange('제일 많은 건 뭐야?', broker=native, conversation=history)
        await idle()
        answer = sent[-1][0]
        print(json.dumps({'case':'native_general_followup','answer':answer}, ensure_ascii=False), flush=True)
        assert '다온' in answer and '11' in answer
        assert await r.worker_model() == selected and await r.fetch_worker_usage() == usage
        report('native_intent_followups', user_usage_unchanged=True, worker_idle=True)
        return
    query = ('국장 애프터마켓이랑 미장 프리마켓 상황 요약해' if args.market == 'MIXED'
             else QUERIES[args.market]+' 시황을 요약해줘')
    if args.format_only:
        query += ' JSON만 답해. 키는 market, flow, background, next이고 각 값은 한국어 문자열.'
    relay, sent, refs = await exchange(query, broker=native, research_updates=not args.single_reply)
    await idle()
    print(json.dumps({'synthetic_public_answers': [item[0] for item in sent]}, ensure_ascii=False), flush=True)
    assert relay.completed == 1 and refs[0]['markets'] == (['KR','US'] if args.market == 'MIXED' else [args.market])
    assert refs[0]['reasoning_effort'] == 'high'
    assert await r.worker_model() == selected and await r.fetch_worker_usage() == usage
    if args.format_only:
        assert len(sent) == 1
        result = json.loads(sent[0][0])
        assert set(result) == {'market', 'flow', 'background', 'next'} and all(isinstance(v, str) and v for v in result.values())
    elif args.single_reply:
        assert len(sent) == 1
        assert not re.search(r'https?://|^#{1,6}\s', sent[0][0], re.M), sent
        assert len(sent[0][0]) <= 600, sent
        assert not refs[0].get('preliminary_sent')
    else:
        assert len(sent) == 2 and sent[0][1] < 3.6
        if args.market == 'MIXED':
            assert refs[0]['session_intents'] == {'KR':'AFTER', 'US':'PRE'}
            assert any(row['market']=='KR' for row in refs[0]['session_stocks'])
            assert any(row['market']=='US' for row in refs[0]['session_stocks'])
            assert {'EScv1','NQcv1','YMcv1'} <= set(refs[0]['futures'])
            assert '애프터마켓' in sent[0][0] and '프리마켓' in sent[0][0]
            if datetime.now(ZoneInfo('Asia/Seoul')).weekday() in (4, 5):
                assert not re.search(r'내일.{0,16}(?:국내|국장|코스피|외국인|현·선물)', str(sent[1][0])), 'unverified_next_trading_day'
        else:
            assert all(brief.INSTRUMENTS[code]['name'] in sent[0][0] for code in brief.MARKETS[args.market]['codes'])
            assert not any(name in sent[0][0] for name in ('삼성전자', 'SK하이닉스'))
        assert not any(re.search(r'https?://', item[0]) for item in sent), 'unsolicited_source_links'
        assert not re.search(r'^#{1,6}\s', sent[1][0], re.M), 'report_heading'
        assert len(sent[1][0]) <= (1600 if args.market == 'MIXED' else 1000), 'conversational_answer_too_long'
        articles = (refs[0].get('news') or {}).get('articles', [])
        assert not any('상장 첫날' in row['title'] for row in articles)
    report('native_'+args.market, format_only=args.format_only, sends=len(sent),
           reply_seconds=[round(item[1], 3) for item in sent], quote_count=len(refs[0]['quotes']),
           article_count=len((refs[0].get('news') or {}).get('articles', [])),
           selection_preserved=True, user_usage_unchanged=True, worker_idle=True)


asyncio.run(live() if args.live else public() if args.public else synthetic())
