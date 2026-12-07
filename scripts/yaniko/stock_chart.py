"""Compact quote cards with intraday official images or candlesticks.

The intraday asset is decoded with strict bounds and resized proportionally
only. OHLC rows come only from the pinned provider endpoints and are
drawn without smoothing, fills, or logos. Output stays in memory; font paths
are operator configuration, never snapshot-supplied paths.
"""
from datetime import datetime
from io import BytesIO
import math
import re
import warnings
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from PIL import Image, ImageDraw, ImageFont, UnidentifiedImageError

FONT_PATH = '/opt/yaniko-bot-discord-fonts/NanumGothic-Regular.ttf'
BOLD_FONT_PATH = '/opt/yaniko-bot-discord-fonts/NanumGothic-Bold.ttf'
RENDER_SCALE = 16
OUT_SIZE = (800, 240)
WIDTH, HEIGHT = 200 * RENDER_SCALE, 60 * RENDER_SCALE
MAX_PNG = 2 * 1024 * 1024
MAX_IMAGE_PIXELS = 2_000_000
MAX_CANDLES = 60
CANDLE_LABELS = {'day': '일봉', 'week': '주봉', 'month': '월봉', 'year': '연봉'}
EXTENDED_CANDLE_LABELS = {'PRE': '장전', 'PRE_MARKET': '장전', 'PREOPEN': '장전',
                          'POST': '장후', 'AFTER': '장후', 'AFTER_MARKET': '장후', 'KRX_AFTERMARKET': '장후'}
MAX_TICKS = 5000
PLOT_TICKS = 160
SSAA = 8
PLOT_BOX = tuple(value * RENDER_SCALE for value in (76, 18, 196, 48))
DATE_TOP = 50 * RENDER_SCALE
VOLUME_FRACTION = 0.24
INK = '#1B2330'
MUTED = '#4C596A'
GRID = '#DCE4EE'
AXIS = '#C3CFDC'
CLOSE_GUIDE = '#9AA9BB'
UP = '#E34848'
DOWN = '#397BEA'


class ChartDataError(ValueError):
    """Input cannot be represented within the supported card contract."""


def number(value, *, optional=False, signed=False):
    if value is None and optional:
        return None
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not (-1e15 if signed else 0) <= value <= 1e15 or not math.isfinite(value)):
        raise ChartDataError('invalid finite number')
    return float(value)


