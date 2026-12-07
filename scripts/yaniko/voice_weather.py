"""Station observations and neighborhood forecasts for the C6 voice route."""
import asyncio
from datetime import datetime, timedelta
import json
import re
from zoneinfo import ZoneInfo

import weather_hazards

KST = ZoneInfo("Asia/Seoul")
BASE = "https://www.weather.go.kr/w/"
STATIONS = "rest/zone/find/aws-stations.do"
OBSERVATION = "observation/land/aws-obs-data.do"
FORECAST = "wnuri-fct2021/main/digital-forecast.do"
MAX_BYTES = 500_000
DAY_WORDS = {"오늘": 0, "내일": 1, "모레": 2}
ACK = re.compile(r"(?:(?:어|응|네|그래|좋아)\s*)?(?:그렇게|자세히|상세히|더 자세히|시간대별로)\s*(?:해\s*(?:줘|주세요)|알려\s*(?:줘|주세요)|확인해\s*(?:줘|주세요))?")
FOLLOW_DAY = re.compile(r"(오늘|내일|모레)(?:은|는|도)?(?:\s+(?:어때(?:요)?|시간대별로))?")
WEATHER_WORDS = re.compile(r"날씨|기온|강수\s*확률|예보")
FILLER = re.compile(r"오늘|내일|모레|지금|현재|시간대별(?:로)?|시간별(?:로)?|자세히|상세히")
END = re.compile(r"(?:\s*좀)?\s*(?:알려\s*(?:줘|주세요)|확인해\s*(?:줘|주세요)|어때(?:요)?|어떤가요|얼마(?:야|예요))$")
DAY_BLOCK = re.compile(r'<div\s+class="dfs-daily-slide"[^>]*\bdata-date="(\d{4}-\d\d-\d\d)"[^>]*>(.*?)(?=<div\s+class="dfs-daily-slide"|<ul\s+class="right")', re.S)
HOUR_BLOCK = re.compile(r'<ul\s+class="item\s[^"]*"[^>]*\bdata-date="(\d{4}-\d\d-\d\d)"\s+data-time="([0-2]\d:[0-5]\d)"[^>]*>(.*?)</ul>', re.S)
TEMP = r"([−-]?\d{1,2}(?:\.\d)?)\s*℃"


def explicit_request(text):
    route = weather_hazards.plan(text)
    if not route or route["kind"] != "weather" or route["intent"] == "historical" or not WEATHER_WORDS.search(text):
        return None
    core = END.sub("", text).strip()
    core = re.sub(r"(날씨|기온|강수\s*확률|예보)(?:은|는|이|가|을|를)?", " ", core)
    core = FILLER.sub(" ", core)
    region = " ".join(core.split())
    if region and not re.fullmatch(r"[가-힣]{2,12}(?: [가-힣]{2,12})?", region):
        return None
    days = [value for word, value in DAY_WORDS.items() if word in text]
    if len(days) > 1 or route["intent"] == "forecast" and not days and re.search(r"주말|다음|이번|[0-9]일", text):
        return None
    day = days[0] if days else 0
    current_only = bool(re.search(r"지금|현재|기온", text) and not re.search(r"예보|시간|강수", text))
    return {
        "region": region, "day": day,
        "observation": day == 0,
        "forecast": day != 0 or not current_only or "오늘" in text and "날씨" in text,
        "detail": bool(re.search(r"시간|자세|상세", text)),
    }


def request(text, history):
    text = re.sub(r"[,.?!。！？]", "", text).strip()
    if not text or len(text) > 100:
        return None
    day = FOLLOW_DAY.fullmatch(text)
    followup = day or ACK.fullmatch(text)
    if not followup:
        return explicit_request(text)
    for exchange in reversed(history):
        previous = re.sub(r"[,.?!。！？]", "", exchange["user"]).strip()
        saved = explicit_request(previous)
        if saved:
            if day:
                offset = DAY_WORDS[day[1]]
                return {**saved, "day": offset, "observation": offset == 0, "forecast": True,
                        "detail": not FOLLOW_DAY.fullmatch(text) or "시간" in text or saved["detail"]}
            return {**saved, "forecast": True, "detail": True}
        previous_day = FOLLOW_DAY.fullmatch(previous)
        if not (ACK.fullmatch(previous) or previous_day):
            break
        if day is None and previous_day:
            day = previous_day
    return None


