"""Public Naver data -> market commands -> actual Discord File boundary.

Oracle's existing Python/Pillow/fonts are required. Network reads are real;
only Discord sends are mocked. No model, credentials or private state needed.
"""
import argparse
import asyncio
import copy
from datetime import datetime, timedelta, timezone
import importlib
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from unittest.mock import patch

from PIL import Image
import aiohttp
import discord


async def run(args):
    helpers = args.source / 'scripts/yaniko' if args.source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(helpers))
    for name in ('image_profiles','model_profiles','capabilities','generated_image','image_tasks','generated_video',
                 'voice_stt','attach_image','attach_video','video_analysis','x_post','naver_stock','stock_chart',
                 'naver_market','market_situation','market_news','usage_fx'):
        importlib.import_module(name)
    import naver_market as market, naver_stock as stock, market_situation as situation, usage_fx
    relay_path = helpers / 'discord-relay.py' if args.source else Path('/usr/local/libexec/yaniko-bot-discord-relay')
    spec = importlib.util.spec_from_loader('market_relay', SourceFileLoader('market_relay', str(relay_path)))
    relay = importlib.util.module_from_spec(spec); sys.modules[spec.name] = relay; spec.loader.exec_module(relay)
    checked = []
    for category in ('energy','metals','agricultural','transport'):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10),trust_env=False) as session:
            rows = await market.get_json(session, market.BASE + '/' + category)
        available = {row['reutersCode']:row for row in rows}
        for code,(cat,_) in market.INSTRUMENTS.items():
            if cat != category:
                continue
            assert code in available, (code, 'catalog_missing')
            snap = market.parse_quote(available[code],code)
            assert snap['currency'] and snap['current_price'] > 0
            checked.append(code)
    for code,(category,_) in market.INSTRUMENTS.items():
        if category in ('exchange','bond'):
            result = await market.fetch_snapshot(code)
            assert result['ok'], code
            checked.append(code)
    assert len(checked) == len(market.INSTRUMENTS)
    print(json.dumps({'case':'all_market_quote_identities_units_dates','passed':True,'instruments':len(checked)}),flush=True)
    raw = next(row for row in rows if row['reutersCode']=='.BPNI')
    for key,value in (('reutersCode','.BADI'),('unit','USD/BBL'),('localTradedAt','2099-01-01T00:00:00+00:00'),('closePrice','NaN')):
        bad={**raw,key:value}
        try: market.parse_quote(bad,'.BPNI')
        except (ValueError,TypeError): pass
        else: raise AssertionError('unvalidated_market_boundary:'+key)
    assert not market.chart_url('https://127.0.0.1/chart/mobile/world/area/month/.BPNI_end.png','.BPNI')
    assert not market.chart_url('https://financial-vn.pstatic.net/chart/mobile/world/area/month/.BADI_end.png','.BPNI')
    assert stock.parse_request('$100') is None and stock.parse_request('$https://example.com') is None
    assert not market.is_market_term('오늘 시황') and not market.is_market_term('삼성전자')
    assert market.resolve('금')=='GCcv1' and market.resolve('국내금')=='M04020000'
    assert market.resolve('엔')=='FX_JPYKRW' and market.resolve('파나막스')=='.BPNI'
    shipping = (await market.fetch_snapshot('SCFI'))['snapshot']
    style, _, _ = await market.fetch_chart(shipping,daily=True)
    assert style=='line' and 'candles' not in shipping
    print(json.dumps({'case':'market_admission_and_provider_boundaries','passed':True}),flush=True)
    user,channel_id,guild_id,bot=(10000000000000000+n for n in range(1,5))
    for text in ('$유가','$금','$국내금','$달러','$엔 c','$파나막스','$옥수수','$옥수수 c','$구리 c','$SCFI c',
                 '$미국채10','$미국채2','$미국채30 c'):
        calls=[]
        channel=NS(id=channel_id,guild=NS(id=guild_id,me=NS()),
                   permissions_for=lambda _:NS(attach_files=True))
        message=NS(id=1,guild=channel.guild,channel=channel,author=NS(id=user,bot=False,display_name='합성'),
                   webhook_id=None,created_at=datetime.now(timezone.utc)+timedelta(seconds=5),mentions=[],content=text,attachments=[],
                   to_reference=lambda **_:NS(message_id=1))
        async def network_send(**kwargs):
            attachment=kwargs['file']; assert isinstance(attachment,discord.File)
            assert kwargs['suppress_embeds'] and kwargs['content']
            assert len(kwargs['content'].encode('utf-16-le'))//2 <=1900
            raw=attachment.fp.getvalue()
            with Image.open(io.BytesIO(raw)) as image: assert image.size==(800,240) and image.format=='PNG'
            calls.append({'caption':kwargs['content'],'bytes':len(raw),'fp':attachment.fp})
            if args.charts:
                args.charts.mkdir(parents=True,exist_ok=True)
                (args.charts/(text.lstrip('$').replace(' ','-')+'.png')).write_bytes(raw)
            return NS(id=100)
        channel.send=network_send
        async def send_file(channel,png,**kwargs):
            return await relay.send_chart_file(channel,png,reply_source=message,**kwargs)
        async def send(*_args,**_kwargs): raise AssertionError('quote unexpectedly has no chart')
        instance=relay.Relay(relay.Settings('synthetic-token-'*5,user,channel_id,guild_id))
        instance.ready=True
        await instance.handle(message,bot,send,send_file=send_file)
        assert len(calls)==1 and instance.completed==1 and not instance.inflight, text
        assert calls[0]['fp'].closed and user in instance.stock_context
        print(json.dumps({'case':text,'passed':True,'png_bytes':calls[0]['bytes'],'caption_chars':len(calls[0]['caption'])}),flush=True)
    assert (await usage_fx.fetch_usd_krw())['rate'] == (await market.fetch_snapshot('달러'))['snapshot']['current_price']
    async def failed_chart(*_args,**_kwargs): raise ValueError('synthetic_chart_failure')
    with patch.object(market,'fetch_chart',failed_chart):
        partial=await market.market_reply('파나막스')
    assert partial['ok'] and partial['png'] is None and '차트 자료' in partial['text']
    async def failed_quote(*_args,**_kwargs):return {'ok':False,'error_text':'synthetic_unavailable'}
    with patch.object(market,'fetch_snapshot',failed_quote):
        failed=await market.market_reply('유가')
    assert not failed['ok'] and failed['text']=='synthetic_unavailable'
    print(json.dumps({'case':'quote_and_chart_partial_failure','passed':True}),flush=True)
    instance=relay.Relay(relay.Settings('synthetic-token-'*5,user,channel_id,guild_id))
    first=[]
    async def preliminary(text):first.append(text);return True
    ref=await instance.market_reference('현재 코스피 코스닥 시황',on_snapshot=preliminary)
    assert len(first)==1 and ref['preliminary_sent'] and ref['dashboard']
    for code in ('KOSPI','KOSDAQ'):
        block=ref['dashboard']['indices'][code]
        assert block['breadth']['total']>100 and block['flows']['unit']=='억원', code
        assert block['returns']['observed_count']>100 and block['returns']['complete_pagination'], code
        assert block['intraday']['observation_count']>=2, code
    assert ref['dashboard']['sectors']['strongest'] and ref['dashboard']['sectors']['weakest']
    assert len(ref['research_targets'])==2 and ref['analysis_profile']=='market'
    prompt=relay.Conversation().query('현재 시황',{'discord_user_id':str(user),'display_name':'합성','is_bot':False},ref,True)
    assert len(prompt)<=relay.MAX_QUERY and len(json.dumps({'query':prompt},ensure_ascii=False).encode())<=65536
    assert await instance.market_reference('비트코인 시황') is None
    assert await instance.market_reference('오늘 받은 글 요약') is None
    print(json.dumps({'case':'breadth_median_flows_sectors_intraday_to_relay_context','passed':True,
                      'prompt_chars':len(prompt),'indices':{code:{'median_count':b['returns']['observed_count'],
                      'advancing':b['breadth']['advancing'],'declining':b['breadth']['declining']}
                      for code,b in ref['dashboard']['indices'].items()},'errors':ref['dashboard']['errors']}),flush=True)
    situation._medians.clear()
    async def never_ends(*_args,**_kwargs):return [raw]*50
    with patch.object(situation,'get_json',never_ends):
        try: await situation.median_returns(None,'KOSPI',900,'2026-10-08',asyncio.Semaphore(4))
        except ValueError as exc: assert str(exc)=='universe_incomplete'
        else: raise AssertionError('partial_median_accepted')
    print(json.dumps({'case':'incomplete_enumeration_rejected','passed':True}),flush=True)


parser=argparse.ArgumentParser()
parser.add_argument('--source',type=Path)
parser.add_argument('--charts',type=Path)
asyncio.run(run(parser.parse_args()))