def label(value, maximum=120):
    if (not isinstance(value, str) or not value.strip() or len(value) > maximum
            or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        raise ChartDataError('invalid label')
    return value.strip()


def timestamp(value):
    try:
        if not isinstance(value, str) or len(value) > 64:
            raise ValueError()
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError()
        return parsed
    except (AttributeError, TypeError, ValueError):
        raise ChartDataError('timezone-aware ISO timestamp required') from None


def validate(snapshot):
    if not isinstance(snapshot, dict):
        raise ChartDataError('snapshot required')
    name, code = label(snapshot.get('name'), 240), label(snapshot.get('code'), 40)
    currency = '통화 미확인' if snapshot.get('currency') is None else label(snapshot['currency'], 20)
    market = label(snapshot.get('exchange') or snapshot.get('market'), 50)
    zone = label(snapshot.get('timezone'), 64)
    try:
        tz = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ChartDataError('invalid timezone') from None
    as_of = timestamp(snapshot.get('as_of')).astimezone(tz)
    status = label(snapshot.get('market_status'), 40)
    kind = snapshot.get('kind', 'stock')
    if kind not in ('stock', 'index', 'crypto', 'futures', 'bond'):
        raise ChartDataError('unsupported asset kind')
    price = number(snapshot.get('current_price'))
    previous_close = number(snapshot.get('previous_close'), optional=True)
    if previous_close == 0:
        previous_close = None
    premarket = None
    extra = snapshot.get('premarket')
    if extra is not None:
        if not isinstance(extra, dict):
            raise ChartDataError('invalid premarket supplement')
        pre_price = number(extra.get('price'))
        if pre_price is None or pre_price <= 0:
            raise ChartDataError('invalid premarket supplement')
        session = label(extra.get('session'), 20)
        if session not in ('PRE_MARKET', 'AFTER_MARKET'):
            raise ChartDataError('invalid premarket supplement')
        delta, percent = extra.get('delta'), extra.get('percent')
        if not ((isinstance(delta, (int, float)) and not isinstance(delta, bool)
                 and isinstance(percent, (int, float)) and not isinstance(percent, bool)
                 and math.isfinite(delta) and math.isfinite(percent))
                or (delta is None and percent is None)):
            raise ChartDataError('invalid premarket supplement')
        premarket = {'price': pre_price, 'delta': delta, 'percent': percent,
                     'as_of': timestamp(extra.get('as_of')), 'session': session,
                     'completed': session == 'AFTER_MARKET' and extra.get('completed') is True}
    session = snapshot.get('session')
    if session is not None:
        session = label(session, 20)
        if session not in ('KRX_AFTERMARKET',):
            raise ChartDataError('invalid session supplement')
    quote_status = premarket['session'] if premarket else session or status
    return {'name': name, 'code': code, 'market': market, 'currency': currency,
            'zone': zone, 'as_of': as_of, 'status': quote_status, 'kind': kind,
            'price': price, 'previous_close': previous_close, 'premarket': premarket,
            'decimal_unit': snapshot.get('decimal_unit') if snapshot.get('provider') == 'naver_market' else None}


def price_text(value, currency, kind):
    value = float(value)
    if kind == 'index' or currency not in ('KRW', '원'):
        decimals = 2 if value >= 1 else min(8, max(4, 3 - math.floor(math.log10(value)))) if value else 2
    else:
        decimals = 0 if value.is_integer() else 2
    if value >= 1e10:
        return f'{value:.3e}'
    return f'{value:,.{decimals}f}'


def fit(draw, text, font, width):
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + '…', font=font) > width:
        text = text[:-1]
    return text + '…'


def quote_fonts(font_path, bold_font_path):
    return {size: ImageFont.truetype(font_path if size <= 6 else bold_font_path, int(size * RENDER_SCALE))
            for size in (5, 5.25, 6, 6.5, 7, 8, 10, 12)}


def name_lines(draw, name, fonts, width):
    if draw.textlength(name, font=fonts[8]) <= width:
        return fonts[8], (name,)
    font = fonts[6.5]
    first = name
    while draw.textlength(first, font=font) > width:
        first = first[:-1]
    if first == name:
        return font, (name,)
    word_end = first.rfind(' ')
    if not name[len(first)].isspace() and word_end >= len(first) // 2:
        first = first[:word_end]
    return font, (first.rstrip(), fit(draw, name[len(first):].lstrip(), font, width))


def draw_price_axis(draw, data, font, box, low, high):
    """Reserve space for price labels and return the shared price projection."""
    left, top, right, bottom = box
    span = high - low
    levels = (low, low + span / 2, high) if span else (low,)
    lower = low - span * 0.11
    if low >= 0:
        lower = max(0, lower)
    upper = high + span * 0.11
    step = span / 2 or abs(high)
    decimals = 0 if data['currency'] in ('KRW', '원') and data['kind'] != 'index' else 2
    if data['currency'] == 'USD' and span >= 50:
        decimals = 0
        levels = tuple(round(value) for value in levels)
    if step > 0:
        decimals = max(decimals, min(8, 1 - math.floor(math.log10(step))))
    labels = [f'{value:.4g}' if value >= 1e10 or 0 < value < 1e-8 else f'{value:,.{decimals}f}' for value in levels]
    if len(set(labels)) != len(labels):
        levels, labels = (levels[1],), (labels[1],)
    rail = right - math.ceil(max(draw.textlength(text, font=font) for text in labels)) - 2 * RENDER_SCALE

    def project(price):
        return bottom - (price - lower) / (upper - lower) * (bottom - top) if upper > lower else (top + bottom) / 2

    stroke = RENDER_SCALE // 4
    draw.line((rail, top, rail, bottom), fill=AXIS, width=stroke)
    for value, text in zip(levels, labels):
        y = project(value)
        draw.line((left, y, rail, y), fill=GRID, width=stroke)
        draw.line((rail, y, rail + RENDER_SCALE, y), fill=AXIS, width=stroke)
        draw.text((right, y), text, font=font, fill=MUTED, anchor='rm')
    return rail, project


