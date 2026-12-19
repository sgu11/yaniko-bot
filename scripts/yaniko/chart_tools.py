"""Model chart tools with turn-local datasets and in-memory attachments.

Only the fixed host broker performs public reads and bounded PNG rendering.
No path, program, provider credential or caller URL is executed here.
"""
import copy
import http.client
import json
import math
import re
import threading

from generated_image import validate_image
from statistical_sources import catalog

MAX_DATA_CALLS = 8
MAX_MAP_CALLS = 16
MAX_MAPS = 4
TABLE_REQUEST = re.compile(r'(?<![가-힣])(?:비교\s*)?표\s*(?:로|형태|형식|정리|작성|만들)|\b(?:as|in)\s+a\s+table\b', re.I)
RAW_FORMAT = re.compile(r'(?<![A-Za-z])(?:csv|tsv|json|markdown)(?![A-Za-z])|마크다운|코드\s*블[록럭]'
                        r'|텍스트\s*(?:로|만)|이미지\s*(?:는\s*)?(?:없이|말고)', re.I)
TABLE_FENCE = re.compile(r'^```(?:text|plaintext|markdown|md)?[ \t]*\n(.*?)^```[ \t]*(?:\n|$)', re.M | re.S | re.I)
INLINE_VISUAL_FENCE = re.compile(r'^```mermaid(?:-png)?[ \t]*\r?\n', re.M)
INLINE_TABLE_FENCE = re.compile(r'^```pillow-table[ \t]*\r?\n(.*?)^```[ \t]*(?:\r?\n|$)',
                                re.M | re.S)
ALIGNED_TABLE = re.compile(r'(?m)^((?: {2,}[^ \t\n][^\n]*(?:\n|$)){3,})')
PIPE_TABLE = re.compile(r'(?m)^((?:[ \t]*\|[^\n]+\|[ \t\r]*(?:\n|$)){3,})')
STRUCTURED_COMPARISON = re.compile(
    r'비교|장단점|차이|\b(?:compare|versus|vs\.?|pros and cons)\b'
    r'|각\s*(?:서비스|모델|플랜|요금제|제품|도구|항목|업체)(?:의|별)?'
    r'|(?:서비스|모델|플랜|요금제|제품|옵션)별\s*(?:정리|요약|차이|비교|가격|특징)', re.I)
INLINE_VISUAL_CLOSE = re.compile(r'^```[ \t]*\r?$', re.M)
INLINE_VISUAL_OPTOUT = re.compile(r'mermaid|원문만|코드만|(?:그림|도식|차트|표)\s*(?:는\s*)?(?:없이|말고)'
                                 r'|\b(?:text|code)\s+only\b', re.I)
DIVIDER = re.compile(r'[-=+:| \t]{3,}\Z')

STATS_SCHEMA = {
    'name': 'get_statistics',
    'description': '등록 통계를 검색 없이 조회한다. 최근 N년 같은 상대기간은 last_n을 쓴다. 최근 3년 월별 한국 CPI 차트 자료: {"dataset":"kr_cpi","last_n":36}. 최신값만 필요하면 last_n:1이다. last_n과 start_period/end_period는 함께 쓰지 않는다. 명시기간은 시작·끝을 모두 지정하며 월간 YYYY-MM, 연간 YYYY만 받는다(YYYY-MM-DD 일자 불가). 차트는 2개 이상 관측을 조회한 뒤 dataset_id를 render_chart로 넘긴다. 답변에는 실제 기준기간·단위·출처를 따른다.',
    'parameters': {'type': 'object', 'properties': {
        'dataset': {'type': 'string', 'enum': [entry['dataset'] for entry in catalog() if entry.get('ready') is True]},
        'country': {'type': 'string', 'pattern': '^[A-Z]{3}$', 'default': 'KOR',
                    'description': '국가 ISO3 코드. 기본 KOR. 자료별 허용 국가는 statistics_catalog를 따른다.'},
        'start_period': {'type': 'string', 'description': '명시기간 시작: 월간 YYYY-MM, 연간 YYYY. 일자 불가. end_period와 함께 지정하고 last_n은 생략한다.'},
        'end_period': {'type': 'string', 'description': '명시기간 끝: 월간 YYYY-MM, 연간 YYYY. 일자 불가. start_period와 함께 지정하고 last_n은 생략한다.'},
        'last_n': {'type': 'integer', 'minimum': 1, 'maximum': 120,
                   'description': '최근 관측 개수: 월별 3년=36, 연별 3년=3, 최신값=1. start_period/end_period와 동시에 지정하지 않는다.'}},
        'required': ['dataset'], 'additionalProperties': False},
}

