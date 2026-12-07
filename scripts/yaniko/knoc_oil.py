"""Keyless KNOC daily oil prices for the external Discord relay.

Only the fixed KNOC main page is fetched; its six server-rendered panels are
read in fixed order with unit checks. International barrels move daily, so a
12-hour cache is used. Anything unexpected fails closed.
"""
import asyncio
import re
import time

ENDPOINT = "https://www.knoc.co.kr/"
MAX_BYTES = 256 * 1024
CACHE_TTL = 12 * 3600
OIL_TERMS = frozenset({"유가", "wti", "원유"})

PANELS = (
    ("panel1-1", "휘발유", "원/리터", "국내"),
    ("panel2-1", "두바이유", "$/bbl", "국제"),
    ("panel2-2", "WTI", "$/bbl", "국제"),
    ("panel2-3", "브렌트유", "$/bbl", "국제"),
)

_cache = {"at": 0.0, "text": None}


def is_oil_term(term):
    return isinstance(term, str) and term.casefold() in OIL_TERMS


def parse_panels(raw):
    if not isinstance(raw, (bytes, bytearray)) or not 0 < len(raw) <= MAX_BYTES:
        raise ValueError("oil_size")
    try:
        text = bytes(raw).decode("euc-kr")
    except (UnicodeError, ValueError):
        raise ValueError("oil_encoding")
    items, dates = [], {}
    for pid, label, unit, group in PANELS:
        start = text.find(f'id="{pid}"')
        if start < 0:
            raise ValueError("oil_shape")
        seg = text[start:start + 1500]
        date = re.search(r"(\d{4})\.(\d{2})\.(\d{2})", seg)
        price = re.search(r"<strong>([\d.]+)</strong>", seg)
        mark = re.search(r"<p class=\"unit\">\(([^)]+)\)</p>", seg)
        change = re.search(r"<span class=\"(up|down)\">\s*([\d.]+)</span>", seg)
        if not (date and price and mark):
            raise ValueError("oil_shape")
        if mark.group(1) != unit:
            raise ValueError("oil_unit")
        try:
            value = float(price.group(1))
            delta = float(change.group(2)) if change else 0.0
        except ValueError:
            raise ValueError("oil_shape")
        if not (value > 0 and delta >= 0 and 1 <= int(date.group(2)) <= 12
                and 1 <= int(date.group(3)) <= 31):
            raise ValueError("oil_shape")
        sign = "+" if change and change.group(1) == "up" else "-" if change else ""
        dates[group] = f"{date.group(2)}-{date.group(3)}"
        items.append({"label": label, "price": value, "delta": delta, "sign": sign})
    if set(dates) != {"국내", "국제"}:
        raise ValueError("oil_shape")
    return {"dates": dates, "items": items}


def format_oil(data):
    try:
        items = data["items"]
        dates = data["dates"]
        if len(items) != 4:
            raise ValueError()
        lines = []
        first = items[0]
        lines.append(f"국내 {first['label']} {first['price']:,.2f}원/리터"
                     f"(전일비 {first['sign']}{first['delta']:g})이다냐.")
        rest = ", ".join(f"{item['label']} {item['price']:,.2f}달러/배럴"
                         f"({item['sign']}{item['delta']:g})" for item in items[1:])
        lines.append(rest + "이다냐.")
        lines.append(f"(국내 {dates['국내']}, 국제 {dates['국제']} 기준)이다냐.")
        return "\n".join(lines)
    except (KeyError, TypeError, ValueError):
        raise ValueError("oil_shape")


async def fetch_oil_page():
    import aiohttp
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10), trust_env=False,
                                     headers={"User-Agent": "Mozilla/5.0",
                                              "Accept": "text/html"}) as session:
        async with session.get(ENDPOINT, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("oil_unavailable")
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "text/html":
                raise ValueError("oil_unavailable")
            raw = bytearray()
            async for chunk in response.content.iter_chunked(16384):
                raw.extend(chunk)
                if len(raw) > MAX_BYTES:
                    raise ValueError("oil_size")
            return bytes(raw)


async def oil_reply():
    now = time.monotonic()
    if _cache["text"] is not None and now - _cache["at"] < CACHE_TTL:
        return {"ok": True, "text": _cache["text"], "context": _cache["text"]}
    try:
        text = format_oil(parse_panels(await asyncio.wait_for(fetch_oil_page(), 12)))
    except Exception:
        return {"ok": False, "text": "지금 유가를 가져오지 못했다냐. 잠시 후 다시 불러달라냐."}
    _cache.update(at=now, text=text)
    return {"ok": True, "text": text, "context": text}
