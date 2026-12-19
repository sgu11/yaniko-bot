"""Synthetic Discord conversation regression cases. No private records or network."""
import asyncio
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import io
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

installed = '--installed' in sys.argv
root = Path('/usr/local/libexec/yaniko-bot-discord') if installed else Path(__file__).resolve().parents[1] / 'scripts/yaniko'
sys.path.insert(0, str(root))


def load(name):
    path = root / f'discord-{name}.py'
    if installed:
        path = Path('/srv/yaniko-bot/artifacts/discord-turn.py' if name == 'turn'
                    else '/usr/local/libexec/yaniko-bot-discord-' + name)
    spec = spec_from_loader(name, SourceFileLoader(name, str(path)))
    module = module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


relay, worker, runner = map(load, ('relay', 'worker', 'turn'))
sender = {'discord_user_id': '100001', 'display_name': '합성', 'is_bot': False}


async def conversations():
    broker = AsyncMock()
    app = relay.Relay(relay.Settings('synthetic', 100001, 100002, 100003), broker=broker)
    now = datetime.now(timezone.utc)
    app.started_at = now - timedelta(seconds=1)
    send = AsyncMock(return_value=NS(id=1000))

    async def ask(text, answer='확인했다냐.', user=100001):
        broker.return_value = answer
        message = NS(id=send.await_count + 1, guild=NS(id=100003), channel=NS(id=100002),
                     author=NS(id=user, bot=False), webhook_id=None, created_at=now,
                     mentions=[NS(id=100004)], content=f'<@100004> {text}', attachments=[])
        before = broker.await_count
        await app.handle(message, 100004, send)
        assert broker.await_count == before + 1
        return broker.await_args.args[0]

    with patch.object(relay, 'lookup_topic_facts', AsyncMock(return_value=None)):
        timeout_query = '합성 행사 일정 간단히 요약해줘'
        broker.side_effect = relay.BrokerError('model_timeout')
        await ask(timeout_query)
        assert '시간 안에' in send.await_args.args[1] and '다시 해봐' in send.await_args.args[1]
        broker.side_effect = None
        assert runner.quoted_json(await ask('다시 해봐'), relay.FOLLOWUP_SOURCE_MARKER) == timeout_query
        failed = relay.FailureReply('실패')
        await ask('서울에서 타이베이 항공권 가격 찾아줘', failed)
        dinner = await ask('오늘 저녁 뭐 먹을까?')
        assert relay.FOLLOWUP_SOURCE_MARKER not in dinner and '타이베이' not in dinner
        await ask('오늘 LCK 경기 있어?', failed)
        thanks = await ask('고마워')
        assert thanks.policy == 'standard' and relay.FOLLOWUP_SOURCE_MARKER not in thanks
        first = '가상 게임 서비스는 국내에 정식으로 나왔어?'
        await ask(first, failed)
        assert relay.FOLLOWUP_SOURCE_MARKER not in await ask('다시 해봐', user=100005)
        retry = await ask('다시 해봐')
        assert runner.quoted_json(retry, relay.FOLLOWUP_SOURCE_MARKER) == first
        assert retry.policy == 'complex'
        for question in ('세 모델의 가격 차이 알려줘', 'A와 B 중 가성비 좋은 모델은?',
                         'A 서비스와 B 서비스 이용료 차이', 'A에 비해 B가 얼마나 비싸?',
                         'A랑 B 중 성능이 더 좋은 쪽은?'):
            prompt = await ask(question)
            assert prompt.policy in ('comparison', 'complex') and '같은 기준' in prompt
            assert worker.valid_query({'query': prompt.body, 'policy': prompt.policy})
        assert not worker.valid_query({'query': '질문', 'policy': 'unknown'})
        echo = await ask('후기 셋 중 둘이 원글의 번역본과 재인용이면 다 동의한 거야?')
        assert '표본 수' in echo.body
        literal_review = await ask('이 후기 영어로 번역만 해줘')
        assert '표본 수' not in literal_review.body
        review = await ask('새 모델 실사용 평가 좀 더 모아서 요약해줘')
        assert review.policy == 'complex' and '재인용' in review.body
        assert (await ask('검색 없이 이 후기만 요약해줘')).policy == 'standard'
        assert (await ask('주어진 값만 써. A와 B의 가격 차이는?')).policy == 'standard'
        scene = await ask('만약 이모코가 마지막 빵을 가져간다면?')
        assert scene.policy == 'standard' and '상상 속 상황' in scene.body
        canon = await ask('그게 이모코가 등장한 원작 몇 화인지 찾아봐')
        assert '상상 속 상황' not in canon.body
        assert (await ask('너라면 A와 B 가격 비교하고 뭘 사?')).policy in ('complex', 'comparison')
        draft = 'A가 유리하다냐.\n\nA가 유리하다냐.\n\n[출처](https://example.org/a)'
        await ask('무엇이 유리해?', draft)
        assert send.await_args.args[1] == 'A가 유리하다냐.'
        await ask('출처 링크도 알려줘', draft)
        assert 'https://example.org/a' in send.await_args.args[1]
        literal = '{"url":"https://example.org/a"}'
        await ask('JSON만 줘', literal)
        assert send.await_args.args[1] == literal


