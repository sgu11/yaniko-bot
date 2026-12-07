"""Oracle operator acceptance through installed Conversation -> worker -> native.
Drain relay first. Synthetic requests only; network send is mocked. No model
selection changes, retries, live history reads, or memory writes are requested.
Run --live (all five models), or --live --luna-only on the second stack.
"""
import asyncio
import argparse
import http.client
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
import re
import socket
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

parser = argparse.ArgumentParser()
parser.add_argument('--live', action='store_true')
parser.add_argument('--luna-only', action='store_true')
parser.add_argument('--search', action='store_true')
parser.add_argument('--conversation-style', action='store_true')
parser.add_argument('--paragraphs', action='store_true')
parser.add_argument('--profiles', nargs='+', choices=('luna','sol','sol-ultrafast','astra','deepseek','muse'))
args = parser.parse_args()
if not args.live or os.getuid() != 0:
    raise SystemExit('Oracle root operator --live required; drain relay first')
sys.path.insert(0, '/usr/local/libexec/yaniko-bot-discord')
import capabilities, generated_image, image_tasks, model_profiles
spec = importlib.util.spec_from_loader('persona_relay', SourceFileLoader(
    'persona_relay', '/usr/local/libexec/yaniko-bot-discord-relay'))
r = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = r
spec.loader.exec_module(r)
state = json.loads(subprocess.check_output([
    'python3', '/usr/local/libexec/yaniko-bot-discord-admin', 'status']))
assert state['ready'] and not state['accepting'] and not state['inflight'] and state['pending'] == 0

