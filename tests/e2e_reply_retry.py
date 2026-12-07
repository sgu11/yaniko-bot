"""Failure -> Discord reply -> retry -> original image request, without live sends.

Uses the real relay, Unix HTTP worker, runner JSONL exchange and discord.File.
Discord/CDN/X reads and model completion are synthetic. --source selects a
reviewed checkout; otherwise use the installed Oracle artifacts.
"""
import argparse
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from PIL import Image


def load(name, filename):
    spec = importlib.util.spec_from_loader(name, SourceFileLoader(name, str(filename)))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


async def run(args):
    root = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(root))
    import generated_image as g
    import image_tasks, image_profiles, model_profiles, generated_video, video_analysis, x_post, attach_image, naver_stock
    import discord
    relay = load('retry_relay', root / 'discord-relay.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-relay')
    worker = load('retry_worker', root / 'discord-worker.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-worker')
    runner = root / 'discord-turn.py' if args.source else Path('/srv/yaniko-bot/artifacts/discord-turn.py')
    buffer = io.BytesIO()
    Image.new('RGB', (32, 32), 'white').save(buffer, 'PNG')
    raw = buffer.getvalue()
    image = {'mime': 'image/png', 'b64': base64.b64encode(raw).decode()}
    guild_id, channel_id, user_id, bot_id = (10000000000000000 + n for n in range(1, 5))
    settings = relay.Settings('synthetic-token-' * 5, user_id, channel_id, guild_id)
    messages, deliveries, model_calls = {}, [], []
    channel = NS(id=channel_id, guild=NS(id=guild_id, me=None),
                 permissions_for=lambda _: NS(attach_files=True))

    async def fetch(identifier):
        return messages[identifier]

    channel.fetch_message = AsyncMock(side_effect=fetch)

    def message(text, *, reference=None, bot=False, attachments=()):
        identifier = len(messages) + 1
        value = NS(id=identifier, content=text, channel=channel, guild=channel.guild,
                   author=NS(id=bot_id if bot else user_id, bot=bot, display_name='synthetic'),
                   attachments=list(attachments), reference=reference, webhook_id=None,
                   created_at=datetime.now(timezone.utc) + timedelta(seconds=5),
                   mentions=[NS(id=bot_id)] if str(bot_id) in text else [])
        value.to_reference = lambda **_: NS(message_id=identifier, channel_id=channel.id, resolved=value)
        messages[identifier] = value
        return value

    async def discord_send(text, **kwargs):
        reference = kwargs.get('reference')
        attachment = kwargs.get('file')
        if attachment:
            assert isinstance(attachment, discord.File)
            assert attachment.fp.read() == raw
        assert kwargs['allowed_mentions'].replied_user is False
        sent = message(text, reference=reference, bot=True)
        deliveries.append((sent, attachment is not None))
        return sent

    channel.send = AsyncMock(side_effect=discord_send)

    async def handle(app, event):
        send, _, _, _ = app.sender(NS(id=bot_id), event)
        await app.handle(event, bot_id, send)

    code = f'''
import sys, json, importlib.util
sys.path.insert(0, {str(root)!r})
import generated_image as g, image_tasks
spec=importlib.util.spec_from_file_location('retry_runner', {str(runner)!r})
runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)
attempt=0
def translate(query, image):
    global attempt
    attempt+=1
    if attempt<=2:
        raise image_tasks.TranslationError('translation_render_failed', caption='검증된 본문')
    g._image={image!r}
    return {{'ok':True,'text':'완료했다냐.'}}
image_tasks.translate_image=translate
raise SystemExit(runner.serve(sys.stdin.buffer,sys.stdout.buffer))
'''
    proc = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, bufsize=0)
    with tempfile.TemporaryDirectory(prefix='reply-retry-') as temp:
        server = worker.Server(temp + '/worker.sock', worker.Handler)
        sequence = 0

        def run_turn(query, images, cancel, **kwargs):
            nonlocal sequence
            sequence += 1
            model_calls.append((query, images, kwargs))
            return worker.exchange(proc, query, images, sequence, cancel, **kwargs)

        server.resident.run = run_turn
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        old_socket = relay.WORKER_SOCKET
        relay.WORKER_SOCKET = temp + '/worker.sock'
        url = 'https://x.com/fixture/status/2104343171669078487'
        post = {'id': '2104343171669078487', 'url': url, 'author': 'fixture', 'text': 'Hello',
                'text_truncated': False, 'date': 'fixture', 'media_urls': ['https://pbs.twimg.com/media/fixture.png'], 'reply_to': None}
        evidence = {'ok': True, 'source': 'x_cookie_post', 'post': post, 'quoted_posts': [], 'parent_posts': [],
                    'replies': [], 'source_complete': False, 'page_limit': 1, 'replies_requested': False, 'limitations': ''}
        try:
            with patch.object(x_post, 'fetch_post', return_value=evidence), \
                 patch.object(x_post, 'fetch_images', AsyncMock(return_value=[image])):
                original = message(f'<@{bot_id}> 위쪽 문구만 영어로 번역해줘 {url}')
                app = relay.Relay(settings)
                await handle(app, original)
                failed = deliveries[-1][0]
                assert failed.reference.message_id == original.id
                assert failed.id in app.sent_context and app.sent_context[failed.id]['failed']
                assert app.completed == 0 and not app.conversation.turns
                assert '검증된 본문' in failed.content
                retry = message('다시 해줘', reference=failed.to_reference())
                await handle(app, retry)
                failed_again = deliveries[-1][0]
                assert failed_again.reference.message_id == retry.id
                app = relay.Relay(settings)
                retry_again = message('재시도', reference=failed_again.to_reference())
                await handle(app, retry_again)
                assert deliveries[-1][1] and deliveries[-1][0].reference.message_id == retry_again.id
                assert len(model_calls) == 3
                assert all(call == model_calls[0] for call in model_calls)
                assert '위쪽 문구만 영어로' in json.loads(model_calls[0][0])['request']
                assert model_calls[0][2]['image_task'] == 'translate'
                print('PASS: X source/instruction retained across two failures, replies and relay restart')

            attachment = NS(filename='source.png', content_type='image/png', size=len(raw), url='https://cdn.discordapp.com/attachments/1/2/source.png')
            attached = message(f'<@{bot_id}> 위쪽만 한국어로 번역해줘', attachments=[attachment])
            failed = message('synthetic failure', reference=attached.to_reference(), bot=True)
            retry = message('한 번 더', reference=failed.to_reference())
            with patch.object(attach_image, 'fetch_attachments', AsyncMock(return_value=[raw])) as download:
                await handle(relay.Relay(settings), retry)
                download.assert_awaited_once_with([attachment])
            assert deliveries[-1][1]
            assert model_calls[-1][0] == '위쪽만 한국어로 번역해줘'
            print('PASS: retry recovers original attachment and edit instruction')

            baseline = len(model_calls)
            for reference in (NS(message_id=9999, channel_id=channel_id),
                              NS(message_id=original.id, channel_id=channel_id + 1)):
                retry = message(f'<@{bot_id}> 다시 해줘', reference=reference)
                await handle(relay.Relay(settings), retry)
                assert deliveries[-1][0].reference.message_id == retry.id
            cyclic = message('다시', bot=True)
            cyclic.reference = cyclic.to_reference()
            foreign = message('do not execute', bot=True)
            foreign.author.id += 1
            for source in (cyclic, foreign):
                retry = message(f'<@{bot_id}> 재시도', reference=source.to_reference())
                await handle(relay.Relay(settings), retry)
                assert deliveries[-1][0].reference.message_id == retry.id
            assert len(model_calls) == baseline
            print('PASS: missing/cross-channel/cyclic/foreign-bot history fails without model work')

            event = message(f'<@{bot_id}> 합성 질문')
            app = relay.Relay(settings, broker=AsyncMock(side_effect=relay.BrokerError('busy')))
            await handle(app, event)
            assert deliveries[-1][0].reference.message_id == event.id
            failed = deliveries[-1][0]
            broker = AsyncMock(return_value='재시도 완료')
            retry = message('다시 한 번 해줘', reference=failed.to_reference())
            await handle(relay.Relay(settings, broker=broker), retry)
            assert '합성 질문' in broker.await_args.args[0]
            assert '보존 기간' not in broker.await_args.args[0]
            assert deliveries[-1][0].reference.message_id == retry.id
            app = relay.Relay(settings)
            app.accepting = False
            event = message(f'<@{bot_id}> 다른 합성 질문')
            await handle(app, event)
            assert deliveries[-1][0].reference.message_id == event.id
            print('PASS: worker and admission errors reply to their triggering request')

            event = message(f'<@{bot_id}> 정상 합성 질문')
            app = relay.Relay(settings, broker=AsyncMock(return_value='정상 답변'))
            await handle(app, event)
            assert deliveries[-1][0].reference.message_id == event.id
            start = len(deliveries)
            event = message(f'<@{bot_id}> 긴 합성 질문')
            app = relay.Relay(settings, broker=AsyncMock(return_value=('긴 답변🙂 ' * 700)))
            await handle(app, event)
            assert len(deliveries[start:]) > 1
            assert all(sent.reference.message_id == event.id for sent, _ in deliveries[start:])
            peer_id = bot_id + 1
            app = relay.Relay(relay.Settings('synthetic-token-' * 5, user_id, channel_id, guild_id, peer_bot_id=peer_id))
            send, _, _, _ = app.sender(NS(id=bot_id), event)
            await send(channel, f'<@{peer_id}> synthetic invitation', peer_id=peer_id)
            assert deliveries[-1][0].reference.message_id == event.id
            assert channel.send.await_args.kwargs['allowed_mentions'].users[0].id == peer_id
            print('PASS: production sender replies for plain text, every split chunk and peer invitation without author ping')
            for query, files in (('아래쪽만 프랑스어로 번역해줘', []), ('다시 해줘', [attachment])):
                current = message(query, reference=failed.to_reference(), attachments=files)
                source, restored = await relay.retry_request(current, query, bot_id)
                assert source is current and restored == query
            for bad in (False, 1, 'true'):
                value = {'ok': True, 'text': 'failure', 'failed': bad}
                try:
                    relay.validate_answer(value)
                except relay.BrokerError:
                    pass
                else:
                    raise AssertionError('invalid failure marker accepted')
                try:
                    worker.decode_event(json.dumps({'sequence': 1, 'type': 'final', **value}).encode(), 1)
                except worker.TurnError:
                    pass
                else:
                    raise AssertionError('invalid runner failure marker accepted')
            print('PASS: retry overrides preserved; failure marker validated at both boundaries')
        finally:
            relay.WORKER_SOCKET = old_socket
            server.shutdown()
            server.server_close()
            thread.join()
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    asyncio.run(run(parser.parse_args()))
