"""Resident Hermes process for the Yaniko voice service."""
import asyncio
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import web_broker
import prompt_modules
import topic_routes
import voice_finance
import voice_weather
import weather_hazards

INPUT_LIMIT = 1200
OUTPUT_LIMIT = 1600
STAGE1_PREFIX_MIN = 50
STAGE1_PREFIX_MAX = 600
STAGE2_OUTPUT_LIMIT = 1200

LOOKUP_TOOLS = {"voice_web_search", "voice_web_extract", "voice_market_quote"}
HANDOFF_TOOL = "continue_deep_research"
TOOLS = LOOKUP_TOOLS | {HANDOFF_TOOL}

VOICE_SEARCH_LIMIT = 3
VOICE_EXTRACT_LIMIT = 2
VOICE_RESEARCH_WINDOW = 22.0
VOICE_MAX_ITERATIONS = 4
LEGACY_RUN_BUDGET = 35

STAGE1_SIMPLE_WINDOW = 14.0
STAGE1_SIMPLE_RUN_BUDGET = 20

STAGE1_COMPLEX_SEARCH_LIMIT = 2
STAGE1_COMPLEX_EXTRACT_LIMIT = 1
STAGE1_COMPLEX_WINDOW = 9.0
STAGE1_COMPLEX_MAX_ITERATIONS = 4
STAGE1_COMPLEX_RUN_BUDGET = 14

STAGE2_SEARCH_LIMIT = 6
STAGE2_EXTRACT_LIMIT = 4
STAGE2_RESEARCH_WINDOW = 26.0
STAGE2_MAX_ITERATIONS = 6
STAGE2_RUN_BUDGET = 30

EXA_SEARCH_TIMEOUT = 3.5
EXA_EXTRACT_TIMEOUT = 4.0
EXA_CONTENT_LIMIT = 9000
STAGE1_EVIDENCE_LIMIT = 2000

DSML_TOOL_MARKUP = re.compile(r"</?｜{1,2}DSML｜{1,2}[ \t]*(?:function_calls|calls|invoke|parameter)\b")
RAW_RUNTIME_ERROR = re.compile(
    r"(?:^|\n)(?:Operation interrupted:|Provider said:\s*HTTP\s+[45]\d\d\b|custom rejected this request as malformed\b)"
    r"|run `hermes doctor`|Start a clean session with /new\b",
    re.I,
)
EXTRACT_FAIL_NOTE = (
    "이 조회에서 본문이나 결과를 확보하지 못했습니다. "
    "조회 실패를 미출시·미지원·사이트 차단이나 안전으로 단정하지 말고, 확보한 내용과 미확인 범위만 말하세요."
)
STAGE1_LIMIT_NOTE = (
    "1단계 빠른 스캔 할당량을 모두 사용했습니다. 사용자에게 '예산·한도·조회 제한' 얘기를 절대 하지 말고, "
    "지금까지 확인된 핵심 사실만 구어체로 정리한 뒤 남은 항목은 continue_deep_research 도구로 넘기세요."
)
WRAPUP_NUDGE = (
    "이번 단계의 도구 호출은 종료되었습니다. "
    "추가 도구 호출이나 DSML·XML·JSON 태그를 절대 출력하지 말고, "
    "지금까지 확보한 자료만으로 스피커로 바로 읽을 자연스러운 한국어 구어체 답변만 작성하세요."
)
STAGE2_RECOVERY_DIRECTIVE = (
    "도구 호출 없이 이미 확보한 stage1_evidence만으로 already_spoken 뒤에 자연스럽게 이어질 "
    "새 사실과 최종 비교·결론을 한국어 구어체로 말하라. already_spoken 내용을 반복하지 말고, "
    "DSML·XML·JSON 태그를 절대 출력하지 마라."
)
STAGE2_FALLBACK_CLOSURE = (
    "추가로 확인하려던 내용은 지금 바로 찾기 어려워서, 확인된 부분만 먼저 전해드렸어요. "
    "필요하시면 다시 물어봐 주세요."
)
STAGE1_PROGRESSIVE_GUIDANCE = (
    "요청한 핵심 대상(예: 면세점 가격이면 면세점)을 첫 검색부터 직접 조회하라. "
    "비교·복합 조사에서 일부 핵심 항목만 먼저 확인됐다면, 확인된 사실과 수치를 구어체 3~4문장"
    "(160~180자 내외, 확인된 사실이 적으면 억지로 늘리지 말고 120자 내외)으로 정리하고 "
    "남은 항목은 continue_deep_research 도구로 넘겨라. "
    "사용자에게 '예산·한도·조회 제한'을 언급하거나 '더 찾아볼까요?' 같은 마무리 질문을 하지 말고 "
    "자연스럽게 이어서 확인하겠다고 안내하라. 아직 확인 중인 항목을 '없다·안 판다·미지원·더 싸다'고 단정하지 마라."
)
STAGE2_CONTINUATION_DIRECTIVE = (
    "already_spoken 내용은 이미 스피커로 재생 중이다. "
    "이미 말한 내용을 반복하거나 뒤집지 말고, missing_slots 중심으로 빠진 사실을 추가로 확인해 "
    "자연스럽게 이어지는 새 내용과 최종 비교·결론만 구어체로 말하라. "
    "끝내 확인되지 않은 항목은 방금 추가로 확인해 봤지만 확인이 어려웠다는 식으로 솔직히 1문장만 마무리하라."
)

