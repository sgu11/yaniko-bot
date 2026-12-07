"""Keyless statistics registry and bounded host-side public data adapters.

Period-start dates are plotting anchors, never publication dates. All source
URLs and series identifiers are operator-owned; callers select catalog IDs.
Only successful public source responses enter the bounded in-memory cache.
"""
from collections import OrderedDict
import copy
import csv
from datetime import datetime, timezone
import io
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

TIMEOUT = 30
MAX_BODY = 2 * 1024 * 1024
MAX_TOTAL = 4 * 1024 * 1024
MAX_ROWS = 2048
MONTHLY_TTL = 3600
ANNUAL_TTL = 86400
_CACHE = OrderedDict()
_CACHE_LOCK = threading.Lock()
_OECD_FLOW = 'OECD.SDD.TPS,DSD_PRICES@DF_PRICES_ALL,1.0'
_OECD_URL = 'https://sdmx.oecd.org/public/rest/data/' + _OECD_FLOW + '/KOR.M.N.CPI.IX._T.N._Z'
_WB_URL = 'https://api.worldbank.org/v2'
_OWID_URL = 'https://ourworldindata.org/grapher/'
_RENEW = {'source': 'renewables', 'metric': 'share_of_generation', 'frequency': 'annual'}
_REGISTRY = {
    'kr_cpi': {'name': '한국 소비자물가지수', 'provider': 'OECD', 'frequency': 'monthly',
               'unit': '지수 (기준연도는 조회 메타데이터)', 'countries': ['KOR'],
               'source_url': 'https://www.oecd.org/en/data/indicators/inflation-cpi.html',
               'description': '총지수, 비계절조정. 기준연도는 OECD BASE_PER에서 확인한다.'},
    'kr_inflation_yoy': {'name': '한국 소비자물가 상승률 (전년 동월 대비)', 'provider': 'OECD',
               'frequency': 'monthly', 'unit': '%', 'countries': ['KOR'],
               'source_url': 'https://www.oecd.org/en/data/indicators/inflation-cpi.html',
               'description': '동일 CPI 지수의 정확히 12개월 전 관측과 비교해 계산한다.'},
    'population': {'name': '총인구', 'provider': 'World Bank', 'frequency': 'annual',
               'unit': '명', 'countries': ['ISO3'], 'series': 'SP.POP.TOTL',
               'indicator_name': 'Population, total',
               'source_url': 'https://data.worldbank.org/indicator/SP.POP.TOTL',
               'description': 'World Bank 총인구. 추계·개정과 실제 관측연도를 구분한다.'},
    'gdp_per_capita': {'name': '1인당 GDP (현재 미달러)', 'provider': 'World Bank',
               'frequency': 'annual', 'unit': 'US$/인', 'countries': ['ISO3'],
               'series': 'NY.GDP.PCAP.CD', 'indicator_name': 'GDP per capita (current US$)',
               'source_url': 'https://data.worldbank.org/indicator/NY.GDP.PCAP.CD',
               'description': '명목·현재 미달러 기준이며 실질 또는 PPP 지표가 아니다.'},
    'gdp_growth': {'name': '실질 GDP 성장률', 'provider': 'World Bank', 'frequency': 'annual',
               'unit': '%', 'countries': ['ISO3'], 'series': 'NY.GDP.MKTP.KD.ZG',
               'indicator_name': 'GDP growth (annual %)',
               'source_url': 'https://data.worldbank.org/indicator/NY.GDP.MKTP.KD.ZG',
               'description': '불변가격에 기초한 연간 실질 성장률.'},
    'life_expectancy': {'name': '출생 시 기간 기대수명', 'provider': 'OWID',
               'frequency': 'annual', 'unit': '년', 'countries': ['ISO3'],
               'slug': 'life-expectancy', 'column': 'life_expectancy_0', 'raw_unit': 'years',
               'source_url': _OWID_URL + 'life-expectancy',
               'description': '해당 연도의 연령별 사망률에 기초한 기간 기대수명.'},
    'co2_per_capita': {'name': '1인당 CO₂ 배출량 (영토 기준)', 'provider': 'OWID',
               'frequency': 'annual', 'unit': '톤/인', 'countries': ['ISO3'],
               'slug': 'co-emissions-per-capita', 'column': 'emissions_total_per_capita',
               'raw_unit': 'tonnes per person',
               'source_url': _OWID_URL + 'co-emissions-per-capita',
               'description': '화석연료·산업 공정의 영토 기준 CO₂. 토지이용 변화와 수입품 배출 제외.'},
    'renewable_electricity_share': {'name': '재생에너지 발전 비중', 'provider': 'OWID',
               'frequency': 'annual', 'unit': '%', 'countries': ['ISO3'],
               'slug': 'electricity-mix', 'column': 'renewable_share_of_electricity__pct',
               'raw_unit': '%', 'params': _RENEW,
               'source_url': _OWID_URL + 'electricity-mix?source=renewables&metric=share_of_generation&frequency=annual',
               'description': '전체 전력 생산 중 재생에너지 비중. 전체 에너지 소비 비중이 아니다.'},
}


