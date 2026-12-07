"""Single-symbol, keyless Upbit crypto quotes for the external Discord relay.

Only $BTC, $ETH, and $USDT (plus their Korean/English aliases) resolve here.
The public ticker supplies the latest price and previous close; the public
candles supply up to 20 bars drawn locally by stock_chart. No
caller URL, credential, redirect, or model input is accepted here.
"""
import asyncio
from collections import OrderedDict
import copy
import math
import re
import time
from datetime import datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

TICKER_URL = "https://api.upbit.com/v1/ticker"
CANDLES_URL = "https://api.upbit.com/v1/candles/days"
CANDLE_URLS = {
    "day": CANDLES_URL,
    "week": "https://api.upbit.com/v1/candles/weeks",
    "month": "https://api.upbit.com/v1/candles/months",
    "year": "https://api.upbit.com/v1/candles/years",
}
CANDLE_COUNT = 20
MAX_BYTES = 256 * 1024
REQUEST_TIMEOUT = 5
TOTAL_TIMEOUT = 12
ZONE = "Asia/Seoul"

CRYPTO_META = {
    "KRW-BTC": ("비트코인", "BTC", 0),
    "KRW-ETH": ("이더리움", "ETH", 0),
    "KRW-USDT": ("테더", "USDT", 0),
}
ALIASES = {
    "btc": "KRW-BTC", "비트코인": "KRW-BTC", "bitcoin": "KRW-BTC",
    "eth": "KRW-ETH", "이더리움": "KRW-ETH", "이더": "KRW-ETH",
    "ethereum": "KRW-ETH",
    "usdt": "KRW-USDT", "테더": "KRW-USDT", "tether": "KRW-USDT",
}
ERRORS = {
    "invalid_symbol": "코인명이나 티커를 하나만 적어달라냐.",
    "not_found": "지원하는 코인은 $BTC, $ETH, $USDT뿐이다냐.",
    "no_data": "표시할 시세 관측값이 없다냐. 잠시 후 다시 불러달라냐.",
    "upstream_invalid": "업비트 시세 응답을 확인하지 못해 차트를 만들 수 없다냐.",
    "upstream_unavailable": "지금 업비트에 연결할 수 없다냐. 잠시 후 다시 불러달라냐.",
}


class ProviderError(Exception):
    def __init__(self, category):
        self.category = category if category in ERRORS else "upstream_invalid"
        super().__init__()


def error_result(category):
    return {"ok": False, "error_category": category, "error_text": ERRORS[category]}


def is_crypto_term(term):
    return isinstance(term, str) and term.casefold() in ALIASES


def resolve_market(term):
    if not isinstance(term, str):
        raise ProviderError("invalid_symbol")
    market = ALIASES.get(term.casefold())
    if market is None:
        raise ProviderError("not_found")
    return market


class TTLCache:
    def __init__(self, ttl, capacity=16, clock=time.monotonic):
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


QUOTE_CACHE = TTLCache(45, capacity=16)


def validate_target(url, params):
    if not isinstance(url, str) or not isinstance(params, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in params.items()):
        raise ProviderError("upstream_invalid")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != "api.upbit.com"
            or parsed.port not in (None, 443) or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment):
        raise ProviderError("upstream_invalid")
    if url == TICKER_URL:
        if set(params) != {"markets"} or params["markets"] not in CRYPTO_META:
            raise ProviderError("upstream_invalid")
        return
    if url in CANDLE_URLS.values():
        if (set(params) != {"market", "count"}
                or params["market"] not in CRYPTO_META
                or params["count"] != str(CANDLE_COUNT)):
            raise ProviderError("upstream_invalid")
        return
    raise ProviderError("upstream_invalid")


async def get_list(session, url, params):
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
            try:
                import json
                payload = json.loads(body)
            except (ValueError, UnicodeError):
                raise ProviderError("upstream_invalid") from None
            if not isinstance(payload, list):
                raise ProviderError("upstream_invalid")
            return payload