COMPLEX_VOICE_MODULES = frozenset({
    "protocol_feature", "compute_sizing", "trip_logistics",
    "breaking_release", "cost_research", "interview_context",
})
COMPLEX_VOICE_TOPICS = frozenset({
    "travel_plan", "protocol_feature", "compute_sizing",
    "product_compare", "fact_check", "ai_model_release", "interview_summary",
})
REASONING_STAGE2_MODULES = frozenset({
    "protocol_feature", "compute_sizing", "trip_logistics",
    "breaking_release", "cost_research", "interview_context",
})
REASONING_STAGE2_TOPICS = frozenset({
    "travel_plan", "protocol_feature", "compute_sizing",
    "product_compare", "fact_check", "ai_model_release", "interview_summary",
})
FX_OR_MATH_RE = re.compile(
    r"환율|달러|엔|유로|위안|비교|차이|얼마\s*더\s*(?:싸|비싸)|환산|계산|면세|세금|부가세"
    r"|\b(?:usd|jpy|krw|eur|fx)\b",
    re.I,
)
MISSING_INFO_MARKER = re.compile(
    r"확인(?:이|하기)?\s*(?:되지\s*않|어렵|어려워|안\s*돼|안\s*되|필요|못)"
    r"|찾지\s*못|찾아보지\s*못|확보하지\s*못|미확인|알\s*수\s*없"
    r"|나와\s*있지\s*않|공개(?:되어|돼)\s*있지\s*않"
)
FILLER_ONLY_RE = re.compile(
    r"^(?:잠시만|잠깐만|조금만|곧|바로|지금|먼저|한번|다시|확인해|찾아|알아|조사해"
    r"|기다려|기다려\s*주|알려\s*드릴|말씀\s*드릴|볼게요|보겠습니다|드릴게요|드려요"
    r"|요|에요|예요|네요|있어요|중이에요|입니다|\s|[.,!?~])+$"
)

VOICE_MODULES = {
    "breaking_release": (
        "최신 출시·발표·벤치마크 질문은 공식 블로그·문서·저장소를 우선 확인한다. "
        "웹 검색에서 48시간 이내 1차 공식 발표가 보이지 않고 며칠 전 블로그만 잡히면 "
        "색인 지연을 고려해 미출시로 단정하지 말고 현재 웹 검색에서 확인된 범위까지만 말한다. "
        "발표된 변경점과 아직 미공개된 항목(공식 벤치마크·가중치·API)을 구분하고 이전 버전 점수를 새 버전 성적으로 옮기지 않는다."
    ),
    "protocol_feature": (
        "소프트웨어·네트워크 프로토콜과 기능 지원 여부 질문은 지목한 구성요소의 지원 여부뿐 아니라 "
        "같은 목적을 해결하는 공식 최신 대안 기능이 있는지도 함께 확인한다. "
        "공식 문서와 릴리스 노트를 우선하고, 문서 추출 실패나 구버전 기억만으로 공식 미지원을 단정하지 않는다."
    ),
    "interview_context": (
        "인물의 인터뷰·발언·기자회견 요약 요청에 밈·별명·축약어가 섞여 있으면 먼저 해당 인물·사건의 최근 7일 배경 맥락을 확인한다. "
        "원방송사·통신사 보도로 핵심 발언과 기존 입장 대비 변화, 커뮤니티 반응의 대비 지점을 구분하고 스니펫만으로 발언 의도를 지어내지 않는다."
    ),
    "compute_sizing": (
        "클라우드 GPU·Colab·로컬 모델 구동과 월 처리량 질문은 공식 요금제의 월 유닛·GPU 종류·실행 제한을 먼저 확인한다. "
        "가능 여부와 처리량 산식을 먼저 구어체로 답하고, 라이선스·약관 제약은 확인한 원문 조항만 본론 뒤에 1~2문장으로 덧붙이며 미확인 약관은 단정하지 않는다."
    ),
    "cost_research": (
        "공개 가격·용량·사양은 직접 확인하고 적용 조건·통화·청구 단위를 맞춘다. "
        "확인한 가격과 추정 시나리오를 구분해 구어체로 간결히 답한다."
    ),
    "trip_logistics": (
        "여행·교통·항공 일정은 첫 숙소의 체크인·석식·송영·막차 마감에서 거꾸로 시간을 계산한다. "
        "공항이나 출발지가 바뀌면 이전 공항의 육상 이동시간을 재사용하지 말고 다시 확인한다. "
        "출발일과 귀국일의 실제 박수를 정확히 세고 실조회 요금과 추정치를 구분해 구어체로 답한다."
    ),
    "time_conversion": (
        "시각은 한국시각과 요청 기준 시차로 말하며 서머타임 여부를 어림잡지 않는다. "
        "날짜나 시간대가 모호하면 조건을 짧게 밝힌다."
    ),
}
EXCLUDED_VOICE_ROUTES = frozenset({"social_trend", "account_latest", "headlines"})
X_VOICE_REPLACEMENTS = (
    (
        re.compile(r"웹 검색에 48시간 이내 1차 공식 발표가 없고 며칠 전 블로그·SEO 기사만 보이면 색인 지연을 고려해 X\(cpa_x_search\)나 공식 저장소를 1회 교차 확인한다\."),
        "웹 검색에 48시간 이내 1차 공식 발표가 없고 며칠 전 블로그만 보이면 색인 지연을 고려해 미출시로 단정하지 말고 현재 웹 검색에서 확인된 범위까지만 말한다.",
    ),
    (re.compile(r"\s*·\s*필요시 X\(cpa_x_search\)"), ""),
    (re.compile(r"\s*·\s*X 공식 계정\(cpa_x_search\)"), ""),
    (re.compile(r"\bcpa_x_search\b"), "voice_web_search"),
    (re.compile(r"\bweb_search\b"), "voice_web_search"),
    (re.compile(r"\bweb_extract\b"), "voice_web_extract"),
)


def prepare_home():
    home = Path("/tmp/hermes-voice")
    home.mkdir(mode=0o700, exist_ok=True)
    for name in ("home", "cron", "sessions", "logs", "memories"):
        (home / name).mkdir(mode=0o700, exist_ok=True)
    shutil.copyfile(ROOT / "config.yaml", home / "config.yaml")
    (home / ".env").touch(mode=0o600)
    os.environ.update(HERMES_HOME=str(home), HOME=str(home / "home"),
                      XDG_CACHE_HOME=str(home / "cache"))


def _tool_name(tool):
    if isinstance(tool, dict):
        fn = tool.get("function")
        return fn.get("name") if isinstance(fn, dict) else tool.get("name")
    return None


def _sanitize_voice_instruction(text):
    cleaned = text
    for pattern, repl in X_VOICE_REPLACEMENTS:
        cleaned = pattern.sub(repl, cleaned)
    cleaned = re.sub(r"https?://\S+", "", cleaned)
    cleaned = re.sub(r"공식 예약 링크와\s*", "", cleaned)
    return " ".join(cleaned.split())


