"""Single-symbol, keyless Naver chart data for the external Discord relay.

Naver's public mobile front-api was verified for Korean/US stocks and Korean/
US indices on 2026-09-09; on 2026-09-21 the domestic intraday route
(`front-api/chart/domestic/stock/end`) started returning 404 while the
foreign route still serves. Domestic stocks/indices now use
`front-api/chart/domesticPriceByTime` minute bars plus `front-api/stock/
domestic/basic` metadata; FX uses `front-api/chart/marketIndex/exchangeRate/
day` (Hana notice round). Daily candles still come from the pinned
api.stock.naver.com chart routes, which also supply weekly, monthly and
yearly candles. Local market timestamps are localized
through an explicit exchange registry; unknown exchanges fail closed. No
caller URL, credential, cookie, redirect, or model input is accepted here.
"""
import asyncio
from collections import OrderedDict
import copy
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import math
import re
import time
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

NIGHT_URL = "https://dashboard.subwayyy.kr/api/futures"
NIGHT_SOURCE = "https://dashboard.subwayyy.kr/"
AC_URL = "https://ac.stock.naver.com/ac"
CHART_URL = "https://m.stock.naver.com/front-api/chart/{scope}/stock/end"
BASIC_URL = "https://m.stock.naver.com/front-api/stock/{scope}/basic"
BYTIME_URL = "https://m.stock.naver.com/front-api/chart/domesticPriceByTime"
FXRATE_URL = "https://m.stock.naver.com/front-api/chart/marketIndex/exchangeRate/day"
FX_CURRENCIES = {"FX_USDKRW": "USD", "FX_JPYKRW": "JPY", "FX_CNYKRW": "CNY"}
FX_BANK = "hana"
IMAGE_HOST = "financial-vn.pstatic.net"
CANDLE_HOST = "api.stock.naver.com"
CANDLE_SERIES_URL = "https://api.stock.naver.com/chart/{scope}/{segment}/{code}"
CANDLE_URL = CANDLE_SERIES_URL + "/day"
FOREIGN_POLL_URL = "https://polling.finance.naver.com/api/realtime/worldstock/stock/"
LONG_PERIODS = {"w": "week", "m": "month", "y": "year"}
PROVIDER_PERIODS = {period: f"{period}Candle" for period in LONG_PERIODS.values()}
DAILY_SESSIONS = 20
CANDLE_WINDOW_DAYS = 60
MAX_CANDLE_SPAN_DAYS = 92
MAX_BYTES = 2 * 1024 * 1024
MAX_POINTS = 5000
REQUEST_TIMEOUT = 5
TOTAL_TIMEOUT = 12
IMAGE_TIMEOUT = 7
MAX_IMAGE_PIXELS = 2_000_000
TERM = re.compile(r"(?:\.?[A-Za-z가-힣][A-Za-z0-9가-힣.&_-]{0,31}|[0-9][A-Za-z0-9]{3,5}(?:\.[A-Za-z][A-Za-z0-9]{0,7})?)\Z")
AMBIGUOUS_TICKERS = frozenset({'KTX', 'SRT', 'RTX', 'GTX', 'SSD', 'HDD', 'TV', 'CPU', 'GPU', 'RAM'})
CODE = re.compile(r"\.?[A-Za-z0-9][A-Za-z0-9._-]{0,31}\Z")
ALIASES = {"야선": "KOSPI200_NIGHT", "야간선물": "KOSPI200_NIGHT", "코스피야간선물": "KOSPI200_NIGHT",
           "삼전": "005930", "삼성전자": "005930", "삼전우": "005935", "삼전기": "009150",
           "하닉": "000660", "sk하닉": "000660", "하이닉스": "000660",
           "현차": "005380", "모비스": "012330", "로템": "064350",
           "삼바": "207940", "삼스디": "006400", "삼중": "010140",
           "엘화": "051910", "엘전": "066570", "생건": "051900", "엘디플": "034220",
           "엔솔": "373220", "lg엔솔": "373220", "카뱅": "323410",
           "포홀": "005490", "포퓨": "003670", "에코비엠": "247540",
           "슼이노": "096770", "셀트": "068270", "댄공": "003490",
           "한전": "015760", "두퓨": "336260", "한화에어로": "012450",
           "곱버스": "252670", "인버스2x": "252670", "인버스2배": "252670",
           "인버스": "114800", "코스피인버스": "114800",
           "레버": "122630", "코스피레버": "122630",
           "코스닥레버": "233740", "코스닥인버스": "251340",
           "엔비": "NVDA", "마소": "MSFT", "티큐": "TQQQ", "티큐큐큐": "TQQQ",
           "속슬": "SOXL", "쏙슬": "SOXL",
           "넥슨": "3659", "코스피": "KOSPI", "코스닥": "KOSDAQ", "나스닥": "IXIC",
           "나스닥종합": "IXIC", "나스닥100": "NDX", "ixic": "IXIC", ".ixic": "IXIC",
           "ndx": "NDX", ".ndx": "NDX",
           "sox": "SOX", ".sox": "SOX", "필라델피아": "SOX", "필라델피아반도체": "SOX",
           "필라반도체": "SOX",
           "s&p": "SPX", "sp500": "SPX", "s&p500": "SPX", "inx": "SPX", ".inx": "SPX",
           ".spx": "SPX", "다우": "DJI", "dji": "DJI", ".dji": "DJI",
           "vix": "VIX", ".vix": "VIX", "변동성지수": "VIX", "공포지수": "VIX",
           "슨피": "SPX", "snp": "SPX",
           "국장": "KOSPI", "국내증시": "KOSPI", "국내 증시": "KOSPI", "한국증시": "KOSPI", "한국 증시": "KOSPI",
            "러셀": "RTYcv1", "러셀2000": "RTYcv1", "rty": "RTYcv1",
           "미국장": "SPX",
           "달러": "FX_USDKRW", "엔": "FX_JPYKRW", "위안": "FX_CNYKRW"}
MARKET_META = {
    "FX_USDKRW": ("미국 달러/원", "USD"),
    "FX_JPYKRW": ("일본 엔/원 (100엔당)", "JPY"),
    "FX_CNYKRW": ("중국 위안/원", "CNY"),
}
EXCHANGES = {
    "KOSPI": ("KOR", "Asia/Seoul", "KRW"), "KOSDAQ": ("KOR", "Asia/Seoul", "KRW"),
    "KONEX": ("KOR", "Asia/Seoul", "KRW"), "KRX": ("KOR", "Asia/Seoul", "KRW"),
    "NASDAQ": ("USA", "America/New_York", "USD"), "NYSE": ("USA", "America/New_York", "USD"),
    "AMEX": ("USA", "America/New_York", "USD"), "TOKYO": ("JPN", "Asia/Tokyo", "JPY"),
    "CME": ("USA", "America/Chicago", "USD"), "CBOE": ("USA", "America/New_York", "USD"),
    # Naver omits per-instrument currency for these multi-currency exchanges.
    "SHANGHAI": ("CHN", "Asia/Shanghai", None), "SHENZHEN": ("CHN", "Asia/Shanghai", None),
    "HONGKONG": ("HKG", "Asia/Hong_Kong", None),
}
INDEX_EXCHANGES = {"KOSPI": "KRX", "KOSDAQ": "KRX", "KPI100": "KRX", "KPI200": "KRX",
                   "IXIC": "NASDAQ", "NDX": "NASDAQ", "SOX": "NASDAQ", "SPX": "NYSE", "INX": "NYSE",
                   "DJI": "NYSE", "VIX": "CBOE"}
