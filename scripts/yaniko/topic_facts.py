"""Bounded public lookups and exact local answers before model inference."""
import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import math
import re
from urllib.parse import quote, unquote, urlsplit
from zoneinfo import ZoneInfo

import mlb_scoreboard
import model_catalog
from news_search import search_news
from topic_routes import normalize

KST = ZoneInfo('Asia/Seoul')
DEADLINE = 3
MAX_JSON = 1024 * 1024
WEEKDAYS = '월화수목금토일'
ZONES = {
    '한국': 'Asia/Seoul', '서울': 'Asia/Seoul', '일본': 'Asia/Tokyo', '도쿄': 'Asia/Tokyo',
    '홍콩': 'Asia/Hong_Kong', '싱가포르': 'Asia/Singapore', '타이베이': 'Asia/Taipei', '대만': 'Asia/Taipei',
    '베이징': 'Asia/Shanghai', '상하이': 'Asia/Shanghai', '중국': 'Asia/Shanghai', '방콕': 'Asia/Bangkok',
    '시드니': 'Australia/Sydney', '하와이': 'Pacific/Honolulu',
    '뉴욕': 'America/New_York', '시카고': 'America/Chicago', '토론토': 'America/Toronto',
    '밴쿠버': 'America/Vancouver', '샌프란시스코': 'America/Los_Angeles', 'SF': 'America/Los_Angeles',
    'LA': 'America/Los_Angeles', '런던': 'Europe/London', '파리': 'Europe/Paris',
    '베를린': 'Europe/Berlin', '독일': 'Europe/Berlin',
}
STATUS = {
    'github': ('GitHub', 'https://www.githubstatus.com', 'GitHub'),
    'discord': ('Discord', 'https://discordstatus.com', 'Discord'),
    'cloudflare': ('Cloudflare', 'https://www.cloudflarestatus.com', 'Cloudflare Status'),
}
INDICATORS = {'none': '정상 운영', 'minor': '일부 성능 저하', 'major': '일부 장애',
              'critical': '중대 장애', 'maintenance': '점검 중'}
VERSION = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._+/-]{0,79}')
NAME = r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,79}'
REPO = re.compile(rf'(?:(?:GitHub)\s+)?({NAME}/{NAME})\s+(?:최신\s*(?:릴리스|릴리즈|버전)|latest\s+release)', re.I)
PYPI = re.compile(rf'PyPI\s+({NAME})\s+(?:최신\s*버전|latest)', re.I)
NPM = re.compile(rf'npm\s+((?:@{NAME}/)?{NAME})\s+(?:최신\s*버전|latest)', re.I)
UNIT = re.compile(r'(\d{1,9}(?:\.\d{1,3})?)\s*(ml|l|kg|g|개)[에이]?\s+(\d{1,3}(?:,\d{3}){1,2}|\d{1,9})\s*원이면\s*(100\s*(?:ml|g)|1\s*개)당\s*(?:얼마(?:야|니)?|가격)', re.I)
DATE = re.compile(r'(?:(\d{4})[-./](\d{1,2})[-./](\d{1,2})|(어제|오늘|내일|모레))\s*(?:무슨\s*)?요일(?:이야|이니)?')
RELATIVE_DAYS = {'어제': -1, '오늘': 0, '내일': 1, '모레': 2}
CLOCK = re.compile(r'(' + '|'.join(ZONES) + r')(?:은|는)?\s*(?:지금\s*몇\s*시(?:야|니)?|현재\s*(?:현지\s*)?시각)')
SERVICE = re.compile(r'(GitHub|Discord|Cloudflare)\s*(?:장애\s*(?:현황|있어)?|먹통이야|서비스\s*상태)', re.I)
HEADLINES = re.compile(r'([\w 가-힣&+.-]{2,48}?)\s+(오늘|최근|최신)\s*(?:헤드라인|뉴스\s*(?:제목|목록))')
SOURCE_TAIL = re.compile(r'\s*(?:출처(?:도|까지)?\s*(?:같이|포함|알려줘|줘)?|링크(?:도|까지)?\s*(?:같이|포함|알려줘|줘)?)$')
FORMAT_TAIL = re.compile(r'[,\s]+(?:JSON|CSV|표)(?:으로|로|만)(?:\s*(?:줘|알려줘))?$', re.I)
OPENROUTER = re.compile(rf'OpenRouter\s+({NAME}/{NAME}(?::free)?)\s+(?:API\s+)?(?:가격|요금|단가)(?:[은이]|\s+얼마(?:야|니)?)?', re.I)
OPENROUTER_TTL = 60
DECISIONS_CATALOG = 'https://openrouter.ai/api/v1/models?output_modalities=decisions'
DECISIONS_SOURCE = 'https://openrouter.ai/models?categories=decisions'
MODEL_ID = re.compile(rf'~?{NAME}/{NAME}(?::[a-zA-Z0-9_-]{{1,32}})?')
DECISIONS_MODEL = re.compile(r'(?<![a-z0-9])decisions?(?![a-z0-9])', re.I)
DECISIONS_FACT = re.compile(r'모델|가격|요금|단가|가성비|버전|순위|\b(?:models?|price|pricing|ranking)\b', re.I)
OPENROUTER_NAME = re.compile(r'(?<![a-z0-9])open\s*router(?![a-z0-9])|오픈\s*라우터', re.I)
RATE = re.compile(r'\d{1,3}(?:\.\d{1,16})?')
_model_prices = OrderedDict()
_price_requests = {}


