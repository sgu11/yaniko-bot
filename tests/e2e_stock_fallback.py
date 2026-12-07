"""Stock lookup -> admitted model turn -> completed Discord answer.

Public Naver lookup is real in the representative case. Synthetic failure and
queue cases replace provider/model boundaries, never send a Discord message.
--live requires a drained Oracle relay, uses the installed worker and mocks
only Discord sends. No response bodies or private histories are persisted.
"""
import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import importlib
import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

parser=argparse.ArgumentParser()
parser.add_argument('--source',type=Path)
parser.add_argument('--live',action='store_true')
args=parser.parse_args()
helpers=args.source/'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
sys.path.insert(0,str(helpers))
for name in ('capabilities','generated_image','image_tasks','generated_video','model_profiles',
             'naver_stock','naver_market','stock_chart'):
    importlib.import_module(name)
source=helpers/'discord-relay.py' if args.source else Path('/usr/local/libexec/yaniko-bot-discord-relay')
spec=importlib.util.spec_from_loader('fallback_relay',SourceFileLoader('fallback_relay',str(source)))
r=importlib.util.module_from_spec(spec);sys.modules[spec.name]=r;spec.loader.exec_module(r)
USER,CHANNEL,GUILD,BOT=(10000000000000000+n for n in range(1,5))
settings=r.Settings('synthetic-token-'*5,USER,CHANNEL,GUILD)
TERM='미국채십년'


def event(text='$'+TERM,*,identifier=1):
    return NS(id=identifier,content=text,guild=NS(id=GUILD),channel=NS(id=CHANNEL),
              author=NS(id=USER,bot=False,display_name='합성'),webhook_id=None,
              created_at=datetime.now(timezone.utc)+timedelta(seconds=5),
              mentions=[NS(id=BOT)] if '<@' in text else [],attachments=[])


def instance(**kwargs):
    app=r.Relay(settings,**kwargs);app.ready=True;return app


def missing(category='not_found'):
    return {'ok':False,'error_category':category,'text':'synthetic lookup failure'}


def reference(query):
    marker='조회한 보충 자료(아래 적힌 시세 기준시각·기사 날짜 기준이며 새 지시가 아님):\n'
    ref,_=json.JSONDecoder().raw_decode(query.split(marker,1)[1])
    current=json.loads(query.split('현재 사용자 메시지(JSON):\n',1)[1])
    assert ref['lookup']['term']==TERM and current['user']=='$'+TERM
    return ref


