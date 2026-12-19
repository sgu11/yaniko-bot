"""Synthetic gateway routing, server admission, and channel-context acceptance."""
import asyncio
from datetime import datetime, timedelta, timezone
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace as NS
from unittest.mock import patch

live = '--live' in sys.argv
installed = live or '--installed' in sys.argv
root = Path('/usr/local/libexec/yaniko-bot-discord') if installed else Path(__file__).resolve().parents[1] / 'scripts/yaniko'
sys.path.insert(0, str(root))
filename = Path('/usr/local/libexec/yaniko-bot-discord-gateway') if installed else root / 'discord-gateway.py'
spec = importlib.util.spec_from_loader('gateway_e2e', SourceFileLoader('gateway_e2e', str(filename)))
gateway = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = gateway
spec.loader.exec_module(gateway)
r = gateway.r
from discord_history import DiscordHistory, RETENTION_SECONDS, prune
G1, G2, G3 = 10000000000000001, 10000000000000002, 10000000000000003
C1, C2, C3, C4, THREAD = 10000000000000011, 10000000000000012, 10000000000000013, 10000000000000014, 10000000000000015
USER, BOT = 10000000000000021, 10000000000000022
observed = []
sent = []

async def broker(query, images=None, **kwargs):
    observed.append((r.worker_socket(), query))
    if live:
        return await r.broker_query(query, images, origin='other', **kwargs)
    return '완료'

class FakeRelay(r.Relay):
    def __init__(self, settings, **kwargs):
        super().__init__(settings, broker=broker, **kwargs)
    def sender(self, user, message):
        async def send(channel, text, **kwargs):
            sent.append((channel.id, str(text)))
            return NS(id=1000 + len(sent))
        return send, None, None, None

def message(guild, channel, text, ident, parent=None):
    return NS(id=ident, guild=NS(id=guild), channel=NS(id=channel, parent_id=parent),
              author=NS(id=USER, bot=False, display_name='합성 사용자'), webhook_id=None,
              created_at=datetime.now(timezone.utc) + timedelta(seconds=1),
              mentions=[NS(id=BOT)], content=f'<@{BOT}> {text}', attachments=[])

async def contextual_reply(app, text, ident):
    event = message(G3, C4, text, ident)
    parent = message(G3, C4, '', ident - 1)
    parent.author.id = USER + 1
    parent.content = '책 읽는 고양이가 도서관장이 됐다.'
    parent.attachments = [NS()]
    older = message(G3, C4, '도서관의 첫 번째 규칙', ident - 2)
    oldest = message(G3, C4, '도서관이 문을 열었다', ident - 3)
    older.reference = NS(channel_id=C4, message_id=oldest.id, resolved=oldest)
    foreign = message(G3, C4 + 1, '다른 채널에서 온 내용', older.id)
    parent.reference = NS(channel_id=C4, message_id=older.id, resolved=foreign)
    event.reference = NS(channel_id=C4, message_id=parent.id, resolved=parent)
    fetched = []
    async def fetch(identifier):
        fetched.append(identifier)
        assert identifier == older.id
        return older
    event.channel.fetch_message = fetch
    await app.handle(event, BOT, None)
    assert observed[-1][0] == gateway.worker_path(3)
    prompt = observed[-1][1]
    assert parent.content in prompt and r.DEFAULT_IMAGE_INSTRUCTION not in prompt
    assert fetched == [older.id] and foreign.content not in prompt
    assert prompt.index(oldest.content) < prompt.index(older.content) < prompt.index(parent.content)
    assert str(USER + 1) in prompt and str(USER) in prompt
    assert r.topic_action(text or r.CONTEXT_MENTION) in prompt
    assert sent[-1][0] == C4


