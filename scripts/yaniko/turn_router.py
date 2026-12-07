"""Pure Discord routing: caller provides only attributed recent user requests."""
from dataclasses import dataclass
import re

import market_brief
import stock_research
from topic_routes import topic_action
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
    if MULTI_QUESTION.search(query):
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


def classify_turn(query, *, recent=(), stock_ref=None, reply_text='', now=None):
    guidance = topic_action(query, reply_text)
    numeric_only = bool(market_brief.QUOTE_ONLY.search(query))
    explicit_finance = (EXPLICIT_STOCK.search(query) or market_brief.equity_matches(query)
                        or market_brief.FUTURES_INTENT.search(query)
                        or re.search(r'(?<!\d)\d{6}(?!\d)', stock_research.term_in(query) or ''))
    weather = None if explicit_finance else weather_hazards.plan(query, now=now)
    if weather:
        return RouteDecision('weather', weather_plan=weather, topic_guidance=guidance, numeric_only=numeric_only)
    stock = stock_research.resolve(query, recent, stock_ref if isinstance(stock_ref, dict) else None, now=now)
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