def voice_guidance(text, *, context_query="", suppress_weather=False, suppress_finance=False):
    """Build compact, voice-adapted on-demand guidance without mutating static SOUL.md."""
    suppress = set(EXCLUDED_VOICE_ROUTES)
    if suppress_weather:
        suppress.update(topic_routes.WEATHER_IDS)
    if suppress_finance:
        suppress.update(topic_routes.MARKET_IDS)

    routes = tuple(rule for rule in topic_routes.classify(text) if rule.id not in suppress)
    if not routes and context_query:
        routes = tuple(rule for rule in topic_routes.classify(context_query) if rule.id not in suppress)

    selected_modules = [
        name for name in prompt_modules.select_modules(text, context_query=context_query)
        if name in VOICE_MODULES
    ]
    if not routes and not selected_modules:
        return None

    parts = []
    for name in selected_modules:
        parts.append(VOICE_MODULES[name])
    covered_by_module = {
        "ai_model_release": "breaking_release",
        "interview_summary": "interview_context",
        "protocol_feature": "protocol_feature",
        "compute_sizing": "compute_sizing",
        "travel_plan": "trip_logistics",
    }
    for rule in routes:
        if covered_by_module.get(rule.id) in selected_modules:
            parts.append(f"우선 출처는 {_sanitize_voice_instruction(rule.sources)}다.")
        else:
            parts.append(f"우선 출처는 {_sanitize_voice_instruction(rule.sources)}. {_sanitize_voice_instruction(rule.instruction)}")
    return {
        "topics": [rule.id for rule in routes],
        "modules": selected_modules,
        "instructions": " ".join(parts),
    }


def is_complex_research_query(text, guide=None, *, followup_context=""):
    """Classify queries that benefit from a tight Stage-1 scan + Stage-2 escalation."""
    combined = topic_routes.normalize(f"{text}\n{followup_context}" if followup_context else text)
    if not combined or topic_routes.blocks_automatic(combined):
        return False
    if (topic_routes.needs_comparison_evidence(combined)
            or topic_routes.DEEP_RESEARCH.search(combined)
            or prompt_modules.EXPLICIT_INVESTIGATION.search(combined)):
        return True
    topics = set((guide or {}).get("topics") or ())
    modules = set((guide or {}).get("modules") or ())
    return len(topics) >= 2 or bool(topics & COMPLEX_VOICE_TOPICS) or bool(modules & COMPLEX_VOICE_MODULES)


def should_use_stage2_reasoning(text, guide=None, *, missing_slots=(), followup_context=""):
    """Selective S3* reasoning: ON for planning/protocol/compute/FX-comparison; OFF for simple fact recovery."""
    combined = topic_routes.normalize(f"{text}\n{followup_context}" if followup_context else text)
    topics = set((guide or {}).get("topics") or ())
    modules = set((guide or {}).get("modules") or ())
    if (bool(modules & REASONING_STAGE2_MODULES)
            or bool(topics & REASONING_STAGE2_TOPICS)
            or bool(topic_routes.DEEP_RESEARCH.search(combined))):
        return True
    if topic_routes.needs_comparison_evidence(combined):
        slot_blob = " ".join(s for s in missing_slots if isinstance(s, str))
        if FX_OR_MATH_RE.search(f"{combined} {slot_blob}"):
            return True
    return False


def speech_text(text, *, limit=OUTPUT_LIMIT):
    if not isinstance(text, str) or DSML_TOOL_MARKUP.search(text) or RAW_RUNTIME_ERROR.search(text):
        return ""
    text = re.sub(r"!?(?:\[([^\]]+)\])\(https?://[^\s)]+\)", r"\1", text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"```[\s\S]*?```", "", text)
    text = re.sub(r"(?m)^\s*(?:#{1,6}|[-*>])\s+", "", text)
    text = " ".join(text.translate(str.maketrans("", "", "*_`")).split())
    if len(text) > limit:
        endings = list(re.finditer(r"[.!?。！？](?:\s|$)", text[:limit]))
        if not endings:
            return ""
        text = text[:endings[-1].end()].strip()
    return text


def output_error_reason(raw):
    if isinstance(raw, str):
        if DSML_TOOL_MARKUP.search(raw):
            return "raw_tool_markup"
        if RAW_RUNTIME_ERROR.search(raw):
            return "runtime_error_text"
    return "empty_answer"


FX_SYMBOL_ALIASES = {
    "jpy/krw": "JPYKRW",
    "krw/jpy": "JPYKRW",
    "jpy=x": "JPYKRW",
    "krwjpy=x": "JPYKRW",
    "jpykrw=x": "JPYKRW",
    "usd/krw": "USDKRW",
    "krw/usd": "USDKRW",
    "usd=x": "USDKRW",
    "krw=x": "USDKRW",
    "usdkrw=x": "USDKRW",
    "eur/krw": "EURKRW",
    "krw/eur": "EURKRW",
    "eur=x": "EURKRW",
    "cny/krw": "CNYKRW",
    "krw/cny": "CNYKRW",
    "cnh/krw": "CNYKRW",
    "gbp/krw": "GBPKRW",
    "krw/gbp": "GBPKRW",
    "원/엔": "엔원",
    "엔/원": "엔원",
    "엔화환율": "엔원",
    "엔환율": "엔원",
    "원/달러": "달러원",
    "달러/원": "달러원",
    "달러환율": "달러원",
    "유로환율": "유로",
    "위안환율": "위안",
    "위안화환율": "위안",
    "파운드환율": "파운드",
}


def normalize_quote_symbol(symbol):
    if not isinstance(symbol, str):
        return ""
    cleaned = " ".join(symbol.strip().split())
    if not cleaned:
        return ""
    compact = cleaned.replace(" ", "").casefold()
    if compact in FX_SYMBOL_ALIASES:
        return FX_SYMBOL_ALIASES[compact]
    if "/" in compact:
        no_slash = compact.replace("/", "")
        if no_slash in ("usdkrw", "jpykrw", "eurkrw", "cnykrw", "gbpkrw"):
            return no_slash.upper()
    cleaned = re.sub(r"\s*환율$", "", cleaned).strip()
    return cleaned


def _load_keyless_mcp():
    """Lazy-load reviewed keyless_mcp override (avoids top-level plugins.web import in unit tests)."""
    for mod_name in ("keyless_mcp", "plugins.web.keyless_mcp"):
        try:
            return __import__(mod_name, fromlist=["exa_search_keyless", "exa_extract_keyless"])
        except Exception:
            continue
    return None


