"""Upbit BTC/ETH/USDT quotes and daily candle composition; synthetic fixtures only."""
import asyncio
import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'hermes_upbit_crypto', ROOT / 'scripts/yaniko/upbit_crypto.py')
upbit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(upbit)


def ticker(price=104901000.0, previous=104712000.0, stamp=1789164577981, market='KRW-BTC'):
    return [{'market': market, 'trade_price': price, 'prev_closing_price': previous,
             'trade_timestamp': stamp}]


def candles(market='KRW-BTC', count=20, base=104000000.0):
    from datetime import date, timedelta
    day = date(2026, 8, 20)
    rows = []
    for n in range(count):
        stamp = day + timedelta(days=n)
        price = base + n * 10000.0
        rows.append({'market': market,
                     'candle_date_time_utc': stamp.strftime('%Y-%m-%dT00:00:00'),
                     'candle_date_time_kst': stamp.strftime('%Y-%m-%dT09:00:00'),
                     'opening_price': price, 'high_price': price + 5000.0,
                     'low_price': price - 5000.0, 'trade_price': price + 1000.0,
                     'timestamp': 1789000000000 + n * 86400000,
                     'candle_acc_trade_price': 1000000.0,
                     'candle_acc_trade_volume': 10.0 + n})
    rows.sort(key=lambda row: row['candle_date_time_kst'], reverse=True)
    return rows


class TargetTests(unittest.TestCase):
    def test_only_fixed_upbit_targets_and_parameters(self):
        upbit.validate_target(upbit.TICKER_URL, {'markets': 'KRW-BTC'})
        for url in upbit.CANDLE_URLS.values():
            upbit.validate_target(url, {'market': 'KRW-ETH', 'count': '20'})
        for url, params in (
                ('http://api.upbit.com/v1/ticker', {'markets': 'KRW-BTC'}),
                ('https://api.upbit.com.evil/v1/ticker', {'markets': 'KRW-BTC'}),
                ('https://api.upbit.com/v1/ticker', {'markets': 'KRW-XRP'}),
                ('https://api.upbit.com/v1/ticker', {'market': 'KRW-BTC'}),
                ('https://api.upbit.com/v1/candles/days', {'market': 'KRW-BTC', 'count': '19'}),
                ('https://api.upbit.com/v1/candles/days', {'market': 'KRW-BTC'}),
                ('https://api.upbit.com/v1/candles/weeks', {'market': 'KRW-BTC', 'count': '200'}),
                ('https://api.upbit.com/v1/candles/minutes/60', {'market': 'KRW-BTC', 'count': '20'}),
                ('https://169.254.169.254/', {'markets': 'KRW-BTC'})):
            with self.subTest(url=url, params=params), self.assertRaises(upbit.ProviderError):
                upbit.validate_target(url, params)


class ParseTests(unittest.TestCase):
    def test_invalid_shapes_fail_closed(self):
        with self.assertRaises(upbit.ProviderError):
            upbit.parse_ticker([], 'KRW-BTC')
        with self.assertRaises(upbit.ProviderError):
            upbit.parse_ticker(ticker(market='KRW-ETH'), 'KRW-BTC')
        for bad in (0, -1, 'NaN', 'Infinity', True, 1e20):
            with self.subTest(bad=bad), self.assertRaises(upbit.ProviderError):
                upbit.parse_ticker(ticker(price=bad), 'KRW-BTC')
        rows = candles()
        rows[0]['trade_price'] = 'NaN'
        with self.assertRaises(upbit.ProviderError):
            upbit.parse_candles(rows, 'KRW-BTC')
        rows = candles()
        rows[0]['low_price'] = rows[0]['high_price'] + 1
        with self.assertRaises(upbit.ProviderError):
            upbit.parse_candles(rows, 'KRW-BTC')
        rows = candles()
        rows[0]['candle_date_time_kst'] = rows[1]['candle_date_time_kst']
        with self.assertRaises(upbit.ProviderError):
            upbit.parse_candles(rows, 'KRW-BTC')
        with self.assertRaises(upbit.ProviderError):
            upbit.parse_candles([], 'KRW-BTC')
        with self.assertRaises(upbit.ProviderError):
            upbit.parse_candles([candles()[0]], 'KRW-BTC')

