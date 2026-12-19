"""Oracle live acceptance for OSM map visualization (source + installed native Japan travel test)."""
import argparse
import asyncio
import base64
from datetime import datetime, timezone
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace as NS

from PIL import Image

JAPAN_TRAVEL_PROMPT = (
    '이번 일본 여행 동선을 지도로 시각화해줘. '
    '1) 나리타 공항에서 신주쿠역까지 나리타 익스프레스(N\'EX) 이동 경로와 소요시간, '
    '2) 신주쿠역에서 신주쿠 워싱턴 호텔까지의 도보 동선, '
    '3) 신주쿠 워싱턴 호텔 근처 추천 맛집·쇼핑몰 위치와 가까운 야마토 택배(ヤマト運輸) 영업소 위치까지 '
    '적절한 축척으로 나누어서 여러 장의 지도 이미지로 보여줘.'
)
KEIUNKAN_ROAD_TRIP_PROMPT = (
    '도쿄에서 케이운칸 온천 렌터카로 오갈때 중간에 들릴만한 유명 SA 있음? 특산물 음식이 유명하면 더 좋음'
)


def keiunkan_answer_signals(text):
    return {
        'highway_operator_source': bool(re.search(
            r'https://(?:sapa\.c-nexco\.co\.jp|www\.driveplaza\.com)/sapa(?:[/?#]|\b)', text, re.I)),
        'outbound': bool(re.search(r'갈\s*때|가는\s*길|도쿄\s*(?:→|출발)|하행|下り', text)),
        'return': bool(re.search(r'올\s*때|오는\s*길|돌아|귀경|도쿄\s*(?:방향|복귀)|상행|上り', text)),
        'route_exit': bool(re.search(r'(?<![A-Za-z])IC(?![A-Za-z])|インター|나들목|진출', text, re.I)),
        'common_stop': bool(re.search(r'단고[자쟈]카|談合坂', text)),
        'other_corridor': bool(re.search(
            r'가와구치코|카와구치코|모토스[호코]|河口湖|本栖湖|고후미나미|甲府南|'
            r'도메이|신도메이|東名|新東名|스루가완|아시가라|후지카와', text)),
        'futaba_corridor': bool(re.search(r'후타바\s*(?:JCT|분기)|双葉\s*JCT', text, re.I)),
    }


def valid_png(raw):
    with Image.open(io.BytesIO(raw)) as image:
        assert image.format == 'PNG'
        image.load()
        assert 640 <= image.width <= 1280 and 480 <= image.height <= 1080
        assert image.convert('RGB').getextrema() != ((255, 255),) * 3
        return image.size