@dataclass(frozen=True)
class Fact:
    data: dict
    reply: str | None
    lookup: dict | None = None


def exact_amount(amount, unit, price, requested):
    size = Decimal(amount)
    if unit in {'l', 'kg'}:
        size *= 1000
    base = {'l': 'ml', 'kg': 'g'}.get(unit, unit)
    expected = '1개' if base == '개' else '100' + base
    if not size or requested.replace(' ', '') != expected:
        return None
    result = Decimal(price.replace(',', '')) * (1 if base == '개' else 100) / size
    rounded = result.quantize(Decimal('0.01'))
    number = f'{rounded:,.2f}'.rstrip('0').rstrip('.')
    approximation = '약 ' if rounded != result else ''
    return {'basis': expected, 'krw': str(rounded), 'rounded': bool(approximation)}, f'{expected}당 {approximation}{number}원이다냐.'


def public_request(text):
    """Return only fields supported by exact public schemas."""
    for kind, pattern in [('github', REPO), ('pypi', PYPI), ('npm', NPM),
                          ('service', SERVICE), ('headlines', HEADLINES), ('mlb_scoreboard', mlb_scoreboard.REQUEST),
                          ('openrouter', OPENROUTER)]:
        match = pattern.fullmatch(text)
        if match:
            return kind, match.groups()
    return None


async def get_json(url, *, max_bytes=MAX_JSON, timeout=DEADLINE):
    import aiohttp

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout),
                trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                headers={'Accept': 'application/json', 'User-Agent': 'Yaniko-Bot-public-lookup'}) as session:
            async with session.get(url, allow_redirects=False) as response:
                if response.status != 200 or response.content_type != 'application/json':
                    return None
                body = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        return None
                value = json.loads(body)
                return value if isinstance(value, dict) else None
    except aiohttp.ClientError:
        return None


async def openrouter_price(name):
    """Share only successful, exact public catalog prices across concurrent turns."""
    async def fetch():
        try:
            value = await get_json('https://openrouter.ai/api/v1/model/' + quote(name, safe='/:'))
            data = value.get('data') if value else None
            prices = data.get('pricing') if isinstance(data, dict) and data.get('id') == name else None
            if not isinstance(prices, dict):
                return None
            rates = (prices.get('prompt'), prices.get('completion'))
            if not all(isinstance(rate, str) and RATE.fullmatch(rate)
                       for rate in rates):
                return None
            result = tuple(format((Decimal(rate) * 1_000_000).normalize(), 'f') for rate in rates)
            observed = datetime.now(KST)
            _model_prices[name] = (asyncio.get_running_loop().time() + OPENROUTER_TTL, observed, result)
            _model_prices.move_to_end(name)
            if len(_model_prices) > 64:
                _model_prices.popitem(last=False)
            return observed, result
        finally:
            _price_requests.pop(name, None)

    cached = _model_prices.get(name)
    if cached and cached[0] > asyncio.get_running_loop().time():
        return cached[1:]
    task = _price_requests.get(name)
    if task is None:
        task = _price_requests[name] = asyncio.create_task(fetch())
    return await asyncio.shield(task)


