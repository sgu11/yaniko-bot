"""Operator live canary: installed relay -> worker -> native runner -> proxy.
Requires drained relay admission. Restores the original bot selection. Discord
send is replaced at channel.send; no real Discord post is made.
"""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import http.client
import importlib.util
import io
from importlib.machinery import SourceFileLoader
import json
import os
import socket
import subprocess
import sys
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

if '--live' not in sys.argv or os.getuid()!=0:
    raise SystemExit('Oracle root operator --live required; drain this relay first')
if '--oneshot' in sys.argv:
    raise SystemExit('Discord one-shot model commands have been removed')
sys.path.insert(0,'/usr/local/libexec/yaniko-bot-discord')
import model_profiles, capabilities, generated_image, image_tasks
from usage_ledger import ledger_records, valid_usage_record
spec=importlib.util.spec_from_loader('switch_relay',SourceFileLoader('switch_relay','/usr/local/libexec/yaniko-bot-discord-relay'))
r=importlib.util.module_from_spec(spec);sys.modules[spec.name]=r;spec.loader.exec_module(r)
state=json.loads(subprocess.check_output(['python3','/usr/local/libexec/yaniko-bot-discord-admin','status']))
assert state['ready'] and not state['accepting'] and not state['inflight'] and state['pending']==0

class Client(http.client.HTTPConnection):
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);self.sock.settimeout(5);self.sock.connect(self.host)

async def idle():
    deadline=time.monotonic()+60
    while True:
        c=Client(r.WORKER_SOCKET);c.request('GET','/v1/status');v=json.loads(c.getresponse().read());c.close()
        if v.get('inflight') is False and v.get('stopping') is False:return
        if time.monotonic()>deadline:raise RuntimeError('worker did not become idle')
        await asyncio.sleep(.25)

def operator_calls():
    calls = {}
    for line in ledger_records('/var/lib/yaniko-bot-model-proxy'):
        value = valid_usage_record(json.loads(line))
        if value and value['call_id'] and value['origin'] == 'other':
            calls[value['call_id']] = value
    return calls

def worker_metrics(cursor=None):
    worker_directory = os.path.basename(os.path.dirname(r.WORKER_SOCKET))
    unit = worker_directory + '.service'
    command = ['journalctl', '-u', unit, '--no-pager', '-o', 'json']
    command += ['--after-cursor', cursor] if cursor else ['-n', '1']
    entries = [json.loads(line) for line in subprocess.check_output(command, text=True).splitlines()]
    if cursor is None:
        assert entries
        return entries[-1]['__CURSOR']
    metrics = []
    for entry in entries:
        try:
            value = json.loads(entry.get('MESSAGE', ''))
        except (ValueError, TypeError):
            continue
        if isinstance(value, dict) and value.get('category') == 'resident_turn':
            metrics.append(value)
    return metrics

