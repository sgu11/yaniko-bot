"""Oracle visualization checks. Live mode stubs only the Discord network send."""
import argparse
import asyncio
import base64
from datetime import datetime, timezone
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace as NS
from unittest.mock import patch

from PIL import Image, ImageChops, ImageFont

HOST_HELPERS = Path('/usr/local/libexec/yaniko-bot-discord')
LCK = 'lck 스토브리그 결과 표로 정리해줘'
REPAIR = '누락된거 찾아서 다시 보여줘'
CHART = '관측값 A=4, B=8, C=3을 세로 막대 차트로 보여줘. 단위는 건이야.'
DIAGRAM = '작업 요청 → 입력 검증 → 렌더링 → Discord 첨부 순서를 흐름도로 그려줘.'
BRANCHES = ('요청 검증, 자료 조회, PNG 렌더링, Discord 전송이 차례로 진행되는 시스템이 있어. '
            '각 단계의 성공과 실패가 어디서 갈라지고 이용자가 무엇을 받는지 처음 보는 사람에게 설명해줘.')
SUMMARY = ('다음 운영 절차를 새로 들어온 동료가 이해하기 쉽게 요약해줘. 접수하면 긴급도를 확인한다. '
           '긴급하면 당직자가 즉시 조치하고, 그 외에는 업무 시간에 담당 팀이 처리한다. '
           '두 경우 모두 해결을 확인한다. 해결되지 않았으면 상급 담당자에게 넘기고, 해결됐으면 기록을 남기고 종료한다.')
PLAIN = '64를 8로 나누면 얼마야?'
RESEARCH = '일식이 매달 일어나지 않는 이유와 개기일식이 일어나는 조건을 NASA 자료로 조사해줘.'


def valid_png(raw):
    with Image.open(io.BytesIO(raw)) as image:
        assert image.format == 'PNG'
        image.load()
        assert 0 < image.width <= 1440 and 0 < image.height <= 1800
        assert image.convert('RGB').getextrema() != ((255, 255),) * 3
        return image.size


def mixed_table_checks(render):
    from visualization import TABLE_FONT_DIR

    args = {
        'title': '店舗比較', 'headers': ['店名', '가격'],
        'rows': [['吉野家', '500'], ['髙﨑珈琲 コーヒー すき家', '650']],
        'note': '税込',
    }
    glyphs = ''.join((args['title'], *args['headers'], *(row[0] for row in args['rows']), args['note']))
    for weight in ('Regular', 'Bold'):
        font = ImageFont.truetype(TABLE_FONT_DIR / f'NotoSansCJKjp-{weight}.otf', 27)
        missing = bytes(font.getmask('\U0010ffff'))
        for char in set(glyphs) - {' '}:
            mask = font.getmask(char)
            assert mask.getbbox() and bytes(mask) != missing, (weight, char)

    result = render(args)
    assert result['ok'] and result['count'] == 2, result.get('error_category')
    raw = base64.b64decode(result['image']['b64'], validate=True)
    assert valid_png(raw) == (1280, 294)
    with Image.open(io.BytesIO(raw)) as image:
        bands = [(24, 66, '#FFFFFF'), (80, 130, '#213C5A'), (130, 180, '#FFFFFF'),
                 (180, 230, '#F0F5FA'), (242, 270, '#FFFFFF')]
        for top, bottom, color in bands:
            crop = image.crop((36, top, 200, bottom))
            assert ImageChops.difference(crop, Image.new('RGB', crop.size, color)).getbbox(), top
    return raw


