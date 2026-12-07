"""X photos -> real relay/Unix worker/runner/PLAN/REVIEW/render, no live sends.

Only X/CDN, model HTTP and Discord network I/O are replaced. Verify one preparation pass, partial verification, numeric equivalence and delivery.
Run with Oracle's existing Discord Python; --source selects reviewed helpers.
"""
import argparse
import asyncio
import base64
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import http.server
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

import discord
from PIL import Image


def load(name, filename):
    spec = importlib.util.spec_from_loader(name, SourceFileLoader(name, str(filename)))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def run(args):
    root = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(root))
    import generated_image as g
    import image_tasks as tasks
    import model_profiles
    import x_post
    relay = load('translation_relay', root / 'discord-relay.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-relay')
    worker = load('translation_worker', root / 'discord-worker.py' if args.source else '/usr/local/libexec/yaniko-bot-discord-worker')
    runner = root / 'discord-turn.py' if args.source else Path('/srv/yaniko-bot/artifacts/discord-turn.py')
    images = []
    for color in ('white', 'blue'):
        buffer = io.BytesIO()
        Image.new('RGB', (32, 32), color).save(buffer, 'PNG')
        images.append({'mime': 'image/png', 'b64': base64.b64encode(buffer.getvalue()).decode()})
    calls, renders = [], []

    class Model(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            status, content_type = 200, 'application/json'
            if self.path == '/v1/image-text':
                data = json.loads(payload['input'][1]['content'][0]['text'])
                case = data['request'].split()[0]
                second = payload['input'][1]['content'][1]['image_url'].endswith(images[1]['b64'])
                stage = 'review' if 'regions' in data else 'plan'
                calls.append((case, second, stage, self.headers['x-opencode-session'], self.headers.get('X-Test-Timeout')))
                assert payload['model'] == 'google/gemini-4-hydrogen'
                assert payload['tools'] == [] and payload['reasoning'] == {'effort': 'low'}
                assert payload['store'] is False and payload['max_output_tokens'] == 6000
                row = {'id': 1, 'location': 'main text', 'source': 'Balance 125 USD',
                       'target': '잔액 125 USD', 'uncertain': False}
                if second and case == 'NUMBERS_ALWAYS':
                    row['target'] = '잔액 999 USD'
                if second and case == 'CJK':
                    row.update(source='LV2 崩坏学院二', target='LV2 붕괴학원2')
                value = {'regions': [row]} if stage == 'plan' else {
                    'approved': True, 'issues': [], 'corrections': []}
                if data.get('post_text'):
                    value['post_translation'] = '본문 125'
                if second:
                    assert 'post_text' not in data
                if second and stage == 'review' and case == 'REVIEW':
                    value.update(approved=False, issues=['synthetic unresolved text'])
                if second and stage == 'plan' and case == 'NUMBERS':
                    value['regions'].append(dict(row, id=2, location='second line', target='잔액 999 USD'))
                if second and case == 'PARTIAL':
                    if stage == 'plan':
                        value['regions'].append(dict(row, id=2, source='occluded', target='가려짐', uncertain=True))
                    else:
                        value.update(approved=False, issues=['occluded'], verified_ids=[1], unresolved_ids=[2])
                text = json.dumps(value, ensure_ascii=False)
                if second and stage == 'plan' and case in ('JSON', 'SSE_JSON'):
                    text = '{broken'
                if second and stage == 'plan' and case == 'LIMIT':
                    value['regions'] = [dict(row, id=n, source='A' * 900) for n in range(1, 8)]
                    text = json.dumps(value)
                result = {'model': payload['model'], 'status': 'completed',
                          'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': text}]}]}
                if second and stage == 'plan' and case == 'SERVER':
                    status = 502
                if second and stage == 'plan' and case == 'INCOMPLETE':
                    result['status'] = 'incomplete'
                if second and case == 'AUTH':
                    status = 401
                if second and case == 'MODEL':
                    result['model'] = 'unreviewed-model'
                if second and case == 'REFUSAL':
                    result['output'][0]['content'] = [{'type': 'refusal', 'refusal': 'synthetic refusal'}]
                body = json.dumps(result, ensure_ascii=False).encode()
                if second and case == 'SSE_JSON':
                    content_type = 'text/event-stream'
                    body = ('data: ' + json.dumps({'type': 'response.completed', 'response': result}, ensure_ascii=False) + '\n\n').encode()
            else:
                assert self.path == '/v1/images/edits'
                manifest = json.loads(payload['prompt'])
                case = manifest['instruction'].split()[0]
                second = payload['image'] == images[1]
                renders.append((case, second))
                expected_target = ('LV2 붕괴학원2' if second and case == 'CJK' else '잔액 125 USD')
                assert all(r['target'] == expected_target for r in manifest['regions'])
                status = 502 if second and case == 'RENDER' else 200
                body = json.dumps({'data': [{'b64_json': images[0]['b64']}]}).encode()
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Model)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    code = f'''
import sys,json,http.client,importlib.util
from types import SimpleNamespace as NS
sys.path.insert(0,{str(root)!r})
import generated_image,image_tasks
Base=http.client.HTTPConnection
clock=[100.0]
active=['']
class ModelHTTP(Base):
 def __init__(self,host,port=None,**kwargs):
  assert host=='127.0.0.1' and port==18080
  super().__init__(host,{upstream.server_port},**kwargs)
 def request(self,method,route,body=None,headers={{}},**kwargs):
  self.payload=json.loads(body);self.route=route
  if route=='/v1/image-text':
   data=json.loads(self.payload['input'][1]['content'][0]['text'])
   self.stage='review' if 'regions' in data else 'plan'
   self.second=self.payload['input'][1]['content'][1]['image_url'].endswith({images[1]['b64']!r})
  return super().request(method,route,body,dict(headers,**{{'X-Test-Timeout':str(self.timeout)}}),**kwargs)
 def getresponse(self):
  response=super().getresponse();read=response.read
  def observe(*args,**kwargs):
   raw=read(*args,**kwargs)
   if active[0]=='BUDGET' and self.route=='/v1/image-text' and self.second:
    clock[0]=291.0 if self.stage=='review' else clock[0]
   return raw
  response.read=observe;return response
image_tasks.http.client.HTTPConnection=ModelHTTP
original=image_tasks.translate_image
real_time=image_tasks.time
def translate(query,image):
 active[0]=json.loads(query)['request'].split()[0]
 if active[0]=='BUDGET':
  clock[0]=100.0;image_tasks.time=NS(monotonic=lambda:clock[0])
 try:return original(query,image)
 finally:image_tasks.time=real_time
image_tasks.translate_image=translate
spec=importlib.util.spec_from_file_location('translation_runner',{str(runner)!r})
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
raise SystemExit(module.serve(sys.stdin.buffer,sys.stdout.buffer))
'''
    compile(code, '<translation model boundary>', 'exec')
    proc = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
    with tempfile.TemporaryDirectory(prefix='translation-single-pass-') as temp:
        server = worker.Server(temp + '/worker.sock', worker.Handler)
        sequence = 0
        def turn(query, ims, cancel, **kwargs):
            nonlocal sequence
            sequence += 1
            return worker.exchange(proc, query, ims, sequence, cancel, **kwargs)
        server.resident.run = turn
        threading.Thread(target=server.serve_forever, daemon=True).start()
        relay.WORKER_SOCKET = temp + '/worker.sock'
        guild, channel_id, user, bot = (10000000000000000 + n for n in range(1, 5))
        channel = NS(id=channel_id, guild=NS(id=guild, me=None), permissions_for=lambda _: NS(attach_files=True))
        deliveries = []
        async def send(text, **kwargs):
            files = kwargs.get('files', [])
            assert all(isinstance(f, discord.File) and f.fp.read() for f in files)
            deliveries.append((text, [f.filename for f in files]))
            return NS(id=100 + len(deliveries), channel=channel)
        channel.send = AsyncMock(side_effect=send)
        settings = relay.Settings('synthetic-token-' * 5, user, channel_id, guild)
        cases = [
            ('JSON', 1), ('SSE_JSON', 1), ('REVIEW', 2), ('NUMBERS', 2), ('SERVER', 1),
            ('INCOMPLETE', 1), ('NUMBERS_ALWAYS', 2), ('PARTIAL', 2), ('AUTH', 1),
            ('MODEL', 1), ('REFUSAL', 1), ('BUDGET', 2), ('LIMIT', 1), ('RENDER', 2), ('CJK', 2),
        ]
        try:
            for case, expected in cases:
                start, rendered, delivered = len(calls), len(renders), len(deliveries)
                text = case + ' synthetic-private-marker 번역해줘'
                context = x_post.PostContext('synthetic evidence', json.dumps(
                    {'task': 'x_image_translation', 'request': text, 'post_text': 'Caption 125'}), photo_numbers=(1, 2))
                event = NS(id=sequence + 1, content=f'<@{bot}> '+text, attachments=[], reference=None,
                           channel=channel, guild=channel.guild, author=NS(id=user, bot=False, display_name='synthetic'),
                           webhook_id=None, mentions=[NS(id=bot)], created_at=datetime.now(timezone.utc)+timedelta(seconds=5))
                event.to_reference = lambda **_: NS(message_id=event.id, channel_id=channel_id)
                app = relay.Relay(settings)
                async def respond(target, body, *, images=None, failed=False, **_):
                    return await g.send_images(target, body, images, reply_source=event)
                capture = io.StringIO()
                with patch.object(x_post, 'receive_context', AsyncMock(return_value=(context, images))), redirect_stdout(capture):
                    await app.handle(event, bot, respond)
                observed = [c for c in calls[start:] if c[1]]
                assert len(observed) == expected, (case, observed)
                assert len(deliveries) == delivered + 1, case
                selected = case in ('PARTIAL', 'NUMBERS', 'CJK')
                expected_files = ['translated-photo-1.jpg'] + (['translated-photo-2.jpg'] if selected else [])
                assert deliveries[-1][1] == expected_files, case
                assert sum(second for _, second in renders[rendered:]) == (selected or case == 'RENDER')
                assert 'synthetic-private-marker' not in capture.getvalue() and 'Balance 125 USD' not in capture.getvalue()
                metrics = [json.loads(row) for row in capture.getvalue().splitlines() if row.startswith('{')]
                diagnostics = [m['translation_diagnostics'] for m in metrics if 'translation_diagnostics' in m]
                assert all(tasks.valid_translation_diagnostics(value) for value in diagnostics)
                assert all(row['attempt'] == 1 and not row['retrying'] for value in diagnostics for row in value)
                assert bool(diagnostics) == (case != 'CJK'), case
                if case == 'PARTIAL':
                    assert '원문으로 남겼다' in deliveries[-1][0]
                if case == 'NUMBERS':
                    assert '숫자가 일치하지 않는 1곳' in deliveries[-1][0]
                if case == 'RENDER':
                    assert '잔액 125 USD' in deliveries[-1][0] and '검증한 번역문' in deliveries[-1][0]
                if expected == 2:
                    assert observed[0][3] == observed[1][3], case
                if case == 'BUDGET':
                    assert [float(c[4]) for c in observed] == [190, 190]
                    assert diagnostics[-1][-1]['reason'] == 'translation_timeout'
                print('PASS:', case, 'single preparation pass, validation and final files')
            invalid = {'phase': 'review', 'reason': 'raw private text', 'attempt': 1, 'retrying': False}
            assert not tasks.valid_translation_diagnostics([invalid])
            assert not tasks.valid_translation_diagnostics([dict(invalid, reason='vision_unavailable', attempt=True)])
            assert tasks.numbers_preserved('LV2 崩坏学院二', 'LV2 붕괴학원2')
            assert tasks.numbers_preserved('场景十一', '장면 11')
            assert tasks.numbers_preserved('１２５ USD', '125 USD')
            assert not tasks.numbers_preserved('Balance 125 USD', '잔액 999 USD')
            print('PASS: diagnostic allowlist rejects arbitrary text and invalid attempt types')
        finally:
            server.shutdown(); server.server_close()
            proc.stdin.close(); proc.wait(timeout=5)
            upstream.shutdown(); upstream.server_close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    asyncio.run(run(parser.parse_args()))