HISTORY_SCHEMA = {
    'name': 'get_market_history',
    'description': '네이버 시장지표의 실제 과거 시계열을 조회한다. USDKRW/원달러 등 환율·금·원유·운임·국채수익률 별칭을 지원한다. 기간은 ISO 날짜로 지정하며 최대 5년이다. 반환된 dataset_id를 render_chart에 넘기면 원자료 전체로 차트를 그린다. 주식은 이 도구의 대상이 아니며 임의 URL은 받지 않는다.',
    'parameters': {'type': 'object', 'properties': {
        'symbol': {'type': 'string', 'description': '대상 코드 또는 별칭. 예: USDKRW, 원달러, 엔, 금, WTI, 미국채10'},
        'start_date': {'type': 'string', 'description': '요청 시작일 YYYY-MM-DD'},
        'end_date': {'type': 'string', 'description': '요청 종료일 YYYY-MM-DD. 오늘을 넘기지 않는다.'}},
        'required': ['symbol', 'start_date', 'end_date'], 'additionalProperties': False},
}
CHART_SCHEMA = {
    'name': 'render_chart',
    'description': '수치 데이터를 실제 PNG 차트로 그려 완료 답변에 자동 첨부한다. 시세·통계는 get_market_history/get_statistics의 dataset_id를 그대로 사용한다. 다른 표·검색자료·사용자 데이터도 출처를 확인한 뒤 points와 source_label로 그릴 수 있다. 데이터 차트에는 generate_image를 사용하지 않는다. 수치·날짜를 추정하거나 가짜 파일 링크를 만들지 않는다. 요청당 차트 1장, line 또는 bar 지원.',
    'parameters': {'type': 'object', 'properties': {
        'dataset_id': {'type': 'string', 'description': '현재 요청에서 get_market_history 또는 get_statistics가 반환한 ID. points와 동시에 지정하지 않는다.'},
        'title': {'type': 'string', 'description': '차트 제목. 최대 120자'},
        'chart_type': {'type': 'string', 'enum': ['line', 'bar']},
        'x_label': {'type': 'string', 'description': '가로축 이름'},
        'y_label': {'type': 'string', 'description': '세로축 이름과 단위. dataset_id 사용 시 원자료 단위를 적용한다.'},
        'source_label': {'type': 'string', 'description': '직접 입력한 points의 확인한 출처 또는 사용자 제공 자료 표시. URL은 표시만 하며 접속하지 않는다.'},
        'points': {'type': 'array', 'minItems': 2, 'maxItems': 2000,
                   'items': {'type': 'object', 'properties': {'x': {'type': 'string'}, 'y': {'type': 'number'}},
                             'required': ['x', 'y'], 'additionalProperties': False}}},
        'required': ['title'], 'additionalProperties': False},
}
PELE_SCHEMA = {
    'name': 'render_pele',
    'description': 'Pele이 지원하는 Mermaid 차트·다이어그램을 PNG로 그려 Discord 답변에 자동 첨부한다. xychart, pie, flowchart, sequenceDiagram, timeline 등. 행·열 표는 render_table을 사용한다.',
    'parameters': {'type': 'object', 'properties': {
        'source': {'type': 'string', 'maxLength': 12000,
                   'description': '백틱으로 감싸지 않은 Mermaid 원문. 외부 링크나 사진 없이 읽기 쉬운 크기로 작성한다.'}},
        'required': ['source'], 'additionalProperties': False},
}
TABLE_SCHEMA = {
    'name': 'render_table',
    'description': '비교·로스터 등 행과 열이 있는 표를 한글 줄바꿈과 숫자 정렬이 적용된 PNG로 그려 자동 첨부한다. 각 행은 열 수와 같아야 한다. 확인하지 못한 내용은 미확인으로 표시한다.',
    'parameters': {'type': 'object', 'properties': {
        'title': {'type': 'string', 'maxLength': 120},
        'headers': {'type': 'array', 'minItems': 1, 'maxItems': 6,
                    'items': {'type': 'string', 'maxLength': 40}},
        'rows': {'type': 'array', 'minItems': 1, 'maxItems': 20,
                 'items': {'type': 'array', 'minItems': 1, 'maxItems': 6,
                           'items': {'type': 'string', 'maxLength': 180}}},
        'note': {'type': 'string', 'maxLength': 220,
                 'description': '출처명, 기준 시각, 단위, 확인 범위 등 해석에 필요한 주석.'}},
        'required': ['title', 'headers', 'rows'], 'additionalProperties': False},
}
GEOCODE_SCHEMA = {
    'name': 'geocode_place',
    'description': 'OpenStreetMap(Nominatim·Photon)으로 장소·역·호텔·SA/PA·영업소·맛집·쇼핑몰의 실제 위도·경도를 조회한다. 좌표를 기억으로 추정하지 말고 이 도구로 확인한다. 여러 장소는 queries 배열(최대 8건)로 한 번에 일괄 조회한다. 일본·해외 장소는 현지어(일본어·영어)나 공식 주소로 검색하면 정확하며, 일본 서비스에어리어/PA 정식명(サービスエリア/パーキングエリア)은 자동으로 SA/PA로 보정하고 상·하행(上り/下り) 방향 힌트를 제공한다. 특정 거점 주변 시설을 찾을 때는 near_lat, near_lon, radius_km을 함께 지정한다.',
    'parameters': {'type': 'object', 'properties': {
        'query': {'type': 'string', 'maxLength': 200,
                  'description': '단건 장소명 또는 주소(queries와 동시 지정 불가). 해외 장소는 현지어(일본어·영어) 우선.'},
        'queries': {'type': 'array', 'minItems': 1, 'maxItems': 8,
                    'items': {'type': 'string', 'maxLength': 200},
                    'description': '여러 장소를 한 번에 조회할 배열(최대 8건, query와 동시 지정 불가).'},
        'near_lat': {'type': 'number', 'minimum': -85, 'maximum': 85,
                     'description': '주변 검색 기준 위도(near_lon과 함께 지정).'},
        'near_lon': {'type': 'number', 'minimum': -180, 'maximum': 180,
                     'description': '주변 검색 기준 경도(near_lat과 함께 지정).'},
        'radius_km': {'type': 'number', 'minimum': 0.2, 'maximum': 100,
                      'description': 'near 기준 검색 반경(km). 기본 5km.'},
        'country_code': {'type': 'string', 'pattern': '^[A-Za-z]{2}$',
                         'description': 'ISO 2자리 국가 코드(예: jp, kr).'},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 8,
                  'description': '장소당 최대 후보 수(단건 기본 5, 배치 기본 3).'}},
        'additionalProperties': False},
}
ROUTE_SCHEMA = {
    'name': 'get_route',
    'description': 'OpenStreetMap 도로망(OSRM)으로 도보·차량·자전거 이동 경로, 거리·소요시간과 도로 정보를 조회한다. 2지점 차량 조회의 alternatives=true는 라우터가 찾은 대안의 개별 route_id도 반환한다. 특정 도로나 진출 IC를 지나는 대안은 waypoints에 경유점을 넣어 조회한다. check_stops는 후보와 경로선의 직선 거리(off_route_km), 근접 여부(near_route)와 거리 진행률(progress_pct)을 계산한다. 실제 진입 가능 방향과 우회 주행 거리는 별도 확인이 필요하다. route_id를 render_map paths에 넘기면 도로 경로가 그려진다.',
    'parameters': {'type': 'object', 'properties': {
        'profile': {'type': 'string', 'enum': ['walking', 'driving', 'cycling'],
                    'description': '이동 수단. 도보는 walking, 자동차는 driving, 자전거는 cycling.'},
        'waypoints': {'type': 'array', 'minItems': 2, 'maxItems': 12,
                      'items': {'type': 'object', 'properties': {
                          'lat': {'type': 'number', 'minimum': -85, 'maximum': 85},
                          'lon': {'type': 'number', 'minimum': -180, 'maximum': 180},
                          'label': {'type': 'string', 'maxLength': 60}},
                          'required': ['lat', 'lon'], 'additionalProperties': False}},
        'alternatives': {'type': 'boolean',
                         'description': '2지점 경로에서 OSRM 대안 경로(최대 2개 추가)도 함께 조회할지 여부.'},
        'check_stops': {'type': 'array', 'maxItems': 12,
                        'description': '경로선과의 직선 거리(off_route_km)와 거리 진행률(progress_pct)을 점검할 SA/PA 등 후보 좌표 목록.',
                        'items': {'type': 'object', 'properties': {
                            'lat': {'type': 'number', 'minimum': -85, 'maximum': 85},
                            'lon': {'type': 'number', 'minimum': -180, 'maximum': 180},
                            'label': {'type': 'string', 'maxLength': 60}},
                            'required': ['lat', 'lon'], 'additionalProperties': False}}},
        'required': ['waypoints'], 'additionalProperties': False},
}
MAP_SCHEMA = {
    'name': 'render_map',
    'description': 'OpenStreetMap 배경 위에 위치 핀, 이동 동선(도보·차량·철도), 반경 원·다각형·영역을 그린 PNG 지도를 만들어 완료 답변에 자동 첨부한다. 광역 동선(예: 공항→도심)과 근거리 도보·주변 시설은 축척이 다르므로 한 턴에 최대 4장까지 별도 호출해 나누어 그릴 수 있다. 지도 시각화에 generate_image를 쓰지 않는다.',
    'parameters': {'type': 'object', 'properties': {
        'title': {'type': 'string', 'maxLength': 120, 'description': '지도 상단 제목.'},
        'subtitle': {'type': 'string', 'maxLength': 160, 'description': '소요시간·구간 요약 등 부제목.'},
        'note': {'type': 'string', 'maxLength': 220, 'description': '하단 주석(출처·경로 기준·소요시간).'},
        'basemap': {'type': 'string', 'enum': ['clean', 'standard'], 'description': '기본 clean(오버레이 강조), standard(원본 OSM 색감).'},
        'zoom': {'type': 'integer', 'minimum': 3, 'maximum': 18, 'description': '생략 시 모든 요소에 맞춰 자동 축척.'},
        'markers': {'type': 'array', 'maxItems': 30, 'items': {
            'type': 'object', 'properties': {
                'lat': {'type': 'number', 'minimum': -85, 'maximum': 85},
                'lon': {'type': 'number', 'minimum': -180, 'maximum': 180},
                'label': {'type': 'string', 'maxLength': 60},
                'badge': {'type': 'string', 'maxLength': 4, 'description': '핀 안 짧은 표시(최대 4자, 예: 1, 2, 역, 숙, 휴, 명, 택).'},
                'color': {'type': 'string', 'maxLength': 16, 'description': '색상명(blue, red, green, orange, purple, teal, amber, navy, pink, slate, yellow, gray, black, cyan, brown) 또는 #RRGGBB.'},
                'kind': {'type': 'string', 'enum': ['pin', 'dot', 'station', 'hotel', 'food', 'shop', 'parcel', 'airport', 'rest', 'sight']}},
            'required': ['lat', 'lon'], 'additionalProperties': False}},
        'paths': {'type': 'array', 'maxItems': 12, 'items': {
            'type': 'object', 'properties': {
                'route_id': {'type': 'string', 'description': 'get_route가 반환한 route_id(points와 동시 지정 불가).'},
                'points': {'type': 'array', 'minItems': 2, 'maxItems': 600,
                           'items': {'type': 'array', 'minItems': 2, 'maxItems': 2, 'items': {'type': 'number'}}},
                'style': {'type': 'string', 'enum': ['solid', 'dashed', 'rail']},
                'color': {'type': 'string', 'maxLength': 16},
                'width': {'type': 'integer', 'minimum': 2, 'maximum': 14},
                'arrow': {'type': 'boolean'},
                'label': {'type': 'string', 'maxLength': 50, 'description': '범례 표시 이름.'}},
            'additionalProperties': False}},
        'shapes': {'type': 'array', 'maxItems': 12, 'items': {
            'type': 'object', 'properties': {
                'type': {'type': 'string', 'enum': ['circle', 'polygon', 'bbox']},
                'lat': {'type': 'number', 'minimum': -85, 'maximum': 85},
                'lon': {'type': 'number', 'minimum': -180, 'maximum': 180},
                'radius_km': {'type': 'number', 'minimum': 0.03, 'maximum': 2000},
                'points': {'type': 'array', 'minItems': 3, 'maxItems': 100,
                           'items': {'type': 'array', 'minItems': 2, 'maxItems': 2, 'items': {'type': 'number'}}},
                'south': {'type': 'number', 'minimum': -85, 'maximum': 85},
                'west': {'type': 'number', 'minimum': -180, 'maximum': 180},
                'north': {'type': 'number', 'minimum': -85, 'maximum': 85},
                'east': {'type': 'number', 'minimum': -180, 'maximum': 180},
                'color': {'type': 'string', 'maxLength': 16},
                'fill_opacity': {'type': 'number', 'minimum': 0, 'maximum': 0.65},
                'label': {'type': 'string', 'maxLength': 50}},
            'required': ['type'], 'additionalProperties': False}}},
        'required': ['title'], 'additionalProperties': False},
}
_lock = threading.Lock()
_active = False
_epoch = 0
_datasets = {}
_routes = {}
_route_preview = None
_chart = None
_charts = []
_calls = 0
_map_calls = 0
_visual_calls = 0
_map_invalid_refunds = 0
_error = None