class NetworkTests(unittest.IsolatedAsyncioTestCase):
    def fake_session(self, payloads, options, calls):
        class Response:
            def __init__(self, payload):
                import json
                self.raw = json.dumps(payload).encode()
                self.status = 200
                self.content_length = len(self.raw)
                self.headers = {}
                self.content = self

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def iter_chunked(self, size):
                yield self.raw

        class Session:
            def __init__(self, **kwargs):
                options.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def get(self, url, **kwargs):
                calls.append((url, kwargs))
                return Response(payloads.pop(0))

        return Session

    async def test_fetch_uses_separate_keyless_session_and_caches(self):
        import sys
        options, calls = [], []
        Session = self.fake_session([ticker(), candles()], options, calls)
        fake = NS(ClientSession=Session, ClientTimeout=lambda **kwargs: kwargs,
                  DummyCookieJar=lambda: 'no-cookies')
        with patch.dict(sys.modules, {'aiohttp': fake}), \
                patch.object(upbit, 'QUOTE_CACHE', upbit.TTLCache(45)):
            first = await upbit.fetch_snapshot('BTC')
            second = await upbit.fetch_snapshot('btc')
        self.assertTrue(first['ok'] and second['ok'])
        self.assertEqual(first['snapshot']['code'], 'BTC')
        self.assertEqual(len(calls), 2)
        self.assertFalse(options[0]['trust_env'])
        self.assertEqual(options[0]['cookie_jar'], 'no-cookies')
        self.assertFalse({'authorization', 'cookie'} & {k.lower() for k in options[0]['headers']})
        self.assertIs(calls[0][1]['allow_redirects'], False)
        self.assertEqual(calls[0][1]['params'], {'markets': 'KRW-BTC'})

    async def test_periods_use_distinct_cache_entries_and_accept_a_short_listing(self):
        import sys
        options, calls = [], []
        yearly = [{**candles(count=1)[0], 'candle_date_time_kst': '2026-01-01T09:00:00',
                   'first_day_of_period': '2026-01-01'}]
        session = self.fake_session([ticker(), candles(), ticker(), yearly], options, calls)
        fake = NS(ClientSession=session, ClientTimeout=lambda **kwargs: kwargs,
                  DummyCookieJar=lambda: None)
        with patch.dict(sys.modules, {'aiohttp': fake}), \
                patch.object(upbit, 'QUOTE_CACHE', upbit.TTLCache(45)):
            daily = await upbit.fetch_snapshot('BTC')
            annual = await upbit.fetch_snapshot('BTC', candle_period='year')
            cached = await upbit.fetch_snapshot('btc', candle_period='year')
        self.assertEqual(len(daily['snapshot']['candles']), 20)
        self.assertEqual(annual, cached)
        self.assertEqual([row['date'] for row in annual['snapshot']['candles']], ['20260101'])
        self.assertEqual([call[0] for call in calls], [
            upbit.TICKER_URL, upbit.CANDLE_URLS['day'], upbit.TICKER_URL, upbit.CANDLE_URLS['year']])

    async def test_hung_or_failed_requests_stay_visible(self):
        import sys

        class Session:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

        fake = NS(ClientSession=Session, ClientTimeout=lambda **kwargs: kwargs,
                  DummyCookieJar=lambda: None)

        async def hung(*args, **kwargs):
            await asyncio.sleep(20)

        with patch.dict(sys.modules, {'aiohttp': fake}), \
                patch.object(upbit, 'get_list', hung), \
                patch.object(upbit, 'TOTAL_TIMEOUT', .01), \
                patch.object(upbit, 'QUOTE_CACHE', upbit.TTLCache(45)):
            result = await upbit.fetch_snapshot('$BTC'.lstrip('$'))
        self.assertEqual(result['error_category'], 'upstream_unavailable')
        with patch.dict(sys.modules, {'aiohttp': fake}), \
                patch.object(upbit, 'get_list', AsyncMock(return_value=[])), \
                patch.object(upbit, 'QUOTE_CACHE', upbit.TTLCache(45)):
            result = await upbit.fetch_snapshot('eth')
        self.assertEqual(result['error_category'], 'upstream_invalid')


if __name__ == '__main__':
    unittest.main()
