import asyncio
import copy
from datetime import datetime
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

SOURCE = Path(__file__).resolve().parents[1] / 'scripts/yaniko/naver_stock.py'
SPEC = importlib.util.spec_from_file_location('hermes_naver_stock', SOURCE)
naver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(naver)


def symbol(code='005930', name='삼성전자', exchange='KOSPI', nation='KOR', kind='stock', reuters=None):
    return dict(code=code, name=name, typeCode=exchange, typeName=exchange, nationCode=nation,
                category=kind, reutersCode=reuters or code)


def chart(item=None, **overrides):
    item = item or symbol()
    metadata = naver.market_metadata(item)
    result = dict(code=metadata['api_code'], infoType=metadata['kind'], periodType='day',
                  stockExchangeType=metadata['exchange'], decimalUnit=2, marketStatus='CLOSE',
                  lastClosePrice='100.25', hasVolume=True, tradeBaseAt='20260904',
                  priceInfos=[dict(localDateTime='20260904155900', currentPrice='101.25', accumulatedTradingVolume=100),
                              dict(localDateTime='20260904160000', currentPrice='102.75', accumulatedTradingVolume=150)])
    result.update(overrides)
    return dict(isSuccess=True, result=result)


def basic(code='005930', close='269,000', compare='8,000', direction=('2', 'RISING'),
          status='OPEN', stamp='2026-09-21T09:19:00+09:00'):
    block = {'code': direction[0], 'text': '상승' if direction[1] == 'RISING' else '하락',
             'name': direction[1]}
    return {'isSuccess': True,
            'result': {'reutersCode': code, 'closePrice': close,
                       'compareToPreviousClosePrice': compare,
                       'compareToPreviousPrice': block, 'marketStatus': status,
                       'localTradedAt': stamp}}


def bytime(stamps=('20260921090000', '20260921091900'), prices=(264500.0, 269000.0)):
    return {'isSuccess': True,
            'result': [dict(localDateTime=stamp, currentPrice=price, openPrice=price,
                            highPrice=price, lowPrice=price, accumulatedTradingVolume=100)
                       for stamp, price in zip(stamps, prices)]}


def fxrate(ticks=(('20260921082415', 1338.2), ('20260921135312', 1345.1)), previous=1351.0):
    return {'isSuccess': True,
            'result': {'tradeBaseAt': '20260921', 'lastTradeBaseAt': '20260920',
                       'lastClosingPrice': previous,
                       'priceInfos': [dict(tradeBaseAt=stamp, currentPrice=price)
                                      for stamp, price in ticks]}}


class ParserTests(unittest.TestCase):
    def test_stock_candle_suffixes_are_case_insensitive_and_single_symbol(self):
        self.assertEqual(naver.parse_request('$삼전 C'), {'ok': True, 'term': '삼전', 'daily': True})
        for suffix, period in [('w', 'week'), ('M', 'month'), ('y', 'year')]:
            self.assertEqual(naver.parse_request(f'$SOXL {suffix}'),
                             {'ok': True, 'term': 'SOXL', 'period': period})
        self.assertIsNone(naver.parse_request('$삼전 y m'))
        self.assertIsNone(naver.parse_request('$SOXL q'))

    def test_money_prose_and_untrusted_urls_are_not_stock_commands(self):
        for text in ('$100', '$1.50', '가격은 $삼성전자 어때', '$삼성전자 주가 알려줘',
                     '$https://example.invalid', '$../secret', '$$(id)', '$', '$AAPL?x=y'):
            with self.subTest(text=text):
                self.assertIsNone(naver.parse_request(text))
        self.assertEqual(naver.parse_request('$삼성전자 $AAPL')['error_category'], 'multiple_symbols')
        self.assertEqual(naver.parse_request('$삼성전자,$AAPL')['error_category'], 'multiple_symbols')

class ResolutionTests(unittest.TestCase):
    def test_upstream_url_never_becomes_a_request_or_source_link(self):
        item = symbol()
        item['url'] = 'http://169.254.169.254/secret'
        chosen = naver.choose_symbol({'items': [item]}, '삼성전자')
        self.assertNotIn('url', chosen)
        snapshot = naver.parse_snapshot(chart(), chosen, naver.market_metadata(chosen))
        self.assertEqual(snapshot['source_url'], 'https://m.stock.naver.com/domestic/stock/005930/total')


