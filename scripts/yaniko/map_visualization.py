"""Bounded OSM geocoding, OSRM routing, and Pillow map rendering in the host proxy.

Only fixed public OpenStreetMap/FOSSGIS endpoints are queried; caller-supplied URLs
are never fetched. Rendered PNGs stay in memory and are returned as base64.
"""
import base64
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import math
import os
from pathlib import Path
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

from data_chart import _NoRedirect

TILE_URL = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png'
NOMINATIM_URL = 'https://nominatim.openstreetmap.org/search'
PHOTON_URL = 'https://photon.komoot.io/api/'
OSRM_URLS = {
    'walking': 'https://routing.openstreetmap.de/routed-foot/route/v1/foot/',
    'driving': 'https://routing.openstreetmap.de/routed-car/route/v1/driving/',
    'cycling': 'https://routing.openstreetmap.de/routed-bike/route/v1/cycling/',
}
USER_AGENT = 'yaniko-bot-map/1.0 (+https://openstreetmap.org/copyright)'
FONT_DIR = Path('/opt/yaniko-bot-discord-fonts')
MAX_MAP_PNG = 1536 * 1024
DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 760
MIN_WIDTH, MAX_WIDTH = 640, 1280
MIN_HEIGHT, MAX_HEIGHT = 480, 1080
TILE_SIZE = 256
MAX_TILES = 36
TILE_TIMEOUT = 8
LOOKUP_TIMEOUT = 10
GEOCODE_LOOKUP_TIMEOUT = 4.0
GEOCODE_SINGLE_BUDGET = 16.0
GEOCODE_BATCH_BUDGET = 30.0
RESPONSE_BYTES = 512 * 1024
ROUTE_RESPONSE_BYTES = 2 * 1024 * 1024
TILE_BYTES = 512 * 1024
TILE_TTL_SECONDS = 14 * 24 * 3600
TILE_CACHE_MAX_BYTES = 128 * 1024 * 1024
TILE_POOL_BUDGET = 22.0
GEOCODE_CACHE_TTL = 3600
GEOCODE_CACHE_MAX = 256
MAX_BATCH_QUERIES = 8
MAX_CHECK_STOPS = 12
MAX_ROUTE_POINTS = 400
EARTH_RADIUS_KM = 6371.0088
JP_SUFFIX_REWRITES = (
    ('サービスエリア', 'SA'),
    ('パーキングエリア', 'PA'),
    ('インターチェンジ', 'IC'),
    ('ジャンクション', 'JCT'),
)

PALETTE = {
    'blue': '#2563EB',
    'red': '#DC2626',
    'green': '#16A34A',
    'orange': '#EA580C',
    'purple': '#7C3AED',
    'teal': '#0D9488',
    'amber': '#D97706',
    'navy': '#1E3A8A',
    'pink': '#DB2777',
    'slate': '#334155',
    'yellow': '#EAB308',
    'gray': '#64748B',
    'grey': '#64748B',
    'black': '#0F172A',
    'cyan': '#06B6D4',
    'brown': '#92400E',
}
KIND_COLORS = {
    'pin': '#DC2626',
    'dot': '#2563EB',
    'station': '#1D4ED8',
    'hotel': '#7C3AED',
    'food': '#EA580C',
    'shop': '#DB2777',
    'parcel': '#CA8A04',
    'airport': '#0F766E',
    'rest': '#0D9488',
    'sight': '#D97706',
}
KIND_BADGES = {
    'station': '역',
    'hotel': '숙',
    'food': '식',
    'shop': '샵',
    'parcel': '택',
    'airport': '항',
    'rest': '휴',
    'sight': '명',
}

_nominatim_lock = threading.Lock()
_nominatim_last = 0.0
_geocode_lock = threading.Lock()
_geocode_cache = OrderedDict()
_tile_mem_lock = threading.Lock()
_tile_mem_cache = OrderedDict()
_tile_disk_lock = threading.Lock()
_tile_disk_last_prune = 0.0
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class _MapError(Exception):
    def __init__(self, category, *, field=None, hint=None):
        self.category = category
        self.field = field
        self.hint = hint


def _fail(category, *, field=None, hint=None):
    raise _MapError(category, field=field, hint=hint)


def _error_response(exc):
    payload = {'ok': False, 'error_category': exc.category}
    if exc.field:
        payload['field'] = exc.field
    if exc.hint:
        payload['hint'] = exc.hint
    return payload


def _text(value, maximum, *, required=True, field=None, collapse_newlines=False):
    if not isinstance(value, str):
        _fail('map_arguments_invalid', field=field, hint='must be string')
    if collapse_newlines:
        value = ' '.join(value.replace('\r\n', ' ').replace('\r', ' ').replace('\n', ' ').replace('\t', ' ').split())
    else:
        value = value.strip()
    if (len(value) > maximum or required and not value
            or any(unicodedata.category(ch) in ('Cc', 'Cs') for ch in value)):
        hint = f'max {maximum} chars' if len(value) > maximum else ('required non-empty' if required and not value else 'control characters not allowed')
        _fail('map_arguments_invalid', field=field, hint=hint)
    return value


def _int_value(value, minimum, maximum, *, field=None):
    if isinstance(value, bool):
        _fail('map_arguments_invalid', field=field, hint=f'int {minimum}..{maximum}')
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        value = int(value)
    if type(value) is not int or not minimum <= value <= maximum:
        _fail('map_arguments_invalid', field=field, hint=f'int {minimum}..{maximum}')
    return value


def _coord(lat, lon, *, field=None):
    if (isinstance(lat, bool) or isinstance(lon, bool)
            or not isinstance(lat, (int, float)) or not isinstance(lon, (int, float))
            or not -85.0 <= lat <= 85.0 or not -180.0 <= lon <= 180.0):
        _fail('map_arguments_invalid', field=field, hint='lat -85..85 and lon -180..180 required')
    return float(lat), float(lon)


def _color(value, default='#2563EB', *, field=None):
    if value is None or value == '':
        return default
    if not isinstance(value, str):
        _fail('map_arguments_invalid', field=field, hint='palette name or #RRGGBB')
    lower = value.strip().lower()
    if lower in PALETTE:
        return PALETTE[lower]
    if len(lower) == 4 and lower[0] == '#' and all(c in '0123456789abcdef' for c in lower[1:]):
        return '#' + ''.join(c * 2 for c in lower[1:]).upper()
    if len(lower) == 7 and lower[0] == '#' and all(c in '0123456789abcdef' for c in lower[1:]):
        return lower.upper()
    _fail('map_arguments_invalid', field=field, hint='palette name or #RRGGBB')


def _rgba(hex_color, alpha=255):
    return (int(hex_color[1:3], 16), int(hex_color[3:5], 16), int(hex_color[5:7], 16), int(alpha))


def _haversine_km(lat1, lon1, lat2, lon2):
    r1, r2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(r1) * math.cos(r2) * math.sin(dlon / 2) ** 2
    return 2.0 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def _fetch_bytes(url, *, timeout=LOOKUP_TIMEOUT, limit=RESPONSE_BYTES, headers=None,
                 retries=1, retry_delay=0.4, deadline=None):
    hdrs = {'User-Agent': USER_AGENT}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    for attempt in range(retries + 1):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _fail('map_upstream_unavailable', hint='lookup time budget reached')
            remaining_timeout = min(timeout, remaining)
        else:
            remaining_timeout = timeout
        try:
            with _opener.open(req, timeout=remaining_timeout) as resp:
                if resp.status in (429, 502, 503, 504) and attempt < retries:
                    time.sleep(retry_delay)
                    continue
                if resp.status != 200:
                    _fail('map_upstream_failed')
                raw = resp.read(limit + 1)
                if len(raw) > limit:
                    _fail('map_upstream_limit')
                return raw
        except _MapError:
            raise
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 502, 503, 504) and attempt < retries:
                time.sleep(retry_delay)
                continue
            _fail('map_upstream_unavailable' if exc.code in (429, 502, 503, 504) else 'map_upstream_failed')
        except (OSError, ValueError, urllib.error.URLError):
            if attempt < retries:
                time.sleep(retry_delay)
                continue
            _fail('map_upstream_unavailable')


def _fetch_json(url, *, timeout=LOOKUP_TIMEOUT, limit=RESPONSE_BYTES, retries=1, deadline=None):
    raw = _fetch_bytes(url, timeout=timeout, limit=limit, headers={'Accept': 'application/json'},
                       retries=retries, deadline=deadline)
    try:
        return json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        _fail('map_upstream_invalid')


