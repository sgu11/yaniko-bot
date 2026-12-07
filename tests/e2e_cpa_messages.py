"""Real Unix HTTP -> Haiku Messages proxy -> provider transport boundary.

Run with Oracle's existing Discord Python; --source selects reviewed source.
Only upstream HTTPS and ledger writes are synthetic. No Discord or model calls.
"""
import argparse
import copy
import http.client
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
from unittest.mock import Mock, patch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    args = parser.parse_args()
    root = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(root))
    import model_profiles, image_profiles, generated_image, generated_video, video_analysis, x_post
    source = root / 'model-proxy.py' if args.source else Path('/usr/local/libexec/yaniko-bot-model-proxy')
    spec = importlib.util.spec_from_loader('messages_proxy', SourceFileLoader('messages_proxy', str(source)))
    proxy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proxy)
    model = model_profiles.PROFILES['haiku']['model']
    payload = {'model': model, 'max_tokens': 32000, 'stream': True,
        'thinking': {'type': 'adaptive'}, 'output_config': {'effort': 'low'},
        'system': [{'type': 'text', 'text': '합성 검사'}],
        'tools': [{'name': 'convert_time', 'description': 'synthetic', 'input_schema': {'type': 'object'}}],
        'tool_choice': {'type': 'auto'},
        'messages': [
            {'role': 'user', 'content': [{'type': 'text', 'text': '한글'}, {'type': 'image',
                'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'QUJD'}}]},
            {'role': 'assistant', 'content': [{'type': 'thinking', 'thinking': '', 'signature': 'synthetic-signature'},
                {'type': 'tool_use', 'id': 'synthetic-call', 'name': 'convert_time', 'input': {}}]},
            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'synthetic-call', 'content': '42'}]}]}
    start = {'type': 'message_start', 'message': {'id': 'msg_synthetic', 'type': 'message', 'model': model,
        'role': 'assistant', 'content': [], 'stop_reason': None,
        'usage': {'input_tokens': 10, 'output_tokens': 0, 'cache_read_input_tokens': 4, 'cache_creation_input_tokens': 3}}}
    events = [start, {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
        {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': '42'}},
        {'type': 'content_block_stop', 'index': 0},
        {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': {'output_tokens': 2}},
        {'type': 'message_stop'}]

    class Client(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(5)
            self.sock.connect(self.host)

    def response(value, status=200, sse=True):
        raw = (b''.join(b'event: ' + item['type'].encode() + b'\ndata: ' + json.dumps(item).encode() + b'\n\n'
                      for item in value) if sse else json.dumps(value).encode())
        result = Mock(status=status)
        result.getheader.return_value = 'text/event-stream' if sse else 'application/json'
        result.read1 = io.BytesIO(raw).read
        conn = Mock(sock=None)
        conn.getresponse.return_value = result
        return conn

    with tempfile.TemporaryDirectory(prefix='hermes-messages-') as temp:
        server = proxy.Server(temp + '/proxy.sock', proxy.Handler)
        server.slots = threading.BoundedSemaphore(2)
        server.image_credential = 'synthetic-cpa'
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def request(value, *, endpoint='/v1/messages', upstream=None, expected=200):
            conn = upstream or response(events)
            with patch.object(proxy.http.client, 'HTTPSConnection', return_value=conn) as transport, \
                    patch.object(proxy, 'record_usage', return_value=True) as usage:
                client = Client(temp + '/proxy.sock')
                client.request('POST', endpoint, json.dumps(value), {'Content-Type': 'application/json',
                    'x-api-key': 'untrusted-client-key', 'anthropic-version': 'untrusted-version'})
                result = client.getresponse()
                raw = result.read()
                client.close()
                assert result.status == expected, (result.status, expected)
                return conn, transport.call_count, usage.call_args_list, raw
        try:
            conn, count, calls, raw = request(payload)
            assert count == 1 and raw.endswith(b'\n\n')
            method, endpoint, body, headers = conn.request.call_args.args
            wire = json.loads(body)
            assert method == 'POST' and endpoint == '/v1/messages'
            assert wire == {**payload, 'max_tokens': 16384}
            assert headers['x-api-key'] == 'synthetic-cpa' and headers['anthropic-version'] == '2023-06-01'
            assert headers['User-Agent'].startswith('yaniko-bot/') and 'Authorization' not in headers
            assert len(calls) == 1 and calls[0].args[1:4] == (model, {'input': 17, 'cached': 4, 'output': 2}, 'other')
            print('PASS: native replay/image/tool wire, host-owned headers and split cached usage')

            complete = {'id': 'msg_synthetic', 'type': 'message', 'model': model, 'content': [{'type': 'text', 'text': '42'}],
                'stop_reason': 'end_turn', 'usage': {'input_tokens': 10, 'output_tokens': 2}}
            request({**payload, 'stream': False}, upstream=response(complete, sse=False))
            tool_events = copy.deepcopy(events)
            tool_events[-2]['delta']['stop_reason'] = 'tool_use'
            request(payload, upstream=response(tool_events))
            invalid = [dict(payload, thinking={'type': 'enabled', 'budget_tokens': 1024}),
                dict(payload, output_config={}), dict(payload, model='claude-haiku-5-5-arbitrary'),
                dict(payload, tools=[{'type': 'web_search_20250305', 'name': 'web_search'}]),
                dict(payload, messages=[{'role': 'user', 'content': [{'type': 'image',
                    'source': {'type': 'url', 'url': 'https://example.invalid/image.png'}}]}]),
                dict(payload, messages=[{'role': 'user', 'content': [{'type': 'document', 'source': {}}]}])]
            for bad in invalid:
                assert request(bad, expected=400)[1] == 0
            assert request(payload, endpoint='/v1/responses', expected=400)[1] == 0
            for kind in ('missing_stop', 'wrong_model', 'truncated', 'error'):
                bad = copy.deepcopy(events)
                if kind == 'missing_stop': bad.pop()
                elif kind == 'wrong_model': bad[0]['message']['model'] += '-arbitrary'
                elif kind == 'truncated': bad[-2]['delta']['stop_reason'] = 'max_tokens'
                else: bad.insert(-1, {'type': 'error', 'error': {'type': 'overloaded_error'}})
                assert request(payload, upstream=response(bad), expected=502)[1] == 1
            for status in (401, 503):
                assert request(payload, upstream=response({'error': {'type': 'unauthorized' if status == 401 else 'overloaded_error'}}, status, False),
                               expected=502 if status == 503 else 401)[1] == 1
            print('PASS: exact protocol/model/finish checks; remote tools/media and incompatible fallback rejected')
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    main()
