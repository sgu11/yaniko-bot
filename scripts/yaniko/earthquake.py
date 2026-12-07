"""Bounded current-earthquake evidence from KMA's own public report feed."""
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import http.client
import json
import re
import time
from urllib.parse import urlencode
from prompt_modules import EARTHQUAKE_EVIDENCE

KST = timezone(timedelta(hours=9))
HOST = 'www.weather.go.kr'
BASE = '/w/wnuri-eqk-vol/'
SOURCE = 'https://www.weather.go.kr/w/earthquake-volcano/recent.do'
FILE = re.compile(r'eqk_web_(?:3|14|2)_([0-9]{14})\.xml')
GUIDANCE = EARTHQUAKE_EVIDENCE


def requested(query, now=None):
    if not isinstance(query, str) or not re.search(r'지진|earthquake|地震', query, re.I):
        return False
    now = (now or datetime.now(KST)).astimezone(KST)
    if any(int(year) != now.year for year in re.findall(r'(?<![0-9])((?:19|20)[0-9]{2})(?![0-9])', query)):
        return False
    if re.search(r'역사|원리|이론|대비|대피|예방|과거|history|preparedness|mechanism', query, re.I):
        return False
    return bool(re.search(r'오늘|방금|지금|최근|속보|몇\s*분|났|발생|흔들|어디|규모|today|now|recent|latest|今|速報', query, re.I)
                or query.strip().lower() in ('지진', 'earthquake', '地震'))


def fetch(path, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError()
    conn = http.client.HTTPSConnection(HOST, timeout=min(6, remaining))
    try:
        conn.request('GET', path, headers={'User-Agent': 'HermesLab/earthquake', 'Accept': 'application/json,text/html'})
        reply = conn.getresponse()
        raw = reply.read(262145)
        if reply.status != 200 or len(raw) > 262144:
            raise ValueError('official_response_invalid')
        return raw.decode('utf-8')
    finally:
        conn.close()


class Report(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.cell = None
        self.parts = []
        self.cells = []
        self.table_depth = 0
        self.done = False
    def handle_starttag(self, tag, attrs):
        if tag == 'table' and not self.done:
            self.table_depth += 1
        if self.done or not self.table_depth:
            return
        if tag in ('th', 'td'):
            self.cell = tag
            self.parts = []
        elif tag == 'br' and self.cell:
            self.parts.append(' ')
    def handle_data(self, data):
        if self.cell:
            self.parts.append(data)
    def handle_endtag(self, tag):
        if tag == 'table' and self.table_depth:
            self.table_depth -= 1
            self.done = not self.table_depth
        if tag == self.cell:
            self.cells.append((tag, re.sub(r'\s+', ' ', ''.join(self.parts)).strip()))
            self.cell = None
    def fields(self):
        result = {}
        label = None
        for tag, text in self.cells:
            if tag == 'th':
                label = text
            elif label:
                if label.startswith(('발생시각', '규모', '계기진도', '발생위치', '발생깊이', '참고사항')):
                    result[label.split('(')[0].strip()] = text[:800]
                label = None
        if not all(result.get(k) for k in ('발생시각', '규모', '발생위치')):
            raise ValueError('official_fields_missing')
        return result


def collect(query, *, now=None):
    now = now or datetime.now(KST)
    if now.tzinfo is None:
        raise ValueError('timezone_required')
    kind = 'a' if re.search(r'국외|해외|세계|일본|인도네시아|대만|중국|미국|일본|Japan|Indonesia|Taiwan|world', query, re.I) else 'd'
    reference = {'source': 'kma_earthquake', 'source_url': SOURCE,
                 'scope': 'domestic' if kind == 'd' else 'domestic_and_foreign',
                 'retrieved_at_kst': datetime.now(KST).isoformat(timespec='seconds'),
                 'guidance': GUIDANCE, 'reports': []}
    deadline = time.monotonic() + 12
    try:
        values = json.loads(fetch(BASE + 'rest/eqk/list.do?' + urlencode({'eqkType': kind}), deadline))
        if not isinstance(values, list) or len(values) > 500:
            raise ValueError('official_list_invalid')
        candidates = []
        for item in values:
            if not isinstance(item, dict):
                continue
            match = FILE.fullmatch(str(item.get('data', '')))
            stamp = str(item.get('tmFc', ''))
            if not match or not re.fullmatch(r'[0-9]{12}', stamp):
                continue
            if kind == 'd' and not str(item['data']).startswith(('eqk_web_3_', 'eqk_web_14_')):
                continue
            occurred = datetime.strptime(match[1], '%Y%m%d%H%M%S').replace(tzinfo=KST)
            if now - timedelta(hours=24) <= occurred <= now + timedelta(minutes=2):
                candidates.append((stamp, match[1], item))
        seen = set()
        for stamp, event, item in sorted(candidates, key=lambda row: row[0], reverse=True):
            if event in seen:
                continue
            seen.add(event)
            report_path = BASE + 'eqk/report.do?' + urlencode({'eqkType': kind, 'eqk': item['data']})
            parser = Report()
            parser.feed(fetch(report_path, deadline))
            fields = parser.fields()
            occurred = datetime.strptime(fields['발생시각'], '%Y년 %m월 %d일 %H시 %M분 %S초').replace(tzinfo=KST)
            if occurred.strftime('%Y%m%d%H%M%S') != event or not re.match(r'^[0-9](?:\.[0-9]+)?(?:\s|$)', fields['규모']):
                raise ValueError('official_identity_mismatch')
            reference['reports'].append({'announced_at_kst': datetime.strptime(stamp, '%Y%m%d%H%M').replace(tzinfo=KST).isoformat(),
                                         'report_kind': str(item.get('kind', ''))[:40],
                                         'fields': fields, 'source_url': 'https://' + HOST + report_path})
            if len(reference['reports']) == 2:
                break
        reference['official_available'] = True
    except (OSError, TimeoutError, ValueError, UnicodeError, http.client.HTTPException):
        reference['official_available'] = bool(reference['reports'])
        reference['error_category'] = 'official_lookup_failed'
    return reference
