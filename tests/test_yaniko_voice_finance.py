import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/yaniko"))
import voice_finance as finance


class VoiceFinanceTests(unittest.IsolatedAsyncioTestCase):
    def test_routes_conversational_quotes_only(self):
        cases = {
            "삼성전자 주가 얼마야?": ("stock", ("삼성전자",)),
            "지금 엔비디아 주가는 얼마예요": ("stock", ("엔비디아",)),
            "오늘 유가는 얼마예요": ("market", finance.naver_market.OIL_CODES),
            "국내 금값 알려 줘": ("market", ("M04020000",)),
            "미국채 10년물 수익률 알려 주세요": ("market", ("US10YT=RR",)),
            "니케이 225 지수 알려줘": ("index", ("N225",)),
            "비트코인 시세": ("crypto", ("비트코인",)),
            "지금 달러 환율": ("market", ("FX_USDKRW",)),
            "하이닉스 왜 하락했어?": None,
            "오늘 미장 시세 알려 줘": None,
            "어제 구리 가격": None,
            "애플과 엔비디아 주가": None,
            "$AAPL c": None,
        }
        for text, target in cases.items():
            with self.subTest(text=text):
                self.assertEqual(finance.parse_quote_request(text), target)

    async def test_oil_preserves_verified_quotes_if_one_source_fails(self):
        async def fetch(_kind, symbol):
            if symbol == "LCOcv1":
                return {
                    "name": "브렌트유", "currency": "달러/배럴", "current_price": 75.21,
                    "decimal_unit": 2, "delay_minutes": 10, "month": "26.12.",
                    "change_percent": 2.2, "market_status": "DELAYED", "as_of": "2026-11-18T12:00:00+00:00",
                }

        with patch.object(finance, "fetch_one", side_effect=fetch) as fetch_one:
            result = await finance.lookup(finance.parse_quote_request("유가 알려줘"))
        self.assertEqual(fetch_one.await_count, 4)
        self.assertIn("브렌트유 시세는 배럴당 75.21달러예요", result)
        self.assertIn("11월 18일 21시 0분", result)
        self.assertIn("10분 지연 26년 12월물", result)
        self.assertIn("일부 유가 지표는 조회하지 못했어요.", result)

    async def test_voice_uses_strict_stock_quote_without_candles(self):
        with patch.object(finance.naver_stock, "fetch_snapshot", new_callable=AsyncMock) as fetch:
            fetch.return_value = {"ok": False}
            self.assertEqual(await finance.lookup(finance.parse_quote_request("삼성전자 주가")), "")
            fetch.assert_awaited_once_with("삼성전자", include_candles=False, exact_only=True)
        with self.assertRaises(finance.naver_stock.ProviderError):
            finance.naver_stock.choose_symbol({"items": [
                {"name": "삼성전자", "code": "005930", "category": "stock",
                 "typeCode": "KOSPI", "typeName": "코스피", "nationCode": "KOR"}
            ]}, "삼성", exact_only=True)