def begin_turn():
    global _active, _epoch, _datasets, _routes, _route_preview, _chart, _charts
    global _calls, _map_calls, _visual_calls, _map_invalid_refunds, _error
    with _lock:
        _epoch += 1
        _active, _datasets, _routes, _chart, _charts = True, {}, {}, None, []
        _route_preview = None
        _calls, _map_calls, _visual_calls, _map_invalid_refunds, _error = 0, 0, 0, 0, None


def end_turn():
    global _active, _datasets, _routes, _route_preview, _chart, _charts, _error
    with _lock:
        _active, _datasets, _routes, _chart, _charts, _error = False, {}, {}, None, [], None
        _route_preview = None


def take_chart():
    global _chart, _charts
    with _lock:
        result = _charts[0] if _charts else _chart
        _chart, _charts = None, []
        return result


def take_charts():
    global _chart, _charts
    with _lock:
        result = list(_charts) if _charts else ([_chart] if _chart is not None else [])
        _chart, _charts = None, []
        return result


def has_chart():
    with _lock:
        return bool(_charts) or _chart is not None


def map_slots_full():
    with _lock:
        return len(_charts) >= MAX_MAPS


def error_text():
    with _lock:
        return _error


def request(route, args, *, timeout=40):
    conn = http.client.HTTPConnection('127.0.0.1', 18080, timeout=timeout)
    try:
        body = json.dumps(args, ensure_ascii=False, allow_nan=False).encode()
        if len(body) > 512 * 1024:
            raise ValueError()
        conn.request('POST', '/v1/chart/' + route, body, {'Content-Type': 'application/json'})
        response = conn.getresponse()
        raw = response.read(3 * 1024 * 1024 + 1)
        if len(raw) > 3 * 1024 * 1024:
            raise ValueError()
        result = json.loads(raw)
        if not isinstance(result, dict) or type(result.get('ok')) is not bool:
            raise ValueError()
        return result
    except (OSError, ValueError, TypeError, http.client.HTTPException):
        return {'ok': False, 'error_category': 'chart_broker_unavailable'}
    finally:
        conn.close()