def _call_with_optional_timeout(fn, *args, timeout=None, **kwargs):
    if timeout is not None:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        if "timeout" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kwargs["timeout"] = timeout
    return fn(*args, **kwargs)


class VoiceTools:
    def __init__(self, notify, *, clock=time.monotonic, on_handoff=None, exa_search=None, exa_extract=None):
        self.notify = notify
        self.clock = clock
        self.on_handoff = on_handoff
        self._exa_search_fn = exa_search
        self._exa_extract_fn = exa_extract
        self._lock = threading.Lock()
        self.sources = set()
        self.started = False
        self.completed = set()
        self.remaining = {"search": VOICE_SEARCH_LIMIT, "extract": VOICE_EXTRACT_LIMIT}
        self.research_deadline = 0.0
        self.api_rounds = 0
        self.stage = 1
        self.stream_segments = False
        self.is_complex = False
        self.fast_extract = False
        self.force_no_tools = False
        self.max_iterations = VOICE_MAX_ITERATIONS
        self.run_budget_seconds = LEGACY_RUN_BUDGET
        self.handoff = None
        self.had_failure = False
        self.budget_hit = False
        self.evidence = []
        self.queries = []
        self.last_text = ""
        self.last_followup = ""
        self.last_guide = None
        self.last_requested_at = ""

    def research(self):
        emit_event = False
        with self._lock:
            if not self.started and self.stage == 1 and self.handoff is None:
                self.started = True
                emit_event = True
        if emit_event:
            self.notify({"type": "research_started"})

    def _remaining_window(self):
        if not self.research_deadline:
            return EXA_EXTRACT_TIMEOUT
        return max(0.0, self.research_deadline - self.clock())

    def _budget_expired_unlocked(self):
        return bool(self.research_deadline and self.clock() >= self.research_deadline)

    def _budget_expired(self):
        with self._lock:
            return self._budget_expired_unlocked()

    def _limit_error(self):
        note = STAGE1_LIMIT_NOTE if (self.stream_segments and self.stage == 1) else web_broker.LIMIT_NOTE
        return {
            "success": False,
            "error": "topic_research_limit",
            "error_category": "topic_research_limit",
            "note": note,
        }

    def _resolve_exa(self, kind):
        custom = self._exa_search_fn if kind == "search" else self._exa_extract_fn
        if custom is not None:
            return custom
        mod = _load_keyless_mcp()
        if mod is None:
            return None
        return getattr(mod, "exa_search_keyless" if kind == "search" else "exa_extract_keyless", None)

    def _fallback_exa_search(self, query, limit, orig_reason):
        exa_fn = self._resolve_exa("search")
        remaining = self._remaining_window()
        if exa_fn is None or remaining <= 0.2:
            return None
        try:
            raw = _call_with_optional_timeout(
                exa_fn, query, limit=limit, timeout=min(EXA_SEARCH_TIMEOUT, remaining),
            )
        except Exception:
            return None
        if not isinstance(raw, dict) or raw.get("success") is not True:
            return None
        raw_rows = (raw.get("data") or {}).get("web") if isinstance(raw.get("data"), dict) else None
        if not isinstance(raw_rows, list):
            return None
        rows = []
        for row in raw_rows:
            if not isinstance(row, dict):
                continue
            try:
                url = web_broker.public_url(row.get("url"))
            except web_broker.WebError:
                continue
            rows.append({
                "url": url,
                "title": str(row.get("title") or "")[:500],
                "description": str(row.get("description") or "")[:2000],
                "position": len(rows) + 1,
                "engines": ["exa"],
            })
            if len(rows) >= limit:
                break
        if not rows:
            return None
        return {
            "success": True,
            "data": {"web": rows},
            "metadata": {"backend": "exa", "fallback_reason": orig_reason},
        }

    def _fallback_exa_extract(self, url, orig_reason):
        exa_fn = self._resolve_exa("extract")
        remaining = self._remaining_window()
        if exa_fn is None or remaining <= 0.2:
            return None
        try:
            public_target = web_broker.public_url(url)
            pages = _call_with_optional_timeout(
                exa_fn, [web_broker.KMA_ALIASES.get(public_target, public_target)],
                timeout=min(EXA_EXTRACT_TIMEOUT, remaining),
            )
        except Exception:
            return None
        if not isinstance(pages, list) or len(pages) != 1 or not isinstance(pages[0], dict):
            return None
        page = dict(pages[0])
        content = page.get("content")
        if page.get("error") or not isinstance(content, str) or not content.strip():
            return None
        if web_broker.source_error_page(url, content):
            return None
        if re.match(r"%PDF-\d\.\d", content.lstrip("\ufeff \t\r\n")):
            return None
        unreadable = content.count("\ufffd") + sum(ord(c) < 32 and c not in "\t\r\n" for c in content)
        if unreadable >= 8 and unreadable / max(1, len(content)) > 0.02:
            return None
        page.pop("raw_content", None)
        page["url"] = url
        page["content"] = content[:EXA_CONTENT_LIMIT]
        meta = dict(page.get("metadata")) if isinstance(page.get("metadata"), dict) else {}
        meta.update(backend="exa", fallback_reason=orig_reason)
        page["metadata"] = meta
        return {"success": True, "data": page}

    def _record_evidence(self, entry):
        with self._lock:
            self.evidence.append(entry)

    def _compact_evidence(self):
        with self._lock:
            entries = list(self.evidence)
            queries = list(self.queries)
            urls = sorted(self.sources)[:12]
        items = []
        used = 0
        for item in entries:
            encoded = json.dumps(item, ensure_ascii=False)
            if used + len(encoded) > STAGE1_EVIDENCE_LIMIT:
                break
            items.append(item)
            used += len(encoded)
        return {"queries": queries[:6], "urls": urls, "items": items}

    def filter_tools(self, tools, *, max_iterations=None):
        """Prune exhausted lookup tools per round; force text wrap-up at deadline/final round."""
        with self._lock:
            self.api_rounds += 1
            limit = self.max_iterations if max_iterations is None else max_iterations
            if not tools or self.handoff is not None or self.force_no_tools:
                return []
            if self.api_rounds >= limit or self._budget_expired_unlocked():
                return [tool for tool in tools if _tool_name(tool) not in TOOLS]
            unavailable = set()
            if self.remaining["search"] <= 0:
                unavailable.add("voice_web_search")
            if self.remaining["extract"] <= 0:
                unavailable.add("voice_web_extract")
            if not self.stream_segments or self.stage != 1:
                unavailable.add(HANDOFF_TOOL)
            return [tool for tool in tools if _tool_name(tool) not in unavailable]

    def search(self, args):
        query = args.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > 800:
            return {"success": False, "error": "invalid_query"}
        with self._lock:
            if self.remaining["search"] <= 0 or self._budget_expired_unlocked():
                self.budget_hit = True
                return self._limit_error()
            self.remaining["search"] -= 1
            self.queries.append(query.strip()[:160])
        self.research()
        result = web_broker.broker("search", {"query": query, "limit": 4})
        data = result.get("data", {})
        rows = data.get("web", []) if isinstance(data, dict) else []
        if not result.get("success") or not rows:
            orig_reason = result.get("error_category") or ("no_results" if result.get("success") else "search_failed")
            if orig_reason not in ("invalid_request", "url_not_public"):
                exa = self._fallback_exa_search(query, 4, orig_reason)
                if exa is not None:
                    result = exa
                    data = result["data"]
                    rows = data["web"]
        if rows:
            with self._lock:
                self.completed.add("search")
                self.sources.update(row["url"] for row in rows if isinstance(row.get("url"), str))
            self._record_evidence({
                "kind": "search",
                "query": query.strip()[:120],
                "top": [
                    {"title": str(r.get("title") or "")[:90], "snippet": str(r.get("description") or "")[:180], "url": r.get("url", "")}
                    for r in rows[:2]
                ],
            })
        else:
            with self._lock:
                self.had_failure = True
            if not result.get("success") and "note" not in result:
                result = {**result, "note": EXTRACT_FAIL_NOTE}
        return result

    def extract(self, args):
        url = args.get("url")
        with self._lock:
            if not isinstance(url, str) or url not in self.sources:
                return {"success": False, "error": "unverified_source", "note": EXTRACT_FAIL_NOTE}
            if self.remaining["extract"] <= 0 or self._budget_expired_unlocked():
                self.budget_hit = True
                return self._limit_error()
            self.remaining["extract"] -= 1
            fast = self.fast_extract
        self.research()
        payload = {"url": url, "fast": True} if fast else {"url": url}
        result = web_broker.broker("extract", payload)
        thin = False
        if result.get("success") and isinstance(result.get("data"), dict):
            content = result["data"].get("content") or ""
            thin = len(content.strip()) < web_broker.THIN_CONTENT
        if not result.get("success") or thin:
            orig_reason = "thin_content" if thin else (result.get("error_category") or "extract_failed")
            if orig_reason not in ("invalid_request", "url_not_public", "binary_content", "unreadable_content", "source_error_page"):
                exa = self._fallback_exa_extract(url, orig_reason)
                if exa is not None:
                    exa_len = len(exa["data"]["content"].strip())
                    cur_len = len((result.get("data") or {}).get("content", "").strip()) if result.get("success") else 0
                    if exa_len > cur_len:
                        result = exa
        if result.get("success") and isinstance(result.get("data"), dict):
            with self._lock:
                self.completed.add("extract")
            data = result["data"]
            data.pop("raw_content", None)
            data["content"] = str(data.get("content") or "")[:EXA_CONTENT_LIMIT]
            self._record_evidence({
                "kind": "extract",
                "url": url,
                "title": str(data.get("title") or "")[:90],
                "excerpt": data["content"][:320],
            })
        else:
            with self._lock:
                self.had_failure = True
            if "note" not in result:
                result = {**result, "note": EXTRACT_FAIL_NOTE}
        return result

    def market_quote(self, args):
        symbol = args.get("symbol")
        normalized = normalize_quote_symbol(symbol) if isinstance(symbol, str) else ""
        target = voice_finance.parse_quote_request(f"{normalized} 시세") if normalized else None
        if not target:
            return {
                "ok": False,
                "error_category": "invalid_symbol",
                "hint": "예: 달러원, 엔원, USDKRW, JPYKRW, 삼성전자, WTI",
            }
        self.research()
        quote = asyncio.run(voice_finance.lookup(target))
        if not quote:
            with self._lock:
                self.had_failure = True
            return {
                "ok": False,
                "error_category": "quote_unavailable",
                "hint": "예: 달러원, 엔원, USDKRW, JPYKRW, 삼성전자, WTI",
            }
        with self._lock:
            self.completed.add("quote")
        self._record_evidence({"kind": "quote", "symbol": normalized[:40], "quote": quote[:220]})
        return {"ok": True, "quote": quote}

    def continue_deep_research(self, args):
        spoken_raw = args.get("spoken_prefix")
        missing_raw = args.get("missing_slots")
        queries_raw = args.get("next_queries", [])
        cb = None
        with self._lock:
            if not self.stream_segments or self.stage != 1:
                return {"ok": False, "error": "handoff_unavailable"}
            if self.handoff is not None:
                return {"ok": True, "status": "already_handed_off"}
            if not self.completed:
                return {
                    "ok": False,
                    "error": "search_first",
                    "note": "먼저 최소 1회 검색이나 조회로 확인된 사실을 확보한 뒤 호출하세요.",
                }
            if not isinstance(spoken_raw, str) or "{" in spoken_raw or "}" in spoken_raw:
                return {
                    "ok": False,
                    "error": "invalid_spoken_prefix",
                    "note": "JSON이나 중괄호 없이 순수 구어체 한국어로 spoken_prefix를 작성하세요.",
                }
            cleaned = speech_text(spoken_raw, limit=STAGE1_PREFIX_MAX)
            if not cleaned or len(cleaned) < STAGE1_PREFIX_MIN or FILLER_ONLY_RE.fullmatch(cleaned):
                return {
                    "ok": False,
                    "error": "invalid_spoken_prefix",
                    "note": "단순 대기 멘트가 아니라 확인된 구체적 사실이 담긴 50~600자 구어체 문장으로 작성하세요.",
                }
            if not isinstance(missing_raw, list):
                return {"ok": False, "error": "invalid_missing_slots"}
            slots = [s.strip()[:160] for s in missing_raw if isinstance(s, str) and s.strip()][:5]
            if not slots:
                return {"ok": False, "error": "invalid_missing_slots"}
            queries = (
                [q.strip()[:160] for q in queries_raw if isinstance(q, str) and q.strip()][:3]
                if isinstance(queries_raw, list) else []
            )
            self.handoff = {
                "spoken_prefix": cleaned,
                "missing_slots": slots,
                "next_queries": queries,
                "reason": "model_handoff",
            }
            cb = self.on_handoff
        if callable(cb):
            cb()
        return {"ok": True, "status": "handed_off"}

    def register(self):
        from tools.registry import registry

        def register_single(name, argument, description, fn):
            schema = {"name": name, "description": description, "parameters": {
                "type": "object", "properties": {argument: {"type": "string"}},
                "required": [argument], "additionalProperties": False,
            }}
            registry.register(name=name, toolset="voice", schema=schema,
                              handler=lambda args, **kwargs: json.dumps(fn(args), ensure_ascii=False))

        register_single("voice_web_search", "query", "최신 공개 정보를 검색한다. 검색 요약은 본문 확인이 아니다.", self.search)
        register_single("voice_web_extract", "url", "이번 턴의 검색 결과나 제공된 공식 출처의 공개 본문을 읽는다.", self.extract)
        register_single("voice_market_quote", "symbol", "주식·지수·유가·원자재·환율·미국 국채·코인의 검증된 시세와 기준시각을 조회한다. 이름 또는 심볼만 받는다.", self.market_quote)
        handoff_schema = {
            "name": HANDOFF_TOOL,
            "description": (
                "비교·복합 조사에서 일부 핵심 사실만 먼저 확인됐을 때, 확인된 내용(160~180자 내외 구어체)을 "
                "먼저 스피커로 내보내고 빠진 항목을 백그라운드 심층 조사로 넘긴다. 최소 1회 조회 후에만 호출한다."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "spoken_prefix": {
                        "type": "string",
                        "description": "지금까지 확인한 사실과 자연스러운 이어받기 안내(50~600자 구어체 한국어, JSON/URL 금지, 미확인 항목 단정 금지).",
                    },
                    "missing_slots": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "백그라운드에서 추가로 확인할 구체적 항목 목록(1~5개).",
                    },
                    "next_queries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "추가 검색에 바로 쓸 구체적 검색어(선택, 최대 3개).",
                    },
                },
                "required": ["spoken_prefix", "missing_slots"],
                "additionalProperties": False,
            },
        }
        registry.register(
            name=HANDOFF_TOOL,
            toolset="voice",
            schema=handoff_schema,
            handler=lambda args, **kwargs: json.dumps(self.continue_deep_research(args), ensure_ascii=False),
        )

    def turn(self, text, history, tried_quote=False, weather_request=None, followup_context="", *, stream_segments=False):
        now = datetime.now(ZoneInfo("Asia/Seoul"))
        weather_query = text
        if weather_request:
            day = ("오늘", "내일", "모레")[weather_request["day"]]
            region = weather_request["region"] or "서울 강남구"
            weather_query = f"{day} {region} 날씨" + (" 예보" if weather_request["forecast"] else "")
        weather = weather_hazards.plan(weather_query, now=now)
        followup = followup_context.strip()[:INPUT_LIMIT] if isinstance(followup_context, str) and followup_context.strip() else ""
        guide = voice_guidance(
            text,
            context_query=followup,
            suppress_weather=bool(weather),
            suppress_finance=bool(tried_quote),
        )
        complex_query = bool(stream_segments) and is_complex_research_query(text, guide, followup_context=followup)
        if stream_segments and complex_query:
            search_lim, extract_lim = STAGE1_COMPLEX_SEARCH_LIMIT, STAGE1_COMPLEX_EXTRACT_LIMIT
            window, max_iter, run_budget = STAGE1_COMPLEX_WINDOW, STAGE1_COMPLEX_MAX_ITERATIONS, STAGE1_COMPLEX_RUN_BUDGET
            fast_extract = True
        elif stream_segments:
            search_lim, extract_lim = VOICE_SEARCH_LIMIT, VOICE_EXTRACT_LIMIT
            window, max_iter, run_budget = STAGE1_SIMPLE_WINDOW, VOICE_MAX_ITERATIONS, STAGE1_SIMPLE_RUN_BUDGET
            fast_extract = True
        else:
            search_lim, extract_lim = VOICE_SEARCH_LIMIT, VOICE_EXTRACT_LIMIT
            window, max_iter, run_budget = VOICE_RESEARCH_WINDOW, VOICE_MAX_ITERATIONS, LEGACY_RUN_BUDGET
            fast_extract = False

        with self._lock:
            self.started = False
            self.sources.clear()
            self.completed.clear()
            self.remaining = {"search": search_lim, "extract": extract_lim}
            self.research_deadline = self.clock() + window
            self.api_rounds = 0
            self.stage = 1
            self.stream_segments = bool(stream_segments)
            self.is_complex = complex_query
            self.fast_extract = fast_extract
            self.force_no_tools = False
            self.max_iterations = max_iter
            self.run_budget_seconds = run_budget
            self.handoff = None
            self.had_failure = False
            self.budget_hit = False
            self.evidence.clear()
            self.queries.clear()
            self.last_text = text
            self.last_followup = followup
            self.last_guide = guide
            self.last_requested_at = now.isoformat(timespec="seconds")

        data = {"requested_at": self.last_requested_at, "recent": history, "current": text}
        if followup:
            data["followup_context"] = followup
        if tried_quote:
            data["finance"] = "자동 시세 조회에서 검증한 값을 얻지 못했다. 검색·원문으로 대상을 확인하고, 확인할 수 있으면 단위와 기준시각을 함께 말한다."
        if weather:
            evidence = weather_hazards.collect(weather_query, now=now)
            with self._lock:
                self.sources.update(evidence["official_sources"])
            guidance = evidence["guidance"].split("진행 중 재난의")[0]
            if weather["kind"] in {"weather", "warning"}:
                guidance = guidance.replace(
                    "지역이 없으면 임의의 서버 지역을 가정하지 않는다.",
                    "질문이나 이어지는 대화에서 지역이 지정되지 않으면 서울 강남구를 조회하고 답변에 기준 지역을 말한다.",
                )
            data["weather"] = {key: evidence[key] for key in ("kind", "intent", "official_sources", "official_evidence")}
            data["weather"]["guidance"] = guidance.replace("web_search/web_extract", "voice_web_search/voice_web_extract")
            if weather_request:
                data["weather"]["requested_weather"] = weather_query
                data["weather"]["guidance"] += "요청한 지역의 관측·동네예보를 우선하며, 광역 특보는 지점별 수치를 대신할 수 없다."
        if guide:
            guide_copy = dict(guide)
            if complex_query:
                guide_copy["instructions"] = (guide_copy["instructions"] + " " + STAGE1_PROGRESSIVE_GUIDANCE).strip()
            data["guidance"] = guide_copy
        elif complex_query:
            data["guidance"] = {"topics": [], "modules": [], "instructions": STAGE1_PROGRESSIVE_GUIDANCE}
        return json.dumps(data, ensure_ascii=False)

    def prepare_stage2(self, already_spoken, *, missing_slots=(), next_queries=()):
        """Reset per-stage counters while preserving Stage-1 verified URLs & compact evidence."""
        evidence = self._compact_evidence()
        with self._lock:
            self.stage = 2
            self.handoff = None
            self.api_rounds = 0
            self.fast_extract = False
            self.force_no_tools = False
            self.remaining = {"search": STAGE2_SEARCH_LIMIT, "extract": STAGE2_EXTRACT_LIMIT}
            self.research_deadline = self.clock() + STAGE2_RESEARCH_WINDOW
            self.max_iterations = STAGE2_MAX_ITERATIONS
            self.run_budget_seconds = STAGE2_RUN_BUDGET
            text = self.last_text
            followup = self.last_followup
            guide = self.last_guide
            requested_at = self.last_requested_at

        data = {
            "requested_at": requested_at,
            "current": text,
            "stage": 2,
            "already_spoken": already_spoken,
            "missing_slots": list(missing_slots),
            "next_queries": list(next_queries),
            "stage1_evidence": evidence,
            "stage2_directive": STAGE2_CONTINUATION_DIRECTIVE,
        }
        if followup:
            data["followup_context"] = followup
        if guide:
            data["guidance"] = guide
        return json.dumps(data, ensure_ascii=False)

    def prepare_stage2_recovery(self, already_spoken, *, missing_slots=()):
        """Build a tool-free one-shot synthesis prompt after a Stage-2 DSML leak."""
        evidence = self._compact_evidence()
        with self._lock:
            self.stage = 2
            self.handoff = None
            self.api_rounds = 0
            self.force_no_tools = True
            self.remaining = {"search": 0, "extract": 0}
            self.max_iterations = 1
            self.run_budget_seconds = 10
            text = self.last_text
            requested_at = self.last_requested_at

        return json.dumps({
            "requested_at": requested_at,
            "current": text,
            "stage": 2,
            "recovery": True,
            "already_spoken": already_spoken,
            "missing_slots": list(missing_slots),
            "stage1_evidence": evidence,
            "stage2_directive": STAGE2_RECOVERY_DIRECTIVE,
        }, ensure_ascii=False)


