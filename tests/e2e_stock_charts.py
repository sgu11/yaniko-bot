"""Render public-stock Discord replies and optionally save a standalone HTML preview."""
import argparse
import asyncio
from base64 import b64encode
from contextlib import nullcontext
from datetime import datetime, time, timedelta, timezone
from html import escape
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from io import BytesIO
from pathlib import Path
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo


SAMPLES = (
    ('삼전', '삼성전자', '005930', 'KOSPI'),
    ('SOXL', 'SOXL', 'SOXL.K', 'AMEX'),
    ('SOXX', 'SOXX', 'SOXX.O', 'NASDAQ'),
)
SUFFIXES = {'c': 'day', 'w': 'week', 'm': 'month', 'y': 'year'}
USER, CHANNEL, GUILD, BOT = range(10000000000000001, 10000000000000005)


def load_relay(source):
    helpers = source / 'scripts/yaniko' if source else Path('/usr/local/libexec/yaniko-bot-discord')
    sys.path.insert(0, str(helpers))
    path = helpers / 'discord-relay.py' if source else helpers.parent / 'yaniko-bot-discord-relay'
    spec = spec_from_loader('stock_chart_relay', SourceFileLoader('stock_chart_relay', str(path)))
    relay = module_from_spec(spec)
    sys.modules[spec.name] = relay
    spec.loader.exec_module(relay)
    return relay


async def command(relay, text, *, candle_period=None, missing=None):
    import discord
    from PIL import Image
    import stock_chart

    sent = []

    async def send(*args, **kwargs):
        attachment = kwargs.get('file')
        if attachment is not None:
            assert isinstance(attachment, discord.File) and attachment.filename == 'stock-chart.png'
            assert kwargs['reference'].message_id == 1
            png = attachment.fp.read()
            with Image.open(BytesIO(png)) as image:
                image.load()
                assert image.format == 'PNG' and image.size == stock_chart.OUT_SIZE
            sent.append((png, kwargs['content']))
        else:
            sent.append((None, args[0]))
        return NS(id=2)

    settings = relay.Settings('synthetic-token-' * 5, USER, CHANNEL, GUILD)
    guild = NS(id=GUILD, me=NS())
    channel = NS(id=CHANNEL, guild=guild, send=send, permissions_for=lambda _: NS(attach_files=True))
    message = NS(id=1, content=text, guild=guild, channel=channel, mentions=[], attachments=[],
                 author=NS(id=USER, bot=False, display_name='합성'),
                 webhook_id=None, created_at=datetime.now(timezone.utc) + timedelta(seconds=1),
                 to_reference=lambda **_: discord.MessageReference(message_id=1, channel_id=CHANNEL))
    broker = AsyncMock(side_effect=AssertionError('stock cards should not call the model'))
    app = relay.Relay(settings, broker=broker)
    app.ready = True
    reply, send_file, _, _ = app.sender(NS(id=BOT), message)
    with patch.object(stock_chart, 'render_candles', wraps=stock_chart.render_candles) as candles, \
         patch.object(stock_chart, 'render_ticks', wraps=stock_chart.render_ticks) as intraday:
        await app.handle(message, BOT, reply, send_file=send_file)
    broker.assert_not_called()
    assert len(sent) == 1 and app.completed == 1, f'{text}: chart command failed'
    png, caption = sent[0]
    if missing:
        assert png is None and missing in caption, (text, caption)
        return
    assert png is not None and caption is None, text
    if candle_period is None:
        assert intraday.call_count == 1 and not candles.called, text
        return
    assert candles.call_count == 1 and not intraday.called, text
    snapshot = candles.call_args.args[0]
    assert candles.call_args.kwargs['period'] == candle_period
    dates = [row['date'] for row in snapshot['candles']]
    return png, snapshot, dates


def simulated_quote(snapshot, session):
    last = snapshot['candles'][-1]
    day = datetime.strptime(last['date'], '%Y%m%d').date()
    clock = time(16, 30)
    if session == 'PRE_MARKET':
        day += timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
        clock = time(8, 45)
    stamp = datetime.combine(day, clock, tzinfo=ZoneInfo(snapshot['timezone'])).isoformat()
    base = snapshot.get('regular_close') or last['close']
    delta = round(base * 0.01, snapshot['decimal_unit'])
    return {'session': session, 'as_of': stamp, 'price': base + delta,
            'delta': delta, 'percent': delta / base * 100}


def card(title, png, *, session=None, example=False):
    encoded = b64encode(png).decode('ascii')
    if session and example:
        session += ' 예시'
    heading = f'<strong>{escape(session)}</strong>' if session else ''
    return f'''<figure>
  <figcaption><code>{escape(title)}</code>{heading}</figcaption>
  <img width="400" height="120" alt="{escape(title)} {escape(session or '캔들 차트')}" src="data:image/png;base64,{encoded}">
</figure>'''