def catalog():
    """Return only implemented series, with no network request or credentials."""
    fields = ('name', 'provider', 'frequency', 'unit', 'countries', 'source_url', 'description')
    return [dict({'dataset': key, 'ready': True}, **{f: copy.deepcopy(value[f]) for f in fields})
            for key, value in _REGISTRY.items()]


class _Failure(Exception):
    def __init__(self, category, hint=None):
        self.category = category
        self.hint = hint


def _fail(category, hint=None):
    raise _Failure(category, hint)


def _period(value, frequency):
    pattern = r'(\d{4})-(\d{2})' if frequency == 'monthly' else r'(\d{4})'
    match = re.fullmatch(pattern, value) if isinstance(value, str) else None
    if match is None:
        _fail('invalid_arguments')
    year, month = int(match[1]), int(match[2]) if frequency == 'monthly' else 1
    if not 1800 <= year <= 9998 or not 1 <= month <= 12:
        _fail('invalid_arguments')
    return year * 12 + month - 1 if frequency == 'monthly' else year


def _format_period(value, frequency):
    return f'{value // 12:04d}-{value % 12 + 1:02d}' if frequency == 'monthly' else f'{value:04d}'


def _date(value, frequency):
    return _format_period(value, frequency) + ('-01' if frequency == 'monthly' else '-01-01')


