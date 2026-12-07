"""Failure envelopes and operator status must not disclose private diagnostic text."""
import asyncio
import contextlib
from datetime import datetime, timezone
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import sys
import subprocess
import threading
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1] / 'scripts/yaniko'


def module(filename):
    name = filename.replace('-', '_').replace('.', '_')
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / filename))
    spec = importlib.util.spec_from_loader(name, loader)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    loader.exec_module(result)
    return result


runner = module('discord-turn.py')
worker = module('discord-worker.py')
relay = module('discord-relay.py')
proxy = module('model-proxy.py')


class DiagnosticsTests(unittest.TestCase):
    def test_exception_payload_contains_no_message(self):
        error = type('AuthenticationError', (Exception,), {} )('SECRET provider body')
        error.status_code = 401
        result = runner.error_payload(error, 'conversation')
        self.assertEqual(result, {'error_category': 'model_http_failed', 'upstream_status': 401})
        self.assertNotIn('SECRET', json.dumps(result))

    def test_worker_propagates_only_validated_envelope(self):
        with self.assertRaises(worker.TurnError) as error:
            worker.decode_output(b'{"error_category":"model_http_failed","upstream_status":429}')
        self.assertEqual(error.exception.category, 'model_http_failed')
        self.assertEqual(error.exception.upstream_status, 429)
        for bad in [{'error_category':'SECRET'}, {'error_category':'model_failed', 'message':'SECRET'},
                    {'error_category':'model_failed', 'upstream_status':'SECRET'},
                    {'error_category':['SECRET']}]:
            with self.assertRaises(worker.TurnError) as error:
                worker.decode_output(json.dumps(bad).encode())
            self.assertEqual(error.exception.category, 'invalid_worker_output')

    def test_resident_exit_preserves_only_valid_failure(self):
        for payload, expected in [({'sequence': 1, 'type': 'error', 'ok': False, 'error_category': 'model_failed'}, 'model_failed'),
                                  ({'text': 'fake success'}, 'invalid_worker_output'),
                                  ({'sequence': 1, 'type': 'error', 'ok': False, 'error_category': 'PRIVATE'}, 'invalid_worker_output')]:
            code = 'import sys; sys.stdin.readline(); print(' + repr(json.dumps(payload)) + '); sys.exit(1)'
            proc = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                with self.assertRaises(worker.TurnError) as error:
                    worker.exchange(proc, 'query', None, 1, threading.Event())
                self.assertEqual(error.exception.category, expected)
            finally:
                proc.wait(timeout=3)
                proc.stdin.close()
                proc.stdout.close()

    def test_proxy_log_allowlist(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            proxy.safe_diagnostic('SECRET', 401)
            proxy.safe_diagnostic('upstream_http', 'SECRET')
            proxy.safe_diagnostic('upstream_http', 503)
            proxy.safe_diagnostic('x_research_upstream_http', 502)
        self.assertEqual([json.loads(x) for x in output.getvalue().splitlines()],
                         [{'category':'upstream_http'}, {'category':'upstream_http','upstream_status':503},
                          {'category':'x_research_upstream_http','upstream_status':502}])

if __name__ == '__main__':
    unittest.main()
