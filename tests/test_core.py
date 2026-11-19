import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import patch

from laundry.planner import plan_laundry, validate_request, sun_position
from laundry.weather import demo_weather, normalize, WeatherError, WeatherClient, FIELDS, UNITS
from laundry.model import RuleAdapter, ModelError, validate_action, PROPERTIES, clean_env, codex_status
from laundry.store import Store

HOME = json.loads((Path(__file__).resolve().parents[1] / "data/home.json").read_text())
NOW = datetime(2026, 9, 26, 8, 0, tzinfo=ZoneInfo("Australia/Sydney"))
ARGS = {"date": "2026-09-26", "item": "cover", "wash_minutes": 60,
        "available_start": "09:00", "available_end": "18:00", "weather_mode": "sunny", "observation": "unknown"}


class PlanningTests(unittest.TestCase):
    def plan(self, **changes):
        args = dict(ARGS, **changes)
        weather = demo_weather(args["date"], args["weather_mode"], HOME["timezone"])
        return plan_laundry(args, HOME, weather, NOW)

    def test_sunny_has_complete_window(self):
        p = self.plan()
        self.assertEqual(p["status"], "possible")
        self.assertEqual(p["best"]["start"], "09:00")
        self.assertEqual(p["best"]["hang"], "10:15")
        self.assertLessEqual(p["best"]["finish"], "18:00")
        self.assertIn("合成", p["weather"]["label"])

    def test_late_start_rejected(self):
        self.assertEqual(self.plan(available_start="14:00")["status"], "insufficient")

    def test_rain_during_drying_is_not_skipped(self):
        p = self.plan(weather_mode="rain")
        self.assertIsNone(p["best"])

    def test_humid_has_no_false_success(self):
        self.assertEqual(self.plan(weather_mode="humid")["status"], "insufficient")

    def test_observation_blocks_optimism(self):
        p = self.plan(observation="rain")
        self.assertEqual(p["status"], "needs_check")
        self.assertIsNone(p["best"])

    def test_sleep_restricts_actions(self):
        p = self.plan(available_start="02:00", available_end="07:00")
        self.assertIsNone(p["best"])

    def test_no_past_real_start(self):
        weather = demo_weather(ARGS["date"], "sunny", HOME["timezone"])
        weather["mode"] = "live"
        p = plan_laundry(dict(ARGS, weather_mode="live"), HOME, weather, NOW.replace(hour=14))
        self.assertIsNone(p["best"])

    def test_missing_hour_blocks_contiguous_drying(self):
        weather = demo_weather(ARGS["date"], "sunny", HOME["timezone"])
        weather["rows"] = [r for r in weather["rows"] if "T12:" not in r["time"]]
        p = plan_laundry(ARGS, HOME, weather, NOW)
        self.assertIsNone(p["best"])
        self.assertTrue(any("缺少" in w for w in p["warnings"]))

    def test_missing_value_is_not_zero_rain(self):
        weather = demo_weather(ARGS["date"], "sunny", HOME["timezone"])
        for row in weather["rows"]:
            row["precipitation_probability"] = None
        self.assertIsNone(plan_laundry(ARGS, HOME, weather, NOW)["best"])

    def test_invalid_inputs(self):
        bads = [{"wash_minutes": -1}, {"wash_minutes": True}, {"available_start": "25:00"},
                {"available_end": "08:00"}, {"item": "duvet"}, {"date": "oops"},
                {"weather_mode": "x"}, {"observation": "invented"},
                {"date": "2026-10-10", "weather_mode": "live"}]
        for bad in bads:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_request(dict(ARGS, **bad), HOME, NOW)

    def test_solar_position_reasonable(self):
        elevation, az = sun_position(NOW.replace(hour=12), -33.87, 151.21)
        self.assertGreater(elevation, 45)
        self.assertTrue(az < 30 or az > 330)

    def test_thicker_load_never_dries_faster(self):
        thin = self.plan(item="clothes")
        thick = self.plan(item="cover")
        self.assertGreaterEqual(thick["best"]["dry_minutes"], thin["best"]["dry_minutes"])


class AdapterTests(unittest.TestCase):
    def context(self, msg):
        return {"message": msg, "now": NOW.isoformat(), "last_plan": None}

    def test_continuation_changes_only_time(self):
        action = RuleAdapter().decide(self.context("我下午两点才有空"))
        self.assertEqual(action["arguments"]["available_start"], "14:00")
        self.assertIsNone(action["arguments"]["item"])
        self.assertIsNone(action["arguments"]["date"])

    def test_duvet_is_clarified(self):
        action = RuleAdapter().decide(self.context("我想洗被子"))
        self.assertEqual(action["tool"], "answer")
        self.assertIn("被芯", action["message"])

    def test_no_background_reminder_claim(self):
        action = RuleAdapter().decide(self.context("提醒我收衣服"))
        self.assertIn("不会自动提醒", action["message"])

    def test_tool_allowlist(self):
        with self.assertRaises(ModelError):
            validate_action({"tool": "shell", "arguments": dict.fromkeys(PROPERTIES), "message": ""})

    def test_strip_api_env(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": "not-a-real-key", "CODEX_API_KEY": "not-a-real-key"}):
            self.assertNotIn("OPENAI_API_KEY", clean_env())
            self.assertNotIn("CODEX_API_KEY", clean_env())

    def test_subscription_detection_uses_login_command(self):
        import subprocess
        result = subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT")
        with patch("laundry.model.find_codex", return_value="codex"), patch("laundry.model.subprocess.run", return_value=result) as run:
            self.assertTrue(codex_status()["available"])
            self.assertEqual(run.call_args[0][0], ["codex", "login", "status"])


class WeatherAndStorageTests(unittest.TestCase):
    def payload(self):
        return {"timezone": HOME["timezone"], "hourly_units": dict(zip(FIELDS, UNITS)),
                "hourly": {"time": ["2026-09-26T10:00"], **dict(zip(FIELDS, ([25], [50], [10], [0], [12], [500])))}}

    def test_weather_normalization(self):
        rows = normalize(self.payload(), HOME)
        self.assertTrue(rows[0]["time"].endswith("+10:00"))

    def test_wrong_units_rejected(self):
        p = self.payload()
        p["hourly_units"]["wind_speed_10m"] = "m/s"
        with self.assertRaises(WeatherError):
            normalize(p, HOME)

    def test_null_retained_but_invalid_range_rejected(self):
        p = self.payload()
        p["hourly"]["temperature_2m"] = [None]
        self.assertIsNone(normalize(p, HOME)[0]["temperature_2m"])
        p["hourly"]["relative_humidity_2m"] = [150]
        with self.assertRaises(WeatherError):
            normalize(p, HOME)

    def test_weather_failure_never_falls_back_to_demo(self):
        with tempfile.TemporaryDirectory() as td, patch("laundry.weather.urlopen", side_effect=OSError("network")):
            with self.assertRaises(WeatherError):
                WeatherClient(td).get(HOME)

    def test_session_survives_restart(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "sessions.sqlite3"
            s = Store(db).get(None, ARGS)
            s["messages"].append({"role": "user", "text": "明天洗被套"})
            Store(db).save(s)
            self.assertEqual(Store(db).get(s["id"], {})["messages"][0]["text"], "明天洗被套")


if __name__ == "__main__":
    unittest.main()
