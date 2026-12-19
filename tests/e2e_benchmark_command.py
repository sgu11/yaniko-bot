"""Exercise message admission through final Discord send; stub only network I/O.
Run with Oracle's pinned Python, optionally --installed for deployed acceptance.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

installed = '--installed' in sys.argv
root = Path('/usr/local/libexec/yaniko-bot-discord') if installed else Path(__file__).resolve().parents[1] / 'scripts/yaniko'
sys.path.insert(0, str(root))
import benchmark_data, benchmark, capabilities, generated_image, image_tasks, naver_stock, operator_cards
source = Path('/usr/local/libexec/yaniko-bot-discord-relay') if installed else root / 'discord-relay.py'
spec = importlib.util.spec_from_file_location('bench_relay', source, loader=__import__('importlib.machinery', fromlist=['SourceFileLoader']).SourceFileLoader('bench_relay', str(source)))
relay = importlib.util.module_from_spec(spec);sys.modules[spec.name] = relay;spec.loader.exec_module(relay)
USER, CHANNEL, GUILD, BOT = range(10000000000000001, 10000000000000005)
UNAVAILABLE_MODELS = {
    'claude-opus-5-5', 'claude-sonnet-5-5', 'gemini-3.8-flash', 'gpt-5.6-luna',
    'gpt-5.6-sol', 'gpt-6-astra', 'gpt-6-sol', 'gpt-6.1-sol', 'gpt-6.1-sol-fast',
    'grok-4.6', 'minimax-m3.1-flash',
}
BOT_MODELS = {'deepseek-flash', 'deepseek-v4.1-flash-fast', 'gemini-4-helium', 'gpt-6.3-astra', 'muse-ember-1.1'}

async def main():
    broker = AsyncMock(side_effect=AssertionError('benchmark must not call a model'))
    app = relay.Relay(relay.Settings('synthetic', USER, CHANNEL, GUILD), broker=broker)
    app.inflight = True
    channel = NS(id=CHANNEL, send=AsyncMock(return_value=NS(id=999)))
    def message(text, **changes):
        values = dict(id=1, content=text, guild=NS(id=GUILD), channel=channel,
                      author=NS(id=USER, bot=False), webhook_id=None, mentions=[], attachments=[],
                      created_at=datetime.now(timezone.utc)+timedelta(seconds=1))
        values.update(changes);return NS(**values)
    for index, command in enumerate(['/bench', '/bench bot', '/bench ocr', '/bench unknown', '/bench bot extra', '/bench\tbot', '/bench fast', '/bench\tfast', '/bench fast extra', '/bench gemini', '/bench\tgemini', '/bench gemini extra']):
        channel.send.reset_mock()
        await app.handle(message(command, id=index+1), BOT, relay.send_text)
        channel.send.assert_awaited_once()
        text = channel.send.await_args.args[0]
        assert len(text.encode('utf-16-le')) // 2 <= 1900 and 'union' not in text.lower()
        assert not channel.send.await_args.kwargs['allowed_mentions'].everyone
        if command in ['/bench bot', '/bench ocr', '/bench\tbot']:
            assert '\n```\n+' in text and '\n| ' in text and '+\n```' in text
            assert all(word in text for word in ['모델','완료/시도','평균','p95','품질'])
            assert 'CPA' not in text and '09-' not in text and '경로' not in text
            option = command.split()[1]
            models = [line.split('|', 2)[1].strip() for line in text.splitlines() if line.startswith('| ')]
            assert models[1:] == sorted(models[1:], key=operator_cards.model_sort_key)
            for row in benchmark_data.DATA[option]:
                matches = [line for line in text.splitlines()
                           if line.startswith('| ' + row['model']) and line.split('|')[1].strip() == row['model']]
                assert len(matches) == 1
                mean = '—' if row['mean'] is None else f"{row['mean']:.2f}초"
                assert matches[0].split('|')[3].strip() == mean
            assert not (UNAVAILABLE_MODELS & set(models[1:]))
            if option == 'bot':
                assert len(models[1:]) == len(BOT_MODELS) and set(models[1:]) == BOT_MODELS
                assert benchmark.BOT_TITLE in text and '48' in text
                assert 'DeepSeek Fast·Ember·Helium 2026-12-19' in text and 'DeepSeek 2026-12-14' in text and 'Astra 2026-12-13' in text
                assert all(row['attempted'] == 48 for row in benchmark_data.DATA['bot'])
            else:
                assert len(models[1:]) == len(set(models[1:])) == 18
                assert 'muse-ember-1.1-free' in models[1:]
        elif command in ('/bench gemini', '/bench\tgemini'):
            assert text.count('```') == 4
            titles = ('일반 대화·맥락·검색 v1', '검증 OCR 텍스트 → 번역 JSON')
            for option, title in zip(('bot', 'ocr'), titles):
                block = text.split(title + '\n```\n', 1)[1].split('\n```', 1)[0]
                models = [line.split('|')[1].strip() for line in block.splitlines() if line.startswith('|')][1:]
                data = benchmark_data.LEGACY_GEMINI_BOT if option == 'bot' else benchmark_data.DATA[option]
                assert models == sorted((row['model'] for row in data
                                         if row['model'].rpartition('/')[2].startswith('gemini-')),
                                        key=lambda name: (name.rpartition('/')[2].casefold(), name.casefold(), name))
                assert set(models) == {'google/gemini-4-neon', 'google/gemini-4-carbon', 'google/gemini-4-argon',
                                       'google/gemini-4-hydrogen'}
        elif command in ('/bench fast', '/bench\tfast'):
            assert text.count('```') == 6
            assert 'gpt-6-sol' not in text and 'deepseek' not in text
            for title, entries in benchmark_data.FAST_DATA.items():
                block = text.split(title + '\n```\n', 1)[1].split('\n```', 1)[0]
                cells = [[cell.strip() for cell in line.split('|')[1:-1]]
                         for line in block.splitlines() if line.startswith('|')]
                assert cells[0] == ['요청 설정', '응답 등급', '완료/시도', '평균', 'p95']
                assert [row[0] for row in cells[1:]] == ['Sol 6.2 Ultrafast', 'Sol 6.2 Fast', 'Astra 6.3 Fast']
                assert cells[1:] == [[r['profile'], r['returned'], f"{r['completed']}/{r['attempted']}",
                                      f"{r['mean']:.2f}초", f"{r['p95']:.2f}초"] for r in entries]
            assert 'priority' in text and 'Fast 변화' not in text
        else:
            assert '/bench fast' in text and '/bench gemini' in text
            assert '/bench bot' in text and '/bench ocr' in text and 'gpt-6-sol' not in text
    for index, changes in enumerate([{'guild': NS(id=GUILD+99)}, {'channel': NS(id=CHANNEL+99)},
                                     {'author': NS(id=USER,bot=True)}, {'webhook_id': 123}]):
        channel.send.reset_mock()
        await app.handle(message('/bench gemini',id=100+index,**changes),BOT,relay.send_text)
        channel.send.assert_not_awaited()
    channel.send.reset_mock()
    thread = NS(id=CHANNEL+1,parent_id=CHANNEL,send=channel.send)
    await app.handle(message('/bench gemini',id=200,channel=thread),BOT,relay.send_text)
    channel.send.assert_awaited_once()
    broker.assert_not_awaited()
    assert app.fast_active == 0 and not app.pending
    print('PASS: help, bot, ocr, Fast tiers, Gemini, invalid options, busy, thread, admission and pinned Discord send boundary')

    from io import BytesIO
    import discord
    from PIL import Image
    model = AsyncMock(return_value='deepseek')
    usage = {'ok': True, 'totals': {
        'gpt-image-2.6-flare': {'requests': 4},
        'muse-ember-1.1': {'requests': 15, 'input': 2000000, 'cached': 1000000, 'output': 1000000},
        'deepseek-flash': {'requests': 2, 'input': 14000, 'cached': 2000, 'output': 4200},
    }}
    app = relay.Relay(relay.Settings('synthetic', USER, CHANNEL, GUILD), broker=broker,
                      usage=AsyncMock(return_value=usage), fx=AsyncMock(return_value={'ok': True, 'rate': 1400.0}),
                      model_control=model, image_model_control=AsyncMock(return_value='flare'))
    uploads = []
    allow = True
    channel.guild = NS(me=object())
    channel.permissions_for = lambda _: NS(attach_files=allow)

    async def upload(*args, **kwargs):
        file = kwargs.get('file')
        if file is not None:
            assert isinstance(file, discord.File)
            assert kwargs['reference'] == reference
            png = file.fp.read()
            with Image.open(BytesIO(png)) as picture:
                picture.load()
                assert picture.format == 'PNG' and picture.width == operator_cards.WIDTH
            uploads.append((file.filename, png))
        else:
            uploads.append(('text', args[0]))
        return NS(id=1000 + len(uploads))

    channel.send = upload
    reference = object()

    async def command(query, number):
        incoming = message(f'<@{BOT}> {query}', id=number+500, mentions=[NS(id=BOT)],
                           to_reference=lambda **_: reference)
        async def file_send(channel, png, **kwargs):
            return await relay.send_chart_file(channel, png, reply_source=incoming, **kwargs)
        await app.handle(incoming, BOT, relay.send_text, send_file=file_send)

    operator_cards._render_cached.cache_clear()
    for number, query in enumerate(['/bench', '/bench bot', '/bench bot', '/bench ocr', '/bench fast',
                                    '/bench gemini', '/status', '/status', '/usage', '/usage']):
        app.request_times.clear()
        await command(query, number)
    assert [name for name, _ in uploads] == ['bench.png'] * 6 + ['status.png'] * 2 + ['usage.png'] * 2
    assert uploads[1][1] == uploads[2][1] and uploads[6][1] == uploads[7][1] and uploads[8][1] == uploads[9][1]
    assert operator_cards._render_cached.cache_info().hits == 3
    model.return_value = 'ember'
    usage['totals']['deepseek-flash']['output'] = 5200
    for number, query in enumerate(['/status', '/usage'], start=10):
        app.request_times.clear()
        await command(query, number)
    assert uploads[10][1] != uploads[7][1] and uploads[11][1] != uploads[9][1]
    allow = False
    app.request_times.clear()
    await command('/bench bot', 12)
    assert uploads[-1][0] == 'text' and benchmark.BOT_TITLE in uploads[-1][1]
    allow = True
    app.request_times.clear()
    with patch.object(relay, 'render_card', side_effect=OSError('fixture font unavailable')):
        await command('/status', 13)
    assert uploads[-1][0] == 'text' and 'opencode-go/muse-ember-1.1`' in uploads[-1][1]
    await command('영상을 만들어줘', 14)
    assert uploads[-1][0] == 'text' and '영상 생성이 비활성화' in uploads[-1][1]
    assert capabilities.status_models() == ('deepseek/deepseek-flash', 'openai/gpt-image-2.6-flare',
                                            'google/gemini-4-helium', 'google/gemini-4-helium')
    assert not broker.await_count
    print('PASS: command PNGs, message references, cache hits and invalidation, permission and render fallback')

asyncio.run(main())
