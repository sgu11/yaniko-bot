import importlib.util
import io
import contextlib
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/yaniko'))
import generated_image
import image_tasks
spec = importlib.util.spec_from_file_location('discord_worker', ROOT / 'scripts/yaniko/discord-worker.py')
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)

ECHO_RESIDENT = '''import json, sys
for raw in sys.stdin.buffer:
    request = json.loads(raw)
    sequence = request['sequence']
    def emit(event):
        print(json.dumps({'sequence': sequence, **event}, ensure_ascii=False), flush=True)
    emit({'type': 'final', 'ok': True, 'text': request['query']})
'''


def local_process(code=ECHO_RESIDENT):
    return subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)


def close_process(proc):
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=3)
    proc.stdin.close()
    proc.stdout.close()


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__('localhost', timeout=3)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.connect(self.path)


class WorkerTests(unittest.TestCase):
    def test_fixed_launch_no_prompt_in_argv_or_secrets(self):
        argv = w.launch_args('testnonce')
        self.assertEqual(argv[-3:], ['hermes', '/opt/yaniko-bot/discord-turn.py', '--serve'])
        self.assertIn('yaniko.discord.request=testnonce', argv)
        self.assertEqual(set(w.ENV), {'HOME', 'PATH', 'XDG_RUNTIME_DIR', 'DOCKER_HOST'})
        self.assertEqual(w.ENV['DOCKER_HOST'], 'unix:///run/user/1003/docker.sock')

    def test_response_rejects_noise_ansi_and_extra_fields(self):
        self.assertEqual(w.decode_output(b'{"text":"ok"}'), {'ok': True, 'text': 'ok'})
        for raw in (b'progress\n{"text":"ok"}', b'{"text":""}',
                    b'{"text":"ok","history":[]}', b'{"text":"\\u001b[31m"}',
                    b'{"text":"\\ud800"}', b'null'):
            with self.assertRaises(w.TurnError):
                w.decode_output(raw)

    def test_runner_reports_raw_tool_markup_as_a_distinct_error(self):
        event = b'{"sequence":1,"type":"error","ok":false,"error_category":"raw_tool_markup"}'
        with self.assertRaises(w.TurnError) as caught:
            w.decode_event(event, 1)
        self.assertEqual(caught.exception.category, 'raw_tool_markup')

    def test_cli_or_worker_collision(self):
        for index in (0, 1):
            states = [subprocess.CompletedProcess([], 0, b''), subprocess.CompletedProcess([], 0, b'')]
            states[index] = subprocess.CompletedProcess([], 0, b'occupied')
            with mock.patch.object(w, 'small_command', side_effect=states):
                with self.assertRaises(w.TurnError) as caught:
                    w.ensure_idle()
                self.assertEqual(caught.exception.category, 'busy')

    def test_runtime_failure_not_interpreted_as_idle(self):
        with mock.patch.object(w, 'small_command', return_value=subprocess.CompletedProcess([], 1, b'')):
            with self.assertRaises(w.TurnError):
                w.ensure_idle()

    def test_cleanup_only_nonce_owned_container(self):
        for actual, expected in ((b'foreign', 2), (b'ours\n', 3)):
            replies = [subprocess.CompletedProcess([], 0, actual)]
            if actual == b'ours\n':
                replies.append(subprocess.CompletedProcess([], 0, b''))
            replies.append(subprocess.CompletedProcess([], 0, b'foreign' if actual == b'foreign' else b''))
            with mock.patch.object(w, 'small_command', side_effect=replies) as run:
                self.assertEqual(w.cleanup_owned('ours'), actual == b'ours\n')
                self.assertEqual(run.call_count, expected)
                if expected == 3:
                    self.assertEqual(run.call_args_list[1].args[0], ['rm', '--force', w.CONTAINER])
                else:
                    self.assertTrue(all(call.args[0][0] != 'rm' for call in run.call_args_list))

    def test_cleanup_requires_verified_absence_and_protected_receipt(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch.object(w, 'LOCK_PATH', str(Path(directory) / 'lock')), \
             mock.patch.object(w, 'OWNER_PATH', str(Path(directory) / 'owner')):
            nonce = 'a' * 32
            self.assertIsNone(w.read_owner())
            w.write_owner(nonce)
            self.assertEqual(w.read_owner(), nonce)
            with mock.patch.object(w, 'cleanup_owned', return_value=False):
                with self.assertRaises(w.TurnError):
                    w.cleanup_resident()
            self.assertEqual(w.read_owner(), nonce)
            with mock.patch.object(w, 'cleanup_owned', return_value=True):
                w.cleanup_resident()
            self.assertIsNone(w.read_owner())
            w.write_owner(nonce)
            Path(w.OWNER_PATH).chmod(0o644)
            with self.assertRaises(w.TurnError):
                w.read_owner()

    def test_lock_contention_and_unsafe_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = str(Path(directory) / 'lock')
            with mock.patch.object(w, 'LOCK_PATH', lock):
                with w.turn_lock():
                    with self.assertRaises(w.TurnError) as caught:
                        with w.turn_lock():
                            pass
                    self.assertEqual(caught.exception.category, 'busy')
                Path(lock).chmod(0o666)
                with self.assertRaises(w.TurnError):
                    with w.turn_lock():
                        pass

    def test_timeout_output_limit_and_cancel(self):
        cases = [('import time; time.sleep(5)', 'TURN_TIMEOUT', 0.05, 'timeout', False),
                 ('import sys; sys.stdin.buffer.readline(); print("x"*20000, flush=True)', 'MAX_OUTPUT', 4096, 'output_limit', False),
                 ('import time; time.sleep(5)', 'TURN_TIMEOUT', 2, 'stopping', True)]
        for code, setting, value, category, cancelled in cases:
            proc = local_process(code)
            event = threading.Event()
            if cancelled:
                event.set()
            try:
                with mock.patch.object(w, setting, value):
                    with self.assertRaises(w.TurnError) as caught:
                        w.exchange(proc, 'query', None, 1, event)
                    self.assertEqual(caught.exception.category, category)
            finally:
                close_process(proc)

    def test_event_validation_rejects_stale_sequence_private_fields_and_bad_metrics(self):
        for event in ({'sequence': 2, 'type': 'delta', 'text': 'old'},
                      {'sequence': True, 'type': 'final', 'ok': True, 'text': 'old'},
                      {'sequence': 1, 'type': 'delta', 'text': '\ud800'},
                      {'sequence': 1, 'type': 'delta', 'text': '\x1bsecret'},
                      {'sequence': 1, 'type': 'delta', 'text': '\x7f'},
                      {'sequence': 1, 'type': 'delta', 'text': 'x', 'tool': 'secret'},
                      {'sequence': 1, 'type': 'final', 'ok': True, 'text': 'x', 'history': []},
                      {'sequence': 1, 'type': 'reasoning', 'text': 'secret'},
                      {'sequence': 1, 'type': 'metrics', 'init_ms': 1, 'turn_ms': 2,
                       'first_delta_ms': None, 'tool_calls_started': 'secret'}):
            with self.subTest(event=event), self.assertRaises(w.TurnError) as caught:
                w.decode_event(json.dumps(event).encode(), 1)
            self.assertEqual(caught.exception.category, 'invalid_worker_output')
        raw = json.dumps({'sequence': 1, 'type': 'error', 'ok': False,
                          'error_category': 'model_http_failed', 'upstream_status': 429}).encode()
        with self.assertRaises(w.TurnError) as caught:
            w.decode_event(raw, 1)
        self.assertEqual((caught.exception.category, caught.exception.upstream_status), ('model_http_failed', 429))

    def test_metrics_are_numeric_only_and_do_not_enter_http_result(self):
        code = ECHO_RESIDENT.replace("emit({'type': 'final'", "emit({'type':'metrics','init_ms':3,'turn_ms':8,'tool_calls_started':1,'tool_calls_completed':1,'tool_ms':2})\n    emit({'type': 'final'")
        proc = local_process(code)
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                result = w.exchange(proc, 'PRIVATE prompt', None, 1, threading.Event())
            self.assertEqual(result, {'ok': True, 'text': 'PRIVATE prompt'})
            self.assertEqual(json.loads(output.getvalue()), {'category': 'resident_turn', 'init_ms': 3,
                             'turn_ms': 8, 'tool_calls_started': 1, 'tool_calls_completed': 1, 'tool_ms': 2})
            self.assertNotIn('PRIVATE', output.getvalue())
        finally:
            close_process(proc)


class ResidentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(mock.patch.object(w, 'LOCK_PATH', str(Path(self.temp.name) / 'lock')))
        self.stack.enter_context(mock.patch.object(w, 'OWNER_PATH', str(Path(self.temp.name) / 'owner')))
        self.stack.enter_context(mock.patch.object(w, 'ensure_idle'))
        self.cleanup = self.stack.enter_context(mock.patch.object(w, 'cleanup_owned', return_value=True))
        self.launch = self.stack.enter_context(mock.patch.object(w, 'launch_args', return_value=[sys.executable, '-c', ECHO_RESIDENT]))
        self.resident = w.Resident()

    def tearDown(self):
        self.resident.close()
        self.stack.close()
        self.temp.cleanup()

    def test_reuse_holds_lifetime_lock_and_close_cleans_owned_runtime(self):
        cancel = threading.Event()
        self.assertEqual(self.resident.run('one', None, cancel), {'ok': True, 'text': 'one'})
        pid, nonce = self.resident.proc.pid, self.resident.nonce
        self.assertEqual(w.read_owner(), nonce)
        with self.assertRaises(w.TurnError) as caught:
            with w.turn_lock():
                pass
        self.assertEqual(caught.exception.category, 'busy')
        self.assertEqual(self.resident.run('two', None, cancel), {'ok': True, 'text': 'two'})
        self.assertEqual(self.resident.proc.pid, pid)
        self.launch.assert_called_once()
        self.resident.close()
        self.cleanup.assert_called_once_with(nonce)
        self.assertIsNone(w.read_owner())
        with w.turn_lock():
            pass

    def test_timeout_drops_resident_without_retry_next_query_recovers(self):
        self.launch.side_effect = [[sys.executable, '-c', 'import time; time.sleep(10)'],
                                   [sys.executable, '-c', ECHO_RESIDENT]]
        with mock.patch.object(w, 'TURN_TIMEOUT', .03):
            with self.assertRaises(w.TurnError) as caught:
                self.resident.run('first', None, threading.Event())
        self.assertEqual(caught.exception.category, 'timeout')
        self.assertEqual(self.launch.call_count, 1)
        self.assertIsNone(self.resident.proc)
        self.assertIsNone(w.read_owner())
        self.assertEqual(self.resident.run('next', None, threading.Event()), {'ok': True, 'text': 'next'})
        self.assertEqual(self.launch.call_count, 2)

    def test_busy_cancel_and_failed_exchange_do_not_leave_owned_container(self):
        self.resident.slot.acquire()
        try:
            with self.assertRaises(w.TurnError) as caught:
                self.resident.run('busy', None, threading.Event())
            self.assertEqual(caught.exception.category, 'busy')
        finally:
            self.resident.slot.release()
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(w.TurnError) as caught:
            self.resident.run('stopping', None, cancel)
        self.assertEqual(caught.exception.category, 'stopping')
        self.launch.assert_not_called()
        with mock.patch.object(w, 'exchange', side_effect=BrokenPipeError()):
            with self.assertRaises(BrokenPipeError):
                self.resident.run('disconnect', None, threading.Event())
        self.assertIsNone(self.resident.proc)
        self.assertIsNone(w.read_owner())
        self.cleanup.assert_called_once()


class StoredModelTests(unittest.TestCase):
    def test_astra_uses_openai_responses_and_survives_restart(self):
        profile = w.PROFILES['astra']
        self.assertEqual((profile['model'], profile['api_model'], profile['path']),
                         ('gpt-6.3-astra', 'openai/gpt-6.3-astra', '/v1/responses'))
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, {'STATE_DIRECTORY': directory}):
            with w.Server(str(Path(directory) / 'first.sock'), w.Handler) as server:
                server.select_model('astra')
            with w.Server(str(Path(directory) / 'second.sock'), w.Handler) as server:
                self.assertEqual(server.profile, 'astra')


    def test_stored_models_migrate_without_reopening_retired_choices(self):
        replacements = {'muse': 'ember', 'astra-fast': 'astra'}
        for alias in (set(w.PROFILES) | w.RETIRED_PROFILES) - {'deepseek', 'deepseek-fast', 'astra', 'ember', 'helium'}:
            with self.subTest(alias=alias), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'model.json'
                state = {'profile': alias, 'default': w.selected_profile()['name']}
                path.write_text(json.dumps(state))
                path.chmod(0o600)
                with mock.patch.dict(os.environ, {'STATE_DIRECTORY': directory}):
                    with w.Server(str(Path(directory) / 'worker.sock'), w.Handler) as server:
                        self.assertEqual(server.profile, replacements.get(alias, state['default']))
                        with self.assertRaises(ValueError):
                            server.select_model(alias)
                self.assertEqual(json.loads(path.read_text()), state)


    def test_retired_image_restores_default_and_cannot_be_selected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'image-model.json'
            default = w.selected_image_profile()['name']
            state = {'profile': 'grok-imagine', 'default': default}
            path.write_text(json.dumps(state))
            path.chmod(0o600)
            with mock.patch.dict(os.environ, {'STATE_DIRECTORY': directory}):
                with w.Server(str(Path(directory) / 'worker.sock'), w.Handler) as server:
                    self.assertEqual(server.image_profile, default)
                    with self.assertRaises(ValueError):
                        server.select_model('grok-imagine', image=True)
            self.assertEqual(json.loads(path.read_text()), state)


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / 'worker.sock')
        self.server = w.Server(self.path, w.Handler)
        self.server.run_turn = lambda query, images, cancel, **kwargs: {'ok': True, 'text': query}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def test_direct_image_endpoint_is_explicit_and_bounded(self):
        image = {'mime': 'image/jpeg', 'b64': 'QUJD'}
        self.server.resident.run = mock.Mock(return_value={'ok': True, 'text': '완료'})
        self.server.run_turn = mock.Mock(side_effect=AssertionError('chat path'))
        self.assertEqual(self.request({'query': '바꿔줘', 'images': [image]}, '/v1/image-edit')[0], 200)
        self.server.resident.run.assert_called_once_with('바꿔줘', [image], self.server.cancel, image_edit=True, image_profile=self.server.image_profile)
        self.server.run_turn.assert_not_called()
        for payload in ({'query': 'x'}, {'query': 'x', 'images': [image, image]},
                        {'query': 'x' * 4001, 'images': [image]}):
            self.assertEqual(self.request(payload, '/v1/image-edit')[0], 400)
        self.assertEqual(self.server.resident.run.call_count, 1)

    def request(self, payload, path='/v1/chat'):
        client = UnixHTTP(self.path)
        client.request('POST', path, json.dumps(payload), {'Content-Type': 'application/json'})
        response = client.getresponse()
        result = response.status, json.loads(response.read())
        client.close()
        return result

    def test_image_task_only_on_edit_route_and_forwarded(self):
        image = {'mime': 'image/jpeg', 'b64': 'QUJD'}
        self.server.resident.run = mock.Mock(return_value={'ok': True, 'text': '완료'})
        for task in ('translate', 'inpaint', 'variation'):
            payload = {'query': '바꿔줘', 'images': [image], 'image_task': task}
            self.assertEqual(self.request(payload)[0], 400)
            self.assertEqual(self.request(payload, '/v1/image-edit')[0], 200)
            self.server.resident.run.assert_called_with('바꿔줘', [image], self.server.cancel,
                                                        image_edit=True, image_task=task, image_profile=self.server.image_profile)
        self.assertEqual(self.request({'query': 'x', 'images': [image],
                                       'image_task': 'unknown'}, '/v1/image-edit')[0], 400)

    def test_http_contract_and_single_slot(self):
        self.assertEqual(self.request({'query': '검색'})[0], 200)
        self.assertEqual(self.request({'query': 'x', 'path': '/tmp/a'})[0], 400)
        self.assertEqual(self.request({'query': 'x'}, '/v1/chat?model=evil')[0], 404)
        # On macOS Unix sockets, sending the body races the server's close.
        client = UnixHTTP(self.path)
        try:
            client.putrequest('POST', '/v1/chat')
            client.putheader('Content-Type', 'application/json')
            client.putheader('Content-Length', str(w.MAX_BODY + 1))
            client.endheaders()
            response = client.getresponse()
            self.assertEqual(response.status, 413)
            response.read()
        finally:
            client.close()
        self.server.slot.acquire()
        try:
            self.assertEqual(self.request({'query': 'x'}), (429, {'ok': False, 'error_category': 'busy'}))
        finally:
            self.server.slot.release()

    def test_hourly_limit(self):
        with mock.patch.object(w, 'MAX_PER_HOUR', 1):
            self.assertEqual(self.request({'query': 'first'})[0], 200)
            self.assertEqual(self.request({'query': 'second'}), (429, {'ok': False, 'error_category': 'hourly_limit'}))

    def test_error_does_not_return_exception_details(self):
        self.server.run_turn = mock.Mock(side_effect=RuntimeError('PRIVATE'))
        self.assertEqual(self.request({'query': 'x'}), (502, {'ok': False, 'error_category': 'runtime_unavailable'}))

    def test_final_response_is_one_json_document_with_content_length(self):
        client = UnixHTTP(self.path)
        try:
            client.request('POST', '/v1/chat', json.dumps({'query': '완성 답변'}), {'Content-Type': 'application/json'})
            response = client.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader('Content-Type'), 'application/json')
            body = response.read()
            self.assertEqual(int(response.getheader('Content-Length')), len(body))
            self.assertEqual(json.loads(body), {'ok': True, 'text': '완성 답변'})
        finally:
            client.close()

    def test_stream_request_is_rejected_before_inference(self):
        self.server.run_turn = mock.Mock()
        for value in (True, False):
            self.assertEqual(self.request({'query': 'x', 'stream': value}),
                             (400, {'ok': False, 'error_category': 'invalid_request'}))
        self.server.run_turn.assert_not_called()

    def test_readonly_status_has_only_live_state_booleans(self):
        for path, status, inflight in (('/v1/status', 200, False), ('/v1/status', 200, True),
                                       ('/v1/status?detail=1', 404, False)):
            client = UnixHTTP(self.path)
            if inflight:
                self.server.slot.acquire()
            try:
                client.request('GET', path)
                response = client.getresponse()
                self.assertEqual(response.status, status)
                body = json.loads(response.read())
                if status == 200:
                    self.assertEqual(body, {'resident': False, 'inflight': inflight, 'stopping': False})
            finally:
                if inflight:
                    self.server.slot.release()
                client.close()


class RunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('discord_turn', ROOT / 'scripts/yaniko/discord-turn.py')
        cls.runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.runner)

    def test_missing_provider_runtime_and_bad_input_emit_no_details(self):
        script = str(ROOT / 'scripts/yaniko/discord-turn.py')
        for raw in (b'{"query":"PRIVATE marker"}', b'{broken PRIVATE marker'):
            run = subprocess.run([sys.executable, script], input=raw, capture_output=True, timeout=5)
            self.assertNotEqual(run.returncode, 0)
            self.assertEqual(run.stdout, b'{"error_category":"initialization_failed"}'
                             if raw.startswith(b'{"query"') else b'')
            self.assertNotIn(b'PRIVATE', run.stdout)
            self.assertEqual(run.stderr, b'')
        run = subprocess.run([sys.executable, script, '--serve'],
                             input=b'{"sequence":1,"query":"PRIVATE"}\n',
                             capture_output=True, timeout=5)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(json.loads(run.stdout), {'sequence': 1, 'type': 'error',
                         'ok': False, 'error_category': 'initialization_failed'})
        self.assertEqual(run.stderr, b'')

    def test_effective_tools_must_match_exact_allowlist(self):
        names = {'web_search', 'web_extract', 'cpa_x_search', 'x_read_post', 'x_account_timeline', 'memory', 'convert_time', 'generate_image', 'get_market_history', 'get_statistics', 'render_chart', 'render_pele', 'render_table', 'geocode_place', 'get_route', 'render_map'}
        def agent(selected, *, brief_match=False):
            return SimpleNamespace(tools=[{'function': {'name': name}} for name in selected],
                                   valid_tool_names=set(selected), _lab_brief_match=brief_match)
        self.runner.verify_tools(agent(names))
        for changed in (names | {'terminal'}, names - {'cpa_x_search'}, {'tool_search'}):
            with self.assertRaises(ValueError):
                self.runner.verify_tools(agent(changed))
        brief_names = {'memory'}
        self.runner.verify_tools(agent(brief_names, brief_match=True))
        with self.assertRaises(ValueError):
            self.runner.verify_tools(agent(names, brief_match=True))

    def test_brief_match_searches_overlap_and_keep_completed_evidence(self):
        import io
        import threading
        import time
        both = threading.Barrier(2)
        release = threading.Event()
        started = time.monotonic()
        turn = self.runner.TurnResult(io.BytesIO(), 1, started)
        query = ('요청 기준 한국 시각: 2026-11-18T20:00:00+09:00\n현재 사용자 메시지(JSON):\n'
                 '{"user":"LCK 경기에서 패배 책임이 크게 언급된 선수는?"}')

        def search(text, *, timeout):
            assert 'LCK' in text and 0 < timeout <= 0.1
            both.wait(timeout=0.5)
            if '리뷰' in text:
                release.wait(timeout=1.0)
                return {'success': False, 'error': 'late'}
            return {'success': True, 'data': {'web': [
                {'title': '합성 경기 기록', 'url': 'https://example.com', 'description': '경기 결과'}]}}

        try:
            with mock.patch.object(self.runner, 'BRIEF_MATCH_SEARCH_SECONDS', 0.1):
                provider = SimpleNamespace(search_brief=search)
                evidence = self.runner.brief_match_evidence(query, turn, provider, started + 1.0)
            self.assertIn('합성 경기 기록', evidence)
            self.assertEqual(turn.tool_calls_started, 2)
            self.assertEqual(turn.web_outcomes, {'web_search_ok': 1})
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            release.set()

        official = ('[](https://lolesports.com/vod/123456789012345678/1)\n'
                    'AAA![Alpha](https://example.com/a.png)\n3\n1\n'
                    '![Beta](https://example.com/b.png)BBB')
        self.assertEqual(self.runner.worlds_match_record(official), ('123456789012345678', 'Alpha 3–1 Beta'))

    def test_memory_survives_new_temporary_home_and_rejects_symlink_target(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ):
            root = Path(directory)
            memory = root / 'persistent'
            for index in range(2):
                home = root / str(index)
                home.mkdir()
                with mock.patch.object(self.runner, 'MEMORY_DIR', memory), \
                     mock.patch.object(self.runner.tempfile, 'mkdtemp', return_value=str(home)):
                    self.runner.prepare_home()
                target = home / 'memories' / 'USER.md'
                if index == 0:
                    target.write_text('[discord_user_id=123] 합성 사용자: 차를 좋아함', encoding='utf-8')
                else:
                    self.assertIn('합성 사용자', target.read_text(encoding='utf-8'))
                self.assertEqual(list((home / 'sessions').iterdir()), [])
            self.assertEqual(memory.stat().st_mode & 0o777, 0o700)
            link = root / 'redirect'
            link.symlink_to(memory)
            home = root / 'blocked'
            home.mkdir()
            with mock.patch.object(self.runner, 'MEMORY_DIR', link), \
                 mock.patch.object(self.runner.tempfile, 'mkdtemp', return_value=str(home)), \
                 self.assertRaises(self.runner.TurnFailure):
                self.runner.prepare_home()

    def test_resident_refreshes_memory_before_next_turn_without_recreating_agent(self):
        agent = mock.Mock(_lab_capabilities='', _memory_store=SimpleNamespace(memory_entries=[], user_entries=[]))
        def answer(query):
            if query == 'save':
                agent._memory_store.user_entries.append('합성 개인 기억')
            else:
                agent._invalidate_system_prompt.assert_called_once_with()
            return {'final_response': 'ok'}
        agent.run_conversation.side_effect = answer
        with mock.patch.object(self.runner, 'create_agent', return_value=agent) as create, \
             mock.patch.object(self.runner, 'verify_tools'):
            self.assertEqual(self.runner.serve(io.BytesIO(
                b'{"sequence":1,"query":"save"}\n{"sequence":2,"query":"recall"}\n'), io.BytesIO()), 0)
        create.assert_called_once_with()
        agent._invalidate_system_prompt.assert_called_once_with()

    def test_resident_reuses_agent_without_persisted_or_accumulating_history(self):
        agent = mock.Mock(_lab_capabilities='', _memory_store=SimpleNamespace(memory_entries=[], user_entries=[]))
        def answer(query):
            self.assertIsNone(agent.stream_delta_callback)
            self.assertIsNone(agent.tool_gen_callback)
            agent.tool_start_callback('synthetic', 'web_search', {})
            agent.tool_complete_callback('synthetic', 'web_search', {}, 'private synthetic result')
            return {'final_response': query}
        agent.run_conversation.side_effect = answer
        inputs = b'{"sequence":1,"query":"one"}\n{"sequence":2,"query":"two"}\n'
        output = io.BytesIO()
        with mock.patch.object(self.runner, 'create_agent', return_value=agent) as create, \
             mock.patch.object(self.runner, 'verify_tools') as verify:
            self.assertEqual(self.runner.serve(io.BytesIO(inputs), output), 0)
        create.assert_called_once_with()
        self.assertEqual([call.args for call in agent.run_conversation.call_args_list], [('one',), ('two',)])
        self.assertTrue(all(not call.kwargs for call in agent.run_conversation.call_args_list))
        self.assertEqual(verify.call_count, 2)
        agent.close.assert_called_once_with()
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([(e['sequence'], e['text']) for e in events if e['type'] == 'final'], [(1, 'one'), (2, 'two')])
        metrics = [e for e in events if e['type'] == 'metrics']
        self.assertEqual([e['type'] for e in events], ['metrics', 'final', 'metrics', 'final'])
        self.assertEqual(metrics[1]['init_ms'], 0)
        self.assertEqual([e['tool_calls_started'] for e in metrics], [1, 1])
        self.assertIsNone(agent.stream_delta_callback)
        self.assertIsNone(agent._stream_callback)

    def test_resident_failure_emits_no_exception_text_and_stops_before_next_query(self):
        agent = mock.Mock(_lab_capabilities='', _memory_store=SimpleNamespace(memory_entries=[], user_entries=[]))
        agent.run_conversation.side_effect = RuntimeError('PRIVATE error')
        output = io.BytesIO()
        with mock.patch.object(self.runner, 'create_agent', return_value=agent), mock.patch.object(self.runner, 'verify_tools'):
            self.assertEqual(self.runner.serve(io.BytesIO(b'{"sequence":1,"query":"PRIVATE"}\n{"sequence":2,"query":"next"}\n'), output), 1)
        agent.run_conversation.assert_called_once()
        self.assertEqual(agent.run_conversation.call_args.args, ('PRIVATE',))
        self.assertEqual(json.loads(output.getvalue()), {'sequence': 1, 'type': 'error', 'ok': False, 'error_category': 'conversation_failed'})
        agent.close.assert_called_once_with()

    def test_resident_rejects_sequence_mismatch_and_invalid_final_text(self):
        output = io.BytesIO()
        with mock.patch.object(self.runner, 'create_agent') as create:
            self.assertEqual(self.runner.serve(io.BytesIO(b'{"sequence":2,"query":"x"}\n'), output), 2)
        create.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())['error_category'], 'invalid_request')
        for invalid in (1, {}, ['text'], '\x1bprivate', '\x7f', '\ud800', 'x' * 65537):
            output = io.BytesIO()
            turn = self.runner.TurnResult(output, 1, time.monotonic())
            with self.assertRaises(self.runner.TurnFailure):
                turn.finish({'final_response': invalid}, 0)
            self.assertEqual(output.getvalue(), b'')

    def test_tool_round_emits_nothing_until_final_answer(self):
        agent = mock.Mock(_lab_capabilities='', _memory_store=SimpleNamespace(memory_entries=[], user_entries=[]))
        output = io.BytesIO()
        def answer(query):
            self.assertIsNone(agent.stream_delta_callback)
            self.assertEqual(output.getvalue(), b'')
            self.assertIsNone(agent.tool_gen_callback)
            agent.tool_start_callback('synthetic', 'web_search', {})
            agent.tool_complete_callback('synthetic', 'web_search', {}, 'private synthetic result')
            self.assertEqual(output.getvalue(), b'')
            return {'final_response': '검색 결과 답변'}
        agent.run_conversation.side_effect = answer
        with mock.patch.object(self.runner, 'create_agent', return_value=agent), mock.patch.object(self.runner, 'verify_tools'):
            self.assertEqual(self.runner.serve(io.BytesIO(b'{"sequence":1,"query":"search"}\n'), output), 0)
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([e['type'] for e in events], ['metrics', 'final'])
        self.assertEqual(events[-1]['text'], '검색 결과 답변')
        self.assertEqual(events[0]['tool_calls_started'], 1)

    def test_resident_image_turn_keeps_text_memory(self):
        import base64
        from PIL import Image
        buffer = io.BytesIO()
        Image.new('RGB', (8, 8), 'blue').save(buffer, 'PNG')
        encoded = base64.b64encode(buffer.getvalue()).decode()
        agent = mock.Mock(_lab_capabilities='', _memory_store=SimpleNamespace(memory_entries=[], user_entries=[]))
        agent.run_conversation.side_effect = lambda *args, **kwargs: {'final_response': '번역 결과'}
        frame = json.dumps({'sequence': 1, 'query': '표 번역해줘',
                            'images': [{'mime': 'image/png', 'b64': encoded}]},
                           ensure_ascii=False).encode() + b'\n'
        output = io.BytesIO()
        with mock.patch.object(self.runner, 'create_agent', return_value=agent), \
             mock.patch.object(self.runner, 'verify_tools'):
            self.assertEqual(self.runner.serve(io.BytesIO(frame), output), 0)
        positional, keywords = agent.run_conversation.call_args
        self.assertEqual(len(positional), 1)
        self.assertEqual(positional[0][0], {'type': 'input_text', 'text': '표 번역해줘'})
        self.assertEqual(positional[0][1]['type'], 'image_url')
        self.assertNotIn(encoded, json.dumps(positional[0][0]))
        self.assertEqual(keywords, {'persist_user_message': '표 번역해줘'})
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(events[-1]['text'], '번역 결과')

    def test_resident_rejects_bad_image_frames(self):
        output = io.BytesIO()
        with mock.patch.object(self.runner, 'create_agent') as create:
            frame = json.dumps({'sequence': 1, 'query': 'x',
                                'images': [{'mime': 'image/gif', 'b64': 'QUJD'}]},
                               ensure_ascii=False).encode() + b'\n'
            self.assertEqual(self.runner.serve(io.BytesIO(frame), output), 2)
        create.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())['error_category'], 'invalid_request')


if __name__ == '__main__':
    unittest.main()
