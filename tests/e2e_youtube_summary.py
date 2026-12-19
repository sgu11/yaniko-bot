"""Oracle video summary workflow through relay/worker/proxy, without Discord I/O.

Default: real Unix HTTP; model HTTPS and Bilibili receipt stubbed.
--attachment: real long MP4 decoding, with CDN I/O stubbed.
--live: installed worker code -> live proxy/Gemini and public Bilibili receipt.
--worker-socket: exercise the actual installed worker instead of a root test socket.
Drain both relays first; the root caller keeps operator usage out of /usage.
--source: preload reviewed helpers before the installed-path entrypoints.
"""
import argparse
import asyncio
from contextlib import nullcontext, redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch


def load(name, filename):
    spec = importlib.util.spec_from_loader(name, SourceFileLoader(name, str(filename)))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


async def main(args):
    assert os.geteuid() == 0, 'use Oracle root for the existing peer-UID boundary'
    root = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(root))
    for name in ('capabilities', 'benchmark', 'image_profiles', 'model_profiles',
                 'generated_image', 'image_tasks', 'generated_video', 'voice_stt',
                 'attach_image', 'attach_video', 'bilibili_video', 'video_analysis', 'x_post',
                 'naver_stock', 'usage_ledger'):
        importlib.import_module(name)
    if args.source:
        for name, plugin in (('web_broker', 'web-broker'), ('cpa_x_search', 'cpa-x-search')):
            load(name, args.source / 'config/yaniko/bundled-plugins' / plugin / '__init__.py')
    import video_analysis as analysis
    import generated_video
    import bilibili_video
    from attach_video import ReceivedVideo
    import attach_video
    proxy = load('youtube_proxy', root / 'model-proxy.py' if args.source else '/usr/local/libexec/yaniko-bot-model-proxy')
    worker = load('youtube_worker', root / 'discord-worker.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-worker')
    relay = load('youtube_relay', root / 'discord-relay.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-relay')
    assert proxy.video_analysis is worker.video_analysis is analysis
    is_bilibili = 'bilibili.com/' in args.url
    is_mp4 = is_bilibili or args.attachment
    attachment_bytes = None
    if args.attachment:
        attachment_bytes = subprocess.check_output(['/usr/bin/ffmpeg', '-v', 'error',
            '-f', 'lavfi', '-i', 'color=blue:s=64x64:r=1', '-f', 'lavfi', '-i',
            'sine=sample_rate=16000', '-t', '61', '-c:v', 'libx264', '-threads', '1',
            '-preset', 'ultrafast', '-c:a', 'aac', '-movflags', 'frag_keyframe+empty_moov',
            '-f', 'mp4', 'pipe:1'])
    url = bilibili_video.video_url(args.url) if is_bilibili else analysis.youtube_url(args.url)
    assert analysis.linked_request('요약 ' + args.url) == url
    if is_bilibili:
        for invalid in ('https://www.bilibili.com.evil/video/BV126nt6GE4W/',
                        'https://user@www.bilibili.com/video/BV126nt6GE4W/',
                        'https://www.bilibili.com:443/video/BV126nt6GE4W/',
                        args.url + '?p=0', args.url + '?p=1&p=2'):
            try:
                bilibili_video.video_url(invalid)
            except ValueError:
                pass
            else:
                raise AssertionError('unsafe Bilibili URL accepted')
    guild_id, channel_id, user_id, bot_id = (10000000000000000 + n for n in range(1, 5))
    settings = relay.Settings('synthetic-token-' * 5, user_id, channel_id, guild_id)
    channel = NS(id=channel_id, guild=NS(id=guild_id))
    messages, answers = {}, []
    channel.fetch_message = AsyncMock(side_effect=lambda identifier: messages[identifier])

    async def send(target, text, *, failed=False):
        assert target is channel
        answers.append((text, failed))
        return NS(id=1000 + len(answers), channel=channel)

    async def handle(text, *, reference=None, success=True):
        event = NS(id=len(messages) + 1, content=f'<@{bot_id}> ' + text,
                   channel=channel, guild=channel.guild, author=NS(id=user_id, bot=False),
                   attachments=([NS(content_type='video/mp4', size=len(attachment_bytes))]
                                if args.attachment and reference is None else []),
                   reference=reference, webhook_id=None, mentions=[NS(id=bot_id)],
                   created_at=datetime.now(timezone.utc) + timedelta(seconds=5))
        messages[event.id] = event
        broker = AsyncMock(side_effect=AssertionError('YouTube fell through to chat'))
        app = relay.Relay(settings, broker=broker)
        previous = len(answers)
        logs = io.StringIO()
        download = (patch.object(attach_video, 'download', AsyncMock(return_value=attachment_bytes))
                    if args.live and args.attachment else nullcontext())
        with redirect_stdout(logs), download:
            await app.handle(event, bot_id, send)
        broker.assert_not_awaited()
        assert len(answers) > previous and all(item[1] is not success for item in answers[previous:]), {
            'synthetic_reply': answers[-1] if answers else None, 'diagnostics': logs.getvalue()}
        assert app.completed == int(success) and bool(app.conversation.turns) is success
        assert not app.inflight and not app.pending
        assert 'PRIVATE_DIAGNOSTIC_SENTINEL' not in logs.getvalue()
        return event, '\n'.join(text for text, _ in answers[previous:])

    if args.live:
        admin = load('youtube_admin', '/usr/local/libexec/yaniko-bot-discord-admin')
        for name in ('yaniko-bot-discord', 'yaniko-bot-discord2'):
            admin.SOCKET = '/run/' + name + '/control.sock'
            state = admin.request('status')
            assert state['ready'] and admin.drained(state), 'drain both live relays first'
        def totals():
            connection = analysis.UnixConnection(generated_video.PROXY_SOCKET, timeout=5)
            try:
                connection.request('GET', '/v1/totals')
                response = connection.getresponse()
                assert response.status == 200
                return json.loads(response.read())['totals']
            finally:
                connection.close()
        before = totals()
        if args.worker_socket:
            started = time.monotonic()
            with patch.object(relay, 'WORKER_SOCKET', args.worker_socket):
                _, answer = await handle('이 영상의 실제 화면과 음성을 읽고 핵심 내용을 한국어로 요약해줘. ' + args.url)
            for _ in range(100):
                connection = analysis.UnixConnection(args.worker_socket, timeout=5)
                try:
                    connection.request('GET', '/v1/status')
                    response = connection.getresponse()
                    assert response.status == 200
                    idle = json.loads(response.read())['inflight'] is False
                finally:
                    connection.close()
                if idle:
                    break
                await asyncio.sleep(.1)
            else:
                raise AssertionError('installed worker accounting did not finish')
            assert totals() == before, 'operator canary changed user usage totals'
        else:
            with tempfile.TemporaryDirectory(prefix='youtube-live-') as directory:
                server = worker.Server(directory + '/worker.sock', worker.Handler)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with patch.object(relay, 'WORKER_SOCKET', directory + '/worker.sock'):
                        started = time.monotonic()
                        _, answer = await handle('이 영상의 실제 화면과 음성을 읽고 핵심 내용을 한국어로 요약해줘. ' + args.url)
                    assert server.wait_idle(10), 'worker accounting did not finish'
                    assert server.slot.acquire(timeout=2)
                    server.slot.release()
                    assert totals() == before, 'operator canary changed user usage totals'
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join()
        assert len(answer.strip()) >= 100 and 'PRIVATE_DIAGNOSTIC_SENTINEL' not in answer
        print(json.dumps({'live_summary': True, 'requested_model': analysis.MODEL,
                          'source': 'attachment' if args.attachment else 'bilibili' if is_bilibili else 'youtube',
                          'characters': len(answer),
                          'elapsed_seconds': round(time.monotonic() - started, 2),
                          'worker_idle': True, 'user_usage_unchanged': True,
                          'worker': args.worker_socket or 'temporary root socket, installed code',
                          'discord_send': 'stubbed'}, ensure_ascii=False))
        print(answer)
        return

    with tempfile.TemporaryDirectory(prefix='youtube-summary-') as directory:
        backend = proxy.Server(directory + '/backend.sock', proxy.Handler)
        backend.litellm_credential = 'synthetic-key'
        backend.ledger_dir = directory
        proxy_server = proxy.UsageServer(directory + '/proxy.sock', proxy.UsageHandler)
        proxy_server.model_server = backend
        worker_server = worker.Server(directory + '/worker.sock', worker.Handler)
        servers = (proxy_server, worker_server)
        threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in servers]
        for thread in threads:
            thread.start()
        calls = []
        raw_video = b''.join((8).to_bytes(4, 'big') + tag for tag in (b'ftyp', b'moov', b'mdat'))
        received = ReceivedVideo(raw_video, 631)
        def upstream(model, finish='STOP'):
            raw = {'modelVersion': model, 'candidates': [{'finishReason': finish,
                'content': {'parts': [{'thought': True, 'text': 'PRIVATE_DIAGNOSTIC_SENTINEL'},
                                      {'text': '영상의 화면과 음성 요약이다냐.'}]}}],
                'usageMetadata': {'promptTokenCount': 100, 'cachedContentTokenCount': 10,
                                  'candidatesTokenCount': 20, 'thoughtsTokenCount': 5}}
            if is_mp4:
                raw = {'model': model, 'choices': [{'finish_reason': 'stop' if finish == 'STOP' else 'length',
                    'message': {'content': '영상의 화면과 음성 요약이다냐.'}}],
                    'usage': {'prompt_tokens': 100, 'completion_tokens': 25,
                              'prompt_tokens_details': {'cached_tokens': 10}}}
            response = Mock(status=200)
            response.read1 = io.BytesIO(json.dumps(raw).encode()).read
            connection = Mock()
            connection.getresponse.return_value = response
            def request(method, route, body, headers):
                assert method == 'POST'
                value = json.loads(body)
                if is_mp4:
                    assert route == '/v1/chat/completions'
                    media = value['messages'][1]['content'][1]['image_url']
                    assert media['format'] == 'video/mp4'
                    assert media['url'].startswith('data:video/mp4;base64,')
                    if not args.attachment:
                        assert media['url'].endswith(received.b64)
                else:
                    assert route == '/v1beta/models/' + analysis.API_MODEL + ':generateContent'
                    assert value['contents'][0]['parts'][1]['fileData']['fileUri'] == url
                    assert value['generationConfig']['thinkingConfig']['thinkingLevel'] == 'LOW'
                calls.append(value)
            connection.request.side_effect = request
            return connection
        try:
            with patch.object(generated_video, 'PROXY_SOCKET', directory + '/proxy.sock'), \
                 patch.object(analysis, 'PROXY_SOCKET', directory + '/proxy.sock'), \
                 patch.object(relay, 'WORKER_SOCKET', directory + '/worker.sock'), \
                 patch.object(bilibili_video, 'receive', AsyncMock(return_value=received)), \
                 patch.object(proxy, 'peer_uid', return_value=1003), \
                 patch.object(attach_video, 'download', AsyncMock(return_value=attachment_bytes)):
                versions = analysis.MP4_MODEL_VERSIONS if is_mp4 else analysis.YOUTUBE_MODEL_VERSIONS
                expected_versions = frozenset({'google/gemini-4-helium'}) if is_mp4 else frozenset({'gemini-4-helium', 'gemini-helium'})
                assert versions == expected_versions
                ok_model = analysis.API_MODEL if is_mp4 else 'gemini-helium'
                cases = tuple((model, 'STOP', True) for model in sorted(versions)) + (
                    (ok_model, 'MAX_TOKENS', False),
                    (ok_model + '-extra', 'STOP', False),
                    ('gemini-4-hydrogen', 'STOP', False),
                    ('gemini-3.8-flash-n', 'STOP', False),
                    ('gemini-3.8-flash', 'STOP', False), ('gemini-other', 'STOP', False))
                for model, finish, success in cases:
                    before = len(calls)
                    with patch.object(analysis.http.client, 'HTTPSConnection', return_value=upstream(model, finish)):
                        event, answer = await handle('영상 요약해줘 ' + args.url, success=success)
                    assert len(calls) == before + 1 and worker_server.wait_idle(2)
                    assert answer == ('영상의 화면과 음성 요약이다냐.' if success else analysis.ERROR_TEXT['unavailable'])
                with patch.object(analysis.http.client, 'HTTPSConnection', return_value=upstream(ok_model)):
                    reference = NS(message_id=event.id, channel_id=channel_id)
                    await handle('영상 내용 요약해줘', reference=reference)
                assert channel.fetch_message.await_args.args == (event.id,)
                if not args.attachment:
                    before = len(calls)
                    with patch.object(analysis.http.client, 'HTTPSConnection') as connection:
                        _, answer = await handle('영상 요약 ' + args.url + ' https://youtu.be/abcdefghijk', success=False)
                        connection.assert_not_called()
                    assert len(calls) == before and answer == analysis.ERROR_TEXT['multiple_videos']
                ledger = proxy.read_ledger(directory)
                assert not ledger['totals']
                rows = [json.loads(line) for filename in Path(directory).glob('*.jsonl') for line in filename.read_text().splitlines()]
                assert len(rows) == len(versions) + 2 and all(row['origin'] == 'other' and row['model'] == analysis.MODEL for row in rows)
                assert all(row['input'] == 100 and row['cached'] == 10 and row['output'] == 25 for row in rows)
                with patch.object(worker, 'accounting_origin', return_value='discord'), \
                     patch.object(analysis.http.client, 'HTTPSConnection', return_value=upstream(ok_model)):
                    await handle('영상 요약해줘 ' + args.url)
                assert worker_server.wait_idle(2)
                assert proxy.read_ledger(directory)['totals'][analysis.MODEL]['input'] == 100
            print('PASS: video URL/reply -> relay -> worker -> proxy -> exact model summary')
            print('PASS: incomplete/unknown/suffix models fail closed; thoughts excluded; multiple videos avoid inference')
            print('PASS: reported thinking usage, operator exclusion, one final reply and slot cleanup')
        finally:
            for server in servers:
                server.shutdown()
                server.server_close()
            for thread in threads:
                thread.join()
            backend.server_close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--worker-socket', help='use the actual installed worker for a drained live canary')
    parser.add_argument('--attachment', action='store_true', help='real 61s MP4 decoder through relay; CDN I/O stubbed')
    parser.add_argument('--url', default='https://youtu.be/7Z7NaTpiAR8')
    asyncio.run(main(parser.parse_args()))
