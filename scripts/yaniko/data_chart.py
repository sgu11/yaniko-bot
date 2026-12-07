"""Bounded public market history and in-memory charts for model tools.

Only the operator-owned Naver instrument registry selects network destinations.
Rendering consumes ordinary arrays; neither entrypoint executes caller code or
writes an artifact to disk. Error responses contain fixed categories only.
"""
import base64
import calendar
from datetime import date, datetime
from io import BytesIO
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

KST = ZoneInfo('Asia/Seoul')
PAGE_SIZE = 60
MAX_PAGES = 32
HISTORY_TIMEOUT = 20
RESPONSE_BYTES = 2 * 1024 * 1024
TOTAL_BYTES = 8 * 1024 * 1024
MAX_POINTS = 2000
MAX_PNG = 1024 * 1024
WIDTH, HEIGHT = 1200, 640
BASE = 'https://stock.naver.com/api/securityService/marketindex'


class _Failure(Exception):
    def __init__(self, category):
        self.category = category


def _fail(category):
    raise _Failure(category)


def _label(value, maximum, *, empty=False):
    if (not isinstance(value, str) or len(value) > maximum
            or not empty and not value.strip()
            or any(ord(c) < 32 or 127 <= ord(c) <= 159
                   or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        _fail('invalid_arguments')
    return value.strip()


def _number(value, *, positive=False):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or abs(value) > 1e15
            or positive and value <= 0):
        _fail('invalid_data')
    return float(value)


def _day(value):
    if not isinstance(value, str) or re.fullmatch(r'\d{4}-\d{2}-\d{2}', value) is None:
        _fail('invalid_arguments')
    try:
        return date.fromisoformat(value)
    except ValueError:
        _fail('invalid_arguments')


def _years_before(day, years):
    year = day.year - years
    if year < 1:
        _fail('invalid_arguments')
    return date(year, day.month, min(day.day, calendar.monthrange(year, day.month)[1]))


def _history_day(value, zone):
    if isinstance(value, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return _day(value)
    try:
        if not isinstance(value, str) or len(value) > 64:
            _fail('invalid_history')
        moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if moment.tzinfo is None or moment.utcoffset() is None:
            _fail('invalid_history')
        return moment.astimezone(zone).date()
    except (TypeError, ValueError):
        _fail('invalid_history')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class _PublicNaver:
    def __init__(self):
        self.deadline = time.monotonic() + HISTORY_TIMEOUT
        self.bytes = 0
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def get(self, suffix, params=None):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            _fail('history_timeout')
        url = BASE + suffix
        if params:
            url += '?' + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json',
            'Referer': 'https://stock.naver.com/',
        })
        try:
            with self.opener.open(request, timeout=min(8, remaining)) as response:
                if response.status != 200 or response.headers.get_content_type() != 'application/json':
                    _fail('history_unavailable')
                body = bytearray()
                while True:
                    if time.monotonic() >= self.deadline:
                        _fail('history_timeout')
                    chunk = response.read1(65536)
                    if not chunk:
                        break
                    body.extend(chunk)
                    self.bytes += len(chunk)
                    if len(body) > RESPONSE_BYTES or self.bytes > TOTAL_BYTES:
                        _fail('history_size_limit')
            if time.monotonic() >= self.deadline:
                _fail('history_timeout')
            return json.loads(body)
        except _Failure:
            raise
        except (TimeoutError, OSError, urllib.error.URLError):
            _fail('history_unavailable')
        except (ValueError, UnicodeError):
            _fail('invalid_history')


