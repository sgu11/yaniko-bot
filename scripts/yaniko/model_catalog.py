"""Value-free request matching and bounded public model-catalog evidence."""
import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import math
import re
from urllib.parse import urlsplit

OPENROUTER = 'https://openrouter.ai/api/v1/models?output_modalities=all'
MODELS_DEV = 'https://models.dev/catalog.json?type=all'
AA_METHODOLOGY = 'https://artificialanalysis.ai/methodology/intelligence-benchmarking'
CATALOG_LIMIT = {OPENROUTER: 3 * 1024**2, MODELS_DEV: 10 * 1024**2}
CATALOG_SECONDS = 6
CATALOG_TTL = 120
MAX_MODELS = 5
MAX_OFFERS = 8
MODEL_ID = re.compile(r'~?[a-z0-9][a-z0-9._-]{0,79}/[a-z0-9][a-z0-9._-]{0,95}(?::[a-z0-9_-]{1,32})?', re.I)
PROVIDER_ID = re.compile(r'^[a-z0-9][a-z0-9._-]{0,63}$')
DEV = re.compile(r'(?<![a-z0-9])models\.dev(?![a-z0-9])|모델스닷데브', re.I)
ROUTER = re.compile(r'(?<![a-z0-9])open\s*router(?![a-z0-9])|오픈\s*라우터', re.I)
BENCH = re.compile(r'(?<![a-z0-9])AA(?![a-z0-9])|artificial\s+analysis|design\s+arena|벤치마크|벤치\s*점수|'
                   r'(?:지능|코딩|에이전트|의사결정)\s*지수|\b(?:intelligence|coding|agentic|decision)\s+index\b', re.I)
MODEL_WORD = re.compile(r'(?<![a-z0-9])(?:gpt|gemini|claude|deepseek|qwen|kimi|minimax|muse|grok|llama|mistral|decider|jev|glm|zhipu|z\.ai|sonnet|opus|haiku|o3|o4)(?![a-z])|모델', re.I)
MODEL_FACT = re.compile(r'가격|단가|요금|비용|스펙|사양|모델\s*정보|지원|컨텍스트|릴리스|출시|버전|가성비|벤치마크|price|context', re.I)
LEADERBOARD = re.compile(r'순위|상위|최고|랭킹|리더보드|top\s*\d|leaderboard', re.I)
AA_METRICS = {
    'intelligence_index': r'지능|intelligence',
    'coding_index': r'코딩|coding',
    'agentic_index': r'에이전트|agentic',
    'decision_index': r'의사결정|decisions?',
    'finance_and_accounting_index': r'금융|회계|finance|accounting',
    'strategy_and_ops_index': r'전략|운영|strategy|operations',
    'legal_index': r'법률|legal',
    'healthcare_and_medical_index': r'의료|medical|healthcare',
    'engineering_index': r'공학|engineering',
    'economics_index': r'경제|economics',
    'cyber_index': r'사이버|cyber',
    'openness_index': r'개방성|openness',
    'multilingual_index': r'다국어|multilingual',
}
_rates = re.compile(r'\d{1,5}(?:\.\d{1,18})?')
_cache = {}
_inflight = {}


def interested(text):
    return bool(DEV.search(text) or ROUTER.search(text) or BENCH.search(text)
                or MODEL_FACT.search(text) and MODEL_WORD.search(text))


def terms(text):
    return tuple(re.findall(r'[a-z0-9]+', text.casefold()))


def select_models(text, labels):
    """Match whole registered names or IDs. Prefer longer matching spans."""
    words = terms(text)
    explicit = []
    for match in MODEL_ID.finditer(text):
        start = len(terms(text[:match.start()]))
        explicit.append((start, start + len(terms(match[0]))))
    by_span = {}
    for identifier, names in labels.items():
        for name in names:
            if not isinstance(name, str) or len(name) > 200:
                continue
            phrase = terms(name)
            if not phrase or len(phrase) > len(words):
                continue
            for start in range(len(words) - len(phrase) + 1):
                end = start + len(phrase)
                if any(start < right and end > left and (start, end) != (left, right)
                       for left, right in explicit):
                    continue
                if words[start:end] == phrase:
                    by_span.setdefault((start, end), set()).add(identifier)
    spans = []
    selected = []
    for start, end in sorted(by_span, key=lambda span: (span[0], span[0] - span[1])):
        if any(start < right and end > left for left, right in spans):
            continue
        spans.append((start, end))
        choices = by_span[(start, end)]
        if len(choices) == 1:
            name = next(iter(choices))
            if name not in selected:
                selected.append(name)
    return selected


