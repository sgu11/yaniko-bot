"""Contract & acceptance tests for the Yaniko lightweight Python runtime.

Runs completely locally with loopback fake HTTP servers — zero external network
calls, zero Discord sends, and zero /opt/hermes dependency.
"""
import ast
import base64
import http.server
import importlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / 'scripts/yaniko'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


FORBIDDEN_HERMES_MODULES = {
    'run_agent', 'hermes_cli', 'hermes_constants', 'model_tools',
    'tools.deferral', 'tools.tool_search', 'tools.schemas', 'tools.registry',
    'agent.web_search_provider', 'agent.web_search_registry', 'agent.turn_context',
    'plugins.web',
}


def _imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def _has_forbidden_hermes_import(path: Path) -> list[str]:
    hits = []
    for mod in sorted(_imported_roots(path)):
        for bad in FORBIDDEN_HERMES_MODULES:
            if mod == bad or mod.startswith(bad + '.'):
                hits.append(mod)
    return hits


class ZeroHermesImportTests(unittest.TestCase):
    def test_no_hermes_imports_in_runtime_and_runners(self):
        runtime_dir = SCRIPTS_DIR / 'yaniko_runtime'
        self.assertTrue(runtime_dir.is_dir(), 'scripts/yaniko/yaniko_runtime/ must exist')
        py_files = sorted(runtime_dir.glob('*.py'))
        required = {'__init__.py', 'keyless_exa.py', 'memory.py', 'tools.py', 'wire.py', 'agent.py'}
        self.assertTrue(required <= {p.name for p in py_files},
                        f'Missing runtime modules: {required - {p.name for p in py_files}}')
        targets = [
            *py_files,
            SCRIPTS_DIR / 'discord-turn.py',
            SCRIPTS_DIR / 'voice-agent.py',
            ROOT / 'config/yaniko/bundled-plugins/web-broker/__init__.py',
        ]
        for path in targets:
            with self.subTest(file=str(path.relative_to(ROOT))):
                hits = _has_forbidden_hermes_import(path)
                self.assertEqual(hits, [], f'Forbidden Hermes imports in {path}: {hits}')


class KeylessExaContractTests(unittest.TestCase):
    def test_sse_framing_quota_and_no_false_positive(self):
        from yaniko_runtime import keyless_exa

        text_sample = '한국어\u0085줄바꿈\u2028테스트\u2029끝'
        payload = {'jsonrpc': '2.0', 'id': 1, 'result': {'content': [{'type': 'text', 'text': text_sample}]}}
        normal_rate_limit_doc = 'This API documentation explains how HTTP 429 rate limit headers work.'
        cases = {
            'lf_compact': ('\n'.join([
                ': keepalive', 'event: message',
                *('data:' + line for line in json.dumps(payload, ensure_ascii=False, indent=2).split('\n')),
                '', '',
            ]).encode('utf-8'), 'text/event-stream'),
            'crlf_space': ('\r\n'.join([
                'event: message',
                *('data: ' + line for line in json.dumps(payload, ensure_ascii=False, indent=2).split('\n')),
                '', '',
            ]).encode('utf-8'), 'text/event-stream'),
            'plain_json': (json.dumps(payload, ensure_ascii=False).encode('utf-8'), 'application/json'),
            'quota_text': (json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'content': [
                {'type': 'text', 'text': "You've hit Exa's free MCP rate limit. Please try again later."}
            ]}}).encode('utf-8'), 'application/json'),
            'normal_doc_with_rate_limit': (json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'content': [
                {'type': 'text', 'text': normal_rate_limit_doc}
            ]}}).encode('utf-8'), 'application/json'),
            'is_error': (('data: ' + json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {
                'isError': True, 'content': [{'type': 'text', 'text': 'synthetic error'}]}}
            ) + '\n\n').encode('utf-8'), 'text/event-stream'),
        }

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                body, ctype = cases[req['params']['arguments']['case']]
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        orig_url = keyless_exa.EXA_MCP_URL
        try:
            url = f'http://127.0.0.1:{server.server_port}/mcp'
            keyless_exa.EXA_MCP_URL = url
            for case in ('lf_compact', 'crlf_space', 'plain_json'):
                self.assertEqual(keyless_exa.mcp_call(url, 'web_search_exa', {'case': case}, timeout=5), text_sample)
            self.assertEqual(
                keyless_exa.mcp_call(url, 'web_fetch_exa', {'case': 'normal_doc_with_rate_limit'}, timeout=5),
                normal_rate_limit_doc,
            )
            for err_case in ('quota_text', 'is_error'):
                with self.assertRaises(keyless_exa.KeylessMCPError):
                    keyless_exa.mcp_call(url, 'web_search_exa', {'case': err_case}, timeout=5)
        finally:
            keyless_exa.EXA_MCP_URL = orig_url
            server.shutdown()
            server.server_close()
            t.join(timeout=5)