def _fetch_dataset(route, args, *, minimum):
    global _calls
    with _lock:
        if not _active:
            return {'ok': False, 'error_category': 'discord_turn_required'}
        if _calls >= MAX_DATA_CALLS:
            return {'ok': False, 'error_category': 'chart_history_turn_limit'}
        _calls += 1
        epoch = _epoch
    result = request(route, args)
    if not result.get('ok'):
        return result
    try:
        points = result['points']
        if not isinstance(points, list) or not minimum <= len(points) <= 2000:
            raise ValueError()
        values = []
        for row in points:
            if (not isinstance(row, dict) or not isinstance(row.get('date'), str)
                    or type(row.get('value')) not in (int, float) or not math.isfinite(row['value'])):
                raise ValueError()
            values.append(row['value'])
        summary = {key: value for key, value in result.items() if key != 'points'} | {
            'first_value': values[0], 'last_value': values[-1],
            'minimum': min(values), 'maximum': max(values),
            'chart_available': len(points) >= 2,
            'next_step': ('차트가 필요하면 render_chart에 dataset_id를 넘겨 전체 관측값으로 그린다.'
                          if len(points) >= 2 else '최신값과 기준기간으로 답한다. 차트는 2개 이상의 관측값을 조회해야 한다.')}
        if route == 'statistics':
            first_period = result.get('first_period', result.get('latest_period') if len(points) == 1 else None)
            last_period = result.get('last_period', result.get('latest_period'))
            if not isinstance(first_period, str) or not isinstance(last_period, str):
                raise ValueError()
            change = values[-1] - values[0]
            if not math.isfinite(change):
                raise ValueError()
            relative = change / values[0] * 100 if values[0] != 0 else None
            summary.update(first={'period': first_period, 'value': values[0]},
                           latest={'period': last_period, 'value': values[-1]},
                           change={'absolute': change,
                                   'relative_percent': relative if relative is None or math.isfinite(relative) else None},
                           period_note='연간·월간 자료는 해당 통계기간의 관측값이며 points 날짜는 기간 시작을 나타낸다. 발표일이 아니다.')
        with _lock:
            if not _active or epoch != _epoch:
                return {'ok': False, 'error_category': 'chart_turn_ended'}
            identifier = 'dataset-' + str(len(_datasets) + 1)
            _datasets[identifier] = copy.deepcopy(result)
            summary['dataset_id'] = identifier
        return summary
    except (ValueError, KeyError, TypeError):
        return {'ok': False, 'error_category': 'statistics_result_invalid' if route == 'statistics' else 'chart_history_invalid'}


