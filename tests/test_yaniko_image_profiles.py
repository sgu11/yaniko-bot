"""Selectable CPA image profiles; network and model inference are stubbed."""
import base64
import http.client
import importlib.util
import io
import json
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/yaniko'))


def source_module(name):
    """Load a reviewed source module under a unique name.

    Relay/worker sources prepend the deployed helper directory to sys.path,
    so on Oracle a plain import can bind a stale deployed copy depending on
    test discovery order. Explicit paths keep these tests on source.
    """
    spec = importlib.util.spec_from_file_location(
        'src_image_profile_' + name, ROOT / 'scripts/yaniko' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


profiles = source_module('image_profiles')
g = source_module('generated_image')
ledger = source_module('usage_ledger')
from test_yaniko_discord_relay import relay
import test_yaniko_proxy as proxy_tests
proxy = proxy_tests.proxy


def fixture_b64():
    from PIL import Image
    stream = io.BytesIO()
    Image.new('RGB', (16, 16), 'blue').save(stream, 'PNG')
    return base64.b64encode(stream.getvalue()).decode()


class SelectionTests(unittest.TestCase):
    def test_unknown_or_expanded_selection_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            selection = Path(directory) / 'image-profile.json'
            for value in ({'profile': 'other'}, {'profile': 'grok-imagine', 'model': 'attacker'}, []):
                selection.write_text(json.dumps(value))
                with self.subTest(value=value):
                    with self.assertRaises(ValueError):
                        profiles.selected_image_profile(selection)

class ServedModelTests(unittest.TestCase):
    """Own Unix-socket harness; never inherit the shared proxy suite twice."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = self.temp.name + '/image-proxy.sock'
        self.server = proxy.Server(self.path, proxy.Handler)
        self.server.slots = threading.BoundedSemaphore(2)
        self.server.credential = 'fixture-only-not-a-secret'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def request(self, method, path, body=None):
        client = proxy_tests.UnixClient(self.path)
        client.request(method, path, body, {'Content-Type': 'application/json'})
        response = client.getresponse()
        result = response.status, response.read()
        client.close()
        return result

    def served(self, model_field):
        self.server.image_credential = 'fixture-image-key'
        payload = {'data': [{'b64_json': fixture_b64()}]}
        if model_field != 'omitted':
            payload['model'] = model_field
        response = Mock(status=200)
        response.getheader.return_value = 'application/json'
        response.read1.side_effect = [json.dumps(payload).encode(), b''] * 2
        conn = Mock()
        conn.getresponse.return_value = response
        with patch.object(proxy.http.client, 'HTTPSConnection', return_value=conn):
            code, _ = self.request('POST', '/v1/images/generations', json.dumps({'prompt': 'circle'}))
        return code

    def test_wrong_or_nonstring_served_model_fails_closed(self):
        for field in ('other-model', 123):
            with self.subTest(field=repr(field)):
                self.assertEqual(self.served(field), 502)


if __name__ == '__main__':
    unittest.main()
