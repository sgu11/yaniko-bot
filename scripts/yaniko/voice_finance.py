"""Text-only access to Yaniko's validated market feeds for C6."""
import asyncio
from datetime import datetime
import re
from zoneinfo import ZoneInfo

import market_brief
import naver_market
import naver_stock
import upbit_crypto

KST = ZoneInfo("Asia/Seoul")
QUOTE_TIMEOUT = 4
INDEX_ALIASES = {
    naver_stock.normalized(alias): code
    for code, row in market_brief.INSTRUMENTS.items()
    for alias in (code, row["symbol"], *row["aliases"])
}
MARKET_REGIONS = {
    naver_stock.normalized(alias)
    for row in market_brief.MARKETS.values()
    for alias in row["aliases"]
}
SPOKEN_ALIASES = {"국제유가": "유가", "기름값": "유가", "국내휘발유": "휘발유",
                  "원달러환율": "달러원", "달러원환율": "달러원", "더블유티아이": "wti",
                  "에스앤피500": "sp500", "에스엔피500": "sp500"}
AS_OF_PREFIX = re.compile(r"^(?:오늘|지금|현재|최근|최신)\s+")
AS_OF_SUFFIX = re.compile(r"\s+(?:오늘|지금|현재)$")
ASK = re.compile(
    r"\s*(?:좀\s*)?(?:얼마(?:야|니|예요|에요|인가요|인지|입니까)?"
    r"(?:\s*알려\s*(?:줘|주세요))?|(?:알려|보여|조회해|확인해)\s*(?:줘|주세요)|조회)$"
)
METRIC = re.compile(r"\s*(?:주가|현재가|시세|가격|환율|수익률|지수|등락률|값)$")
PARTICLE = re.compile(r"(?:은|는|이|가|을|를)$")
VOICE_CURRENCIES = {"KRW": "원", "USD": "달러", "JPY": "엔", "CNH": "위안"}
VOICE_UNITS = {"g": "그램", "MMBtu": "백만 비티유", "건톤": "건조 톤"}
EXCHANGE_BASIS = {"FX_USDKRW": ("달러", "1달러"), "FX_JPYKRW": ("엔", "100엔"),
                  "FX_CNYKRW": ("위안", "1위안"), "FX_EURKRW": ("유로", "1유로"),
                  "FX_GBPKRW": ("파운드", "1파운드")}


def known_target(term):
    key = naver_stock.normalized(term)
    key = SPOKEN_ALIASES.get(key, key)
    key = re.sub(r"^(미국(?:국)?채\d+년)물$", r"\1", key)
    if key in naver_market.OIL_TERMS:
        return "market", naver_market.OIL_CODES
    if code := naver_market.resolve(key):
        return "market", (code,)
    if code := INDEX_ALIASES.get(key):
        return "index", (code,)
    if upbit_crypto.is_crypto_term(key):
        return "crypto", (key,)
    if key not in MARKET_REGIONS and key in naver_stock.ALIASES:
        return "stock", (key,)
    return None


def parse_quote_request(text):
    if not isinstance(text, str) or not 0 < len(text) <= 120:
        return None
    text = re.sub(r"\s+", " ", text.strip().rstrip("?.!").rstrip())
    if text.startswith("$"):
        request = naver_stock.parse_request(text)
        if request and request.get("ok") and not (request.get("daily") or request.get("period")):
            term = request["term"]
            return known_target(term) or ("stock", (term,))
        return None

    text = AS_OF_PREFIX.sub("", text)
    ask = ASK.search(text)
    subject = (text[:ask.start()] if ask else text).strip()
    subject = AS_OF_SUFFIX.sub("", subject)
    bare = known_target(subject)
    stripped = subject if bare or METRIC.search(subject) else PARTICLE.sub("", subject).strip()
    metric = METRIC.search(stripped)
    if target := bare or known_target(stripped):
        if ask or metric or text != subject or subject in {"유가", "원유", "환율"}:
            return target
    term = AS_OF_SUFFIX.sub("", stripped[:metric.start()].strip()) if metric else stripped
    if not term or naver_stock.normalized(term) in MARKET_REGIONS:
        return None
    if target := known_target(term):
        return target if (metric or ask) else None
    ticker = re.fullmatch(r"\.?[A-Za-z0-9][A-Za-z0-9.&_-]{0,15}", term)
    if not (metric and (ticker or metric.group().strip() in {"주가", "현재가", "시세"})
            or ask and "얼마" in ask.group()):
        return None
    return ("stock", (term,)) if naver_stock.TERM.fullmatch(term) else None


