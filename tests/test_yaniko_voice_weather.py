from datetime import datetime, timedelta
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/yaniko"))
import voice_weather as weather

NOW = datetime(2026, 11, 20, 7, 50, tzinfo=weather.KST)


class VoiceWeatherTests(unittest.TestCase):
    def test_default_and_explicit_region_preserve_time_scope(self):
        default = weather.request("오늘 날씨 좀 알려줘.", [])
        self.assertEqual((default["region"], default["day"]), ("", 0))
        self.assertTrue(default["observation"] and default["forecast"])
        explicit = weather.request("부산 해운대구 내일 날씨 알려줘", [])
        self.assertEqual((explicit["region"], explicit["day"]), ("부산 해운대구", 1))
        self.assertFalse(explicit["observation"])
        for query in ("작년 날씨", "태풍 경보 보여줘", "오늘과 내일 날씨"):
            self.assertIsNone(weather.request(query, []))

    def test_followup_keeps_recent_explicit_region_and_day(self):
        recent = [{"user": "부산 해운대구 오늘 날씨"}, {"user": "내일은?"}]
        result = weather.request("어, 그렇게 해줘.", recent)
        self.assertEqual((result["region"], result["day"], result["detail"]), ("부산 해운대구", 1, True))
        recent.append({"user": "삼성전자 주가"})
        self.assertIsNone(weather.request("그렇게 해줘", recent))

    def test_observation_requires_exact_station_and_fresh_temperature(self):
        station = {"awsId": "400", "nameKo": "강남"}
        row = {"awsStnId": 400, "awsTmp": "-1.2", "fullTm": "2026년 11월 20일 07시 44분"}
        data = {"stnId": "400", "stnInfo": {"nameKo": "강남"}, "items": [row]}
        self.assertEqual(weather.parse_observation(data, station, NOW)["temperature"], -1.2)
        self.assertIsNone(weather.parse_observation(data, station, NOW + timedelta(minutes=31)))
        data["stnId"] = "401"
        self.assertIsNone(weather.parse_observation(data, station, NOW))

    def test_forecast_requires_matching_area_valid_day_and_issue_time(self):
        html = '''
        <strong>시간별예보 : <span>11.20.(금) 05:00</span></strong>
        <a href="/w/x?dongCode=1168000000#dong/1168000000">한파영향</a>
        <div class="dfs-daily-slide" role="button" data-date="2026-11-20">
        <strong>최저 : </strong><span>-4℃</span>
        <strong>최고 : </strong><span>4℃</span>
        <strong class="hid">오전 강수확률</strong><span>0%</span>
        <span class="wic NB01" title="오전 날씨 맑음">맑음</span>
        </div><ul class="right">
        <ul class="item vs-item" data-date="2026-11-20" data-time="09:00">
        <span class="hid feel">0℃<span class="chill">(-4℃)</span></span></ul>
        '''
        check = weather.parse_forecast(html, "1168000000", NOW.date(), NOW, True)
        self.assertEqual((check["low"], check["high"], check["rain"], check["hours"]), (-4, 4, 0, [(9, 0)]))
        self.assertIsNone(weather.parse_forecast(html, "2635000000", NOW.date(), NOW, True))
        self.assertIsNone(weather.parse_forecast(html, "1168000000", NOW.date() + timedelta(days=1), NOW, True))


class StationResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_station_selection_refuses_wrong_province(self):
        rows = '[{"awsId":"937","nameKo":"해운대","dongCode":"2635010500","addr":"부산광역시 해운대구 우동"}]'
        with patch.object(weather, "read", new_callable=AsyncMock, return_value=rows):
            self.assertIsNone(await weather.find_station(None, "서울 해운대구"))
            match = await weather.find_station(None, "부산 해운대구")
        self.assertEqual((match["area"], match["code"]), ("부산 해운대구", "2635000000"))
