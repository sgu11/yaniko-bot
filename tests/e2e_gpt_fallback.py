"""Exercise GPT routes through a real local proxy socket and its fallback boundary.
Oracle pinned Python only. --live injects only the primary 503 and calls real Muse;
--installed reads deployed sources. --image-text-only checks just the translation route.
Credentials stay in memory, usage stays synthetic.
"""
import http.client
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
import socket
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import Mock, patch

installed = '--installed' in sys.argv
live = '--live' in sys.argv
root = Path('/usr/local/libexec/yaniko-bot-discord') if installed else Path(__file__).resolve().parents[1] / 'scripts/yaniko'
sys.path.insert(0,str(root))
import model_profiles, image_profiles, generated_image, image_tasks
source = Path('/usr/local/libexec/yaniko-bot-model-proxy') if installed else root/'model-proxy.py'
spec=importlib.util.spec_from_loader('gpt_proxy',SourceFileLoader('gpt_proxy',str(source)))
p=importlib.util.module_from_spec(spec);spec.loader.exec_module(p)

class Client(http.client.HTTPConnection):
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.sock.settimeout(180);self.sock.connect(self.host)

def synthetic(code,model=None,text='42'):
    value=({'model':model,'status':'completed','output':[{'type':'message','content':[{'type':'output_text','text':text}]}],
            'usage':{'input_tokens':5,'output_tokens':2}} if code==200 else {'error':{'code':'unauthorized' if code==401 else 'service_overload'}})
    r=Mock(status=code);r.getheader.return_value='application/json';r.read1=io.BytesIO(json.dumps(value).encode()).read
    c=Mock(sock=None);c.getresponse.return_value=r;return c

with tempfile.TemporaryDirectory(prefix='hermes-gpt-fallback-') as tmp:
    server=p.Server(tmp+'/proxy.sock',p.Handler);server.slots=threading.BoundedSemaphore(2)
    server.litellm_credential='synthetic-litellm';server.image_credential='synthetic-cpa'
    if live:
        creds=Path('/run/credentials/yaniko-bot-model-proxy.service')
        server.litellm_credential=(creds/'litellm-key').read_text().strip()
    worker=threading.Thread(target=server.serve_forever,daemon=True);worker.start()
    real_https=http.client.HTTPSConnection
    def request(model, effort='low'):
        client=Client(tmp+'/proxy.sock');client.request('POST','/v1/responses',json.dumps({
            'model':model,'input':'What is 17+25? Reply only with the number.',
            'reasoning':{'effort':effort},'stream':False}),{'Content-Type':'application/json','User-Agent':'custom-client/1.0'})
        response=client.getresponse();result=response.status,json.loads(response.read());client.close();return result
    try:
        for alias in ('hydrogen', 'luna', 'muse', 'sol'):
            model = model_profiles.PROFILES[alias]['model']
            for code in (200, 503):
                with patch.object(p.http.client, 'HTTPSConnection', return_value=synthetic(code, model, '{}')) as transport, \
                        patch.object(p, 'record_usage', return_value=True):
                    client = Client(tmp + '/proxy.sock')
                    client.request('POST', '/v1/image-text', json.dumps({'model': model, 'tools': [],
                        'input': [{'role': 'user', 'content': [{'type': 'input_image',
                            'image_url': 'data:image/png;base64,QUJD'}, {'type': 'input_text', 'text': 'synthetic'}]}]}),
                        {'Content-Type': 'application/json', 'User-Agent': 'Hermes/2026.9.11',
                         'x-opencode-session': 'synthetic-translation'})
                    result = client.getresponse(); result.read(); client.close()
                assert result.status == (400 if alias != 'hydrogen' else 200 if code == 200 else 502)
                assert transport.call_count == (0 if alias != 'hydrogen' else 1)
        print('PASS: tool-free image route allows only Hydrogen and never repeats an attempt')
        if '--image-text-only' in sys.argv:
            sys.exit(0)
        for alias in ('luna','sol','astra','astra-fast','luna-fast','sol-fast','sol-ultrafast'):
            requested=model_profiles.PROFILES[alias]['model'];attempts=[];wire=[]
            # CPython HTTPSConnection.__init__ resolves its class by module name in super().
            live_conn=real_https(model_profiles.LITELLM_HOST,timeout=90) if live else None
            def factory(host,**kwargs):
                attempts.append(host)
                if len(attempts)==1:return synthetic(503)
                assert host==model_profiles.LITELLM_HOST
                conn=live_conn if live else synthetic(200,model_profiles.PROFILES['muse']['api_model'])
                send=conn.request
                def checked(method,path,body,headers):
                    value=json.loads(body)
                    assert path=='/v1/responses' and value['model']==model_profiles.PROFILES['muse']['api_model']
                    assert value['reasoning']=={'effort':'low'} and 'service_tier' not in value
                    assert headers['Authorization']=='Bearer '+server.litellm_credential
                    assert headers['User-Agent'].startswith('Hermes/') and value['session_id'].startswith('hermes-fallback-')
                    wire.append(True);return send(method,path,body,headers)
                conn.request=checked;return conn
            with patch.object(p.http.client,'HTTPSConnection',side_effect=factory),patch.object(p,'record_usage',return_value=True) as usage:
                status,result=request(requested)
            assert status==200 and result['model']==model_profiles.PROFILES['muse']['api_model'] and result['status']=='completed'
            assert len(attempts)==2 and wire==[True]
            assert [c.args[1] for c in usage.call_args_list]==[requested,model_profiles.PROFILES['muse']['model']]
            print(json.dumps({'profile':alias,'fallback':result['model'],'completed':True,'attempts':2,'live':live}),flush=True)
        for alias in ('luna', 'sol', 'astra', 'astra-fast', 'luna-fast', 'sol-fast', 'sol-ultrafast'):
            profile = model_profiles.PROFILES[alias]
            api_model = profile.get('api_model', profile['model'])
            expected_returned = api_model
            conn = synthetic(200, expected_returned)
            with patch.object(p.http.client, 'HTTPSConnection', return_value=conn), patch.object(p, 'record_usage', return_value=True) as usage:
                status, result = request(profile['model'], effort='high')
            assert status == 200 and result['model'] == expected_returned
            wire = json.loads(conn.request.call_args.args[2])
            if alias == 'astra-fast':
                assert api_model == 'openai/gpt-6.3-astra'
                assert wire['service_tier'] == 'priority' and wire['reasoning']['effort'] == 'low'
            if alias == 'sol-ultrafast':
                assert wire['service_tier'] == 'ultrafast' and wire['reasoning']['effort'] == 'low'
            assert wire['model'] == api_model
            assert wire.get('service_tier') == profile.get('service_tier')
            assert ('service_tier' in wire) == ('service_tier' in profile)
            assert usage.call_args.args[1] == profile['model']
            print(json.dumps({'profile': alias, 'api_model': api_model, 'priority': wire.get('service_tier') == 'priority', 'usage_model_confirmed': True}), flush=True)
        for code,expected in [(401,1),(503,2)]:
            with patch.object(p.http.client,'HTTPSConnection',side_effect=lambda *a,**kw:synthetic(code)) as calls,patch.object(p,'record_usage',return_value=True):
                status,result=request(model_profiles.PROFILES['luna']['model'])
            assert calls.call_count==expected and status==(401 if code==401 else 502)
        print('PASS: GPT to Muse credential/protocol/metadata/accounting and bounded failure contracts')
    finally:
        server.shutdown();server.server_close();worker.join()