ERRORS = {
    "night_unavailable": "지금 야간선물 시세를 못 가져왔다냐. 잠깐 뒤에 다시 불러달라냐.",
    "multiple_symbols": "한 번에 한 종목만 조회할 수 있다냐. 예: $삼성전자",
    "invalid_symbol": "종목명이나 종목코드를 하나만 적어달라냐.",
    "not_found": "네이버 증권에서 그 종목을 찾지 못했다냐.",
    "unsupported_market": "이 거래소의 시간대나 종목 구분을 아직 확인하지 못했다냐.",
    "no_data": "표시할 시세 관측값이 없다냐. 거래일이나 거래 상태를 확인해달라냐.",
    "upstream_invalid": "네이버 시세 응답을 확인하지 못해 차트를 만들 수 없다냐.",
    "upstream_unavailable": "지금 네이버 증권에 연결할 수 없다냐. 잠시 후 다시 불러달라냐.",
    "chart_image_unavailable": "네이버 공식 차트 이미지를 가져올 수 없다냐. 잠시 후 다시 불러달라냐.",
}
# The Naver domestic chart reports closeTime 20:00 during the KRX session.
KRX_AFTERMARKET_START_MINUTES = 16 * 60
KRX_AFTERMARKET_END_MINUTES = 20 * 60
KRX_REGULAR_CLOSE_MINUTES = 15 * 60 + 30
EXTENDED_MARKET_STATUSES = {"PRE", "PRE_MARKET", "PREOPEN", "POST", "AFTER", "AFTER_MARKET"}


class ProviderError(Exception):
    def __init__(self, category):
        self.category = category if category in ERRORS else "upstream_invalid"
        super().__init__()


def error_result(category):
    return {"ok": False, "error_category": category, "error_text": ERRORS[category]}


def parse_request(text):
    if not isinstance(text, str):
        return None
    body = text.strip()
    if not body.startswith("$"):
        return None
    tokens = [token for token in re.split(r"[\s,]+", body) if token]
    if len(tokens) > 1:
        if all(token.startswith("$") and TERM.fullmatch(token[1:]) for token in tokens):
            return error_result("multiple_symbols")
        if len(tokens) == 2 and tokens[0].startswith("$") and TERM.fullmatch(tokens[0][1:]):
            suffix = tokens[1].lower()
            if suffix == "c":
                return {"ok": True, "term": tokens[0][1:], "daily": True}
            if suffix in LONG_PERIODS:
                return {"ok": True, "term": tokens[0][1:], "period": LONG_PERIODS[suffix]}
        return None
    term = body[1:]
    if not TERM.fullmatch(term):
        return None
    return {"ok": True, "term": term}


def parse_natural_request(text):
    """Only explicit single-symbol quotes/charts; analysis stays with the model."""
    if not isinstance(text, str) or len(text) > 120:
        return None
    match = re.fullmatch(
        r'(?:(?:지금|현재|오늘)\s+)?(?P<term>\S+?)\s+(?:'
        r'(?P<kind>주가|시세|현재가|가격|차트)(?:\s*(?:좀\s*)?(?:알려줘|보여줘|조회해줘|조회|얼마야|얼마니))?'
        r'|얼마야|얼마니)[?!.]*', text.strip())
    if match is None or not TERM.fullmatch(match['term']):
        return None
    term = match['term']
    if match['kind'] in {None, '가격'}:
        from knoc_oil import is_oil_term
        from naver_market import is_market_term
        from upbit_crypto import is_crypto_term
        if not (term.casefold() in ALIASES
                or (term not in AMBIGUOUS_TICKERS and re.fullmatch(r'[A-Z]{1,5}|[0-9]{6}', term))
                or is_market_term(term) or is_oil_term(term) or is_crypto_term(term)):
            return None
    return {'ok': True, 'term': term}


class TTLCache:
    def __init__(self, ttl, capacity=256, clock=time.monotonic):
        self.ttl, self.capacity, self.clock = ttl, capacity, clock
        self.data = OrderedDict()

    def get(self, key):
        item = self.data.get(key)
        if item is None:
            return None
        stamp, value = item
        if self.clock() - stamp >= self.ttl:
            del self.data[key]
            return None
        self.data.move_to_end(key)
        return copy.deepcopy(value)

    def put(self, key, value):
        now = self.clock()
        for old_key, (stamp, _value) in list(self.data.items()):
            if now - stamp >= self.ttl:
                del self.data[old_key]
        self.data[key] = (now, copy.deepcopy(value))
        self.data.move_to_end(key)
        while len(self.data) > self.capacity:
            self.data.popitem(last=False)


NAME_CACHE = TTLCache(12 * 3600)
QUOTE_CACHE = TTLCache(45, capacity=16)


def validate_target(url, params):
    if not isinstance(url, str) or not isinstance(params, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in params.items()):
        raise ProviderError("upstream_invalid")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.port not in (None, 443) or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment):
        raise ProviderError("upstream_invalid")
    if url == NIGHT_URL and not params:
        return
    if url == AC_URL:
        if set(params) != {"q", "target"} or params["target"] != "stock,index" or not TERM.fullmatch(params["q"]):
            raise ProviderError("invalid_symbol")
        return
    if url == BYTIME_URL:
        if (set(params) != {"chartInfoType", "reutersCode", "timeFrame"}
                or params["chartInfoType"] not in {"item", "index"}
                or not CODE.fullmatch(params["reutersCode"] or "")
                or params["timeFrame"] != "minute"):
            raise ProviderError("upstream_invalid")
        return
    if url == FXRATE_URL:
        if (set(params) != {"currency", "bankType"}
                or params["currency"] not in {"USD", "JPY", "CNY"}
                or params["bankType"] != FX_BANK):
            raise ProviderError("upstream_invalid")
        return
    if url in (BASIC_URL.format(scope="domestic"), BASIC_URL.format(scope="foreign")):
        if (set(params) != {"code", "endType"} or not CODE.fullmatch(params["code"])):
            raise ProviderError("upstream_invalid")
        if params["endType"] not in {"stock", "index"} and not (
                url == BASIC_URL.format(scope="foreign") and params["endType"] == "futures"):
            raise ProviderError("upstream_invalid")
        return
    if url.startswith(FOREIGN_POLL_URL):
        if params or not CODE.fullmatch(url.removeprefix(FOREIGN_POLL_URL)):
            raise ProviderError("upstream_invalid")
        return
    if parsed.netloc == CANDLE_HOST:
        parts = parsed.path.split("/")
        segments = {"item", "index", "futures"} if parts[2:3] == ["foreign"] else {"item", "index"}
        if (len(parts) not in {5, 6} or parts[1] != "chart" or parts[2] not in {"domestic", "foreign"}
                or parts[3] not in segments or not CODE.fullmatch(parts[4])):
            raise ProviderError("upstream_invalid")
        if (len(parts) == 5 and set(params) == {"periodType"}
                and params["periodType"] in PROVIDER_PERIODS.values()):
            return
        if (parts[5:] == ["day"]
                and set(params) == {"startDateTime", "endDateTime"}
                and re.fullmatch(r"[0-9]{8}", params["startDateTime"] or "")
                and re.fullmatch(r"[0-9]{8}", params["endDateTime"] or "")):
            try:
                start = datetime.strptime(params["startDateTime"], "%Y%m%d").date()
                end = datetime.strptime(params["endDateTime"], "%Y%m%d").date()
            except ValueError:
                raise ProviderError("upstream_invalid") from None
            span = (end - start).days
            if 0 < span <= MAX_CANDLE_SPAN_DAYS:
                return
        raise ProviderError("upstream_invalid")
    if url != CHART_URL.format(scope="foreign"):
        raise ProviderError("upstream_invalid")
    kinds = {"item", "index", "futures"}
    if (set(params) - {"code", "chartInfoType", "scriptChartType", "stockExchangeType"}
            or not CODE.fullmatch(params.get("code", "")) or params.get("chartInfoType") not in kinds
            or params.get("scriptChartType") != "day"):
        raise ProviderError("upstream_invalid")
    if "stockExchangeType" in params and params["stockExchangeType"] not in EXCHANGES:
        raise ProviderError("unsupported_market")