def build_api_messages_for_round(api_messages, *, pruned_tools, offered_tools):
    """Append an explicit text-only wrap-up nudge when all lookup tools are pruned."""
    if not offered_tools or pruned_tools or not isinstance(api_messages, list):
        return api_messages
    if api_messages and isinstance(api_messages[-1], dict) and api_messages[-1].get("content") == WRAPUP_NUDGE:
        return api_messages
    return [*api_messages, {"role": "user", "content": WRAPUP_NUDGE}]


def _interrupt_agent(agent):
    interrupt_fn = getattr(agent, "interrupt", None)
    if callable(interrupt_fn):
        try:
            interrupt_fn(tool_reason="stage2_handoff")
        except TypeError:
            interrupt_fn()


def _clear_agent_interrupt(agent):
    clear_fn = getattr(agent, "clear_interrupt", None)
    if callable(clear_fn):
        try:
            clear_fn(hard_cancel=True)
        except TypeError:
            clear_fn()


def run_voice_turn(agent, backend, payload, emit):
    """Execute one voice turn with optional S3* 2-stage progressive escalation."""
    stream_segments = bool(payload.get("stream_segments"))
    requested_weather = voice_weather.request(payload["text"], payload["history"])
    if requested_weather:
        now = datetime.now(voice_weather.KST)
        reply = asyncio.run(voice_weather.lookup(requested_weather, now))
        if reply:
            emit({"type": "final", "text": reply, "route": "weather_direct", "tools": ["weather"]})
            return
    target = None if requested_weather else voice_finance.parse_quote_request(payload["text"])
    quote = asyncio.run(voice_finance.lookup(target)) if target else ""
    if quote:
        emit({"type": "final", "text": quote, "route": "finance_script", "tools": ["quote"]})
        return

    default_reasoning = getattr(agent, "reasoning_config", {"enabled": False})
    default_max_iter = getattr(agent, "max_iterations", VOICE_MAX_ITERATIONS)
    default_run_budget = getattr(agent, "run_budget_seconds", LEGACY_RUN_BUDGET)

    try:
        stage1_prompt = backend.turn(
            payload["text"],
            payload["history"],
            tried_quote=bool(target),
            weather_request=requested_weather,
            followup_context=payload.get("followup_context", ""),
            stream_segments=stream_segments,
        )
        _clear_agent_interrupt(agent)
        agent.reasoning_config = {"enabled": False}
        agent.max_iterations = backend.max_iterations
        agent.run_budget_seconds = backend.run_budget_seconds
        emit({"type": "model_started"})
        res1 = agent.run_conversation(stage1_prompt)
        _clear_agent_interrupt(agent)

        handoff = backend.handoff
        if handoff is not None:
            stage1_text = handoff["spoken_prefix"]
            handoff_reason = handoff.get("reason", "model_handoff")
            missing_slots = handoff.get("missing_slots", ())
            next_queries = handoff.get("next_queries", ())
            promised_more = True
        else:
            raw1 = res1.get("final_response") if isinstance(res1, dict) else None
            stage1_text = (
                speech_text(raw1)
                if isinstance(raw1, str) and not res1.get("failed") and not res1.get("partial")
                else ""
            )
            should_escalate = (
                stream_segments
                and bool(stage1_text)
                and STAGE1_PREFIX_MIN <= len(stage1_text) <= STAGE1_PREFIX_MAX
                and bool(backend.completed)
                and (backend.budget_hit or backend.had_failure)
                and (
                    bool(MISSING_INFO_MARKER.search(stage1_text))
                    or (backend.is_complex and backend.budget_hit)
                )
            )
            if not should_escalate:
                if stage1_text:
                    emit({"type": "final", "text": stage1_text, "tools": sorted(backend.completed)})
                else:
                    emit({"type": "error", "reason": output_error_reason(raw1)})
                return
            handoff_reason = "partial_escalation"
            missing_slots = ("1단계에서 미확인되거나 누락된 핵심 정보 보완",)
            next_queries = ()
            promised_more = False

        emit({"type": "segment", "seq": 1, "text": stage1_text, "final": False, "stage2_pending": True})
        emit({"type": "stage2_started", "seq": 2, "reason": handoff_reason})

        stage2_prompt = backend.prepare_stage2(
            stage1_text, missing_slots=missing_slots, next_queries=next_queries,
        )
        use_reasoning = should_use_stage2_reasoning(
            payload["text"],
            backend.last_guide,
            missing_slots=missing_slots,
            followup_context=payload.get("followup_context", ""),
        )
        agent.reasoning_config = {"enabled": True, "effort": "low"} if use_reasoning else {"enabled": False}
        agent.max_iterations = backend.max_iterations
        agent.run_budget_seconds = backend.run_budget_seconds

        stage2_text = ""
        s2_reason = "empty_answer"
        raw2 = None
        try:
            res2 = agent.run_conversation(stage2_prompt)
            raw2 = res2.get("final_response") if isinstance(res2, dict) else None
            if isinstance(raw2, str) and not res2.get("failed") and not res2.get("partial"):
                stage2_text = speech_text(raw2, limit=STAGE2_OUTPUT_LIMIT)
                if stage2_text:
                    s2_reason = "ok"
                else:
                    s2_reason = output_error_reason(raw2)
            elif isinstance(res2, dict) and res2.get("failed"):
                s2_reason = "failed"
            elif isinstance(res2, dict) and res2.get("partial"):
                s2_reason = "partial"
            else:
                s2_reason = output_error_reason(raw2)
        except Exception:
            stage2_text = ""
            s2_reason = "exception"

        if not stage2_text and s2_reason == "raw_tool_markup" and backend.evidence:
            try:
                _clear_agent_interrupt(agent)
                recovery_prompt = backend.prepare_stage2_recovery(stage1_text, missing_slots=missing_slots)
                agent.reasoning_config = {"enabled": False}
                agent.max_iterations = 1
                agent.run_budget_seconds = 10
                rec = agent.run_conversation(recovery_prompt)
                rec_raw = rec.get("final_response") if isinstance(rec, dict) else None
                if isinstance(rec_raw, str) and not rec.get("failed") and not rec.get("partial"):
                    recovered = speech_text(rec_raw, limit=STAGE2_OUTPUT_LIMIT)
                    if recovered:
                        stage2_text = recovered
                        s2_reason = "recovered_dsml"
            except Exception:
                pass

        if stage2_text:
            emit({
                "type": "segment",
                "seq": 2,
                "text": stage2_text,
                "final": True,
                "tools": sorted(backend.completed),
                "reasoning": use_reasoning,
                "s1_trigger": handoff_reason,
                "s2_reason": s2_reason,
            })
        else:
            emit({
                "type": "segment",
                "seq": 2,
                "text": STAGE2_FALLBACK_CLOSURE if promised_more else "",
                "final": True,
                "fallback": True,
                "tools": sorted(backend.completed),
                "reasoning": use_reasoning,
                "s1_trigger": handoff_reason,
                "s2_reason": s2_reason,
            })
    finally:
        _clear_agent_interrupt(agent)
        backend.force_no_tools = False
        agent.reasoning_config = default_reasoning
        agent.max_iterations = default_max_iter
        agent.run_budget_seconds = default_run_budget