async def main():
    await idle();before=await r.worker_model()
    google_alias = next((alias for flag, alias in (
        ('--neon', 'neon'), ('--carbon', 'carbon'),
        ('--argon-google', 'argon'), ('--hydrogen', 'hydrogen')
    ) if flag in sys.argv), None)
    if google_alias:
        assert model_profiles.PROFILES[google_alias]['model'] == 'google/gemini-4-' + google_alias
    if not r.MODEL_ADMIN_ID:
        r.MODEL_ADMIN_ID = 10000000000000099
    channel=NS(id=10000000000000002,send=AsyncMock(return_value=NS(id=999)))
    settings=r.Settings('synthetic',r.MODEL_ADMIN_ID,channel.id,10000000000000003)
    app=r.Relay(settings)
    if '--vision-tools' in sys.argv:
        from PIL import Image, ImageDraw, ImageFont
        image = Image.new('RGB', (450, 253), 'white')
        font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf', 30)
        ImageDraw.Draw(image).text((20,90), 'BLUE RIVER 4827', fill='black', font=font)
        stream = io.BytesIO(); image.save(stream, format='PNG')
        fixture = [{'mime':'image/png', 'b64':base64.b64encode(stream.getvalue()).decode()}]
        async def vision_broker(query, images=None, **kwargs):
            assert images is None
            return await r.broker_query(query, fixture, origin='other', **kwargs)
        app = r.Relay(settings, broker=vision_broker)
    def message(command,index):
        return NS(id=index,content=command,guild=NS(id=settings.guild_id),channel=channel,
                  author=NS(id=settings.user_id,bot=False,display_name='operator canary'),
                  webhook_id=None,mentions=[NS(id=10000000000000004)] if '<@10000000000000004>' in command else [],attachments=[],created_at=datetime.now(timezone.utc)+timedelta(seconds=1))
    try:
        primary_receipt = google_alias or any(
            flag in sys.argv for flag in ('--added', '--terra', '--hy4-flash', '--ultrafast')
        )
        if '--ultrafast' in sys.argv:
            aliases = ('sol-ultrafast',)
        elif google_alias:
            aliases = (google_alias,)
        elif '--hy4-flash' in sys.argv:
            aliases = ('hy4-flash',)
        elif '--terra' in sys.argv:
            aliases = ('terra',)
        elif '--added' in sys.argv:
            aliases = ('sonnet','opus','argon','haiku','minimax')
        elif '--defaults' in sys.argv:
            aliases = ('sol','luna','sol-fast','luna-fast')
        else:
            aliases = ('sol-fast','luna-fast','grok-fast') if '--fast' in sys.argv else ('luna','sol','astra')
        for i,alias in enumerate(aliases):
            command_alias = alias.replace('-fast', ' fast').replace('-ultrafast', ' ultrafast')
            assert r.model_command('/model '+command_alias) == (alias, '')
            model=model_profiles.PROFILES[alias]['model'];channel.send.reset_mock()
            await app.handle(message('/model '+command_alias,i*2+1),10000000000000004,r.send_text)
            assert await r.worker_model()==alias
            assert model in channel.send.await_args.args[0]
            totals=await r.fetch_worker_usage();assert totals['ok']
            calls_before = operator_calls() if primary_receipt else {}
            cursor = worker_metrics() if '--vision-tools' in sys.argv else None
            channel.send.reset_mock();start=time.monotonic()
            query = ('합성 연결 검사다. 17+25의 결과 숫자만 답하고 기억에 저장하지 마.' if cursor is None else
                     '합성 연결 검사다. 첨부 이미지의 영문과 숫자를 그대로 읽어라. 반드시 convert_time 도구를 실제 호출해 '
                     'America/Los_Angeles의 2026-11-01 01:30을 Asia/Seoul로 변환하고 중복 시각 두 후보를 모두 보여라. '
                     '답은 이미지 문구와 두 시각만 쓰고 기억에 저장하지 마.')
            command = '<@10000000000000004> '+query
            await app.handle(message(command,i*2+2),10000000000000004,r.send_text)
            await idle()
            expected = ('42',) if cursor is None else ('BLUE RIVER 4827','17:30','18:30')
            assert channel.send.await_count==1 and all(part in channel.send.await_args.args[0] for part in expected)
            if cursor is not None:
                metrics = worker_metrics(cursor)
                assert len(metrics)==1 and metrics[0]['tool_calls_started']>=1
                assert metrics[0]['tool_calls_started']==metrics[0]['tool_calls_completed']
            after=await r.fetch_worker_usage();assert after['ok']
            assert after['totals']==totals['totals']
            assert await r.worker_model()==alias
            if primary_receipt:
                calls_after = operator_calls()
                new = [row for key,row in calls_after.items() if key not in calls_before]
                assert new and all(row['model']==model and row['evidence']=='reported' for row in new), 'primary model receipt required'
                assert sum(row['output'] for row in new) > 0
            print(json.dumps({'alias':alias,'model':model,'selected':True,'native_answer':True,'vision_and_native_tools':cursor is not None,'operator_usage_excluded':True,'seconds':round(time.monotonic()-start,2)}),flush=True)
    finally:
        await idle();await r.worker_model(before)
        assert await r.worker_model()==before
        print('Original selection restored',flush=True)

asyncio.run(main())
