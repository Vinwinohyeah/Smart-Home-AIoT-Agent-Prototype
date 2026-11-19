"""Only the fixed, free Open-Meteo endpoint; never substitute fixtures on failure."""
import json
import math
import threading
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

FIELDS = ("temperature_2m", "relative_humidity_2m", "precipitation_probability",
          "precipitation", "wind_speed_10m", "shortwave_radiation")
UNITS = ("°C", "%", "%", "mm", "km/h", "W/m²")
RANGES = ((-80, 65), (0, 100), (0, 100), (0, 500), (0, 500), (0, 1600))


class WeatherError(Exception):
    pass


def normalize(payload, home):
    try:
        if payload.get("timezone") != home["timezone"]:
            raise ValueError("预报时区不匹配")
        h = payload["hourly"]
        times = h["time"]
        if not times or len(times) > 400:
            raise ValueError("天气时序为空或过长")
        for field, unit in zip(FIELDS, UNITS):
            if len(h[field]) != len(times) or payload["hourly_units"][field] != unit:
                raise ValueError("天气字段长度或单位不正确")
        rows = []
        last = None
        for i, value in enumerate(times):
            dt = datetime.fromisoformat(value).replace(tzinfo=ZoneInfo(home["timezone"]))
            if last and dt <= last:
                raise ValueError("天气时间不递增")
            last = dt
            row = {"time": dt.isoformat()}
            for field, bounds in zip(FIELDS, RANGES):
                n = h[field][i]
                if n is None:
                    row[field] = None
                elif isinstance(n, bool) or not isinstance(n, (int, float)) or not math.isfinite(n) or not bounds[0] <= n <= bounds[1]:
                    raise ValueError("天气数值超出有效范围")
                else:
                    row[field] = n
            rows.append(row)
        return rows
    except (KeyError, TypeError, ValueError) as exc:
        raise WeatherError("天气数据不完整或格式异常：" + str(exc)) from exc


class WeatherClient:
    def __init__(self, runtime):
        self.cache_file = Path(runtime) / "weather-cache.json"
        self.lock = threading.Lock()

    def get(self, home, force=False):
        now = datetime.now(ZoneInfo(home["timezone"]))
        key = [home["latitude"], home["longitude"], home["timezone"]]
        with self.lock:
            if not force and self.cache_file.exists():
                try:
                    saved = json.loads(self.cache_file.read_text())
                    age = (now - datetime.fromisoformat(saved["fetched_at"])).total_seconds()
                    if saved["key"] == key and 0 <= age < 1800:
                        saved["cached"] = True
                        return saved
                except (ValueError, KeyError, OSError):
                    pass
            params = {"latitude": key[0], "longitude": key[1], "timezone": key[2],
                      "hourly": ",".join(FIELDS), "forecast_days": 7,
                      "wind_speed_unit": "kmh", "temperature_unit": "celsius", "precipitation_unit": "mm"}
            url = "https://api.open-meteo.com/v1/forecast?" + urlencode(params)
            try:
                with urlopen(Request(url, headers={"User-Agent": "BalconyAgent/1.0 personal-research"}), timeout=18) as response:
                    raw = response.read(1_000_001)
                if len(raw) > 1_000_000:
                    raise ValueError("响应过大")
                payload = json.loads(raw)
                rows = normalize(payload, home)
            except Exception as exc:
                raise WeatherError("实时天气获取失败。请稍后重试，或主动切换到标注的演示天气。未使用旧预报替代。") from exc
            result = {"key": key, "mode": "live", "label": "真实天气预报 · 非阳台实测",
                      "source": "Open-Meteo · CC BY 4.0", "source_url": "https://open-meteo.com/",
                      "fetched_at": now.isoformat(), "cached": False, "rows": rows,
                      "grid": {"latitude": payload.get("latitude"), "longitude": payload.get("longitude")}}
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            self.cache_file.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
            return result


def demo_weather(day, scenario, timezone):
    """Deliberately synthetic, selected explicitly; no claim of historical observation."""
    if scenario not in ("sunny", "rain", "humid"):
        raise ValueError("未知演示天气")
    base = datetime.fromisoformat(day).replace(tzinfo=ZoneInfo(timezone))
    rows = []
    for hour in range(24):
        sun = max(0, math.sin(math.pi * (hour - 6) / 12))
        row = {"time": (base + timedelta(hours=hour)).isoformat(),
               "temperature_2m": round(18 + sun * 8, 1), "relative_humidity_2m": round(65 - sun * 20),
               "precipitation_probability": 5, "precipitation": 0,
               "wind_speed_10m": 12, "shortwave_radiation": round(800 * sun)}
        if scenario == "rain" and hour >= 13:
            row.update(precipitation_probability=85, precipitation=1.8, shortwave_radiation=45)
        elif scenario == "humid":
            row.update(temperature_2m=16, relative_humidity_2m=91, shortwave_radiation=60, wind_speed_10m=3)
        rows.append(row)
    return {"mode": scenario, "label": {"sunny": "晴天演示", "rain": "午后降雨演示", "humid": "潮湿演示"}[scenario] + " · 合成数据",
            "source": "本地构造的测试情景，不是天气预报", "source_url": None,
            "fetched_at": None, "cached": False, "rows": rows, "grid": None}