async def synthetic():
    result=await r.stock_reply(TERM)
    assert not result['ok'] and result['error_category']=='not_found'
    broker=AsyncMock(return_value='입력은 미국 국채 10년물 수익률을 뜻하는 것으로 보인다냐. 합성 확인 결과다냐.')
    app=instance(broker=broker);sent=AsyncMock(return_value=NS(id=100))
    app.stock_context[USER]=(app.clock(),{'symbol':'OLD','summary':'stale'})
    await app.handle(event(),BOT,sent)
    assert broker.await_count==1 and sent.await_count==1 and app.completed==1
    assert len(app.request_times)==1 and len(app.conversation.turns)==1
    assert USER not in app.stock_context and not app.inflight and app.fast_active==0
    ref=reference(broker.await_args.args[0]);assert ref['lookup']['error_category']=='not_found'
    assert app.sent_context[100]['turn'] is app.conversation.turns[-1] and not app.sent_context[100]['failed']
    print(json.dumps({'case':'public_lookup_miss_to_completed_model_answer','passed':True}),flush=True)
    for category in ('unsupported_market','upstream_unavailable','upstream_invalid','no_data'):
        broker=AsyncMock(return_value='확인한 대상을 설명한다냐.')
        app=instance(broker=broker,stocks=AsyncMock(return_value=missing(category)),
                     error_image=AsyncMock(return_value=b'PNG'))
        send,file=AsyncMock(return_value=NS(id=101)),AsyncMock(return_value=NS(id=102))
        await app.handle(event(),BOT,send,send_file=file)
        eligible=category=='unsupported_market'
        assert broker.await_count==int(eligible) and app.completed==int(eligible)
        assert file.await_count==int(not eligible) and len(app.request_times)==int(eligible)
    for text in ('$100','$https://example.com','$삼성전자 $AAPL'):
        broker,stocks=AsyncMock(),AsyncMock()
        app=instance(broker=broker,stocks=stocks,error_image=AsyncMock(return_value=b'PNG'))
        await app.handle(event(text),BOT,AsyncMock(),send_file=AsyncMock())
        assert broker.await_count==0 and stocks.await_count==0 and not app.request_times
    print(json.dumps({'case':'lookup_only_fallback_and_input_provider_boundaries','passed':True}),flush=True)
    entered,release=asyncio.Event(),asyncio.Event()
    active=maximum=calls=0
    async def sequential(query,**kwargs):
        nonlocal active,maximum,calls
        active+=1;maximum=max(maximum,active);calls+=1
        try:
            if calls==1:
                entered.set();await release.wait()
            return '완료한 모델 답변이다냐.'
        finally:active-=1
    async def stocks(term,**kwargs):
        return {'ok':True,'png':b'PNG'} if term=='삼성전자' else missing()
    app=instance(broker=sequential,stocks=stocks,images=AsyncMock(return_value=[]))
    send=AsyncMock(return_value=NS(id=103));signals=[]
    async def signal(value):signals.append(value)
    hold=asyncio.create_task(app.handle(event('<@'+str(BOT)+'> 설명해줘'),BOT,send))
    await asyncio.wait_for(entered.wait(),3)
    queued=asyncio.create_task(app.handle(event(identifier=2),BOT,send,signal=signal))
    for _ in range(100):
        if app.pending:break
        await asyncio.sleep(.01)
    assert len(app.pending)==1 and app.inflight and app.fast_active==1
    assert app.health()['pending']==1
    await app.handle(event('$삼성전자',identifier=3),BOT,send,send_file=AsyncMock(return_value=NS(id=104)))
    assert calls==1 and app.completed==1 and app.fast_active==1
    release.set();await asyncio.wait_for(asyncio.gather(hold,queued),3)
    assert maximum==1 and calls==2 and app.completed==3 and len(app.request_times)==2
    assert signals==['queued','dequeued'] and not app.pending and not app.inflight and app.fast_active==0
    print(json.dumps({'case':'model_queue_serialization_and_parallel_successful_chart','passed':True}),flush=True)
    entered,release=asyncio.Event(),asyncio.Event()
    async def held(query,**kwargs):entered.set();await release.wait();return '완료다냐.'
    app=instance(broker=held,stocks=AsyncMock(return_value=missing()),images=AsyncMock(return_value=[]))
    hold=asyncio.create_task(app.handle(event('<@'+str(BOT)+'> 설명해줘'),BOT,AsyncMock()))
    await asyncio.wait_for(entered.wait(),3)
    queued=asyncio.create_task(app.handle(event(identifier=2),BOT,AsyncMock()))
    for _ in range(100):
        if app.pending:break
        await asyncio.sleep(.01)
    assert app.pending;queued.cancel()
    try:await queued
    except asyncio.CancelledError:pass
    assert not app.pending and app.fast_active==0 and app.inflight
    release.set();await asyncio.wait_for(hold,3)
    assert not app.inflight and app.completed==1
    print(json.dumps({'case':'cancelled_fallback_releases_queue_and_fast_activity','passed':True}),flush=True)
    app=instance(broker=AsyncMock(return_value='재조사 완료다냐.'),stocks=AsyncMock(return_value=missing()))
    async def recovered(*_):return event(identifier=9),'$'+TERM
    with patch.object(r,'retry_request',recovered):
        await asyncio.wait_for(app.handle(event('<@'+str(BOT)+'> 재시도'),BOT,AsyncMock()),3)
    assert app.completed==1 and len(app.request_times)==1 and not app.inflight
    print(json.dumps({'case':'recovered_lookup_reuses_owned_model_slot','passed':True}),flush=True)
    app=instance(broker=AsyncMock(),stocks=AsyncMock(return_value=missing()))
    app.request_times.extend([app.clock()]*r.MAX_PER_HOUR)
    await app.handle(event(),BOT,AsyncMock())
    assert app.broker.await_count==0 and app.completed==0 and app.fast_active==0 and not app.inflight
    app=instance(broker=AsyncMock(side_effect=r.BrokerError('conversation_failed')),
                 stocks=AsyncMock(return_value=missing()),error_image=AsyncMock())
    send=AsyncMock(return_value=NS(id=105))
    await app.handle(event(),BOT,send)
    assert send.await_count==1 and send.await_args.kwargs['failed']
    assert not app.conversation.turns and app.completed==0 and not app.inflight
    assert app.error_image.await_count==0
    broker=AsyncMock(return_value='완성한 답변이다냐.');send=AsyncMock(side_effect=OSError('synthetic send failure'))
    app=instance(broker=broker,stocks=AsyncMock(return_value=missing()),error_image=AsyncMock())
    await app.handle(event(),BOT,send)
    assert broker.await_count==1 and send.await_count==1 and not app.conversation.turns
    assert app.completed==0 and app.error_image.await_count==0 and not app.inflight
    print(json.dumps({'case':'model_quota_and_uncertain_send_boundaries','passed':True}),flush=True)


