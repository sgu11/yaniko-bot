"""Local-only deterministic time conversion. No model, network or credentials."""
from datetime import datetime, time, timedelta, timezone
import json
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

X_POST_URL = re.compile(r'https://x\.com/[A-Za-z0-9_]{1,15}/status/([0-9]{16,20})')

SCHEMA = {
    'name': 'convert_time',
    'description': '절대 시각은 datetime과 IANA source_timezone으로 변환한다. X 원글의 상대 날짜는 확인한 post_url, source_timezone, day_offset(오늘 0, 내일 1), local_time을 함께 쓴다. 발언자 시간대를 추측하지 않는다. DST 중복 시각은 두 후보를 반환한다.',
    'parameters': {'type': 'object', 'properties': {
        'datetime': {'type': 'string', 'description': '날짜를 포함한 ISO 8601 시각. 예: 2026-11-01T01:30:00'},
        'source_timezone': {'type': 'string', 'description': '출처로 확인한 IANA 시간대. 예: America/Los_Angeles, UTC'},
        'post_url': {'type': 'string', 'description': '상대 날짜 표현이 들어 있는 확인된 X 원글의 https://x.com/handle/status/ID 주소'},
        'day_offset': {'type': 'integer', 'minimum': -7, 'maximum': 7},
        'local_time': {'type': 'string', 'description': '발언자가 말한 현지 HH:MM[:SS], 또는 현지 달력일 말까지라는 조건의 EOD'}},
        'required': ['source_timezone'], 'additionalProperties': False},
}


def convert_post_time(args):
    match = X_POST_URL.fullmatch(args['post_url']) if isinstance(args['post_url'], str) else None
    offset, clock = args['day_offset'], args['local_time']
    if (not match or type(offset) is not int or not -7 <= offset <= 7
            or not isinstance(clock, str)
            or (clock != 'EOD' and not re.fullmatch(r'[0-9]{2}:[0-9]{2}(?::[0-9]{2})?', clock))
            or not isinstance(args['source_timezone'], str) or not 1 <= len(args['source_timezone']) <= 80):
        return {'ok': False, 'error_category': 'invalid_post_time'}
    try:
        zone = ZoneInfo(args['source_timezone'])
        posted_ms = (int(match[1]) >> 22) + 1288834974657
        posted = datetime.fromtimestamp(posted_ms / 1000, timezone.utc).astimezone(zone)
        date = posted.date() + timedelta(days=offset)
        by = clock == 'EOD'
        target = datetime.combine(date + timedelta(days=by), time.min if by else time.fromisoformat(clock))
        result = convert({'datetime': target.isoformat(), 'source_timezone': zone.key})
        if result['ok']:
            result['post_time'] = {
                'url': args['post_url'], 'posted_local': posted.isoformat(timespec='seconds'),
                'local_date': date.isoformat(), 'zone': zone.key, 'local_time': clock,
                'kst': result['candidates'],
            }
        return result
    except (ValueError, OverflowError, OSError, ZoneInfoNotFoundError):
        return {'ok': False, 'error_category': 'invalid_post_time'}


def convert(args):
    if isinstance(args, dict) and set(args) == {'post_url', 'source_timezone', 'day_offset', 'local_time'}:
        return convert_post_time(args)
    if (not isinstance(args, dict) or set(args) != {'datetime', 'source_timezone'}
            or any(not isinstance(value, str) or not 1 <= len(value) <= 80 for value in args.values())):
        return {'ok': False, 'error_category': 'source_datetime_and_zone_required'}
    try:
        if 'T' not in args['datetime']:
            raise ValueError()
        value = datetime.fromisoformat(args['datetime'])
        zone = ZoneInfo(args['source_timezone'])
        local = value.replace(tzinfo=None)
        candidates = []
        for fold in (0, 1):
            candidate = local.replace(tzinfo=zone, fold=fold)
            utc = candidate.astimezone(timezone.utc)
            if utc.astimezone(zone).replace(tzinfo=None) != local:
                continue  # zoneinfo does not reject wall times in a spring DST gap.
            if value.tzinfo is not None and value.utcoffset() != candidate.utcoffset():
                continue
            kst = utc.astimezone(ZoneInfo('Asia/Seoul')).isoformat(timespec='seconds')
            if kst not in candidates:
                candidates.append(kst)
        if not candidates:
            return {'ok': False, 'error_category': 'nonexistent_time_or_offset_mismatch'}
        return {'ok': True, 'source_datetime': args['datetime'], 'source_timezone': zone.key,
                'timezone': 'Asia/Seoul', 'ambiguous': len(candidates) > 1, 'candidates': candidates}
    except (ValueError, OverflowError, ZoneInfoNotFoundError):
        return {'ok': False, 'error_category': 'invalid_datetime_or_zone'}


def handle_time(args, **_kwargs):
    return json.dumps(convert(args), ensure_ascii=False)


def register(ctx):
    ctx.register_tool(name='convert_time', toolset='convert_time', schema=SCHEMA,
                      handler=handle_time, requires_env=[], description=SCHEMA['description'])