class Client(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(self.host)

async def idle():
    deadline = time.monotonic() + 60
    while True:
        c = Client(r.WORKER_SOCKET)
        c.request('GET', '/v1/status')
        v = json.loads(c.getresponse().read())
        c.close()
        if v.get('inflight') is False and v.get('stopping') is False:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError('worker did not become idle')
        await asyncio.sleep(.25)

async def main():
    await idle()
    before = await r.worker_model()
    profiles = tuple(args.profiles) if args.profiles else (('luna',) if args.luna_only or args.search else ('luna', 'sol', 'astra', 'deepseek', 'muse'))
    sender = {'discord_user_id': '10000000000000001', 'display_name': 'synthetic operator', 'is_bot': False}
    channel = SimpleNamespace(send=AsyncMock())
    for profile in profiles:
        conversation = r.Conversation()
        cases = (
            ('prose', '기억에 저장하지 마. 도구는 쓰지 말고 다음 자료만 한국어 세 문장으로 설명해줘. '
                      '가상 제품N은 3.0이다. 로그인이 개선됐다. 속도 측정치는 아직 없다.'),
            ('json', '기억에 저장하지 말고 도구 없이 JSON만 답해. label은 sample, count는 42, enabled는 false야.'),
        )
        if '--search' in sys.argv:
            cases = (('search', '오늘 미장 어떨거 같아?'),)
        if args.conversation_style:
            cases = (
                ('search', '메모리에 저장하지 마. Python 공식 문서에서 asyncio.TaskGroup이 어떤 기능인지 검색해서 설명해줘.'),
                ('sources', '방금 설명한 기능의 공식 출처 링크도 알려줘.'),
                ('json', '기억에 저장하지 말고 도구 없이 JSON만 답해. label은 sample, count는 42, enabled는 false야.'),
            )
        if args.paragraphs:
            cases = (
                ('market', '기억에 저장하지 마. 가상 장중 자료만 써서 시황을 설명해줘. '
                           '두 지수의 반전과 정오 등락률, 종목 체감, 업종 간 차이, 누가 샀고 팔았는지 모두 궁금해.'),
                ('one_paragraph', '같은 내용을 한 문단으로 다시 말해줘.'),
                ('json', '기억에 저장하지 말고 도구 없이 JSON만 답해. label은 sample, count는 42, enabled는 false야.'),
            )
        for kind, request in cases:
            since = time.time()
            totals = await r.fetch_worker_usage()
            assert totals['ok']
            start = time.monotonic()
            reference = None
            if kind == 'market':
                reference = {'analysis_profile': 'market', 'instruction': r.market_brief.ANALYSIS_INSTRUCTION,
                             'fixture': '오전에는 두 지수가 하락했다. 정오 코스피 +0.42%, 코스닥 +0.16%. '
                                        '두 시장 모두 하락 종목 우세. 조선주 강세, 통신주 약세. 외국인 순매수, 기관 순매도.'}
            text = await r.broker_query(conversation.query(request, sender, reference, fresh_reference=bool(reference)),
                                        origin='other', profile=profile)
            await idle()
            channel.send.reset_mock()
            await r.send_text(channel, text)
            assert channel.send.await_count == 1
            rendered = channel.send.await_args.args[0]
            if args.paragraphs:
                assert rendered == text
            if kind == 'json':
                try:
                    json.loads(rendered)
                except ValueError:
                    print(json.dumps({'profile':profile,'case':kind,'ok':False,'answer':rendered},ensure_ascii=False),flush=True)
                    raise
                assert json.loads(rendered) == {'label': 'sample', 'count': 42, 'enabled': False}
            elif kind == 'market':
                assert '\n\n' in rendered and all(term in rendered for term in
                    ('0.42', '0.16', '조선', '통신', '외국인', '기관')), rendered
            elif kind == 'one_paragraph':
                assert len(rendered.splitlines()) == 1 and '외국인' in rendered, rendered
            elif kind == 'sources':
                assert re.search(r'https://docs\.python\.org/', rendered), rendered
            elif kind == 'search':
                if args.conversation_style:
                    assert not re.search(r'https?://|^#{1,6}\s', rendered, re.M), rendered
                    assert len(rendered) <= 400, rendered
                    assert 'TaskGroup' in rendered, rendered
                assert not re.search(r'(?:보여|이었어|있어|같아|올랐어|줄었어|혼조였어)[.!?](?=\s|$)', rendered), rendered
                assert '냐' in rendered
                unit = 'yaniko-bot-discord-worker2.service' if 'worker2/' in r.WORKER_SOCKET else 'yaniko-bot-discord-worker.service'
                logs = subprocess.check_output(['journalctl', '-u', unit, '--since=@'+str(since), '-o', 'json', '--no-pager'], text=True)
                metrics = []
                for line in logs.splitlines():
                    try:
                        event = json.loads(json.loads(line)['MESSAGE'])
                    except (ValueError, KeyError):
                        continue
                    if event.get('category') == 'resident_turn':
                        metrics.append(event)
                assert len(metrics) == 1 and metrics[0]['tool_calls_completed'] >= 1
                assert metrics[0]['tool_calls_started'] == metrics[0]['tool_calls_completed']
                print(json.dumps({'native_search_metrics': metrics[0]}), flush=True)
            else:
                assert '3.0' in rendered and '로그인' in rendered and '속도' in rendered
                sentences = [s.strip() for s in re.split(r'(?<!\d)[.!?](?:\s|$)|[.!?](?!\d)(?:\s|$)', rendered.replace('*', '')) if s.strip()]
                assert len(sentences) == 3, rendered
                assert all(s.endswith('냐') for s in sentences), rendered
            after = await r.fetch_worker_usage()
            assert after['ok'] and after['totals'] == totals['totals']
            assert await r.worker_model() == before
            conversation.remember(request, text, sender)
            print(json.dumps({'profile': profile, 'case': kind, 'ok': True,
                              'seconds': round(time.monotonic()-start, 2), 'answer': rendered}, ensure_ascii=False), flush=True)
    await idle()
    if '--search' in sys.argv:
        print('PASS: native executed tools, final voice, operator usage excluded, unchanged selection, mocked final send')
    else:
        print('PASS: native persona, next-turn JSON, operator usage excluded, unchanged selection, mocked final send')

asyncio.run(main())