async def _fetch_body(session, url, params):
    validate_target(url, params)
    async with asyncio.timeout(REQUEST_TIMEOUT):
        async with session.get(url, params=params, allow_redirects=False) as response:
            if response.status != 200:
                raise ProviderError("upstream_unavailable")
            if response.content_length is not None and response.content_length > MAX_BYTES:
                raise ProviderError("upstream_invalid")
            body = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    raise ProviderError("upstream_invalid")
            return bytes(body)


async def get_json(session, url, params):
    try:
        payload = json.loads(await _fetch_body(session, url, params))
    except (ValueError, UnicodeError):
        raise ProviderError("upstream_invalid") from None
    if not isinstance(payload, dict):
        raise ProviderError("upstream_invalid")
    return payload


async def get_list(session, url, params):
    try:
        payload = json.loads(await _fetch_body(session, url, params))
    except (ValueError, UnicodeError):
        raise ProviderError("upstream_invalid") from None
    if not isinstance(payload, list):
        raise ProviderError("upstream_invalid")
    return payload


def normalized(text):
    return "".join(text.split()).casefold()


def choose_symbol(payload, term, *, exact_only=False):
    items = payload.get("items")
    if not isinstance(items, list) or len(items) > 100:
        raise ProviderError("upstream_invalid")
    candidates = []
    seen = set()
    for item in items:
        if not isinstance(item, dict) or item.get("category") not in {"stock", "index"}:
            continue
        name, code, reuters = item.get("name"), item.get("code"), item.get("reutersCode")
        if (not isinstance(name, str) or not 1 <= len(name) <= 120
                or not isinstance(code, str) or not CODE.fullmatch(code)
                or reuters is not None and (not isinstance(reuters, str) or not CODE.fullmatch(reuters))):
            continue
        type_code, type_name, nation = item.get("typeCode"), item.get("typeName"), item.get("nationCode")
        if (not isinstance(type_code, str) or not re.fullmatch(r"[A-Z_]{1,24}", type_code)
                or not isinstance(type_name, str) or not 1 <= len(type_name) <= 80
                or any(ord(c) < 32 for c in name + type_name)
                or nation is not None and (not isinstance(nation, str) or not re.fullmatch(r"[A-Z]{3}", nation))):
            continue
        identity = (type_code, reuters or code)
        if identity in seen:
            continue
        seen.add(identity)
        candidates.append({"name": name, "code": code, "reutersCode": reuters, "category": item["category"],
                           "typeCode": type_code, "typeName": type_name, "nationCode": nation})
    target = normalized(term)
    exact_codes = [i for i in candidates if target in {normalized(i["code"]), normalized(i.get("reutersCode") or "")}]
    exact_names = [i for i in candidates if normalized(i["name"]) == target]
    exact = exact_codes or exact_names
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        world = [i for i in exact if i.get("typeCode") == "WORLD_INDEX"]
        if len(world) == 1:
            return world[0]
        if world:
            exact = world
            if len(exact) == 1:
                return exact[0]
        indices = [i for i in exact if i.get("category") == "index"]
        if len(indices) == 1:
            return indices[0]
        if indices:
            exact = indices
    choices = exact or candidates
    if exact_only:
        raise ProviderError("not_found")
    if not choices or term[:1].isdigit() and not exact_codes:
        raise ProviderError("not_found")
    return choices[0]


def market_metadata(item):
    kind = "index" if item["category"] == "index" else "item"
    type_code = item.get("typeCode")
    if kind == "index":
        if type_code == "INDEX":
            exchange, scope = "KRX", "domestic"
        elif type_code == "WORLD_INDEX":
            exchange, scope = INDEX_EXCHANGES.get(item["code"].lstrip(".")), "foreign"
        elif type_code == "WORLD_FUTURES":
            exchange, scope, kind = "CME", "foreign", "futures"
        else:
            raise ProviderError("unsupported_market")
    else:
        exchange = type_code
        scope = "domestic" if item.get("nationCode") == "KOR" else "foreign"
    details = EXCHANGES.get(exchange)
    if details is None:
        raise ProviderError("unsupported_market")
    nation, timezone, currency = details
    if kind == "item" and item.get("nationCode") != nation:
        raise ProviderError("unsupported_market")
    api_code = item["code"] if scope == "domestic" else item.get("reutersCode") or item["code"]
    return {"scope": scope, "kind": kind, "exchange": exchange, "api_code": api_code,
            "timezone": timezone, "currency": "포인트" if kind == "index" else currency}


def finite_number(value, *, positive=False, signed=False):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    if positive:
        in_range = number > 0
    elif signed:
        in_range = True
    else:
        in_range = number >= 0
    return number if math.isfinite(number) and abs(number) <= 1e15 and in_range else None


def parse_snapshot(payload, item, metadata):
    result = payload.get("result")
    if payload.get("isSuccess") is not True or not isinstance(result, dict):
        raise ProviderError("upstream_invalid")
    if (result.get("code") != metadata["api_code"] or result.get("infoType") != metadata["kind"]
            or result.get("periodType") != "day"):
        raise ProviderError("upstream_invalid")
    rows = result.get("priceInfos")
    if not isinstance(rows, list) or len(rows) > MAX_POINTS:
        raise ProviderError("upstream_invalid")
    if not rows:
        raise ProviderError("no_data")
    zone = ZoneInfo(metadata["timezone"])
    points, previous_stamp = [], None
    for row in rows:
        if not isinstance(row, dict):
            raise ProviderError("upstream_invalid")
        price = finite_number(row.get("currentPrice"), positive=True)
        raw_stamp = row.get("localDateTime")
        if price is None or not isinstance(raw_stamp, str) or not re.fullmatch(r"[0-9]{14}", raw_stamp):
            raise ProviderError("upstream_invalid")
        try:
            stamp = datetime.strptime(raw_stamp, "%Y%m%d%H%M%S").replace(tzinfo=zone)
        except ValueError:
            raise ProviderError("upstream_invalid") from None
        if previous_stamp is not None and stamp <= previous_stamp:
            raise ProviderError("upstream_invalid")
        previous_stamp = stamp
        points.append({"time": stamp.isoformat(), "price": price,
                       "volume": finite_number(row.get("accumulatedTradingVolume"))})
    volumes = [point["volume"] for point in points]
    usable_volume = (result.get("hasVolume") is True and all(v is not None for v in volumes)
                     and all(b >= a for a, b in zip(volumes, volumes[1:])))
    if not usable_volume:
        for point in points:
            point["volume"] = None
    scope, kind = metadata["scope"], metadata["kind"]
    section = "domestic" if scope == "domestic" else "worldstock"
    segment = {"index": "index", "futures": "futures"}.get(kind, "stock")
    decimals = result.get("decimalUnit")
    if type(decimals) is not int or not 0 <= decimals <= 8:
        raise ProviderError("upstream_invalid")
    market_status = result.get("marketStatus")
    if market_status not in {"OPEN", "CLOSE", "CLOSED"} | EXTENDED_MARKET_STATUSES:
        market_status = "UNKNOWN"
    snapshot = {"name": item["name"], "code": item["code"], "api_code": metadata["api_code"], "market": str(item.get("typeName") or metadata["exchange"]),
            "exchange": metadata["exchange"], "scope": scope, "kind": kind if kind in {"index", "futures"} else "stock", "currency": metadata["currency"], "timezone": metadata["timezone"],
            "market_status": market_status, "source_url": f"https://m.stock.naver.com/{section}/{segment}/{quote(metadata['api_code'], safe='')}/total",
            "as_of": points[-1]["time"], "previous_close": finite_number(result.get("lastClosePrice"), positive=True),
            "current_price": points[-1]["price"], "decimal_unit": decimals, "points": points,
            "volume_kind": "cumulative" if usable_volume else None}
    session = krx_session(snapshot)
    if session is not None:
        snapshot["session"] = session
        regular = regular_close_price(snapshot)
        if regular is not None:
            snapshot["regular_close"] = regular
    return snapshot