async def check_charts(relay):
    import naver_stock
    from stock_chart import extended_candle, validate

    print('곱버스: checking domestic ETF line and daily chart routing', flush=True)
    await command(relay, '$곱버스')
    _, etf, _ = await command(relay, '$곱버스 c', candle_period='day')
    assert (etf['api_code'], validate(etf)['market']) == ('252670', 'KOSPI')
    assert not naver_stock.is_extended_session(etf)

    history, extended = [], []
    for term, title, code, exchange in SAMPLES:
        print(f'{title}: checking c/w/m/y and extended-hours routing', flush=True)
        history_cards, extended_cards = [], []
        distinct = set()
        for suffix, period in SUFFIXES.items():
            text = f'${term} {suffix}'
            png, view, dates = await command(relay, text, candle_period=period)
            assert (view['api_code'], validate(view)['market']) == (code, exchange)
            assert 2 <= len(dates) <= naver_stock.DAILY_SESSIONS
            assert png not in distinct, f'{text}: reused the same chart'
            distinct.add(png)
            stamps = [datetime.strptime(date, '%Y%m%d').date() for date in dates]
            buckets = {'day': lambda s: s, 'week': lambda s: s.isocalendar()[:2],
                       'month': lambda s: (s.year, s.month), 'year': lambda s: s.year}
            assert len({buckets[period](stamp) for stamp in stamps}) == len(dates), text
            history_cards.append(card(text, png))
        snapshot = (await naver_stock.fetch_snapshot(term))['snapshot']
        regular = {**snapshot, 'market_status': 'OPEN', 'premarket': None, 'session': None}
        with patch.object(naver_stock, 'fetch_snapshot', AsyncMock(return_value={'ok': True, 'snapshot': regular})):
            await command(relay, f'${term}')
        observed = snapshot.get('premarket') or {}
        for session, label in (('PRE_MARKET', '프리마켓'), ('AFTER_MARKET', '애프터마켓')):
            available = observed.get('session') == session
            quote = observed if available else simulated_quote(snapshot, session)
            sample = {**snapshot, 'market_status': 'CLOSE', 'premarket': quote}
            text = f'${term}'
            provider = nullcontext() if available else patch.object(
                naver_stock, 'fetch_snapshot', AsyncMock(return_value={'ok': True, 'snapshot': sample}))
            with provider:
                png, view, dates = await command(relay, text, candle_period='day')
            assert view['premarket']['price'] == quote['price']
            last = view.get('regular_candle') or view['candles'][-1]
            extra = extended_candle(view, validate(view), last)
            opened = view.get('regular_close') or last['close']
            assert extra['open'] == opened and extra['close'] == quote['price'] and extra['volume'] is None
            assert extra['label'] == ('장전' if session == 'PRE_MARKET' else '장후')
            if session == 'PRE_MARKET':
                assert dates[-1] < quote['as_of'][:10].replace('-', '')
            heading = label + ' 마감' if quote.get('completed') else label
            extended_cards.append(card(text, png, session=heading, example=not available))
        with patch.object(naver_stock, 'fetch_snapshot', AsyncMock(return_value={
                'ok': True, 'snapshot': {**sample, 'candles': []}})):
            await command(relay, text, missing='일봉 차트 자료를 가져오지 못했다')
        history.append((title, history_cards))
        extended.append((title, extended_cards))
    return history, extended


def write_preview(path, history, extended):
    def grid(rows):
        return '\n'.join(f'<h3>{escape(title)}</h3><div class="grid">{"".join(cards)}</div>'
                         for title, cards in rows)

    path.write_text(f'''<!doctype html>
<html lang="ko">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>삼성전자·SOXL·SOXX 차트 미리보기</title>
<style>
:root {{ color: #182638; background: #eef2f6; font-family: -apple-system, BlinkMacSystemFont, "Malgun Gothic", sans-serif; }}
body {{ max-width: 816px; margin: auto; padding: 36px 20px 56px; }}
h1 {{ margin: 0; font-size: clamp(1.6rem, 4vw, 2.5rem); }}
h2 {{ margin-top: 36px; padding-bottom: 9px; border-bottom: 1px solid #bdc9d6; }}
h3 {{ font-size: 1.05rem; margin: 23px 0 10px; }}
p {{ color: #435469; line-height: 1.45; }}
a {{ color: #174a87; }}
.grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }}
figure {{ margin: 0; max-width: 402px; box-sizing: border-box; border: 1px solid #d2dce6; border-radius: 10px; background: #fff; overflow: hidden; }}
figcaption {{ display: flex; align-items: baseline; flex-wrap: wrap; gap: 8px 12px; padding: 11px 14px; background: #f7f9fb; }}
code {{ color: #194b87; font-size: 0.95rem; font-weight: 650; }}
img {{ display: block; width: 100%; height: auto; }}
@media (max-width: 640px) {{ .grid {{ grid-template-columns: 1fr; }} body {{ padding: 24px 14px 40px; }} }}
</style>
<main>
<h1>삼성전자·SOXL·SOXX 차트 미리보기</h1>
<p>Discord에 첨부되는 카드입니다. 차트는 <a href="https://stock.naver.com/">네이버 증권</a> 데이터로 생성한 스냅샷입니다.</p>
<section><h2>주기별 차트</h2>{grid(history)}</section>
<section><h2>프리마켓과 애프터마켓</h2>
{grid(extended)}</section>
</main>
''', encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, help='reviewed checkout, defaults to the installed Oracle paths')
    parser.add_argument('--html', type=Path, help='write a standalone preview to this file')
    args = parser.parse_args()
    history, extended = asyncio.run(check_charts(load_relay(args.source)))
    if args.html:
        write_preview(args.html, history, extended)
    print('Stock chart checks passed.')
