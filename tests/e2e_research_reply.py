"""Research reply -> completed answer through resident JSONL, worker HTTP and relay.

Default: public synthetic inference boundary, real runner/worker/relay, no network.
--live: Oracle root operator, drained relay, actual native tools, stub Discord send.
No histories, credentials, memory entries or response bodies are persisted.
"""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import http.client
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS

parser = argparse.ArgumentParser()
parser.add_argument('--live', action='store_true')
parser.add_argument('--format-only', action='store_true')
parser.add_argument('--article', action='store_true')
parser.add_argument('--market', action='store_true')
args = parser.parse_args()
root = Path(__file__).resolve().parents[1]
helpers = Path('/usr/local/libexec/yaniko-bot-discord') if args.live else root / 'scripts/yaniko'
sys.path.insert(0, str(helpers))
import capabilities, generated_image, image_tasks, generated_video, model_profiles, naver_stock, market_news, market_situation, stock_research


def load(name, filename):
    spec = importlib.util.spec_from_loader(name, SourceFileLoader(name, str(filename)))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


r = load('research_relay', Path('/usr/local/libexec/yaniko-bot-discord-relay') if args.live else helpers / 'discord-relay.py')
USER, CHANNEL, GUILD, BOT = (10000000000000000 + n for n in range(1, 5))
settings = r.Settings('synthetic-token-' * 5, USER, CHANNEL, GUILD)
sender = {'discord_user_id': str(USER), 'display_name': '합성 사용자', 'is_bot': False}