def history(args):
    """Fetch a complete date-bounded series from the fixed Naver registry.

    Args: symbol, start_date, end_date. Dates are inclusive calendar dates in
    the source's publication calendar, not interpolated trading sessions.
    """
    try:
        if not isinstance(args, dict) or set(args) != {'symbol', 'start_date', 'end_date'}:
            _fail('invalid_arguments')
        symbol = _label(args['symbol'], 80)
        start, end = _day(args['start_date']), _day(args['end_date'])
        today = datetime.now(KST).date()
        if start >= end or end > today or start < _years_before(end, 5):
            _fail('invalid_arguments')
        import naver_market as market
        code = market.resolve(symbol)
        if code is None or code not in market.INSTRUMENTS:
            _fail('unsupported_symbol')
        category, _unit = market.INSTRUMENTS[code]
        suffix = '/' + category + '/' + urllib.parse.quote(code, safe='')
        client = _PublicNaver()
        if category == 'bond':
            candidates = client.get('/bond/nation/USA', {'sortType': 'maturityDesc'})
            if not isinstance(candidates, list) or len(candidates) > 100:
                _fail('invalid_history')
            matches = [row for row in candidates if isinstance(row, dict) and row.get('reutersCode') == code]
            if len(matches) != 1:
                _fail('invalid_history')
            payload = matches[0]
        else:
            payload = client.get(suffix)
        try:
            snapshot = market.parse_quote(payload, code)
            source_zone = ZoneInfo(snapshot['timezone'])
            quote_day = datetime.fromisoformat(snapshot['as_of']).astimezone(source_zone).date()
        except (KeyError, TypeError, ValueError):
            _fail('invalid_history')
        quote = payload.get('exchangeInfo') if category == 'exchange' else payload
        hana = (category == 'exchange' and isinstance(quote, dict)
                and quote.get('priceDataType') == 'NOTICE_ROUND'
                and '하나' in str(quote.get('description', ''))
                and '고시' in str(quote.get('description', '')))
        if category == 'exchange' and not hana:
            _fail('invalid_history')
        points, seen, previous = [], set(), None
        newest = None
        covered = False
        for page in range(1, MAX_PAGES + 1):
            rows = client.get(suffix + '/prices', {'page': page, 'pageSize': PAGE_SIZE})
            if not isinstance(rows, list) or not 1 <= len(rows) <= PAGE_SIZE:
                _fail('incomplete_history')
            for row in rows:
                if not isinstance(row, dict):
                    _fail('invalid_history')
                try:
                    day = _history_day(row.get('localTradedAt'), source_zone)
                except _Failure:
                    _fail('invalid_history')
                if day > today or day in seen or previous is not None and day >= previous:
                    _fail('invalid_history')
                raw_price = row.get('closePrice')
                if (isinstance(raw_price, bool) or not isinstance(raw_price, (str, int, float))
                        or re.fullmatch(r'\d+(?:\.\d+)?', str(raw_price).replace(',', '')) is None):
                    _fail('invalid_history')
                try:
                    value = _number(float(str(raw_price).replace(',', '')), positive=True)
                except (ValueError, _Failure):
                    _fail('invalid_history')
                newest = day if newest is None else newest
                previous = day
                seen.add(day)
                if start <= day <= end:
                    points.append({'date': day.isoformat(), 'value': value})
            if previous <= start:
                covered = True
                break
            if len(rows) != PAGE_SIZE:
                _fail('incomplete_history')
        if not covered or len(points) < 2:
            _fail('incomplete_history')
        if abs((newest - quote_day).days) > 1 or (today - newest).days > 14:
            _fail('incomplete_history')
        points.reverse()
        first, last = _day(points[0]['date']), _day(points[-1]['date'])
        if (first - start).days > 14 or (end - last).days > 14:
            _fail('incomplete_history')
        if any((_day(b['date']) - _day(a['date'])).days > 14 for a, b in zip(points, points[1:])):
            _fail('incomplete_history')
        return {'ok': True, 'code': code, 'name': snapshot['name'], 'unit': snapshot['currency'],
                'source_url': snapshot['source_url'],
                'source_label': '네이버 시장지표 · 하나은행 고시환율' if hana else '네이버 시장지표',
                'series_basis': '발표일별 closePrice 관측값', 'as_of': snapshot['as_of'],
                'requested_start': start.isoformat(), 'requested_end': end.isoformat(),
                'first_date': first.isoformat(), 'last_date': last.isoformat(),
                'points': points, 'count': len(points)}
    except _Failure as exc:
        return {'ok': False, 'error_category': exc.category}
    except Exception:
        return {'ok': False, 'error_category': 'history_unavailable'}


def _fit(draw, text, font, width):
    if draw.textlength(text, font=font) <= width:
        return text
    while text and draw.textlength(text + '…', font=font) > width:
        text = text[:-1]
    return text + '…'


def _axis_number(value, span):
    magnitude = abs(value)
    if magnitude >= 10_000_000 or 0 < magnitude < 0.001:
        return f'{value:.3g}'
    digits = 0 if span >= 100 else 2 if span >= 1 else 4
    return f'{value:,.{digits}f}'