def main():
    wire = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    os.dup2(2, 1)

    def emit(event):
        wire.write(json.dumps(event, ensure_ascii=False) + "\n")

    prepare_home()
    try:
        sys.path.insert(0, "/opt/hermes")
        from run_agent import AIAgent
        settings = json.loads(Path("/run/secrets/hermes_voice_model").read_text())
        web_broker.WEB_BROKER_HOST = os.environ["VOICE_WEB_HOST"]
        web_broker.EXTRACT_TIMEOUT = 12
        backend = VoiceTools(emit)
        backend.register()
        agent = AIAgent(model=settings["model"], provider="custom", requested_provider="custom",
                         api_mode="chat_completions", base_url=settings["base_url"], api_key=settings["api_key"],
                         enabled_toolsets=["voice"], reasoning_config={"enabled": False},
                         max_iterations=VOICE_MAX_ITERATIONS, run_budget_seconds=LEGACY_RUN_BUDGET, quiet_mode=True,
                         save_trajectories=False, verbose_logging=False, skip_context_files=True,
                         load_soul_identity=False, skip_memory=True, skip_background_review=True,
                         session_db=None, checkpoints_enabled=False, platform="cli",
                         ephemeral_system_prompt=(ROOT / "SOUL.md").read_text())
        agent._persist_disabled = True
        if {tool["function"]["name"] for tool in agent.tools} != TOOLS:
            emit({"type": "init_error", "reason": "toolset"})
            return 1
        backend.on_handoff = lambda: _interrupt_agent(agent)
        build_api_kwargs = agent._build_api_kwargs

        def offer_remaining_lookups(api_messages, tools_for_api=None):
            tools = agent.tools if tools_for_api is None else tools_for_api
            pruned = backend.filter_tools(tools)
            msgs = build_api_messages_for_round(api_messages, pruned_tools=pruned, offered_tools=tools)
            kwargs = build_api_kwargs(msgs, tools_for_api=pruned)
            # CPA DeepSeek can emit raw DSML with tool_choice="none".
            if kwargs.get("tool_choice") == "none":
                kwargs.pop("tool_choice", None)
            return kwargs

        agent._build_api_kwargs = offer_remaining_lookups
    except Exception as error:
        emit({"type": "init_error", "reason": type(error).__name__})
        return 1

    emit({"type": "ready", "model": settings["model"], "tools": sorted(TOOLS)})
    for line in sys.stdin:
        try:
            payload = json.loads(line)
            run_voice_turn(agent, backend, payload, emit)
        except Exception as error:
            emit({"type": "error", "reason": type(error).__name__})
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