class MemoryContractTests(unittest.TestCase):
    def test_hermes_delimiter_compatibility_and_limits(self):
        from yaniko_runtime.memory import ENTRY_DELIMITER, MemoryStore

        with tempfile.TemporaryDirectory() as tmp:
            mdir = Path(tmp) / 'memories'
            mdir.mkdir(mode=0o700)
            (mdir / 'MEMORY.md').write_text('first note' + ENTRY_DELIMITER + 'second note', encoding='utf-8')
            (mdir / 'USER.md').write_text('likes coffee', encoding='utf-8')

            store = MemoryStore(mdir, memory_char_limit=2200, user_char_limit=1375)
            store.load_from_disk()
            self.assertEqual(list(store.memory_entries), ['first note', 'second note'])
            self.assertEqual(list(store.user_entries), ['likes coffee'])

            added = store.add('memory', 'third note')
            self.assertTrue(added.get('success'))
            self.assertIn('third note', (mdir / 'MEMORY.md').read_text(encoding='utf-8'))

            replaced = store.replace('memory', 'second note', 'updated second')
            self.assertTrue(replaced.get('success'))
            self.assertIn('updated second', store.memory_entries)

            removed = store.remove('user', 'coffee')
            self.assertTrue(removed.get('success'))
            self.assertEqual(list(store.user_entries), [])

            too_big = store.add('user', 'x' * 2000)
            self.assertFalse(too_big.get('success'))
            self.assertIn('MEMORY', store.render_prompt_section())


class ToolRegistryAndGuardrailTests(unittest.TestCase):
    def test_closed_schema_validation_and_repeat_steer(self):
        from yaniko_runtime.tools import ToolLoopGuardrail, ToolRegistry

        reg = ToolRegistry()
        calls = []
        schema = {
            'name': 'demo_tool',
            'description': 'demo',
            'parameters': {
                'type': 'object',
                'properties': {
                    'query': {'type': 'string'},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 10},
                },
                'required': ['query'],
                'additionalProperties': False,
            },
        }
        reg.register(name='demo_tool', toolset='demo', schema=schema,
                     handler=lambda args, **_kw: (calls.append(args), json.dumps({'ok': True, 'q': args['query']}))[1])

        self.assertIsNone(reg.validate_args('demo_tool', {'query': 'hi', 'limit': 3}))
        self.assertIsNotNone(reg.validate_args('demo_tool', {}))  # missing required
        self.assertIsNotNone(reg.validate_args('demo_tool', {'query': 'hi', 'extra': 1}))  # additionalProperties
        self.assertIsNotNone(reg.validate_args('demo_tool', {'arguments': {'query': 'hi'}}))  # wrapped
        self.assertIsNotNone(reg.validate_args('demo_tool', {'query': 'hi', 'limit': True}))  # bool is not int

        guard = ToolLoopGuardrail(repeat_threshold=2)
        self.assertIsNone(guard.check('demo_tool', {'query': 'same'}))
        self.assertIsNone(guard.check('demo_tool', {'query': 'same'}))
        steer = guard.check('demo_tool', {'query': 'same'})
        self.assertIsInstance(steer, str)
        self.assertTrue(len(steer) > 0)
        self.assertIsNone(guard.check('demo_tool', {'query': 'different'}))