def decisions_catalog_fact(value, observed):
    rows = value.get('data') if isinstance(value, dict) else None
    if not isinstance(rows, list) or not 1 <= len(rows) <= 128:
        return None
    models = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        identifier, version = row.get('id'), row.get('canonical_slug')
        architecture, pricing, created = row.get('architecture'), row.get('pricing'), row.get('created')
        if (not isinstance(identifier, str) or not MODEL_ID.fullmatch(identifier) or identifier in seen
                or not isinstance(version, str) or not MODEL_ID.fullmatch(version)
                or not isinstance(architecture, dict) or architecture.get('output_modalities') != ['decisions']
                or not isinstance(pricing, dict) or not {'prompt', 'completion'} <= pricing.keys()
                or not 2 <= len(pricing) <= 12 or type(created) is not int
                or not 1_700_000_000 <= created <= int(observed.timestamp()) + 300):
            return None
        if any(not re.fullmatch(r'[a-z_]{1,32}', key) or not isinstance(rate, str) or not RATE.fullmatch(rate)
               for key, rate in pricing.items()):
            return None
        seen.add(identifier)
        listing = datetime.fromtimestamp(created, KST).date().isoformat()
        prompt, completion = (format((Decimal(pricing[key]) * 1_000_000).normalize(), 'f')
                              for key in ('prompt', 'completion'))
        extra = {key: rate for key, rate in pricing.items()
                 if key not in ('prompt', 'completion') and Decimal(rate)}
        benchmarks = row.get('benchmarks')
        analysis = benchmarks.get('artificial_analysis') if isinstance(benchmarks, dict) else None
        score = analysis.get('decision_index') if isinstance(analysis, dict) else None
        if type(score) not in (float, int) or not math.isfinite(score) or not 0 <= score <= 100:
            score = None
        models.append([identifier, version, listing, prompt, completion, extra, score])
    return Fact({'kind': 'openrouter_decisions', 'source': DECISIONS_CATALOG,
                 'catalog_page': DECISIONS_SOURCE, 'checked_at': observed.isoformat(timespec='seconds'),
                 'count': len(models),
                 'columns': ['id', 'canonical_slug', 'catalog_listed_day_kst', 'input_usd_per_million',
                             'output_usd_per_million', 'additional_catalog_pricing_raw', 'aa_decision_index'],
                 'models': models}, None)