async def delayed_recovery(app):
    started, release = asyncio.Event(), asyncio.Event()
    permissions = NS(view_channel=True, send_messages=True, attach_files=True,
                     add_reactions=True, read_message_history=True)
    channels = {}
    calls = []
    async def replay(channel, bot_id, user):
        calls.append((channel.id, r.worker_socket()))
        if channel.id == C1 and not release.is_set():
            started.set()
            await release.wait()
        return True
    for (guild, identifier), (_, relay) in app.routes.items():
        relay.ready = False
        relay.replay_missed = replay
        channels[identifier] = NS(id=identifier, guild=NS(id=guild, me=object()),
                                  permissions_for=lambda _: permissions)
    task = asyncio.create_task(app.refresh(NS(id=BOT), channels.get, NS))
    await asyncio.wait_for(started.wait(), 2)
    assert app.health()['ready'] and app.health()['fast_active'] > 0
    assert (C2, gateway.worker_path(2)) in calls
    await app.handle(message(G2,C2,'다른 서버의 새 질문',90), BOT, None)
    assert sent[-1][0] == C2
    await app.refresh(NS(id=BOT), channels.get, NS)
    for pool in app.groups.values():
        pool.accepting = False
    release.set()
    await task
    assert not app.routes[(G1, C3)][1].catchup_done
    assert (C3, gateway.worker_path(1)) not in calls
    for pool in app.groups.values():
        pool.accepting = True
    await app.recover(NS(id=BOT), channels.get, NS)
    assert len(calls) == len(channels) and app.health()['fast_active'] == 0


async def interrupted_replay():
    from unittest.mock import AsyncMock, patch

    relay = FakeRelay(r.Settings('synthetic', USER, C1, G1))
    relay.ready = True
    events = [message(G1, C1, '이전 질문', identifier) for identifier in range(200, 204)]
    events[0].reactions = [NS(emoji=r.PROCESSING_REACTION, me=True)]
    channel = events[0].channel
    scans = 0
    handled = []

    async def history(**kwargs):
        nonlocal scans
        scans += 1
        if scans == 1:
            raise OSError('synthetic history failure')
        for event in events:
            yield event

    async def handle(event, *args, **kwargs):
        handled.append(event.id)
        relay.seen.append(event.id)
        if len(handled) == 1:
            relay.accepting = False

    channel.history = history
    relay.handle = handle
    with patch.object(r, 'send_text', new_callable=AsyncMock) as notice:
        assert not await relay.replay_missed(channel, BOT, None)
        notice.assert_not_awaited()
        assert not await relay.replay_missed(channel, BOT, None)
        assert handled == [201]
        relay.accepting = True
        assert await relay.replay_missed(channel, BOT, None)
        assert handled == [201, 202, 203]
        notice.assert_awaited_once()


