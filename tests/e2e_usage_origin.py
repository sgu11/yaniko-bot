"""Unix peer -> worker accounting -> monthly ledger -> merged Discord usage.

Run as Oracle root with its existing Python; --installed checks deployed files.
Inference and Discord network I/O are synthetic. No runtime ledger is changed.
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import http.client
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace as NS

if sys.platform != 'linux' or os.geteuid() != 0:
    raise SystemExit('Oracle root required for actual Linux Unix-peer credentials')
installed = '--installed' in sys.argv
root = Path(__file__).resolve().parents[1]
helpers = Path('/usr/local/libexec/yaniko-bot-discord') if installed else root / 'scripts/yaniko'
sys.path.insert(0, str(helpers))
import usage_ledger, generated_image, image_tasks, generated_video, model_profiles, image_profiles, capabilities


def load(name, filename):
    spec = importlib.util.spec_from_loader(name, SourceFileLoader(name, str(filename)))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


worker = load('usage_worker', Path('/usr/local/libexec/yaniko-bot-discord-worker') if installed else helpers / 'discord-worker.py')
relay = load('usage_relay', Path('/usr/local/libexec/yaniko-bot-discord-relay') if installed else helpers / 'discord-relay.py')


class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(self.host)


def request(endpoint, payload, route='/v1/chat'):
    client = UnixHTTP(endpoint)
    try:
        client.request('POST', route, json.dumps(payload), {'Content-Type': 'application/json'})
        response = client.getresponse()
        return response.status, json.loads(response.read())
    finally:
        client.close()


child = '''
import http.client,json,os,socket,sys
os.setgid(65534);os.setuid(65534)
class Client(http.client.HTTPConnection):
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.sock.settimeout(5);self.sock.connect(self.host)
c=Client(sys.argv[1]);c.request('POST','/v1/chat',sys.argv[2],{'Content-Type':'application/json'})
r=c.getresponse();print(json.dumps({'status':r.status,'body':json.loads(r.read())}));c.close()
'''

with tempfile.TemporaryDirectory(prefix='hermes-usage-origin-') as directory:
    os.chmod(directory, 0o755)
    endpoint = str(Path(directory) / 'worker.sock')
    ledger = Path(directory) / 'usage-202610.jsonl'
    context = {'origin': 'other'}
    changes = []

    @contextmanager
    def accounting(origin):
        context['origin'] = origin
        changes.append(origin)
        try:
            yield 'a' * 32
        finally:
            context['origin'] = 'other'
            changes.append('other')

    def inference(query, images, cancel, **kwargs):
        assert kwargs['usage_turn'] == 'a' * 32
        if query == 'failure':
            raise worker.TurnError('model_failed')
        row = dict(ts=1790996400, model=query, origin=context['origin'],
                   input=1000000, cached=500000, output=100000)
        if images:
            row.update(model='grok-imagine-image-2.0', input=0, cached=0, output=0,
                       kind='image_generation', images=1, quality='low', resolution='1k')
        with ledger.open('a') as stream:
            stream.write(json.dumps(row) + '\n')
        return {'ok': True, 'text': '42'}

    server = worker.Server(endpoint, worker.Handler)
    server.accounting_context = accounting
    server.run_turn = inference
    server.resident.run = inference
    os.chmod(endpoint, 0o666)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert request(endpoint, {'query': 'deepseek-flash', 'origin': 'discord'})[0] == 200
        assert server.wait_idle(5) and changes[-2:] == ['other', 'other']
        image = {'mime': 'image/jpeg', 'b64': 'QUJD'}
        assert request(endpoint, {'query': 'translate', 'origin': 'discord', 'images': [image]}, '/v1/image-edit')[0] == 200
        assert server.wait_idle(5) and changes[-2:] == ['other', 'other']
        assert request(endpoint, {'query': 'failure', 'origin': 'discord'})[0] == 502
        assert server.wait_idle(5) and context['origin'] == 'other'
        models = ('gpt-6.1-sol', 'gpt-6.1-sol-fast', 'gpt-6-luna', 'gpt-6-luna-fast',
                  'grok-4.7', 'grok-4.7-build-fast', 'unknown-model')
        for model in models:
            result = subprocess.run([sys.executable, '-c', child, endpoint,
                                     json.dumps({'query': model, 'origin': 'discord'})],
                                    check=True, capture_output=True, text=True, timeout=10)
            assert json.loads(result.stdout)['status'] == 200
            assert server.wait_idle(5) and changes[-2:] == ['discord', 'other']
        result = usage_ledger.read_ledger(directory, now=datetime(2026, 10, 15, tzinfo=timezone.utc))
        assert result['audit']['excluded'] == 2
        assert set(result['totals']) == set(models)
        frozen = json.loads(json.dumps(result['totals']))
        text = relay.format_usage(result['totals'], {'rate': 1400})
        assert result['totals'] == frozen
        lines = text.splitlines()
        assert len(lines) == 4 and not any('-fast:' in line for line in lines)
        for model, amount in (('gpt-6.1-sol', '8,610원'), ('gpt-6-luna', '441원'), ('grok-4.7', '6,216원')):
            assert f'{model}: 입력 200.0만 · 출력 20.0만 → {amount}' in lines
        assert 'unknown-model: 입력 100.0만 · 출력 10.0만 → 금액 확인 불가' in lines

        async def delivery():
            settings = relay.Settings('synthetic', 10000000000000001, 10000000000000002, 10000000000000003)
            async def usage():
                return {'ok': True, 'totals': result['totals']}
            async def fx():
                return {'ok': True, 'rate': 1400.0}
            app = relay.Relay(settings, usage=usage, fx=fx)
            bot = 10000000000000004
            event = NS(id=1, content=f'<@{bot}> /usage', guild=NS(id=settings.guild_id),
                       channel=NS(id=settings.channel_id), author=NS(id=settings.user_id, bot=False),
                       mentions=[NS(id=bot)], webhook_id=None, attachments=[],
                       created_at=datetime.now(timezone.utc) + timedelta(seconds=1))
            sent = []
            async def send(channel, message, **kwargs):
                sent.append(message)
                return NS(id=2)
            await app.handle(event, bot, send)
            assert sent == [text] and app.completed == 1
        asyncio.run(delivery())
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

print(json.dumps({'ok': True, 'installed': installed, 'actual_peer_credentials': True,
                  'operator_chat_and_image_excluded': True, 'failure_context_reset': True,
                  'normal_fast_merged': True, 'cache_and_fast_cost': True,
                  'unknown_price_preserved': True, 'single_usage_send': True}))
