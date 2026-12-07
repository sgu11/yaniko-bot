"""Exercise fragmented image requests over a real Unix socket; stub CPA only.

Run with Oracle's pinned Python. --source selects reviewed checkout helpers;
without it, exercise installed files. No model calls or Discord sends.
"""
import argparse
import base64
import http.client
import importlib.util
import io
import json
from pathlib import Path
import random
import select
import socket
import sys
import tempfile
import threading
from importlib.machinery import SourceFileLoader
from unittest.mock import Mock, patch

from PIL import Image


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    args = parser.parse_args()
    root = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(root))
    import generated_image as g
    import image_profiles, model_profiles, generated_video, video_analysis, x_post
    source = root / 'model-proxy.py' if args.source else Path('/usr/local/libexec/yaniko-bot-model-proxy')
    spec = importlib.util.spec_from_loader('framing_proxy', SourceFileLoader('framing_proxy', str(source)))
    proxy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proxy)
    assert proxy.validate_image is g.validate_image
    buffer = io.BytesIO()
    Image.frombytes('RGB', (320, 280), random.Random(0).randbytes(320 * 280 * 3)).save(buffer, 'PNG')
    image = {'mime': 'image/png', 'b64': base64.b64encode(buffer.getvalue()).decode()}

    with tempfile.TemporaryDirectory(prefix='image-framing-') as temp:
        server = proxy.Server(temp + '/proxy.sock', proxy.Handler)
        server.slots = threading.BoundedSemaphore(2)
        server.image_credential = 'synthetic'
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(endpoint, body, *, split=None, declared=None, extra=b'', expected=200, payload=None):
            response = Mock(status=200)
            response.getheader.return_value = 'application/json'
            response.read1 = io.BytesIO(json.dumps({'data': [{'b64_json': image['b64']}]}).encode()).read
            conn = Mock(sock=None)
            conn.getresponse.return_value = response
            with patch.object(proxy.http.client, 'HTTPSConnection', return_value=conn) as upstream:
                with socket.socket(socket.AF_UNIX) as client:
                    client.settimeout(5)
                    client.connect(temp + '/proxy.sock')
                    size = len(body) if declared is None else declared
                    header = (f'POST {endpoint} HTTP/1.1\r\nHost: localhost\r\n'
                                    f'Content-Type: application/json\r\nContent-Length: {size}\r\n'
                                    'Connection: close\r\n').encode() + extra + b'\r\n'
                    if split is not None:
                        client.sendall(header + body[:split])
                        assert not select.select([client], [], [], 0.15)[0], 'proxy answered before complete body'
                        client.sendall(body[split:])
                    else:
                        client.sendall(header + body)
                    client.shutdown(socket.SHUT_WR)
                    reply = http.client.HTTPResponse(client)
                    reply.begin()
                    raw = reply.read()
                    assert reply.status == expected, (reply.status, expected)
                if expected == 200:
                    assert upstream.call_count == 1
                    sent = json.loads(conn.request.call_args.args[2])
                    assert json.loads(sent['prompt'])['prompt'] == payload['prompt']
                    if 'image' in payload:
                        actual = sent.get('image', {}).get('url') or sent['images'][0]['url']
                        assert actual == 'data:image/png;base64,' + image['b64']
                    assert json.loads(raw)['data'][0]['b64_json'] == image['b64']
                else:
                    upstream.assert_not_called()
                    assert json.loads(raw)['error_category'] == 'image_payload_rejected'

        try:
            for endpoint in ('/v1/images/edits', '/v1/images/generations'):
                payload = {'prompt': '한국어로 번역해줘', 'image_profile': 'grok-imagine'}
                if endpoint.endswith('/edits'):
                    payload['image'] = image
                body = json.dumps(payload, ensure_ascii=False).encode()
                cuts = [body.index('한'.encode()) + 1]
                if 'image' in payload:
                    cuts.append(len(body) // 2)
                for split in cuts:
                    request(endpoint, body, split=split, payload=payload)
                request(endpoint, body[:-1], declared=len(body), expected=400)
                request(endpoint, body, declared=len(body) + 1, expected=400)
                request(endpoint, b'{}', declared=g.MAX_B64 + 32769, expected=400)
                request(endpoint, b'{}', extra=b'Content-Length: 2\r\n', expected=400)
                request(endpoint, b'{}', extra=b'Transfer-Encoding: chunked\r\n', expected=400)
                print(json.dumps({'endpoint': endpoint, 'fragmented_cases': len(cuts), 'rejection_cases': 5}), flush=True)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
    print('PASS: fragmented image transport, exact source/prompt, incomplete and invalid framing')


if __name__ == '__main__':
    main()