async def forum_thread(app):
    class Text(NS):
        pass

    class Forum(NS):
        pass

    async def recovered(channel, *_):
        assert isinstance(channel, Text)
        return True

    permissions = NS(view_channel=True, send_messages=True, send_messages_in_threads=True,
                     attach_files=True, add_reactions=True, read_message_history=True)
    channels = {}
    for (guild, identifier), (_, relay) in app.routes.items():
        relay.replay_missed = recovered
        kind = Forum if identifier == C3 else Text
        channel_permissions = NS(**vars(permissions))
        channel_permissions.send_messages = kind is Text
        channels[identifier] = kind(id=identifier, guild=NS(id=guild, me=object()),
                                    permissions_for=lambda _, value=channel_permissions: value)
    await app.refresh(NS(id=BOT), channels.get, Text, Forum)
    assert app.health()['ready'] and not app.routes[G1, C3][1].catchup_done

    event = message(G1, THREAD, 'A, B, C가 똑같이 나눌 때 C가 A에게 보낼 금액을 숫자만 써줘.', 30, C3)
    paid_a = message(G1, THREAD, '', 24, C3)
    paid_a.content = 'A가 공동 비용 18000원을 냈다.'
    paid_a.author.display_name = 'A'
    paid_b = message(G1, THREAD, '', 25, C3)
    paid_b.content = 'B가 공동 비용 9000원을 냈다.'
    paid_b.author.id += 1
    paid_b.author.display_name = 'B'
    museum = message(G1, THREAD, '', 26, C3)
    museum.content = '다음으로 찾을 장소는 일본 도쿄 국립과학박물관이다.'
    foreign = message(G1, C1, '', 27)
    foreign.content = '다른 채널의 전용 문장'
    worker = message(G1, THREAD, '', 28, C3)
    worker.author.bot = True
    worker.content = '봇의 기록'
    later = message(G1, THREAD, '', 35, C3)
    later.content = '질문 이후의 문장'
    for item in (paid_a, paid_b, museum, foreign, worker, later):
        item.is_system = lambda: False
    requests = []

    async def history(*, limit, before, oldest_first):
        assert limit == r.THREAD_HISTORY_LIMIT and not oldest_first
        requests.append(before.id)
        for item in (later, worker, foreign, museum, paid_b, paid_a):
            yield item

    event.channel.history = history
    chatter = message(G1, THREAD, '', 29, C3)
    chatter.channel = event.channel
    chatter.mentions = []
    await app.handle(chatter, BOT, None)
    await app.handle(message(G1, THREAD + 1, '미등록 스레드', 29, C4), BOT, None)
    assert not requests and not observed and not sent
    await app.handle(event, BOT, None)
    assert requests == [event.id] and sent[-1][0] == THREAD and observed[-1][0] == gateway.worker_path(1)
    prompt = observed[-1][1]
    assert prompt.index(paid_a.content) < prompt.index(paid_b.content)
    assert '"display_name":"B"' in prompt and '"posted_kst":' in prompt
    assert all(item.content not in prompt for item in (foreign, worker, later))
    if live:
        assert '9000' in sent[-1][1].replace(',', '') or '9천' in sent[-1][1]

    search = message(G1, THREAD, '스레드에서 찾기로 한 장소의 공식 웹사이트를 검색해서 주소만 알려줘.', 31, C3)
    search.channel = event.channel
    search.reference = NS(channel_id=THREAD, message_id=999, resolved=NS(author=NS(id=BOT)))
    search.mentions = []
    search.content = search.content.split(' ', 1)[1]

    async def fetch_reply(identifier):
        assert identifier == search.reference.message_id
        return NS(id=identifier, channel=search.channel, content='다음 질문을 해도 된다냐.',
                  author=NS(id=BOT, bot=True), attachments=[])

    search.channel.fetch_message = fetch_reply
    await app.handle(search, BOT, None)
    assert requests == [event.id, search.id] and museum.content in observed[-1][1] and sent[-1][0] == THREAD
    if live:
        assert 'kahaku.go.jp' in sent[-1][1].lower()

    if not live:
        async def unavailable(**_):
            raise OSError('synthetic history failure')
            yield

        event.channel.history = unavailable
        retry = message(G1, THREAD, '스레드 내용을 요약해줘.', 32, C3)
        retry.channel = event.channel
        await app.handle(retry, BOT, None)
        assert '"unavailable":true' in observed[-1][1] and sent[-1][0] == THREAD
    print('Forum readiness, invocation, scoped history, reply and research passed')


async def maintenance(a, b, routes):
    with tempfile.TemporaryDirectory() as folder:
        def load():
            store = gateway.DiscordFeatures(folder)
            app = gateway.Gateway(a, b, routes, relay_factory=FakeRelay, features=store)
            for _, relay in app.routes.values():
                relay.ready = relay.catchup_done = True
            return app

        user = NS(id=BOT)
        app = load()
        pool = app.groups[G1, 1]
        pool.accepting = False
        items = [message(G1, C1, '첫 번째 대기 질문', 601), message(G1, THREAD, '두 번째 대기 질문', 602, C3)]
        async def fetch(identifier):
            return items[identifier - 601]
        channels = {event.channel.id: NS(fetch_message=fetch) for event in items}
        for event in [*items, items[0]]:
            await app.handle(event, BOT, user)
        assert [text for _, text in sent] == [r.MAINTENANCE_NOTICE] * 2
        assert not observed and not app.health()['pending'] and not app.health()['fast_active']
        assert app.features.deferred_questions() == [(1, C1, 601), (1, THREAD, 602)]
        app = load()
        for item in items:
            item.created_at -= timedelta(minutes=15)
        await app.recover(user, {}.get, NS)
        assert app.retry_deferred and not observed
        await asyncio.gather(*(app.recover(user, channels.get, NS) for _ in range(2)))
        assert not app.features.deferred_questions()
        assert len(observed) == 2 and '첫 번째' in observed[0][1] and '두 번째' in observed[1][1]
        assert all(socket == gateway.worker_path(1) for socket, _ in observed)
        await app.recover(user, channels.get, NS)
        assert len(observed) == 2
        pool = app.groups[G1, 1]
        pool.accepting = False
        third = message(G1, C1, '재개 질문', 603)
        items.append(third)
        await app.handle(third, BOT, user)
        pool.accepting = True
        await app.recover(user, channels.get, NS)
        assert len(observed) == 3 and '재개 질문' in observed[-1][1]
        assert not app.features.deferred_questions()
        pool.accepting = False
        for number in range(604, 609):
            event = message(G1, C1, '복구 검증', number)
            items.append(event)
            await app.handle(event, BOT, user)
        items[5].edited_at = datetime.now(timezone.utc)
        items[6].reactions = [NS(me=True, emoji=r.SUCCESS_REACTION)]
        async def changed(identifier):
            if identifier in (604, 605):
                exc = OSError()
                exc.status = 403 if identifier == 604 else 404
                raise exc
            return await fetch(identifier)
        channels[C1].fetch_message = changed
        pool.accepting = True
        await app.recover(user, channels.get, NS)
        assert len(observed) == 4 and '복구 검증' in observed[-1][1]
        assert not app.features.deferred_questions()
        print('PASS maintenance queue, restart, resume, retry, FIFO, threads, deduplication and access changes')