def source_checks(pele_dir):
    from PIL import ImageDraw, ImageFont
    import chart_tools
    import visualization
    from stock_chart import FONT_PATH

    if pele_dir:
        visualization.PELE_DIR = pele_dir
    sources = {
        'flowchart': 'flowchart TD\n A["요청 접수"] --> B["자료 확인"]',
        'xychart': 'xychart\n title "집계"\n x-axis ["가", "나", "다"]\n y-axis "건" 0 --> 12\n bar [4, 8, 3]',
        'sequence': 'sequenceDiagram\n participant A as 사용자\n participant B as 봇\n A->>B: 요청\n B-->>A: 표 첨부',
        'mindmap': 'mindmap\n  root((서비스 기능))\n    조회\n      검색\n    전달\n      알림',
        'state': 'stateDiagram-v2\n  state "대기" as waiting\n  state "처리" as running\n  waiting --> running: 접수',
        'swimlane': ('swimlane-beta TB\n  subgraph intake [요청자]\n    A[제출]\n  end\n'
                     '  subgraph review [검토자]\n    B[확인]\n  end\n  A --> B'),
        'treemap': 'treemap-beta\n"전체 비용"\n  "운영": 60\n  "개발": 40',
    }
    for kind, source in sources.items():
        result = visualization.render_pele({'source': source})
        assert result['ok'], (kind, result.get('error_category'))
        valid_png(base64.b64decode(result['image']['b64'], validate=True))
    assert not visualization.render_pele({'source': 'unsupported plain text'})['ok']
    result = visualization.render_table({
        'title': '한글·영문 데이터 비교', 'headers': ['팀', '변경 내용', '수치'],
        'rows': [['1번 팀', '긴 내용과 한글 줄바꿈 테스트 ' * 3, '-12.4%'],
                 ['2번 팀', 'A & B\n두 번째 줄', '']],
        'note': '자료 기준일 11월 20일',
    })
    assert result['ok'] and result['count'] == 2 and result['width'] == 1280
    assert valid_png(base64.b64decode(result['image']['b64'], validate=True)) == (result['width'], result['height'])
    mixed_table_checks(visualization.render_table)
    draw = ImageDraw.Draw(Image.new('RGB', (1, 1)))
    font = ImageFont.truetype(FONT_PATH, 27)
    names = ['Cuzz(11.17)·', 'Ucal(11.18)']
    width = max(draw.textlength(name, font=font) for name in names)
    assert visualization._wrap(draw, ''.join(names), font, width) == names
    assert not visualization.render_table({'title': '잘못된 표', 'headers': ['팀'], 'rows': [[]]})['ok']
    title = chart_tools.table_title(LCK)
    assert title == 'lck 스토브리그 결과'
    assert not chart_tools.table_title(LCK + ' CSV로')
    assert not chart_tools.table_title('반 대표로 발표해줘')
    fence = chr(96) * 3
    plain = '팀  상태\n-------\nKT   공식\n-------\nHLE  보도'
    markdown = '| 팀 | 상태 |\n|---|---|\n| KT | 공식 |'
    tagged = f'{fence}pillow-table\n{markdown}\n{fence}'
    with patch.object(chart_tools, 'request',
                      side_effect=lambda route, args, **kwargs: visualization.render_table(args)) as broker:
        for block in (f'{fence}\n{plain}\n{fence}', f'{fence}\n{markdown}\n{fence}', tagged):
            chart_tools.begin_turn()
            try:
                answer = f'조사 결과입니다.\n\n{block}\n\n자료 기준일은 오늘입니다.'
                assert chart_tools.render_text_table(answer, title) == '조사 결과입니다.\n\n자료 기준일은 오늘입니다.'
                artifact = chart_tools.take_chart()
                valid_png(base64.b64decode(artifact['b64'], validate=True))
                assert broker.call_args.args[0] == 'table'
            finally:
                chart_tools.end_turn()
        malformed = f'{fence}\n{plain}\n미확인\n{fence}'
        chart_tools.begin_turn()
        try:
            assert chart_tools.render_text_table(malformed, title) == malformed
            assert chart_tools.take_chart() is None and broker.call_count == 3
        finally:
            chart_tools.end_turn()
    print(f'{len(sources)} Pele formats, Korean/Japanese table and invalid inputs passed')