def krx_session(snapshot):
    """Return KRX_AFTERMARKET for live domestic stocks in 16:00-20:00 KST.

    The Naver domestic chart is KRX-based (closeTime 20:00 during the
    session) with marketStatus OPEN through aftermarket. Indices stay CLOSE,
    ETFs stay regularMarket/CLOSE, so only OPEN domestic stocks qualify.
    """
    try:
        if (not isinstance(snapshot, dict) or snapshot.get("scope") != "domestic"
                or snapshot.get("kind") != "stock" or snapshot.get("timezone") != "Asia/Seoul"
                or snapshot.get("market_status") != "OPEN"):
            return None
        moment = datetime.fromisoformat(snapshot["as_of"]).astimezone(ZoneInfo("Asia/Seoul"))
        minutes = moment.hour * 60 + moment.minute
        if KRX_AFTERMARKET_START_MINUTES <= minutes < KRX_AFTERMARKET_END_MINUTES:
            return "KRX_AFTERMARKET"
        return None
    except (KeyError, TypeError, ValueError):
        return None


def regular_close_price(snapshot):
    """Last tick at or before 15:30 KST on the as_of date; None when absent."""
    try:
        points = snapshot.get("points")
        if not isinstance(points, list) or not points:
            return None
        zone = ZoneInfo(snapshot.get("timezone") or "Asia/Seoul")
        as_of = datetime.fromisoformat(snapshot["as_of"]).astimezone(zone)
        regular = None
        for point in points:
            moment = datetime.fromisoformat(point["time"]).astimezone(zone)
            if moment.date() != as_of.date():
                continue
            if moment.hour * 60 + moment.minute <= KRX_REGULAR_CLOSE_MINUTES:
                price = finite_number(point.get("price"), positive=True)
                if price is not None:
                    regular = price
        return regular
    except (KeyError, TypeError, ValueError):
        return None


def regular_session_candle(rows, day, close):
    """Build the KRX regular-session candle from validated full-day minutes."""
    start, auction, end = day + '090000', day + '152000', day + '153000'
    # Minute trades run through 15:19. The closing auction prints at 15:30.
    session = [row for row in rows if start <= row['localDateTime'] < auction or row['localDateTime'] == end]
    if (len(session) != 381 or session[0]['localDateTime'] != start or session[-1]['localDateTime'] != end
            or any(not row['localDateTime'].endswith('00') for row in session)):
        return None
    opened = finite_number(session[0].get('openPrice'), positive=True)
    highs = [finite_number(row.get('highPrice'), positive=True) for row in session]
    lows = [finite_number(row.get('lowPrice'), positive=True) for row in session]
    if opened is None or any(low is None or high is None or low > high for low, high in zip(lows, highs)):
        return None
    low, high = min(lows), max(highs)
    if not low <= min(opened, close) <= max(opened, close) <= high:
        return None
    return {'date': day, 'open': opened, 'close': close, 'low': low, 'high': high, 'volume': None}


PREMARKET_FRESH_SECONDS = 30 * 60
PREMARKET_FUTURE_TOLERANCE = 60


def parse_comma_price(value, *, signed=False):
    """Naver basic quote strings like "270,000", "-1.77" or "6,963.95" to (value, decimals)."""
    if isinstance(value, bool) or not isinstance(value, str):
        return None
    if signed and value.startswith("-"):
        body, sign = value[1:], -1
    else:
        body, sign = value, 1
    if not re.fullmatch(r"[0-9]{1,3}(,[0-9]{3})*(\.[0-9]+)?|[0-9]+(\.[0-9]+)?", body):
        return None
    text = body.replace(",", "")
    try:
        number = sign * float(text)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(number) or not abs(number) <= 1e15:
        return None
    if not signed and not number > 0:
        return None
    decimals = len(text.split(".")[1]) if "." in text else 0
    if not 0 <= decimals <= 8:
        return None
    return number, decimals


def parse_basic_quote(payload, api_code):
    """Quote metadata from the basic endpoint (no intraday series)."""
    if not isinstance(payload, dict) or payload.get("isSuccess") is not True:
        raise ProviderError("upstream_invalid")
    result = payload.get("result")
    if not isinstance(result, dict) or result.get("reutersCode") != api_code:
        raise ProviderError("upstream_invalid")
    close = parse_comma_price(result.get("closePrice"))
    delta = parse_comma_price(result.get("compareToPreviousClosePrice"), signed=True)
    if close is None:
        raise ProviderError("upstream_invalid")
    current, decimals = close
    magnitude = abs(delta[0]) if delta is not None else None
    block = result.get("compareToPreviousPrice")
    name = block.get("name") if isinstance(block, dict) else None
    code = block.get("code") if isinstance(block, dict) else None
    if magnitude is None:
        previous = None
    elif name == "RISING" or code == "2":
        previous = round(current - magnitude, decimals)
    elif name == "FALLING" or code == "5":
        previous = round(current + magnitude, decimals)
    elif magnitude == 0:
        previous = current
    else:
        raise ProviderError("upstream_invalid")
    if previous is not None and (not math.isfinite(previous) or not 0 < previous <= 1e15):
        raise ProviderError("upstream_invalid")
    market_status = result.get("marketStatus")
    if market_status not in {"OPEN", "CLOSE", "CLOSED", "PRE", "PRE_MARKET", "PREOPEN", "POST", "AFTER", "AFTER_MARKET"}:
        market_status = "UNKNOWN"
    stamp = result.get("localTradedAt")
    if not isinstance(stamp, str):
        raise ProviderError("upstream_invalid")
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        raise ProviderError("upstream_invalid") from None
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ProviderError("upstream_invalid")
    return {"current": current, "previous": previous, "decimals": decimals,
            "market_status": market_status, "as_of": moment.isoformat()}


def parse_bytime_ticks(payload, zone_name):
    """Domestic minute bars from domesticPriceByTime; per-minute volume is dropped."""
    if not isinstance(payload, dict) or payload.get("isSuccess") is not True:
        raise ProviderError("upstream_invalid")
    rows = payload.get("result")
    if not isinstance(rows, list) or len(rows) > MAX_POINTS:
        raise ProviderError("upstream_invalid")
    if not rows:
        raise ProviderError("no_data")
    zone = ZoneInfo(zone_name)
    points, previous_stamp = [], None
    for row in rows:
        if not isinstance(row, dict):
            raise ProviderError("upstream_invalid")
        price = finite_number(row.get("currentPrice"), positive=True)
        raw_stamp = row.get("localDateTime")
        if price is None or not isinstance(raw_stamp, str) or not re.fullmatch(r"[0-9]{14}", raw_stamp):
            raise ProviderError("upstream_invalid")
        try:
            stamp = datetime.strptime(raw_stamp, "%Y%m%d%H%M%S").replace(tzinfo=zone)
        except ValueError:
            raise ProviderError("upstream_invalid") from None
        if previous_stamp is not None and stamp <= previous_stamp:
            raise ProviderError("upstream_invalid")
        previous_stamp = stamp
        points.append({"time": stamp.isoformat(), "price": price, "volume": None})
    return points