def handle_history(args, **_kwargs):
    return _fetch_dataset('history', args, minimum=2)


def handle_statistics(args, **_kwargs):
    return _fetch_dataset('statistics', args, minimum=1)


def handle_chart(args, **_kwargs):
    global _chart, _error
    if (not isinstance(args, dict)
            or set(args) - {'dataset_id', 'title', 'chart_type', 'x_label', 'y_label', 'source_label', 'points'}
            or 'dataset_id' in args and not isinstance(args['dataset_id'], str)):
        return {'ok': False, 'error_category': 'chart_arguments_invalid'}
    with _lock:
        if not _active:
            return {'ok': False, 'error_category': 'discord_turn_required'}
        if _chart is not None:
            return {'ok': False, 'error_category': 'one_chart_per_turn'}
        epoch = _epoch
        dataset = _datasets.get(args.get('dataset_id'))
    payload = dict(args)
    identifier = payload.pop('dataset_id', None)
    if identifier is not None:
        if dataset is None or 'points' in payload:
            return {'ok': False, 'error_category': 'current_chart_dataset_required'}
        if len(dataset['points']) < 2:
            return {'ok': False, 'error_category': 'not_enough_chart_points'}
        payload['points'] = [{'x': row['date'], 'y': row['value']} for row in dataset['points']]
        payload['y_label'] = dataset['unit']
        payload['x_label'] = payload.get('x_label', '날짜')
        payload['source_label'] = dataset.get('source_label', '네이버 시장지표') + ' · ' + dataset['source_url']
    payload.setdefault('chart_type', 'line')
    payload.setdefault('x_label', '')
    payload.setdefault('y_label', '')
    result = request('render', payload)
    if not result.get('ok'):
        with _lock:
            if _active and epoch == _epoch and _chart is None:
                _error = '차트 자료 조회 또는 그리기에 실패했다냐. 차트를 첨부하지 못했다냐.'
        return result
    return _save_chart(result, epoch)


