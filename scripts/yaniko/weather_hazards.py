"""Route weather and natural-hazard questions to scope and freshness policies."""
from datetime import datetime
import re
import earthquake
from topic_routes import DEFAULT_LOCAL_AREA, LOCAL_AREA_GUIDANCE

KMA = 'https://www.weather.go.kr/w/'
SOURCES = {
    'weather': [KMA + 'forecast/overall/short-term.do', KMA + 'index.do'],
    'warning': [KMA + 'special-report/overall.do'],
    'typhoon': [KMA + 'hazard/typhoon.do', KMA + 'special-report/overall.do'],
    'earthquake': [earthquake.SOURCE],
    'flood': ['https://safekorea.go.kr/', KMA + 'special-report/overall.do'],
    'wildfire': ['https://fd.forest.go.kr/ffas/', 'https://safekorea.go.kr/'],
    'landslide': ['https://safekorea.go.kr/'],
}
GUIDANCE = (LOCAL_AREA_GUIDANCE + ' '
            'official_sources는 확인할 공식 기관이며 official_evidence는 이 요청에서 확보한 근거다.')


def plan(query, *, now=None):
    if not isinstance(query, str):
        return None
    kinds = ((r'지진|earthquake|地震|쓰나미|지진해일', 'earthquake'),
             (r'태풍|typhoon|台風|허리케인|사이클론', 'typhoon'),
             (r'홍수|침수|범람|flood', 'flood'),
             (r'산불|wildfire', 'wildfire'),
             (r'산사태|landslide', 'landslide'),
             (r'호우|폭우|폭설|대설|폭염|한파|강풍|풍랑|기상\s*(?:특보|경보|주의보)', 'warning'),
             (r'날씨|기상\s*(?:청|예보|상황|악화|정보)|기온|강수|적설|weather|forecast|天気'
              r'|(?:오늘|내일|모레|지금)[^?\n]{0,20}(?:비가|비는|비도|비\s*(?:오|와|올|내|예보)|눈이|눈은|눈도|눈\s*(?:오|와|올|내|예보))', 'weather'))
    kind = next((name for expression, name in kinds if re.search(expression, query, re.I)), None)
    if kind is None or re.search(r'원리|이론|기후변화|역사|mechanism|history|\bAPI\b|\bSDK\b|주가|주식|종목|ETF', query, re.I):
        return None
    now = now or datetime.now(earthquake.KST)
    if now.tzinfo is None:
        raise ValueError('timezone_required')
    now = now.astimezone(earthquake.KST)
    years = re.findall(r'(?<![0-9])((?:19|20)[0-9]{2})(?![0-9])', query)
    past_date = any(int(year) < now.year for year in years)
    future_date = any(int(year) > now.year for year in years) or bool(re.search(r'내년|다음\s*해', query))
    dates = re.findall(r'([0-9]{1,2})월\s*([0-9]{1,2})일', query)
    if not future_date:
        for month, day in dates:
            try:
                date = datetime(now.year, int(month), int(day)).date()
            except ValueError:
                return None
            past_date |= date < now.date()
            future_date |= date > now.date()
    intent = ('historical' if past_date or re.search(r'과거|작년|지난\s*(?:주|달|해)|어제', query) else
              'safety' if re.search(r'대피|대비|행동요령|대처|예방', query) else
              'forecast' if future_date or re.search(r'내일|모레|주말|다음\s*주|이번\s*주|예보|예상|forecast', query, re.I) else
              'observation' if kind == 'weather' else 'current')
    return {'kind': kind, 'intent': intent}


FOLLOWUP_DAY = re.compile(r'(오늘|내일|모레)(?:은|는|도)?(?:\s+(?:어때(?:요)?|시간대별로))?[.?!~…]*')
FOLLOWUP_DETAIL = re.compile(
    r'(?:(?:어|응|네|그래|좋아)[,.\s]*)?(?:그렇게|자세히|상세히|더 자세히|시간대별로)'
    r'\s*(?:(?:해|알려|확인해)\s*(?:줘|주세요))?[.?!~…]*')
RELATIVE_DAY = re.compile(r'오늘|내일|모레')
OTHER_PERIOD = re.compile(r'주말|다음\s*주|이번\s*주|[0-9]+\s*(?:월|일|년)')


def followup(query, previous, *, now):
    """Resolve a short follow-up against one selected weather exchange."""
    day = FOLLOWUP_DAY.fullmatch(query)
    if not day and not FOLLOWUP_DETAIL.fullmatch(query):
        return None
    if not isinstance(previous, str) or len(previous) > 180 or OTHER_PERIOD.search(previous):
        return None
    prior = plan(previous, now=now)
    if not prior or prior['kind'] != 'weather' or prior['intent'] not in ('forecast', 'observation'):
        return None
    if len(set(RELATIVE_DAY.findall(previous))) > 1:
        return None
    subject = re.sub(r'\s+시간대별 예보$', '', previous)
    if day:
        subject = day[1] + ' ' + RELATIVE_DAY.sub('', subject)
    if not day or '시간대별' in query:
        subject += ' 시간대별 예보'
    return ' '.join(subject.split())


def collect(query, *, now=None, selected=None):
    if selected is None:
        selected = plan(query, now=now)
    if selected is None:
        raise ValueError('not_weather_hazard')
    result = {'source': 'weather_hazard', **selected, 'official_sources': SOURCES[selected['kind']],
              'default_local_area': DEFAULT_LOCAL_AREA, 'guidance': GUIDANCE, 'official_evidence': None}
    if selected['intent'] == 'observation':
        result['official_sources'] = [KMA + 'weather/land.do', KMA + 'index.do']
    if selected['kind'] == 'earthquake':
        result['social_evidence_policy'] = {
            'primary_languages': ['ko', 'ja'], 'weak_support_language': 'en',
            'require_location_and_time_match': True, 'deduplicate_reposts': True,
            'guidance': earthquake.GUIDANCE + ' 조회한 진앙과 질문 지역에서 확인된 영향·체감을 구분한다.'}
    if selected['kind'] == 'earthquake' and selected['intent'] == 'current' and earthquake.requested(query, now):
        result['official_evidence'] = earthquake.collect(query, now=now)
    return result
