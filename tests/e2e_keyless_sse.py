"""Native MCP HTTP transport acceptance for yaniko_runtime.keyless_exa.

Exercises the source runtime module against a loopback server; no external
search or Discord send.
"""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/yaniko'))
from yaniko_runtime import keyless_exa as keyless_mcp
from yaniko_runtime.keyless_exa import KeylessMCPError, mcp_call


TEXT = '한국어 수업\u0085다음\u2028문장\u2029끝'
PAYLOAD = {'jsonrpc': '2.0', 'id': 1,
           'result': {'content': [{'type': 'text', 'text': TEXT}]}}
cases = {}
for ending, name in [('\n', 'lf'), ('\r\n', 'crlf')]:
    for space in ['', ' ']:
        prefix = 'data:' + space
        data_lines = json.dumps(PAYLOAD, ensure_ascii=False, indent=2).split('\n')
        body = ending.join([': keepalive', 'event: message',
                            'data: {"jsonrpc":"2.0","method":"notifications/progress"}', '',
                            *[prefix + line for line in data_lines], '', ''])
        cases[name + ('_space' if space else '_compact')] = (body.encode(), False)
cases['json'] = (json.dumps(PAYLOAD, ensure_ascii=False).encode(), False)
for name, payload in [
    ('rpc_error', {'jsonrpc': '2.0', 'id': 1, 'error': {'message': 'synthetic error'}}),
    ('tool_error', {'jsonrpc': '2.0', 'id': 1,
                    'result': {'isError': True, 'content': [{'type': 'text', 'text': 'synthetic error'}]}}),
]:
    cases[name] = (('data: ' + json.dumps(payload) + '\n\n').encode(), True)
cases['malformed'] = (b'data: {invalid}\n\n', True)
cases['quota_text_without_iserror'] = (json.dumps({'jsonrpc': '2.0', 'id': 1,
    'result': {'content': [{'type': 'text', 'text': "You've hit Exa's free MCP rate limit."}]}}).encode(), True)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        assert payload['method'] == 'tools/call'
        assert payload['params']['name'] == 'web_search_exa'
        wire, _ = cases[payload['params']['arguments']['case']]
        self.send_response(200)
        self.send_header('Content-Type', 'application/json' if wire.startswith(b'{') else 'text/event-stream')
        self.send_header('Content-Length', str(len(wire)))
        self.end_headers()
        for byte in wire:
            self.wfile.write(bytes([byte]))
            self.wfile.flush()

    def log_message(self, *_):
        pass


server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    keyless_mcp.EXA_MCP_URL = f'http://127.0.0.1:{server.server_port}/mcp'
    for name, (_, should_fail) in cases.items():
        try:
            result = mcp_call(f'http://127.0.0.1:{server.server_port}/mcp',
                              'web_search_exa', {'case': name}, timeout=5)
        except KeylessMCPError:
            assert should_fail, name
        else:
            assert not should_fail and result == TEXT, name
        print(json.dumps({'case': name, 'passed': True}), flush=True)
finally:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
