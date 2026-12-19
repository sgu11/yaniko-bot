"""Alias-only switches, scoped one-shot routing, durable defaults and native reset."""
import asyncio
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch
from test_yaniko_discord_relay import relay, message, SETTINGS, BOT, USER
from test_yaniko_discord_worker import w, UnixHTTP
from test_yaniko_diagnostics import runner
from test_yaniko_proxy import proxy, UnixClient
from model_profiles import PROFILES

class WorkerModelTests(unittest.TestCase):
    def test_control_endpoint_persistence_one_shot_and_busy(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,{'STATE_DIRECTORY':directory}):
            endpoint=directory+'/worker.sock';server=w.Server(endpoint,w.Handler)
            server.run_turn=Mock(return_value={'ok':True,'text':'ok'})
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            def request(method,path,value=None):
                conn=UnixHTTP(endpoint);conn.request(method,path,json.dumps(value) if value is not None else None,{'Content-Type':'application/json'})
                r=conn.getresponse();body=json.loads(r.read());conn.close();return r.status,body
            def idle():
                self.assertTrue(server.wait_idle(2))
            try:
                for alias in (set(PROFILES) - {'deepseek', 'deepseek-fast', 'astra', 'ember', 'helium'}) | {'muse', 'astra fast', 'deepseek fast'}:
                    self.assertEqual(request('POST','/v1/model',{'profile':alias})[0],400)
                    self.assertEqual(request('POST','/v1/chat',{'query':'test','profile':alias})[0],400)
                    self.assertEqual(request('POST','/v1/chat',{'origin':'discord','query':'test','profile':alias})[0],400)
                server.run_turn.assert_not_called()
                for bad in ({'profile':'grok-4.7'},{'profile':[]},{'profile':'astra','url':'x'}):
                    self.assertEqual(request('POST','/v1/model',bad)[0],400)
                server.slot.acquire()
                try:self.assertEqual(request('POST','/v1/model',{'profile':'astra'})[0],429)
                finally:server.slot.release()
                self.assertEqual(request('POST','/v1/model',{'profile':'ember'}),(200,{'ok':True,'profile':'ember'}));idle()
                self.assertEqual(request('POST','/v1/chat',{'query':'one','profile':'deepseek'})[0],200);idle()
                self.assertEqual(server.run_turn.call_args.kwargs,{'profile':'deepseek','image_profile':server.image_profile})
                self.assertEqual(request('GET','/v1/model')[1]['profile'],'ember')
                self.assertEqual(request('POST','/v1/chat',{'query':'next'})[0],200);idle()
                self.assertEqual(server.run_turn.call_args.kwargs,{'profile':'ember','image_profile':server.image_profile})
                self.assertEqual(Path(directory,'model.json').stat().st_mode & 0o777,0o600)
                second=w.Server(directory+'/second.sock',w.Handler)
                try:self.assertEqual(second.profile,'ember')
                finally:second.server_close()
            finally:server.shutdown();server.server_close();thread.join()