def _nominatim_search(query, *, limit, deadline, country_code=None, viewbox=None, bounded=False):
    global _nominatim_last
    params = {
        'q': query,
        'format': 'jsonv2',
        'limit': str(limit),
        'addressdetails': '1',
        'accept-language': 'ko,ja,en',
    }
    if country_code:
        params['countrycodes'] = country_code
    if viewbox:
        params['viewbox'] = ','.join(f'{v:.5f}' for v in viewbox)
        if bounded:
            params['bounded'] = '1'
    if not _nominatim_lock.acquire(timeout=max(0, deadline - time.monotonic())):
        _fail('map_upstream_unavailable', hint='lookup time budget reached')
    try:
        now = time.monotonic()
        wait = 1.05 - (now - _nominatim_last)
        if wait > 0:
            if now + wait >= deadline:
                _fail('map_upstream_unavailable', hint='lookup time budget reached')
            time.sleep(wait)
        _nominatim_last = time.monotonic()
        data = _fetch_json(NOMINATIM_URL + '?' + urllib.parse.urlencode(params),
                           timeout=GEOCODE_LOOKUP_TIMEOUT, retries=0, deadline=deadline)
    finally:
        _nominatim_lock.release()
    if not isinstance(data, list):
        _fail('map_upstream_invalid')
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            lat, lon = _coord(float(item['lat']), float(item['lon']))
        except (KeyError, TypeError, ValueError, _MapError):
            continue
        name = str(item.get('name') or '').strip()
        display = str(item.get('display_name') or name).strip()
        if not display:
            continue
        out.append({
            'name': (name or display.split(',', 1)[0])[:80],
            'display_name': display[:220],
            'lat': round(lat, 6),
            'lon': round(lon, 6),
            'category': str(item.get('category') or item.get('class') or '')[:40],
            'type': str(item.get('type') or '')[:40],
        })
    return out


def _photon_search(query, *, limit, deadline, country_code=None, near=None):
    params = {'q': query, 'limit': str(limit)}
    if near is not None:
        params['lat'] = f'{near[0]:.5f}'
        params['lon'] = f'{near[1]:.5f}'
    data = _fetch_json(PHOTON_URL + '?' + urllib.parse.urlencode(params),
                       timeout=GEOCODE_LOOKUP_TIMEOUT, retries=0, deadline=deadline)
    features = data.get('features') if isinstance(data, dict) else None
    if not isinstance(features, list):
        _fail('map_upstream_invalid')
    out = []
    for feat in features:
        if not isinstance(feat, dict):
            continue
        geom = feat.get('geometry') or {}
        coords = geom.get('coordinates') if isinstance(geom, dict) else None
        props = feat.get('properties') or {}
        if not isinstance(coords, list) or len(coords) < 2 or not isinstance(props, dict):
            continue
        if country_code and str(props.get('countrycode', '')).lower() != country_code:
            continue
        try:
            lat, lon = _coord(float(coords[1]), float(coords[0]))
        except (TypeError, ValueError, _MapError):
            continue
        name = str(props.get('name') or '').strip()
        parts = [str(props.get(k)).strip() for k in ('name', 'street', 'district', 'city', 'state', 'country') if props.get(k)]
        display = ', '.join(dict.fromkeys(parts)) or f'{lat:.5f}, {lon:.5f}'
        out.append({
            'name': (name or display.split(',', 1)[0])[:80],
            'display_name': display[:220],
            'lat': round(lat, 6),
            'lon': round(lon, 6),
            'category': str(props.get('osm_key') or '')[:40],
            'type': str(props.get('osm_value') or '')[:40],
        })
    return out


def _jp_normalized_query(query, country_code=None):
    is_jp = (country_code == 'jp'
             or any('\u3040' <= ch <= '\u30ff' or '\u4e00' <= ch <= '\u9fff' for ch in query))
    if not is_jp:
        return None
    rewritten = unicodedata.normalize('NFKC', query)
    for full, abbr in JP_SUFFIX_REWRITES:
        if full in rewritten:
            rewritten = rewritten.replace(full, abbr)
    branded = re.fullmatch(r'(?:NEOPASA|EXPASA)\s*(.+?)(?:\s*\(?([上下]り)\)?)?', rewritten, re.I)
    if branded:
        name, direction = branded.groups()
        rewritten = name.rstrip()
        if not rewritten.upper().endswith(('SA', 'PA')):
            rewritten += 'SA'
        if direction:
            rewritten += ' ' + direction
    rewritten = ' '.join(rewritten.split())
    return rewritten if rewritten and rewritten != query else None


def _has_highway_rest_hit(results):
    return any(item.get('category') == 'highway' and item.get('type') in ('services', 'rest_area')
               for item in results)


def _annotate_direction(results):
    annotated = []
    for item in results:
        entry = dict(item)
        text = entry.get('name', '') + ' ' + entry.get('display_name', '')
        if '下り' in text:
            entry['direction'] = 'downbound'
        elif '上り' in text:
            entry['direction'] = 'upbound'
        annotated.append(entry)
    return annotated


def _query_providers(query, *, limit, deadline, country_code=None, viewbox=None, near=None):
    provider = 'nominatim'
    results = []
    nom_err = None
    try:
        results = _nominatim_search(query, limit=limit, deadline=deadline, country_code=country_code,
                                    viewbox=viewbox, bounded=viewbox is not None)
        if not results and viewbox is not None:
            results = _nominatim_search(query, limit=limit, deadline=deadline, country_code=country_code,
                                        viewbox=viewbox, bounded=False)
    except _MapError as exc:
        nom_err = exc

    if not results:
        try:
            photon = _photon_search(query, limit=limit, deadline=deadline, country_code=country_code, near=near)
            if photon:
                results = photon
                provider = 'photon'
        except _MapError:
            if nom_err:
                raise nom_err
            raise
        if not results and nom_err:
            raise nom_err
    return provider, results


def _geocode_one(query, *, limit, deadline, country_code=None, near=None, radius_km=None):
    cache_key = (query.lower(), country_code,
                 round(near[0], 3) if near else None,
                 round(near[1], 3) if near else None,
                 round(radius_km, 2) if radius_km else None, limit)
    now = time.monotonic()
    with _geocode_lock:
        cached = _geocode_cache.get(cache_key)
        if cached and now - cached[0] < GEOCODE_CACHE_TTL:
            _geocode_cache.move_to_end(cache_key)
            return dict(cached[1], cache_hit=True)

    viewbox = None
    if near is not None:
        dlat = radius_km / 111.32
        dlon = radius_km / max(15.0, 111.32 * math.cos(math.radians(near[0])))
        viewbox = (near[1] - dlon, near[0] + dlat, near[1] + dlon, near[0] - dlat)

    provider, results = _query_providers(
        query, limit=limit, deadline=deadline, country_code=country_code, viewbox=viewbox, near=near)
    normalized_query = None
    alt_query = _jp_normalized_query(query, country_code)
    wants_rest = any(part in query.upper() for part in ('サービスエリア', 'パーキングエリア', 'EXPASA', 'NEOPASA'))
    if alt_query and (not results or (wants_rest and not _has_highway_rest_hit(results))):
        try:
            alt_provider, alt_results = _query_providers(
                alt_query, limit=limit, deadline=deadline, country_code=country_code, viewbox=viewbox, near=near)
            if alt_results and (not results or _has_highway_rest_hit(alt_results)):
                provider, results, normalized_query = alt_provider, alt_results, alt_query
        except _MapError:
            pass

    results = _annotate_direction(results)
    if near is not None:
        for item in results:
            item['distance_km'] = round(_haversine_km(near[0], near[1], item['lat'], item['lon']), 2)
            item['within_radius'] = item['distance_km'] <= radius_km
        results.sort(key=lambda item: item['distance_km'])
        if radius_km is not None:
            within = [item for item in results if item['distance_km'] <= radius_km * 1.5]
            if within:
                results = within

    results = results[:limit]
    payload = {
        'ok': True,
        'query': query,
        'provider': provider,
        'count': len(results),
        'results': results,
        'cache_hit': False,
    }
    if normalized_query:
        payload['normalized_query'] = normalized_query
    with _geocode_lock:
        _geocode_cache[cache_key] = (now, payload)
        _geocode_cache.move_to_end(cache_key)
        while len(_geocode_cache) > GEOCODE_CACHE_MAX:
            _geocode_cache.popitem(last=False)
    return payload