def parse_fxrate(payload):
    """Hana notice-round FX series from the exchangeRate/day endpoint."""
    if not isinstance(payload, dict) or payload.get("isSuccess") is not True:
        raise ProviderError("upstream_invalid")
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ProviderError("upstream_invalid")
    infos = result.get("priceInfos")
    previous = finite_number(result.get("lastClosingPrice"), positive=True)
    if not isinstance(infos, list) or not infos or len(infos) > MAX_POINTS or previous is None:
        raise ProviderError("upstream_invalid")
    zone = ZoneInfo("Asia/Seoul")
    ticks, previous_stamp = [], None
    for row in infos:
        if not isinstance(row, dict):
            raise ProviderError("upstream_invalid")
        price = finite_number(row.get("currentPrice"), positive=True)
        raw_stamp = row.get("tradeBaseAt")
        if price is None or not isinstance(raw_stamp, str) or not re.fullmatch(r"[0-9]{14}", raw_stamp):
            raise ProviderError("upstream_invalid")
        try:
            stamp = datetime.strptime(raw_stamp, "%Y%m%d%H%M%S").replace(tzinfo=zone)
        except ValueError:
            raise ProviderError("upstream_invalid") from None
        if previous_stamp is not None and stamp <= previous_stamp:
            raise ProviderError("upstream_invalid")
        previous_stamp = stamp
        ticks.append({"price": price, "time": stamp.isoformat(), "volume": None})
    return ticks, previous


def parse_over_market(result, *, closed_snapshot=None):
    """Return a fresh extended quote or a verified completed US after-hours quote.

    A completed quote must use the same regular close already verified by the caller.
    """
    if not isinstance(result, dict):
        return None
    block = result.get("overMarketPriceInfo")
    if not isinstance(block, dict):
        return None
    session = block.get("tradingSessionType")
    if session not in {"PRE_MARKET", "AFTER_MARKET"}:
        return None
    status = block.get("overMarketStatus")
    completed = closed_snapshot is not None and session == "AFTER_MARKET" and status == "CLOSE"
    if status != "OPEN" and not completed:
        return None
    price = finite_number(block.get("overPrice"), positive=True)
    if price is None:
        parsed = parse_comma_price(block.get("overPrice"))
        price = parsed[0] if parsed is not None and parsed[0] > 0 else None
    stamp = block.get("localTradedAt")
    if price is None or not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if moment.tzinfo is None or moment.utcoffset() is None:
        return None
    now = datetime.now(timezone.utc)
    if completed:
        close_at = datetime.fromisoformat(closed_snapshot["as_of"])
        if not close_at < moment <= now or moment.astimezone(close_at.tzinfo).date() != close_at.date():
            return None
        close = closed_snapshot["current_price"]
        delta = round(price - close, closed_snapshot["decimal_unit"])
        return {"price": price, "delta": delta, "percent": delta / close * 100,
                "as_of": moment.isoformat(), "session": session, "completed": True}
    age = (now - moment).total_seconds()
    if not -PREMARKET_FUTURE_TOLERANCE <= age <= PREMARKET_FRESH_SECONDS:
        return None
    delta = finite_number(block.get("compareToPreviousClosePrice"), signed=True)
    if delta is None:
        parsed = parse_comma_price(block.get("compareToPreviousClosePrice"), signed=True)
        delta = parsed[0] if parsed is not None else None
    percent = finite_number(block.get("fluctuationsRatio"), signed=True)
    if delta is None or percent is None:
        delta = percent = None
    return {"price": price, "delta": delta, "percent": percent,
            "as_of": moment.isoformat(), "session": session}


def is_extended_session(snapshot):
    return bool(snapshot.get("premarket") or snapshot.get("session") == "KRX_AFTERMARKET"
                or snapshot.get("market_status") in EXTENDED_MARKET_STATUSES)


def image_url_from_metadata(payload, snapshot):
    """Use Naver's actual mini URL; never infer color from a quote delta.

    Official basic metadata provides dayUpTablet for domestic stocks/indices,
    foreign stocks and foreign indices. Even unchanged stocks use this key.
    """
    if not isinstance(payload, dict) or not isinstance(snapshot, dict):
        raise ProviderError("chart_image_unavailable")
    scope, kind, code = (snapshot.get(k) for k in ("scope", "kind", "api_code"))
    if scope not in {"domestic", "foreign"} or kind not in {"stock", "index", "futures"} or not isinstance(code, str) or not CODE.fullmatch(code):
        raise ProviderError("chart_image_unavailable")
    result = payload.get("result") if isinstance(payload, dict) else None
    if payload.get("isSuccess") is not True or not isinstance(result, dict) or result.get("reutersCode") != code:
        raise ProviderError("chart_image_unavailable")
    info = result.get("imageChartUrlInfo")
    mini = info.get("mini") if isinstance(info, dict) else None
    url = mini.get("dayUpTablet") if isinstance(mini, dict) else None
    if not isinstance(url, str):
        raise ProviderError("chart_image_unavailable")
    prefix = ("/chart/mobile/mini/" if scope == "domestic" else
              "/chart/mobile/world/item/day/" if kind == "stock" else "/chart/mobile/world/day/")
    expected = {f"https://{IMAGE_HOST}{prefix}{code}_end_up_tablet.png"}
    if scope == "domestic" and kind == "stock":
        expected.add(f"https://{IMAGE_HOST}/chart/mobile/mini/krx/{code}_end_up_tablet.png")
    if url not in expected:
        raise ProviderError("chart_image_unavailable")
    return url


def validate_png(data):
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ProviderError("chart_image_unavailable")
    try:
        from PIL import Image
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
            if (image.format != "PNG" or not 16 <= width <= 2048 or not 16 <= height <= 1024
                    or width * height > MAX_IMAGE_PIXELS or getattr(image, "is_animated", False)):
                raise ProviderError("chart_image_unavailable")
            image.verify()
    except ProviderError:
        raise
    except Exception:
        raise ProviderError("chart_image_unavailable") from None
    return data


async def fetch_chart_image(snapshot):
    """Fetch the official mini PNG unchanged, using a separate keyless client."""
    try:
        scope, kind, code = (snapshot.get(k) for k in ("scope", "kind", "api_code"))
        if scope not in {"domestic", "foreign"} or kind not in {"stock", "index", "futures"} or not isinstance(code, str) or not CODE.fullmatch(code):
            raise ProviderError("chart_image_unavailable")
        import aiohttp
        async with asyncio.timeout(IMAGE_TIMEOUT):
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                                             cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
                                             headers={"User-Agent": "Mozilla/5.0", "Referer": "https://m.stock.naver.com/"}) as session:
                metadata = await get_json(session, BASIC_URL.format(scope=scope), {"code": code, "endType": kind})
                url = image_url_from_metadata(metadata, snapshot)
                async with session.get(url, allow_redirects=False) as response:
                    if response.status != 200 or response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "image/png":
                        raise ProviderError("chart_image_unavailable")
                    if response.content_length is not None and response.content_length > MAX_BYTES:
                        raise ProviderError("chart_image_unavailable")
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        data.extend(chunk)
                        if len(data) > MAX_BYTES:
                            raise ProviderError("chart_image_unavailable")
                return validate_png(bytes(data))
    except ProviderError:
        raise ProviderError("chart_image_unavailable") from None
    except Exception:
        raise ProviderError("chart_image_unavailable") from None


