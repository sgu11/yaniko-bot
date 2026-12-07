import importlib.util
from io import BytesIO
from pathlib import Path
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw


def fixture_png(size=(494, 256), fmt='PNG'):
    image = Image.new('RGB', size, 'white')
    draw = ImageDraw.Draw(image)
    draw.rectangle((2, 2, size[0] // 2, size[1] - 3), fill='#ef4343')
    draw.rectangle((size[0] // 2 + 1, 2, size[0] - 3, size[1] - 3), fill='#3982f2')
    output = BytesIO()
    image.save(output, format=fmt)
    return output.getvalue()

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('stock_chart', ROOT / 'scripts/yaniko/stock_chart.py')
chart = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chart)

RENDER_FONTS = {'font_path': 'unifont.otf', 'bold_font_path': 'unifont.otf'}


class ValidationTests(unittest.TestCase):
    def test_reject_non_png_corrupt_oversized_or_overpixel_images(self):
        invalid = [b'invalid', b'x' * (chart.MAX_PNG + 1), fixture_png(fmt='JPEG'),
                   fixture_png((4096, 32)), fixture_png((1500, 1500)), fixture_png()[:64]]
        for raw in invalid:
            with self.assertRaises(chart.ChartDataError):
                chart.decode_chart(raw)

    def test_reject_animated_png(self):
        output = BytesIO()
        Image.new('RGB', (100, 100), 'white').save(output, format='PNG', save_all=True,
            append_images=[Image.new('RGB', (100, 100), 'black')], duration=100)
        with self.assertRaises(chart.ChartDataError):
            chart.decode_chart(output.getvalue())


class ExtendedCandleTests(unittest.TestCase):
    def setUp(self):
        self.last = dict(date='20261120', open=42.4, close=30.88, low=29.82, high=42.57, volume=5000)
        self.snapshot = dict(name='SOXL', code='SOXL', currency='USD', market='아멕스 증권거래소',
                             exchange='AMEX', scope='foreign',
                             timezone='America/New_York', market_status='CLOSE',
                             as_of='2026-11-20T16:00:00-05:00', current_price=31.55,
                             candles=[{**self.last, 'date': '20261119'}, self.last],
                             premarket=dict(session='AFTER_MARKET', price=33.39,
                                            as_of='2026-11-20T17:50:00-05:00'))

    def test_extended_body_respects_trading_day_and_closing_baseline(self):
        def body():
            return chart.extended_candle(self.snapshot, chart.validate(self.snapshot), self.last)

        self.assertEqual(body(), dict(open=30.88, close=33.39, low=30.88, high=33.39, volume=None, label='장후'))
        with patch.dict(self.snapshot, scope='domestic', regular_close=34):
            self.assertEqual(body(), dict(open=34, close=33.39, low=33.39, high=34, volume=None, label='장후'))
        with patch.dict(self.snapshot, scope='domestic'):
            self.assertIsNone(body())
        with patch.dict(self.snapshot['premarket'], as_of='2026-11-23T08:45:00-05:00'):
            self.assertIsNone(body())
            self.snapshot['premarket']['session'] = 'PRE_MARKET'
            self.assertEqual(body()['label'], '장전')

    def test_extended_daily_plot_keeps_only_the_latest_candle_and_session(self):
        actual_text = ImageDraw.ImageDraw.text
        ticks, headers = [], []

        def capture(draw, xy, text, *args, **kwargs):
            if xy[1] == chart.DATE_TOP:
                ticks.append((xy[0], text))
            if xy[1] == 6 * chart.RENDER_SCALE:
                headers.append(text)
            return actual_text(draw, xy, text, *args, **kwargs)

        with patch.object(ImageDraw.ImageDraw, 'text', capture):
            chart.render_candles(self.snapshot, **RENDER_FONTS)
            self.assertEqual([text for _, text in sorted(ticks)], ['11-20', '장후'])
            self.assertIn('SOXL · AMEX · 애프터마켓', headers)
            ticks.clear()
            chart.render_candles(self.snapshot, period='week', **RENDER_FONTS)
            self.assertEqual([text for _, text in ticks], ['11-19', '11-20'])
            with patch.dict(self.snapshot, code='005930', market='코스피', exchange='KOSPI', premarket=None):
                chart.render_candles(self.snapshot, **RENDER_FONTS)
            self.assertIn('005930 · KOSPI · 장마감', headers)

    def test_extended_header_preserves_the_market_status(self):
        actual_text = ImageDraw.ImageDraw.text
        headers = []

        def capture(draw, xy, text, *args, **kwargs):
            if kwargs.get('anchor') == 'ra':
                headers.append(text)
            return actual_text(draw, xy, text, *args, **kwargs)

        with patch.object(ImageDraw.ImageDraw, 'text', capture):
            with patch.dict(self.snapshot, name='엔비디아', code='NVDA', exchange='NASDAQ'):
                chart.render_candles(self.snapshot, **RENDER_FONTS)
            chart.render_candles(self.snapshot, **RENDER_FONTS)
            with patch.dict(self.snapshot, code='LONG-SYMBOL' * 3, exchange='NASDAQ'):
                chart.render_candles(self.snapshot, **RENDER_FONTS)

        self.assertEqual(headers[:2], ['NVDA · NASDAQ · 애프터마켓', 'SOXL · AMEX · 애프터마켓'])
        self.assertTrue(headers[2].endswith('… · 애프터마켓'), headers[2])

    def test_small_and_flat_extended_moves_render_as_solid_bodies(self):
        actual_rectangle = ImageDraw.ImageDraw.rectangle
        bodies = []

        def capture(draw, box, *args, **kwargs):
            bodies.append((box, kwargs.get('fill')))
            return actual_rectangle(draw, box, *args, **kwargs)

        with patch.object(ImageDraw.ImageDraw, 'rectangle', capture):
            for price, color in ((30.89, chart.UP), (30.87, chart.DOWN), (30.88, chart.MUTED)):
                with self.subTest(price=price), patch.dict(self.snapshot['premarket'], price=price):
                    bodies.clear()
                    with Image.open(BytesIO(chart.render_candles(self.snapshot, **RENDER_FONTS))) as image:
                        self.assertEqual(image.size, (800, 240))
                    self.assertEqual(len(bodies), 2)
                    (_, top, _, bottom), fill = bodies[1]
                    self.assertEqual(fill, color)
                    self.assertGreaterEqual((bottom - top) * 400 / chart.WIDTH, 3)

    def test_closed_aftermarket_card_displays_both_comparison_rates(self):
        seen = []
        actual_text = ImageDraw.ImageDraw.text

        def capture(draw, xy, text, *args, **kwargs):
            seen.append(text)
            return actual_text(draw, xy, text, *args, **kwargs)

        with patch.object(ImageDraw.ImageDraw, 'text', capture):
            chart.render_candles({**self.snapshot, 'current_price': 30.88, 'previous_close': 45.30,
                                  'premarket': {**self.snapshot['premarket'], 'completed': True,
                                                'price': 33.37, 'delta': 2.49, 'percent': 8.06}}, **RENDER_FONTS)
        self.assertIn('SOXL · AMEX · 애프터마켓 마감', seen)
        self.assertIn('정규장 -31.83%', seen)
        self.assertIn('+2.49 (+8.06%)', seen)
        self.assertIn('장후', seen)


class QuoteLayoutTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = dict(name='삼성전자', code='005930', currency='KRW', market='KOSPI',
                             timezone='Asia/Seoul', market_status='CLOSE',
                             as_of='2026-11-20T15:30:00+09:00', previous_close=110, current_price=120,
                             points=[dict(time='2026-11-20T09:00:00+09:00', price=100),
                                     dict(time='2026-11-20T15:30:00+09:00', price=120)],
                             candles=[dict(date='20261120', open=100, close=120, low=100, high=120)])

    def test_long_name_wraps_without_moving_the_quote(self):
        actual_text = ImageDraw.ImageDraw.text
        captured = []

        def capture(draw, xy, text, *args, **kwargs):
            captured.append((xy, text, kwargs['font'].size))
            return actual_text(draw, xy, text, *args, **kwargs)

        long_name = 'Direxion Semiconductor Bull 3X ETF'
        wrap_name = long_name + ' Daily Return Fund'
        scale = chart.RENDER_SCALE
        with patch.object(ImageDraw.ImageDraw, 'text', capture):
            chart.render_candles(self.snapshot, **RENDER_FONTS)
            short = captured.copy()
            captured.clear()
            chart.render_candles({**self.snapshot, 'name': long_name}, **RENDER_FONTS)
            long = captured.copy()
            captured.clear()
            chart.render_candles({**self.snapshot, 'name': wrap_name}, **RENDER_FONTS)
        name_rows = tuple(y * scale for y in (3, 4, 5, 10))
        self.assertEqual([(text, size) for (_, y), text, size in short if y in name_rows], [('삼성전자', 8 * scale)])
        self.assertEqual([(text, size) for (_, y), text, size in long if y in name_rows], [(long_name, 6.5 * scale)])
        wrapped_lines = [(text, size) for (_, y), text, size in captured if y in name_rows]
        self.assertEqual(' '.join(text for text, _ in wrapped_lines), wrap_name)
        self.assertEqual([size for _, size in wrapped_lines], [6.5 * scale, 6.5 * scale])
        self.assertEqual([entry for entry in short if entry[0][1] not in name_rows],
                         [entry for entry in captured if entry[0][1] not in name_rows])

    def test_price_levels_follow_the_line_and_candle_ranges(self):
        actual_text = ImageDraw.ImageDraw.text
        ticks = []

        def capture(draw, xy, text, *args, **kwargs):
            if kwargs.get('anchor') == 'rm':
                ticks.append((xy[1], text))
            return actual_text(draw, xy, text, *args, **kwargs)

        with patch.object(ImageDraw.ImageDraw, 'text', capture):
            for render in (chart.render_ticks, chart.render_candles):
                with self.subTest(renderer=render.__name__):
                    render(self.snapshot, **RENDER_FONTS)
                    self.assertEqual([text for _, text in sorted(ticks)], ['120', '110', '100'])
                    ticks.clear()
            flat = {**self.snapshot, 'points': [{**point, 'price': 110} for point in self.snapshot['points']]}
            chart.render_ticks(flat, **RENDER_FONTS)
            self.assertEqual([text for _, text in ticks], ['110'])


if __name__ == '__main__':
    unittest.main()
