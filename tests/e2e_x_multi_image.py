"""X focal photos -> real relay/worker/runner -> numbered discord.File batch.

CDN/X reads, translation inference and Discord network sends are synthetic.
Optional --live-read / --live-translate use the installed native model boundaries.
Run with Oracle's existing Discord Python; no runtime locks on a controller.
"""
import argparse
import asyncio
import base64
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import random
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import aiohttp
import discord
from PIL import Image, ImageDraw, ImageFont


def load(name, filename):
    spec = importlib.util.spec_from_loader(name, SourceFileLoader(name, str(filename)))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


async def run(args):
    root = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(root))
    for name in ('capabilities', 'benchmark', 'image_profiles', 'model_profiles', 'generated_image',
                 'image_tasks', 'generated_video', 'voice_stt', 'attach_image', 'attach_video',
                 'video_analysis', 'x_post', 'naver_stock'):
        importlib.import_module(name)
    import generated_image as g, x_post, attach_image
    relay = load('multi_relay', root / 'discord-relay.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-relay')
    worker = load('multi_worker', root / 'discord-worker.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-worker')
    runner_path = root / 'discord-turn.py' if args.source else Path('/srv/yaniko-bot/artifacts/discord-turn.py')
    fixtures, raw_outputs = {}, {}
    for number in range(1, 5):
        image = Image.new('RGB', (450, 253), 'white')
        font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', 36)
        ImageDraw.Draw(image).text((30, 90), f'PHOTO {number} CODE {number}01', fill='black', font=font)
        buffer = io.BytesIO(); image.save(buffer, 'PNG')
        fixtures[f'https://pbs.twimg.com/media/fixture{number}.png'] = buffer.getvalue()
        raw_outputs[number] = {'mime': 'image/png', 'b64': base64.b64encode(buffer.getvalue()).decode()}
    prepared = await prepare()
    def evidence(count):
        def node(identifier, media):
            return {'rest_id': identifier, 'legacy': {'full_text': 'Synthetic caption 2026',
                'quoted_status_id_str': '321' if identifier == '123' else None,
                'extended_entities': {'media': [{'type': 'photo', 'media_url_https': url} for url in media]}},
                'core': {'user_results': {'result': {'legacy': {'screen_name': 'fixture'}}}}}
        return x_post.project_detail({'data': [node('123', list(fixtures)[:count]),
            node('321', ['https://pbs.twimg.com/media/quoted.png'])]}, {'url': url})

    channel_id, guild_id, user_id, bot_id = (10000000000000000 + n for n in range(1, 5))
    settings = relay.Settings('synthetic-token-' * 5, user_id, channel_id, guild_id)
    channel = NS(id=channel_id, guild=NS(id=guild_id, me=None),
                 permissions_for=lambda _: NS(attach_files=True))
    url = 'https://x.com/fixture/status/123'
    deliveries, requests, downloaded, seq = [], [], [], 0
    channel.fetch_message = AsyncMock()
    def message(query):
        value = NS(id=1, content=f'<@{bot_id}> '+query, attachments=[], reference=None,
            channel=channel, guild=channel.guild, author=NS(id=user_id, bot=False, display_name='synthetic'),
            webhook_id=None, mentions=[NS(id=bot_id)], created_at=datetime.now(timezone.utc)+timedelta(seconds=5))
        value.to_reference = lambda **_: NS(message_id=1, channel_id=channel_id)
        return value

    class Response:
        status = 200
        headers = {'Content-Type': 'image/png'}
        def __init__(self, raw): self.raw, self.content_length, self.content = raw, len(raw), self
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): pass
        async def iter_chunked(self, size):
            for offset in range(0, len(self.raw), 73): yield self.raw[offset:offset+73]
    def get(session, target, **kwargs):
        assert kwargs == {'allow_redirects': False}
        assert session.trust_env is False and isinstance(session.cookie_jar, aiohttp.DummyCookieJar)
        downloaded.append(target)
        return Response(fixtures[target.removesuffix('?name=orig')])

    async def discord_send(text, **kwargs):
        files = kwargs.get('files', [])
        assert all(isinstance(file, discord.File) and file.fp.read() for file in files)
        assert kwargs['allowed_mentions'].replied_user is False
        deliveries.append((text, [file.filename for file in files]))
        return NS(id=100+len(deliveries), channel=channel)
    channel.send = AsyncMock(side_effect=discord_send)
    async def handle(app, event):
        async def send(target, text, *, images=None, image=None, failed=False):
            if images is not None: return await g.send_images(target, text, images, reply_source=event)
            if image is not None: return await g.send_image(target, text, image, reply_source=event)
            return await relay.send_text(target, text, reply_source=event if failed else None)
        await app.handle(event, bot_id, send)

    code = f'''
import sys,json,importlib.util
sys.path.insert(0,{str(root)!r})
import generated_image as g,image_tasks
spec=importlib.util.spec_from_file_location('multi_runner',{str(runner_path)!r})
r=importlib.util.module_from_spec(spec);spec.loader.exec_module(r)
mapping={dict((p['b64'], n) for n,p in enumerate(prepared,1))!r}
outputs={raw_outputs!r}
def translate(query,image):
    payload=json.loads(query);n=mapping[image['b64']]
    if 'FAIL2' in payload['request'] and n==2:raise image_tasks.TranslationError('vision_unavailable')
    g._image=outputs[n]
    return {{'ok':True,'text':('검증된 본문 2026.\\n' if payload['post_text'] else '')+'번역 완료다냐.'}}
image_tasks.translate_image=translate
raise SystemExit(r.serve(sys.stdin.buffer,sys.stdout.buffer))
'''
    compile(code, '<synthetic translation runner>', 'exec')
    proc = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    with tempfile.TemporaryDirectory(prefix='x-multi-') as temp:
        server = worker.Server(temp+'/worker.sock', worker.Handler)
        def turn(query, images, cancel, **kwargs):
            nonlocal seq
            seq += 1; requests.append((query, images))
            return worker.exchange(proc, query, images, seq, cancel, **kwargs)
        server.resident.run = turn
        @contextmanager
        def accounting(origin):
            yield 'a' * 32
            time.sleep(.08)
        server.accounting_context = accounting
        threading.Thread(target=server.serve_forever, daemon=True).start()
        relay.WORKER_SOCKET = temp+'/worker.sock'
        try:
            with patch.object(aiohttp.ClientSession, 'get', get):
                for count in (2,3,4):
                    start=len(requests)
                    downloaded.clear()
                    with patch.object(x_post,'fetch_post',return_value=evidence(count)), redirect_stdout(io.StringIO()):
                        app=relay.Relay(settings);await handle(app,message(url))
                    assert sorted(downloaded) == [path+'?name=orig' for path in list(fixtures)[:count]]
                    assert app.completed==1
                    assert deliveries[-1][1]==[f'translated-photo-{n}.png' for n in range(1,count+1)]
                    assert deliveries[-1][0].count('검증된 본문 2026')==1
                    assert len(requests)-start==count and all(len(i)==1 for _,i in requests[start:])
                    assert sum(bool(json.loads(q)['post_text']) for q,_ in requests[start:])==1
                print('PASS: 2/3/4 focal photos render separately, caption once, final numbered discord.File batch')
                print('PASS: quoted media are never downloaded; worker cleanup is awaited between photos')
                with patch.object(x_post,'fetch_post',return_value=evidence(4)), redirect_stdout(io.StringIO()):
                    context, selected=await x_post.receive_context(message(url+'/photo/3'),url+'/photo/3',worker_socket='/fixture')
                assert context.photo_numbers==(3,) and selected==[prepared[2]]
                print('PASS: /photo/3 selects only the third original photo')
                start=len(requests)
                with patch.object(x_post,'fetch_post',return_value=evidence(4)), redirect_stdout(io.StringIO()):
                    app=relay.Relay(settings);await handle(app,message(url+' FAIL2 번역해줘'))
                assert app.completed==0 and not app.conversation.turns and len(requests)-start==4
                assert deliveries[-1][1]==['translated-photo-1.png','translated-photo-3.png','translated-photo-4.png']
                assert '2번 사진' in deliveries[-1][0]
                print('PASS: failed photo is not retried; successful photos retain source numbering and failure state')
                with patch.object(x_post,'fetch_post',return_value=evidence(4)), redirect_stdout(io.StringIO()):
                    broker=AsyncMock(return_value='four-photo answer')
                    app=relay.Relay(settings,broker=broker);await handle(app,message(url+' 각 사진 설명해줘'))
                assert len(broker.await_args.args[1])==4 and app.completed==1
                print('PASS: explicit questions pass all four images together without regeneration')
                good=prepared[0]
                assert worker.valid_images(prepared) and not worker.valid_images([good]*5)
                assert sum(len(p['b64']) for p in prepared)<=worker.MAX_TOTAL_B64
                assert not worker.valid_images([dict(good,b64='Q'*450001)]*4)
                print('PASS: four-image envelope keeps the existing total byte/base64 limits; five are rejected')
                noise=Image.frombytes('RGB',(1280,1280),random.Random(0).randbytes(1280*1280*3))
                buffer=io.BytesIO();noise.save(buffer,'JPEG',quality=95)
                bounded=attach_image.prepare_for_model(buffer.getvalue(),max_bytes=337500)
                assert len(bounded)<=337500
                assert worker.valid_images([{'mime':'image/jpeg','b64':base64.b64encode(bounded).decode()}]*4)
                print('PASS: large detailed photos are normalized into the unchanged four-photo wire budget')
                attempted=[]
                async def fail_send(text,**kwargs):
                    attempted.extend(kwargs['files']);raise OSError('synthetic uncertain send')
                with patch.object(channel,'send',AsyncMock(side_effect=fail_send)) as send:
                    try:await g.send_images(channel,'final',[{'number':1,'image':raw_outputs[1]},{'number':3,'image':raw_outputs[3]}],reply_source=message(url))
                    except OSError:pass
                    else:raise AssertionError('send failure disappeared')
                    assert send.await_count==1 and all(file.fp.closed for file in attempted)
                print('PASS: uncertain Discord sends are never retried and every file is closed')
                if args.live_read or args.live_translate:
                    relay.WORKER_SOCKET=args.worker_socket
                    await relay.wait_worker_idle()
                    if args.live_read:
                        with patch.object(x_post,'fetch_post',return_value=evidence(4)), redirect_stdout(io.StringIO()):
                            app=relay.Relay(settings);await handle(app,message(url+' 각 사진에서 CODE 뒤의 숫자를 순서대로 텍스트로만 알려줘.'))
                        assert app.completed==1 and all(str(n*100+1) in deliveries[-1][0] for n in range(1,5))
                        await relay.wait_worker_idle()
                        print('PASS: installed native model reads all four distinct photo codes')
                    if args.live_translate:
                        with patch.object(x_post,'fetch_post',return_value=evidence(2)), redirect_stdout(io.StringIO()):
                            app=relay.Relay(settings);await handle(app,message(url))
                        assert app.completed==1 and deliveries[-1][1]==['translated-photo-1.jpg','translated-photo-2.jpg']
                        await relay.wait_worker_idle()
                        print('PASS: installed PLAN/REVIEW/render returns two real translated images and numbered files')
        finally:
            server.shutdown();server.server_close();proc.stdin.close();proc.wait(timeout=5)


async def prepare():
    from attach_image import prepare_for_model
    result=[]
    for number in range(1,5):
        image=Image.new('RGB',(450,253),'white')
        font=ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',36)
        ImageDraw.Draw(image).text((30,90),f'PHOTO {number} CODE {number}01',fill='black',font=font)
        buffer=io.BytesIO();image.save(buffer,'PNG')
        raw=prepare_for_model(buffer.getvalue(),max_bytes=337500)
        result.append({'mime':'image/jpeg','b64':base64.b64encode(raw).decode()})
    return result


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path)
    parser.add_argument('--worker-socket',default='/run/yaniko-bot-discord-worker/worker.sock')
    parser.add_argument('--live-read',action='store_true')
    parser.add_argument('--live-translate',action='store_true')
    asyncio.run(run(parser.parse_args()))