def voice_amount(value, snapshot):
    number = f"{value:,.{snapshot['decimal_unit']}f}"
    unit = snapshot.get("currency") or ""
    if "/" in unit:
        currency, denominator = unit.split("/", 1)
        return f"{VOICE_UNITS.get(denominator, denominator)}당 {number}{currency}"
    return f"{number}{VOICE_CURRENCIES.get(unit, '퍼센트' if unit == '%' else unit)}"


def voice_quote(snapshot):
    name = snapshot["name"].replace("/", " 대 ")
    when = datetime.fromisoformat(snapshot["as_of"])
    value = snapshot["current_price"]
    percent = snapshot.get("change_percent")
    extended = snapshot.get("premarket")
    status = snapshot.get("market_status")
    if extended and datetime.fromisoformat(extended["as_of"]) > when:
        value, percent = extended["price"], extended.get("percent")
        when, status = datetime.fromisoformat(extended["as_of"]), extended["session"]
    elif percent is None:
        previous = naver_stock.finite_number(snapshot.get("previous_close"), positive=True)
        if previous is not None:
            percent = (value / previous - 1) * 100

    if snapshot.get("provider") == "kis_dashboard":
        percent = snapshot["night_percent"]
    detail = {"PRE_MARKET": "장전 거래", "AFTER_MARKET": "장후 거래", "CLOSE": "마감",
              "PREOPEN": "최근 관측", "PUBLISHED": "발표", "NOTICE": "고시"}.get(status, "최근 관측")
    if snapshot.get("session") == "KRX_AFTERMARKET" and status not in {"PRE_MARKET", "AFTER_MARKET"}:
        detail = "KRX 애프터마켓"
    if snapshot.get("scope") == "crypto":
        detail = "업비트"
    if delay := snapshot.get("delay_minutes"):
        detail += f" {delay}분 지연"
    if month := snapshot.get("month") or snapshot.get("contract_month"):
        match = re.fullmatch(r"(\d{2})\.(\d{2})\.", str(month))
        if not match:
            match = re.fullmatch(r"(\d{4})-(\d{2})", str(month))
        if match:
            detail += f" {int(match[1])}년 {int(match[2])}월물"

    when = when.astimezone(KST) if not snapshot.get("date_only") else when
    stamp = f"{when.month}월 {when.day}일"
    if not snapshot.get("date_only"):
        stamp += f" {when.hour}시 {when.minute}분"
    name += " 수익률" if snapshot.get("kind") == "bond" else ""
    amount = voice_amount(value, snapshot)
    ending = "이에요" if amount.endswith(("원", "엔", "위안")) else "예요"
    if exchange := EXCHANGE_BASIS.get(snapshot.get("code")):
        quote = f"{exchange[0]} 환율은 {exchange[1]}당 {amount}{ending}. {stamp} {detail} 기준이에요."
    else:
        quote = f"{name} 시세는 {amount}{ending}. {stamp} {detail} 기준이에요."
    if snapshot.get("kind") == "bond":
        move = snapshot["change"] * 100
        return f"{quote} 전일 대비 {abs(move):.2f} 베이시스포인트 {'올랐어요.' if move > 0 else '내렸어요.'}" if move else quote
    if percent is None:
        return quote
    if abs(percent) < 0.005:
        return f"{quote} 전일 대비 보합이에요."
    basis = snapshot.get("change_basis") or ("주간 종가 대비" if snapshot.get("provider") == "kis_dashboard" else "전일 대비")
    movement = "올랐어요." if percent > 0 else "내렸어요."
    return f"{quote} {basis} {abs(percent):.2f}퍼센트 {movement}"


async def fetch_one(kind, symbol):
    try:
        async with asyncio.timeout(QUOTE_TIMEOUT):
            if kind == "market":
                result = await naver_market.fetch_snapshot(symbol)
            elif kind == "crypto":
                result = await upbit_crypto.fetch_snapshot(symbol, include_candles=False)
            elif kind == "index":
                result = await market_brief.fetch_index_snapshot(symbol)
                if not result:
                    return None
                return {**result["snapshot"], "currency": "포인트"}
            else:
                result = await naver_stock.fetch_snapshot(symbol, include_candles=False, exact_only=True)
            return result["snapshot"] if result.get("ok") else None
    except TimeoutError:
        return None


async def lookup(target):
    kind, symbols = target
    results = await asyncio.gather(*(fetch_one(kind, symbol) for symbol in symbols))
    quotes = []
    for snapshot in results:
        if snapshot is None:
            continue
        try:
            quotes.append(voice_quote(snapshot))
        except (KeyError, ValueError, TypeError):
            continue
    if not quotes:
        return ""
    if len(quotes) != len(symbols):
        quotes.append("일부 유가 지표는 조회하지 못했어요.")
    return " ".join(quotes)