def parse_daily_candles(payload):
    """Validate daily OHLC rows (exchange-local ascending dates) for plotting."""
    if not isinstance(payload, list):
        raise ProviderError("upstream_invalid")
    if not payload:
        raise ProviderError("no_data")
    if len(payload) > MAX_CANDLE_SPAN_DAYS + 31:
        raise ProviderError("upstream_invalid")
    rows, previous = [], None
    for entry in payload:
        if not isinstance(entry, dict):
            raise ProviderError("upstream_invalid")
        date = entry.get("localDate")
        if not isinstance(date, str) or not re.fullmatch(r"[0-9]{8}", date):
            raise ProviderError("upstream_invalid")
        try:
            datetime.strptime(date, "%Y%m%d")
        except ValueError:
            raise ProviderError("upstream_invalid") from None
        prices = {key: finite_number(entry.get(key), positive=True)
                  for key in ("openPrice", "highPrice", "lowPrice", "closePrice")}
        if any(value is None for value in prices.values()):
            raise ProviderError("upstream_invalid")
        if not (prices["lowPrice"] <= min(prices["openPrice"], prices["closePrice"])
                and max(prices["openPrice"], prices["closePrice"]) <= prices["highPrice"]):
            raise ProviderError("upstream_invalid")
        if previous is not None and date <= previous:
            raise ProviderError("upstream_invalid")
        previous = date
        rows.append({"date": date, "open": prices["openPrice"], "high": prices["highPrice"],
                     "low": prices["lowPrice"], "close": prices["closePrice"],
                     "volume": finite_volume(entry.get("accumulatedTradingVolume"))})
    if len(rows) < 1:
        raise ProviderError("no_data")
    rows = rows[-DAILY_SESSIONS:]
    if any(row["volume"] is None for row in rows):
        for row in rows:
            row["volume"] = None
    return rows


def finite_volume(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or not 0 <= value <= 1e15:
        return None
    return float(value)


def candle_window(timezone_name):
    try:
        zone = ZoneInfo(timezone_name)
    except (ValueError, Exception):
        raise ProviderError("upstream_invalid")
    end = datetime.now(zone).date() + timedelta(days=1)
    start = end - timedelta(days=CANDLE_WINDOW_DAYS)
    return start.strftime("%Y%m%d"), end.strftime("%Y%m%d")


def format_summary(snapshot):
    if snapshot.get('provider') == 'kis_dashboard':
        stamp = datetime.fromisoformat(snapshot['as_of']).strftime('%m/%d %H:%M KST')
        return (f"코스피200 야간선물 ({snapshot['code']})은 {snapshot['current_price']:,.2f}포인트다냐.\n"
                f"주간 종가 대비 {snapshot['night_change']:+,.2f} ({snapshot['night_percent']:+.2f}%)다냐.\n"
                f"조회 {stamp} · [KIS 시세 대시보드]({NIGHT_SOURCE})")

    price = snapshot["current_price"]
    decimals = snapshot["decimal_unit"]
    currency = snapshot.get("currency")
    unit = {"KRW": "원", "포인트": "포인트"}.get(currency, currency)
    price_text = f"{price:,.{decimals}f}" + (f" {unit}" if unit else " (통화 미확인)")
    extra = snapshot.get("premarket")
    if (snapshot.get("scope") == "domestic" and isinstance(extra, dict)
            and extra.get("session") == "PRE_MARKET"):
        pre_text = f"{extra['price']:,.{decimals}f}" + (f" {unit}" if unit else "")
        lines = [f"{snapshot['name']} ({snapshot['code']} · {snapshot['market']}) 장전 프리마켓 시세다냐.",
                 f"프리마켓 현재가는 {pre_text}이다냐."]
        if isinstance(extra.get("delta"), (int, float)) and isinstance(extra.get("percent"), (int, float)):
            lines.append(f"전일 종가 대비 {extra['delta']:+,.{decimals}f} ({extra['percent']:+.2f}%)이다냐.")
        lines.append(f"전일 종가는 {price_text}이다냐.")
        lines.append(f"자료 기준은 {extra['as_of']} (Asia/Seoul), 프리마켓 거래 중이다냐.")
        return "\n".join(lines)
    lines = [f"{snapshot['name']} ({snapshot['code']} · {snapshot['market']}) 시세다냐.",
             f"마지막 관측값은 {price_text}이다냐."]
    baseline = finite_number(snapshot.get("previous_close"), positive=True)
    if baseline is not None:
        delta = price - baseline
        percent = delta / baseline * 100
        if math.isfinite(percent):
            lines.append(f"전일 종가 대비 {delta:+,.{decimals}f} ({percent:+.2f}%)이다냐.")
        else:
            lines.append("전일 대비 계산 범위를 확인하지 못해 등락률은 표시하지 않는다냐.")
    else:
        lines.append("전일 종가가 없어 등락률은 표시하지 않는다냐.")
    if snapshot.get("volume_kind") == "cumulative":
        volume = finite_number(snapshot["points"][-1].get("volume"))
        if volume is not None:
            lines.append(f"네이버 제공 누적 거래량은 {volume:,.0f}이다냐.")
    if snapshot.get("session") == "KRX_AFTERMARKET":
        status = "KRX 애프터마켓"
    else:
        status = {"OPEN": "장중", "CLOSE": "장마감", "CLOSED": "장마감", "PRE": "장전", "PRE_MARKET": "장전", "PREOPEN": "장전",
                  "POST": "장후", "AFTER": "장후", "AFTER_MARKET": "장후"}.get(snapshot["market_status"], "시장 상태 미확인")
    lines.append(f"자료 기준은 {snapshot['as_of']} ({snapshot['timezone']}), {status}이다냐.")
    if snapshot.get("session") == "KRX_AFTERMARKET":
        regular = finite_number(snapshot.get("regular_close"), positive=True)
        if regular is not None:
            delta = price - regular
            percent = delta / regular * 100
            if math.isfinite(percent):
                lines.append(f"정규장 종가 대비 {delta:+,.{decimals}f} ({percent:+.2f}%)이며 유동성이 낮아 참고용이다냐.")
            else:
                lines.append("정규장 대비 계산 범위를 확인하지 못해 애프터 등락률은 표시하지 않는다냐.")
        else:
            lines.append("정규장 종가를 확인하지 못해 애프터 등락률은 표시하지 않는다냐.")
    extra = snapshot.get("premarket")
    if isinstance(extra, dict):
        label = {"PRE_MARKET": "프리마켓", "AFTER_MARKET": "애프터마켓"}.get(extra.get("session"), "시간외")
        pre_text = f"{extra['price']:,.{decimals}f}" + (f" {unit}" if unit else "")
        change = ""
        if isinstance(extra.get("delta"), (int, float)) and isinstance(extra.get("percent"), (int, float)):
            change = f" ({extra['delta']:+,.{decimals}f}, {extra['percent']:+.2f}%)"
        if extra.get("completed"):
            lines.append(f"{label} 마지막 체결가는 {pre_text}{change}이다냐. 기준 {extra['as_of']}이다냐.")
        else:
            lines.append(f"{label} 현재가는 {pre_text}{change}이다냐. 기준 {extra['as_of']}이다냐.")
    return "\n".join(lines)


async def fetch_fx_snapshot(code):
    name, display = MARKET_META[code]
    cached = QUOTE_CACHE.get(("marketindex", code))
    if cached is not None:
        return {"ok": True, "snapshot": cached}
    try:
        import aiohttp
        async with asyncio.timeout(TOTAL_TIMEOUT):
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                                             cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
                                             headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0",
                                                      "Referer": "https://m.stock.naver.com/"}) as session:
                payload = await get_json(session, FXRATE_URL,
                                         {"currency": FX_CURRENCIES[code], "bankType": FX_BANK})
                ticks, previous = parse_fxrate(payload)
    except ProviderError as exc:
        return error_result(exc.category)
    except (TimeoutError, OSError):
        return error_result("upstream_unavailable")
    except Exception:
        return error_result("upstream_invalid")
    snapshot = {"name": name, "code": display, "market": "외환시장", "currency": "KRW",
                "timezone": "Asia/Seoul", "market_status": "UNKNOWN", "as_of": ticks[-1]["time"],
                "points": ticks, "previous_close": previous,
                "current_price": ticks[-1]["price"],
                "decimal_unit": 2, "text_only": len(ticks) < 2}
    QUOTE_CACHE.put(("marketindex", code), snapshot)
    return {"ok": True, "snapshot": snapshot}