def _visualize(route, args, **request_options):
    global _visual_calls
    if not isinstance(args, dict):
        return {'ok': False, 'error_category': 'visualization_arguments_invalid'}
    with _lock:
        if not _active:
            return {'ok': False, 'error_category': 'discord_turn_required'}
        if _chart is not None:
            return {'ok': False, 'error_category': 'one_chart_per_turn'}
        if _visual_calls >= 3:
            return {'ok': False, 'error_category': 'visualization_turn_limit'}
        _visual_calls += 1
        epoch = _epoch
    result = request(route, args, **request_options)
    return _save_chart(result, epoch) if result.get('ok') else result


def handle_pele(args, **_kwargs):
    return _visualize('pele', args)


def handle_table(args, **_kwargs):
    return _visualize('table', args)


def handle_geocode(args, **_kwargs):
    global _map_calls
    if not isinstance(args, dict):
        return {'ok': False, 'error_category': 'map_arguments_invalid'}
    with _lock:
        if not _active:
            return {'ok': False, 'error_category': 'discord_turn_required'}
        if _map_calls >= MAX_MAP_CALLS:
            return {'ok': False, 'error_category': 'map_lookup_turn_limit'}
        _map_calls += 1
    timeout = 35 if 'queries' in args else 20
    return request('geocode', args, timeout=timeout)


def handle_route(args, **_kwargs):
    global _map_calls, _route_preview
    if not isinstance(args, dict):
        return {'ok': False, 'error_category': 'map_arguments_invalid'}
    with _lock:
        if not _active:
            return {'ok': False, 'error_category': 'discord_turn_required'}
        if _map_calls >= MAX_MAP_CALLS:
            return {'ok': False, 'error_category': 'map_lookup_turn_limit'}
        _map_calls += 1
        epoch = _epoch
    result = request('route', args, timeout=25)
    if not result.get('ok'):
        return result
    points = result.get('points')
    if not isinstance(points, list) or len(points) < 2:
        return {'ok': False, 'error_category': 'map_route_invalid'}
    raw_alts = result.get('alternatives')
    validated_alts = []
    if isinstance(raw_alts, list):
        for alt in raw_alts[:2]:
            if not isinstance(alt, dict):
                continue
            alt_pts = alt.get('points')
            if isinstance(alt_pts, list) and len(alt_pts) >= 2:
                validated_alts.append(alt)
    with _lock:
        if not _active or epoch != _epoch:
            return {'ok': False, 'error_category': 'chart_turn_ended'}
        route_id = 'route-' + str(len(_routes) + 1)
        _routes[route_id] = copy.deepcopy(points)
        projected_alts = []
        for alt in validated_alts:
            alt_id = 'route-' + str(len(_routes) + 1)
            _routes[alt_id] = copy.deepcopy(alt['points'])
            projected_alts.append(
                {key: value for key, value in alt.items() if key != 'points'} | {'route_id': alt_id}
            )
        waypoints = args.get('waypoints')
        if (result.get('profile') == 'driving'
                and isinstance(waypoints, list) and len(waypoints) == 2):
            stops = result.get('stop_checks') or []
            seen_labels = set()
            stops_near_route = []
            for stop_source in (stops, *(alt.get('stop_checks') or () for alt in projected_alts[:1])):
                for item in stop_source:
                    label = item.get('label')
                    if item.get('near_route') and label and label not in seen_labels:
                        seen_labels.add(label)
                        stops_near_route.append({
                            'lat': item['lat'], 'lon': item['lon'], 'label': label, 'kind': 'rest',
                        })
                        if len(stops_near_route) >= 6:
                            break
                if len(stops_near_route) >= 6:
                    break
            has_checked = bool(stops) or any(alt.get('stop_checks') for alt in projected_alts[:1])
            prev_checked = _route_preview[5] if _route_preview is not None else False
            prev_stop_count = len(_route_preview[4]) if _route_preview is not None else -1
            if (_route_preview is None
                    or (has_checked and not prev_checked)
                    or len(stops_near_route) > prev_stop_count):
                endpoints = [
                    {'lat': point[0], 'lon': point[1], 'label': waypoint.get('label') or label, 'color': 'red'}
                    for point, waypoint, label in zip((points[0], points[-1]), waypoints, ('출발', '도착'))
                ]
                preview_paths = [{'route_id': route_id, 'label': '조회 경로'}]
                if projected_alts:
                    preview_paths.append({
                        'route_id': projected_alts[0]['route_id'],
                        'style': 'dashed', 'color': 'teal', 'label': '대안 경로',
                    })
                preview_map = {
                    'title': '차량 경로 참고 지도',
                    'note': '조회된 도로 경로와 경로 주변 후보. 시설 진입 방향은 별도 확인.',
                    'paths': preview_paths,
                    'markers': endpoints + stops_near_route,
                }
                roads = [road.get('ref') or road.get('name') for road in result.get('major_roads', [])]
                _route_preview = (preview_map, result.get('distance_km'), result.get('duration_min'),
                                  [road for road in roads if road][:4],
                                  [stop['label'] for stop in stops_near_route], has_checked)
    projected = {key: value for key, value in result.items() if key not in ('points', 'alternatives')} | {
        'route_id': route_id,
        'waypoint_count': len(waypoints) if isinstance(waypoints, list) else 0,
        'next_step': 'render_map의 paths 항목에 이 route_id를 넣으면 실제 이동 경로가 그려진다.',
    }
    if projected_alts:
        projected['alternatives'] = projected_alts
    return projected


