import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import information as info


class WeatherCacheTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "weather.json"
        self.location = {"name": "上海", "lat": 31.23, "lon": 121.47}
        self.now = datetime.datetime(2026, 11, 28, 15, 55, tzinfo=datetime.UTC).timestamp()
        self.forecast = dict(self.location, timezone="Asia/Shanghai", fetched=self.now - 60,
                             temp=12, feels=11, wind=4, humidity=65, code=0,
                             days=[{"date": f"2026-11-{day}", "code": 3, "min": 7, "max": 15} for day in (28, 29, 30)])
        self.enterContext(patch.object(info.ui_system, "WEATHER_FILE", self.path))
        self.enterContext(patch.object(info.ui_system, "Settings", return_value={"location": self.location}))
        self.clock = self.enterContext(patch("information.time.time", return_value=self.now))
        self.fetch = self.enterContext(patch.object(info.ui_system, "fetch_weather", side_effect=TimeoutError()))

    def save(self, **changes):
        self.path.write_text(json.dumps(self.forecast | changes), encoding="utf-8")

    def test_fresh_forecast_skips_network(self):
        self.save()
        text, ok = info.weather("本地", 1)
        self.assertTrue(ok)
        self.assertIn("上海明天阴", text)
        self.fetch.assert_not_called()

    def test_timeout_uses_recent_forecast_with_update_time(self):
        self.save(fetched=self.now - 3600)
        text, ok = info.weather()
        self.assertTrue(ok)
        self.assertIn("分更新的天气", text)
        self.assertIn("上海当时晴", text)
        self.fetch.assert_called_once_with(self.location)

    def test_rejects_unusable_cache_and_fetches_live(self):
        self.fetch.side_effect = None
        self.fetch.return_value = self.forecast | {"temp": 19}
        for changes in ({"lat": 30}, {"name": "其他城市"}, {"fetched": self.now + 60},
                        {"fetched": self.now - 7201}, {"days": []}, {"feels": None}, {"timezone": None}):
            with self.subTest(changes=changes):
                self.save(**changes)
                self.fetch.reset_mock()
                text, ok = info.weather()
                self.assertTrue(ok)
                self.assertIn("气温19度", text)
                self.fetch.assert_called_once_with(self.location)

    def test_forecast_expires_at_midnight_in_the_forecast_city(self):
        self.save()
        self.clock.return_value = self.now + 10 * 60
        _, ok = info.weather(day=1)
        self.assertFalse(ok)
        self.fetch.assert_called_once_with(self.location)