def catalog_identity(router, dev):
    """Link punctuation-only ID differences when the published names also agree."""
    dev_ids = {}
    router_ids = {}
    for identifier in dev:
        dev_ids.setdefault(terms(identifier), []).append(identifier)
    for identifier in router:
        if ':' not in identifier and not identifier.startswith('~'):
            router_ids.setdefault(terms(identifier), []).append(identifier)
    aliases = {}
    for words, source_ids in router_ids.items():
        candidates = dev_ids.get(words, [])
        if len(source_ids) != 1 or len(candidates) != 1:
            continue
        origin, candidate = source_ids[0], candidates[0]
        if origin == candidate or candidate in router:
            continue
        row = mapping(dev[candidate])
        dev_name = row.get('name')
        router_name = str(router[origin].get('name', '')).partition(': ')[2]
        if row.get('id') == candidate and isinstance(dev_name, str) and terms(router_name) == terms(dev_name):
            aliases[origin] = candidate
    return aliases


def mapping(value):
    return value if isinstance(value, dict) else {}


def finite(value, maximum):
    return type(value) in (float, int) and 0 <= value <= maximum and math.isfinite(value)


def day(value):
    if isinstance(value, str) and re.fullmatch(r'\d{4}-\d{2}(?:-\d{2})?', value):
        return value
    return None


