"""Streaming usage aggregation, with no prompts, credentials or image payloads."""
import json
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from image_profiles import IMAGE_PROFILES, RETIRED_IMAGE_PRICING
from generated_video import MODEL as VIDEO_MODEL
USAGE_MAX_COUNT = 10 ** 15
IMAGE_QUALITY = {model: 'low' for model in RETIRED_IMAGE_PRICING} | {
    profile['model']: profile['quality'] for profile in IMAGE_PROFILES.values()
}

def valid_usage_record(value):
    if (not isinstance(value, dict)
            or not {'ts', 'model', 'input', 'cached', 'output'} <= set(value)):
        return None
    if (not isinstance(value['model'], str) or not 1 <= len(value['model']) <= 128
            or not isinstance(value['ts'], int) or isinstance(value['ts'], bool) or value['ts'] < 0):
        return None
    origin = value.get('origin', 'discord')
    if not isinstance(origin, str) or len(origin) > 32:
        return None
    counts = {}
    for key in ('input', 'cached', 'output'):
        count = value[key]
        if isinstance(count, bool) or not isinstance(count, int) or not 0 <= count <= USAGE_MAX_COUNT:
            return None
        counts[key] = count
    if counts['cached'] > counts['input']:
        return None
    if value['model'] in IMAGE_QUALITY:
        if (value.get('kind') != 'image_generation' or type(value.get('images')) is not int
                or value['images'] != 1 or value.get('quality') != IMAGE_QUALITY[value['model']]
                or value.get('resolution') != '1k' or any(counts.values())):
            return None
    elif value['model'] == VIDEO_MODEL:
        if (value.get('kind') != 'video_generation' or value.get('resolution') != '480p'
                or type(value.get('seconds')) is not int or not 1 <= value['seconds'] <= 15
                or type(value.get('image_inputs')) is not int or not 0 <= value['image_inputs'] <= 1
                or any(counts.values())):
            return None
        counts.update(seconds=value['seconds'], image_inputs=value['image_inputs'])
    elif value.get('kind') in ('image_generation', 'video_generation'):
        return None
    return {'model': value['model'], 'origin': origin, 'call_id': value.get('call_id'), 'evidence': value.get('evidence', 'reported'), **counts}


def aggregate_records(lines, period=None):
    totals, seen = {}, set()
    audit = {'duplicate': 0, 'invalid': 0, 'estimated': 0, 'unknown': 0, 'excluded': 0}
    for line in lines:
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            row = valid_usage_record(raw)
        except (ValueError, UnicodeError):
            row = None
        if row is None:
            audit['invalid'] += 1
            continue
        if period is not None and not period[0] <= raw['ts'] < period[1]:
            continue
        call_id = row['call_id']
        if call_id is not None:
            if not isinstance(call_id, str) or not re.fullmatch('[0-9a-f]{32}', call_id):
                audit['invalid'] += 1
                continue
            if call_id in seen:
                audit['duplicate'] += 1
                continue
            seen.add(call_id)
        if row['origin'] not in ('discord', 'lab-image'):
            audit['excluded'] += 1
            continue
        evidence = row['evidence']
        if evidence not in ('reported', 'estimated', 'unknown'):
            audit['invalid'] += 1
            continue
        if evidence in audit:
            audit[evidence] += 1
        if evidence == 'unknown':
            continue
        model = row['model']
        entry = totals.setdefault(model, {'requests': 0, 'input': 0, 'cached': 0, 'output': 0})
        if model == VIDEO_MODEL:
            entry.setdefault('seconds', 0)
            entry.setdefault('image_inputs', 0)
        entry['requests'] += 1
        for key in (('input', 'cached', 'output', 'seconds', 'image_inputs') if model == VIDEO_MODEL else ('input', 'cached', 'output')):
            entry[key] += row[key]
    return {'totals': totals, 'audit': audit}


def ledger_records(directory):
    root = Path(directory)
    if not root.is_dir():
        raise OSError('ledger unavailable')
    for file in sorted(root.glob('usage-*.jsonl')):
        with file.open('rb') as stream:
            while True:
                line = stream.readline(131073)
                if not line:
                    break
                if len(line) > 131072:
                    raise ValueError('ledger row limit')
                if not line.endswith(b'\n'):
                    raise ValueError('ledger incomplete')
                yield line


def read_ledger(directory, now=None):
    kst = timezone(timedelta(hours=9))
    current = (now or datetime.now(kst)).astimezone(kst)
    start = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return aggregate_records(ledger_records(directory), (int(start.timestamp()), int(end.timestamp())))
