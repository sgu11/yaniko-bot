"""Image alias selection across relay, durable worker, native frame and proxy."""
import io
import json
import os
import tempfile
import threading
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
from test_yaniko_model_command import relay, message, SETTINGS, BOT, w, UnixHTTP, runner, proxy, UnixClient
from test_yaniko_generated_image import fixture, g
from image_profiles import IMAGE_PROFILES
from model_profiles import LITELLM_HOST

class ImageModelTests(unittest.IsolatedAsyncioTestCase):
    def test_worker_persists_separately_propagates_and_rejects_busy_invalid(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, STATE_DIRECTORY=directory):
            endpoint=directory+'/worker.sock';server=w.Server(endpoint,w.Handler)
            server.run_turn=Mock(return_value={'ok':True,'text':'ok'})
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            def request(method,path,value=None):
                conn=UnixHTTP(endpoint);conn.request(method,path,json.dumps(value) if value is not None else None,{'Content-Type':'application/json'})
                r=conn.getresponse();body=json.loads(r.read());conn.close();return r.status,body
            try:
                original=server.profile
                for bad in ({'profile':'gpt-image-2.6-flare'},{'profile':None},{'profile':'muse'},
                            {'profile':'grok-imagine'},{'profile':'flare','url':'x'}):
                    self.assertEqual(request('POST','/v1/image-model',bad)[0],400)
                server.slot.acquire()
                try:self.assertEqual(request('POST','/v1/image-model',{'profile':'flare'})[0],429)
                finally:server.slot.release()
                self.assertEqual(request('POST','/v1/image-model',{'profile':'flare'})[0],200)
                self.assertTrue(server.wait_idle(2))
                self.assertEqual(server.profile, original)
                self.assertEqual(request('POST','/v1/chat',{'query':'synthetic'})[0],200)
                self.assertTrue(server.wait_idle(2))
                self.assertEqual(server.run_turn.call_args.kwargs,{'profile':original,'image_profile':'flare'})
                server.resident.run=Mock(return_value={'ok':True,'text':'ok'})
                for task in ('translate','inpaint','variation'):
                    self.assertEqual(request('POST','/v1/image-edit',{'query':task,'images':[fixture()],'image_task':task})[0],200)
                    self.assertTrue(server.wait_idle(2))
                    self.assertEqual(server.resident.run.call_args.kwargs,{'image_edit':True,'image_task':task,'image_profile':'flare'})
                self.assertEqual(request('GET','/v1/image-model')[1]['profile'],'flare')
                self.assertEqual(Path(directory,'image-model.json').stat().st_mode & 0o777,0o600)
                second=w.Server(directory+'/second.sock',w.Handler)
                try:self.assertEqual(second.image_profile,'flare');self.assertEqual(second.profile,original)
                finally:second.server_close()
                selection = Path(directory, 'image-model.json')
                before = selection.read_bytes()
                with patch.object(w.os,'replace',side_effect=OSError):
                    with self.assertRaises(OSError):server.select_model('sunburst',image=True)
                self.assertEqual(server.image_profile,'flare')
                self.assertEqual(selection.read_bytes(), before)
            finally:server.shutdown();server.server_close();thread.join()

    def test_proxy_whitelists_and_accounts_actual_selected_model(self):
        with tempfile.TemporaryDirectory() as directory:
            endpoint=directory+'/proxy.sock';server=proxy.Server(endpoint,proxy.Handler)
            server.slots = threading.BoundedSemaphore(2)
            server.litellm_credential = 'fixture-litellm-key'
            server.image_credential = 'fixture-cpa-key'
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            def request(value, editing=False):
                c=UnixClient(endpoint);c.request('POST','/v1/images/edits' if editing else '/v1/images/generations',json.dumps(value),{'Content-Type':'application/json'})
                r=c.getresponse();r.read();c.close();return r.status
            try:
                source = fixture()
                for alias, profile in IMAGE_PROFILES.items():
                    for editing in (False, True):
                        with self.subTest(alias=alias, editing=editing):
                            payload = {'prompt': 'blue circle', 'image_profile': alias}
                            if editing:
                                payload['image'] = source
                            response = Mock(status=200)
                            response.getheader.return_value = 'application/json'
                            raw = json.dumps({'model': profile['api_model'],
                                              'data': [{'b64_json': source['b64']}]}).encode()
                            response.read1 = io.BytesIO(raw).read
                            conn = Mock(sock=None)
                            conn.getresponse.return_value = response
                            with patch.object(proxy.http.client, 'HTTPSConnection', return_value=conn) as factory, \
                                    patch.object(proxy, 'record_usage', return_value=True) as record:
                                self.assertEqual(request(payload, editing), 200)
                            factory.assert_called_once()
                            self.assertEqual(factory.call_args.args[0], LITELLM_HOST)
                            method, path, body, headers = conn.request.call_args.args
                            self.assertEqual(method, 'POST')
                            self.assertEqual(headers['Authorization'], 'Bearer fixture-litellm-key')
                            record.assert_called_once()
                            self.assertEqual(record.call_args.args[1], profile['model'])
                            if not editing:
                                self.assertEqual(path, '/v1/images/generations')
                                self.assertEqual(headers['Content-Type'], 'application/json')
                                self.assertEqual(json.loads(body)['model'], profile['api_model'])
                                continue
                            self.assertEqual(path, '/v1/images/edits')
                            envelope = ('Content-Type: ' + headers['Content-Type'] + '\r\n\r\n').encode() + body
                            form = BytesParser(policy=policy.default).parsebytes(envelope)
                            self.assertEqual(form.get_content_type(), 'multipart/form-data')
                            parts = {part.get_param('name', header='Content-Disposition'): part
                                     for part in form.iter_parts()}
                            self.assertEqual(len(list(form.iter_parts())), len(parts))
                            self.assertEqual(set(parts), {'model', 'prompt', 'n', 'quality', 'size', 'output_format', 'image'})
                            self.assertEqual(parts['model'].get_content(), profile['api_model'])
                            self.assertEqual(parts['image'].get_content_type(), source['mime'])
                            self.assertEqual(parts['image'].get_content(), g.validate_image(source))
                with patch.object(proxy.http.client,'HTTPSConnection') as upstream:
                    for alias in (None,[], 'gpt-image-2.6-flare','muse','grok-imagine'):
                        self.assertEqual(request({'prompt':'blue circle','image_profile':alias}),400)
                    upstream.assert_not_called()
            finally:server.shutdown();server.server_close();thread.join()