def geocode(args):
    try:
        if not isinstance(args, dict):
            _fail('map_arguments_invalid', field='args', hint='must be object')
        unknown = set(args) - {'query', 'queries', 'near_lat', 'near_lon', 'radius_km', 'country_code', 'limit'}
        if unknown:
            _fail('map_arguments_invalid', field=sorted(unknown)[0], hint='unknown parameter')
        has_q = 'query' in args and args['query'] is not None
        has_qs = 'queries' in args and args['queries'] is not None
        if has_q == has_qs:
            _fail('map_arguments_invalid', field='query', hint='specify either query or queries')
        default_limit = 3 if has_qs else 5
        limit = _int_value(args.get('limit', default_limit), 1, 8, field='limit')
        country_code = args.get('country_code')
        if country_code is not None:
            if (not isinstance(country_code, str) or len(country_code.strip()) != 2
                    or not country_code.strip().isascii() or not country_code.strip().isalpha()):
                _fail('map_arguments_invalid', field='country_code', hint='2-letter ISO code')
            country_code = country_code.strip().lower()
        has_lat = 'near_lat' in args and args['near_lat'] is not None
        has_lon = 'near_lon' in args and args['near_lon'] is not None
        if has_lat != has_lon:
            _fail('map_arguments_invalid', field='near_lat', hint='near_lat and near_lon must be paired')
        near = _coord(args['near_lat'], args['near_lon'], field='near_lat') if has_lat else None
        radius_km = args.get('radius_km')
        if radius_km is not None:
            if (isinstance(radius_km, bool) or not isinstance(radius_km, (int, float))
                    or not 0.2 <= radius_km <= 100.0):
                _fail('map_arguments_invalid', field='radius_km', hint='0.2..100 km')
            radius_km = float(radius_km)
        elif near is not None:
            radius_km = 5.0

        if has_q:
            query = _text(args.get('query'), 200, field='query', collapse_newlines=True)
            return _geocode_one(query, limit=limit, deadline=time.monotonic() + GEOCODE_SINGLE_BUDGET,
                                country_code=country_code, near=near, radius_km=radius_km)

        raw_queries = args.get('queries')
        if not isinstance(raw_queries, list) or not 1 <= len(raw_queries) <= MAX_BATCH_QUERIES:
            _fail('map_arguments_invalid', field='queries', hint=f'list of 1..{MAX_BATCH_QUERIES} strings')
        parsed_queries = [_text(q, 200, field=f'queries[{i}]', collapse_newlines=True)
                          for i, q in enumerate(raw_queries)]
        deadline = time.monotonic() + GEOCODE_BATCH_BUDGET
        items = []
        for q in parsed_queries:
            try:
                items.append(_geocode_one(q, limit=limit, deadline=deadline,
                                          country_code=country_code, near=near, radius_km=radius_km))
            except _MapError as exc:
                items.append({'query': q, **_error_response(exc)})
        return {
            'ok': True,
            'batch': True,
            'count': len(items),
            'succeeded': sum(1 for item in items if item.get('ok')),
            'items': items,
        }
    except _MapError as exc:
        return _error_response(exc)


def _simplify_points(points, maximum=MAX_ROUTE_POINTS):
    if len(points) <= maximum:
        return [[round(lat, 6), round(lon, 6)] for lat, lon in points]
    step = (len(points) - 1) / (maximum - 1)
    sampled = [points[int(round(i * step))] for i in range(maximum - 1)]
    sampled.append(points[-1])
    return [[round(lat, 6), round(lon, 6)] for lat, lon in sampled]


def _point_to_segment_km(plat, plon, alat, alon, blat, blon):
    mid_lat = math.radians((alat + blat) * 0.5)
    kx = 111.32 * math.cos(mid_lat)
    ky = 111.32
    ax = ((alon - plon + 180) % 360 - 180) * kx
    bx = ax + ((blon - alon + 180) % 360 - 180) * kx
    ay, by = (alat - plat) * ky, (blat - plat) * ky
    dx, dy = bx - ax, by - ay
    seg2 = dx * dx + dy * dy
    if seg2 < 1e-12:
        return math.hypot(ax, ay), 0.0
    t = max(0.0, min(1.0, -(ax * dx + ay * dy) / seg2))
    return math.hypot(ax + t * dx, ay + t * dy), t


def _position_band(progress_pct):
    if progress_pct < 25.0:
        return 'early'
    if progress_pct <= 65.0:
        return 'midway'
    if progress_pct <= 85.0:
        return 'late'
    return 'near_destination'


def _evaluate_stops(full_points, distance_km, profile, check_stops):
    cum = [0.0]
    for i in range(len(full_points) - 1):
        cum.append(cum[-1] + _haversine_km(
            full_points[i][0], full_points[i][1], full_points[i + 1][0], full_points[i + 1][1]))
    poly_total = cum[-1] if cum[-1] > 1e-9 else 1.0
    near_route_thresh = 1.5 if profile == 'driving' else 0.3
    out = []
    for stop in check_stops:
        lat, lon, label = stop['lat'], stop['lon'], stop['label']
        best_d = 1e9
        best_pos = 0.0
        for i in range(len(full_points) - 1):
            d, t = _point_to_segment_km(
                lat, lon, full_points[i][0], full_points[i][1], full_points[i + 1][0], full_points[i + 1][1])
            if d < best_d:
                best_d = d
                best_pos = cum[i] + t * (cum[i + 1] - cum[i])
        pct = max(0.0, min(100.0, 100.0 * best_pos / poly_total))
        item = {
            'lat': round(lat, 6),
            'lon': round(lon, 6),
            'off_route_km': round(best_d, 2),
            'near_route': best_d <= near_route_thresh,
        }
        if item['near_route']:
            item.update({
                'progress_pct': round(pct, 1),
                'elapsed_km': round(distance_km * (pct / 100.0), 1),
                'remaining_km': round(distance_km * (1 - pct / 100.0), 1),
                'position_band': _position_band(pct),
            })
        if label:
            item['label'] = label
        out.append(item)
    return out


def _major_roads(raw_route):
    roads = {}
    legs = raw_route.get('legs')
    if not isinstance(legs, list):
        return []
    for leg in legs:
        if not isinstance(leg, dict) or not isinstance(leg.get('steps'), list):
            continue
        for step in leg['steps']:
            if not isinstance(step, dict):
                continue
            distance = step.get('distance')
            if type(distance) not in (int, float) or not 0 < distance <= 10_000_000:
                continue
            ref, name = (step.get(key) for key in ('ref', 'name'))
            ref = ' '.join(ref.split())[:60] if isinstance(ref, str) else ''
            name = ' '.join(name.split())[:70] if isinstance(name, str) else ''
            key = ref or name
            if key:
                road = roads.setdefault(key, {'ref': ref, 'name': name, 'distance_m': 0.0})
                road['distance_m'] += distance

    longest = sorted(roads, key=lambda key: roads[key]['distance_m'], reverse=True)[:8]
    return [
        {'ref': road['ref'], 'name': road['name'], 'distance_km': round(road['distance_m'] / 1000, 1)}
        for key, road in roads.items() if key in longest and road['distance_m'] >= 1000
    ]


def _parse_osrm_route(raw_route, *, profile, direct_km, check_stops):
    if not isinstance(raw_route, dict):
        _fail('map_route_not_found')
    geom = raw_route.get('geometry') or {}
    raw_coords = geom.get('coordinates') if isinstance(geom, dict) else None
    if not isinstance(raw_coords, list) or len(raw_coords) < 2:
        _fail('map_route_not_found')
    points = []
    for pair in raw_coords:
        if not isinstance(pair, list) or len(pair) < 2:
            _fail('map_upstream_invalid')
        try:
            lat, lon = _coord(pair[1], pair[0])
        except _MapError:
            _fail('map_upstream_invalid')
        points.append((lat, lon))
    distance_m, duration_s = (raw_route.get(key) for key in ('distance', 'duration'))
    if any(type(value) not in (int, float) or not 0 <= value <= 100_000_000
           for value in (distance_m, duration_s)):
        _fail('map_upstream_invalid')
    distance_km = round(distance_m / 1000.0, 2)
    duration_min = round(duration_s / 60.0, 1)
    detour_ratio = round((distance_m / 1000.0) / max(0.05, direct_km), 2) if direct_km > 0 else 1.0
    simplified = _simplify_points(points)
    entry = {
        'distance_km': distance_km,
        'distance_m': int(round(distance_m)),
        'duration_min': duration_min,
        'direct_km': direct_km,
        'detour_ratio': detour_ratio,
        'points': simplified,
        'point_count': len(simplified),
    }
    if profile == 'walking' and direct_km >= 0.1 and detour_ratio > 2.2:
        entry['warning'] = (
            'walking_detour_high: 직선거리 대비 도보 우회비가 2.2배를 초과합니다. '
            '공항 터미널·역 구내·보행자 통로 등 실내 연결 동선이 OSM 도로망에 누락되었을 수 있으니 공식 도보/셔틀 안내를 확인하세요.'
        )
    if check_stops:
        entry['stop_checks'] = _evaluate_stops(points, distance_km, profile, check_stops)
    if profile == 'driving':
        major_roads = _major_roads(raw_route)
        if major_roads:
            entry['major_roads'] = major_roads
    return entry


