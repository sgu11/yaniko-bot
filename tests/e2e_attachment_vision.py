"""Discord image admission -> download -> normalization -> answer, without sends.

Run with Oracle's existing Discord Python. --source selects reviewed source;
--worker-socket additionally checks native OCR through an installed worker.
Only the CDN transport and Discord send are mocked in the live check.
"""
import argparse
import asyncio
import base64
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageDraw, ImageFont
import aiohttp
import discord


async def run(args):
    root = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(root))
    for name in ('capabilities', 'benchmark', 'image_profiles', 'model_profiles',
                 'generated_image', 'image_tasks', 'generated_video', 'voice_stt',
                 'attach_image', 'attach_video', 'video_analysis', 'x_post', 'naver_stock'):
        importlib.import_module(name)
    import attach_image as attach
    relay_path = root / 'discord-relay.py' if args.source else Path('/usr/local/libexec/yaniko-bot-discord-relay')
    spec = importlib.util.spec_from_loader('attachment_relay', SourceFileLoader('attachment_relay', str(relay_path)))
    relay = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = relay
    spec.loader.exec_module(relay)
    if args.worker_socket:
        relay.WORKER_SOCKET = args.worker_socket
    channel_id, guild_id, user_id, bot_id = (10000000000000000 + n for n in range(1, 5))
    settings = relay.Settings('synthetic-token-' * 5, user_id, channel_id, guild_id)
    channel = NS(id=channel_id, guild=NS(id=guild_id))
    messages, downloads, answers, calls = {}, [], [], []
    fixtures = {}

    def fixture(fmt, *, animated=False):
        image = Image.new('RGB', (450, 253), 'white')
        font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', 30)
        ImageDraw.Draw(image).text((20, 90), 'BLUE RIVER 4827', fill='black', font=font)
        stream = io.BytesIO()
        options = {'lossless': True} if fmt == 'WEBP' else {}
        if animated:
            options.update(save_all=True, append_images=[Image.new('RGB', image.size, 'red')], duration=100, loop=0)
        image.save(stream, format=fmt, **options)
        return stream.getvalue()

    def attachment(raw, mime, *, response_mime=None):
        url = f'https://cdn.discordapp.com/attachments/1/2/fixture-{len(fixtures)}'
        fixtures[url] = (raw, response_mime or mime)
        return discord.Attachment(data={'id': '10000000000000010', 'filename': 'fixture',
            'size': len(raw), 'url': url, 'proxy_url': url, 'content_type': mime,
            'width': 450, 'height': 253}, state=NS(http=None))

    def message(files=(), *, reference=None):
        identifier = len(messages) + 1
        value = NS(id=identifier, content=f'<@{bot_id}> 이미지에 보이는 영문과 숫자만 그대로 답해줘.',
            channel=channel, guild=channel.guild, author=NS(id=user_id, bot=False, display_name='synthetic'),
            attachments=list(files), reference=reference, webhook_id=None,
            created_at=datetime.now(timezone.utc) + timedelta(seconds=5), mentions=[NS(id=bot_id)])
        messages[identifier] = value
        return value

    channel.fetch_message = AsyncMock(side_effect=lambda identifier: messages[identifier])

    class Response:
        status = 200
        def __init__(self, raw, mime):
            self.raw = raw
            self.headers = {'Content-Type': mime}
            self.content_length = len(raw)
            self.content = self
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            pass
        async def iter_chunked(self, size):
            for offset in range(0, len(self.raw), 17):
                yield self.raw[offset:offset + 17]

    def get(session, url, **kwargs):
        assert kwargs == {'allow_redirects': False}
        assert session.trust_env is False and isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
        assert 'image/webp' in session.headers['Accept']
        downloads.append(url)
        return Response(*fixtures[url])

    async def broker(query, images=None, **kwargs):
        assert images and all(attach.valid_model_image(image) for image in images)
        for item in images:
            assert item['mime'] == 'image/jpeg'
            with Image.open(io.BytesIO(base64.b64decode(item['b64']))) as image:
                assert image.format == 'JPEG' and image.size == (450, 253)
                assert 'exif' not in image.info
        calls.append(images)
        return 'BLUE RIVER 4827'

    async def send(target, text, *, failed=False, **kwargs):
        assert target is channel
        answers.append((str(text), failed))
        return NS(id=100 + len(answers), channel=channel)

    async def handle(event, *, live=False, caption=None):
        async def answer(query, images=None, **kwargs):
            if caption:
                assert caption in query and relay.DEFAULT_IMAGE_INSTRUCTION not in query
            if live:
                return await relay.broker_query(query, images, origin='other')
            return await broker(query, images, **kwargs)
        app = relay.Relay(settings, broker=answer)
        with redirect_stdout(io.StringIO()), patch.object(aiohttp.ClientSession, 'get', get):
            await app.handle(event, bot_id, send)
        assert answers and answers[-1][1] is False
        assert 'BLUE RIVER 4827' in answers[-1][0]
        assert app.completed == 1

    for fmt, mime in (('JPEG', 'image/jpeg'), ('PNG', 'image/png'), ('WEBP', 'image/webp')):
        event = message([attachment(fixture(fmt), mime)])
        assert attach.receivable_attachments(event) == event.attachments
        await handle(event)
    print('PASS: JPEG/PNG/static WebP reach the answer with bounded metadata-free JPEG input')

    event = message([attachment(fixture('PNG'), 'image/webp', response_mime='image/png')])
    await handle(event)
    print('PASS: Discord WebP upload metadata with a verified PNG CDN response reaches the answer')

    source = message([attachment(fixture('WEBP'), 'image/webp')])
    event = message(reference=NS(message_id=source.id, channel_id=channel_id))
    await handle(event, live=bool(args.worker_socket))
    assert channel.fetch_message.await_args_list[-1].args == (source.id,)
    print('PASS: explicit reply to static WebP reaches ' + ('native worker OCR' if args.worker_socket else 'the answer'))

    png, jpg = attachment(fixture('PNG'), 'image/png'), attachment(fixture('JPEG'), 'image/jpeg')
    for resolved, files in ((True, [png]), (False, [png, jpg])):
        source = message(files)
        source.content = '방금 도착한 안내판이야.'
        source.author.id = user_id + 10
        channel.fetch_message.reset_mock()
        reference = NS(message_id=source.id, channel_id=channel_id, resolved=source if resolved else None)
        event = message(reference=reference)
        event.content = f'<@{bot_id}> 뭐라고 적혀 있어? 영문과 숫자만 그대로 답해줘.'
        count = len(downloads)
        await handle(event, live=resolved and bool(args.worker_socket), caption=source.content)
        assert downloads[count:] == [item.url for item in source.attachments]
        if resolved:
            channel.fetch_message.assert_not_awaited()
        else:
            channel.fetch_message.assert_awaited_once_with(source.id)
    assert len(calls[-1]) == 2
    print('PASS: captioned mention replies read embedded and fetched parent files in order, without an image keyword')

    baseline = len(calls)
    for raw, mime in ((fixture('WEBP', animated=True), 'image/webp'),
                      (b'RIFF' + b'\x00' * 4 + b'WAVE' + b'\x00' * 20, 'image/webp'),
                      (fixture('PNG'), 'image/webp')):
        event = message([attachment(raw, mime)])
        with redirect_stdout(io.StringIO()), patch.object(aiohttp.ClientSession, 'get', get):
            app = relay.Relay(settings, broker=broker)
            await app.handle(event, bot_id, send)
        assert answers[-1] == (attach.ERROR_TEXT['format'], True)
        assert app.completed == 0 and not app.conversation.turns
    assert len(calls) == baseline
    print('PASS: animated WebP, foreign RIFF and mismatched MIME fail before inference')

    source = message([attachment(b'GIF89a', 'image/gif')])
    event = message(reference=NS(message_id=source.id, channel_id=channel_id))
    count = len(downloads)
    with redirect_stdout(io.StringIO()), patch.object(aiohttp.ClientSession, 'get', get):
        await relay.Relay(settings, broker=broker).handle(event, bot_id, send)
    assert answers[-1] == (attach.ERROR_TEXT['format'], True)
    assert len(downloads) == count and len(calls) == baseline
    assert not attach.valid_model_image({'mime': 'image/webp', 'b64': 'QUJD'})
    print('PASS: unsupported reply names the allowed formats; native wire MIME remains JPEG/PNG')

    page_url = 'https://money.udn.com/money/story/5612/9845311?dark_mode=1'
    for old_file in (attachment(fixture('PNG'), 'image/png'), attachment(b'GIF89a', 'image/gif')):
        source = message([old_file])
        event = message(reference=NS(message_id=source.id, channel_id=channel_id))
        event.content = f'<@{bot_id}> {page_url} 번역해줘'
        received = []
        async def page_broker(query, images=None, **kwargs):
            assert page_url in query and not images
            received.append(query)
            if args.page_live:
                return await relay.broker_query(query, images, origin='other')
            return '웹페이지 번역 결과다냐.'
        app = relay.Relay(settings, broker=page_broker)
        count = len(downloads)
        first_answer = len(answers)
        with redirect_stdout(io.StringIO()), patch.object(aiohttp.ClientSession, 'get', get):
            await app.handle(event, bot_id, send)
        assert app.completed == 1 and received and not answers[-1][1]
        assert len(downloads) == count
        if args.page_live:
            translated = ''.join(text for text, _ in answers[first_answer:])
            assert len(translated) > 600 and any(word in translated for word in ('40나노', '40 나노', '40nm', '40 nm', '40奈米'))
            assert '해외' in translated and any(word in translated for word in ('협력', '협업', '협동', '협조'))
            assert '답변 길이를 제한' not in translated
            break
    assert relay.page_translation_request(page_url + ' 번역해줘')
    assert not relay.page_translation_request(page_url + ' 첨부 이미지 번역해줘')
    assert not relay.page_translation_request('https://x.com/example/status/123 번역해줘')
    assert not relay.page_translation_request('https://example.com/photo.png 번역해줘')
    source = message([attachment(fixture('PNG'), 'image/png')])
    event = message(reference=NS(message_id=source.id, channel_id=channel_id))
    event.content = f'<@{bot_id}> {page_url} 첨부 이미지 번역해줘'
    edits = []
    async def image_edit(query, images):
        assert images and page_url in query
        edits.append(True)
        return '이미지 번역 결과다냐.'
    app = relay.Relay(settings, broker=broker, image_edit=image_edit)
    with redirect_stdout(io.StringIO()), patch.object(aiohttp.ClientSession, 'get', get):
        await app.handle(event, bot_id, send)
    assert edits and app.completed == 1 and not answers[-1][1]
    if not args.page_live:
        source = message([attachment(b'GIF89a', 'image/gif')])
        event = message(reference=NS(message_id=source.id, channel_id=channel_id))
        event.content = f'<@{bot_id}> {page_url} 번역해줘'
        long_translation = ('번역 문장 😀\n' * 1500) + '마지막 문장이다냐.'
        async def long_broker(query, images=None, **kwargs):
            assert page_url in query and not images
            return long_translation
        app = relay.Relay(settings, broker=long_broker)
        start = len(answers)
        with redirect_stdout(io.StringIO()), patch.object(aiohttp.ClientSession, 'get', get):
            await app.handle(event, bot_id, send)
        sent = answers[start:]
        assert app.completed == 1 and len(sent) > 4
        assert ''.join(text for text, failed in sent) == long_translation
        assert all(not failed and len(text.encode('utf-16-le')) // 2 <= 1900 for text, failed in sent)
        assert len(relay.reply_chunks(long_translation)) == 4
        assert '답변 길이를 제한' in relay.reply_chunks(long_translation)[-1]
        longest = '😀' * relay.MAX_RESPONSE_TEXT
        chunks = relay.reply_chunks(longest, max_chunks=34)
        assert len(chunks) == 34 and ''.join(chunks) == longest
        assert all(len(chunk.encode('utf-16-le')) // 2 <= 1900 for chunk in chunks)
        print('PASS: long page translations pass the complete bounded Discord send path')
    print('PASS: webpage translation in a reply ignores old attachments and reaches ' + ('the native worker' if args.page_live else 'the answer'))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--worker-socket')
    parser.add_argument('--page-live', action='store_true', help='Oracle root operator; relay admission must be drained')
    asyncio.run(run(parser.parse_args()))