async def live(case, output):
    import discord

    loader = SourceFileLoader('visualization_relay', '/usr/local/libexec/yaniko-bot-discord-relay')
    spec = importlib.util.spec_from_loader(loader.name, loader)
    relay = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = relay
    spec.loader.exec_module(relay)
    state = json.loads(subprocess.check_output(
        ['/usr/bin/python3', '/usr/local/libexec/yaniko-bot-discord-admin', 'status']))
    assert state['ready'] and not state['accepting'] and not state['inflight'] and not state['pending']

    guild_id, channel_id, user_id, bot_id = (10**16 + index for index in range(1, 5))
    guild = NS(id=guild_id, me=None)
    channel = NS(id=channel_id, guild=guild, permissions_for=lambda _: NS(attach_files=True))
    prompt = {'lck': LCK, 'repair': REPAIR, 'chart': CHART, 'diagram': DIAGRAM,
              'branches': BRANCHES, 'summary': SUMMARY, 'plain': PLAIN, 'research': RESEARCH}[case]
    message = NS(id=100, content=f'<@{bot_id}> {prompt}', channel=channel, guild=guild,
                 attachments=[], reference=None,
                 author=NS(id=user_id, bot=False, display_name='operator canary'),
                 webhook_id=None, mentions=[NS(id=bot_id)])
    message.to_reference = lambda **_: discord.MessageReference(
        message_id=message.id, channel_id=channel_id, guild_id=guild)
    files = []
    sent_text = []

    async def network_send(text, **kwargs):
        sent_text.append(text)
        attachment = kwargs.get('file')
        if attachment is not None:
            assert isinstance(attachment, discord.File) and attachment.filename.endswith('.png')
            assert kwargs['reference'].message_id == message.id
            assert kwargs['allowed_mentions'].everyone is False
            files.append((attachment, attachment.fp.read()))
        return NS(id=101 + len(sent_text), channel=channel)

    async def operator_broker(query, images=None, **kwargs):
        return await relay.broker_query(query, images, origin='other', **kwargs)

    channel.send = network_send
    settings = relay.Settings('synthetic', user_id, channel_id, guild_id)
    app = relay.Relay(settings, broker=operator_broker)
    app.ready = True
    if case == 'repair':
        app.conversation.remember(
            LCK, '디플러스 기아·농심·DN 수퍼스·키움 DRX·한진 브리온은 아직 조회하지 못했다.',
            {'discord_user_id': str(user_id), 'display_name': 'operator canary', 'is_bot': False})
    before, totals = await relay.worker_model(), await relay.fetch_worker_usage()
    message.created_at = datetime.now(timezone.utc)
    send, _send_file, _activity, _signal = app.sender(user_id, message)
    await app.handle(message, bot_id, send)
    assert app.completed == 1 and len(files) == (0 if case == 'plain' else 1), (case, len(files), sent_text)
    assert all(chr(96) * 3 + 'mermaid' not in text for text in sent_text)
    dimensions, raw = None, b''
    if files:
        attachment, raw = files[0]
        assert attachment.fp.closed
        dimensions = valid_png(raw)
    assert await relay.worker_model() == before
    assert (await relay.fetch_worker_usage())['totals'] == totals['totals']
    if output and raw:
        output.write_bytes(raw)
    print(json.dumps({'case': case, 'size': dimensions, 'bytes': len(raw), 'selection': before,
                      'body': '\n\n'.join(sent_text)}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path)
    parser.add_argument('--pele-dir', type=Path)
    parser.add_argument('--live', choices=['lck', 'repair', 'chart', 'diagram', 'branches', 'summary', 'plain', 'research'])
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    sys.path.insert(0, str(args.source / 'scripts/yaniko' if args.source else HOST_HELPERS))
    if args.live:
        asyncio.run(live(args.live, args.output))
    else:
        source_checks(args.pele_dir)


if __name__ == '__main__':
    main()