def route(args):
    try:
        if not isinstance(args, dict):
            _fail('map_arguments_invalid', field='args', hint='must be object')
        unknown = set(args) - {'waypoints', 'profile', 'alternatives', 'check_stops'}
        if unknown:
            _fail('map_arguments_invalid', field=sorted(unknown)[0], hint='unknown parameter')
        profile = args.get('profile', 'walking')
        if not isinstance(profile, str) or profile not in OSRM_URLS:
            _fail('map_arguments_invalid', field='profile', hint='walking, driving, or cycling')
        waypoints = args.get('waypoints')
        if not isinstance(waypoints, list) or not 2 <= len(waypoints) <= 12:
            _fail('map_arguments_invalid', field='waypoints', hint='list of 2..12 waypoints')
        coords = []
        for idx, wp in enumerate(waypoints):
            if not isinstance(wp, dict):
                _fail('map_arguments_invalid', field=f'waypoints[{idx}]', hint='must be object')
            wp_unknown = set(wp) - {'lat', 'lon', 'label'}
            if wp_unknown:
                _fail('map_arguments_invalid', field=f'waypoints[{idx}].{sorted(wp_unknown)[0]}', hint='unknown key')
            lat, lon = _coord(wp.get('lat'), wp.get('lon'), field=f'waypoints[{idx}]')
            coords.append((lat, lon))
        alternatives = args.get('alternatives')
        if alternatives is None:
            want_alternatives = profile == 'driving' and len(coords) == 2
        else:
            if type(alternatives) is not bool:
                _fail('map_arguments_invalid', field='alternatives', hint='must be boolean')
            want_alternatives = alternatives and len(coords) == 2

        raw_stops = args.get('check_stops')
        if raw_stops is None:
            raw_stops = []
        if not isinstance(raw_stops, list) or len(raw_stops) > MAX_CHECK_STOPS:
            _fail('map_arguments_invalid', field='check_stops', hint=f'list of at most {MAX_CHECK_STOPS} stops')
        check_stops = []
        for idx, st in enumerate(raw_stops):
            if not isinstance(st, dict):
                _fail('map_arguments_invalid', field=f'check_stops[{idx}]', hint='must be object')
            st_unknown = set(st) - {'lat', 'lon', 'label'}
            if st_unknown:
                _fail('map_arguments_invalid', field=f'check_stops[{idx}].{sorted(st_unknown)[0]}', hint='unknown key')
            lat, lon = _coord(st.get('lat'), st.get('lon'), field=f'check_stops[{idx}]')
            label = _text(st.get('label', ''), 60, required=False, field=f'check_stops[{idx}].label', collapse_newlines=True)
            check_stops.append({'lat': lat, 'lon': lon, 'label': label})

        coord_str = ';'.join(f'{lon:.6f},{lat:.6f}' for lat, lon in coords)
        overview = 'full' if profile in ('walking', 'cycling') or check_stops else 'simplified'
        alt_param = '&alternatives=true' if want_alternatives else ''
        steps = 'true' if profile == 'driving' else 'false'
        url = f'{OSRM_URLS[profile]}{coord_str}?overview={overview}&geometries=geojson&steps={steps}{alt_param}'
        deadline = time.monotonic() + 21.0
        try:
            data = _fetch_json(url, limit=ROUTE_RESPONSE_BYTES, deadline=deadline)
        except _MapError as exc:
            if steps != 'true' or exc.category != 'map_upstream_limit':
                raise
            data = _fetch_json(url.replace('steps=true', 'steps=false'),
                               limit=ROUTE_RESPONSE_BYTES, retries=0, deadline=deadline)
        routes = data.get('routes') if isinstance(data, dict) else None
        if not isinstance(routes, list) or not routes or not isinstance(routes[0], dict):
            _fail('map_route_not_found')

        direct_km = round(_haversine_km(coords[0][0], coords[0][1], coords[-1][0], coords[-1][1]), 2)
        primary = _parse_osrm_route(routes[0], profile=profile, direct_km=direct_km, check_stops=check_stops)
        parsed_alternatives = []
        if want_alternatives:
            for raw_alternative in routes[1:3]:
                try:
                    parsed_alternatives.append(_parse_osrm_route(
                        raw_alternative, profile=profile, direct_km=direct_km, check_stops=check_stops))
                except _MapError:
                    continue
        result = {
            'ok': True,
            'profile': profile,
            **primary,
            'provider': 'OSRM (OpenStreetMap)',
        }
        if check_stops:
            result['stop_check_note'] = (
                'off_route_km은 경로선까지의 직선거리입니다. near_route만으로 진입 가능 여부나 주행 방향을 확정할 수 없습니다.'
            )
        if parsed_alternatives:
            result['alternatives'] = parsed_alternatives
        return result
    except _MapError as exc:
        return _error_response(exc)


def _latlon_to_world_px(lat, lon, zoom):
    scale = TILE_SIZE * (2 ** zoom)
    x = (lon + 180.0) / 360.0 * scale
    lat_rad = math.radians(max(-85.05112878, min(85.05112878, lat)))
    y = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * scale
    return x, y


def _tile_cache_dir():
    state = os.environ.get('STATE_DIRECTORY', '').split(':', 1)[0].strip()
    if not state:
        return None
    path = Path(state) / 'map-tiles'
    try:
        path.mkdir(parents=True, exist_ok=True)
        return path
    except OSError:
        return None


def _prune_tile_disk_cache(cache_dir):
    global _tile_disk_last_prune
    now = time.monotonic()
    with _tile_disk_lock:
        if now - _tile_disk_last_prune < 600:
            return
        _tile_disk_last_prune = now
    try:
        entries = []
        total = 0
        for path in cache_dir.rglob('*.png'):
            try:
                st = path.stat()
            except OSError:
                continue
            entries.append((st.st_mtime, st.st_size, path))
            total += st.st_size
        if total <= TILE_CACHE_MAX_BYTES:
            return
        entries.sort(key=lambda item: item[0])
        target = int(TILE_CACHE_MAX_BYTES * 0.8)
        for _mtime, size, path in entries:
            if total <= target:
                break
            try:
                path.unlink(missing_ok=True)
                total -= size
            except OSError:
                pass
    except OSError:
        pass


def _fetch_tile(z, x, y, cache_dir, deadline=None):
    n = 2 ** z
    tx = x % n
    if not 0 <= y < n:
        return None
    key = (z, tx, y)
    now = time.time()
    with _tile_mem_lock:
        entry = _tile_mem_cache.get(key)
        if entry and now - entry[0] < TILE_TTL_SECONDS:
            _tile_mem_cache.move_to_end(key)
            return entry[1]
    disk_path = cache_dir / str(z) / str(tx) / f'{y}.png' if cache_dir is not None else None
    if disk_path is not None:
        try:
            st = disk_path.stat()
            if now - st.st_mtime < TILE_TTL_SECONDS and 100 < st.st_size <= TILE_BYTES:
                raw = disk_path.read_bytes()
                if raw.startswith(b'\x89PNG\r\n\x1a\n'):
                    with _tile_mem_lock:
                        _tile_mem_cache[key] = (now, raw)
                        _tile_mem_cache.move_to_end(key)
                        while len(_tile_mem_cache) > 128:
                            _tile_mem_cache.popitem(last=False)
                    return raw
        except OSError:
            pass
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            return None
    try:
        raw = _fetch_bytes(TILE_URL.format(z=z, x=tx, y=y), timeout=TILE_TIMEOUT, limit=TILE_BYTES,
                           retries=1, retry_delay=0.3, deadline=deadline)
        if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
            return None
    except _MapError:
        return None
    if disk_path is not None:
        try:
            disk_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = disk_path.with_suffix(f'.tmp.{os.getpid()}.{threading.get_ident()}')
            tmp.write_bytes(raw)
            os.replace(tmp, disk_path)
            _prune_tile_disk_cache(cache_dir)
        except OSError:
            pass
    with _tile_mem_lock:
        _tile_mem_cache[key] = (now, raw)
        _tile_mem_cache.move_to_end(key)
        while len(_tile_mem_cache) > 128:
            _tile_mem_cache.popitem(last=False)
    return raw