def market_status(value):
    return {'OPEN': '장중', 'CLOSE': '장마감', 'CLOSED': '장마감', 'PRE': '개장 전',
            'PREOPEN': '개장 전', 'PRE_MARKET': '프리마켓', 'POST': '애프터마켓',
            'AFTER': '애프터마켓', 'AFTER_MARKET': '애프터마켓', 'KRX_AFTERMARKET': '애프터마켓',
            'CRYPTO': '24시간 거래',
            'NOTICE': '고시환율', 'PUBLISHED': '발표값', 'DELAYED': '지연 시세',
            'UNKNOWN': '시장 상태 미확인'}.get(value.upper(), value)


def decode_chart(chart_png):
    if not isinstance(chart_png, bytes) or not 0 < len(chart_png) <= MAX_PNG:
        raise ChartDataError('bounded PNG bytes required')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(BytesIO(chart_png)) as source:
                if (source.format != 'PNG' or getattr(source, 'n_frames', 1) != 1
                        or not 16 <= source.width <= 2048 or not 16 <= source.height <= 2048
                        or source.width * source.height > MAX_IMAGE_PIXELS):
                    raise ChartDataError('unsupported chart image')
                source.verify()
            with Image.open(BytesIO(chart_png)) as source:
                rgba = source.convert('RGBA')
                image = Image.new('RGBA', rgba.size, 'white')
                image.alpha_composite(rgba)
                return image.convert('RGB')
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError,
            Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ChartDataError('invalid chart PNG') from None


def encode_card(canvas):
    small = canvas.resize(OUT_SIZE, Image.Resampling.LANCZOS)
    output = BytesIO()
    small.save(output, format='PNG', optimize=True)
    raw = output.getvalue()
    if len(raw) > MAX_PNG:
        raise ChartDataError('PNG exceeds size limit')
    return raw