async def read(session, endpoint, params):
    async with session.get(BASE + endpoint, params=params, allow_redirects=False) as response:
        response.raise_for_status()
        if response.status != 200:
            raise ValueError("weather_http")
        body = bytearray()
        async for chunk in response.content.iter_chunked(8192):
            body.extend(chunk)
            if len(body) > MAX_BYTES:
                raise ValueError("weather_size")
        return body.decode("utf-8")


def region_token(text):
    return re.sub(r"(?:특별자치시|특별자치도|특별시|광역시|도|시|군|구)$", "", text)


async def find_station(session, region):
    if not region:
        return {"awsId": "400", "nameKo": "강남", "area": "서울 강남구", "code": "1168000000"}
    *provinces, name = region.split()
    name = region_token(name)
    rows = json.loads(await read(session, STATIONS, {"keyword": name}))
    if not isinstance(rows, list):
        return None
    matches = []
    for row in rows:
        if not isinstance(row, dict) or row.get("nameKo") != name:
            continue
        addr = str(row.get("addr", "")).split()
        code = row.get("dongCode")
        station = row.get("awsId")
        if (len(addr) < 2 or not isinstance(code, str) or not re.fullmatch(r"\d{10}", code)
                or not isinstance(station, str) or not re.fullmatch(r"\d{3,4}", station)
                or provinces and region_token(provinces[0]) != region_token(addr[0])):
            continue
        place = region_token(addr[0])
        if place == name:
            area, code = place, code[:2] + "00000000"
        else:
            area, code = f"{place} {addr[1]}", code[:5] + "00000"
        matches.append({"awsId": station, "nameKo": name, "area": area, "code": code})
    return matches[0] if len(matches) == 1 else None


def number(value, low, high):
    text = str(value).replace("−", "-")
    if not re.fullmatch(r"-?\d{1,3}(?:\.\d{1,2})?", text):
        return None
    value = float(text)
    return value if low <= value <= high else None


def parse_observation(data, station, now):
    if data.get("stnId") != station["awsId"] or (data.get("stnInfo") or {}).get("nameKo") != station["nameKo"]:
        return None
    for row in data.get("items", [])[:5]:
        if str(row.get("awsStnId")) != station["awsId"] or row.get("awsTroblKnd"):
            continue
        when = datetime.strptime(row["fullTm"], "%Y년 %m월 %d일 %H시 %M분").replace(tzinfo=KST)
        temp = number(row.get("awsTmp"), -55, 55)
        if temp is not None and timedelta(0) <= now - when <= timedelta(minutes=30):
            return {"when": when, "temperature": temp}
    return None