def wire_and_evidence():
    prompt = relay.Conversation().query('다시 해봐', sender, reply_chain=[{'text': '가' * 14800}],
                                        followup_source='단가 10원으로 계산', complex_research=True)
    assert prompt.policy == 'complex' and relay.FOLLOWUP_SOURCE_MARKER in prompt.body
    assert runner.current_frame(prompt)[1]['user'] == '다시 해봐'
    conversation = relay.Conversation()
    chain = [{'text': '첫 기록'}, {'text': '직접 답장'}]
    def reply_body():
        return conversation.query('요약', sender, reply_chain=chain, topic_guidance='').body
    chain[0]['text'] += '가' * (relay.MAX_QUERY - len(reply_body()))
    assert len(reply_body()) == relay.MAX_QUERY
    assert runner.quoted_json(reply_body(), runner.REPLY_CHAIN_MARKER) == chain
    chain[0]['text'] += '가'
    assert runner.quoted_json(reply_body(), runner.REPLY_CHAIN_MARKER) == chain[-1:]
    chain = [{'text': str(i) + '📕"가' * 220} for i in range(64)]
    body = reply_body()
    kept = runner.quoted_json(body, runner.REPLY_CHAIN_MARKER)
    assert 1 < len(kept) < len(chain) and kept == chain[-len(kept):] and relay.fits_query(body)
    longer = body.replace(conversation.encode(kept), conversation.encode(chain[-len(kept)-1:]))
    assert not relay.fits_query(longer)
    for policy in ('standard', 'comparison', 'complex', 'quick', 'topic_from_quick'):
        turn = runner.TurnResult(io.BytesIO(), 1, time.monotonic())
        turn.research_policy = policy
        pages = [{'url': f'https://example.org/{n}', 'content': '가' * 1400} for n in range(6)]
        for batch in (pages[:4], pages[4:]):
            turn.remember_evidence('web_extract', {'results': batch}, {})
        turn.remember_evidence('web_search', {'success': True, 'data': {'web': [pages[0]]}}, {})
        rows = [json.loads(text) for text in turn.synthesis_evidence['web_extract']]
        assert len(rows) == 6 and turn.duplicate_sources == 1
        assert {row['url'] for row in rows} == {row['url'] for row in pages}
        assert all(len(row['content']) == 1300 for row in rows)
    messages = [{'role': 'tool', 'tool_call_id': str(i), 'content': '가' * 900} for i in range(2)]
    compact = runner.compact_repeated_tools(messages)
    assert compact[0] == messages[0] and len(compact[1]['content']) < 100
    assert compact[1]['tool_call_id'] == '1' and len(messages[1]['content']) == 900
    agent = NS(model=runner.DEEPSEEK_MODEL, _lab_default_max_iterations=8)
    review_turn = runner.TurnResult(io.BytesIO(), 1, time.monotonic())
    review_turn.agent = agent
    review_turn.research_policy = 'complex'
    review_turn.review_collection = True
    review_turn.web_outcomes = {'web_extract_ok': 1}
    messages = [{'role': 'system', 'content': 'policy'}]
    guided = review_turn.research_messages(messages, [{'name': 'web_search'}])
    assert '대표 사례' in guided[0]['content'] and messages[0]['content'] == 'policy'
    review_turn.review_collection = False
    assert '대표 사례' not in review_turn.research_messages(messages, [{'name': 'web_search'}])[0]['content']
    runner.configure_market_budget(agent, prompt.body, 'comparison')
    assert (agent.max_iterations, agent.run_budget_seconds) == (14, 180)
    runner.configure_market_budget(agent, '안녕', 'standard')
    assert (agent.max_iterations, agent.run_budget_seconds) == (8, 120)


asyncio.run(conversations())
wire_and_evidence()
print('Conversation routing, retry isolation, answer style, long context and recovery evidence passed')