def over_block(**overrides):
    from datetime import datetime, timezone as tz
    from zoneinfo import ZoneInfo
    stamp = (datetime.now(ZoneInfo('America/New_York'))).isoformat(timespec='seconds')
    block = {'tradingSessionType': 'PRE_MARKET', 'overMarketStatus': 'OPEN',
             'overPrice': '332.54', 'compareToPreviousClosePrice': '0.27',
             'fluctuationsRatio': '0.06', 'localTradedAt': stamp}
    block.update(overrides)
    return {'overMarketPriceInfo': block}


def daily_row(date='20260911', open=100.0, high=102.0, low=99.0, close=101.0, volume=1000):
    return {'localDate': date, 'openPrice': open, 'highPrice': high,
            'lowPrice': low, 'closePrice': close, 'accumulatedTradingVolume': volume}


def daily_series(count=25, start=20260801):
    from datetime import date, timedelta
    day = date(2026, 8, 1)
    rows = []
    for n in range(count):
        stamp = (day + timedelta(days=n)).strftime('%Y%m%d')
        base = 100.0 + n
        rows.append(daily_row(stamp, base, base + 2, base - 1, base + 1, 1000 + n))
    return rows


class OfficialImageTests(unittest.IsolatedAsyncioTestCase):
    def image_metadata(self, snapshot):
        prefix = ('/chart/mobile/mini/' if snapshot['scope'] == 'domestic' else
                  '/chart/mobile/world/item/day/' if snapshot['kind'] == 'stock' else '/chart/mobile/world/day/')
        url = f'https://financial-vn.pstatic.net{prefix}{snapshot["api_code"]}_end_up_tablet.png'
        return {'isSuccess': True, 'result': {'reutersCode': snapshot['api_code'],
                'imageChartUrlInfo': {'mini': {'dayUpTablet': url}}}}

    def test_image_metadata_cannot_change_host_symbol_color_or_route(self):
        snapshot = dict(scope='domestic', kind='stock', api_code='005930')
        for url in ('http://169.254.169.254/image.png',
                    'https://financial-vn.pstatic.net.evil/chart/mobile/mini/005930_end_up_tablet.png',
                    'https://financial-vn.pstatic.net/chart/mobile/mini/000660_end_up_tablet.png',
                    'https://financial-vn.pstatic.net/chart/mobile/mini/005930_end_down_tablet.png',
                    'https://financial-vn.pstatic.net/chart/mobile/mini/005930_end_up_tablet.png?url=http://evil'):
            payload = self.image_metadata(snapshot)
            payload['result']['imageChartUrlInfo']['mini']['dayUpTablet'] = url
            with self.subTest(url=url), self.assertRaises(naver.ProviderError):
                naver.image_url_from_metadata(payload, snapshot)

    def png(self, size=(494,256)):
        from io import BytesIO
        from PIL import Image
        stream = BytesIO()
        Image.new('RGB', size, 'white').save(stream, format='PNG')
        return stream.getvalue()

    def test_png_remains_identical_and_oversize_or_invalid_images_fail(self):
        png = self.png()
        self.assertIs(naver.validate_png(png), png)
        for value in (b'not png', png[:30], self.png((2048,1024)), b'\x89PNG\r\n\x1a\n'+b'x'*naver.MAX_BYTES):
            with self.assertRaises(naver.ProviderError):
                naver.validate_png(value)

    async def test_image_fetch_has_no_credentials_redirects_or_new_urls(self):
        import sys
        snapshot = dict(scope='domestic', kind='stock', api_code='005930')
        png = self.png()
        calls, options = [], []
        class Response:
            status = 200
            content_length = len(png)
            headers = {'Content-Type': 'image/png'}
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def iter_chunked(self, size): yield png
        response = Response()
        response.content = response
        class Session:
            def __init__(self, **kwargs): options.append(kwargs)
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            def get(self, url, **kwargs):
                calls.append((url,kwargs))
                return response
        fake = NS(ClientSession=Session, ClientTimeout=lambda **kwargs: kwargs, DummyCookieJar=lambda: 'no-cookies')
        with patch.dict(sys.modules, {'aiohttp': fake}), \
             patch.object(naver, 'get_json', AsyncMock(return_value=self.image_metadata(snapshot))) as metadata:
            self.assertEqual(await naver.fetch_chart_image(snapshot), png)
        self.assertEqual(metadata.await_args.args[1], naver.BASIC_URL.format(scope='domestic'))
        self.assertEqual(metadata.await_args.args[2], {'code':'005930','endType':'stock'})
        self.assertFalse(options[0]['trust_env'])
        self.assertEqual(options[0]['cookie_jar'], 'no-cookies')
        self.assertFalse({'cookie','authorization'} & {k.lower() for k in options[0]['headers']})
        self.assertEqual(calls[0][1], {'allow_redirects': False})


