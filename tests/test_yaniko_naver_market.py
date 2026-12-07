import importlib.util
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    'hermes_naver_market', ROOT / 'scripts/yaniko/naver_market.py')
market = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(market)


def observation(day, opened, high, low, close):
    return {'localTradedAt': day, 'openPrice': opened, 'highPrice': high,
            'lowPrice': low, 'closePrice': close}


class MarketPeriodTests(unittest.IsolatedAsyncioTestCase):
    async def test_candles_span_pages_and_exclude_older_periods(self):
        pages = {
            1: [observation('2024-03-29', 9, 13, 8, 12),
                observation('2024-03-01', 10, 11, 7, 9)],
            2: [observation('2024-02-29', 8, 12, 4, 10),
                observation('2024-02-27', 7, 9, -2, 8)],
            3: [observation('2024-02-01', 6, 8, 3, 7),
                observation('2024-01-31', 20, 40, 1, 30)],
        }
        get = AsyncMock(side_effect=lambda _session, _url, params: pages[params['page']])
        snapshot = {'code': 'CLcv1', 'category': 'energy', 'timezone': 'America/Chicago'}
        with patch.object(market, 'get_json', get), patch.object(market, 'PRICE_PAGE_SIZE', 2), \
                patch.object(market, 'PERIOD_COUNT', 2), patch.object(market, 'PAGE_CONCURRENCY', 2):
            periods = list((await market.collect_periods(None, snapshot, 'month')).values())
        self.assertEqual([entry['close'] for entry in periods], [12, 10])
        self.assertEqual([entry['ohlc'] for entry in periods], [(10, 13, 7), (6, 12, -2)])
        self.assertEqual(periods[1]['first_day'].isoformat(), '2024-02-01')
        self.assertEqual(get.await_count, 3)

    async def test_publication_values_and_malformed_dates(self):
        rows = [observation('2024-03-08', 9, 13, 8, 12),
                observation('2024-03-07', 10, 11, 7, 9),
                observation('2024-03-01', 8, 12, 4, 10)]
        snapshot = {'code': 'FX_JPYKRW', 'category': 'exchange', 'timezone': 'Asia/Seoul'}
        with patch.object(market, 'get_json', AsyncMock(return_value=rows)):
            periods = list((await market.collect_periods(None, snapshot, 'week')).values())
        self.assertEqual([entry['close'] for entry in periods], [12, 10])
        self.assertTrue(all(entry['ohlc'] is None for entry in periods))
        with patch.object(market, 'get_json', AsyncMock(return_value=rows + rows[:1])):
            with self.assertRaisesRegex(ValueError, 'chart_date'):
                await market.collect_periods(None, snapshot, 'week')