def candle_segment_for(metadata):
    return {"index": "index", "futures": "futures"}.get(metadata["kind"], "item")


async def fetch_long_candles(session, metadata, period):
    provider_period = PROVIDER_PERIODS[period]
    segment = candle_segment_for(metadata)
    code = metadata["api_code"]
    payload = await get_json(session, CANDLE_SERIES_URL.format(scope=metadata["scope"], segment=segment, code=code),
                             {"periodType": provider_period})
    rows = payload.get("priceInfos")
    if (payload.get("code") != code or payload.get("infoType") != segment
            or payload.get("periodType") != provider_period or not isinstance(rows, list)
            or len(rows) > MAX_CANDLE_SPAN_DAYS + 31):
        raise ProviderError("upstream_invalid")
    return parse_daily_candles(rows[-DAILY_SESSIONS:])


async def fetch_daily_candles(session, metadata):
    import aiohttp
    start, end = candle_window(metadata["timezone"])
    try:
        rows = await get_list(session, CANDLE_URL.format(scope=metadata["scope"], segment=candle_segment_for(metadata),
                                                        code=metadata["api_code"]),
                              {"startDateTime": start, "endDateTime": end})
        return parse_daily_candles(rows)
    except (ProviderError, TimeoutError, OSError, aiohttp.ClientError):
        return []


async def fetch_domestic_snapshot(session, item, metadata, *, include_candles=True):
    """Domestic stocks/indices via basic metadata plus minute bars.

    The legacy domestic intraday route is gone (404 since 2026-09-21);
    per-minute volume is not cumulative, so it is dropped. The headline
    quote stays the last minute bar to keep price/time/points consistent.
    """
    basic = await get_json(session, BASIC_URL.format(scope="domestic"),
                           {"code": metadata["api_code"],
                            "endType": "stock" if metadata["kind"] == "item" else metadata["kind"]})
    headline = parse_basic_quote(basic, metadata["api_code"])
    ticks = await get_json(session, BYTIME_URL,
                           {"chartInfoType": metadata["kind"], "reutersCode": metadata["api_code"],
                            "timeFrame": "minute"})
    try:
        points = parse_bytime_ticks(ticks, metadata["timezone"])
    except ProviderError as exc:
        # Naver may return no minute bars before the 09:00 KST open.
        if exc.category != "no_data":
            raise
        points = None
    candles = await fetch_daily_candles(session, metadata) if include_candles else []
    previous_close = headline["previous"]
    has_minute_points = points is not None
    if points is None:
        zone = ZoneInfo(metadata["timezone"])
        last_day = datetime.fromisoformat(headline["as_of"]).astimezone(zone).strftime("%Y%m%d")
        points = [{"time": datetime.strptime(row["date"] + "153000", "%Y%m%d%H%M%S").replace(tzinfo=zone).isoformat(),
                   "price": row["close"], "volume": None} for row in candles if row["date"] < last_day]
        points.append({"time": headline["as_of"], "price": headline["current"], "volume": None})
    page_segment = "index" if metadata["kind"] == "index" else "stock"
    kind = metadata["kind"] if metadata["kind"] in {"index", "futures"} else "stock"
    snapshot = {"name": item["name"], "code": item["code"], "api_code": metadata["api_code"],
            "market": str(item.get("typeName") or metadata["exchange"]),
            "exchange": metadata["exchange"], "scope": "domestic", "kind": kind, "currency": metadata["currency"],
            "timezone": metadata["timezone"],
            "market_status": headline["market_status"],
            "source_url": f"https://m.stock.naver.com/domestic/{page_segment}/{quote(metadata['api_code'], safe='')}/total",
            "as_of": points[-1]["time"], "previous_close": previous_close,
            "current_price": points[-1]["price"], "decimal_unit": headline["decimals"], "points": points,
            "volume_kind": None}
    session_kind = krx_session(snapshot)
    if session_kind is not None:
        snapshot["session"] = session_kind
    snapshot["candles"] = candles
    extended = parse_over_market(basic.get("result") if isinstance(basic, dict) else None)
    if extended is not None and (extended["session"] != "PRE_MARKET"
            or datetime.fromisoformat(extended["as_of"]) > datetime.fromisoformat(snapshot["as_of"])):
        snapshot["premarket"] = extended
    if (has_minute_points and kind == "stock"
            and (session_kind or snapshot.get("premarket") or headline["market_status"] != "OPEN")):
        regular = regular_close_price(snapshot)
        if regular is not None:
            snapshot["regular_close"] = regular
            if include_candles:
                trade_day = snapshot["as_of"][:10].replace('-', '')
                candle = regular_session_candle(ticks["result"], trade_day, regular)
                if candle is not None:
                    snapshot["regular_candle"] = candle
    return snapshot


def apply_foreign_close(snapshot, basic):
    if snapshot["market_status"] not in {"CLOSE", "CLOSED"}:
        return False
    headline = parse_basic_quote(basic, snapshot["api_code"])
    if headline["market_status"] not in {"CLOSE", "CLOSED"}:
        return False
    zone = ZoneInfo(snapshot["timezone"])
    last = datetime.fromisoformat(snapshot["as_of"]).astimezone(zone)
    close = datetime.fromisoformat(headline["as_of"]).astimezone(zone)
    if close.date() != last.date() or close < last:
        return False
    snapshot.update(current_price=headline["current"], previous_close=headline["previous"] or snapshot["previous_close"],
                    as_of=close.isoformat(), decimal_unit=headline["decimals"])
    if close == last:
        snapshot["points"][-1]["price"] = headline["current"]
    return True


async def fetch_foreign_over_market(session, snapshot, timeout):
    import aiohttp
    code = snapshot["api_code"]
    try:
        async with asyncio.timeout(timeout):
            payload = await get_json(session, FOREIGN_POLL_URL + code, {})
        rows = payload.get("datas")
        if not isinstance(rows, list) or len(rows) != 1:
            return None
        row = rows[0]
        headline = parse_basic_quote({"isSuccess": True, "result": row}, code)
        if (headline["market_status"] not in {"CLOSE", "CLOSED"}
                or headline["current"] != snapshot["current_price"]
                or datetime.fromisoformat(headline["as_of"]) != datetime.fromisoformat(snapshot["as_of"])):
            return None
        return parse_over_market(row, closed_snapshot=snapshot)
    except (ProviderError, TimeoutError, OSError, aiohttp.ClientError):
        return None