class NightFuturesTests(unittest.TestCase):
    def test_quote_survives_incomplete_session_ohlc(self):
        from datetime import datetime, timezone

        now = datetime(2026, 11, 25, 11, 30, tzinfo=timezone.utc)
        day = dict(session='day', symbol='A01612', price=725, open=730, high=733, low=720)
        night = dict(session='night', symbol='A01612', price=710, open=722, high=724, low=708,
                     change=-15, changeRate=-2.07, updatedAt=now.isoformat())
        payload = {'meta': {'mock': False, 'env': 'real', 'source': 'KIS inquire-price (FHMIF10000000)'},
                   'quotes': [day, night]}
        snapshot = naver.parse_night_snapshot(payload, now)
        self.assertFalse(snapshot['text_only'])
        self.assertEqual(snapshot['session_candles'][0]['close'], 725)
        self.assertEqual(snapshot['session_candles'][1],
                         dict(date='20261125', open=722, high=724, low=708, close=710))

        night['low'] = 711
        snapshot = naver.parse_night_snapshot(payload, now)
        self.assertTrue(snapshot['text_only'])
        self.assertIsNone(snapshot['session_candles'])
        self.assertEqual(snapshot['current_price'], 710)


class DailyCandleTests(unittest.TestCase):
    def test_regular_session_candle_excludes_extended_minutes(self):
        from datetime import datetime, timedelta
        day = '20261120'
        start = datetime.strptime(day + '090000', '%Y%m%d%H%M%S')
        rows = [dict(localDateTime=(start + timedelta(minutes=minute)).strftime('%Y%m%d%H%M%S'),
                     openPrice=121, highPrice=125, lowPrice=119) for minute in range(380)]
        rows += [dict(localDateTime=day + '152000', openPrice=150, highPrice=150, lowPrice=150),
                 dict(localDateTime=day + '153000', openPrice=122, highPrice=122, lowPrice=122),
                 dict(localDateTime=day + '160000', openPrice=150, highPrice=150, lowPrice=150)]
        self.assertEqual(naver.regular_session_candle(rows, day, 122),
                         dict(date=day, open=121, close=122, high=125, low=119, volume=None))
        self.assertIsNone(naver.regular_session_candle(rows[1:], day, 122))

    def test_candle_target_is_pinned_to_scope_segment_code_and_window(self):
        url = naver.CANDLE_URL.format(scope='domestic', segment='item', code='005930')
        naver.validate_target(url, {'startDateTime': '20250713', 'endDateTime': '20250911'})
        bad = [
            (url.replace('api.stock.naver.com', 'api.stock.naver.com.evil'),
             {'startDateTime': '20250713', 'endDateTime': '20250911'}),
            ('http://api.stock.naver.com/chart/domestic/item/005930/day',
             {'startDateTime': '20250713', 'endDateTime': '20250911'}),
            (url, {'startDateTime': '20250713', 'endDateTime': '2025091'}),
            (url, {'startDateTime': '20250911', 'endDateTime': '20250713'}),
            (url, {'startDateTime': '20200101', 'endDateTime': '20250911'}),
            (naver.CANDLE_URL.format(scope='domestic', segment='futures', code='005930'),
             {'startDateTime': '20250713', 'endDateTime': '20250911'}),
            (naver.CANDLE_URL.format(scope='domestic', segment='item', code='../secret'),
             {'startDateTime': '20250713', 'endDateTime': '20250911'}),
        ]
        for target, params in bad:
            with self.subTest(target=target), self.assertRaises(naver.ProviderError):
                naver.validate_target(target, params)