def version_fact(kind, name, value):
    if kind == 'github':
        page = value.get('html_url')
        tag = value.get('tag_name')
        if not isinstance(tag, str) or not VERSION.fullmatch(tag):
            return None
        parsed = urlsplit(page) if isinstance(page, str) else None
        prefix = f'/{name}/releases/tag/'
        path = unquote(parsed.path) if parsed else ''
        if (not parsed or parsed.scheme != 'https' or parsed.netloc != 'github.com'
                or path[:len(prefix)].casefold() != prefix.casefold() or path[len(prefix):] != tag
                or parsed.query or parsed.fragment
                or value.get('draft') is not False or value.get('prerelease') is not False):
            return None
        stamp = datetime.fromisoformat(value['published_at'])
        if stamp.tzinfo is None or not datetime(2008, 1, 1, tzinfo=timezone.utc) <= stamp <= datetime.now(timezone.utc) + timedelta(minutes=5):
            return None
        day = stamp.astimezone(KST).date().isoformat()
        return ({'source': page, 'repository': name, 'tag': tag, 'published_at': stamp.isoformat()},
                f'`{name}`의 최신 정식 릴리스는 `{tag}`이다냐. 공개일은 한국 시각 기준 {day}이다냐.')
    info = value.get('info') if kind == 'pypi' else value
    if not isinstance(info, dict) or not isinstance(info.get('name'), str):
        return None
    if kind == 'pypi':
        if re.sub(r'[-_.]+', '-', info['name']).casefold() != re.sub(r'[-_.]+', '-', name).casefold():
            return None
        files = value.get('urls')
        # PyPI can retain project metadata after release files are deleted or yanked.
        if not isinstance(files, list) or not any(isinstance(file, dict) and file.get('yanked') is False for file in files):
            return None
        source, label = f'https://pypi.org/project/{quote(name)}/', 'PyPI의 현재 등록 버전'
    else:
        if info['name'] != name:
            return None
        source, label = f'https://www.npmjs.com/package/{quote(name, safe="@/")}', 'npm의 latest 태그'
    version = info.get('version')
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        return None
    return {'source': source, 'package': name, 'version': version, 'registry': kind}, f'`{name}`의 {label}는 `{version}`이다냐.'


async def public_fact(kind, args, now):
    if kind == 'mlb_scoreboard':
        return await mlb_scoreboard.lookup(*args, now=now, get_json=get_json)
    name = args[0]
    if kind == 'openrouter':
        price = await openrouter_price(name)
        if price is None:
            return None
        observed, (prompt, completion) = price
        source = 'https://openrouter.ai/' + quote(name, safe='/:')
        return ({'source': source, 'model': name, 'input_usd_per_million': prompt,
                 'output_usd_per_million': completion, 'checked_at': observed.isoformat(timespec='seconds')},
                f'{observed:%m-%d %H:%M} KST에 확인한 OpenRouter 카탈로그 기준 `{name}`은 '
                f'100만 토큰당 입력 ${prompt}, 출력 ${completion}이다냐. 실제 요금은 제공 경로에 따라 달라질 수 있다냐.')
    if kind == 'pypi':
        name = re.sub(r'[-_.]+', '-', name).lower()
    if kind == 'headlines':
        period = args[1]
        if re.search(r'(?:^|\s)(?:내|제|우리|사내|비공개)(?:\s|$)', name):
            return None
        result = await search_news(name)
        items = [row for row in result.get('items', ())
                 if datetime.fromisoformat(row['date']).astimezone(KST).date() == now.astimezone(KST).date()
                 or period != '오늘']
        if not items:
            return None
        lines = [f"{row['title']} · {row['source']} · {datetime.fromisoformat(row['date']).astimezone(KST):%m-%d %H:%M}"
                 for row in items]
        scope = '오늘' if period == '오늘' else '최근 7일'
        return ({'source': 'Google News RSS', 'scope': scope, 'items': items},
                f'{scope} 헤드라인이다냐. 시각은 RSS 표기 기준 한국 시각이다냐.\n\n' + '\n'.join('- ' + line for line in lines))
    if kind == 'service':
        label, source, page_name = STATUS[name.casefold()]
        value = await get_json(source + '/api/v2/status.json')
        if value is None or not isinstance(value.get('page'), dict) or not isinstance(value.get('status'), dict):
            return None
        indicator = value['status'].get('indicator')
        if value['page'].get('name') != page_name or indicator not in INDICATORS:
            return None
        observed = datetime.now(KST)
        return ({'source': source, 'service': label, 'indicator': indicator, 'checked_at': observed.isoformat(timespec='seconds')},
                f'{observed:%m-%d %H:%M} 한국 시각 기준 {label} 공식 상태 페이지는 전체 상태를 {INDICATORS[indicator]}로 표시한다냐.')
    path = {'github': f'https://api.github.com/repos/{quote(name, safe="/")}/releases/latest',
            'pypi': f'https://pypi.org/pypi/{quote(name)}/json',
            'npm': f'https://registry.npmjs.org/{quote(name, safe="@")}/latest'}[kind]
    value = await get_json(path)
    return version_fact(kind, name, value) if value is not None else None


