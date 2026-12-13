"""Real Unix image proxy pipeline; mock only upstream for contract checks.
--live additionally generates synthetic hand samples via LiteLLM. No
Discord sends, bot selection changes, private images or credential output.
Oracle pinned Python; --source uses reviewed checkout helpers before entrypoint.
"""
import argparse,base64,http.client,importlib.util,io,json,socket,sys,tempfile,threading,time
from email import policy
from email.parser import BytesParser
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import Mock,patch
from PIL import Image
p=argparse.ArgumentParser();p.add_argument('--source',type=Path);p.add_argument('--live',action='store_true');p.add_argument('--profile');p.add_argument('--output',type=Path,required=True);a=p.parse_args()
root=a.source/'scripts/yaniko' if a.source else Path('/usr/local/libexec/yaniko-bot-discord')
sys.path.insert(0,str(root))
import generated_image as g
import image_profiles,model_profiles,generated_video,video_analysis,x_post,image_tasks
if a.profile is not None and a.profile not in image_profiles.IMAGE_PROFILES:
 p.error('choose an image profile from ' + ', '.join(image_profiles.IMAGE_PROFILES))
source=root/'model-proxy.py' if a.source else Path('/usr/local/libexec/yaniko-bot-model-proxy')
spec=importlib.util.spec_from_loader('anatomy_proxy',SourceFileLoader('anatomy_proxy',str(source)))
proxy=importlib.util.module_from_spec(spec);spec.loader.exec_module(proxy)
assert proxy.provider_prompt is g.provider_prompt
stream=io.BytesIO();Image.new('RGB',(64,64),'white').save(stream,format='PNG');fixture=base64.b64encode(stream.getvalue()).decode()
class Client(http.client.HTTPConnection):
 def connect(self):
  self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);self.sock.settimeout(150);self.sock.connect(self.host)
a.output.mkdir(parents=True,exist_ok=True)
receipts=[];real_https=http.client.HTTPSConnection
with tempfile.TemporaryDirectory(prefix='anatomy-proxy-') as tmp:
 server=proxy.Server(tmp+'/proxy.sock',proxy.Handler);server.slots=threading.BoundedSemaphore(2);server.litellm_credential='synthetic'
 thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
 def request(alias,args,editing=False,live=False,name='contract'):
  wire=[]
  def factory(host,**kwargs):
   assert host==model_profiles.LITELLM_HOST
   if live:conn=real_https(host,**kwargs)
   else:
    response=Mock(status=200);response.getheader.return_value='application/json'
    response.read1=io.BytesIO(json.dumps({'data':[{'b64_json':fixture}]}).encode()).read
    conn=Mock(sock=None);conn.getresponse.return_value=response
   send=conn.request
   def inspect(method,path,body,headers):
    if editing:
     assert path=='/v1/images/edits'
     header=('Content-Type: '+headers['Content-Type']+'\r\n\r\n').encode()
     form=BytesParser(policy=policy.default).parsebytes(header+body)
     parts={part.get_param('name',header='Content-Disposition'):part.get_payload(decode=True)
            for part in form.iter_parts()}
     assert parts.pop('image')==base64.b64decode(fixture)
     v={key:value.decode('utf-8') for key,value in parts.items()}
    else:
     assert path=='/v1/images/generations'
     v=json.loads(body)
    instructions=json.loads(v['prompt'])
    fields={'prompt','anatomy_rule','negative_rule'}
    if editing or 'render_style' in args:
     fields.add('render_rule')
     assert instructions['render_rule']==args.get('render_style',g.EDIT_RENDER_RULE)
    if not editing:
     fields.add('artifact_rule')
     assert instructions['artifact_rule']==g.ARTIFACT_RULE
    assert set(instructions)==fields
    assert instructions['prompt']==args['prompt']
    assert instructions['negative_rule']==g.NEGATIVE_ANATOMY_RULE
    for instruction in ('extra, duplicated', 'impossible joint orientation', 'six or more digits'):
     assert instruction in instructions['negative_rule']
    assert instructions['anatomy_rule']==g.ANATOMY_RULE+(g.EDIT_ANATOMY_SCOPE if editing else '')
    assert int(v['n'])==1
    assert 'negative_prompt' not in v
    wire.append({'model':v['model'],'endpoint':path,'instructions':instructions})
    return send(method,path,body,headers)
   conn.request=inspect;return conn
  payload={**args,'image_profile':alias}
  if editing:payload['image']={'mime':'image/png','b64':fixture}
  endpoint='/v1/images/edits' if editing else '/v1/images/generations'
  tick=time.monotonic()
  with patch.object(proxy.http.client,'HTTPSConnection',side_effect=factory),patch.object(proxy,'record_usage',return_value=True):
   c=Client(tmp+'/proxy.sock');c.request('POST',endpoint,json.dumps(payload),{'Content-Type':'application/json'});r=c.getresponse();status=r.status;body=r.read();c.close()
  if status!=200:raise RuntimeError('image_http_'+str(status))
  assert len(wire)==1 and wire[0]['model']==image_profiles.IMAGE_PROFILES[alias]['api_model'], 'fallback is not primary-model acceptance'
  result=json.loads(body);raw=base64.b64decode(result['data'][0]['b64_json'],validate=True)
  image=Image.open(io.BytesIO(raw));image.load()
  if live:(a.output/(alias+'-'+name+'.png')).write_bytes(raw)
  receipt={'profile':alias,'case':name,'live':live,'editing':editing,'seconds':round(time.monotonic()-tick,3),'size':list(image.size),'wire':wire[0]}
  receipts.append(receipt);(a.output/'receipts.json').write_text(json.dumps(receipts,ensure_ascii=False,indent=2)+'\n')
  print(json.dumps({k:v for k,v in receipt.items() if k!='wire'}),flush=True)
 try:
  for alias in ([a.profile] if a.profile else image_profiles.IMAGE_PROFILES):
   request(alias,{'prompt':'A cat with paws, not human hands.'},name='default_nonhuman')
   request(alias,{'prompt':'An intentionally four-fingered cartoon alien.','render_style':'Watercolor'},name='explicit_design')
   request(alias,{'prompt':'Correct only the extra finger on the left hand.'},editing=True,name='explicit_anatomy_edit')
   manifest=json.dumps({'task':'replace_text','instruction':'번역해줘','regions':[{'id':1,'location':'upper sign','source':'HELLO','target':'안녕'}]},ensure_ascii=False)
   request(alias,{'prompt':manifest,'render_style':image_tasks.RENDER_RULE},editing=True,name='translation_preservation')
  if a.live:
   server.litellm_credential=Path('/run/credentials/yaniko-bot-model-proxy.service/litellm-key').read_text().strip()
   for alias in ([a.profile] if a.profile else image_profiles.IMAGE_PROFILES):
    request(alias,{'prompt':'An adult person from waist up against a plain background, holding both open hands beside the shoulders, palms facing the viewer and fingers comfortably spread. Both complete hands, wrists, arms and face are inside the frame.'},live=True,name='open_palms')
    request(alias,{'prompt':'Close-up of an adult person naturally holding a ceramic mug by its handle with one hand. The handle partly occludes the fingers. Include the complete hand and wrist. Plain background.','render_style':'Soft watercolor illustration.'},live=True,name='occluded_grip')
 finally:server.shutdown();server.server_close();thread.join()
print('PASS: optional generation style, edit preservation and anatomy instructions; live images require visual review')