def render_route_preview():
    with _lock:
        args = _route_preview[0] if _active and not _charts and _route_preview else None
    return bool(args and handle_map(args, timeout=12).get('ok'))


def route_preview_answer():
    with _lock:
        saved = _route_preview if _active else None
    if not saved:
        return None
    _args, distance, minutes, roads, stops, _checked = saved
    if type(distance) not in (int, float) or type(minutes) not in (int, float):
        return None
    text = f'차량 경로 한 가지를 확인했습니다. 길찾기 기준 약 {distance:.0f}km, {minutes / 60:.1f}시간입니다.'
    if roads:
        text += ' 주요 도로는 ' + ' → '.join(roads) + '입니다.'
    if stops:
        text += ' 경로선 가까이에 ' + ', '.join(stops) + ' 후보가 있습니다.'
    return text + ' 휴게소의 방향별 진입과 음식, 다른 경로와의 비교까지는 확인하지 못했습니다.'


def handle_map(args, *, timeout=40, **_kwargs):
    global _visual_calls, _map_invalid_refunds
    if not isinstance(args, dict):
        return {'ok': False, 'error_category': 'map_arguments_invalid',
                'field': 'arguments', 'hint': '지도 인자를 JSON 객체로 지정한다.'}
    with _lock:
        if not _active:
            return {'ok': False, 'error_category': 'discord_turn_required'}
        if len(_charts) >= MAX_MAPS:
            return {'ok': False, 'error_category': 'map_limit_per_turn'}
        if _visual_calls >= 8:
            return {'ok': False, 'error_category': 'visualization_turn_limit'}
        epoch = _epoch
        routes = dict(_routes)
    payload = copy.deepcopy(args)
    raw_paths = payload.get('paths')
    if isinstance(raw_paths, list):
        resolved_paths = []
        for item in raw_paths:
            if not isinstance(item, dict):
                return {'ok': False, 'error_category': 'map_arguments_invalid',
                        'field': 'paths', 'hint': '경로 항목을 JSON 객체로 지정한다.'}
            entry = dict(item)
            if 'route_id' in entry:
                rid = entry.pop('route_id')
                if not isinstance(rid, str) or rid not in routes or 'points' in entry:
                    return {'ok': False, 'error_category': 'current_map_route_required',
                            'field': 'paths.route_id',
                            'hint': '현재 턴의 get_route 결과에서 route_id를 선택하고 points는 생략한다.'}
                entry['points'] = routes[rid]
            resolved_paths.append(entry)
        payload['paths'] = resolved_paths
    with _lock:
        if not _active or epoch != _epoch:
            return {'ok': False, 'error_category': 'chart_turn_ended'}
        if len(_charts) >= MAX_MAPS:
            return {'ok': False, 'error_category': 'map_limit_per_turn'}
        if _visual_calls >= 8:
            return {'ok': False, 'error_category': 'visualization_turn_limit'}
        _visual_calls += 1
    result = request('map', payload, timeout=timeout)
    if not result.get('ok'):
        if result.get('error_category') == 'map_arguments_invalid':
            with _lock:
                if _active and epoch == _epoch and _map_invalid_refunds < 2 and _visual_calls > 0:
                    _visual_calls -= 1
                    _map_invalid_refunds += 1
        return result
    return _save_chart(result, epoch, allow_multiple=True)


def inline_visual_allowed(request_text):
    return not (RAW_FORMAT.search(request_text) or INLINE_VISUAL_OPTOUT.search(request_text))


def render_inline_visual(text, *, attach, requested=False):
    """Project a final-response diagram to PNG while preserving its prose."""
    match = INLINE_VISUAL_FENCE.search(text)
    if match is None or not text[:match.start()].strip():
        return text
    prose = text[:match.start()].rstrip()
    closing = INLINE_VISUAL_CLOSE.search(text, match.end())
    if closing is None:
        return text if requested else prose
    source = text[match.end():closing.start()].strip()
    tail = text[closing.end():].strip()
    if attach and not tail and '```' not in source and 0 < len(source) <= 4000:
        result = _visualize('pele', {'source': source}, timeout=10 if requested else 3)
        if requested and result.get('ok') is not True:
            return text
    elif requested:
        return text
    return '\n\n'.join(filter(None, (prose, tail)))


def table_title(request_text):
    match = TABLE_REQUEST.search(request_text)
    if match is None or RAW_FORMAT.search(request_text):
        return ''
    prefix = ' '.join(request_text[:match.start()].split())
    return prefix[:120].strip() or '요청 결과'


ANY_CODE_FENCE = re.compile(r'^```[^\n]*\n.*?^```[ \t]*(?:\r?\n|$)', re.M | re.S)