class NetworkTests(unittest.IsolatedAsyncioTestCase):
    async def test_foreign_chart_uses_confirmed_close_and_matching_completed_aftermarket(self):
        import aiohttp

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromisoformat('2026-11-20T22:27:00-05:00').astimezone(tz)

        item = symbol('SOXL', 'SOXL ETF', 'AMEX', 'USA', reuters='SOXL.K')
        metadata = naver.market_metadata(item)
        intraday = chart(item, lastClosePrice='45.30', tradeBaseAt='20261120',
                         priceInfos=[dict(localDateTime='20261120093000', currentPrice='42.40'),
                                     dict(localDateTime='20261120160000', currentPrice='31.55')])
        closing = basic('SOXL.K', close='30.88', compare='-14.42', direction=('5', 'FALLING'),
                        status='CLOSE', stamp='2026-11-20T16:00:00-05:00')
        over = {'tradingSessionType': 'AFTER_MARKET', 'overMarketStatus': 'CLOSE',
                'overPrice': '33.37', 'localTradedAt': '2026-11-20T20:00:00-05:00'}
        row = {**closing['result'], 'overMarketPriceInfo': over}
        daily = {'date': '20261120', 'open': 42.40, 'high': 42.57, 'low': 29.82, 'close': 30.88}
        variants = [
            ('matching', {'datas': [row]}, True),
            ('different symbol', {'datas': [{**row, 'reutersCode': 'SOXX.O'}]}, False),
            ('different regular close', {'datas': [{**row, 'closePrice': '31.55'}]}, False),
            ('previous day', {'datas': [{**row, 'overMarketPriceInfo': {
                **over, 'localTradedAt': '2026-11-19T20:00:00-05:00'}}]}, False),
            ('unavailable', aiohttp.ClientError(), False),
        ]
        for label, polling, expected in variants:
            with self.subTest(label=label), patch.object(naver, 'datetime', Clock), \
                 patch.object(naver, 'get_json', AsyncMock(side_effect=[intraday, closing, polling])) as request, \
                 patch.object(naver, 'fetch_daily_candles', AsyncMock(return_value=[daily])):
                snap = await naver.fetch_foreign_snapshot(None, item, metadata)
                self.assertEqual((snap['current_price'], snap['previous_close']), (30.88, 45.30))
                self.assertEqual(snap['points'][-1]['price'], 30.88)
                request.assert_awaited_with(None, naver.FOREIGN_POLL_URL + 'SOXL.K', {})
                if expected:
                    quote = snap['premarket']
                    self.assertEqual((quote['completed'], quote['price'], quote['delta']), (True, 33.37, 2.49))
                    self.assertAlmostEqual(quote['percent'], 8.06, places=2)
                    self.assertIn('애프터마켓 마지막 체결가', naver.format_summary(snap))
                else:
                    self.assertNotIn('premarket', snap)
                    self.assertIn('-31.83%', naver.format_summary(snap))

    async def test_long_candles_require_pinned_target_symbol_kind_and_period(self):
        metadata = naver.market_metadata(symbol())
        url = naver.CANDLE_SERIES_URL.format(scope='domestic', segment='item', code='005930')
        naver.validate_target(url, {'periodType': 'monthCandle'})
        for params in ({'periodType': 'dayCandle'}, {'periodType': 'monthCandle', 'count': '1000'}):
            with self.assertRaises(naver.ProviderError):
                naver.validate_target(url, params)
        result = {'code': '005930', 'infoType': 'item', 'periodType': 'monthCandle',
                  'priceInfos': [daily_row(date='20260831'), daily_row(date='20260930')]}
        with patch.object(naver, 'get_json', AsyncMock(return_value=result)) as get:
            rows = await naver.fetch_long_candles(None, metadata, 'month')
        self.assertEqual([row['date'] for row in rows], ['20260831', '20260930'])
        get.assert_awaited_once_with(None, url, {'periodType': 'monthCandle'})
        for key, value in [('code', '000660'), ('infoType', 'index'), ('periodType', 'weekCandle')]:
            with patch.object(naver, 'get_json', AsyncMock(return_value={**result, key: value})):
                with self.assertRaises(naver.ProviderError):
                    await naver.fetch_long_candles(None, metadata, 'month')

    def test_only_fixed_public_get_targets_and_parameters(self):
        for url in ('http://ac.stock.naver.com/ac', 'https://169.254.169.254/',
                    'https://ac.stock.naver.com.evil/ac', 'https://user@ac.stock.naver.com/ac',
                    naver.AC_URL+'?q=secret', 'https://m.stock.naver.com/arbitrary'):
            with self.subTest(url=url), self.assertRaises(naver.ProviderError):
                naver.validate_target(url, {'q': '삼성전자', 'target': 'stock,index'})
        for params in ({'code': '../secret', 'chartInfoType': 'item', 'scriptChartType': 'day'},
                       {'code': '005930', 'chartInfoType': 'item', 'scriptChartType': 'month'},
                       {'code': '005930', 'chartInfoType': 'item', 'scriptChartType': 'day', 'url': 'https://evil'}):
            with self.assertRaises(naver.ProviderError):
                naver.validate_target(naver.CHART_URL.format(scope='foreign'), params)
        with self.assertRaises(naver.ProviderError):
            naver.validate_target(naver.CHART_URL.format(scope='domestic'),
                                  {'code': '005930', 'chartInfoType': 'item',
                                   'scriptChartType': 'day'})
        naver.validate_target(naver.BASIC_URL.format(scope='foreign'),
                              {'code': 'GOOG.O', 'endType': 'stock'})
        naver.validate_target(naver.FOREIGN_POLL_URL + 'SOXL.K', {})
        for params in ({'code': 'GOOG.O', 'endType': 'chart'},
                       {'code': '../secret', 'endType': 'stock'},
                       {'code': 'GOOG.O'}):
            with self.assertRaises(naver.ProviderError):
                naver.validate_target(naver.BASIC_URL.format(scope='foreign'), params)
        naver.validate_target(naver.BYTIME_URL,
                              {'chartInfoType': 'item', 'reutersCode': '005930',
                               'timeFrame': 'minute'})
        naver.validate_target(naver.BYTIME_URL,
                              {'chartInfoType': 'index', 'reutersCode': 'KOSPI',
                               'timeFrame': 'minute'})
        naver.validate_target(naver.FXRATE_URL, {'currency': 'USD', 'bankType': 'hana'})
        for url, params in (
                (naver.FOREIGN_POLL_URL + '../SOXL.K', {}),
                (naver.FOREIGN_POLL_URL + 'SOXL.K', {'code': 'SOXX.O'}),
                (naver.BYTIME_URL,
                 {'chartInfoType': 'item', 'reutersCode': '005930', 'timeFrame': 'day'}),
                (naver.BYTIME_URL,
                 {'chartInfoType': 'marketindex', 'reutersCode': 'FX_USDKRW',
                  'timeFrame': 'minute'}),
                (naver.BYTIME_URL,
                 {'chartInfoType': 'item', 'reutersCode': '../secret',
                  'timeFrame': 'minute'}),
                (naver.FXRATE_URL, {'currency': 'USD', 'bankType': 'shinhan'}),
                (naver.FXRATE_URL, {'currency': 'EUR', 'bankType': 'hana'}),
                (naver.FXRATE_URL, {'currency': 'USD'})):
            with self.subTest(url=url, params=params), self.assertRaises(naver.ProviderError):
                naver.validate_target(url, params)

    async def test_body_and_redirect_limits(self):
        class Response:
            status = 200
            content_length = None
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def iter_chunked(self, size):
                yield b'x' * (naver.MAX_BYTES + 1)
        response = Response()
        response.content = response
        seen = []
        session = NS(get=lambda *args, **kwargs: (seen.append(kwargs) or response))
        with self.assertRaises(naver.ProviderError):
            await naver.get_json(session, naver.AC_URL, {'q': '삼성전자', 'target': 'stock,index'})
        self.assertIs(seen[0]['allow_redirects'], False)
        response.status = 302
        with self.assertRaises(naver.ProviderError):
            await naver.get_json(session, naver.AC_URL, {'q': '삼성전자', 'target': 'stock,index'})

    async def test_fetch_uses_separate_keyless_session_and_caches(self):
        import sys
        sessions = []
        class Session:
            def __init__(self, **kwargs): sessions.append(kwargs)
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        fake = NS(ClientSession=Session, ClientTimeout=lambda **kwargs: kwargs, DummyCookieJar=lambda: 'no-cookies')
        fetched = AsyncMock(side_effect=[{'items': [symbol()]}, basic(), bytime()])
        candles = AsyncMock(return_value=daily_series(25))
        with patch.dict(sys.modules, {'aiohttp': fake}), patch.object(naver, 'get_json', fetched), \
             patch.object(naver, 'get_list', candles), \
             patch.object(naver, 'NAME_CACHE', naver.TTLCache(43200)), patch.object(naver, 'QUOTE_CACHE', naver.TTLCache(45)):
            first = await naver.fetch_snapshot('삼성전자')
            second = await naver.fetch_snapshot('삼성전자')
        self.assertTrue(first['ok'] and second['ok'])
        self.assertEqual(len(first['snapshot']['candles']), naver.DAILY_SESSIONS)
        self.assertEqual((first['snapshot']['kind'], first['snapshot']['currency'],
                          first['snapshot']['timezone']),
                         ('stock', 'KRW', 'Asia/Seoul'))
        self.assertEqual(first['snapshot']['current_price'],
                         first['snapshot']['points'][-1]['price'])
        self.assertEqual(fetched.await_count, 3)
        self.assertEqual(candles.await_count, 1)
        targets = [call.args[1] for call in fetched.await_args_list]
        self.assertEqual(targets[1], naver.BASIC_URL.format(scope='domestic'))
        self.assertEqual(targets[2], naver.BYTIME_URL)
        self.assertEqual(fetched.await_args_list[1].args[2],
                         {'code': '005930', 'endType': 'stock'})
        self.assertEqual(fetched.await_args_list[2].args[2],
                         {'chartInfoType': 'item', 'reutersCode': '005930',
                          'timeFrame': 'minute'})
        candle_url = candles.await_args.args[1]
        self.assertTrue(candle_url.startswith('https://api.stock.naver.com/chart/domestic/item/005930/day'))
        self.assertFalse(sessions[0]['trust_env'])
        self.assertEqual(sessions[0]['cookie_jar'], 'no-cookies')
        self.assertFalse({'authorization', 'cookie'} & {k.lower() for k in sessions[0]['headers']})

    async def test_premarket_empty_minute_series_falls_back_to_daily_close(self):
        import sys
        class Session:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        fake = NS(ClientSession=Session, ClientTimeout=lambda **kwargs: kwargs, DummyCookieJar=lambda: None)
        fetched = AsyncMock(side_effect=[{'items': [symbol()]}, basic(), bytime(stamps=(), prices=())])
        candles = AsyncMock(return_value=daily_series(25))
        with patch.dict(sys.modules, {'aiohttp': fake}), patch.object(naver, 'get_json', fetched), \
             patch.object(naver, 'get_list', candles), \
             patch.object(naver, 'NAME_CACHE', naver.TTLCache(43200)), patch.object(naver, 'QUOTE_CACHE', naver.TTLCache(45)):
            result = await naver.fetch_snapshot('삼성전자')
        self.assertTrue(result['ok'], result)
        snap = result['snapshot']
        headline = naver.parse_basic_quote(basic(), '005930')
        self.assertEqual((snap['current_price'], snap['previous_close'], snap['as_of']),
                         (headline['current'], headline['previous'], headline['as_of']))
        self.assertGreater(len(snap['points']), 1)
        snap['premarket'] = {'price': 217000.0, 'delta': -15000.0, 'percent': -6.47,
                             'as_of': '2026-10-15T08:27:00+09:00', 'session': 'PRE_MARKET'}
        text = naver.format_summary(snap)
        self.assertIn('장전 프리마켓 시세', text.splitlines()[0])
        self.assertIn('217,000', text.splitlines()[1])

    async def test_hung_request_times_out_without_raw_exception(self):
        import sys
        class Session:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        fake = NS(ClientSession=Session, ClientTimeout=lambda **kwargs: kwargs, DummyCookieJar=lambda: None)
        async def hung(*args, **kwargs): await asyncio.sleep(20)
        with patch.dict(sys.modules, {'aiohttp': fake}), patch.object(naver, 'get_json', hung), \
             patch.object(naver, 'TOTAL_TIMEOUT', .01), patch.object(naver, 'NAME_CACHE', naver.TTLCache(43200)):
            result = await naver.fetch_snapshot('삼성전자')
        self.assertEqual(result, naver.error_result('upstream_unavailable'))