def finite_price(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and 0 < number <= 1e15 else None


def parse_ticker(payload, market):
    if not isinstance(payload, list) or len(payload) != 1:
        raise ProviderError("upstream_invalid")
    item = payload[0]
    if not isinstance(item, dict) or item.get("market") != market:
        raise ProviderError("upstream_invalid")
    price = finite_price(item.get("trade_price"))
    previous = finite_price(item.get("prev_closing_price"))
    stamp = item.get("trade_timestamp")
    if (price is None or previous is None or isinstance(stamp, bool)
            or not isinstance(stamp, int) or not 10 ** 12 <= stamp <= 3 * 10 ** 12):
        raise ProviderError("upstream_invalid")
    try:
        as_of = datetime.fromtimestamp(stamp / 1000, tz=ZoneInfo(ZONE)).replace(microsecond=0).isoformat()
    except (ValueError, OverflowError, OSError):
        raise ProviderError("upstream_invalid") from None
    return {"price": price, "previous_close": previous, "as_of": as_of}


def parse_candles(payload, market, *, period="day"):
    minimum = 2 if period == "day" else 1
    if not isinstance(payload, list) or not minimum <= len(payload) <= CANDLE_COUNT:
        raise ProviderError("no_data" if isinstance(payload, list) and not payload else "upstream_invalid")
    rows = []
    for entry in payload:
        if not isinstance(entry, dict) or entry.get("market") != market:
            raise ProviderError("upstream_invalid")
        prices = {key: finite_price(entry.get(key)) for key in
                  ("opening_price", "high_price", "low_price", "trade_price")}
        if any(value is None for value in prices.values()):
            raise ProviderError("upstream_invalid")
        if not (prices["low_price"] <= min(prices["opening_price"], prices["trade_price"])
                and max(prices["opening_price"], prices["trade_price"]) <= prices["high_price"]):
            raise ProviderError("upstream_invalid")
        stamp = entry.get("candle_date_time_kst")
        if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}", stamp):
            raise ProviderError("upstream_invalid")
        try:
            start = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            raise ProviderError("upstream_invalid") from None
        if period != "day" and (entry.get("first_day_of_period") != start.date().isoformat()
                or period == "week" and start.weekday() != 0
                or period == "month" and start.day != 1
                or period == "year" and (start.month, start.day) != (1, 1)):
            raise ProviderError("upstream_invalid")
        volume = entry.get("candle_acc_trade_volume")
        if isinstance(volume, bool) or not isinstance(volume, (int, float)) or not math.isfinite(volume) or not 0 <= volume <= 1e15:
            raise ProviderError("upstream_invalid")
        rows.append({"date": stamp[:4] + stamp[5:7] + stamp[8:10],
                     "open": prices["opening_price"], "high": prices["high_price"],
                     "low": prices["low_price"], "close": prices["trade_price"],
                     "volume": float(volume), "time": stamp})
    times = [row.pop("time") for row in rows]
    if times != sorted(times, reverse=True) or len(set(times)) != len(times):
        raise ProviderError("upstream_invalid")
    return list(reversed(rows))


def format_summary(snapshot):
    price = snapshot["current_price"]
    decimals = snapshot["decimal_unit"]
    lines = [f"{snapshot['name']} ({snapshot['code']} · 업비트) 시세다냐.",
             f"마지막 관측값은 {price:,.{decimals}f} 원이다냐."]
    baseline = snapshot.get("previous_close")
    if isinstance(baseline, (int, float)) and math.isfinite(baseline) and baseline > 0:
        delta = price - baseline
        percent = delta / baseline * 100
        if math.isfinite(percent):
            lines.append(f"전일 종가 대비 {delta:+,.{decimals}f} ({percent:+.2f}%)이다냐.")
        else:
            lines.append("전일 대비 계산 범위를 확인하지 못해 등락률은 표시하지 않는다냐.")
    else:
        lines.append("전일 종가가 없어 등락률은 표시하지 않는다냐.")
    lines.append(f"자료 기준은 {snapshot['as_of']} ({snapshot['timezone']}), 24시간 거래다냐.")
    return "\n".join(lines)


async def fetch_snapshot(term, *, include_candles=True, candle_period="day"):
    try:
        market = resolve_market(term)
    except ProviderError as exc:
        return error_result(exc.category)
    if candle_period not in CANDLE_URLS:
        return error_result("upstream_invalid")
    cache_key = (market, candle_period if include_candles else None)
    cached = QUOTE_CACHE.get(cache_key)
    if cached is not None:
        return {"ok": True, "snapshot": cached}
    try:
        import aiohttp
        async with asyncio.timeout(TOTAL_TIMEOUT):
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
                                             cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
                                             headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0",
                                                      "Referer": "https://upbit.com/"}) as session:
                ticker = parse_ticker(await get_list(session, TICKER_URL, {"markets": market}), market)
                candles = []
                if include_candles:
                    candles = parse_candles(await get_list(
                        session, CANDLE_URLS[candle_period], {"market": market, "count": str(CANDLE_COUNT)}),
                        market, period=candle_period)
    except ProviderError as exc:
        return error_result(exc.category)
    except (TimeoutError, OSError):
        return error_result("upstream_unavailable")
    except Exception:
        return error_result("upstream_invalid")
    name, code, decimals = CRYPTO_META[market]
    snapshot = {"name": name, "code": code, "api_code": market, "market": "업비트",
                "scope": "crypto", "kind": "crypto", "currency": "KRW", "timezone": ZONE,
                "market_status": "CRYPTO",
                "source_url": f"https://upbit.com/exchange?code=CRIX.UPBIT.{market}",
                "as_of": ticker["as_of"], "previous_close": ticker["previous_close"],
                "current_price": ticker["price"], "decimal_unit": decimals,
                "candles": candles, "volume_kind": "daily"}
    QUOTE_CACHE.put(cache_key, snapshot)
    return {"ok": True, "snapshot": snapshot}