def _table_source_list(block):
    items = []
    for line in block[1].strip().splitlines():
        if line.strip() and not DIVIDER.fullmatch(line.strip()):
            cells = (cell.strip() for cell in line.strip().strip('|').split('|'))
            items.append('- ' + ' · '.join(filter(None, cells)))
    return '\n'.join(items) + '\n'


def _parse_table_rows(raw_block, *, aligned=False, max_cols=8):
    lines = raw_block.strip().splitlines()
    if len(lines) < 3 or (not aligned and (not DIVIDER.fullmatch(lines[1]) or '-' not in lines[1])):
        return None
    if '|' in lines[0]:
        if any(not line.lstrip().startswith('|') or not line.rstrip().endswith('|')
               or '\\|' in line for line in lines):
            return None
        rows = [[cell.strip() for cell in line.strip()[1:-1].split('|')]
                for line in lines if not DIVIDER.fullmatch(line)]
    else:
        rows = [re.split(r'(?: {2,}|\t+)', line.strip())
                for line in lines if not DIVIDER.fullmatch(line)]
    if len(rows) < 2 or not 2 <= len(rows[0]) <= max_cols or any(len(row) != len(rows[0]) for row in rows):
        return None
    return rows


def _rows_to_bullets(rows):
    return '\n'.join(
        '- ' + ' · '.join(f'**{header}** {cell or "—"}' for header, cell in zip(rows[0], row))
        for row in rows[1:]
    )


def _matches_outside_fences(pattern, text):
    fences = [(m.start(), m.end()) for m in ANY_CODE_FENCE.finditer(text)]
    if not fences:
        return list(pattern.finditer(text))
    return [m for m in pattern.finditer(text)
            if not any(start < m.end() and m.start() < end for start, end in fences)]


def render_text_table(text, title, *, inline=False, allow_aligned=False, attach=True):
    """Render a recognized table or preserve its contents as a readable list."""
    blocks = list(INLINE_TABLE_FENCE.finditer(text))
    tagged = bool(blocks)
    if not blocks and not inline:
        blocks = list(TABLE_FENCE.finditer(text))
    aligned = False
    if not blocks:
        blocks = _matches_outside_fences(PIPE_TABLE, text)
    if not blocks and allow_aligned:
        aligned = True
        blocks = _matches_outside_fences(ALIGNED_TABLE, text)
    if not blocks:
        return text
    if len(blocks) > 1:
        rebuilt = text
        for block in reversed(blocks):
            rows = _parse_table_rows(block[1], aligned=aligned, max_cols=8)
            if rows is not None:
                replacement = _rows_to_bullets(rows) + ('\n' if block[0].endswith('\n') else '')
                rebuilt = rebuilt[:block.start()] + replacement + rebuilt[block.end():]
            elif tagged:
                rebuilt = rebuilt[:block.start()] + _table_source_list(block) + rebuilt[block.end():]
        return rebuilt.strip()
    block = blocks[0]
    unparsed = INLINE_TABLE_FENCE.sub(_table_source_list, text).strip() if tagged else text
    rows = _parse_table_rows(block[1], aligned=aligned, max_cols=8)
    if rows is None:
        return unparsed
    result = {}
    if attach and len(rows[0]) <= 6:
        args = {'title': title, 'headers': rows[0], 'rows': rows[1:]}
        result = _visualize('table', args, timeout=3)
    paragraphs = (text[:block.start()].strip(), text[block.end():].strip())
    if not result.get('ok'):
        items = _rows_to_bullets(rows)
        return '\n\n'.join(filter(None, (paragraphs[0], items, paragraphs[1])))
    return '\n\n'.join(filter(None, paragraphs)) or '표를 첨부했습니다.'


def _save_chart(result, epoch, *, allow_multiple=False):
    global _chart, _charts, _error
    try:
        image = result['image']
        validate_image(image)
        if image['mime'] != 'image/png':
            raise ValueError()
        with _lock:
            if not _active or epoch != _epoch:
                return {'ok': False, 'error_category': 'chart_turn_ended'}
            if allow_multiple:
                if len(_charts) >= MAX_MAPS:
                    return {'ok': False, 'error_category': 'map_limit_per_turn'}
                _charts.append(image)
                _chart = _charts[0]
                count = len(_charts)
                _error = None
            else:
                if _chart is not None or _charts:
                    return {'ok': False, 'error_category': 'one_chart_per_turn'}
                _chart = image
                _charts = [image]
                count = 1
                _error = None
        delivery = (f'완료 답변에 지도 PNG가 자동 첨부된다({count}/{MAX_MAPS}장). 생성한 파일 경로나 URL을 만들지 않는다.'
                    if allow_multiple else
                    '완료 답변에 chart.png가 자동 첨부된다. 생성한 파일 경로나 URL을 만들지 않는다.')
        return {key: value for key, value in result.items() if key != 'image'} | {'delivery': delivery}
    except (ValueError, KeyError, TypeError):
        return {'ok': False, 'error_category': 'chart_image_invalid'}
