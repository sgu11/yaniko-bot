"""Drive Discord commands through the relay with a synthetic send boundary."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
import importlib.util
from pathlib import Path
import re
import sys
import time
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

installed = '--installed' in sys.argv
root = (Path('/usr/local/libexec/yaniko-bot-discord') if installed else
        Path(__file__).resolve().parents[1] / 'scripts/yaniko')
sys.path.insert(0, str(root))
import discord_features
import naver_market
from model_profiles import DISCORD_PERSONAS
import topic_facts

source = Path('/usr/local/libexec/yaniko-bot-discord-relay') if installed else root / 'discord-relay.py'
spec = importlib.util.spec_from_loader('feature_relay', SourceFileLoader('feature_relay', str(source)))
relay = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = relay
spec.loader.exec_module(relay)
USER, CHANNEL, GUILD, BOT = range(10000000000000001, 10000000000000005)
MODELS = ('example/model-a', 'example/model-b')


def listings(rate):
    return {'data': [
        {'id': model, 'canonical_slug': model + '-2026',
         'pricing': {'prompt': rate, 'completion': '0.000004', 'request': '0.005'},
         'architecture': {'output_modalities': ['decisions']}, 'created': 1750000000,
         'benchmarks': {'artificial_analysis': {'decision_index': 54}}}
        for model in MODELS], 'total_count': 2}


async def main(directory):
    store = discord_features.DiscordFeatures(directory)
    broker = AsyncMock(return_value='합성 모델 답변')
    settings = relay.Settings('synthetic', USER, CHANNEL, GUILD)
    app = relay.Relay(settings, broker=broker)
    scope = f'{GUILD}/{CHANNEL}'
    app.bind_features(store, (GUILD, CHANNEL))
    channel = NS(id=CHANNEL, send=AsyncMock(return_value=NS(id=999)))
    thread = NS(id=CHANNEL + 1, parent_id=CHANNEL, send=channel.send)
    child = relay.Relay(settings, broker=broker)
    child.bind_features(store, (GUILD, thread.id))
    next_id = 200

    async def say(content, *, actor=USER, mention=False, where=channel, app=app):
        nonlocal next_id
        channel.send.reset_mock()
        next_id += 1
        message = NS(id=next_id, content=f'<@{BOT}> {content}' if mention else content,
                     guild=NS(id=GUILD), channel=where, author=NS(id=actor, bot=False),
                     webhook_id=None, mentions=[NS(id=BOT)] if mention else [], attachments=[],
                     created_at=datetime.now(timezone.utc) + timedelta(seconds=1))
        message.to_reference = lambda **kwargs: next_id
        await app.handle(message, BOT, app.sender(NS(id=BOT), message)[0])
        assert channel.send.await_count == 1, (content, channel.send.await_count)
        output = channel.send.await_args.args[0]
        assert not channel.send.await_args.kwargs['allowed_mentions'].everyone
        assert channel.send.await_args.kwargs['reference'] == next_id
        return output

    if not relay.MODEL_ADMIN_ID:
        relay.MODEL_ADMIN_ID = 10000000000000099
    with patch.object(topic_facts, 'get_json', AsyncMock(return_value=listings('0.000001'))) as read:
        assert '자동으로 기록' in await say('/research save')
        assert '합성 모델 답변' in await say('OpenRouter Decisions 모델 가격 비교', mention=True)
        assert read.await_args.args[0] == topic_facts.DECISIONS_CATALOG
        listed = await say('/research')
        note = re.search(r'`([0-9a-f]{10})`', listed)[1]
        assert all(value in listed for value in MODELS)
        with closing(store.connect()) as db:
            assert db.execute('SELECT COUNT(*) FROM research').fetchone()[0] == 0
        first = await say(f'/research show {note}')
        assert all(value in first for value in ('$1/$4', '별도 요금 (원단위) request=0.005', 'decision_index 54'))
        assert '해당 노트가 없습니다' in await say(f'/research show {note}', app=child, where=thread)
        assert '해당 노트가 없습니다' in await say(f'/research show {note}', actor=relay.MODEL_ADMIN_ID)
        assert '관리자만' in await say(f'/research forget {note}')

        read.return_value = listings('0.000002')
        restarted = relay.Relay(settings, broker=broker)
        restarted.bind_features(discord_features.DiscordFeatures(directory), (GUILD, CHANNEL))
        model_calls = broker.await_count
        updated = await say('아까 비교 다시 확인해줘', mention=True, app=restarted)
        assert all(value in updated for value in ('$2/$4', 'decision_index', 'request=0.005'))
        assert broker.await_count == model_calls
        assert 'v2' in await say(f'/research show {note}')
        assert '$1/$4' in await say(f'/research show {note} v1')
        read.return_value = None
        failed = await say(f'/research resume {note}')
        assert '이전 관측' in failed and 'v2' in failed and '$2/$4' in failed
        assert discord_features.DiscordFeatures(directory).get(scope, note, author=USER)[0] == 2
        assert '삭제했습니다' in await say(f'/research forget {note}', actor=relay.MODEL_ADMIN_ID)
        assert '해당 노트가 없습니다' in await say(f'/research show {note}')
        read.return_value = listings('0.000002')
        await say('OpenRouter example/model-a example/model-unlisted AA 가격 비교', mention=True)
        note, _, _ = store.latest(scope, USER, '비교')
        assert '`example/model-unlisted` · 버전·출시 미확인 · 요금 미확인' in await say(f'/research show {note}')

    status = {'page': {'name': 'GitHub'}, 'status': {'indicator': 'none'}}
    with patch.object(topic_facts, 'get_json', AsyncMock(return_value=status)) as source:
        assert '정상 운영' in await say('GitHub 서비스 상태', mention=True)
        status['status']['indicator'] = 'minor'
        assert '성능 저하' in await say('아까 조회 다시 확인해줘', mention=True)
        assert source.await_count == 2
        assert store.latest(scope, USER, '조회')[2]['plan']['type'] == 'service'

    async def asset(code):
        if code == 'DCBc1':
            return {'ok': False}
        return {'ok': True, 'snapshot': {'code': code, 'name': naver_market.instrument_label(code),
            'category': 'energy', 'current_price': 72.0, 'change': 1.5, 'change_percent': 2.13,
            'currency': '달러/배럴', 'kind': 'futures', 'decimal_unit': 2, 'delay_minutes': None,
            'month': '2026-12', 'as_of': datetime.now(timezone.utc).isoformat(), 'market_status': 'OPEN',
            'source_url': 'https://stock.naver.com/market/marketindex/energy'}}
    with patch.object(naver_market, 'fetch_snapshot', side_effect=asset):
        app.inflight = True
        before = broker.await_count
        quote = await say('유가 시황', mention=True)
        assert all(value in quote for value in ('WTI', '브렌트유', '72.00', '조회 누락 두바이유'))
        assert broker.await_count == before
        app.inflight = False
        note, version, snapshot = store.latest(scope, USER, '가격')
        assert version == 1 and snapshot['plan']['kind'] == 'market_assets'
        assert '브렌트유' in await say('아까 가격 다시 확인해줘', mention=True)
        assert store.get(scope, note, author=USER)[0] == 2
        assert naver_market.instrument_label('US10YT=RR') in await say('미국 국채 시황', mention=True)
        assert broker.await_count == before

    assert set(DISCORD_PERSONAS) == {'yaniko', 'dafeiyu'}
    assert 'yaniko' in await say('/character')
    assert '관리자만' in await say('/character dafeiyu')
    assert '전환했습니다' in await say('/character dafeiyu', actor=relay.MODEL_ADMIN_ID)
    assert discord_features.DiscordFeatures(directory).character(scope) == 'dafeiyu'
    assert 'yaniko' in await say('/character', app=child, where=thread)
    assert '합성 모델 답변' in await say('짧게 자기소개해줘', mention=True)
    assert broker.await_args.kwargs['persona'] == 'dafeiyu'
    assert '전환했습니다' in await say('/character yaniko', actor=relay.MODEL_ADMIN_ID)
    assert '합성 모델 답변' in await say('짧게 자기소개해줘', mention=True)
    assert 'persona' not in broker.await_args.kwargs
    print('PASS: automatic notes, restart resumption, public status, oil fast path, outage, scope and persona')


async def live_market(directory, query, expected):
    store = discord_features.DiscordFeatures(directory)
    sent = []
    model_calls = []

    async def broker(prompt, **kwargs):
        assert sent, 'the initial quote must arrive before the model is called'
        assert 'preliminary_sent' in prompt
        model_calls.append(kwargs)
        return '합성 분석 답변'

    settings = relay.Settings('synthetic', USER, CHANNEL, GUILD)
    app = relay.Relay(settings, broker=broker)
    app.bind_features(store, (GUILD, CHANNEL))
    now = datetime.now(timezone.utc)
    message = NS(id=1000, content=f'<@{BOT}> {query}', guild=NS(id=GUILD),
                 channel=NS(id=CHANNEL), author=NS(id=USER, bot=False), webhook_id=None,
                 mentions=[NS(id=BOT)], attachments=[], created_at=now)
    message.created_at = now + timedelta(seconds=1)
    started = time.monotonic()
    async def send(channel, text, **kwargs):
        sent.append((text, time.monotonic() - started))
        return NS(id=1001 + len(sent))
    await app.handle(message, BOT, send)
    assert sent and all(word in sent[0][0] for word in expected), (query, [word in sent[0][0] for word in expected] if sent else [])
    assert len(sent) == (1 if query == '유가 시황' else 2)
    assert len(model_calls) == len(sent) - 1 and sent[0][1] < 4.5
    saved = store.latest(f'{GUILD}/{CHANNEL}', USER, '조회')
    assert saved and saved[2]['plan']['kind'] in ('market_indices', 'market_assets')
    print(f'PASS: {query}, verified first quote in {sent[0][1]:.2f}s', flush=True)


async def live():
    with TemporaryDirectory() as us, TemporaryDirectory() as kr, TemporaryDirectory() as oil:
        await asyncio.gather(
            live_market(us, '미장 시황', ('S&P 500', '나스닥종합')),
            live_market(kr, '국장 시황', ('코스피', '코스닥')),
            live_market(oil, '유가 시황', ('WTI', '브렌트유')),
        )


if '--live-markets' in sys.argv:
    asyncio.run(live())
else:
    with TemporaryDirectory() as directory:
        asyncio.run(main(directory))