def decisions_comparison(data, query='', *, plan=None):
    rows = data['models'] if data else []
    if plan is None:
        labels = {row[0]: [row[0], row[1], row[0].partition('/')[2]] for row in rows}
        identifiers = model_catalog.preserve_requested_ids(
            query, model_catalog.select_models(query, labels), labels)
        if not identifiers and len(rows) <= model_catalog.MAX_MODELS:
            identifiers = list(labels)
        if len(identifiers) < 2:
            return None
        plan = {'models': identifiers[:model_catalog.MAX_MODELS], 'sources': [DECISIONS_CATALOG],
                'router_ids': {}, 'providers': [], 'benchmark': True, 'design': False,
                'metric': 'decision_index'}
    selected = {row[0]: row for row in rows}
    evidence = []
    for identifier in plan['models']:
        item = {'matched_id': identifier}
        if identifier in selected:
            _, version, listed, prompt, completion, extra, score = selected[identifier]
            item['openrouter'] = {
                'source': 'https://openrouter.ai/' + identifier,
                'catalog_version': version,
                'catalog_listed_day_kst': listed,
                'usd_per_million_tokens': {'prompt': prompt, 'completion': completion},
                'other_pricing_as_published': extra,
                'artificial_analysis': {} if score is None else {'decision_index': score}}
        evidence.append(item)
    return {'kind': 'model_catalog', 'models': evidence,
            'catalogs': {DECISIONS_CATALOG: data['checked_at']} if data else {},
            'unavailable_catalogs': [] if data else [DECISIONS_CATALOG],
            'benchmark_methodology': model_catalog.AA_METHODOLOGY, 'research_plan': plan}


async def refresh_comparison(plan):
    async with asyncio.timeout(model_catalog.CATALOG_SECONDS + 1):
        if plan.get('sources') == [DECISIONS_CATALOG]:
            if not model_catalog.valid_plan(plan, allowed_sources=(DECISIONS_CATALOG,)):
                raise ValueError('invalid Decisions lookup plan')
            fact = decisions_catalog_fact(await get_json(DECISIONS_CATALOG), datetime.now(KST))
            return decisions_comparison(fact.data if fact else None, plan=plan)
        return await model_catalog.lookup('', get_json, plan=plan)

PUBLIC_LOOKUP = {
    'github': '{} 최신 릴리스', 'pypi': 'PyPI {} 최신 버전',
    'npm': 'npm {} 최신 버전', 'service': '{} 서비스 상태',
    'openrouter': 'OpenRouter {} 가격',
}


def adapt_voice(text, persona='yaniko'):
    """Preserve Yaniko's 냐 endings by default; adapt direct replies for Dafeiyu."""
    if persona != 'dafeiyu' or not text:
        return text
    replacements = (
        ('달라질 수 있다냐.', '달라질 수 있어요.'),
        ('표시한다냐.', '표시해요.'),
        ('없다냐.', '없어요.'),
        ('이다냐.', '이에요.'),
        ('다냐.', '예요.'),
    )
    for old, new in replacements:
        text = text.replace(old, new)
    return text


def public_note(request, data, display, now):
    if not request or not data.get('source'):
        return None
    from discord_features import public_snapshot
    kind, args = request
    if kind not in PUBLIC_LOOKUP and kind not in ('mlb_scoreboard', 'headlines'):
        return None
    subject = (data.get('package') or data.get('model') or data.get('service') or
               ('MLB 경기' if kind == 'mlb_scoreboard' else '공개 헤드라인'))
    plan = {'kind': 'public_fact', 'type': kind, 'label': subject}
    if kind in PUBLIC_LOOKUP:
        plan['key'] = args[0].casefold() if kind == 'service' else subject
    elif kind == 'mlb_scoreboard':
        plan.update(day=data['date_kst'], category=data['kind'])
    elif data.get('items'):
        plan['first_source'] = data['items'][0]['url']
    if model_catalog.https_source(data['source']) and data['source'] not in display:
        display += f"\n[출처]({data['source']})"
    return public_snapshot(plan, data, display, now)