async def fetch_foreign_snapshot(session, item, metadata, *, include_candles=True, deadline=None):
    params = {"code": metadata["api_code"], "chartInfoType": metadata["kind"], "scriptChartType": "day"}
    if metadata["kind"] == "item":
        params["stockExchangeType"] = metadata["exchange"]
    payload = await get_json(session, CHART_URL.format(scope="foreign"), params)
    snapshot = parse_snapshot(payload, item, metadata)
    verified_close = False
    if metadata["kind"] == "item" and snapshot.get("market_status") != "OPEN":
        try:
            basic = await get_json(session, BASIC_URL.format(scope="foreign"),
                                   {"code": metadata["api_code"], "endType": "stock"})
            result = basic.get("result")
            if basic.get("isSuccess") is True and isinstance(result, dict) and result.get("reutersCode") == metadata["api_code"]:
                extended = parse_over_market(result)
                if extended is not None:
                    snapshot["premarket"] = extended
                verified_close = apply_foreign_close(snapshot, basic)
        except Exception:
            pass
    if include_candles:
        candles = snapshot["candles"] = await fetch_daily_candles(session, metadata)
        timeout = min(2, deadline - asyncio.get_running_loop().time()) if deadline is not None else 2
        if (timeout > 0 and verified_close and not snapshot.get("premarket") and snapshot["currency"] == "USD"
                and snapshot["timezone"] == "America/New_York" and candles
                and candles[-1]["date"] == snapshot["as_of"][:10].replace("-", "")
                and candles[-1]["close"] == snapshot["current_price"]):
            extended = await fetch_foreign_over_market(session, snapshot, timeout)
            if extended is not None:
                snapshot["premarket"] = extended
    return snapshot


async def fetch_snapshot(term, *, include_candles=True, exact_only=False, candle_period=None):
    if not isinstance(term, str) or not TERM.fullmatch(term):
        return error_result("invalid_symbol")
    if candle_period is not None and candle_period not in PROVIDER_PERIODS:
        return error_result("upstream_invalid")
    term = ALIASES.get(term.casefold(), term)
    if term == "KOSPI200_NIGHT":
        return await fetch_night_snapshot()
    if term in MARKET_META:
        return await fetch_fx_snapshot(term)
    try:
        import aiohttp
        async with asyncio.timeout(TOTAL_TIMEOUT) as budget:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                                             cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
                                             headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0",
                                                      "Referer": "https://m.stock.naver.com/"}) as session:
                name_key = (term.casefold(), exact_only)
                item = NAME_CACHE.get(name_key)
                if item is None:
                    item = choose_symbol(await get_json(session, AC_URL, {"q": term, "target": "stock,index"}),
                                         term, exact_only=exact_only)
                    NAME_CACHE.put(name_key, item)
                metadata = market_metadata(item)
                key = (metadata["scope"], metadata["kind"], metadata["api_code"], metadata["exchange"],
                       include_candles, candle_period)
                snapshot = QUOTE_CACHE.get(key)
                if snapshot is None:
                    daily = include_candles and candle_period is None
                    if metadata["scope"] == "domestic":
                        snapshot = await fetch_domestic_snapshot(session, item, metadata, include_candles=daily)
                    else:
                        snapshot = await fetch_foreign_snapshot(session, item, metadata, include_candles=daily,
                                                                deadline=budget.when() - 0.05)
                    if candle_period is not None:
                        try:
                            snapshot["candles"] = await fetch_long_candles(session, metadata, candle_period)
                        except (ProviderError, TimeoutError, OSError, aiohttp.ClientError):
                            snapshot["candles"] = []
                    QUOTE_CACHE.put(key, snapshot)
                return {"ok": True, "snapshot": snapshot}
    except ProviderError as exc:
        return error_result(exc.category)
    except (TimeoutError, OSError):
        return error_result("upstream_unavailable")
    except Exception:
        return error_result("upstream_invalid")


def futures_session_candle(row, price, date):
    prices = {key: finite_number(row.get(key), positive=True) for key in ('open', 'high', 'low')}
    if None in prices.values() or not (prices['low'] <= min(prices['open'], price)
                                       <= max(prices['open'], price) <= prices['high']):
        return None
    return {**prices, 'close': price, 'date': date}


def parse_night_snapshot(payload, now=None):
    meta = payload.get('meta')
    rows = payload.get('quotes')
    if (not isinstance(meta, dict) or meta.get('mock') is not False or meta.get('env') != 'real'
            or meta.get('source') != 'KIS inquire-price (FHMIF10000000)'
            or not isinstance(rows, list) or len(rows) > 4):
        raise ProviderError('night_unavailable')
    nights = [r for r in rows if isinstance(r, dict) and r.get('session') == 'night']
    days = [r for r in rows if isinstance(r, dict) and r.get('session') == 'day']
    if len(nights) != 1 or len(days) != 1:
        raise ProviderError('night_unavailable')
    row, day = nights[0], days[0]
    code = row.get('symbol')
    price, baseline = finite_number(row.get('price'), positive=True), finite_number(day.get('price'), positive=True)
    change, percent = finite_number(row.get('change'), signed=True), finite_number(row.get('changeRate'), signed=True)
    if (not isinstance(code, str) or not re.fullmatch(r'A01[0-9]{3}', code) or code != day.get('symbol')
            or None in (price, baseline, change, percent)
            or abs(price - baseline - change) > .011
            or abs(change / baseline * 100 - percent) > .011):
        raise ProviderError('night_unavailable')
    try:
        stamp = datetime.fromisoformat(row['updatedAt'].replace('Z', '+00:00'))
        now = now or datetime.now(timezone.utc)
        if stamp.tzinfo is None or not -30 <= (now - stamp).total_seconds() <= 300:
            raise ValueError()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ProviderError('night_unavailable') from None
    local_stamp = stamp.astimezone(ZoneInfo('Asia/Seoul'))
    stamp = local_stamp.isoformat()
    date = local_stamp.strftime('%Y%m%d')
    candles = (futures_session_candle(day, baseline, date), futures_session_candle(row, price, date))
    return {'provider': 'kis_dashboard', 'name': '코스피200 야간선물', 'code': code,
            'market': 'KRX 야간', 'currency': '포인트', 'timezone': 'Asia/Seoul',
            'kind': 'futures', 'market_status': 'UNKNOWN', 'as_of': stamp,
            'points': [{'time': stamp, 'price': price, 'volume': None}],
            'current_price': price, 'previous_close': baseline, 'decimal_unit': 2,
            'night_change': change, 'night_percent': percent,
            'session_candles': candles if all(candles) else None, 'text_only': not all(candles),
            'source_url': NIGHT_SOURCE}


async def fetch_night_snapshot():
    cached = QUOTE_CACHE.get(('night', 'KOSPI200'))
    if cached is not None:
        return {'ok': True, 'snapshot': cached}
    try:
        import aiohttp
        async with asyncio.timeout(TOTAL_TIMEOUT):
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                    cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
                    headers={'Accept': 'application/json', 'User-Agent': 'Mozilla/5.0'}) as session:
                snapshot = parse_night_snapshot(await get_json(session, NIGHT_URL, {}))
        QUOTE_CACHE.put(('night', 'KOSPI200'), snapshot)
        return {'ok': True, 'snapshot': snapshot}
    except Exception:
        return error_result('night_unavailable')