class WireAndAgentLoopContractTests(unittest.TestCase):
    def test_responses_sse_tool_loop_callbacks_and_no_prepare_ahead(self):
        from yaniko_runtime.agent import YanikoAgent
        from yaniko_runtime.tools import ToolRegistry

        received_payloads = []

        class FakeResponsesHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                received_payloads.append((self.path, body))
                step = len(received_payloads)
                if step == 1:
                    events = [
                        {'type': 'response.output_text.delta', 'delta': '잠시 확인해보겠다냐.'},
                        {'type': 'response.output_item.done', 'item': {
                            'type': 'function_call', 'call_id': 'call_1', 'name': 'echo_tool',
                            'arguments': json.dumps({'text': 'hello'}),
                        }},
                        {'type': 'response.completed', 'response': {
                            'status': 'completed',
                            'output': [
                                {'type': 'message', 'role': 'assistant',
                                 'content': [{'type': 'output_text', 'text': '잠시 확인해보겠다냐.'}]},
                                {'type': 'function_call', 'call_id': 'call_1', 'name': 'echo_tool',
                                 'arguments': json.dumps({'text': 'hello'})},
                            ],
                        }},
                    ]
                else:
                    events = [
                        {'type': 'response.output_text.delta', 'delta': '결과는 HELLO다냐.'},
                        {'type': 'response.completed', 'response': {
                            'status': 'completed',
                            'output': [
                                {'type': 'message', 'role': 'assistant',
                                 'content': [{'type': 'output_text', 'text': '결과는 HELLO다냐.'}]},
                            ],
                        }},
                    ]
                wire = ''.join(f'data: {json.dumps(ev, ensure_ascii=False)}\n\n' for ev in events).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Content-Length', str(len(wire)))
                self.end_headers()
                self.wfile.write(wire)

            def log_message(self, *_):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeResponsesHandler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            reg = ToolRegistry()
            reg.register(
                name='echo_tool', toolset='demo',
                schema={'name': 'echo_tool', 'description': 'echo',
                        'parameters': {'type': 'object', 'properties': {'text': {'type': 'string'}},
                                       'required': ['text'], 'additionalProperties': False}},
                handler=lambda args, **_kw: json.dumps({'echo': args['text'].upper()}),
            )
            started, completed, interims = [], [], []
            agent = YanikoAgent(
                model='deepseek-flash', provider='custom', api_mode='codex_responses',
                base_url=f'http://127.0.0.1:{server.server_port}/v1', api_key='yaniko-bot-proxy',
                reasoning_config={'enabled': True, 'effort': 'low'},
                registry=reg, enabled_toolsets=['demo'],
                max_iterations=4, run_budget_seconds=30,
                ephemeral_system_prompt='EPHEMERAL_RULE',
                load_soul_identity=False,
            )
            agent.show_commentary = True
            agent.interim_assistant_callback = lambda txt, **_kw: interims.append(txt)
            agent.tool_start_callback = lambda cid, name, args: started.append((cid, name, args))
            agent.tool_complete_callback = lambda cid, name, args, res: completed.append((cid, name, res))
            try:
                before_threads = threading.active_count()
                result = agent.run_conversation('hello를 대문자로 바꿔줘')
                self.assertEqual(result['final_response'], '결과는 HELLO다냐.')
                self.assertEqual(len(received_payloads), 2)
                self.assertEqual(received_payloads[0][0], '/v1/responses')
                self.assertFalse(received_payloads[0][1].get('store', True))
                self.assertEqual(received_payloads[0][1]['reasoning']['effort'], 'low')
                self.assertEqual(len(started), 1)
                self.assertEqual(started[0][1], 'echo_tool')
                self.assertEqual(len(completed), 1)
                self.assertIn('HELLO', completed[0][2])
                self.assertTrue(any('확인' in s for s in interims))
                # No background prepare_ahead threads leaked.
                time.sleep(0.05)
                self.assertLessEqual(threading.active_count(), before_threads)
            finally:
                agent.close()
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=5)

    def test_reasoning_rejection_and_oversized_image_retry(self):
        from PIL import Image
        from yaniko_runtime.wire import build_responses_payload, send_request

        img = Image.new('RGB', (800, 800), color=(120, 40, 200))
        buf = io.BytesIO()
        img.save(buf, format='PNG')
        b64 = base64.b64encode(buf.getvalue()).decode('ascii')

        attempts = []

        class RetryHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                attempts.append(body)
                if len(attempts) == 1 and 'reasoning' in body:
                    err = json.dumps({'error': {'message': 'Unsupported reasoning effort parameter'}}).encode()
                    self.send_response(400)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                if len(attempts) == 2:
                    err = json.dumps({'error': {'message': 'image payload too large'}}).encode()
                    self.send_response(413)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                ok = json.dumps({'status': 'completed', 'output': [
                    {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': '복구 성공'}]}
                ]}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(ok)))
                self.end_headers()
                self.wfile.write(ok)

            def log_message(self, *_):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), RetryHandler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            messages = [
                {'role': 'system', 'content': 'sys'},
                {'role': 'user', 'content': [
                    {'type': 'text', 'text': '이 이미지 봐줘'},
                    {'type': 'image_url', 'image_url': {'url': f'data:image/png;base64,{b64}'}},
                ]},
            ]
            payload = build_responses_payload(
                'deepseek-flash', messages, [], reasoning_config={'enabled': True, 'effort': 'high'})
            resp = send_request(
                f'http://127.0.0.1:{server.server_port}/v1', 'yaniko-bot-proxy', 'codex_responses', payload, timeout=10)
            self.assertEqual(resp.text, '복구 성공')
            self.assertEqual(len(attempts), 3)
            self.assertNotIn('reasoning', attempts[1])
            self.assertLess(len(json.dumps(attempts[2])), len(json.dumps(attempts[1])))
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=5)

    def test_chat_completions_mode_for_voice_agent(self):
        from yaniko_runtime.agent import YanikoAgent
        from yaniko_runtime.tools import ToolRegistry

        paths = []

        class ChatHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                paths.append((self.path, body))
                if len(paths) == 1:
                    resp = {'choices': [{'finish_reason': 'tool_calls', 'message': {
                        'role': 'assistant', 'content': '',
                        'tool_calls': [{'id': 'tc_1', 'type': 'function',
                                        'function': {'name': 'voice_quote', 'arguments': '{"symbol":"AAPL"}'}}],
                    }}]}
                else:
                    resp = {'choices': [{'finish_reason': 'stop', 'message': {
                        'role': 'assistant', 'content': '애플 주가 확인했어요.',
                    }}]}
                raw = json.dumps(resp, ensure_ascii=False).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), ChatHandler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            reg = ToolRegistry()
            reg.register(
                name='voice_quote', toolset='voice',
                schema={'name': 'voice_quote', 'description': 'quote',
                        'parameters': {'type': 'object', 'properties': {'symbol': {'type': 'string'}},
                                       'required': ['symbol'], 'additionalProperties': False}},
                handler=lambda args, **_kw: json.dumps({'symbol': args['symbol'], 'price': 200}),
            )
            agent = YanikoAgent(
                model='deepseek/deepseek-flash', provider='custom', api_mode='chat_completions',
                base_url=f'http://127.0.0.1:{server.server_port}/v1', api_key='k',
                reasoning_config={'enabled': False},
                registry=reg, enabled_toolsets=['voice'],
                max_iterations=3, run_budget_seconds=15,
                load_soul_identity=False,
            )
            try:
                out = agent.run_conversation('애플 주가')
                self.assertEqual(out['final_response'], '애플 주가 확인했어요.')
                self.assertEqual(paths[0][0], '/v1/chat/completions')
            finally:
                agent.close()
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=5)

    def test_multimodal_list_user_message_and_parallel_tool_calls(self):
        from yaniko_runtime.agent import YanikoAgent
        from yaniko_runtime.tools import ToolRegistry

        received = []

        class MultiHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                received.append(body)
                if len(received) == 1:
                    out = [
                        {'type': 'function_call', 'call_id': f'c{i}', 'name': 'web_search',
                         'arguments': json.dumps({'query': f'q{i}'})}
                        for i in (1, 2, 3)
                    ]
                else:
                    out = [{'type': 'message', 'role': 'assistant',
                            'content': [{'type': 'output_text', 'text': '병렬 완료'}]}]
                raw = json.dumps({'status': 'completed', 'output': out}, ensure_ascii=False).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), MultiHandler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            reg = ToolRegistry()
            def slow_search(args, **_kw):
                time.sleep(0.22)
                return json.dumps({'q': args['query']})
            reg.register(
                name='web_search', toolset='web',
                schema={'name': 'web_search', 'description': 's',
                        'parameters': {'type': 'object', 'properties': {'query': {'type': 'string'}},
                                       'required': ['query'], 'additionalProperties': False}},
                handler=slow_search,
            )
            agent = YanikoAgent(
                model='deepseek-flash', provider='custom', api_mode='codex_responses',
                base_url=f'http://127.0.0.1:{server.server_port}/v1', api_key='k',
                reasoning_config={'enabled': False}, registry=reg, enabled_toolsets=['web'],
                max_iterations=4, run_budget_seconds=10, load_soul_identity=False,
            )
            try:
                parts = [
                    {'type': 'input_text', 'text': '사진 봐줘'},
                    {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}},
                ]
                t0 = time.monotonic()
                res = agent.run_conversation(parts)
                elapsed = time.monotonic() - t0
                self.assertEqual(res['final_response'], '병렬 완료')
                # Multimodal parts preserved as input_text + input_image (not str(list))
                first_user = received[0]['input'][0]
                self.assertEqual(first_user['role'], 'user')
                self.assertEqual(first_user['content'][0], {'type': 'input_text', 'text': '사진 봐줘'})
                self.assertEqual(first_user['content'][1], {'type': 'input_image', 'image_url': 'data:image/png;base64,AAAA'})
                # 3 x 0.22s calls ran in parallel (< 0.55s) and preserved exact call order
                self.assertLess(elapsed, 0.55, f'expected parallel execution, took {elapsed:.2f}s')
                tool_outs = [item for item in received[1]['input'] if item.get('type') == 'function_call_output']
                self.assertEqual([item['call_id'] for item in tool_outs], ['c1', 'c2', 'c3'])
            finally:
                agent.close()
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=5)