class MarketTests(unittest.TestCase):
    def aio(self):
        import sys

        class Session:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
        return patch.dict(sys.modules, {'aiohttp': NS(
            ClientSession=Session, ClientTimeout=lambda **kwargs: kwargs,
            DummyCookieJar=lambda: 'no-cookies')})
    def test_fx_and_bytime_targets_are_pinned(self):
        naver.validate_target(naver.FXRATE_URL, {'currency': 'USD', 'bankType': 'hana'})
        naver.validate_target(naver.FXRATE_URL, {'currency': 'JPY', 'bankType': 'hana'})
        naver.validate_target(naver.FXRATE_URL, {'currency': 'CNY', 'bankType': 'hana'})
        naver.validate_target(naver.BYTIME_URL,
                              {'chartInfoType': 'item', 'reutersCode': '005930',
                               'timeFrame': 'minute'})
        for url, params in (
                (naver.FXRATE_URL, {'currency': 'USD', 'bankType': 'shinhan'}),
                (naver.FXRATE_URL, {'currency': 'EUR', 'bankType': 'hana'}),
                (naver.BYTIME_URL,
                 {'chartInfoType': 'marketindex', 'reutersCode': 'FX_USDKRW',
                  'timeFrame': 'minute'}),
                (naver.CHART_URL.format(scope='domestic'),
                 {'code': 'FX_USDKRW', 'chartInfoType': 'marketindex',
                  'scriptChartType': 'day'}),
                (naver.CHART_URL.format(scope='foreign'),
                 {'code': 'FX_USDKRW', 'chartInfoType': 'marketindex',
                  'scriptChartType': 'day'})):
            with self.subTest(url=url, params=params), self.assertRaises(naver.ProviderError):
                naver.validate_target(url, params)

class FuturesTests(unittest.TestCase):
    def item(self):
        return symbol('RTYcv1', '러셀 2000 선물', 'WORLD_FUTURES', None, 'index', 'RTYcv1')

    def test_futures_targets_allowed_only_foreign(self):
        chart = naver.CHART_URL.format(scope='foreign')
        naver.validate_target(chart, {'code': 'RTYcv1', 'chartInfoType': 'futures', 'scriptChartType': 'day'})
        naver.validate_target(naver.BASIC_URL.format(scope='foreign'),
                              {'code': 'RTYcv1', 'endType': 'futures'})
        naver.validate_target(naver.CANDLE_URL.format(scope='foreign', segment='futures', code='RTYcv1'),
                              {'startDateTime': '20250718', 'endDateTime': '20250916'})
        with self.assertRaises(naver.ProviderError):
            naver.validate_target(naver.CHART_URL.format(scope='domestic'),
                                  {'code': 'RTYcv1', 'chartInfoType': 'futures', 'scriptChartType': 'day'})
        with self.assertRaises(naver.ProviderError):
            naver.validate_target(naver.BASIC_URL.format(scope='domestic'),
                                  {'code': 'RTYcv1', 'endType': 'futures'})

if __name__ == '__main__':
    unittest.main()