async def refresh_public_note(plan, now):
    kind, key = plan.get('type'), plan.get('key')
    if kind == 'mlb_scoreboard':
        day, category = plan.get('day', ''), plan.get('category')
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day) or category not in ('결과', '일정'):
            return None
        async with asyncio.timeout(DEADLINE + 1):
            request = (kind, (day, None, category))
            result = await public_fact(*request, now)
        return public_note(request, *result, now) if result else None
    template = PUBLIC_LOOKUP.get(kind)
    if not template or not isinstance(key, str) or len(key) > 200:
        return None
    request = public_request(template.format(key))
    if not request or request[0] != kind:
        return None
    async with asyncio.timeout(DEADLINE + 1):
        result = await public_fact(*request, now)
    return public_note(request, *result, now) if result else None


async def lookup(query, now, *, direct_allowed, persona='yaniko'):
    if len(query) > 180 or re.search(r'[\n\r<>]|https?://', query, re.I):
        return None
    text = normalize(query).rstrip(' ?!.')
    want_sources = SOURCE_TAIL.search(text) is not None
    text = SOURCE_TAIL.sub('', text).rstrip(' ,?!.')
    exact_format = FORMAT_TAIL.search(text) is not None
    text = FORMAT_TAIL.sub('', text).rstrip(' ,')
    text = re.sub(r'\s+(?:좀\s+)?(?:알려\s*줘|알려\s*주세요|조회해\s*줘)$', '', text)
    direct_allowed = direct_allowed and not exact_format
    if OPENROUTER_NAME.search(text) and DECISIONS_MODEL.search(text) and DECISIONS_FACT.search(text):
        try:
            async with asyncio.timeout(DEADLINE):
                fact = decisions_catalog_fact(await get_json(DECISIONS_CATALOG), datetime.now(KST))
                if fact and (comparison := decisions_comparison(fact.data, text)):
                    return Fact({**fact.data, 'research_observations': comparison}, None)
                return fact
        except (OSError, ValueError, TypeError, ArithmeticError):
            return None
    request = None
    match = DATE.fullmatch(text)
    if match:
        try:
            day = (date(int(match[1]), int(match[2]), int(match[3])) if match[1]
                   else now.astimezone(KST).date() + timedelta(days=RELATIVE_DAYS[match[4]]))
        except ValueError:
            return None
        weekday = WEEKDAYS[day.weekday()] + '요일'
        result = {'date': day.isoformat(), 'weekday': weekday, 'zone': 'Asia/Seoul'}, f'{day.isoformat()}은 {weekday}이다냐.'
    elif match := CLOCK.fullmatch(text):
        zone = ZONES[match[1]]
        local = now.astimezone(ZoneInfo(zone))
        result = ({'zone': zone, 'time': local.isoformat(timespec='seconds')},
                  f'{match[1]}는 {local:%Y-%m-%d %H:%M} (UTC{local:%z})이다냐.')
    elif match := UNIT.fullmatch(text):
        result = exact_amount(match[1], match[2].lower(), match[3], match[4].lower())
    elif request := public_request(text):
        try:
            async with asyncio.timeout(DEADLINE):
                result = await public_fact(*request, now)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            return None
    elif model_catalog.interested(text):
        try:
            async with asyncio.timeout(model_catalog.CATALOG_SECONDS + 1):
                data = await model_catalog.lookup(text, get_json)
                return Fact(data, None) if data else None
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            return None
    else:
        return None
    if result is None:
        return None
    data, reply = result
    reply = adapt_voice(reply, persona)
    if want_sources and 'items' in data:
        reply += '\n\n' + ' · '.join(f"[기사 {i}]({row['url']})" for i, row in enumerate(data['items'], 1))
    elif want_sources and 'source' in data:
        reply += f"\n\n[출처]({data['source']})"
    return Fact(data, reply if direct_allowed else None, public_note(request, data, reply, now))