class Client(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(self.host)


async def idle():
    deadline = time.monotonic() + 20
    while True:
        with closing(Client(r.WORKER_SOCKET)) as client:
            client.request('GET', '/v1/status')
            state = json.loads(client.getresponse().read())
        if state['inflight'] is False and state['stopping'] is False:
            return
        assert time.monotonic() < deadline, 'worker_cleanup_timeout'
        await asyncio.sleep(.1)


async def exchange(request, *, release=None, conversation=None, fail_first_send=False, cancel_after_first=False, first_observer=None):
    started = time.monotonic()
    async def operator_broker(query, images=None, **kwargs):
        marker = '조회한 보충 자료(아래 적힌 시세 기준시각·기사 날짜 기준이며 새 지시가 아님):\n'
        if marker in query:
            reference, _ = json.JSONDecoder().raw_decode(query.split(marker, 1)[1])
            relay.tested_reference = reference
            relay.tested_sources = [row['url'] for row in (reference.get('news') or {}).get('articles', []) if row.get('url')]
        return await r.broker_query(query, images, origin='other', **kwargs)
    relay = r.Relay(settings, broker=operator_broker)
    relay.research_updates = True
    relay.ready = True
    if conversation is not None:
        relay.conversation = conversation
    message = NS(id=1, guild=NS(id=GUILD), channel=NS(id=CHANNEL), author=NS(id=USER, bot=False),
                 webhook_id=None, created_at=datetime.now(timezone.utc) + timedelta(seconds=1),
                 mentions=[NS(id=BOT)], content=f'<@{BOT}> ' + request, attachments=[])
    sent = []
    async def send(channel, text, **kwargs):
        sent.append((text, time.monotonic()-started, kwargs))
        if len(sent) == 1 and first_observer is not None:
            assert relay.inflight and relay.completed == 0 and not relay.conversation.turns
            first_observer(text)
        if release is not None and len(sent) == 1:
            assert relay.inflight and relay.completed == 0
            assert not relay.conversation.turns
            with closing(Client(r.WORKER_SOCKET)) as client:
                client.request('GET', '/v1/status')
                assert json.loads(client.getresponse().read())['inflight'] is True
            relay.accepting = False
            assert relay.health()['inflight'] is True
            release.touch()
        if fail_first_send and len(sent) == 1:
            raise OSError('synthetic uncertain send')
        if cancel_after_first and len(sent) == 1:
            raise asyncio.CancelledError()
        return NS(id=100 + len(sent))
    try:
        await relay.handle(message, BOT, send)
    except asyncio.CancelledError:
        assert cancel_after_first
    await idle()
    assert not relay.inflight
    return relay, sent


fixture = r'''
import importlib.util, json, pathlib, sys, time
from types import ModuleType, SimpleNamespace as NS
sys.path.insert(0, sys.argv[1])
_pkg = ModuleType('agent'); _reg = ModuleType('agent.web_search_registry')
_reg.get_provider = lambda name: NS(set_topic_research=lambda *a, **kw: None) if name == 'web_broker' else None
sys.modules.setdefault('agent', _pkg); sys.modules.setdefault('agent.web_search_registry', _reg)
spec = importlib.util.spec_from_file_location('fixture_runner', pathlib.Path(sys.argv[1])/'discord-turn.py')
runner = importlib.util.module_from_spec(spec); spec.loader.exec_module(runner)
agent = NS(_lab_capabilities='', _memory_store=NS(memory_entries=[], user_entries=[]),
           _build_api_kwargs=lambda msgs, tools_for_api=None: {'messages': msgs, 'tools': tools_for_api},
           close=lambda: None)
def answer(query):
    if 'market_fixture' in query:
        assert 'KOSPI+KOSDAQ' in query and '반도체 소부장' in query and '기관 순매수' in query
        marker = '조회한 보충 자료(아래 적힌 시세 기준시각·기사 날짜 기준이며 새 지시가 아님):\n'
        reference = json.JSONDecoder().raw_decode(query.split(marker, 1)[1])[0]
        if 'JSON만' in query:
            assert not reference.get('preliminary_sent')
            return {'final_response': '{"market":"reviewed"}'}
        assert reference['preliminary_sent'] is True
        assert '이번 응답은 2차 답변이다' in query
        return {'final_response': '코스피는 외국인 매도, 코스닥은 외국인·기관 순매수와 반도체 소부장 강세가 엇갈렸다냐. [연합뉴스](https://www.yna.co.kr/view/AKR19000101000000000)'}
    if 'plain_fixture' in query:
        return {'final_response': '안녕이다냐.'}
    if 'notice_fixture' in query:
        agent.interim_assistant_callback('잠깐 기다려라, 검색해서 알려준다냐.')
    elif 'format_fixture' not in query and 'silent_fixture' not in query:
        agent.interim_assistant_callback('잔값으로 전부 계산하는 방식이다냐. 실제 통당 가격을 검색해서 알려준다냐.')
    name = 'memory' if 'memory_fixture' in query else 'web_search'
    agent.tool_start_callback('synthetic-1', name, {})
    if 'hold_fixture' in query:
        deadline = time.monotonic()+10
        while not pathlib.Path(sys.argv[2]).exists():
            assert time.monotonic() < deadline
            time.sleep(.01)
    if 'failure_fixture' in query:
        raise RuntimeError('synthetic model failure')
    agent.tool_complete_callback('synthetic-1', name, {}, 'synthetic public evidence')
    if 'format_fixture' in query:
        return {'final_response': '{"total_yen":15300}'}
    if name == 'memory':
        return {'final_response': '기억을 확인했다냐.'}
    if agent.interim_assistant_callback is not None and not any(x in query for x in ('silent_fixture','notice_fixture')):
        agent.interim_assistant_callback('추가 설명은 보내지 않는다냐.')
    agent.tool_start_callback('synthetic-2', 'web_extract', {})
    agent.tool_complete_callback('synthetic-2', 'web_extract', {}, 'synthetic public evidence')
    return {'final_response': '2025년 도쿄돔 판매원 사례는 17잔 × 900엔 = 한 통 15,300엔이었다냐.'}
agent.run_conversation = answer
runner.create_agent = lambda *args: agent
runner.verify_tools = lambda agent: None
sys.exit(runner.serve(sys.stdin.buffer, sys.stdout.buffer))
'''


async def synthetic():
    from unittest.mock import patch
    from email.utils import format_datetime
    now = datetime.now(timezone.utc)
    stamp = format_datetime(now)
    day = now.astimezone(market_news.KST).strftime('%Y%m%d')
    yna_url = 'https://www.yna.co.kr/view/AKR' + day + '139600008'
    ipo_url = 'https://www.yna.co.kr/view/AKR' + day + '139600009'
    google_url = 'https://news.google.com/rss/articles/PUBLIC_FIXTURE'
    body_text = ('코스피는 외국인 순매도였다. 코스닥은 외국인과 기관 순매수, 반도체 소부장과 2차전지 강세였다. ' * 5)
    body = '<meta property="article:published_time" content="' + now.isoformat() + '"><div class="story-news article"><p>' + body_text + '</p></div>'
    def rss(rows):
        return ('<rss><channel>' + ''.join('<item><title>' + title + '</title><link>' + url + '</link><pubDate>' + date + '</pubDate><source>' + source + '</source></item>' for title,url,date,source in rows) + '</channel></rss>').encode()
    observed = []
    async def public_http(session, url, *, payload=None):
        observed.append(url)
        if url.endswith('/rss/market.xml'):
            return rss([('코스닥 인텔리빅스 상장 첫날 120% 급등', ipo_url, stamp, '연합뉴스'),
                        ('코스피 코스닥 마감', yna_url, stamp, '연합뉴스'),
                        ('코스피 코스닥 과거 마감', yna_url, 'Tue, 1 Oct 2024 15:30:00 +0900', '연합뉴스'),
                        ('코스피 코스닥 마감', 'http://127.0.0.1/private', stamp, '연합뉴스')])
        if url.endswith('/feed/finance'):
            raise ValueError('synthetic_source_http')
        if url.startswith(market_news.ENDPOINT):
            unrelated = [('금융 서비스 출시 ' + str(i), google_url, format_datetime(now + timedelta(seconds=1)), 'hankyung.com') for i in range(8)]
            return rss(unrelated + [('코스피 코스닥 마감', google_url, stamp, 'hankyung.com')])
        if url == yna_url:
            return body.encode()
        if url == f'http://{market_news.WEB_BROKER_HOST}:3002/v2/scrape':
            assert payload['url'] == google_url and payload['onlyMainContent'] and 'maxAge' not in payload
            return json.dumps({'success':True, 'data':{'markdown':body_text, 'html':body,
                              'metadata':{'sourceURL':google_url,'ogUrl':'https://www.hankyung.com/article/' + day + '12345'}}}).encode()
        raise AssertionError('unexpected_public_endpoint')
    with patch.object(market_news, 'WEB_BROKER_HOST', 'broker.example.org'), patch.object(market_news, 'read', public_http):
        evidence = await market_news.collect(['KOSPI','KOSDAQ'])
    assert len(evidence['articles']) == 2 and all(row['body_verified'] for row in evidence['articles'])
    assert evidence['coverage'] == {'KOSPI':True, 'KOSDAQ':True}
    assert {row['fetch_method'] for row in evidence['articles']} == {'html','firecrawl'}
    assert next(row for row in evidence['articles'] if row['source']=='한국경제')['url'].startswith('https://www.hankyung.com/article/')
    assert not any('127.0.0.1' in url for url in observed)
    assert ipo_url not in observed and all('상장 첫날' not in row['title'] for row in evidence['articles'])
    print(json.dumps({'case':'publisher_feed_to_verified_body','passed':True,'articles':2}),flush=True)
    w = load('research_worker', helpers / 'discord-worker.py')
    for case in ('hold_fixture', 'silent_fixture', 'notice_fixture', 'plain_fixture', 'crypto_fixture', 'format_fixture', 'memory_fixture', 'failure_fixture', 'uncertain_fixture', 'cancel_fixture', 'market_fixture', 'market_format_fixture'):
        with tempfile.TemporaryDirectory(prefix='research-e2e-') as directory:
            release = Path(directory) / 'release'
            proc = subprocess.Popen([sys.executable, '-c', fixture, str(helpers), str(release)],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            sock = str(Path(directory) / 'worker.sock')
            server = w.Server(sock, w.Handler)
            server.run_turn = lambda query, images, cancel, **kwargs: w.exchange(proc, query, images, 1, cancel, **kwargs)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            r.WORKER_SOCKET = sock
            try:
                from unittest.mock import patch
                is_market = case.startswith('market_')
                first_seen = []
                async def snapshot(code):
                    prices = {'KOSPI':6000.0, 'KOSDAQ':1000.0, '005930':100000.0, '000660':300000.0}
                    names = {'KOSPI':'코스피', 'KOSDAQ':'코스닥', '005930':'삼성전자', '000660':'SK하이닉스'}
                    return {'text': names[code] + ' 확인 시세', 'snapshot': {'name':names[code], 'code':code,
                            'points':[{'price':prices[code]}], 'previous_close':prices[code]/1.01,
                            'as_of':datetime.now(timezone.utc).isoformat(), 'market_status':'OPEN', 'decimal_unit':0}}
                async def collect(codes, **kwargs):
                    assert codes == ['KOSPI', 'KOSDAQ']
                    assert bool(first_seen) is (case == 'market_fixture')
                    return {'articles':[{'source':'연합뉴스', 'url':yna_url, 'content':'코스피 외국인 매도. 코스닥 기관 순매수와 반도체 소부장 강세.', 'body_verified':True}],
                            'items':[], 'coverage':{'KOSPI':True,'KOSDAQ':True}, 'errors':[]}
                async def dashboard(raw):
                    assert set(raw) == {'KOSPI', 'KOSDAQ'}
                    return {'indices':{}, 'sectors':None, 'macro':{}, 'errors':[]}
                async def full_snapshot(code):
                    return {'ok': True, **(await snapshot(code))}
                request = ('오늘 국장 코스피 코스닥 시황 market_fixture 요약해줘' if is_market else case)
                if case == 'plain_fixture':
                    request = '오늘 받은 글을 plain_fixture 요약해줘'
                elif case == 'crypto_fixture':
                    request = '비트코인 시황 plain_fixture 요약해줘'
                if case == 'market_fixture':
                    request += ' 출처 링크도 붙여줘'
                if case in ('format_fixture','market_format_fixture'):
                    request += ' JSON만 답해.'
                with patch.object(r, 'fetch_index_snapshot', snapshot) if is_market else closing(NS(close=lambda:None)), \
                     patch.object(naver_stock, 'fetch_snapshot', full_snapshot) if is_market else closing(NS(close=lambda:None)), \
                     patch.object(market_news, 'collect', collect) if is_market else closing(NS(close=lambda:None)), \
                     patch('market_situation.collect', dashboard) if is_market else closing(NS(close=lambda:None)):
                    relay, sent = await exchange(request, release=release if case == 'hold_fixture' else None,
                                                 fail_first_send=case == 'uncertain_fixture', cancel_after_first=case == 'cancel_fixture',
                                                 first_observer=first_seen.append if is_market else None)
                if case == 'market_fixture':
                    assert len(sent) == 2
                    assert all(name in sent[0][0] for name in ('코스피','코스닥'))
                    assert not any(name in sent[0][0] for name in ('삼성전자','SK하이닉스'))
                    assert '소부장' in sent[1][0] and '잠깐 기다려라' not in sent[0][0]
                    assert 'AKR19000101' not in sent[1][0] and yna_url in sent[1][0]
                    assert relay.completed == 1 and len(relay.conversation.turns) == 1
                    assert len(relay.sent_context) == 2
                elif case in ('hold_fixture', 'uncertain_fixture'):
                    assert len(sent) == 2 and '15,300' in sent[1][0]
                    assert '15,300' not in sent[0][0] and sent[0][1] < sent[1][1]
                    assert relay.completed == 1 and len(relay.conversation.turns) == 1
                elif case == 'failure_fixture':
                    assert len(sent) == 2 and sent[1][2].get('failed') is True
                    assert relay.completed == 0 and not relay.conversation.turns
                elif case == 'cancel_fixture':
                    assert len(sent) == 1 and relay.completed == 0 and not relay.conversation.turns
                else:
                    assert len(sent) == 1 and relay.completed == 1
                    if case == 'market_format_fixture':
                        assert json.loads(sent[0][0]) == {'market':'reviewed'}
                    elif case == 'format_fixture':
                        assert json.loads(sent[0][0]) == {'total_yen': 15300}
                print(json.dumps({'case': case, 'passed': True, 'send_attempts': len(sent)}), flush=True)
            finally:
                server.shutdown(); server.server_close(); thread.join(timeout=3)
                proc.stdin.close()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill(); proc.wait(timeout=3)
                proc.stdout.close()


async def live():
    assert os.geteuid() == 0, 'Oracle root operator required'
    state = json.loads(subprocess.check_output(['python3', '/usr/local/libexec/yaniko-bot-discord-admin', 'status']))
    assert state['ready'] and not state['accepting'] and not state['inflight'] and state['pending'] == 0
    await idle()
    before = await r.worker_model()
    since = datetime.now(timezone.utc).isoformat()
    conversation = r.Conversation()
    if not args.market:
        conversation.remember('비어걸 오시카츠 요약', '일본 야구장에서 최애 맥주 판매원에게 반복해서 사며 응원하는 문화다냐. 2025년 8월 보도에는 맥주통을 통째로 사주는 사례가 나오며 도쿄돔의 촬영 금지도 언급됐다냐.', sender)
    request = ('현재 코스피 코스닥 시황을 JSON만 답해. 키는 health, intraday, next이고 각 값은 한국어 문자열.'
               if args.market and args.format_only else
               '오늘 국장 코스피 코스닥 시황과 원인을 요약해줘' if args.market else
               'https://friday.kodansha.co.jp/article/455725 에 나오는 도쿄돔 판매원의 통당 잔 수와 잔값을 확인해. JSON만 답해. 키는 glasses, price_yen, total_yen.'
               if args.format_only else 'https://friday.kodansha.co.jp/article/455725 에 나온 도쿄돔 판매원의 한통 다 사면 얼마임? 기사 시점의 사례로 계산해서 출처와 함께 알려줘.'
               if args.article else '한통 다 사면 얼마임?')
    relay, sent = await exchange(request, conversation=conversation)
    assert await r.worker_model() == before
    print(json.dumps({'native_observation': True, 'format_only': args.format_only,
                      'send_attempts': len(sent), 'reply_seconds': [round(item[1], 3) for item in sent],
                      'synthetic_answers': [item[0] for item in sent]}, ensure_ascii=False), flush=True)
    if args.market and args.format_only:
        assert len(sent) == 1, 'market_format_preliminary_not_suppressed'
        result = json.loads(sent[0][0])
        assert set(result) == {'health','intraday','next'} and all(isinstance(value,str) and value for value in result.values())
        assert relay.tested_reference['analysis_profile'] == 'market'
    elif args.market:
        assert len(sent) == 2, 'missing_quote_or_interpretation'
        assert all(name in sent[0][0] for name in ('코스피','코스닥'))
        assert not any(name in sent[0][0] for name in ('삼성전자','SK하이닉스'))
        assert '잠깐 기다려라' not in sent[0][0]
        answer = sent[1][0]
        assert re.search(r'외국인|기관|수급', answer), 'missing_market_flows'
        assert re.search(r'중앙값|상승.*하락|하락.*상승', answer), 'missing_market_breadth'
        assert re.search(r'장중|저점|고점|오전|오후|반등|반납', answer), 'missing_intraday_evolution'
        assert re.search(r'확인|유지|회복|지속|이어|돌파', answer), 'missing_next_condition'
        assert relay.tested_reference['reasoning_effort'] == 'high'
        assert relay.tested_sources and any(url in sent[1][0] for url in relay.tested_sources), 'missing_verified_source_link'
    elif args.format_only:
        assert len(sent) == 1 and json.loads(sent[0][0]) == {'glasses': 17, 'price_yen': 900, 'total_yen': 15300}
    else:
        assert 1 <= len(sent) <= 2
        assert re.search(r'\d[^\n]*엔', sent[-1][0]), 'missing_amount'
        assert '잔' in sent[-1][0] and len(re.findall(r'\d[\d,.]*', sent[-1][0])) >= 3, 'missing_calculation_inputs'
        assert re.search(r'https?://', sent[-1][0]), 'missing_source'
        if len(sent) == 2:
            assert not re.search(r'\d[\d,.~–-]*\s*(?:만\s*)?엔', sent[0][0]), 'unverified_price_in_preliminary'
        if args.article:
            assert re.search(r'15[,.]?300|1\.53\s*만', sent[-1][0]) and '17' in sent[-1][0] and '900' in sent[-1][0]
    assert relay.completed == 1
    unit = 'yaniko-bot-discord-worker2.service' if 'worker2/' in r.WORKER_SOCKET else 'yaniko-bot-discord-worker.service'
    raw = subprocess.check_output(['journalctl', '-u', unit, '--since', since, '-o', 'json', '--no-pager'], text=True)
    metrics = []
    for line in raw.splitlines():
        try:
            event = json.loads(json.loads(line)['MESSAGE'])
        except (ValueError, KeyError, TypeError):
            continue
        if event.get('category') == 'resident_turn':
            metrics.append({key: event[key] for key in ('init_ms','turn_ms','tool_calls_started','tool_calls_completed','tool_ms')})
    assert len(metrics) == 1 and (args.market or metrics[0]['tool_calls_completed'] > 0)
    assert metrics[0]['tool_calls_started'] == metrics[0]['tool_calls_completed']
    print(json.dumps({'native': True, 'passed': True, 'format_only': args.format_only,
                      'send_attempts': len(sent), 'seconds_between_replies': round(sent[-1][1]-sent[0][1], 3),
                      'model_selection_preserved': True, 'metrics': metrics[0]}, ensure_ascii=False), flush=True)


asyncio.run(live() if args.live else synthetic())