def _parse_map_args(args):
    if not isinstance(args, dict):
        _fail('map_arguments_invalid', field='args', hint='must be object')
    allowed = {'title', 'subtitle', 'note', 'basemap', 'zoom', 'width', 'height', 'markers', 'paths', 'shapes'}
    unknown = set(args) - allowed
    if unknown:
        _fail('map_arguments_invalid', field=sorted(unknown)[0], hint='unknown parameter')
    title = _text(args.get('title'), 120, field='title', collapse_newlines=True)
    subtitle = _text(args.get('subtitle', ''), 160, required=False, field='subtitle', collapse_newlines=True)
    note = _text(args.get('note', ''), 220, required=False, field='note', collapse_newlines=True)
    basemap = args.get('basemap', 'clean')
    if basemap not in ('clean', 'standard'):
        _fail('map_arguments_invalid', field='basemap', hint='clean or standard')
    width = _int_value(args.get('width', DEFAULT_WIDTH), MIN_WIDTH, MAX_WIDTH, field='width')
    height = _int_value(args.get('height', DEFAULT_HEIGHT), MIN_HEIGHT, MAX_HEIGHT, field='height')
    zoom = args.get('zoom')
    if zoom is not None:
        zoom = _int_value(zoom, 3, 18, field='zoom')

    raw_markers = args.get('markers') if args.get('markers') is not None else []
    raw_paths = args.get('paths') if args.get('paths') is not None else []
    raw_shapes = args.get('shapes') if args.get('shapes') is not None else []
    if not isinstance(raw_markers, list) or len(raw_markers) > 30:
        _fail('map_arguments_invalid', field='markers', hint='list of at most 30 markers')
    if not isinstance(raw_paths, list) or len(raw_paths) > 12:
        _fail('map_arguments_invalid', field='paths', hint='list of at most 12 paths')
    if not isinstance(raw_shapes, list) or len(raw_shapes) > 12:
        _fail('map_arguments_invalid', field='shapes', hint='list of at most 12 shapes')
    if not (raw_markers or raw_paths or raw_shapes):
        _fail('map_arguments_invalid', field='markers', hint='at least one of markers, paths, or shapes required')

    markers = []
    for idx, item in enumerate(raw_markers):
        if not isinstance(item, dict):
            _fail('map_arguments_invalid', field=f'markers[{idx}]', hint='must be object')
        m_unknown = set(item) - {'lat', 'lon', 'label', 'badge', 'color', 'kind'}
        if m_unknown:
            _fail('map_arguments_invalid', field=f'markers[{idx}].{sorted(m_unknown)[0]}', hint='unknown key')
        lat, lon = _coord(item.get('lat'), item.get('lon'), field=f'markers[{idx}]')
        kind = item.get('kind', 'pin')
        if not isinstance(kind, str) or kind not in KIND_COLORS:
            _fail('map_arguments_invalid', field=f'markers[{idx}].kind', hint='allowed: ' + ','.join(KIND_COLORS))
        label = _text(item.get('label', ''), 60, required=False, field=f'markers[{idx}].label', collapse_newlines=True)
        badge = _text(item.get('badge', ''), 4, required=False, field=f'markers[{idx}].badge', collapse_newlines=True)
        if not badge and kind in KIND_BADGES:
            badge = KIND_BADGES[kind]
        color = _color(item.get('color'), KIND_COLORS[kind], field=f'markers[{idx}].color')
        markers.append({'lat': lat, 'lon': lon, 'label': label, 'badge': badge, 'color': color, 'kind': kind})

    paths = []
    for idx, item in enumerate(raw_paths):
        if not isinstance(item, dict):
            _fail('map_arguments_invalid', field=f'paths[{idx}]', hint='must be object')
        p_unknown = set(item) - {'points', 'color', 'width', 'style', 'arrow', 'label'}
        if p_unknown:
            _fail('map_arguments_invalid', field=f'paths[{idx}].{sorted(p_unknown)[0]}', hint='unknown key')
        pts = item.get('points')
        if not isinstance(pts, list) or not 2 <= len(pts) <= 600:
            _fail('map_arguments_invalid', field=f'paths[{idx}].points', hint='list of 2..600 points')
        parsed_pts = []
        for pidx, pt in enumerate(pts):
            if isinstance(pt, (list, tuple)) and len(pt) == 2:
                parsed_pts.append(_coord(pt[0], pt[1], field=f'paths[{idx}].points[{pidx}]'))
            elif isinstance(pt, dict) and set(pt) <= {'lat', 'lon'}:
                parsed_pts.append(_coord(pt.get('lat'), pt.get('lon'), field=f'paths[{idx}].points[{pidx}]'))
            else:
                _fail('map_arguments_invalid', field=f'paths[{idx}].points[{pidx}]', hint='[lat, lon] pair required')
        style = item.get('style', 'solid')
        if style not in ('solid', 'dashed', 'rail'):
            _fail('map_arguments_invalid', field=f'paths[{idx}].style', hint='solid, dashed, or rail')
        pw = _int_value(item.get('width', 6 if style == 'rail' else 5), 2, 14, field=f'paths[{idx}].width')
        arrow = item.get('arrow', True)
        if type(arrow) is not bool:
            _fail('map_arguments_invalid', field=f'paths[{idx}].arrow', hint='must be boolean')
        paths.append({
            'points': parsed_pts,
            'color': _color(item.get('color'), '#2563EB', field=f'paths[{idx}].color'),
            'width': pw,
            'style': style,
            'arrow': arrow,
            'label': _text(item.get('label', ''), 50, required=False, field=f'paths[{idx}].label', collapse_newlines=True),
        })

    shapes = []
    for idx, item in enumerate(raw_shapes):
        if not isinstance(item, dict):
            _fail('map_arguments_invalid', field=f'shapes[{idx}]', hint='must be object')
        stype = item.get('type')
        color = _color(item.get('color'), '#D97706', field=f'shapes[{idx}].color')
        opacity = item.get('fill_opacity', 0.18)
        if isinstance(opacity, bool) or not isinstance(opacity, (int, float)) or not 0.0 <= opacity <= 0.65:
            _fail('map_arguments_invalid', field=f'shapes[{idx}].fill_opacity', hint='0..0.65')
        label = _text(item.get('label', ''), 50, required=False, field=f'shapes[{idx}].label', collapse_newlines=True)
        if stype == 'circle':
            s_unknown = set(item) - {'type', 'lat', 'lon', 'radius_km', 'color', 'fill_opacity', 'label'}
            if s_unknown:
                _fail('map_arguments_invalid', field=f'shapes[{idx}].{sorted(s_unknown)[0]}', hint='unknown key')
            lat, lon = _coord(item.get('lat'), item.get('lon'), field=f'shapes[{idx}]')
            radius_km = item.get('radius_km')
            if (isinstance(radius_km, bool) or not isinstance(radius_km, (int, float))
                    or not 0.03 <= radius_km <= 2000.0):
                _fail('map_arguments_invalid', field=f'shapes[{idx}].radius_km', hint='0.03..2000 km')
            shapes.append({'type': 'circle', 'lat': lat, 'lon': lon, 'radius_km': float(radius_km),
                           'color': color, 'fill_opacity': float(opacity), 'label': label})
        elif stype == 'polygon':
            s_unknown = set(item) - {'type', 'points', 'color', 'fill_opacity', 'label'}
            if s_unknown:
                _fail('map_arguments_invalid', field=f'shapes[{idx}].{sorted(s_unknown)[0]}', hint='unknown key')
            pts = item.get('points')
            if not isinstance(pts, list) or not 3 <= len(pts) <= 100:
                _fail('map_arguments_invalid', field=f'shapes[{idx}].points', hint='list of 3..100 points')
            parsed_pts = []
            for pidx, pt in enumerate(pts):
                if isinstance(pt, (list, tuple)) and len(pt) == 2:
                    parsed_pts.append(_coord(pt[0], pt[1], field=f'shapes[{idx}].points[{pidx}]'))
                elif isinstance(pt, dict) and set(pt) <= {'lat', 'lon'}:
                    parsed_pts.append(_coord(pt.get('lat'), pt.get('lon'), field=f'shapes[{idx}].points[{pidx}]'))
                else:
                    _fail('map_arguments_invalid', field=f'shapes[{idx}].points[{pidx}]', hint='[lat, lon] pair required')
            shapes.append({'type': 'polygon', 'points': parsed_pts, 'color': color,
                           'fill_opacity': float(opacity), 'label': label})
        elif stype == 'bbox':
            s_unknown = set(item) - {'type', 'south', 'west', 'north', 'east', 'color', 'fill_opacity', 'label'}
            if s_unknown:
                _fail('map_arguments_invalid', field=f'shapes[{idx}].{sorted(s_unknown)[0]}', hint='unknown key')
            south, west = _coord(item.get('south'), item.get('west'), field=f'shapes[{idx}].south')
            north, east = _coord(item.get('north'), item.get('east'), field=f'shapes[{idx}].north')
            if south >= north or west >= east:
                _fail('map_arguments_invalid', field=f'shapes[{idx}]', hint='south < north and west < east required')
            shapes.append({'type': 'bbox', 'points': [(south, west), (south, east), (north, east), (north, west)],
                           'color': color, 'fill_opacity': float(opacity), 'label': label})
        else:
            _fail('map_arguments_invalid', field=f'shapes[{idx}].type', hint='circle, polygon, or bbox')

    return {
        'title': title, 'subtitle': subtitle, 'note': note, 'basemap': basemap,
        'zoom': zoom, 'width': width, 'height': height,
        'markers': markers, 'paths': paths, 'shapes': shapes,
    }


