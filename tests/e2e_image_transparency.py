"""Unix proxy -> image normalization -> pinned discord.File; stub network only.

Oracle pinned Python. --live uses synthetic source art through LiteLLM, never Discord.
"""
import argparse
import asyncio
import base64
from email import policy
from email.parser import BytesParser
import http.client
import importlib.util
import io
import json
import random
from pathlib import Path
import socket
import sys
import tempfile
import threading
from importlib.machinery import SourceFileLoader
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--worker-socket')
    parser.add_argument('--generate', action='store_true', help='native tool selection instead of direct attachment edit')
    args = parser.parse_args()
    root = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(root))
    import generated_image as g
    import image_profiles, model_profiles, generated_video, video_analysis, x_post, image_tasks
    import usage_ledger
    for alias in ('flare', 'sunburst'):
        assert image_profiles.IMAGE_PROFILES[alias]['model'] == f'gpt-image-2.6-{alias}'
        retired = f'gpt-image-2.5-{alias}'
        assert retired not in {p['model'] for p in image_profiles.IMAGE_PROFILES.values()}
        row = {'ts': 1, 'model': retired, 'input': 0, 'cached': 0, 'output': 0,
               'kind': 'image_generation', 'images': 1, 'quality': 'low', 'resolution': '1k'}
        summary = usage_ledger.aggregate_records([json.dumps(row)])
        assert summary['totals'][retired]['requests'] == 1 and summary['audit']['invalid'] == 0
        assert image_profiles.RETIRED_IMAGE_PRICING[retired] == 0.006
    spec = importlib.util.spec_from_loader('transparency_proxy', SourceFileLoader(
        'transparency_proxy', str(root / 'model-proxy.py' if args.source else Path('/usr/local/libexec/yaniko-bot-model-proxy'))))
    proxy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proxy)
    assert proxy.provider_prompt is g.provider_prompt

    def encode(image):
        buffer = io.BytesIO()
        image.save(buffer, 'PNG')
        return base64.b64encode(buffer.getvalue()).decode()

    source = Image.new('RGB', (256, 256), 'white')
    ImageDraw.Draw(source).ellipse((64, 64, 192, 192), fill='blue')
    attachment = {'mime': 'image/png', 'b64': encode(source)}
    rgba = Image.new('RGBA', (256, 256), (0, 0, 0, 0))
    ImageDraw.Draw(rgba).ellipse((64, 64, 192, 192), fill=(0, 0, 255, 255))
    rgba.putpixel((64, 128), (0, 0, 255, 128))
    fixture = encode(rgba)
    for text in ('배경을 투명하게 바꿔줘', '투명으로 만들어줘', '투명 PNG로 돌려줘', '누끼 따줘', 'transparent background'):
        assert g.transparent_request(text)
    for text in ('투명한 유리잔 그려줘', '불투명 배경', '투명 배경 말고 흰 배경', '배경은 투명하게 하지 마'):
        assert not g.transparent_request(text), text
    assert image_tasks.classify('투명 PNG로 돌려줘') == 'inpaint'
    assert image_tasks.classify('누끼 따줘') == 'inpaint'
    assert image_tasks.classify('배경을 투명하게 바꿀 수 있어?') == 'analysis'
    for bad in ({'prompt': 'x', 'background': True}, {'prompt': 'x', 'background': 'invalid'}):
        try:
            g.validate_request(bad)
        except ValueError:
            pass
        else:
            raise AssertionError('invalid background accepted')
    for invalid in (encode(source), encode(Image.new('RGBA', (8, 8), (0, 0, 0, 0)))):
        try:
            g.normalize_image(invalid, transparent=True)
        except ValueError:
            pass
        else:
            raise AssertionError('invalid transparency accepted')
    assert g.normalize_image(attachment['b64'])['mime'] == 'image/jpeg'
    large = g.normalize_image(encode(Image.frombytes('RGBA', (1024, 1024), random.Random(0).randbytes(1024 * 1024 * 4))), transparent=True)
    assert 1024 * 1024 < len(g.validate_image(large)) <= g.MAX_BYTES
    try:
        g.normalize_image(encode(Image.frombytes('RGBA', (2048, 2048), random.Random(1).randbytes(2048 * 2048 * 4))))
    except g.ImageOutputError as exc:
        assert str(exc) == 'image_png_too_large'
    else:
        raise AssertionError('oversize PNG flattened or accepted')

    real_https = http.client.HTTPSConnection
    with tempfile.TemporaryDirectory(prefix='transparency-e2e-') as temp:
        server = proxy.Server(temp + '/proxy.sock', proxy.Handler)
        server.slots = threading.BoundedSemaphore(2)
        server.ledger_dir = temp
        server.litellm_credential = (Path('/run/credentials/yaniko-bot-model-proxy.service/litellm-key').read_text().strip()
                                     if args.live else 'synthetic')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        class Unix(http.client.HTTPConnection):
            def connect(self):
                self.sock = socket.socket(socket.AF_UNIX)
                self.sock.settimeout(150)
                self.sock.connect(temp + '/proxy.sock')

        async def send(image):
            import discord
            class Channel:
                id = 1
                guild = Mock(me=object())
                def permissions_for(self, member):
                    return Mock(attach_files=True)
                async def send(self, text, **kwargs):
                    file = kwargs['file']
                    assert isinstance(file, discord.File)
                    assert file.filename == 'generated-image.png'
                    with Image.open(file.fp) as output:
                        assert output.mode == 'RGBA' and output.getchannel('A').getextrema()[0] < 255
                    return True
            assert await g.send_image(Channel(), '합성 점검', image)

        try:
            cases = [('flare', 'flare', False), ('sunburst', 'sunburst', False), ('banana', 'banana', False)]
            if not args.live:
                cases.append(('flare', 'sunburst', True))
            for selected, served, fail_primary in cases:
                wires = []
                def upstream(host, **kwargs):
                    assert host == model_profiles.LITELLM_HOST
                    if args.live:
                        connection = real_https(host, **kwargs)
                    else:
                        response = Mock(status=502 if fail_primary and not wires else 200)
                        response.getheader.return_value = 'application/json'
                        response.read1 = io.BytesIO(json.dumps({'data': [{'b64_json': fixture}]}).encode()).read
                        connection = Mock(sock=None)
                        connection.getresponse.return_value = response
                    original = connection.request
                    def inspect(method, endpoint, body, headers):
                        expected = selected if fail_primary and not wires else served
                        mime = f'Content-Type: {headers["Content-Type"]}\r\n\r\n'.encode()
                        form = BytesParser(policy=policy.default).parsebytes(mime + body)
                        value = {part.get_param('name', header='Content-Disposition'): part.get_content()
                                 for part in form.iter_parts()}
                        if expected == 'banana':
                            assert json.loads(value['imageConfig']) == {'background': 'TRANSPARENT'}
                        else:
                            assert value['background'] == 'transparent' and value['output_format'] == 'png'
                        assert value['model'] == image_profiles.IMAGE_PROFILES[expected]['api_model']
                        assert endpoint == '/v1/images/edits' and value['image'] == g.validate_image(attachment)
                        wires.append(value['model'])
                        return original(method, endpoint, body, headers)
                    connection.request = inspect
                    return connection
                g.begin_turn([attachment], profile=selected, query='하얀 배경을 투명하게 바꿔줘')
                with patch.object(g.http.client, 'HTTPConnection', Unix), patch.object(proxy.http.client, 'HTTPSConnection', side_effect=upstream):
                    result = g.generate({'prompt': 'Remove only the white background. Preserve the blue circle.', 'source_image': 1})
                assert result.get('ok'), result
                output = g.take_image()
                assert output['mime'] == 'image/png' and wires
                with Image.open(io.BytesIO(g.validate_image(output))) as image:
                    extrema = image.getchannel('A').getextrema()
                    assert extrema[0] < 255 and extrema[1] > 0
                    if not args.live:
                        assert image.getpixel((64, 128))[3] == 128
                asyncio.run(send(output))
                g.end_turn()
                print(json.dumps({'selected': selected, 'served': wires, 'mime': output['mime'], 'alpha': extrema, 'live': args.live, 'discord_network': False}), flush=True)
            g.begin_turn()
            assert not g._transparent
            g.end_turn()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
    if args.worker_socket:
        for name in ('capabilities', 'benchmark', 'voice_stt', 'attach_image', 'attach_video', 'naver_stock'):
            importlib.import_module(name)
        relay_spec = importlib.util.spec_from_loader('transparency_relay', SourceFileLoader(
            'transparency_relay', str(root / 'discord-relay.py' if args.source else Path('/usr/local/libexec/yaniko-bot-discord-relay'))))
        relay = importlib.util.module_from_spec(relay_spec)
        sys.modules[relay_spec.name] = relay
        relay_spec.loader.exec_module(relay)
        relay.WORKER_SOCKET = args.worker_socket
        async def native():
            await relay.wait_worker_idle()
            if args.generate:
                answer = await relay.broker_query('투명 배경에 파란 원 하나를 그려줘. 실제 알파 채널이 있는 투명 PNG로 돌려줘.', origin='other')
            else:
                query = '하얀 배경을 투명하게 바꿔줘. 파란 원은 그대로 보존하고 투명 PNG로 돌려줘.'
                assert relay.image_edit_request(query)
                answer = await relay.broker_query(query, [attachment], origin='other', image_edit=True, image_task='inpaint')
            await relay.wait_worker_idle()
            assert isinstance(answer, g.ImageReply) and not getattr(answer, 'failed', False), 'native PNG missing'
            await send(answer.image)
            with Image.open(io.BytesIO(g.validate_image(answer.image))) as image:
                extrema = image.getchannel('A').getextrema()
                assert extrema[0] < 255 and extrema[1] > 0
            print(json.dumps({'native_worker': args.worker_socket, 'generated': args.generate, 'mime': answer.image['mime'], 'alpha': extrema, 'discord_network': False}), flush=True)
        asyncio.run(native())
    print('PASS: transparency intent, provider wire, alpha preservation, opaque/empty rejection and Discord PNG attachment')


if __name__ == '__main__':
    main()
