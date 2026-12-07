"""KNOC panel parsing; synthetic fixtures only, no network in these tests."""
import asyncio
import importlib.util
import time
import unittest
from pathlib import Path
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    'hermes_knoc_oil', Path(__file__).resolve().parents[1] / 'scripts/yaniko/knoc_oil.py')
oil = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(oil)

PANEL = ('<div id="{pid}" role="tabpanel"><div class="top"><span>x</span>'
         '<h4>y</h4><p>{date}</p></div><div class="price"><strong>{price}</strong>'
         '<p class="unit">({unit})</p><span class="{direction}"> {change}</span>'
         '</div></div>')


def page(panels):
    return ('<html><head><meta charset="euc-kr"></head><body>' + ''.join(panels)
            + '</body></html>').encode('euc-kr')


def good_page():
    return page([
        PANEL.format(pid='panel1-1', date='2026.09.11', price='1858.83',
                     unit='원/리터', direction='down', change='0.08'),
        PANEL.format(pid='panel1-2', date='2026.09.11', price='1843.99',
                     unit='원/리터', direction='down', change='0.03'),
        PANEL.format(pid='panel1-3', date='2026.09.11', price='1098.17',
                     unit='원/리터', direction='down', change='0.14'),
        PANEL.format(pid='panel2-1', date='2026.09.10', price='121.49',
                     unit='$/bbl', direction='down', change='0.52'),
        PANEL.format(pid='panel2-2', date='2026.09.10', price='102.48',
                     unit='$/bbl', direction='up', change='6.43'),
        PANEL.format(pid='panel2-3', date='2026.09.10', price='107.63',
                     unit='$/bbl', direction='up', change='6.42'),
    ])


class ParseTests(unittest.TestCase):
    def test_rejects_shape_unit_and_size(self):
        for raw in (b'', b'x' * 300000, good_page().replace(b'panel2-2', b'panel9-9'),
                    good_page().replace('$/bbl'.encode(), '원/리터'.encode()),
                    good_page().replace(b'102.48', '많음'.encode()),
                    '<html>짧음'.encode('euc-kr')):
            with self.subTest(raw=bytes(raw[:24])):
                with self.assertRaises(ValueError):
                    oil.parse_panels(raw)


if __name__ == '__main__':
    unittest.main()