def source_checks(out_dir):
    import map_visualization

    narita = map_visualization.geocode({'query': '成田国際空港', 'country_code': 'jp', 'limit': 3})
    assert narita['ok'] and narita['count'] >= 1, narita
    shinjuku = map_visualization.geocode({'query': '新宿駅', 'country_code': 'jp', 'limit': 3})
    assert shinjuku['ok'] and shinjuku['count'] >= 1, shinjuku
    hotel = map_visualization.geocode({'query': '新宿ワシントンホテル', 'country_code': 'jp', 'limit': 3})
    assert hotel['ok'] and hotel['count'] >= 1, hotel
    h_lat, h_lon = hotel['results'][0]['lat'], hotel['results'][0]['lon']
    yamato = map_visualization.geocode({'query': 'ヤマト運輸', 'near_lat': h_lat, 'near_lon': h_lon,
                                        'radius_km': 2.0, 'country_code': 'jp', 'limit': 5})
    assert yamato['ok'] and yamato['count'] >= 1, yamato

    s_lat, s_lon = shinjuku['results'][0]['lat'], shinjuku['results'][0]['lon']
    walk = map_visualization.route({
        'profile': 'walking',
        'waypoints': [{'lat': s_lat, 'lon': s_lon}, {'lat': h_lat, 'lon': h_lon}],
    })
    assert walk['ok'] and walk['distance_m'] > 200 and len(walk['points']) >= 5, walk

    n_lat, n_lon = narita['results'][0]['lat'], narita['results'][0]['lon']
    wide = map_visualization.render_map({
        'title': '1. 나리타공항 → 신주쿠역 (나리타 익스프레스)',
        'subtitle': "JR N'EX 직통 약 80~90분 · 광역 이동 경로",
        'markers': [
            {'lat': n_lat, 'lon': n_lon, 'badge': '1', 'label': '나리타 국제공항', 'kind': 'airport'},
            {'lat': 35.6812, 'lon': 139.7671, 'badge': '2', 'label': '도쿄역(경유)', 'kind': 'station'},
            {'lat': s_lat, 'lon': s_lon, 'badge': '3', 'label': '신주쿠역', 'kind': 'station', 'color': 'red'},
        ],
        'paths': [
            {'points': [[n_lat, n_lon], [35.6130, 140.1134], [35.6812, 139.7671], [35.6285, 139.7388], [s_lat, s_lon]],
             'style': 'rail', 'color': 'red', 'arrow': True, 'label': "N'EX 철도 경로"},
        ],
        'note': '출처: OpenStreetMap · 주요 정차역 기준 광역 표시',
    })
    assert wide['ok'], wide
    wide_raw = base64.b64decode(wide['image']['b64'], validate=True)
    wide_size = valid_png(wide_raw)

    y_lat, y_lon = yamato['results'][0]['lat'], yamato['results'][0]['lon']
    local = map_visualization.render_map({
        'title': '2. 신주쿠역 → 신주쿠 워싱턴 호텔 · 야마토 영업소',
        'subtitle': f"도보 약 {walk['duration_min']}분 ({walk['distance_m']}m) · 호텔 반경 500m",
        'markers': [
            {'lat': s_lat, 'lon': s_lon, 'badge': '1', 'label': '신주쿠역', 'kind': 'station'},
            {'lat': h_lat, 'lon': h_lon, 'badge': '2', 'label': '신주쿠 워싱턴 호텔', 'kind': 'hotel'},
            {'lat': y_lat, 'lon': y_lon, 'badge': '택', 'label': yamato['results'][0]['name'], 'kind': 'parcel'},
        ],
        'paths': [
            {'points': walk['points'], 'style': 'solid', 'color': 'blue', 'arrow': True, 'label': '도보 이동 동선'},
        ],
        'shapes': [
            {'type': 'circle', 'lat': h_lat, 'lon': h_lon, 'radius_km': 0.5, 'color': 'purple', 'label': '호텔 반경 500m'},
        ],
        'note': '출처: OpenStreetMap / OSRM 도보 경로',
    })
    assert local['ok'], local
    local_raw = base64.b64decode(local['image']['b64'], validate=True)
    local_size = valid_png(local_raw)

    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / 'source-wide.png').write_bytes(wide_raw)
        (out_dir / 'source-local.png').write_bytes(local_raw)

    print(json.dumps({
        'source_ok': True,
        'walk_m': walk['distance_m'], 'walk_min': walk['duration_min'],
        'yamato_hits': yamato['count'],
        'wide': {'size': wide_size, 'bytes': len(wide_raw), 'zoom': wide['zoom']},
        'local': {'size': local_size, 'bytes': len(local_raw), 'zoom': local['zoom']},
    }, ensure_ascii=False))