def parse_forecast(html, code, day, now, detail):
    if f'dongCode={code}#dong/{code}"' not in html or "서비스 이용에 불편" in html:
        return None
    issue = re.search(r"시간별예보\s*:\s*<span>(\d{2})\.(\d{2})\.\([^)]*\)\s*(\d{2}):(\d{2})", html)
    if not issue:
        return None
    month, stamp_day, hour, minute = map(int, issue.groups())
    year = now.year - int(now.month == 1 and month == 12)
    when = datetime(year, month, stamp_day, hour, minute, tzinfo=KST)
    if not timedelta(0) <= now - when <= timedelta(hours=8):
        return None
    block = next((text for valid, text in DAY_BLOCK.findall(html) if valid == day.isoformat()), "")
    if not block:
        return None
    low = re.search(r"최저\s*:\s*</strong><span>" + TEMP, block)
    high = re.search(r"최고\s*:\s*</strong><span>" + TEMP, block)
    sky = tuple(dict.fromkeys(re.findall(r'title="(?:오전|오후) 날씨 ([가-힣 ]{1,14})"', block)))
    rain = [int(pop) for pop in re.findall(r"강수확률</strong><span>(\d{1,3})%", block) if int(pop) <= 100]
    forecast = {"when": when, "valid": day, "low": number(low[1], -55, 55) if low else None,
                "high": number(high[1], -55, 55) if high else None,
                "sky": sky, "rain": max(rain) if rain else None, "hours": []}
    if forecast["low"] is not None and forecast["high"] is not None and forecast["low"] > forecast["high"]:
        return None
    if detail:
        for valid, stamp, values in HOUR_BLOCK.findall(html):
            if valid != day.isoformat() or stamp not in {"06:00", "09:00", "12:00", "15:00", "18:00", "21:00"}:
                continue
            if day == now.date() and int(stamp[:2]) < now.hour:
                continue
            temp = re.search(r'class="hid feel">\s*' + TEMP, values)
            value = number(temp[1], -55, 55) if temp else None
            if value is not None:
                forecast["hours"].append((int(stamp[:2]), value))
        forecast["hours"] = forecast["hours"][:3]
    if all(forecast[key] is None for key in ("low", "high", "rain")) and not sky and not forecast["hours"]:
        return None
    return forecast


def degrees(temp):
    return ("영하 " if temp < 0 else "") + f"{abs(temp):g}도"


def format_reply(area, observation, forecast, wanted):
    parts = []
    if observation:
        when = observation["when"]
        parts.append(f"{area}는 {when.hour}시 {when.minute}분 기상청 관측 기준 {degrees(observation['temperature'])}예요.")
    if forecast:
        when, valid = forecast["when"], forecast["valid"]
        values = []
        for label, key in (("최저", "low"), ("최고", "high")):
            if forecast[key] is not None:
                values.append(f"{label} {degrees(forecast[key])}")
        if forecast["rain"] is not None:
            values.append(f"강수 확률은 최고 {forecast['rain']}퍼센트")
        if forecast["sky"]:
            values.append("에서 ".join(forecast["sky"]))
        prefix = "" if observation else area + " "
        if values:
            ending = "이에요" if values[-1].endswith(("음", "림", "눈")) else "예요"
            parts.append(f"{prefix}{valid.month}월 {valid.day}일 예보는 " + ", ".join(values) + ending + ".")
        if forecast["hours"]:
            parts.append("시간별 예보 기온은 " + ", ".join(
                f"{hour}시 {degrees(temp)}" for hour, temp in forecast["hours"]) + "예요.")
        parts.append(f"{when.month}월 {when.day}일 {when.hour}시 {when.minute}분 기상청 발표 기준이에요.")
    if parts and wanted["observation"] and not observation:
        parts.append("최신 관측 기온은 확인하지 못했어요.")
    if parts and wanted["forecast"] and not forecast:
        parts.append("동네예보는 확인하지 못했어요.")
    return " ".join(parts)


async def lookup(wanted, now):
    import aiohttp

    async def observe(station):
        raw = await read(session, OBSERVATION, {
            "stnId": station["awsId"], "db": "MINDB_01M", "tm": now.strftime("%Y.%m.%d %H:%M"),
        })
        return parse_observation(json.loads(raw), station, now)

    async def forecast(station):
        raw = await read(session, FORECAST, {"code": station["code"], "hr1": "Y", "unit": "m/s"})
        return parse_forecast(raw, station["code"], now.date() + timedelta(days=wanted["day"]), now, wanted["detail"])

    async def get(fn, station):
        try:
            return await fn(station)
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
            return None

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2.5),
                                         cookie_jar=aiohttp.DummyCookieJar(), trust_env=False) as session:
            station = await find_station(session, wanted["region"])
            if not station:
                return ""
            tasks = {"observation": observe, "forecast": forecast}
            requested = [name for name in tasks if wanted[name]]
            result = dict(zip(requested, await asyncio.gather(*(get(tasks[name], station) for name in requested))))
            return format_reply(station["area"], result.get("observation"), result.get("forecast"), wanted)
    except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
        return ""