def https_source(value):
    if not isinstance(value, str) or len(value) > 500 or any(c.isspace() for c in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme == 'https' and url.hostname and url.username is None and url.password is None:
            return value
    except ValueError:
        pass
    return None


def metadata(row, limits, modalities):
    value = {
        'name': row.get('name') if isinstance(row.get('name'), str) and len(row['name']) <= 100 else None,
        'release_date': day(row.get('release_date')), 'updated_date': day(row.get('last_updated')),
        'knowledge_cutoff': day(row.get('knowledge_cutoff', row.get('knowledge'))),
        'limits': {key: n for key, n in mapping(limits).items() if key in ('context', 'input', 'output')
                   and type(n) is int and 0 < n <= 100_000_000},
        'modalities': {key: vals for key, vals in modalities.items() if isinstance(vals, list) and len(vals) <= 12
                       and all(isinstance(x, str) and re.fullmatch(r'[a-z0-9_/-]{1,32}', x) for x in vals)},
    }
    value.update({k: row[k] for k in ('reasoning', 'tool_call', 'structured_output', 'open_weights')
                  if type(row.get(k)) is bool})
    return {k: v for k, v in value.items() if v is not None and v != {}}


def router_record(identifier, row, *, wants_design):
    architecture = mapping(row.get('architecture'))
    limits = {'context': row.get('context_length'),
              'output': mapping(row.get('top_provider')).get('max_completion_tokens')}
    item = metadata(row, limits, {key: architecture.get(key + '_modalities') for key in ('input', 'output')})
    item['listing_id'] = identifier
    item['source'] = 'https://openrouter.ai/' + identifier
    version = row.get('canonical_slug')
    if isinstance(version, str) and MODEL_ID.fullmatch(version):
        item['catalog_version'] = version
    created = row.get('created')
    if type(created) is int and 1_500_000_000 <= created <= int(datetime.now(timezone.utc).timestamp()) + 300:
        item['catalog_listed_day_utc'] = datetime.fromtimestamp(created, timezone.utc).date().isoformat()
    pricing = {key: value for key, value in mapping(row.get('pricing')).items()
               if re.fullmatch(r'[a-z_]{1,32}', key) and isinstance(value, str) and _rates.fullmatch(value)}
    token_keys = ('prompt', 'completion', 'input_cache_read', 'input_cache_write')
    item['usd_per_million_tokens'] = {key: format((Decimal(pricing[key]) * 1_000_000).normalize(), 'f')
                                      for key in token_keys if key in pricing}
    item['other_pricing_as_published'] = {key: val for key, val in pricing.items()
                                         if key not in token_keys and Decimal(val)}
    bench = mapping(row.get('benchmarks'))
    item['artificial_analysis'] = {k: v for k, v in mapping(bench.get('artificial_analysis')).items()
                                   if k in AA_METRICS and finite(v, 100)}
    arena = bench.get('design_arena')
    if wants_design and isinstance(arena, list):
        item['design_arena'] = [
            {k: entry[k] for k in ('arena', 'category', 'elo')}
            for entry in arena[:16] if isinstance(entry, dict) and finite(entry.get('elo'), 10_000)
            and all(isinstance(entry.get(k), str) and re.fullmatch(r'[\w-]{1,40}', entry[k])
                    for k in ('arena', 'category'))]
    return item


def reported_benchmarks(model, query):
    raw = model.get('benchmarks')
    if not isinstance(raw, list):
        return []
    rows = []
    for row in raw[:60]:
        if not isinstance(row, dict):
            continue
        name, metric, score = row.get('name'), row.get('metric'), row.get('score')
        source = https_source(row.get('source'))
        if not (isinstance(name, str) and 0 < len(name) <= 80 and isinstance(metric, str)
                and 0 < len(metric) <= 48 and finite(score, 1_000_000) and source):
            continue
        item = {'name': name, 'metric': metric, 'value': score, 'source': source}
        item.update({k: row[k] for k in ('version', 'variant', 'dataset', 'date')
                     if isinstance(row.get(k), str) and len(row[k]) <= 100})
        rows.append(item)
    question = ' ' + ' '.join(terms(query)) + ' '
    rows.sort(key=lambda row: (' ' + ' '.join(terms(row['name'])) + ' ') not in question)
    return rows[:6]


def provider_rate(model):
    cost = mapping(model.get('cost'))
    keys = ('input', 'output', 'cache_read', 'cache_write', 'reasoning', 'input_audio', 'output_audio')
    base = {key: cost[key] for key in keys if finite(cost.get(key), 1_000_000)}
    tiers = []
    if isinstance(cost.get('tiers'), list):
        for row in cost['tiers'][:8]:
            tier = mapping(mapping(row).get('tier'))
            if tier.get('type') == 'context' and type(tier.get('size')) is int and 0 < tier['size'] <= 100_000_000:
                tiers.append({'context_from': tier['size'],
                              **{k: row[k] for k in keys if finite(row.get(k), 1_000_000)}})
    return base, tiers


def provider_offers(identifier, providers, query_words, limit):
    offers = []
    for provider, value in providers.items():
        if not PROVIDER_ID.fullmatch(provider):
            continue
        provider_rows = mapping(mapping(value).get('models'))
        for key, model in provider_rows.items():
            if (not re.fullmatch(r'[A-Za-z0-9_./:~-]{1,180}', key) or not isinstance(model, dict)
                    or model.get('id') != key or model.get('canonical_model_id') != identifier):
                continue
            base, tiers = provider_rate(model)
            if not (base or tiers):
                continue
            named = (' ' + ' '.join(terms(provider)) + ' ') in query_words
            priority = 0 if named else 1 if provider in (identifier.split('/')[0], 'openrouter') else 2
            status = model.get('status')
            offer = {'provider': provider, 'model_id': key, 'usd_per_million_tokens': base}
            if status in ('alpha', 'beta', 'deprecated'):
                offer['status'] = status
            if tiers:
                offer['context_price_tiers'] = tiers
            offers.append((priority, provider, key, offer))
    offers.sort(key=lambda row: row[:3])
    return len(offers), [row[3] for row in offers[:limit]]


def catalog_rows(url, value):
    if url == MODELS_DEV:
        models, providers = mapping(value.get('models')), mapping(value.get('providers'))
        if models and providers:
            return (models, providers)
        return None
    rows, count, links = value.get('data'), value.get('total_count'), mapping(value.get('links'))
    if not (isinstance(rows, list) and 0 < len(rows) <= 5000 and type(count) is int
            and len(rows) == count and not links.get('next')):
        return None
    selected = {row['id']: row for row in rows if isinstance(row, dict) and isinstance(row.get('id'), str)
                and MODEL_ID.fullmatch(row['id'])}
    return selected or None


async def cached_catalog(url, get_json):
    async def fetch():
        try:
            value = await get_json(url, max_bytes=CATALOG_LIMIT[url], timeout=CATALOG_SECONDS)
            rows = catalog_rows(url, value) if isinstance(value, dict) else None
            if rows:
                result = datetime.now(timezone.utc).isoformat(timespec='seconds'), rows
                _cache[url] = asyncio.get_running_loop().time() + CATALOG_TTL, result
                return result
        except (OSError, ValueError, TypeError, ArithmeticError):
            return None
        finally:
            _inflight.pop(url, None)
        return None

    cached = _cache.get(url)
    if cached and cached[0] > asyncio.get_running_loop().time():
        return cached[1]
    if url not in _inflight:
        _inflight[url] = asyncio.create_task(fetch())
    return await asyncio.shield(_inflight[url])


def preserve_requested_ids(query, identifiers, labels):
    """Keep explicitly requested catalog IDs when only some models are present."""
    if not identifiers:
        return identifiers
    covered = {name.casefold() for key in identifiers for name in labels[key] if isinstance(name, str)}
    publishers = {key.casefold().split('/', 1)[0] for key in labels}
    missing = (match[0].casefold() for match in MODEL_ID.finditer(query))
    unmatched = (key for key in missing if key not in covered
                 and (key.split('/', 1)[0] in publishers or MODEL_WORD.search(key)))
    return list(dict.fromkeys([*identifiers, *unmatched]))


def valid_plan(plan, *, allowed_sources=CATALOG_LIMIT):
    if not isinstance(plan, dict):
        return False
    models, sources, router_ids, providers = (plan.get(key) for key in ('models', 'sources', 'router_ids', 'providers'))
    return (isinstance(models, list) and 2 <= len(models) <= MAX_MODELS
            and all(isinstance(value, str) and MODEL_ID.fullmatch(value) for value in models)
            and len(set(models)) == len(models)
            and isinstance(sources, list) and 1 <= len(sources) <= len(allowed_sources)
            and all(isinstance(source, str) and source in allowed_sources for source in sources)
            and len(set(sources)) == len(sources)
            and isinstance(router_ids, dict)
            and all(key in models and isinstance(value, str) and MODEL_ID.fullmatch(value)
                    for key, value in router_ids.items())
            and isinstance(providers, list) and len(providers) <= MAX_OFFERS
            and all(isinstance(name, str) and PROVIDER_ID.fullmatch(name) for name in providers)
            and all(type(plan.get(key)) is bool for key in ('benchmark', 'design'))
            and (plan.get('metric') is None or isinstance(plan['metric'], str) and plan['metric'] in AA_METRICS))


async def lookup(query, get_json, *, plan=None):
    if plan is None and not interested(query):
        return None
    wants_dev, wants_router, wants_bench = bool(DEV.search(query)), bool(ROUTER.search(query)), bool(BENCH.search(query))
    wants_design = bool(re.search(r'design\s+arena|벤치마크', query, re.I))
    use_dev = wants_dev or not wants_router
    use_router = wants_router or wants_bench or not wants_dev
    sources = [url for url, use in ((OPENROUTER, use_router), (MODELS_DEV, use_dev)) if use]
    if plan is not None:
        if not valid_plan(plan):
            raise ValueError('invalid comparison lookup plan')
        sources = plan['sources']
        wants_bench, wants_design = plan['benchmark'], plan['design']
    results = dict(zip(sources, await asyncio.gather(*(cached_catalog(url, get_json) for url in sources))))
    router = results[OPENROUTER][1] if results.get(OPENROUTER) else {}
    dev, providers = results[MODELS_DEV][1] if results.get(MODELS_DEV) else ({}, {})
    labels = {}
    for identifier, row in dev.items():
        if MODEL_ID.fullmatch(identifier) and isinstance(row, dict) and row.get('id') == identifier:
            labels[identifier] = [identifier, row.get('name')]
    aliases = catalog_identity(router, dev)
    listings = {}
    for identifier, row in router.items():
        version = row.get('canonical_slug')
        names = [identifier]
        if ':' not in identifier and not identifier.startswith('~'):
            names += [version, row.get('name'), str(row.get('name', '')).partition(': ')[2]]
        group = aliases.get(identifier, identifier)
        listings[group] = identifier
        labels.setdefault(group, []).extend(names)
    identifiers = select_models(query, labels) if plan is None else plan['models']
    metric = next((key for key, pattern in AA_METRICS.items() if re.search(pattern, query, re.I)), None)
    leaderboard = None
    if not identifiers and router and wants_bench and LEADERBOARD.search(query) and not re.search(r'design\s+arena', query, re.I):
        metric = metric or 'intelligence_index'
        leaders = []
        for identifier, row in router.items():
            if ':' in identifier or identifier.startswith('~'):
                continue
            aa = mapping(mapping(row.get('benchmarks')).get('artificial_analysis'))
            if finite(aa.get(metric), 100):
                leaders.append((aa[metric], aliases.get(identifier, identifier)))
        leaders.sort(key=lambda entry: (-entry[0], entry[1]))
        identifiers = [identifier for _, identifier in leaders[:MAX_MODELS]]
        leaderboard = {'metric': metric, 'eligible_model_count': len(leaders), 'scope': 'OpenRouter catalog'}
    if not identifiers:
        return None
    if plan is None and leaderboard is None:
        identifiers = preserve_requested_ids(query, identifiers, labels)
    query_words = ' ' + ' '.join(terms(query)) + ' '
    if plan is None:
        named = [p for p in providers if PROVIDER_ID.fullmatch(p)
                 and (' ' + ' '.join(terms(p)) + ' ') in query_words][:MAX_OFFERS]
    else:
        named = plan['providers']
        query_words = ' ' + ' '.join(' '.join(terms(p)) for p in named) + ' '
    evidence = []
    offer_limit = min(MAX_OFFERS, 16 // min(MAX_MODELS, len(identifiers)))
    for identifier in identifiers[:MAX_MODELS]:
        item = {'matched_id': identifier}
        listing = (plan['router_ids'].get(identifier) if plan else None) or listings.get(identifier)
        if listing in router:
            item['openrouter'] = router_record(listing, router[listing], wants_design=wants_design)
        dev_id = identifier if identifier in dev or plan is None else aliases.get(identifier, identifier)
        if dev_id in dev and isinstance(dev[dev_id], dict) and dev[dev_id].get('id') == dev_id:
            row = dev[dev_id]
            spec = metadata(row, row.get('limit'), mapping(row.get('modalities')))
            count, rates = provider_offers(dev_id, providers, query_words, offer_limit)
            item['models_dev'] = {**spec, 'provider_offer_count': count, 'provider_offers': rates,
                                  'publisher_reported_benchmarks': reported_benchmarks(row, query) if wants_bench else []}
        evidence.append(item)
    if plan is None and leaderboard is None and len(identifiers) >= 2:
        plan = {'models': identifiers[:MAX_MODELS], 'sources': sources,
                'router_ids': {identifier: listings[identifier] for identifier in identifiers[:MAX_MODELS]
                               if identifier in listings},
                'benchmark': wants_bench, 'design': wants_design, 'providers': named,
                'metric': metric}
    return {'kind': 'model_catalog', 'catalogs': {url: results[url][0] for url in sources if results[url]},
            'unavailable_catalogs': [url for url in sources if not results[url]],
            'matched_count': len(identifiers), 'models': evidence,
            **({'benchmark_methodology': AA_METHODOLOGY} if wants_bench else {}),
            **({'leaderboard': leaderboard} if leaderboard else {}),
            **({'research_plan': plan} if plan else {})}