def _numeric(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        _fail('invalid_data')
    try:
        number = float(value)
    except (ValueError, OverflowError):
        _fail('invalid_data')
    if not math.isfinite(number) or abs(number) > 1e15:
        _fail('invalid_data')
    return number


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class _Client:
    def __init__(self):
        self.deadline = time.monotonic() + TIMEOUT
        self.total = 0
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def get(self, url, accept='application/json'):
        parsed = urllib.parse.urlsplit(url)
        if (parsed.scheme != 'https' or parsed.hostname not in
                {'sdmx.oecd.org', 'api.worldbank.org', 'ourworldindata.org'}
                or parsed.port is not None or parsed.username or parsed.password or parsed.fragment):
            _fail('invalid_source')
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            _fail('upstream_timeout')
        request = urllib.request.Request(url, headers={
            'User-Agent': 'Yaniko Bot public statistics/1.0', 'Accept': accept})
        try:
            with self.opener.open(request, timeout=min(15, remaining)) as response:
                mime = response.headers.get_content_type()
                if (response.status != 200 or
                        ('json' not in mime if accept == 'application/json' else 'csv' not in mime)):
                    _fail('invalid_response')
                body = bytearray()
                while True:
                    if time.monotonic() >= self.deadline:
                        _fail('upstream_timeout')
                    block = response.read1(65536)
                    if not block:
                        break
                    body.extend(block)
                    self.total += len(block)
                    if len(body) > MAX_BODY or self.total > MAX_TOTAL:
                        _fail('response_too_large')
            if time.monotonic() >= self.deadline:
                _fail('upstream_timeout')
            text = body.decode('utf-8-sig')
            if accept == 'application/json':
                return json.loads(text)
            reader = csv.DictReader(io.StringIO(text))
            if not reader.fieldnames or len(reader.fieldnames) > 80:
                _fail('invalid_response')
            rows = []
            for row in reader:
                if len(rows) >= MAX_ROWS or None in row or any(v is None for v in row.values()):
                    _fail('invalid_response')
                rows.append(row)
            return rows
        except _Failure:
            raise
        except urllib.error.HTTPError as exc:
            _fail('rate_limited' if exc.code == 429 else 'upstream_unavailable')
        except (TimeoutError, OSError, urllib.error.URLError):
            _fail('upstream_unavailable')
        except (ValueError, UnicodeError):
            _fail('invalid_response')


def _url(base, params):
    return base + '?' + urllib.parse.urlencode(params)


def _ordered(pairs):
    if not pairs:
        _fail('no_data')
    periods = [period for period, _ in pairs]
    if len(set(periods)) != len(periods):
        _fail('invalid_data')
    # OECD range CSV rows can arrive out of chronological order.
    return sorted(pairs)


def _oecd(client, query):
    params = {'dimensionAtObservation': 'AllDimensions', 'format': 'csvfilewithlabels'}
    if query['last_n'] is not None:
        params['lastNObservations'] = query['last_n'] + 12
    else:
        params.update({'startPeriod': _format_period(query['start'] - 12, 'monthly'),
                       'endPeriod': _format_period(query['end'], 'monthly')})
    rows = client.get(_url(_OECD_URL, params), 'text/csv')
    expected = {'REF_AREA': 'KOR', 'FREQ': 'M', 'METHODOLOGY': 'N', 'MEASURE': 'CPI',
                'UNIT_MEASURE': 'IX', 'EXPENDITURE': '_T', 'ADJUSTMENT': 'N', 'TRANSFORMATION': '_Z'}
    pairs, bases, statuses = [], set(), set()
    for row in rows:
        # OECD can omit UNIT_MULT for this SDMX index.
        if any(row.get(k) != v for k, v in expected.items()) or row.get('UNIT_MULT', '') not in ('', '0'):
            _fail('identity_mismatch')
        base = row.get('BASE_PER', '')
        if re.fullmatch(r'\d{4}', base) is None:
            _fail('invalid_data')
        bases.add(int(base))
        period = _period(row.get('TIME_PERIOD'), 'monthly')
        if period > query['current'] or row.get('OBS_STATUS') not in {'A', 'E', 'P', 'B', 'M'}:
            _fail('invalid_data')
        statuses.add(row['OBS_STATUS'])
        if row.get('OBS_VALUE', '') == '':
            continue
        value = _numeric(row['OBS_VALUE'])
        if value <= 0:
            _fail('invalid_data')
        pairs.append((period, value))
    if len(bases) != 1:
        _fail('invalid_data')
    return {'pairs': _ordered(pairs), 'base_year': next(iter(bases)),
            'observation_statuses': sorted(statuses), 'country_name': '대한민국',
            'source_label': 'OECD 소비자물가지수', 'as_of': None}


def _wb(client, entry, query):
    country = query['country']
    metadata = client.get(_url(_WB_URL + '/country/' + country, {'format': 'json'}))
    if (not isinstance(metadata, list) or len(metadata) != 2 or not isinstance(metadata[1], list)
            or len(metadata[1]) != 1 or metadata[1][0].get('id') != country
            or not (metadata[1][0].get('region') or {}).get('id')
            or (metadata[1][0].get('region') or {}).get('value') == 'Aggregates'):
        _fail('unsupported_country')
    name = metadata[1][0].get('name')
    if not isinstance(name, str) or not 1 <= len(name) <= 100:
        _fail('invalid_data')
    params = {'format': 'json', 'per_page': 200}
    if query['last_n'] is not None:
        params['mrnev'] = query['last_n']
    else:
        params['date'] = f"{query['start']}:{query['end']}"
    data = client.get(_url(_WB_URL + '/country/' + country + '/indicator/' + entry['series'], params))
    if (isinstance(data, list) and len(data) == 2 and isinstance(data[0], dict)
            and data[0].get('total') == 0 and data[1] in (None, [])):
        _fail('no_data')
    if (not isinstance(data, list) or len(data) != 2 or not isinstance(data[0], dict)
            or data[0].get('pages') != 1 or not isinstance(data[1], list) or len(data[1]) > 200
            or data[0].get('total') != len(data[1])):
        _fail('invalid_response')
    pairs = []
    for row in data[1]:
        if (not isinstance(row, dict) or row.get('countryiso3code') != country
                or (row.get('indicator') or {}).get('id') != entry['series']
                or (row.get('indicator') or {}).get('value') != entry['indicator_name']
                or row.get('unit') not in (None, '')):
            _fail('identity_mismatch')
        period = _period(row.get('date'), 'annual')
        if period > query['current']:
            _fail('invalid_data')
        if row.get('value') is None:
            continue
        value = _numeric(row['value'])
        if entry['series'] != 'NY.GDP.MKTP.KD.ZG' and value <= 0:
            _fail('invalid_data')
        pairs.append((period, value))
    as_of = data[0].get('lastupdated')
    if not isinstance(as_of, str) or re.fullmatch(r'\d{4}-\d{2}-\d{2}', as_of) is None:
        _fail('invalid_data')
    return {'pairs': _ordered(pairs), 'country_name': name, 'as_of': as_of,
            'source_label': 'World Bank · ' + entry['series']}


def _owid(client, entry, query):
    base = _OWID_URL + entry['slug']
    fixed = dict(entry.get('params', {}))
    metadata = client.get(_url(base + '.metadata.json', fixed) if fixed else base + '.metadata.json')
    columns = metadata.get('columns') if isinstance(metadata, dict) else None
    if not isinstance(columns, dict):
        _fail('invalid_response')
    matches = [m for m in columns.values() if isinstance(m, dict) and m.get('shortName') == entry['column']]
    chart = metadata.get('chart') or {}
    if (len(matches) != 1 or matches[0].get('unit') != entry['raw_unit']
            or not isinstance(chart, dict) or chart.get('originalChartUrl') != entry['source_url']):
        _fail('identity_mismatch')
    column = matches[0]
    as_of = column.get('lastUpdated')
    if not isinstance(as_of, str) or re.fullmatch(r'\d{4}-\d{2}-\d{2}', as_of) is None:
        _fail('invalid_data')
    params = dict(fixed, country='~' + query['country'], tab='chart',
                  time=f"{query['start']}..{query['end']}", csvType='filtered', useColumnShortNames='true')
    rows = client.get(_url(base + '.csv', params), 'text/csv')
    pairs, names = [], set()
    for row in rows:
        if row.get('code') != query['country'] or entry['column'] not in row:
            _fail('identity_mismatch')
        name = row.get('entity', '')
        if not 1 <= len(name) <= 100:
            _fail('invalid_data')
        names.add(name)
        period = _period(row.get('year'), 'annual')
        if not query['start'] <= period <= query['end'] or period > query['current']:
            _fail('invalid_data')
        original = row.get(entry['column'] + '__original_year', '')
        if original and original != row['year']:
            _fail('identity_mismatch')
        raw_value = row.get(entry['column'], '')
        if raw_value == '':
            continue
        value = _numeric(raw_value)
        if value < 0 or entry['raw_unit'] == '%' and value > 100 or entry['raw_unit'] == 'years' and not 0 < value < 150:
            _fail('invalid_data')
        pairs.append((period, value))
    if len(names) > 1:
        _fail('identity_mismatch')
    citation = column.get('citationShort', '')
    return {'pairs': _ordered(pairs), 'country_name': next(iter(names)), 'as_of': as_of,
            'source_label': 'Our World in Data · ' + entry['name'],
            'upstream_citation': citation[:500] if isinstance(citation, str) else '',
            'source_unit': entry['raw_unit']}


def _query(args):
    allowed = {'dataset', 'country', 'start_period', 'end_period', 'last_n'}
    if not isinstance(args, dict) or set(args) - allowed:
        _fail('invalid_arguments',
              'dataset, country, start_period, end_period, last_n 필드만 사용한다.')
    if not isinstance(args.get('dataset'), str) or args['dataset'] not in _REGISTRY:
        _fail('unsupported_dataset',
              'dataset은 statistics_catalog의 dataset ID를 정확히 사용한다.')
    dataset = args['dataset']
    entry = _REGISTRY[dataset]
    country = args.get('country', 'KOR')
    if not isinstance(country, str) or re.fullmatch(r'[A-Z]{3}', country) is None:
        _fail('unsupported_country', 'country는 KOR, USA, JPN 같은 대문자 3글자 ISO3 국가 코드로 입력한다.')
    if entry['provider'] == 'OECD' and country != 'KOR':
        _fail('unsupported_country', 'kr_cpi와 kr_inflation_yoy의 country는 KOR만 지원한다.')
    frequency = entry['frequency']
    now = datetime.now(ZoneInfo('Asia/Seoul'))
    current = now.year * 12 + now.month - 1 if frequency == 'monthly' else now.year
    explicit = 'start_period' in args or 'end_period' in args
    if explicit:
        if 'last_n' in args:
            _fail('invalid_arguments',
                  '기간 범위와 last_n은 함께 사용하지 않는다. start_period와 end_period를 쓸 때는 '
                  'last_n 필드를 생략하고, 최신 N개를 요청할 때는 두 기간 필드를 모두 생략한다.')
        if not {'start_period', 'end_period'} <= set(args):
            _fail('invalid_arguments', '기간 범위는 start_period와 end_period를 반드시 함께 입력한다.')
        try:
            start, end = _period(args['start_period'], frequency), _period(args['end_period'], frequency)
        except _Failure:
            _fail('invalid_arguments',
                  '월간 지표의 기간은 YYYY-MM, 연간 지표는 YYYY 형식이며 연도는 1800 이상이어야 한다.')
        if start > end:
            _fail('invalid_arguments', 'start_period는 end_period보다 늦을 수 없다.')
        if end > current:
            _fail('invalid_arguments', '미래 기간은 조회할 수 없다. end_period를 현재 월 또는 현재 연도 이하로 입력한다.')
        if end - start >= 120:
            _fail('invalid_arguments',
                  '기간 범위는 양끝을 포함해 최대 120개이다. 월간은 120개월, 연간은 120년 이내로 줄인다.')
        last_n = None
    else:
        last_n = args.get('last_n', 1)
        if type(last_n) is not int or not 1 <= last_n <= 120:
            _fail('invalid_arguments', 'last_n은 따옴표 없는 1부터 120까지의 정수로 입력한다.')
        end = current
        start = current - last_n - (12 if frequency == 'monthly' else 5)
    return entry, {'dataset': dataset, 'country': country, 'frequency': frequency,
                   'start': start, 'end': end, 'last_n': last_n, 'current': current}


def fetch(args):
    """Return observed numeric data, explicit period coverage and source metadata."""
    try:
        entry, query = _query(args)
        key = (entry['provider'], 'cpi' if entry['provider'] == 'OECD' else query['dataset'],
               query['country'], query['start'] if query['last_n'] is None else 'latest',
               query['end'], query['last_n'])
        with _CACHE_LOCK:
            cached = _CACHE.get(key)
            if cached and cached[0] > time.monotonic():
                raw = copy.deepcopy(cached[1])
                _CACHE.move_to_end(key)
                cache_hit = True
            else:
                if cached:
                    del _CACHE[key]
                raw, cache_hit = None, False
        if raw is None:
            client = _Client()
            raw = (_oecd(client, query) if entry['provider'] == 'OECD' else
                   _wb(client, entry, query) if entry['provider'] == 'World Bank' else
                   _owid(client, entry, query))
            raw['retrieved_at'] = datetime.now(timezone.utc).isoformat(timespec='seconds')
            with _CACHE_LOCK:
                ttl = MONTHLY_TTL if entry['frequency'] == 'monthly' else ANNUAL_TTL
                _CACHE[key] = (time.monotonic() + ttl, copy.deepcopy(raw))
                _CACHE.move_to_end(key)
                while len(_CACHE) > 32:
                    _CACHE.popitem(last=False)
        pairs = raw['pairs']
        source_latest = pairs[-1][0]
        if query['dataset'] == 'kr_inflation_yoy':
            original = dict(pairs)
            pairs = [(period, (value / original[period - 12] - 1) * 100)
                     for period, value in pairs if period - 12 in original]
        if query['last_n'] is not None:
            pairs = pairs[-query['last_n']:]
            if not pairs:
                _fail('no_data')
            requested_end = source_latest
            requested_start = requested_end - query['last_n'] + 1
        else:
            requested_start, requested_end = query['start'], query['end']
            pairs = [(p, v) for p, v in pairs if requested_start <= p <= requested_end]
        if not pairs:
            _fail('no_data')
        frequency = query['frequency']
        observed = {p for p, _ in pairs}
        missing = [_format_period(p, frequency) for p in range(requested_start, requested_end + 1) if p not in observed]
        result = {k: copy.deepcopy(v) for k, v in raw.items() if k not in {'pairs'}}
        result.update({'ok': True, 'code': query['dataset'] + ':' + query['country'],
            'dataset': query['dataset'], 'name': entry['name'], 'provider': entry['provider'],
            'unit': entry['unit'], 'source_url': entry['source_url'], 'country': query['country'],
            'frequency': frequency, 'requested_start': _format_period(requested_start, frequency),
            'requested_end': _format_period(requested_end, frequency),
            'first_date': _date(pairs[0][0], frequency), 'last_date': _date(pairs[-1][0], frequency),
            'first_period': _format_period(pairs[0][0], frequency),
            'last_period': _format_period(pairs[-1][0], frequency),
            'latest_period': _format_period(source_latest, frequency),
            'current_period_available': source_latest == query['current'],
            'period_anchor': 'period start, not publication date',
            'coverage_complete': not missing, 'missing_periods': missing,
            'count': len(pairs), 'cache_hit': cache_hit,
            'points': [{'date': _date(p, frequency), 'value': v} for p, v in pairs]})
        if query['dataset'] == 'kr_cpi':
            result['unit'] = f"지수 ({raw['base_year']}=100)"
        elif query['dataset'] == 'kr_inflation_yoy':
            result['calculation'] = '(CPI[t] / CPI[t-12] - 1) * 100; exact calendar-month lag'
            result['source_label'] = 'OECD CPI · 전년 동월 대비 계산'
        return result
    except _Failure as exc:
        result = {'ok': False, 'error_category': exc.category}
        if exc.hint is not None:
            result['hint'] = exc.hint
        return result
    except Exception:
        return {'ok': False, 'error_category': 'invalid_response'}