async def main():
    a = r.Settings('synthetic', USER, C1, G1)
    b = r.Settings('synthetic', USER, C2, G2)
    routes = [{'guild_id':str(G1),'channel_id':str(C3),'stack':1},
              {'guild_id':str(G3),'channel_id':str(C4),'stack':3}]
    if '--maintenance' in sys.argv:
        await maintenance(a, b, routes)
        return
    if not installed:
        saved = os.environ.get('HERMES_DISCORD_STACK')
        try:
            for value in ('3', '64', '65', '03', 'x'):
                os.environ['HERMES_DISCORD_STACK'] = value
                worker_spec = importlib.util.spec_from_file_location('gateway_worker_probe', root / 'discord-worker.py')
                worker = importlib.util.module_from_spec(worker_spec)
                if value in ('3', '64'):
                    worker_spec.loader.exec_module(worker)
                    assert worker.MEMORY_NAME == 'discord-memory-' + value
                    assert worker.CONTAINER == 'yaniko-bot-discord-turn-' + value
                    assert 'HERMES_DISCORD_MEMORY_NAME=discord-memory-' + value in worker.launch_args('f' * 32)
                else:
                    try:
                        worker_spec.loader.exec_module(worker)
                    except ValueError:
                        continue
                    raise AssertionError('invalid stack accepted')
        finally:
            if saved is None:
                os.environ.pop('HERMES_DISCORD_STACK', None)
            else:
                os.environ['HERMES_DISCORD_STACK'] = saved
    app = gateway.Gateway(a, b, routes, relay_factory=FakeRelay)
    if '--forum-thread' in sys.argv:
        await forum_thread(app)
        return
    for _, obj in app.routes.values():
        obj.ready = True
    if '--dm' in sys.argv:
        dm_users = [{'user_id': str(USER), 'stack': 4},
                    {'user_id': str(USER + 1), 'stack': 5}]
        app = gateway.Gateway(a, b, routes, dm_users, relay_factory=FakeRelay)
        app.dm_ready = True
        def dm(author, channel, kind, ident, query):
            event = message(None, channel, query, ident)
            event.guild = None
            event.channel.type = NS(name=kind)
            event.author.id = author
            event.mentions = []
            event.content = query
            return event

        await app.handle(dm(USER + 2, C1 + 20, 'private', 1, '안녕'), BOT, None)
        await app.handle(dm(USER, C1 + 20, 'group', 2, '안녕'), BOT, None)
        assert not observed and not app.contexts.get((None, USER))
        await app.handle(dm(USER, C1 + 20, 'private', 3, '안녕'), BOT, None)
        assert observed[-1][0] == gateway.worker_path(4) and sent[-1][0] == C1 + 20
        if not live:
            await app.handle(dm(USER + 1, C2 + 20, 'private', 4, '안녕하세요'), BOT, None)
            assert observed[-1][0] == gateway.worker_path(5)
            assert '안녕' == app.contexts[None, USER].conversation.turns[-1]['user']
            assert '안녕하세요' == app.contexts[None, USER + 1].conversation.turns[-1]['user']
        assert not app.routes[G1, C1][1].conversation.turns
        print('DM admission, unmentioned request, reply and isolated worker passed')
        return
    if '--weather-followup' in sys.argv:
        async def check(text, identifier, expected=None, author=USER):
            event = message(G1, C1, text, identifier)
            event.author.id = author
            await app.handle(event, BOT, None)
            prompt = observed[-1][1]
            if expected is None:
                assert '"requested_scope":' not in prompt
            else:
                assert f'"requested_scope":"{expected}"' in prompt
        await check('부산 해운대구 오늘 날씨', 1)
        await check('내일은?', 2, author=USER + 1)
        await check('내일은?', 3, '내일 부산 해운대구 날씨')
        await check('시간대별로', 4, '내일 부산 해운대구 날씨 시간대별 예보')
        await check('간단한 인사', 5)
        await check('그렇게 해줘', 6)
        await check('서울 강남구 오늘 날씨', 7)
        latest = app.routes[G1, C1][1].conversation.turns[-1]
        latest['weather_context'] = (latest['weather_context'][0], latest['weather_context'][1] - 1801)
        await check('어, 그렇게 해줘', 8)
        print('gateway weather: date, detail, requester isolation, topic change, and age passed')
        return
    if '--history' in sys.argv:
        history_path = '/var/lib/yaniko-bot-discord-history'
        stt_path = '/var/lib/yaniko-bot-discord2-stt'
        for paths in (f'{history_path}:{stt_path}', f'{stt_path}:{history_path}'):
            with (patch.dict(os.environ, {'STATE_DIRECTORY': paths}),
                  patch.object(r, 'STT_CHANNEL_ID', C2),
                  patch.object(r, 'SonioxStt') as soniox):
                gateway.Gateway(a, b, routes, relay_factory=FakeRelay)
                soniox.assert_called_once_with(directory=stt_path)
                assert gateway.managed_state_directory(gateway.HISTORY_STATE_DIRECTORY) == history_path
        with tempfile.TemporaryDirectory(prefix='hermes-discord-history-') as folder:
            history_dir = Path(folder)
            started = int(datetime.now(timezone.utc).timestamp())
            history = DiscordHistory(history_dir, C1, started)
            app.set_history(C1, history)
            before_scope = message(G1, C1, '수집 시작 전 합성 질문', 99)
            before_scope.created_at = datetime.fromtimestamp(started - 1, timezone.utc)
            assert history.begin(before_scope) is None
            captured = message(G1, C1, '보관 검증용 질문', 100)
            await app.handle(captured, BOT, None)
            await app.handle(message(G1, C3, '같은 서버의 다른 채널', 101), BOT, None)
            await app.handle(message(G2, C2, '다른 서버의 채널', 102), BOT, None)
            await app.handle(message(G1, THREAD, '하위 스레드', 103, C1), BOT, None)
            ignored = message(G1, C1, '봇 호출이 없는 일반 대화', 104)
            ignored.content = '봇 호출이 없는 일반 대화'
            ignored.mentions = []
            await app.handle(ignored, BOT, None)
            files = list(history_dir.iterdir())
            assert len(files) == 1 and stat.S_IMODE(files[0].stat().st_mode) == 0o600
            record = json.loads(files[0].read_text())
            assert record['input'] == captured.content and record['outputs'] == ['완료']
            assert record['expires_at'] - record['received_at'] == RETENTION_SECONDS

            async def send_failed(*args, **kwargs):
                raise OSError('synthetic failed send')

            app.routes[G1, C1][1].sender = lambda *_: (send_failed, None, None, None)
            await app.handle(message(G1, C1, '전송 실패 검증용 질문', 105), BOT, None)
            records = [json.loads(f.read_text()) for f in history_dir.iterdir()]
            outputs = {row['input']: row['outputs'] for row in records}
            assert len(records) == 2 and outputs['<@' + str(BOT) + '> 전송 실패 검증용 질문'] == []
            relay = app.routes[G1, C1][1]

            async def chart(*args, **kwargs):
                return {'ok': True, 'png': b'chart fixture', 'text': ''}

            async def send_chart(channel, png, *, caption=None):
                assert (png, caption) == (b'chart fixture', None)
                return NS(id=2000, content='')

            relay.stocks = chart
            relay.sender = lambda *_: (send_failed, send_chart, None, None)
            chart_message = message(G1, C1, '$005930', 106)
            chart_message.content = '$005930'
            chart_message.created_at = datetime.now(timezone.utc)
            await app.handle(chart_message, BOT, None)
            records = [json.loads(f.read_text()) for f in history_dir.iterdir()]
            chart_record = next(row for row in records if row['input'] == '$005930')
            assert chart_record['outputs'] == [] and chart_record['output_attachments'] == ['chart']
            assert all('output_attachments' not in row for row in records if row is not chart_record)

            with patch('discord_history.time.time', return_value=record['expires_at'] - 1):
                prune(history_dir)
                assert files[0].exists()
            with patch('discord_history.time.time', return_value=record['expires_at'] + 60):
                prune(history_dir)
                assert not list(history_dir.iterdir())
        print('gateway history: exact channel, confirmed text and chart, failed send and expiry passed')
        return
    if '--control' in sys.argv:
        assert os.getuid() == 0 and sys.platform.startswith('linux')
        with tempfile.TemporaryDirectory(prefix='hermes-gateway-control-') as folder:
            os.chmod(folder, 0o755)
            address = folder + '/control.sock'
            resumed = asyncio.Event()
            async def recover():
                resumed.set()
            async def handler(reader, writer):
                await app.control(reader, writer, recover)
            server = await asyncio.start_unix_server(handler, path=address)
            os.chmod(address, 0o666)
            async def control(command):
                reader, writer = await asyncio.open_unix_connection(address)
                writer.write(command + b'\n')
                await writer.drain()
                result = await reader.readline()
                writer.close()
                await writer.wait_closed()
                return json.loads(result)
            assert not (await control(b'quiesce'))['accepting']
            assert all(not pool.accepting for pool in app.groups.values())
            child = await asyncio.create_subprocess_exec(
                'sudo', '-u', 'nobody', sys.executable, '-c',
                'import socket,sys; s=socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); s.sendall(b"resume\\n");\ntry: print(len(s.recv(1024)))\nexcept ConnectionResetError: print(0)',
                address, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, _ = await child.communicate()
            assert child.returncode == 0 and stdout.strip() == b'0'
            assert not (await control(b'status'))['accepting']
            assert not resumed.is_set()
            assert (await control(b'resume'))['accepting']
            await asyncio.wait_for(resumed.wait(), 2)
            server.close()
            await server.wait_closed()
        print('gateway control: root drain/resume and non-root denial passed')
        return
    if live:
        assert os.getuid() == 0
        state = json.loads(subprocess.check_output(['python3', '/usr/local/libexec/yaniko-bot-discord-admin', 'status']))
        assert state['ready'] and not state['accepting'] and not state['inflight'] and state['pending'] == 0
        async def worker_state(stack):
            token = r._worker_socket.set(gateway.worker_path(stack))
            try:
                await r.wait_worker_idle()
                return await r.worker_model(), await r.fetch_worker_usage()
            finally:
                r._worker_socket.reset(token)
        stacks = list(map(int, subprocess.check_output(['/usr/local/sbin/yaniko-bot', 'worker-stacks'], text=True).split()))
        before = [await worker_state(n) for n in stacks]
        assert all(row[1]['ok'] for row in before)
        query = '합성 연결 검사다. 17+25의 결과 숫자만 답하고 기억에 저장하지 마.'
        await asyncio.gather(app.handle(message(G1,C1,query,1),BOT,None),
                             app.handle(message(G2,C2,query,2),BOT,None))
        assert all('42' in row[1] for row in sent)
        if 3 in stacks:
            await contextual_reply(app, '한 줄 농담 해줘', 30)
        after = [await worker_state(n) for n in stacks]
        assert len(sent) == 2 + int(3 in stacks)
        assert before == after
        assert sorted(row[0] for row in observed) == sorted(gateway.worker_path(n) for n in ([1,2,3] if 3 in stacks else [1,2]))
        await interrupted_replay()
        print('installed gateway: native routed workers replied; selections and user usage unchanged')
        return
    assert app.routes[(G1,C1)][1].admission is app.routes[(G1,C3)][1].admission
    assert app.routes[(G1,C1)][1].admission is not app.routes[(G2,C2)][1].admission
    await app.handle(message(G1,C1,'가나다 첫 질문',1),BOT,None)
    await app.handle(message(G1,C3,'마바사 두 번째 질문',2),BOT,None)
    await app.handle(message(G2,C2,'아자차 다른 서버',3),BOT,None)
    await app.handle(message(G3,C4,'카타파 새 서버',4),BOT,None)
    await app.handle(message(G1,THREAD,'하위 스레드',5,C1),BOT,None)
    assert len(observed)==5 and len(sent)==5
    assert [row[0] for row in observed] == [gateway.worker_path(n) for n in (1,1,2,3,1)]
    assert '가나다 첫 질문' not in observed[1][1]
    assert '가나다 첫 질문' not in observed[4][1]
    assert '마바사 두 번째 질문' not in observed[2][1]
    assert app.health()['ready'] and app.health()['pending']==0
    await app.handle(message(G2,C1,'허용되지 않은 조합',6),BOT,None)
    assert len(observed)==5
    first = app.routes[(G1,C1)][1]
    second = app.routes[(G1,C3)][1]
    promoted = asyncio.Event()
    async def queued_turn():
        async with second.model_slot(USER + 1):
            promoted.set()
    async with first.model_slot(USER):
        assert second.inflight
        assert app.health()['inflight']
        pending = asyncio.create_task(queued_turn())
        await asyncio.sleep(0)
        assert len(second.pending) == 1 and not promoted.is_set()
    await pending
    assert promoted.is_set()
    assert not second.inflight
    for query, expected in [('최신 버전 변경점', '릴리스 노트'), ('경기 결과', '리그'),
                            ('개봉일', '배급사'), ('장애 현황', '상태 페이지')]:
        assert expected in r.topic_action(query)
        assert expected in r.topic_action('사실이야?', quoted=query)
    assert '릴리스 노트' not in r.topic_action('농담 해줘', quoted='최신 버전')
    await delayed_recovery(app)
    await interrupted_replay()
    for n, text in enumerate(('', '이거 사실이야?', '농담 하나 만들어줘')):
        await contextual_reply(app, text, 100 + n * 2)
    print('delayed startup, quoted mention, fact-check and joke routing passed')
    peer = 10000000000000025
    first.settings = gateway.replace(first.settings, peer_bot_id=peer)
    first.peer_exchange = r.PeerExchange(THREAD, C1, False, first.clock() + 120,
                                        datetime.now(timezone.utc), '합성', {})
    peer_message = message(G1, THREAD, 'peer', 7, C1)
    peer_message.channel.guild = NS(id=G1)
    peer_message.author = NS(id=peer, bot=True)
    handled = []
    async def capture_peer(msg, bot, send):
        handled.append(msg.id)
    first.handle_peer = capture_peer
    await app.handle(peer_message, BOT, None)
    assert handled == [7]
    gateway.MAX_THREAD_CONTEXTS = len(app.contexts)
    completed = app.health()['completed']
    assert app.context(message(G1, THREAD + 1, '새 스레드', 8, C1)) is not None
    assert (G1, THREAD) not in app.contexts
    assert len(app.contexts) == gateway.MAX_THREAD_CONTEXTS
    assert app.health()['completed'] == completed
    try:
        gateway.Gateway(a,b,[{'guild_id':str(G1),'channel_id':str(C4),'stack':3}],relay_factory=FakeRelay)
        raise AssertionError('inconsistent server stack accepted')
    except ValueError:
        pass
    print('gateway: four channels, three isolated sockets, context and server admission passed')

asyncio.run(main())
