"""Pure Discord routing: caller provides only attributed recent user requests."""
from dataclasses import dataclass
import re

from prompt_modules import REVIEW, collect_reviews
import market_brief
import stock_research
from topic_routes import MARKET_IDS, WEATHER_IDS, is_route_followup, is_skeptical_followup, normalize, topic_action
import weather_hazards

EXACT_FORMAT = re.compile(
    r'JSON|YAML|XML|CSV|TSV|(?:정확히\s*)?\d+\s*(?:줄|문장|문단)|(?:한|두|세|네)\s*(?:줄|문장|문단)|(?:코드|code|인용|원문)\s*(?:만|그대로|only)|'
    r'only\s+(?:code|quotes?)|번역|translat|[가-힣]{2,}어\s*(?:로|만)|\bin\s+[a-z]+\b', re.I)
RANK_ANALYSIS = re.compile(r'이유|원인|왜|분석|설명|비교|전체|나스닥100|반도체|업종', re.I)
EXPLICIT_STOCK = re.compile(r'주가|주식|종목|\bETF\b', re.I)
MULTI_QUESTION = re.compile(r'[?？].{4,}[?？]')
MULTI_CLAUSE = re.compile(
    r'(?:대안|다른\s*(?:모델|선택지|후보|루트|경로)|(?:일본|현지|직구|해외|면세|관세|환율)\s*(?:가|가격|구매|비교)|'
    r'왕복|오갈\s*때|가는\s*길|오는\s*길|(?:특산물|맛집|음식|점심|식사).{0,24}(?:추천|유명|들릴)|'
    r'장단점|트레이드\s*오프|\btrade-?offs?\b|총\s*(?:비용|예산|금액)|'
    r'(?:면세|세금|배송비|환승|수수료)\s*(?:도|까지|포함|적용))', re.I)
CONSTRAINED_DECISION = re.compile(
    r'(?:추천|골라|비교|어디(?:가|서)?\s*(?:좋|나|괜찮|들릴)|어떤\s*(?:게|걸|곳이|루트가)|들릴\s*만)', re.I)
DECISION_CONSTRAINT = re.compile(
    r'(?:\d+\s*(?:만\s*원|엔|달러|시간|분|박|km)|미만|이하|이내|예산|가성비|최저가|할인|면세|렌터카|중간|점심|왕복|오갈\s*때|특산물|유명)', re.I)
ROLEPLAY = re.compile(r'야니코|이모코|야쿠네코|하메네코|칸사이네코|너네\s*집')
SCENE = re.compile(r'만약|(?<=[가-힣])라면|다면|였으면|상상|외전|상황극|역할극|그다음|어떡|어떻게\s*할')
FACT_CHECK = re.compile(r'검색|조사|찾아|출처|실제로|공식|몇\s*화|원작|사실|진짜|확인|뉴스|최신|가격|시세|비교|추천|날씨')


def imagined_scene(query):
    return bool(ROLEPLAY.search(query) and SCENE.search(query) and not FACT_CHECK.search(query))


def complexity_tier(query, *, topics=(), modules=(), comparison=False,
                    coverage=False, travel_plan=False, deep=False,
                    retry=False, skeptical=False, repair=False):
    """Choose whether the current request needs the extended research policy."""
    if not isinstance(query, str) or not query.strip():
        return 'standard'
    topic_ids = {t.id if hasattr(t, 'id') else str(t) for t in topics}
    if (travel_plan or deep or repair or skeptical or retry
            or topic_ids.intersection({'road_trip', 'travel_plan'})):
        return 'complex'
    if collect_reviews(query) or MULTI_QUESTION.search(query) or (coverage and comparison):
        return 'complex'
    if CONSTRAINED_DECISION.search(query) and (comparison or DECISION_CONSTRAINT.search(query)):
        return 'complex'
    non_arch_modules = {m for m in modules if m != 'bot_architecture'}
    if len(non_arch_modules) >= 2:
        return 'complex'
    if comparison and MULTI_CLAUSE.search(query):
        return 'complex'
    return 'standard'


def research_reply_allowed(query):
    """Preserve explicit formats and languages before adding a Korean reply."""
    return EXACT_FORMAT.search(query) is None


@dataclass(frozen=True)
class RouteDecision:
    kind: str
    weather_plan: dict | None = None
    stock_plan: dict | None = None
    market_plan: dict | None = None
    topic_guidance: str = ''
    numeric_only: bool = False
    direct_rank_eligible: bool = False


def classify_turn(query, *, recent=(), stock_ref=None, reply_text='', now=None, topic_ids=None, auto=True):
    guidance = topic_action(query, reply_text) if topic_ids is None else ''
    topic_ids = topic_ids or set()
    numeric_only = bool(market_brief.QUOTE_ONLY.search(query))
    if not auto:
        return RouteDecision('general', numeric_only=numeric_only)
    subject = normalize(query)
    equity = market_brief.equity_matches(subject)
    explicit_finance = (EXPLICIT_STOCK.search(query) or equity
                        or market_brief.FUTURES_INTENT.search(query)
                        or re.search(r'(?<!\d)\d{6}(?!\d)', stock_research.term_in(query) or ''))
    weather = (weather_hazards.plan(subject, now=now)
               if not explicit_finance and (not topic_ids or topic_ids & WEATHER_IDS) else None)
    if weather:
        return RouteDecision('weather', weather_plan=weather, topic_guidance=guidance, numeric_only=numeric_only)
    if topic_ids and not (topic_ids & MARKET_IDS or equity):
        return RouteDecision('general', topic_guidance=guidance, numeric_only=numeric_only)
    stock = (stock_research.resolve(query, recent, stock_ref if isinstance(stock_ref, dict) else None, now=now)
             if 'macro_release' not in topic_ids or 'stock_quote' in topic_ids else None)
    if stock:
        return RouteDecision('stock', stock_plan=stock, topic_guidance=guidance, numeric_only=numeric_only)
    market = market_brief.resolve(query, recent)
    if market:
        direct_rank = (market['decline_ranking'] and market['markets'] == ['US']
                       and market['session_intents'].get('US') == 'PRE'
                       and research_reply_allowed(query) and not RANK_ANALYSIS.search(query))
        return RouteDecision('market', market_plan=market, topic_guidance=guidance, numeric_only=numeric_only,
                             direct_rank_eligible=direct_rank)
    return RouteDecision('general', topic_guidance=guidance, numeric_only=numeric_only)