def render(args):
    """Render generic line/bar arrays into one bounded PNG, entirely in memory."""
    try:
        fields = {'title', 'x_label', 'y_label', 'chart_type', 'source_label', 'points'}
        if not isinstance(args, dict) or set(args) - fields or not {'title', 'chart_type', 'points'} <= set(args):
            _fail('invalid_arguments')
        title = _label(args['title'], 160)
        x_label = _label(args.get('x_label', ''), 80, empty=True)
        y_label = _label(args.get('y_label', ''), 80, empty=True)
        source = _label(args.get('source_label', ''), 180)
        kind, rows = args['chart_type'], args['points']
        if kind not in ('line', 'bar') or not isinstance(rows, list) or not 2 <= len(rows) <= MAX_POINTS:
            _fail('invalid_arguments')
        labels, values = [], []
        for point in rows:
            if not isinstance(point, dict) or set(point) != {'x', 'y'}:
                _fail('invalid_arguments')
            labels.append(_label(point['x'], 80))
            values.append(_number(point['y']))
        date_flags = [re.fullmatch(r'\d{4}-\d{2}-\d{2}', label) is not None for label in labels]
        dated = any(date_flags)
        if dated and not all(date_flags):
            _fail('invalid_arguments')
        if dated:
            dates = [_day(label) for label in labels]
            if any(a >= b for a, b in zip(dates, dates[1:])):
                _fail('invalid_arguments')
            coordinates = [day.toordinal() for day in dates]
        else:
            coordinates = list(range(len(rows)))
        from PIL import Image, ImageDraw, ImageFont
        from stock_chart import FONT_PATH, BOLD_FONT_PATH
        try:
            fonts = {size: ImageFont.truetype(BOLD_FONT_PATH if size >= 22 else FONT_PATH, size)
                     for size in (14, 16, 18, 22, 28)}
        except (OSError, ValueError):
            _fail('font_unavailable')
        image = Image.new('RGB', (WIDTH, HEIGHT), '#FFFFFF')
        draw = ImageDraw.Draw(image)
        ink, muted, grid, accent = '#1B2330', '#526174', '#E3E8EF', '#2463B4'
        left, top, right, bottom = 135, 125, WIDTH - 55, HEIGHT - 120
        draw.text((left, 20), _fit(draw, title, fonts[28], right - left), font=fonts[28], fill=ink)
        draw.text((left, 70), _fit(draw, y_label, fonts[18], right - left), font=fonts[18], fill=muted)
        low, high = min(values), max(values)
        if kind == 'bar':
            low, high = min(0, low), max(0, high)
        span = high - low
        padding = span * 0.08 if span else max(abs(low) * 0.05, 1)
        low, high = low - padding, high + padding
        span = high - low
        project_y = lambda value: bottom - (value - low) / span * (bottom - top)
        x_min, x_max = coordinates[0], coordinates[-1]
        inset = min(20, (right - left) / len(rows) / 2) if kind == 'bar' else 0
        project_x = lambda value: left + inset + (value - x_min) / (x_max - x_min) * (right - left - 2 * inset)
        for index in range(6):
            value = low + span * index / 5
            y = project_y(value)
            draw.line((left, y, right, y), fill=grid, width=1)
            draw.text((left - 14, y), _axis_number(value, span), font=fonts[16], fill=muted, anchor='rm')
        draw.line((left, top, left, bottom, right, bottom), fill=muted, width=1)
        plotted = [(project_x(x), project_y(y)) for x, y in zip(coordinates, values)]
        if kind == 'line':
            draw.line(plotted, fill=accent, width=3, joint='curve')
            if len(plotted) <= 60:
                for x, y in plotted:
                    draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=accent)
        else:
            separation = min(b - a for a, b in zip(coordinates, coordinates[1:]))
            half = max(0.3, min(25, abs(project_x(x_min + separation) - project_x(x_min)) * 0.35))
            baseline = project_y(0)
            draw.line((left, baseline, right, baseline), fill=muted, width=1)
            for (x, y), value in zip(plotted, values):
                draw.rectangle((x - half, min(y, baseline), x + half, max(y, baseline)),
                               fill=accent if value >= 0 else '#CC4C50')
        ticks = sorted({round(index * (len(rows) - 1) / 4) for index in range(5)})
        for index in ticks:
            x = project_x(coordinates[index])
            text = labels[index]
            text = _fit(draw, text, fonts[14], 160)
            draw.line((x, bottom, x, bottom + 6), fill=muted, width=1)
            anchor = 'lt' if index == 0 else 'rt' if index == len(rows) - 1 else 'mt'
            draw.text((x, bottom + 13), text, font=fonts[14], fill=muted, anchor=anchor)
        draw.text(((left + right) / 2, HEIGHT - 65), _fit(draw, x_label, fonts[18], right - left),
                  font=fonts[18], fill=muted, anchor='mt')
        draw.text((left, HEIGHT - 26), _fit(draw, source, fonts[14], right - left), font=fonts[14], fill=muted)
        buffer = BytesIO()
        image.save(buffer, format='PNG', compress_level=6)
        png = buffer.getvalue()
        if not 0 < len(png) <= MAX_PNG:
            _fail('image_size_limit')
        return {'ok': True, 'image': {'mime': 'image/png', 'b64': base64.b64encode(png).decode('ascii')},
                'title': title, 'chart_type': kind, 'x_label': x_label, 'y_label': y_label,
                'source_label': source, 'count': len(rows), 'width': WIDTH, 'height': HEIGHT,
                'date_axis': dated}
    except _Failure as exc:
        return {'ok': False, 'error_category': exc.category}
    except Exception:
        return {'ok': False, 'error_category': 'render_failed'}