def _collect_bounds(markers, paths, shapes):
    lats, lons = [], []
    for m in markers:
        lats.append(m['lat'])
        lons.append(m['lon'])
    for p in paths:
        for lat, lon in p['points']:
            lats.append(lat)
            lons.append(lon)
    for s in shapes:
        if s['type'] == 'circle':
            dlat = s['radius_km'] / 111.32
            dlon = s['radius_km'] / max(15.0, 111.32 * math.cos(math.radians(s['lat'])))
            lats.extend((max(-85.0, s['lat'] - dlat), min(85.0, s['lat'] + dlat)))
            lons.extend((max(-180.0, s['lon'] - dlon), min(180.0, s['lon'] + dlon)))
        else:
            for lat, lon in s['points']:
                lats.append(lat)
                lons.append(lon)
    return min(lats), min(lons), max(lats), max(lons)


def _choose_zoom(min_lat, min_lon, max_lat, max_lon, map_w, map_h, explicit_zoom):
    if explicit_zoom is not None:
        return explicit_zoom
    if abs(max_lat - min_lat) < 1e-5 and abs(max_lon - min_lon) < 1e-5:
        return 16
    pad_w = max(120, map_w - 170)
    pad_h = max(120, map_h - 150)
    for z in range(17, 2, -1):
        x1, y1 = _latlon_to_world_px(max_lat, min_lon, z)
        x2, y2 = _latlon_to_world_px(min_lat, max_lon, z)
        if abs(x2 - x1) <= pad_w and abs(y2 - y1) <= pad_h:
            return z
    return 3


def _load_fonts():
    from PIL import ImageFont
    reg_path = FONT_DIR / 'NotoSansCJKjp-Regular.otf'
    bold_path = FONT_DIR / 'NotoSansCJKjp-Bold.otf'
    if not reg_path.exists():
        reg_path = FONT_DIR / 'NanumGothic-Regular.ttf'
    if not bold_path.exists():
        bold_path = FONT_DIR / 'NanumGothic-Bold.ttf'
    return {
        'title': ImageFont.truetype(bold_path, 28),
        'subtitle': ImageFont.truetype(reg_path, 19),
        'note': ImageFont.truetype(reg_path, 17),
        'legend': ImageFont.truetype(reg_path, 17),
        'legend_bold': ImageFont.truetype(bold_path, 17),
        'scale': ImageFont.truetype(bold_path, 15),
        'attrib': ImageFont.truetype(reg_path, 14),
        'label_2x': ImageFont.truetype(bold_path, 34),
        'badge_2x': ImageFont.truetype(bold_path, 30),
        'shape_2x': ImageFont.truetype(bold_path, 28),
    }


def _draw_dashed_polyline(draw, pts, fill, width, dash=22, gap=14):
    if len(pts) < 2:
        return
    carry = 0.0
    drawing = True
    seg_len = dash
    for i in range(len(pts) - 1):
        x0, y0 = pts[i]
        x1, y1 = pts[i + 1]
        dx, dy = x1 - x0, y1 - y0
        dist = math.hypot(dx, dy)
        if dist < 1e-3:
            continue
        ux, uy = dx / dist, dy / dist
        pos = 0.0
        while pos < dist:
            rem = seg_len - carry
            step = min(rem, dist - pos)
            if drawing:
                ax, ay = x0 + ux * pos, y0 + uy * pos
                bx, by = x0 + ux * (pos + step), y0 + uy * (pos + step)
                draw.line([(ax, ay), (bx, by)], fill=fill, width=width, joint='curve')
            pos += step
            carry += step
            if carry >= seg_len - 1e-3:
                carry = 0.0
                drawing = not drawing
                seg_len = dash if drawing else gap