class DiscordTurnIntegrationTests(unittest.TestCase):
    def test_discord_turn_create_agent_without_hermes(self):
        import yaml
        import model_profiles

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for leaf in ('cron', 'sessions', 'logs', 'memories'):
                (home / leaf).mkdir()
            (home / 'SOUL.md').write_text((ROOT / 'config/yaniko/SOUL.md').read_text(encoding='utf-8'), encoding='utf-8')
            cfg_text = (ROOT / 'config/yaniko/config.yaml').read_text(encoding='utf-8')
            selection = home / 'model-profile.json'
            orig_sel = model_profiles.selection_path
            orig_env = {k: os.environ.get(k) for k in ('HERMES_HOME', 'HOME')}
            try:
                os.environ['HERMES_HOME'] = str(home)
                os.environ['HOME'] = str(home)
                model_profiles.selection_path = lambda: selection
                spec = importlib.util.spec_from_file_location('discord_turn_rt', SCRIPTS_DIR / 'discord-turn.py')
                runner = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(runner)

                for alias in model_profiles.SELECTABLE_PROFILES:
                    cfg = yaml.safe_load(cfg_text)
                    cfg['model'] = model_profiles.model_config(model_profiles.PROFILES[alias])
                    (home / 'config.yaml').write_text(yaml.safe_dump(cfg), encoding='utf-8')
                    selection.write_text(json.dumps({'profile': alias}), encoding='utf-8')
                    agent = runner.create_agent()
                    try:
                        self.assertEqual(len(agent.tools), 16)
                        self.assertEqual(runner.memory_snapshot(agent), ((), ()))
                        kwargs = agent._build_api_kwargs([{'role': 'user', 'content': 'hi'}], [])
                        self.assertEqual(kwargs['model'], agent.model)
                    finally:
                        agent.close()

                brief_agent = runner.create_agent(brief_match=True)
                try:
                    self.assertEqual(brief_agent.valid_tool_names, {'memory'})
                finally:
                    brief_agent.close()

                dafeiyu = runner.create_agent('deepseek', persona='dafeiyu')
                try:
                    self.assertIn('다페이위', dafeiyu.ephemeral_system_prompt or '')
                finally:
                    dafeiyu.close()
            finally:
                model_profiles.selection_path = orig_sel
                for k, v in orig_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v


if __name__ == '__main__':
    unittest.main()
