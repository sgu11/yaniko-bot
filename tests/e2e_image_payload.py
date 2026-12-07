"""10MiB PNG through runner JSONL, worker Unix HTTP, relay and discord.File.

No model calls or Discord network. Oracle pinned Python, optional reviewed source.
"""
import argparse
import asyncio
import base64
import importlib
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import Mock
from PIL import Image


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    args = parser.parse_args()
    root = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(root))
    for name in ('generated_image', 'image_profiles', 'model_profiles', 'image_tasks', 'chart_tools',
                 'generated_video', 'video_analysis', 'x_post', 'capabilities', 'benchmark',
                 'voice_stt', 'attach_image', 'attach_video', 'naver_stock'):
        importlib.import_module(name)
    import generated_image as g
    import chart_tools
    def load(name, filename, installed):
        spec = importlib.util.spec_from_loader(name, SourceFileLoader(name, str(root / filename if args.source else Path(installed))))
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    runner = load('payload_runner', 'discord-turn.py', '/srv/yaniko-bot/artifacts/discord-turn.py')
    worker = load('payload_worker', 'discord-worker.py', '/usr/local/libexec/yaniko-bot-discord-worker')
    relay = load('payload_relay', 'discord-relay.py', '/usr/local/libexec/yaniko-bot-discord-relay')
    proxy = load('payload_proxy', 'model-proxy.py', '/usr/local/libexec/yaniko-bot-model-proxy')
    assert worker.MAX_OUTPUT == relay.MAX_RESPONSE_BYTES == g.MAX_WIRE_BYTES
    assert worker.MAX_BODY == runner.MAX_FRAME == 2097152
    assert proxy.MAX_B64 == g.MAX_SOURCE_B64
    assert g.MAX_BYTES == 10 * 1024 * 1024 and g.MAX_UPSTREAM >= g.MAX_WIRE_BYTES
    buffer = io.BytesIO()
    image = Image.new('RGBA', (16, 16), (0, 0, 255, 255))
    image.putpixel((0, 0), (0, 0, 0, 0))
    image.save(buffer, 'PNG')
    # The PNG decoder accepts trailing bytes.
    raw = buffer.getvalue() + b'\0' * (g.MAX_BYTES - len(buffer.getvalue()))
    fixture = {'mime': 'image/png', 'b64': base64.b64encode(raw).decode()}
    assert len(g.validate_image(fixture)) == g.MAX_BYTES
    for bad in (raw + b'\0',):
        try:
            g.validate_image({'mime': 'image/png', 'b64': base64.b64encode(bad).decode()})
        except ValueError:
            pass
        else:
            raise AssertionError('10MiB plus one byte accepted')
    try:
        g.begin_turn([fixture])
    except ValueError:
        pass
    else:
        raise AssertionError('output limit leaked into source limit')

    with tempfile.TemporaryDirectory(prefix='image-payload-') as temp:
        server = worker.Server(temp + '/worker.sock', worker.Handler)
        def run_turn(query, images, cancel, **kwargs):
            g.begin_turn()
            chart_tools.begin_turn()
            try:
                g._image = fixture
                output = io.BytesIO()
                runner.TurnResult(output, 1, time.monotonic()).finish({'final_response': '투명 PNG 용량 경계 점검'}, 0)
                events = [worker.decode_event(line, 1) for line in output.getvalue().split(b'\n') if line]
                assert [event['type'] for event in events] == ['metrics', 'final']
                return {key: value for key, value in events[-1].items() if key != 'type'}
            finally:
                g.end_turn()
                chart_tools.end_turn()
        server.run_turn = run_turn
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        relay.WORKER_SOCKET = temp + '/worker.sock'
        async def workflow():
            answer = await relay.broker_query('합성 용량 점검', origin='other')
            assert isinstance(answer, g.ImageReply)
            class Channel:
                guild = Mock(me=object())
                def permissions_for(self, member):
                    return Mock(attach_files=True)
                async def send(self, text, **kwargs):
                    file = kwargs['file']
                    assert file.filename == 'generated-image.png'
                    assert len(file.fp.getvalue()) == g.MAX_BYTES
                    with Image.open(file.fp) as received:
                        assert received.getpixel((0, 0))[3] == 0
                    return True
            assert await g.send_image(Channel(), str(answer), answer.image)
        try:
            asyncio.run(workflow())
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
    print(json.dumps({'attachment_bytes': len(raw), 'wire_limit': g.MAX_WIRE_BYTES,
                      'runner_worker_relay_file': True, 'plus_one_rejected': True,
                      'input_limit_preserved': True, 'discord_network': False}))


if __name__ == '__main__':
    main()