def _draw_arrows(draw, pts, fill, size=18):
    if len(pts) < 2:
        return
    cum = [0.0]
    for i in range(len(pts) - 1):
        cum.append(cum[-1] + math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]))
    total = cum[-1]
    if total < size * 4:
        return
    count = max(1, min(6, int(total // 260)))
    targets = [total * (i + 1) / (count + 1) for i in range(count)]
    idx = 0
    for target in targets:
        while idx < len(cum) - 2 and cum[idx + 1] < target:
            idx += 1
        seg = cum[idx + 1] - cum[idx]
        if seg < 1e-3:
            continue
        t = (target - cum[idx]) / seg
        x0, y0 = pts[idx]
        x1, y1 = pts[idx + 1]
        cx, cy = x0 + (x1 - x0) * t, y0 + (y1 - y0) * t
        ang = math.atan2(y1 - y0, x1 - x0)
        tip = (cx + math.cos(ang) * size * 0.65, cy + math.sin(ang) * size * 0.65)
        left = (cx + math.cos(ang + 2.45) * size, cy + math.sin(ang + 2.45) * size)
        right = (cx + math.cos(ang - 2.45) * size, cy + math.sin(ang - 2.45) * size)
        draw.polygon([tip, left, right], fill=(255, 255, 255, 240))
        inner_size = size * 0.72
        tip2 = (cx + math.cos(ang) * inner_size * 0.65, cy + math.sin(ang) * inner_size * 0.65)
        left2 = (cx + math.cos(ang + 2.45) * inner_size, cy + math.sin(ang + 2.45) * inner_size)
        right2 = (cx + math.cos(ang - 2.45) * inner_size, cy + math.sin(ang - 2.45) * inner_size)
        draw.polygon([tip2, left2, right2], fill=fill)


def _boxes_overlap(a, b, pad=8):
    return not (a[2] + pad <= b[0] or b[2] + pad <= a[0] or a[3] + pad <= b[1] or b[3] + pad <= a[1])


def _place_label(draw, text, font, cx, cy, marker_r, canvas_w, canvas_h, occupied):
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    px, py = 14, 8
    bw, bh = tw + px * 2, th + py * 2
    gap = marker_r + 12
    candidates = [
        (cx + gap, cy - bh // 2),
        (cx - bw // 2, cy - gap - bh),
        (cx - gap - bw, cy - bh // 2),
        (cx - bw // 2, cy + gap),
        (cx + gap, cy - gap - bh),
        (cx - gap - bw, cy - gap - bh),
        (cx + gap, cy + gap),
        (cx - gap - bw, cy + gap),
        (cx - bw // 2, cy - gap - bh * 2 - 8),
        (cx - bw // 2, cy + gap + bh + 8),
    ]
    margin = 16
    best_rect = None
    best_score = 10**9
    for lx, ly in candidates:
        rx = max(margin, min(canvas_w - margin - bw, int(lx)))
        ry = max(margin, min(canvas_h - margin - bh, int(ly)))
        rect = (rx, ry, rx + bw, ry + bh)
        hits = sum(_boxes_overlap(rect, other) for other in occupied)
        if hits == 0:
            best_rect = rect
            break
        if hits < best_score:
            best_score = hits
            best_rect = rect
    occupied.append(best_rect)
    return best_rect, bbox


def _scale_bar_spec(center_lat, zoom, target_px=150):
    meters_per_px = 156543.03392 * math.cos(math.radians(center_lat)) / (2 ** zoom)
    raw_meters = meters_per_px * target_px
    nice_steps = (50, 100, 200, 250, 500, 1000, 2000, 5000, 10000, 20000, 50000, 100000, 200000, 500000)
    chosen = min(nice_steps, key=lambda v: abs(v - raw_meters))
    px = max(55, min(220, int(round(chosen / meters_per_px))))
    label = f'{chosen // 1000} km' if chosen >= 1000 else f'{chosen} m'
    return px, label


def render_map(args):
    try:
        spec = _parse_map_args(args)
        return _draw_map(spec)
    except _MapError as exc:
        return _error_response(exc)
    except (OSError, ValueError):
        return {'ok': False, 'error_category': 'map_render_failed'}


def _draw_map(spec):
    from PIL import Image, ImageDraw, ImageEnhance

    width, height = spec['width'], spec['height']
    header_h = 84 if spec['subtitle'] else 54
    footer_h = 36 if spec['note'] else 0
    map_w = width
    map_h = height - header_h - footer_h
    if map_h < 320:
        _fail('map_arguments_invalid', field='height', hint='height too small for header and note')

    min_lat, min_lon, max_lat, max_lon = _collect_bounds(spec['markers'], spec['paths'], spec['shapes'])
    zoom = _choose_zoom(min_lat, min_lon, max_lat, max_lon, map_w, map_h, spec['zoom'])
    wx1, wy1 = _latlon_to_world_px(max_lat, min_lon, zoom)
    wx2, wy2 = _latlon_to_world_px(min_lat, max_lon, zoom)
    if spec['zoom'] is not None and (wx2 - wx1 > map_w - 40 or wy2 - wy1 > map_h - 40):
        _fail('map_arguments_invalid', field='zoom', hint='omit zoom to fit all markers, paths, and shapes')
    fonts = _load_fonts()
    center_wx = (wx1 + wx2) / 2.0
    center_wy = (wy1 + wy2) / 2.0
    center_lat = (min_lat + max_lat) / 2.0
    top_left_wx = center_wx - map_w / 2.0
    top_left_wy = center_wy - map_h / 2.0

    tx_min = int(math.floor(top_left_wx / TILE_SIZE))
    tx_max = int(math.floor((top_left_wx + map_w - 1) / TILE_SIZE))
    ty_min = int(math.floor(top_left_wy / TILE_SIZE))
    ty_max = int(math.floor((top_left_wy + map_h - 1) / TILE_SIZE))
    tile_coords = [(tx, ty) for tx in range(tx_min, tx_max + 1) for ty in range(ty_min, ty_max + 1)]
    if len(tile_coords) > MAX_TILES:
        _fail('map_tile_limit')

    cache_dir = _tile_cache_dir()
    tile_deadline = time.monotonic() + TILE_POOL_BUDGET
    tiles = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(_fetch_tile, zoom, tx, ty, cache_dir, tile_deadline): (tx, ty) for tx, ty in tile_coords}
        for future, coord in futures.items():
            tiles[coord] = future.result()

    base = Image.new('RGB', (map_w, map_h), '#E5EDF3')
    decoded_tiles = 0
    for (tx, ty), raw in tiles.items():
        if raw is None:
            continue
        try:
            with Image.open(BytesIO(raw)) as tile_img:
                if tile_img.size != (TILE_SIZE, TILE_SIZE):
                    continue
                tile_rgb = tile_img.convert('RGB')
        except (OSError, Image.DecompressionBombError):
            continue
        px = int(round(tx * TILE_SIZE - top_left_wx))
        py = int(round(ty * TILE_SIZE - top_left_wy))
        base.paste(tile_rgb, (px, py))
        decoded_tiles += 1
    expected_tiles = sum(0 <= ty < 2 ** zoom for _, ty in tile_coords)
    basemap_status = 'complete'
    if decoded_tiles == 0:
        basemap_status = 'unavailable'
    elif decoded_tiles < expected_tiles:
        basemap_status = 'partial'

    if spec['basemap'] == 'clean':
        base = ImageEnhance.Color(base).enhance(0.62)
        base = Image.blend(base, Image.new('RGB', base.size, '#FFFFFF'), 0.16)

    scale = 2
    ow, oh = map_w * scale, map_h * scale
    overlay = Image.new('RGBA', (ow, oh), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)

    def to_ov(lat, lon):
        wx, wy = _latlon_to_world_px(lat, lon, zoom)
        return ((wx - top_left_wx) * scale, (wy - top_left_wy) * scale)

    shape_labels = []
    for sh in spec['shapes']:
        fill_alpha = int(round(sh['fill_opacity'] * 255))
        fill_rgba = _rgba(sh['color'], fill_alpha)
        stroke_rgba = _rgba(sh['color'], 225)
        if sh['type'] == 'circle':
            cx, cy = to_ov(sh['lat'], sh['lon'])
            meters_per_px = 156543.03392 * math.cos(math.radians(sh['lat'])) / (2 ** zoom)
            rad_px = max(6.0, (sh['radius_km'] * 1000.0 / meters_per_px) * scale)
            bbox = (cx - rad_px, cy - rad_px, cx + rad_px, cy + rad_px)
            odraw.ellipse(bbox, fill=fill_rgba, outline=stroke_rgba, width=5)
            if sh['label']:
                shape_labels.append((cx, cy - rad_px + 24, sh['label'], sh['color']))
        else:
            poly = [to_ov(lat, lon) for lat, lon in sh['points']]
            odraw.polygon(poly, fill=fill_rgba, outline=stroke_rgba)
            closed = poly + [poly[0]]
            odraw.line(closed, fill=stroke_rgba, width=5, joint='curve')
            if sh['label']:
                cx = sum(p[0] for p in poly) / len(poly)
                cy = sum(p[1] for p in poly) / len(poly)
                shape_labels.append((cx, cy, sh['label'], sh['color']))

    for path in spec['paths']:
        pts = [to_ov(lat, lon) for lat, lon in path['points']]
        pw = path['width'] * scale
        casing = pw + 6
        if path['style'] == 'rail':
            odraw.line(pts, fill=(255, 255, 255, 235), width=casing + 2, joint='curve')
            odraw.line(pts, fill=_rgba(path['color'], 245), width=pw + 2, joint='curve')
            _draw_dashed_polyline(odraw, pts, (255, 255, 255, 240), max(4, pw - 4), dash=22, gap=22)
        elif path['style'] == 'dashed':
            _draw_dashed_polyline(odraw, pts, (255, 255, 255, 230), casing, dash=26, gap=16)
            _draw_dashed_polyline(odraw, pts, _rgba(path['color'], 240), pw, dash=26, gap=16)
        else:
            odraw.line(pts, fill=(255, 255, 255, 235), width=casing, joint='curve')
            odraw.line(pts, fill=_rgba(path['color'], 240), width=pw, joint='curve')
        if path['arrow']:
            _draw_arrows(odraw, pts, _rgba(path['color'], 245), size=max(18, pw + 8))

    occupied = []
    occupied.append((0, oh - 110, 480, oh))
    occupied.append((ow - 540, oh - 90, ow, oh))
    legend_items = []
    for p in spec['paths']:
        if p['label']:
            legend_items.append(('path', p['style'], p['color'], p['label']))
    for sh in spec['shapes']:
        if sh['label']:
            legend_items.append(('shape', sh['type'], sh['color'], sh['label']))
    if legend_items:
        occupied.append((ow - 560, 0, ow, 52 + 54 * len(legend_items)))

    marker_positions = []
    for idx, m in enumerate(spec['markers']):
        cx, cy = to_ov(m['lat'], m['lon'])
        rad = 18 if m['kind'] == 'dot' and not m['badge'] else 28
        odraw.ellipse((cx - rad + 3, cy - rad + 5, cx + rad + 3, cy + rad + 5), fill=(15, 23, 42, 85))
        odraw.ellipse((cx - rad - 4, cy - rad - 4, cx + rad + 4, cy + rad + 4), fill=(255, 255, 255, 250))
        odraw.ellipse((cx - rad, cy - rad, cx + rad, cy + rad), fill=_rgba(m['color'], 250))
        badge = m['badge']
        if badge:
            bfont = fonts['badge_2x']
            bb = odraw.textbbox((0, 0), badge, font=bfont)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            odraw.text((cx - tw / 2 - bb[0], cy - th / 2 - bb[1] - 1), badge, font=bfont, fill=(255, 255, 255, 255))
        elif m['kind'] != 'dot':
            odraw.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), fill=(255, 255, 255, 245))
        occupied.append((int(cx - rad - 6), int(cy - rad - 6), int(cx + rad + 6), int(cy + rad + 6)))
        marker_positions.append((cx, cy, rad, m))

    for cx, cy, rad, m in marker_positions:
        if not m['label']:
            continue
        rect, bbox = _place_label(odraw, m['label'], fonts['label_2x'], cx, cy, rad, ow, oh, occupied)
        lcx = (rect[0] + rect[2]) / 2
        lcy = (rect[1] + rect[3]) / 2
        dist = math.hypot(lcx - cx, lcy - cy)
        if dist > rad + 48:
            ux, uy = (lcx - cx) / dist, (lcy - cy) / dist
            odraw.line([(cx + ux * (rad + 5), cy + uy * (rad + 5)), (lcx, lcy)], fill=_rgba(m['color'], 190), width=4)
        odraw.rounded_rectangle((rect[0] + 3, rect[1] + 4, rect[2] + 3, rect[3] + 4), radius=12, fill=(15, 23, 42, 70))
        odraw.rounded_rectangle(rect, radius=12, fill=(255, 255, 255, 242), outline=_rgba(m['color'], 225), width=4)
        odraw.text((rect[0] + 14 - bbox[0], rect[1] + 9 - bbox[1]), m['label'], font=fonts['label_2x'], fill=(15, 23, 42, 255))

    for sx, sy, text, color in shape_labels:
        bb = odraw.textbbox((0, 0), text, font=fonts['shape_2x'])
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        rect = (int(sx - tw / 2 - 12), int(sy - th / 2 - 6), int(sx + tw / 2 + 12), int(sy + th / 2 + 6))
        if 12 <= rect[0] and rect[2] <= ow - 12 and 12 <= rect[1] and rect[3] <= oh - 12:
            if not any(_boxes_overlap(rect, other, pad=4) for other in occupied):
                odraw.rounded_rectangle(rect, radius=10, fill=(255, 255, 255, 220), outline=_rgba(color, 210), width=3)
                odraw.text((rect[0] + 12 - bb[0], rect[1] + 6 - bb[1]), text, font=fonts['shape_2x'], fill=_rgba(color, 255))
                occupied.append(rect)

    overlay_1x = overlay.resize((map_w, map_h), Image.Resampling.LANCZOS)
    map_img = Image.alpha_composite(base.convert('RGBA'), overlay_1x).convert('RGB')
    mdraw = ImageDraw.Draw(map_img, 'RGBA')

    if legend_items:
        rows = []
        max_w = 0
        for kind, style, color, label in legend_items[:6]:
            tw = int(mdraw.textlength(label, font=fonts['legend']))
            max_w = max(max_w, tw)
            rows.append((kind, style, color, label))
        box_w = min(map_w // 2, max_w + 68)
        box_h = 18 + 26 * len(rows)
        x0 = map_w - box_w - 14
        y0 = 14
        mdraw.rounded_rectangle((x0, y0, x0 + box_w, y0 + box_h), radius=8,
                                fill=(255, 255, 255, 232), outline=(148, 163, 184, 210), width=1)
        for i, (kind, style, color, label) in enumerate(rows):
            ry = y0 + 10 + i * 26
            if kind == 'path':
                if style == 'rail':
                    mdraw.line([(x0 + 12, ry + 10), (x0 + 42, ry + 10)], fill=_rgba(color, 245), width=5)
                    mdraw.line([(x0 + 18, ry + 10), (x0 + 26, ry + 10)], fill=(255, 255, 255, 245), width=2)
                    mdraw.line([(x0 + 32, ry + 10), (x0 + 38, ry + 10)], fill=(255, 255, 255, 245), width=2)
                elif style == 'dashed':
                    mdraw.line([(x0 + 12, ry + 10), (x0 + 23, ry + 10)], fill=_rgba(color, 245), width=4)
                    mdraw.line([(x0 + 29, ry + 10), (x0 + 42, ry + 10)], fill=_rgba(color, 245), width=4)
                else:
                    mdraw.line([(x0 + 12, ry + 10), (x0 + 42, ry + 10)], fill=_rgba(color, 245), width=4)
            else:
                mdraw.rectangle((x0 + 14, ry + 3, x0 + 38, ry + 17), fill=_rgba(color, 75), outline=_rgba(color, 230), width=2)
            mdraw.text((x0 + 50, ry), label, font=fonts['legend'], fill=(15, 23, 42, 255))

    bar_px, bar_label = _scale_bar_spec(center_lat, zoom)
    sb_x, sb_y = 16, map_h - 36
    mdraw.rounded_rectangle((sb_x - 8, sb_y - 6, sb_x + bar_px + 68, sb_y + 24), radius=6,
                            fill=(255, 255, 255, 225), outline=(148, 163, 184, 180), width=1)
    mdraw.line([(sb_x, sb_y + 12), (sb_x + bar_px, sb_y + 12)], fill=(15, 23, 42, 245), width=3)
    mdraw.line([(sb_x, sb_y + 6), (sb_x, sb_y + 16)], fill=(15, 23, 42, 245), width=2)
    mdraw.line([(sb_x + bar_px, sb_y + 6), (sb_x + bar_px, sb_y + 16)], fill=(15, 23, 42, 245), width=2)
    mdraw.text((sb_x + bar_px + 8, sb_y + 1), bar_label, font=fonts['scale'], fill=(15, 23, 42, 255))

    attrib = '© OpenStreetMap contributors'
    aw = int(mdraw.textlength(attrib, font=fonts['attrib']))
    ax = map_w - aw - 22
    ay = map_h - 28
    mdraw.rounded_rectangle((ax - 8, ay - 3, map_w - 10, map_h - 6), radius=5,
                            fill=(255, 255, 255, 220))
    mdraw.text((ax, ay), attrib, font=fonts['attrib'], fill=(51, 65, 85, 255))
    if basemap_status != 'complete':
        label = '배경 지도 없음' if basemap_status == 'unavailable' else '배경 지도 일부 누락'
        label_w = int(mdraw.textlength(label, font=fonts['attrib']))
        mdraw.rounded_rectangle((14, 14, 30 + label_w, 40), radius=5,
                                fill=(255, 251, 235, 240), outline=(217, 119, 6, 200), width=1)
        mdraw.text((22, 18), label, font=fonts['attrib'], fill=(120, 53, 15, 255))

    canvas = Image.new('RGB', (width, height), '#FFFFFF')
    cdraw = ImageDraw.Draw(canvas)
    cdraw.text((20, 12), spec['title'], font=fonts['title'], fill='#0F172A')
    if spec['subtitle']:
        cdraw.text((20, 48), spec['subtitle'], font=fonts['subtitle'], fill='#475569')
    cdraw.line([(0, header_h - 1), (width, header_h - 1)], fill='#CBD5E1', width=1)
    canvas.paste(map_img, (0, header_h))
    if spec['note']:
        fy = header_h + map_h
        cdraw.line([(0, fy), (width, fy)], fill='#CBD5E1', width=1)
        cdraw.text((20, fy + 8), spec['note'], font=fonts['note'], fill='#475569')

    buf = BytesIO()
    canvas.save(buf, 'PNG', optimize=True)
    raw = buf.getvalue()
    if len(raw) > MAX_MAP_PNG:
        quantized = canvas.quantize(colors=256, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.FLOYDSTEINBERG)
        buf = BytesIO()
        quantized.save(buf, 'PNG', optimize=True)
        raw = buf.getvalue()
    if not raw.startswith(b'\x89PNG\r\n\x1a\n') or len(raw) > MAX_MAP_PNG:
        _fail('map_image_limit')

    return {
        'ok': True,
        'image': {'mime': 'image/png', 'b64': base64.b64encode(raw).decode('ascii')},
        'zoom': zoom,
        'width': width,
        'height': height,
        'basemap_status': basemap_status,
        'marker_count': len(spec['markers']),
        'path_count': len(spec['paths']),
        'shape_count': len(spec['shapes']),
        'bytes': len(raw),
    }