SOCIAL_ONLY = re.compile(r'(?:고마워(?:요)?|감사(?:합니다|해요)?|수고했어|잘했어|안녕(?:하세요)?|[ㅋㅎㅠㅜ]+)[.!~ ㅋㅎ]*')
REFERENTIAL = re.compile(r'(?:그럼\s*)?(?:그거|그건|그게|거기|그쪽|그중|그거랑|그중에서|그건데)(?:\s|[은는이가도요?!]|$)')


def followup_kind(query, prior, topic_ids, *, has_context):
    if not has_context or SOCIAL_ONLY.fullmatch(query):
        return 'new'
    if is_skeptical_followup(query) and (not prior or not topic_ids or topic_ids.intersection(prior['topic_ids'])):
        return 'challenge'
    if prior and not topic_ids and (is_route_followup(query) or REFERENTIAL.match(query)):
        return 'followup'
    return 'new'


def research_policy(*, travel, complex_turn, comparison, coverage, brief, quick, bounded):
    if travel:
        return 'travel'
    if complex_turn:
        return 'complex'
    if comparison:
        return 'comparison'
    if coverage:
        return 'coverage'
    if brief and bounded:
        return 'brief'
    if quick:
        return 'quick'
    return 'topic' if bounded else 'standard'


def answer_guidance(query, *, followup=False, comparison=False):
    # A translated repost can be evidence under discussion, not an output request.
    intent = query
    if REVIEW.search(query):
        intent = re.sub(r'번역(?=본|문|글|판|[,，]|한\s*(?:글|내용|것))|(?:인용|번역)만\s*했', '', query)
    if not research_reply_allowed(intent):
        return ''
    if SOCIAL_ONLY.fullmatch(query):
        return '짧게 한마디로 받아친다. 앞선 조사를 재개하지 않는다.'
    if imagined_scene(query):
        return ('상상 속 상황을 그대로 받아들인다. 검색하거나 성격을 해설하지 말고, '
                '앞선 장면을 이어 지금 내가 할 행동과 그 여파를 내 말로 들려준다.')
    if re.search(r'조언은?\s*(?:됐|말|필요\s*없)|그냥\s*들어\s*줘', query):
        return '상대가 털어놓은 마음 곁에 짧게 머문다. 해결책·지시·내 경험담은 생략한다.'
    hints = []
    if REVIEW.search(query) and re.search(r'원글|인용|번역|재게시|퍼온', query):
        hints.append('같은 원글의 단순 인용·번역은 독립된 후기에 더하지 않는다. 원문이 없어도 주어진 관계에서 표본 수를 먼저 판단하고, 만족 여부는 따로 판단한다.')
    elif collect_reviews(query):
        hints.append('실제로 써 본 서로 다른 작성자의 원글을 찾고, 번역·재인용은 한 사례로 센다. '
                     '요청한 버전에 맞는 새 사례의 작업 조건과 결과부터 말한다. 새 사례가 없으면 그대로 밝힌다.')
    if re.search(r'코어\s*시간|환산|과금|단가|[0-9]\s*달러', query):
        hints.append('환산 시 분모의 기간과 단위를 맞추고, 비용 비교 시 실제 사용량에 따른 추가 요금도 합산한다.')
    if followup:
        hints.append('앞선 설명을 반복하지 말고 바뀐 조건이나 이의가 결론에 미친 영향부터 답한다.')
    if comparison:
        hints.append('같은 기간·단위·사용량 기준으로 유리한 쪽과 역전 조건을 먼저 말한다.')
    if re.search(r'가격|과금|구독|비용|단가|규모|몇\s*대|추산|얼마나', query):
        hints.append('공개 수치와 가정을 구분하고 필요한 계산은 단위가 보이는 식 한 줄로 쓴다.')
    if re.search(r'여론|평판|커뮤니티|반응|후기', query):
        hints.append('주요 의견과 반대 사례를 구분하고 일부 게시물을 전체 여론으로 일반화하지 않는다.')
    if re.search(r'왜|이유|원인', query):
        hints.append('직접 확인한 원인과 추론을 나누고 핵심 원인부터 답한다.')
    if re.search(r'출시|지원|이용\s*가능|사용\s*가능', query):
        hints.append('발표·등록과 실제 이용 가능 여부를 구분하고 지역이나 요금제 제한을 확인한다.')
    if not hints and re.search(r'골라|추천|선택', query):
        hints.append('추천을 먼저 제시하고 결정적인 차이와 예외만 설명한다.')
    return ' '.join(hints[:3])
