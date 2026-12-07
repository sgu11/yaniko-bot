"""Public earthquake fixtures through official lookup and Discord relay admission."""
import asyncio
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from unittest.mock import patch

root = Path(__file__).resolve().parents[1] / 'scripts/yaniko'
sys.path.insert(0, str(root))
import earthquake as q
import weather_hazards as w
spec = importlib.util.spec_from_file_location('quake_relay', root / 'discord-relay.py')
r = importlib.util.module_from_spec(spec); sys.modules[spec.name] = r; spec.loader.exec_module(r)
now = datetime(2026,11,17,23,16,tzinfo=q.KST)
rows = [
 {'data':'eqk_web_14_20261117231017.xml','tmFc':'202611172310','kind':'지진속보'},
 {'data':'eqk_web_3_20261117231017.xml','tmFc':'202611172314','kind':'지진정보'},
 {'data':'eqk_web_2_20261117061117.xml','tmFc':'202611170628','kind':'국외지진정보'},
 {'data':'eqk_web_3_20190721110418.xml','tmFc':'201907211130','kind':'지진정보'}]
html = '<table><tr><th>발생시각</th><td>2026년 11월 17일 23시 10분 17초</td></tr><tr><th>규모(불확도)</th><td>3.6 (± 0.3)</td></tr><tr><th>발생위치</th><td>경북 상주시 북서쪽 22km 지역</td></tr></table>'
requests=[]
def fetch(path, deadline):
 requests.append(path)
 return json.dumps(rows) if 'list.do' in path else html

async def main():
 assert w.plan('11월 18일 서울 날씨', now=datetime(2026,11,17,15,30,tzinfo=timezone.utc))['intent']=='observation'
 for text,kind,intent in (('내일 서울 날씨','weather','forecast'),('지금 서울 기온','weather','observation'),('오늘 호우특보','warning','current'),
                          ('지금 태풍 어디야','typhoon','current'),('방금 부산 침수','flood','current'),
                          ('오늘 산불 상황','wildfire','current'),('산사태 대피 방법','landslide','safety'),
                          ('2019년 상주 지진','earthquake','historical'),('11월 18일 서울 날씨','weather','forecast')):
  assert w.plan(text,now=now)=={'kind':kind,'intent':intent}
  if kind!='earthquake' or intent!='current':
   with patch.object(q,'collect',side_effect=AssertionError('unexpected earthquake lookup')):
    assert w.collect(text,now=now)['official_evidence'] is None
 for text in ('지진의 원리','날씨 API 코드를 작성해줘','호우 관련 보험주 주가','AAPL 시세'):
  assert w.plan(text,now=now) is None
 with patch.object(q,'fetch',side_effect=fetch):
  policy=w.collect('방금 상주 지진',now=now)['social_evidence_policy']
  assert policy['primary_languages']==['ko','ja'] and policy['weak_support_language']=='en'
 requests.clear()
 for text in ('방금 지진 났어?', '오늘 상주 지진', 'earthquake just now', '今の地震'):
  assert q.requested(text,now)
 for text in ('2019년 상주 지진', '지진의 원리 설명', '지진 대비 방법', '오늘 삼성전자 주가'):
  assert not q.requested(text,now)
 with patch.object(q,'fetch',side_effect=fetch):
  evidence=q.collect('방금 상주 지진',now=now)
  assert evidence['official_available'] and len(evidence['reports'])==1
  report=evidence['reports'][0]
  assert report['fields']['규모'].startswith('3.6') and report['announced_at_kst'].endswith('23:14:00+09:00')
  assert len(requests)==2 and 'eqk_web_3_' in requests[-1]
 with patch.object(q,'fetch',return_value='[]'):
  evidence=q.collect('오늘 지진',now=now)
  assert evidence['official_available'] and not evidence['reports'] and '없다는 뜻이 아니다' in evidence['guidance']
 with patch.object(q,'fetch',side_effect=TimeoutError):
  evidence=q.collect('방금 지진',now=now)
  assert not evidence['official_available'] and evidence['error_category']=='official_lookup_failed'
 with patch.object(q,'fetch',side_effect=lambda path,deadline: json.dumps(rows) if 'list.do' in path else html.replace('23시 10분','11시 10분')):
  assert not q.collect('방금 지진',now=now)['official_available']
 channel=NS(id=10000000000000002)
 settings=r.Settings('synthetic',10000000000000001,channel.id,10000000000000003)
 seen=[];sent=[]
 async def broker(query,images=None,**kwargs):
  seen.append(query)
  assert 'kma_earthquake' in query and '3.6' in query and '23시 10분 17초' in query
  return '23시 10분 17초 상주 규모 3.6이다냐.'
 async def send(channel,text,**kwargs):
  sent.append(text);return NS(id=999)
 app=r.Relay(settings,broker=broker)
 message=NS(id=1,guild=NS(id=settings.guild_id),channel=channel,author=NS(id=settings.user_id,bot=False),webhook_id=None,
            created_at=now,mentions=[NS(id=10000000000000004)],content='<@10000000000000004> 방금 상주에서 지진났는데',attachments=[])
 app.started_at=now-timedelta(seconds=1)
 with patch.object(q,'fetch',side_effect=fetch):
  await app.handle(message,10000000000000004,send)
 assert len(seen)==len(sent)==1 and '3.6' in sent[0]
 async def forecast_broker(query,images=None,**kwargs):
  seen.append(query)
  assert '"source":"weather_hazard"' in query and '"intent":"forecast"' in query
  assert 'forecast/overall/short-term.do' in query
  return '예보의 발표·유효시각을 확인한다냐.'
 app.broker=forecast_broker
 message.id=2;message.content='<@10000000000000004> 내일 서울 날씨'
 with patch.object(q,'fetch',side_effect=AssertionError('forecast reached earthquake source')):
  await app.handle(message,10000000000000004,send)
 assert len(seen)==len(sent)==2
 print('earthquake E2E: revised report, 24-hour identity, no foreign substitution, failure bounds and relay evidence passed')

asyncio.run(main())