class ProxyRouteTests(unittest.TestCase):
    def test_mimo_chat_guards_sse_and_deepseek_fallback(self):
        chat_route = {'provider': 'opencode-go', 'model': 'mimo-v2.6-flash',
                      'api_model': 'opencode-go/mimo-v2.6-flash',
                      'host': proxy.LITELLM_HOST, 'path': '/v1/chat/completions',
                      'credential': proxy.LITELLM_CREDENTIAL, 'api_mode': 'chat_completions'}
        base={'model':'mimo-v2.6-flash','messages':[{'role':'user','content':'synthetic'}],'stream':True}
        prepared=proxy.prepare_chat_payload(dict(base,max_tokens=99999),expected_model=base['model'])
        self.assertEqual(prepared['max_tokens'],16384)
        self.assertEqual(prepared['stream_options'],{'include_usage':True})
        for extra in ({'model':'other'}, {'server_url':'https://invalid'},
                      {'tools':[{'type':'web_search'}]}, {'max_tokens':True},
                      {'messages':[{'role':'user','content':[{'type':'image_url','image_url':{'url':'https://invalid'}}]}]},
                      {'messages':[{'role':'user','content':[{'type':'input_audio','input_audio':{}}]}]}):
            with self.assertRaises(ValueError):proxy.prepare_chat_payload(dict(base,**extra),expected_model=base['model'])
        image={'type':'image_url','image_url':{'url':'data:image/png;base64,aGVsbG8='}}
        proxy.prepare_chat_payload(dict(base,messages=[{'role':'user','content':[image]}]),expected_model=base['model'])
        with self.assertRaises(ValueError):
            proxy.prepare_chat_payload(dict(base,messages=[{'role':'user','content':[image]*(proxy.MAX_IMAGES + 1)}]),expected_model=base['model'])
        with self.assertRaises(ValueError):
            proxy.upstream_headers({}, 'synthetic', chat_route)
        event={'model':'mimo-v2.6-flash','choices':[{'finish_reason':'stop','delta':{'content':'한글\u2028끝'}}],
               'usage':{'prompt_tokens':10,'completion_tokens':2,'prompt_tokens_details':{'cached_tokens':3}}}
        raw=('data: '+json.dumps(event,ensure_ascii=False)+'\n\ndata: [DONE]\n\n').encode()
        self.assertFalse(proxy.response_problem(proxy.BufferedResponse(200,'text/event-stream',raw),model=base['model'],chat=True))
        self.assertTrue(proxy.response_problem(proxy.BufferedResponse(200,'text/event-stream',raw),model='other',chat=True))
        self.assertTrue(proxy.response_problem(proxy.BufferedResponse(200,'text/event-stream',raw.replace(b'[DONE]',b'')),model=base['model'],chat=True))
        tracker=proxy.UsageStream()
        for byte in raw:tracker.feed(bytes([byte]))
        tracker.finish();self.assertEqual(tracker.usage,{'input':10,'output':2,'cached':3})
        with tempfile.TemporaryDirectory() as directory, patch.dict(proxy.PROFILES, {'mimo': chat_route}):
            endpoint=directory+'/proxy.sock';server=proxy.Server(endpoint,proxy.Handler)
            server.slots=threading.BoundedSemaphore(2)
            server.credential=server.opencode_credential='synthetic-go';server.litellm_credential='synthetic-litellm'
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            def request(path,value,headers=None):
                c=UnixClient(endpoint)
                c.request('POST',path,json.dumps(value),headers or {'Content-Type':'application/json','User-Agent':'Hermes/fixture','x-opencode-session':'synthetic'})
                r=c.getresponse();data=r.read();c.close();return r.status,data
            try:
                with patch.object(proxy.http.client,'HTTPSConnection') as factory:
                    for path,payload in [('/v1/responses',base),('/v1/chat/completions',dict(base,model='grok-4.7')),
                                         ('/v1/chat/completions',dict(base,tools=[{'type':'web_search'}]))]:
                        self.assertEqual(request(path,payload)[0],400)
                    factory.assert_not_called()
                failed=Mock(status=503);failed.getheader.return_value='application/json';failed.read1.side_effect=[b'{}',b'']
                good=Mock(status=200);good.getheader.return_value='text/event-stream'
                good.read1.side_effect=[raw.replace(b'mimo-v2.6-flash',b'deepseek/deepseek-flash'),b'']
                first,second=Mock(sock=None),Mock(sock=None)
                first.getresponse.return_value=failed;second.getresponse.return_value=good
                with patch.object(proxy.http.client,'HTTPSConnection',side_effect=[first,second]),patch.object(proxy,'record_usage',return_value=True) as record:
                    self.assertEqual(request('/v1/chat/completions',base)[0],200)
                self.assertEqual(first.request.call_args.args[1],'/v1/chat/completions')
                self.assertEqual(second.request.call_args.args[1],'/v1/chat/completions')
                self.assertEqual(second.request.call_args.args[3]['Authorization'],'Bearer synthetic-litellm')
                self.assertEqual(json.loads(second.request.call_args.args[2])['reasoning_effort'],'low')
                self.assertEqual([c.args[1] for c in record.call_args_list],['mimo-v2.6-flash','deepseek-flash'])
            finally:server.shutdown();server.server_close();thread.join()

    def test_routes_each_allowed_model_with_its_key_and_accounting_name(self):
        with tempfile.TemporaryDirectory() as directory:
            endpoint=directory+'/proxy.sock';server=proxy.Server(endpoint,proxy.Handler)
            server.slots=threading.BoundedSemaphore(2)
            server.credential=server.opencode_credential='synthetic-go';server.litellm_credential='synthetic-litellm'
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                for alias,profile in PROFILES.items():
                    path = '/v1/responses'
                    payload = {'model': profile['model'], 'input': 'synthetic', 'reasoning': {'effort': 'low'}}
                    value = {'model': profile.get('api_model', profile['model']),
                             'usage': {'input_tokens': 10, 'output_tokens': 1}}
                    if profile.get('api_mode') in ('chat_completions', 'anthropic_messages'):
                        payload['messages'] = [{'role': 'user', 'content': 'synthetic'}]
                        del payload['input']
                        del payload['reasoning']
                    if profile.get('api_mode') == 'chat_completions':
                        path = '/v1/chat/completions'
                        value.update(choices=[{'finish_reason': 'stop', 'message': {'content': 'ok'}}],
                                     usage={'prompt_tokens': 10, 'completion_tokens': 1,
                                            'prompt_tokens_details': {'cached_tokens': 4}})
                    elif profile.get('api_mode') == 'anthropic_messages':
                        path = '/v1/messages'
                        payload.update(max_tokens=100, thinking={'type': 'adaptive'},
                                       output_config={'effort': 'low'})
                        value.update(type='message', id='msg_synthetic', stop_reason='end_turn')
                    if path == '/v1/responses':
                        payload.update(api_base='https://invalid', extra_headers={'Authorization': 'client'}, session_id='client')
                    response = Mock(status=200)
                    response.getheader.return_value = 'application/json'
                    response.read1.side_effect = [json.dumps(value).encode(), b'']
                    conn = Mock(sock=None)
                    conn.getresponse.return_value = response
                    with (patch.object(proxy.http.client, 'HTTPSConnection', return_value=conn) as factory,
                          patch.object(proxy, 'record_usage', return_value=True) as record):
                        c = UnixClient(endpoint)
                        c.request('POST', path, json.dumps(payload), {'Content-Type': 'application/json',
                                  'User-Agent': 'Hermes/fixture', 'x-opencode-session': 'synthetic'})
                        r = c.getresponse()
                        r.read()
                        c.close()
                        self.assertEqual(r.status, 200, alias)
                    self.assertEqual(factory.call_args.args[0], profile['host'])
                    args = conn.request.call_args.args
                    self.assertEqual(args[1], profile['path'])
                    wire = json.loads(args[2])
                    self.assertEqual(wire['model'], value['model'])
                    self.assertNotIn('api_base', wire)
                    self.assertNotIn('extra_headers', wire)
                    self.assertNotEqual(wire.get('session_id'), 'client')
                    if 'reasoning' in payload:
                        self.assertEqual('reasoning' in wire, not profile.get('omit_reasoning'))
                    if profile.get('api_mode') == 'anthropic_messages':
                        self.assertEqual(args[3]['x-api-key'], 'synthetic-cpa')
                    else:
                        expected_key = 'synthetic-litellm'
                        self.assertEqual(args[3]['Authorization'], 'Bearer ' + expected_key)
                    self.assertEqual(record.call_args.args[1],profile.get('usage_model', profile['model']))
                    if profile['provider'] == 'opencode-go':
                        self.assertEqual(wire['session_id'], 'synthetic')
                        self.assertNotIn('x-opencode-session', args[3])
                    if alias == 'mimo':
                        self.assertEqual(record.call_args.args[2], {'input':10,'output':1,'cached':0})
            finally:server.shutdown();server.server_close();thread.join()


class InvalidModelTests(unittest.TestCase):
    def test_native_rejects_non_alias_profiles(self):
        for value in (None, [], True, 'grok-4.7', 'unknown'):
            frame=json.dumps({'sequence':1,'query':'synthetic','profile':value}).encode()+b'\n'
            with patch.object(runner,'create_agent') as create:
                self.assertEqual(runner.serve(io.BytesIO(frame),io.BytesIO()),2)
                create.assert_not_called()
