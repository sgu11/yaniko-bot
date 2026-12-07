"""Critical boundary checks for OSM map tools and multi-map Discord delivery."""
import asyncio
import base64
import importlib.util
from importlib.machinery import SourceFileLoader
import json
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'scripts' / 'yaniko'
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import chart_tools
import map_visualization
import prompt_modules

TINY_PNG_B64 = base64.b64encode(
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01'
    b'\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02'
    b'\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82'
).decode('ascii')
TINY_PNG = {'mime': 'image/png', 'b64': TINY_PNG_B64}


def _load(name, path):
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


class MapVisualizationTests(unittest.TestCase):
    def test_driving_stops_are_checked_against_each_route(self):
        start = {'lat': 35.68963, 'lon': 139.70053}
        destination = {'lat': 35.554626, 'lon': 138.306279}
        dangozaka = {'lat': 35.632455, 'lon': 139.063668, 'label': '談合坂SA 下り'}
        futaba = {'lat': 35.676294, 'lon': 138.514517, 'label': '双葉SA 下り'}

        def route_with(*stops, roads):
            return {
                'distance': 187_000, 'duration': 11_000,
                'geometry': {'coordinates': [[p['lon'], p['lat']] for p in (start, *stops, destination)]},
                'legs': [{'steps': [{'ref': ref, 'distance': 40_000} for ref in roads]}],
            }

        primary = route_with(dangozaka, {'lat': 35.503, 'lon': 138.73}, roads=('E20', 'E68'))
        alternative = route_with(dangozaka, futaba, roads=('E20', 'E52'))
        with mock.patch.object(map_visualization, '_fetch_json', return_value={'routes': [primary, alternative]}) as fetch:
            result = map_visualization.route({
                'profile': 'driving', 'waypoints': [start, destination], 'check_stops': [dangozaka, futaba],
            })
        self.assertTrue(result['ok'])
        self.assertIn('steps=true&alternatives=true', fetch.call_args.args[0])
        self.assertEqual([road['ref'] for road in result['major_roads']], ['E20', 'E68'])
        along, off = result['stop_checks']
        self.assertTrue(along['near_route'])
        self.assertEqual(along['position_band'], 'midway')
        self.assertFalse(off['near_route'])
        self.assertGreater(off['off_route_km'], 10)
        self.assertNotIn('progress_pct', off)
        candidate = result['alternatives'][0]
        self.assertTrue(candidate['stop_checks'][1]['near_route'])
        self.assertEqual(candidate['stop_checks'][1]['position_band'], 'late')
        self.assertNotIn('elapsed_min', candidate['stop_checks'][1])

    def test_route_id_and_multi_map_turn_lifecycle(self):
        observed_map_payloads = []

        def fake_request(route, args, **_kwargs):
            if route == 'geocode':
                return {'ok': True, 'count': 1, 'provider': 'nominatim',
                        'results': [{'name': '新宿駅', 'display_name': '新宿駅', 'lat': 35.6896, 'lon': 139.7005}]}
            if route == 'route':
                return {'ok': True, 'profile': 'walking', 'distance_km': 0.86, 'distance_m': 865,
                        'duration_min': 11.6, 'points': [[35.6896, 139.7005], [35.6880, 139.6960], [35.6870, 139.6925]],
                        'point_count': 3, 'provider': 'OSRM (OpenStreetMap)'}
            if route == 'map':
                observed_map_payloads.append(args)
                return {'ok': True, 'image': dict(TINY_PNG), 'zoom': 15, 'width': 1080, 'height': 760}
            raise AssertionError(route)

        with mock.patch.object(chart_tools, 'request', side_effect=fake_request):
            self.assertEqual(chart_tools.handle_geocode({'query': '新宿駅'})['error_category'], 'discord_turn_required')
            chart_tools.begin_turn()
            try:
                geo = chart_tools.handle_geocode({'query': '新宿駅'})
                self.assertTrue(geo['ok'])
                rt = chart_tools.handle_route({
                    'profile': 'walking',
                    'waypoints': [{'lat': 35.6896, 'lon': 139.7005}, {'lat': 35.6870, 'lon': 139.6925}],
                })
                self.assertTrue(rt['ok'])
                self.assertNotIn('points', rt)
                rid = rt['route_id']

                for idx in range(4):
                    res = chart_tools.handle_map({
                        'title': f'도쿄 동선 {idx + 1}',
                        'paths': [{'route_id': rid, 'label': '도보'}],
                    })
                    self.assertTrue(res['ok'])
                    self.assertIn(f'({idx + 1}/4장)', res['delivery'])
                self.assertEqual(observed_map_payloads[0]['paths'][0]['points'][0], [35.6896, 139.7005])
                self.assertNotIn('route_id', observed_map_payloads[0]['paths'][0])
                fifth = chart_tools.handle_map({'title': '초과 지도', 'markers': [{'lat': 35.68, 'lon': 139.70}]})
                self.assertFalse(fifth['ok'])
                self.assertEqual(fifth['error_category'], 'map_limit_per_turn')
                self.assertTrue(chart_tools.map_slots_full())
                charts = chart_tools.take_charts()
                self.assertEqual(len(charts), 4)
                self.assertFalse(chart_tools.has_chart())
            finally:
                chart_tools.end_turn()

            chart_tools.begin_turn()
            try:
                stale = chart_tools.handle_map({'title': 'stale', 'paths': [{'route_id': rid}]})
                self.assertFalse(stale['ok'])
                self.assertEqual(stale['error_category'], 'current_map_route_required')
            finally:
                chart_tools.end_turn()

    def test_worker_and_relay_validate_multi_map_wire_and_send(self):
        worker = _load('map_test_worker', SCRIPTS / 'discord-worker.py')
        relay = _load('map_test_relay', SCRIPTS / 'discord-relay.py')

        raw_ok = json.dumps({
            'sequence': 1, 'type': 'final', 'ok': True, 'text': '도쿄 동선 2장 첨부했다냐.',
            'generated_charts': [TINY_PNG, TINY_PNG],
        }, ensure_ascii=False).encode()
        decoded = worker.decode_event(raw_ok, 1)
        self.assertEqual(len(decoded['generated_charts']), 2)
        relay.validate_answer({k: v for k, v in decoded.items() if k != 'type'})

        for bad in (
            {'sequence': 1, 'type': 'final', 'ok': True, 'text': 'x', 'generated_charts': [TINY_PNG]},
            {'sequence': 1, 'type': 'final', 'ok': True, 'text': 'x', 'generated_charts': [TINY_PNG] * 5},
            {'sequence': 1, 'type': 'final', 'ok': True, 'text': 'x', 'generated_chart': TINY_PNG, 'generated_charts': [TINY_PNG, TINY_PNG]},
        ):
            with self.assertRaises(worker.TurnError):
                worker.decode_event(json.dumps(bad).encode(), 1)
            with self.assertRaises(relay.BrokerError):
                relay.validate_answer({k: v for k, v in bad.items() if k not in ('sequence', 'type')})

        reply = relay.ChartReply('지도 2장이다냐.', [TINY_PNG, TINY_PNG])
        self.assertEqual(len(reply.charts), 2)
        self.assertEqual(reply.chart, TINY_PNG)

        created = []

        class FakeFile:
            def __init__(self, fp, *, filename, description):
                self.fp = fp
                self.filename = filename
                self.description = description
                self.closed = False
                created.append(self)

            def close(self):
                self.closed = True

        fake_discord = NS(File=FakeFile, AllowedMentions=NS(none=lambda: 'none'))
        sent_kwargs = {}

        async def fake_send(text, **kwargs):
            sent_kwargs['text'] = text
            sent_kwargs.update(kwargs)
            return NS(id=99)

        channel = NS(id=1, guild=NS(me='me'), permissions_for=lambda _: NS(attach_files=True), send=fake_send)
        with mock.patch.dict(sys.modules, {'discord': fake_discord}):
            asyncio.run(relay.send_chart(channel, '지도다냐.', [TINY_PNG, TINY_PNG]))
        self.assertEqual([f.filename for f in created], ['map-1.png', 'map-2.png'])
        self.assertTrue(all(f.closed for f in created))
        self.assertEqual(len(sent_kwargs['files']), 2)

    def test_map_arguments_reject_invalid_coords_and_prompt_routing(self):
        self.assertEqual(map_visualization.geocode({'query': 'x', 'url': 'http://127.0.0.1'})['error_category'], 'map_arguments_invalid')
        self.assertEqual(map_visualization.route({'profile': 'train', 'waypoints': [{'lat': 35, 'lon': 139}, {'lat': 36, 'lon': 140}]})['error_category'], 'map_arguments_invalid')
        self.assertEqual(map_visualization.render_map({'title': '빈 지도'})['error_category'], 'map_arguments_invalid')
        self.assertEqual(map_visualization.render_map({'title': '위도 오류', 'markers': [{'lat': 95, 'lon': 139}]})['error_category'], 'map_arguments_invalid')
        self.assertEqual(map_visualization.render_map({'title': '반경 오류', 'shapes': [{'type': 'circle', 'lat': 35.6, 'lon': 139.7, 'radius_km': 0}]})['error_category'], 'map_arguments_invalid')

        query = '나리타에서 신주쿠까지 나리타 익스프레스 동선과 신주쿠역에서 워싱턴 호텔, 야마토 택배 영업소 위치를 지도로 시각화해줘'
        self.assertTrue(prompt_modules.coverage_presentation(query))
        self.assertIn('map_visualization', prompt_modules.select_modules(query))

    def test_batch_geocode_jp_fallback_preview_refresh_hints_and_table_leaks(self):
        map_visualization._geocode_cache.clear()

        def fake_nominatim(query, *, limit, deadline, country_code=None, viewbox=None, bounded=False):
            if query in ('談合坂サービスエリア', 'EXPASA談合坂 下り'):
                return []
            if query in ('談合坂SA', '談合坂SA 下り'):
                return [
                    {'name': '談合坂SA (下り)', 'display_name': '談合坂SA (下り), 中央道',
                     'lat': 35.6281, 'lon': 139.0462, 'category': 'highway', 'type': 'services'},
                    {'name': '談合坂SA (上り)', 'display_name': '談合坂SA (上り), 中央道',
                     'lat': 35.6285, 'lon': 139.0465, 'category': 'highway', 'type': 'services'},
                ]
            if query == '海老名サービスエリア':
                return [
                    {'name': '海老名サービスエリア従業員専用駐車場', 'display_name': '駐車場',
                     'lat': 35.4308, 'lon': 139.4027, 'category': 'amenity', 'type': 'parking'},
                ]
            if query == '海老名SA':
                return [
                    {'name': '海老名SA (下り)', 'display_name': '海老名SA (下り), 東名高速',
                     'lat': 35.4316, 'lon': 139.4015, 'category': 'highway', 'type': 'services'},
                ]
            return []

        with (mock.patch.object(map_visualization, '_nominatim_search', side_effect=fake_nominatim),
              mock.patch.object(map_visualization, '_photon_search', return_value=[])):
            batch = map_visualization.geocode({
                'queries': ['談合坂サービスエリア', 'EXPASA談合坂 下り', '海老名サービスエリア'],
                'country_code': 'jp',
            })
        self.assertTrue(batch['ok'] and batch['batch'])
        self.assertEqual((batch['count'], batch['succeeded']), (3, 3))
        dango, expasa, ebina = batch['items']
        self.assertEqual(dango['normalized_query'], '談合坂SA')
        self.assertEqual([r['direction'] for r in dango['results']], ['downbound', 'upbound'])
        self.assertEqual(expasa['normalized_query'], '談合坂SA 下り')
        self.assertEqual(ebina['normalized_query'], '海老名SA')
        self.assertEqual(ebina['results'][0]['category'], 'highway')

        osrm_walk = {
            'routes': [{
                'distance': 2070.0, 'duration': 1680.0,
                'geometry': {'coordinates': [[140.3860, 35.7790], [140.3950, 35.7760], [140.3870, 35.7740]]},
            }],
        }
        with mock.patch.object(map_visualization, '_fetch_json', return_value=osrm_walk):
            walk_rt = map_visualization.route({
                'profile': 'walking',
                'waypoints': [{'lat': 35.7790, 'lon': 140.3860}, {'lat': 35.7740, 'lon': 140.3870}],
            })
        self.assertTrue(walk_rt['ok'] and walk_rt['detour_ratio'] > 2.2)
        self.assertIn('walking_detour_high', walk_rt['warning'])

        bad_badge = map_visualization.render_map({
            'title': '테스트', 'markers': [{'lat': 35.6, 'lon': 139.7, 'badge': '후타바SA'}],
        })
        self.assertEqual(bad_badge['error_category'], 'map_arguments_invalid')
        self.assertEqual(bad_badge['field'], 'markers[0].badge')
        self.assertIn('4', bad_badge['hint'])

        parsed = map_visualization._parse_map_args({
            'title': '도쿄\n경로', 'subtitle': '줄바꿈\r\n정리', 'zoom': 9.0,
            'markers': [{'lat': 35.6281, 'lon': 139.0462, 'kind': 'rest', 'color': 'yellow', 'label': '단고자카\nSA'}],
        })
        self.assertEqual((parsed['title'], parsed['subtitle'], parsed['zoom']), ('도쿄 경로', '줄바꿈 정리', 9))
        self.assertEqual((parsed['markers'][0]['badge'], parsed['markers'][0]['color']), ('휴', '#EAB308'))

        primary = [[35.6896, 139.7005], [35.6281, 139.0462], [35.5546, 138.3063]]
        alt_pts = [[35.6896, 139.7005], [35.1521, 138.8108], [35.5546, 138.3063]]
        bare_driving = {
            'ok': True, 'profile': 'driving', 'distance_km': 179.0, 'duration_min': 161.0,
            'points': primary, 'major_roads': [{'ref': 'E20'}],
        }
        checked_driving = {
            'ok': True, 'profile': 'driving', 'distance_km': 179.0, 'duration_min': 161.0,
            'points': primary, 'major_roads': [{'ref': 'E20'}],
            'stop_checks': [
                {'lat': 35.6281, 'lon': 139.0462, 'label': '談合坂SA', 'near_route': True},
                {'lat': 35.6792, 'lon': 138.5111, 'label': '双葉SA', 'near_route': False},
            ],
            'alternatives': [{
                'distance_km': 222.6, 'duration_min': 172.0, 'points': alt_pts,
                'stop_checks': [{'lat': 35.1521, 'lon': 138.8108, 'label': '駿河湾沼津SA', 'near_route': True}],
            }],
        }
        with mock.patch.object(chart_tools, 'request', side_effect=[bare_driving, checked_driving, {'ok': True, 'image': dict(TINY_PNG)}]) as rpc:
            chart_tools.begin_turn()
            try:
                wps = [{'lat': 35.6896, 'lon': 139.7005, 'label': '신주쿠'}, {'lat': 35.5546, 'lon': 138.3063, 'label': '케이운칸'}]
                chart_tools.handle_route({'profile': 'driving', 'waypoints': wps})
                chart_tools.handle_route({'profile': 'driving', 'waypoints': wps, 'check_stops': [{'lat': 35.6281, 'lon': 139.0462, 'label': '談合坂SA'}]})
                self.assertTrue(chart_tools.render_route_preview())
                map_payload = rpc.call_args.args[1]
                self.assertEqual(len(map_payload['paths']), 2)
                self.assertEqual(map_payload['paths'][1]['style'], 'dashed')
                self.assertEqual([m['label'] for m in map_payload['markers']], ['신주쿠', '케이운칸', '談合坂SA', '駿河湾沼津SA'])
                self.assertTrue(all(m['kind'] == 'rest' for m in map_payload['markers'][2:]))
                answer = chart_tools.route_preview_answer()
                self.assertIn('179km', answer)
                self.assertIn('談合坂SA', answer)
                self.assertNotIn('다냐', answer)
            finally:
                chart_tools.end_turn()

        single_pipe = '요약\n\n| SA | 진행률 |\n| --- | --- |\n| 단고자카SA | 37% |\n\n끝'
        with mock.patch.object(chart_tools, '_visualize', return_value={'ok': True}) as visual:
            self.assertEqual(chart_tools.render_text_table(single_pipe, '비교', inline=True, allow_aligned=False), '요약\n\n끝')
            visual.assert_called_once()
        with mock.patch.object(chart_tools, '_visualize') as visual:
            bulleted = chart_tools.render_text_table(single_pipe, '비교', inline=True, allow_aligned=False, attach=False)
            self.assertNotIn('| --- |', bulleted)
            self.assertIn('- **SA** 단고자카SA · **진행률** 37%', bulleted)
            multi = (
                '1) 중앙도\n| SA | 명물 |\n| --- | --- |\n| 단고자카 | 호토 |\n\n'
                '2) 신도메이\n| SA | 명물 |\n| --- | --- |\n| 스루가완누마즈 | 해산물동 |'
            )
            rewritten = chart_tools.render_text_table(multi, '비교', inline=True, allow_aligned=False)
            self.assertNotIn('| --- |', rewritten)
            self.assertIn('- **SA** 단고자카 · **명물** 호토', rewritten)
            self.assertIn('- **SA** 스루가완누마즈 · **명물** 해산물동', rewritten)
            visual.assert_not_called()
        with_code = '설명\n\n```python\ns = "| a | b |\\n| --- | --- |\\n| 1 | 2 |"\n```\n\n| 항목 | 값 |\n| --- | --- |\n| A | 10 |'
        with mock.patch.object(chart_tools, '_visualize', return_value={'ok': False}):
            mixed = chart_tools.render_text_table(with_code, '정리', inline=True, allow_aligned=False)
            self.assertIn('```python\ns = "| a | b |\\n| --- | --- |\\n| 1 | 2 |"\n```', mixed)
            self.assertIn('- **항목** A · **값** 10', mixed)
            self.assertNotIn('| 항목 | 값 |', mixed)


if __name__ == '__main__':
    unittest.main()