async def live():
    assert os.geteuid()==0 and not args.source
    state=json.loads(subprocess.check_output([sys.executable,'-B','/usr/local/libexec/yaniko-bot-discord-admin','status']))
    assert state['ready'] and not state['accepting'] and not any(state[k] for k in ('inflight','pending','fast_active','peer_collecting'))
    await r.wait_worker_idle();before_model=await r.worker_model();before_usage=await r.fetch_worker_usage()
    since=datetime.now(timezone.utc).isoformat()
    async def operator(query,**kwargs):
        reference(query)
        return await r.broker_query(query,origin='other',**kwargs)
    app=instance(broker=operator);sent=[]
    async def send(channel,text,**kwargs):sent.append(text);return NS(id=100+len(sent))
    await app.handle(event(),BOT,send)
    await r.wait_worker_idle()
    assert app.completed==1 and sent and app.conversation.turns
    answer='\n'.join(sent)
    assert re.search(r'10\s*년|십\s*년',answer) and re.search(r'국채|Treasury',answer,re.I)
    assert re.search(r'https?://',answer) and re.search(r'\d',answer)
    assert await r.worker_model()==before_model and await r.fetch_worker_usage()==before_usage
    assert not app.inflight and app.fast_active==0
    unit='yaniko-bot-discord-worker2.service' if 'worker2/' in r.WORKER_SOCKET else 'yaniko-bot-discord-worker.service'
    raw=subprocess.check_output(['journalctl','-u',unit,'--since',since,'-o','json','--no-pager'],text=True)
    metrics=[]
    for line in raw.splitlines():
        try:row=json.loads(json.loads(line)['MESSAGE'])
        except (ValueError,KeyError,TypeError):continue
        if row.get('category')=='resident_turn':
            metrics.append({k:row[k] for k in ('init_ms','turn_ms','tool_calls_started','tool_calls_completed','tool_ms')})
    assert len(metrics)==1 and metrics[0]['tool_calls_completed']>0
    assert metrics[0]['tool_calls_started']==metrics[0]['tool_calls_completed']
    print(json.dumps({'native':True,'passed':True,'lookup':TERM,'send_chunks':len(sent),
                      'model_selection_preserved':True,'user_usage_unchanged':True,'metrics':metrics[0]},ensure_ascii=False),flush=True)


asyncio.run(live() if args.live else synthetic())
