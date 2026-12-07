"""Two worker turns share one instance ledger without sharing attribution."""
import asyncio
from contextlib import ExitStack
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
from unittest.mock import Mock, patch

installed = '--installed' in sys.argv
root = Path(__file__).resolve().parents[1]
helpers = Path('/usr/local/libexec/yaniko-bot-discord') if installed else root / 'scripts/yaniko'
sys.path.insert(0, str(helpers))
import generated_image, image_tasks, generated_video, model_profiles, image_profiles, usage_ledger


def load(name, script, installed_path):
    source = installed_path if installed else str(helpers / script)
    loader = SourceFileLoader(name, source)
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


proxy = load('usage_proxy', 'model-proxy.py', '/usr/local/libexec/yaniko-bot-model-proxy')
worker = load('usage_worker', 'discord-worker.py', '/usr/local/libexec/yaniko-bot-discord-worker')
bridge = load('usage_bridge', 'socket-bridge.py', '/srv/yaniko-bot/artifacts/socket-bridge.py')


class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(15)
        self.sock.connect(self.host)


def request(client, path, payload):
    try:
        client.request('POST', path, json.dumps(payload), {'Content-Type': 'application/json'})
        response = client.getresponse()
        response.read()
        return response.status
    finally:
        client.close()


async def model_call(usage_turn, prompt):
    tasks = set()

    async def connected(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        try:
            await bridge.relay(reader, writer, usage_turn=usage_turn)
        finally:
            tasks.remove(task)

    async with await asyncio.start_server(connected, '127.0.0.1', 0) as server:
        address = server.sockets[0].getsockname()
        payload = {'model': 'deepseek-flash', 'input': prompt}
        status = await asyncio.to_thread(request, http.client.HTTPConnection(*address, timeout=10),
                                         '/v1/responses', payload)
        assert status == 200
        await asyncio.wait_for(asyncio.gather(*tasks), 5)


def fake_upstream(*args, **kwargs):
    response = Mock(status=200)
    response.getheader.return_value = 'application/json'
    response.read1.side_effect = [b'{"status":"completed","usage":{"input_tokens":12,"output_tokens":3}}', b'']
    connection = Mock(sock=None)
    connection.getresponse.return_value = response
    return connection


def start(server, cleanup):
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .05}, daemon=True)
    thread.start()
    cleanup.callback(thread.join, 5)
    cleanup.callback(server.server_close)
    cleanup.callback(server.shutdown)
    return server


def main():
    assert sys.platform == 'linux' and os.geteuid() == 0
    with tempfile.TemporaryDirectory(prefix='hermes-usage-concurrency-') as directory, ExitStack() as cleanup:
        os.chmod(directory, 0o755)
        proxy_path = directory + '/proxy'
        usage_path = directory + '/usage'
        user_path = directory + '/user'
        operator_path = directory + '/operator'
        backend = start(proxy.Server(proxy_path, proxy.Handler), cleanup)
        backend.credential = backend.image_credential = 'synthetic'
        backend.slots = threading.BoundedSemaphore(2)
        backend.ledger_dir = directory
        accounting = start(proxy.UsageServer(usage_path, proxy.UsageHandler), cleanup)
        accounting.model_server = backend
        cleanup.enter_context(patch.object(worker, 'USAGE_SOCKET', usage_path))
        cleanup.enter_context(patch.object(bridge, 'SOCKET_PATH', proxy_path))
        cleanup.enter_context(patch.object(proxy.http.client, 'HTTPSConnection', side_effect=fake_upstream))

        user_ready = threading.Event()
        operator_ready = threading.Event()
        user_first = threading.Event()
        operator_finished = threading.Event()
        turns = {}

        def inference(query, images, cancel, *, usage_turn, **kwargs):
            turns[query] = usage_turn
            if query == 'user':
                user_ready.set()
                assert operator_ready.wait(5)
                asyncio.run(model_call(usage_turn, 'user overlaps operator'))
                asyncio.run(model_call(None, 'unscoped call overlaps user'))
                user_first.set()
                assert operator_finished.wait(5)
                asyncio.run(model_call(usage_turn, 'user after operator release'))
            else:
                operator_ready.set()
                assert user_first.wait(5)
                asyncio.run(model_call(usage_turn, 'operator overlaps user'))
            return {'ok': True, 'text': '42'}

        user = start(worker.Server(user_path, worker.Handler), cleanup)
        operator = start(worker.Server(operator_path, worker.Handler), cleanup)
        for server in (user, operator):
            server.run_turn = inference
            server.accounting_context = worker.usage_context
        os.chmod(user_path, 0o666)
        code = """
import http.client, json, os, socket, sys
os.setgid(65534)
os.setuid(65534)
class Client(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(15)
        self.sock.connect(sys.argv[1])
client = Client('localhost')
client.request('POST', '/v1/chat', json.dumps({'query':'user','origin':'discord'}), {'Content-Type':'application/json'})
response = client.getresponse()
assert response.status == 200
response.read()
client.close()
"""
        with subprocess.Popen([sys.executable, '-c', code, user_path]) as child:
            try:
                assert user_ready.wait(5)
                assert request(UnixHTTP(operator_path), '/v1/chat', {'query': 'operator', 'origin': 'discord'}) == 200
                assert operator.wait_idle(5)
            finally:
                operator_finished.set()
            assert child.wait(15) == 0
        assert user.wait_idle(5)
        asyncio.run(model_call(turns['user'], 'released receipt'))
        rows = [json.loads(line) for file in Path(directory).glob('usage-*.jsonl') for line in file.read_text().splitlines()]
        assert sorted((row['origin'], row['turn_id'] or '') for row in rows) == sorted([
            ('discord', turns['user']), ('discord', turns['user']),
            ('other', turns['operator']), ('other', ''), ('other', ''),
        ])
        totals = usage_ledger.read_ledger(directory)
        assert totals['totals']['deepseek-flash']['requests'] == 2
        assert totals['audit']['excluded'] == 3
        print('usage concurrency: worker UID through bridge to one ledger; operator and unscoped calls excluded')


if __name__ == '__main__':
    main()