async def live_japan_travel(out_dir, case, profile):
    import discord

    loader = SourceFileLoader('map_live_relay', '/usr/local/libexec/yaniko-bot-discord-relay')
    spec = importlib.util.spec_from_loader(loader.name, loader)
    relay = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = relay
    spec.loader.exec_module(relay)
    from model_profiles import SELECTABLE_PROFILES

    if profile is not None and profile not in SELECTABLE_PROFILES:
        raise SystemExit(f'unknown model profile: {profile}')

    state = json.loads(subprocess.check_output(
        ['/usr/bin/python3', '/usr/local/libexec/yaniko-bot-discord-admin', 'status']))
    assert state['ready'] and not state['accepting'] and not state['inflight'] and not state['pending'], state

    prompt = KEIUNKAN_ROAD_TRIP_PROMPT if case == 'keiunkan' else JAPAN_TRAVEL_PROMPT
    guild_id, channel_id, user_id, bot_id = (10**16 + index for index in range(1, 5))
    guild = NS(id=guild_id, me=None)
    channel = NS(id=channel_id, guild=guild, permissions_for=lambda _: NS(attach_files=True))
    message = NS(id=200, content=f'<@{bot_id}> {prompt}', channel=channel, guild=guild,
                 attachments=[], reference=None,
                 author=NS(id=user_id, bot=False, display_name='operator canary'),
                 webhook_id=None, mentions=[NS(id=bot_id)])
    message.to_reference = lambda **_: discord.MessageReference(
        message_id=message.id, channel_id=channel_id, guild_id=guild_id)
    files = []
    sent_text = []
    research_policy = None
    final_text = ''

    async def network_send(text, **kwargs):
        assert kwargs['reference'].message_id == message.id
        assert kwargs['allowed_mentions'].everyone is False
        sent_text.append(text)
        single = kwargs.get('file')
        batch = kwargs.get('files') or ([] if single is None else [single])
        for attachment in batch:
            assert isinstance(attachment, discord.File) and attachment.filename.endswith('.png')
            files.append((attachment, attachment.filename, attachment.fp.read()))
        return NS(id=201 + len(sent_text), channel=channel)

    async def operator_broker(query, images=None, **kwargs):
        nonlocal research_policy, final_text
        research_policy = 'standard'
        for policy in ('TRAVEL', 'COMPLEX', 'COVERAGE', 'TOPIC', 'QUICK'):
            header = getattr(relay, f'{policy}_RESEARCH_HEADER', None)
            if header and query.startswith(header):
                research_policy = policy.lower()
                break
        if profile is not None:
            kwargs['profile'] = profile
        answer = await relay.broker_query(query, images, origin='other', **kwargs)
        final_text = str(answer)
        return answer

    channel.send = network_send
    settings = relay.Settings('synthetic', user_id, channel_id, guild_id)
    app = relay.Relay(settings, broker=operator_broker)
    app.ready = True
    before, totals = await relay.worker_model(), await relay.fetch_worker_usage()
    message.created_at = datetime.now(timezone.utc)
    send, _send_file, _activity, _signal = app.sender(user_id, message)
    started = time.monotonic()
    await app.handle(message, bot_id, send)
    elapsed = round(time.monotonic() - started, 2)

    assert await relay.worker_model() == before
    assert (await relay.fetch_worker_usage())['totals'] == totals['totals']

    meta = []
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
    for idx, (attachment, filename, raw) in enumerate(files, 1):
        assert attachment.fp.closed
        size = valid_png(raw)
        if out_dir:
            (out_dir / f'live-{idx}-{filename}').write_bytes(raw)
        meta.append({'filename': filename, 'size': size, 'bytes': len(raw)})

    signals = keiunkan_answer_signals(final_text) if case == 'keiunkan' else {}
    live_ok = app.completed == 1 and (
        research_policy == 'complex' and len(files) >= 1
        and all(signals[key] for key in ('common_stop', 'other_corridor', 'futaba_corridor', 'outbound', 'return'))
        if case == 'keiunkan' else len(files) >= 2
    )
    print(json.dumps({
        'live_ok': live_ok,
        'case': case,
        'file_count': len(files),
        'files': meta,
        'selection': before,
        'profile': profile or before,
        'research_policy': research_policy,
        'elapsed_seconds': elapsed,
        **({'answer_signals': signals} if signals else {}),
        'body': '\n\n'.join(sent_text),
    }, ensure_ascii=False))
    return live_ok


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--case', choices=('tokyo-transit', 'keiunkan'), default='tokyo-transit')
    parser.add_argument('--profile', help='One-shot installed model profile for the live turn')
    parser.add_argument('--output-dir', type=Path)
    args = parser.parse_args()
    if args.live:
        if not asyncio.run(live_japan_travel(args.output_dir, args.case, args.profile)):
            raise SystemExit(1)
    else:
        if args.case != 'tokyo-transit' or args.profile is not None:
            parser.error('--case keiunkan and --profile require --live')
        root = args.source or Path('/usr/local/libexec/yaniko-bot-discord')
        sys.path.insert(0, str(root / 'scripts/yaniko' if (root / 'scripts/yaniko').is_dir() else root))
        source_checks(args.output_dir)


if __name__ == '__main__':
    main()