def render_chart(snapshot, chart_png, font_path=FONT_PATH, *, bold_font_path=BOLD_FONT_PATH):
    """Render a stock card with the official intraday image in the plot."""
    data = validate(snapshot)
    original = decode_chart(chart_png)
    fonts = quote_fonts(font_path, bold_font_path)
    canvas = Image.new('RGB', (WIDTH, HEIGHT), 'white')
    draw = ImageDraw.Draw(canvas)
    draw_quote(draw, data, fonts)
    x0, y0, x1, y1 = PLOT_BOX
    scale = min((x1 - x0) / original.width, (y1 - y0) / original.height)
    size = (max(1, round(original.width * scale)), max(1, round(original.height * scale)))
    resized = original.resize(size, Image.Resampling.LANCZOS)
    at = (x0 + ((x1 - x0) - size[0]) // 2, y0 + ((y1 - y0) - size[1]) // 2)
    canvas.paste(resized, at)
    return encode_card(canvas)


def validate_ticks(snapshot, *, historical=False):
    """Chronological observations for the line plot."""
    points = snapshot.get('points')
    if not isinstance(points, list) or not (1 if historical else 2) <= len(points) <= MAX_TICKS:
        raise ChartDataError('chronological ticks required')
    previous = None
    for point in points:
        if not isinstance(point, dict) or set(point) - {'time', 'price', 'volume'}:
            raise ChartDataError('invalid tick')
        moment = timestamp(point.get('time'))
        price = number(point.get('price'), signed=historical)
        if not historical and price <= 0:
            raise ChartDataError('invalid tick')
        if previous is not None and moment <= previous:
            raise ChartDataError('ticks must be chronological')
        previous = moment
    return points


def draw_quote(draw, data, fonts):
    left, room = 6 * RENDER_SCALE, 66 * RENDER_SCALE
    gap = 3 * RENDER_SCALE
    right = PLOT_BOX[2]
    meta_font = fonts[5.25]
    pre = data.get('premarket')
    completed = pre is not None and pre['completed']
    meta_room = (88 if completed else 80) * RENDER_SCALE
    status = '애프터마켓 마감' if completed else market_status(data['status'])
    suffix = f' · {status}'
    identity_room = meta_room - draw.textlength(suffix, font=meta_font)
    if identity_room >= draw.textlength('…', font=meta_font):
        identity = f"{data['code']} · {data['market']}"
        meta = fit(draw, identity, meta_font, identity_room) + suffix
    else:
        meta = fit(draw, status, meta_font, meta_room)
    draw.text((right, 6 * RENDER_SCALE), meta, font=meta_font, fill=MUTED, anchor='ra')
    if pre is None:
        price_value, previous = data['price'], data['previous_close']
        change = percent = None
    else:
        price_value = pre['price']
        change, percent = pre['delta'], pre['percent']
    name = ('KODEX 인버스2X' if data['code'] == '252670'
            and data['name'] == 'KODEX 200선물인버스2X' else data['name'])
    name_width = right - left - 4 * RENDER_SCALE - draw.textlength(meta, font=meta_font)
    name_font, lines = name_lines(draw, name, fonts, name_width)
    name_rows = (3, 10) if len(lines) == 2 else (4 if name_font is fonts[8] else 5,)
    for y, line in zip(name_rows, lines):
        draw.text((left, y * RENDER_SCALE), line, font=name_font, fill=INK)
    unit = '포인트' if data['kind'] == 'index' else {'KRW': '원'}.get(data['currency'], data['currency'])
    value = (f"{price_value:,.{data['decimal_unit']}f}"
             if type(data.get('decimal_unit')) is int and 0 <= data['decimal_unit'] <= 8
             else price_text(price_value, data['currency'], data['kind']))
    unit_width = draw.textlength(unit, font=fonts[6])
    price_font = fonts[12] if draw.textlength(value, font=fonts[12]) + unit_width + gap <= room else fonts[10]
    value = fit(draw, value, price_font, room - unit_width - gap)
    draw.text((left, 38 * RENDER_SCALE), value, font=price_font, fill=INK, anchor='ls')
    draw.text((left + draw.textlength(value, font=price_font) + gap, 38 * RENDER_SCALE), unit, font=fonts[6], fill=INK, anchor='ls')
    if pre is not None and change is None:
        change_text, change_color = '시간외 등락률 미확인', MUTED
    elif pre is None and previous is None:
        change_text, change_color = '전일 종가 없음 · 등락률 미확인', MUTED
    else:
        if change is None or percent is None:
            change = price_value - previous
            percent = change / previous * 100
        sign = '+' if change > 0 else '-' if change < 0 else ''
        rate = f'{percent:+.2f}%' if math.isfinite(percent) else '등락률 미확인'
        amount = (f'{abs(change):,.2f}' if data['currency'] == 'USD' and price_value >= 1 and abs(change) >= 0.01
                  else price_text(abs(change), data['currency'], data['kind']))
        change_text = f"{change * 100:+.2f}bp" if data['kind'] == 'bond' else f"{sign}{amount} ({rate})"
        change_color = UP if change > 0 else DOWN if change < 0 else INK
    change_font = fonts[7]
    if data['kind'] == 'crypto' and draw.textlength(change_text, font=change_font) > room:
        change_font = fonts[6]
    draw.text((left, 44 * RENDER_SCALE), fit(draw, change_text, change_font, room), font=change_font, fill=change_color)
    if completed and data['previous_close']:
        regular_return = (data['price'] / data['previous_close'] - 1) * 100
        if math.isfinite(regular_return):
            text = fit(draw, f'정규장 {regular_return:+.2f}%', fonts[5.25], room)
            draw.text((left, 52 * RENDER_SCALE), text, font=fonts[5.25], fill=MUTED)
    return change_color


def chart_date_label(day, period):
    if period == 'year':
        return day[:4]
    if period == 'month':
        return f'{day[2:4]}-{day[4:6]}'
    return f'{day[4:6]}-{day[6:8]}'


def render_ticks(snapshot, font_path=FONT_PATH, *, bold_font_path=BOLD_FONT_PATH, period=None):
    """Draw a price line from verified intraday or periodic observations."""
    data = validate(snapshot)
    historical = period in ('week', 'month', 'year') and snapshot.get('provider') == 'naver_market'
    points = validate_ticks(snapshot, historical=historical)
    fonts = quote_fonts(font_path, bold_font_path)
    canvas = Image.new('RGB', (WIDTH, HEIGHT), 'white')
    draw = ImageDraw.Draw(canvas)
    change_color = draw_quote(draw, data, fonts)
    x0, y0, x1, y1 = PLOT_BOX
    keep = points if len(points) <= PLOT_TICKS else [
        points[round(index * (len(points) - 1) / (PLOT_TICKS - 1))] for index in range(PLOT_TICKS)]
    prices = [float(point['price']) for point in points]
    x1, project = draw_price_axis(draw, data, fonts[5], (x0, y0, x1, y1), min(prices), max(prices))
    count = len(keep)
    zone = ZoneInfo(data['zone'])
    moments = [timestamp(point['time']).astimezone(zone) for point in keep]
    offsets = [(moment.date() - moments[0].date()).days for moment in moments] if historical else list(range(count))
    span = offsets[-1]
    centers = [x0 + (x1 - x0) * offset / span if span else (x0 + x1) / 2 for offset in offsets]
    line = []
    for x, point in zip(centers, keep):
        line.extend((x, project(float(point['price']))))
    if count > 1:
        draw.line(line, fill=change_color, width=max(2, RENDER_SCALE // 2), joint='curve')
    radius = RENDER_SCALE // 2 + 1
    draw.ellipse((line[-2] - radius, line[-1] - radius, line[-2] + radius, line[-1] + radius),
                 fill=change_color)
    midpoint = min(range(count), key=lambda index: abs(offsets[index] - span * 0.5))
    markers = sorted({0, midpoint, count - 1})
    for rank, index in enumerate(markers):
        moment = moments[index]
        if historical:
            stamped = chart_date_label(moment.strftime('%Y%m%d'), period)
        elif snapshot.get('series_period') == 'daily':
            stamped = moment.strftime('%m-%d')
        else:
            stamped = moment.strftime('%H:%M')
        center = centers[index]
        if len(markers) == 1:
            anchor, at = 'mt', (x0 + x1) / 2
        elif rank == 0:
            anchor, at = 'lt', x0
        elif rank == len(markers) - 1:
            anchor, at = 'rt', x1
        else:
            anchor, at = 'mt', center
        draw.text((at, DATE_TOP), stamped, font=fonts[6], fill=MUTED, anchor=anchor)
    return encode_card(canvas)


def validate_candles(snapshot, *, historical=False):
    """OHLC rows in ascending date order with volume by period."""
    candles = snapshot.get('candles')
    if not isinstance(candles, list) or not 1 <= len(candles) <= MAX_CANDLES:
        raise ChartDataError('1-60 chronological candles required')
    previous = None
    for candle in candles:
        if not isinstance(candle, dict) or set(candle) - {'date', 'open', 'high', 'low', 'close', 'volume'}:
            raise ChartDataError('invalid candle')
        date = candle.get('date')
        if not isinstance(date, str) or not re.fullmatch(r"[0-9]{8}", date):
            raise ChartDataError('invalid candle')
        prices = {}
        for key in ('open', 'high', 'low', 'close'):
            prices[key] = number(candle.get(key), signed=historical)
            if not historical and prices[key] <= 0:
                raise ChartDataError('invalid candle')
        if not (prices['low'] <= min(prices['open'], prices['close'])
                and max(prices['open'], prices['close']) <= prices['high']):
            raise ChartDataError('invalid candle')
        volume = number(candle.get('volume'), optional=True)
        if previous is not None and date <= previous:
            raise ChartDataError('candles must be chronological')
        previous = date
    return candles


def extended_candle(snapshot, data, last):
    """Build a display-only body from the closing baseline and the extended print."""
    scope = snapshot.get('scope')
    if scope not in ('domestic', 'foreign'):
        return None
    quote = data['premarket']
    label = EXTENDED_CANDLE_LABELS.get(data['status'])
    if label is None:
        return None
    price = quote['price'] if quote else data['price']
    close_day = data['as_of'].strftime('%Y%m%d')
    quote_day = quote['as_of'].astimezone(data['as_of'].tzinfo).strftime('%Y%m%d') if quote else close_day
    if price <= 0 or (label == '장전' and last['date'] >= quote_day) or (label == '장후' and last['date'] != quote_day):
        return None
    opened = last['close']
    if scope == 'domestic':
        regular = number(snapshot.get('regular_close'), optional=True)
        if regular and last['date'] == close_day:
            opened = regular
        elif label == '장후':
            return None
    return {'open': opened, 'close': price, 'low': min(opened, price), 'high': max(opened, price),
            'volume': None, 'label': label}


def render_candles(snapshot, font_path=FONT_PATH, *, bold_font_path=BOLD_FONT_PATH, period='day'):
    """Draw one quote card with OHLC and volume at the requested interval."""
    if period not in CANDLE_LABELS:
        raise ChartDataError('unsupported candle period')
    data = validate(snapshot)
    sessions = snapshot.get('session_candles') if snapshot.get('provider') == 'kis_dashboard' else None
    if sessions is not None:
        day, night = (validate_candles({'candles': [row]})[0] for row in sessions)
        candles = [day, night]
        data = {**data, 'market': 'KRX', 'status': '야간 시세'}
    else:
        candles = validate_candles(snapshot, historical=period != 'day' and snapshot.get('provider') == 'naver_market')
    time_off = (period == 'day' and snapshot.get('scope') in ('domestic', 'foreign')
                and data['status'] in EXTENDED_CANDLE_LABELS)
    extended = None
    if time_off:
        latest = candles[-1]
        regular = snapshot.get('regular_candle')
        if regular and regular['date'] == latest['date']:
            latest, = validate_candles({'candles': [regular]})
        candles = [latest]
        extended = extended_candle(snapshot, data, candles[0])
    plot = [*candles, extended] if extended else candles
    fonts = quote_fonts(font_path, bold_font_path)
    canvas = Image.new('RGB', (WIDTH, HEIGHT), 'white')
    draw = ImageDraw.Draw(canvas)
    draw_quote(draw, data, fonts)
    x0, y0, x1, y1 = PLOT_BOX
    show_volume = not time_off and all(candle.get('volume') is not None for candle in candles)
    volume_height = round((y1 - y0) * VOLUME_FRACTION) if show_volume else 0
    top, bottom = y0, y1 - volume_height - (RENDER_SCALE if show_volume else 0)
    low = min(float(candle['low']) for candle in plot)
    high = max(float(candle['high']) for candle in plot)
    x1, project = draw_price_axis(draw, data, fonts[5], (x0, top, x1, bottom), low, high)
    slot = (x1 - x0) / len(plot)
    half_body = max(2, int(slot * 0.28))
    if time_off or sessions is not None:
        half_body = min(5 * RENDER_SCALE, half_body)
    half_volume = max(1, int(slot * 0.16))
    wick = max(2, RENDER_SCALE // 2)
    peak = max((float(candle['volume']) for candle in candles), default=0) if show_volume else 0
    if extended or sessions is not None:
        baseline = candles[0]['close'] if sessions is not None else extended['open']
        level = project(baseline)
        start = round(x0 + slot * 0.5 + half_body + RENDER_SCALE)
        end = round(x0 + slot * 1.5 - half_body - RENDER_SCALE)
        for x in range(start, end, 4 * RENDER_SCALE):
            draw.line((x, level, min(x + 2 * RENDER_SCALE, end), level), fill=CLOSE_GUIDE, width=wick)
    for index, candle in enumerate(plot):
        center = x0 + slot * (index + 0.5)
        color = UP if float(candle['close']) >= float(candle['open']) else DOWN
        y_open, y_close = project(float(candle['open'])), project(float(candle['close']))
        y_high, y_low = project(float(candle['high'])), project(float(candle['low']))
        if candle is extended:
            upper, lower = sorted((y_open, y_close))
            min_height = 3 * RENDER_SCALE // 2
            if lower - upper < min_height:
                if y_close < y_open:
                    lower = upper + min_height
                elif y_close > y_open:
                    upper = lower - min_height
                else:
                    upper, lower = y_close - min_height / 2, y_close + min_height / 2
                    color = MUTED
            draw.rectangle((center - half_body, max(top, upper), center + half_body, min(bottom, lower)), fill=color)
        else:
            draw.line((center, y_high, center, y_low), fill=color, width=wick)
            if y_high == y_low:
                draw.line((center - half_body, y_high, center + half_body, y_high), fill=color, width=wick)
            else:
                upper, lower = sorted((y_open, y_close))
                draw.rectangle((center - half_body, upper, center + half_body, max(lower, upper + 1)), fill=color)
        if show_volume and peak > 0:
            height = round(float(candle['volume']) / peak * volume_height)
            draw.rectangle((center - half_volume, y1 - height, center + half_volume, y1),
                           fill=color, outline=color)
    if extended:
        draw.text((x0 + slot * 1.5, DATE_TOP), extended['label'], font=fonts[6], fill=MUTED, anchor='mt')
    count = len(candles)
    markers = sorted({0, (count - 1) // 2, count - 1})
    for rank, index in enumerate(markers):
        date = candles[index]['date']
        if sessions is not None:
            center = x0 + slot * (index + 0.5)
            draw.text((center, DATE_TOP), ('주간', '야간')[index], font=fonts[6], fill=MUTED, anchor='mt')
            continue
        stamped = chart_date_label(date, period)
        center = x0 + slot * (index + 0.5)
        if len(markers) == 1:
            anchor, at = 'mt', center
        elif rank == 0:
            anchor, at = 'lt', x0
        elif rank == len(markers) - 1:
            anchor, at = 'rt', x1
        else:
            anchor, at = 'mt', center
        draw.text((at, DATE_TOP), stamped, font=fonts[6], fill=MUTED, anchor=anchor)
    return encode_card(canvas)


def render_error_card(message, font_path=FONT_PATH, *, bold_font_path=BOLD_FONT_PATH):
    """Return a neutral guidance card when there is no verified market image."""
    if (not isinstance(message, str) or not message.strip() or len(message) > 1000
            or any((ord(c) < 32 and c not in '\n\t') or 0xD800 <= ord(c) <= 0xDFFF for c in message)):
        raise ChartDataError('bounded plain message required')
    canvas = Image.new('RGB', (WIDTH, HEIGHT), 'white')
    draw = ImageDraw.Draw(canvas)
    title_font = ImageFont.truetype(bold_font_path, 11 * SSAA)
    font = ImageFont.truetype(font_path, 9 * SSAA)
    wrap = WIDTH - 24 * SSAA
    draw.text((12 * SSAA, 10 * SSAA), '종목 조회 안내', font=title_font, fill=INK)
    lines, line = [], ''
    for char in message.strip().replace('\t', ' '):
        if char == '\n':
            lines.append(line)
            line = ''
        elif draw.textlength(line + char, font=font) > wrap:
            lines.append(line)
            line = char
        else:
            line += char
    if line:
        lines.append(line)
    if len(lines) > 4:
        lines = lines[:4]
        lines[-1] = fit(draw, lines[-1] + '…', font, wrap)
    for index, line in enumerate(lines):
        draw.text((12 * SSAA, (34 + index * 17) * SSAA), line, font=font, fill=MUTED)
    return encode_card(canvas)
