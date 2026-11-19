"""Versioned experimental heuristic, not a validated textile drying model."""
import math
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

ITEMS = {
    "clothes": {"name": "普通衣物", "load": 2.5},
    "cover": {"name": "床单 / 被套", "load": 4.0},
    "towels": {"name": "厚毛巾", "load": 5.5},
}
VERSION = "experimental-1.0"


def clock_minutes(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("时间需要是 HH:MM，例如 09:00")
    return int(value[:2]) * 60 + int(value[3:])


def validate_request(args, home, now):
    out = dict(args)
    day = date.fromisoformat(out.get("date", ""))
    mode = out.get("weather_mode", "live")
    if mode not in ("live", "sunny", "rain", "humid"):
        raise ValueError("未知天气模式")
    if mode == "live" and not now.date() <= day <= now.date() + timedelta(days=6):
        raise ValueError("实时天气只支持当地今天起 7 天内的日期")
    if out.get("item") not in ITEMS:
        raise ValueError("请选择普通衣物、床单被套或厚毛巾；被芯需要另行确认材质与洗护方式")
    wash = out.get("wash_minutes", 60)
    if isinstance(wash, bool) or not isinstance(wash, int) or not 15 <= wash <= 240:
        raise ValueError("洗涤时长应为 15—240 分钟的整数")
    start, end = clock_minutes(out.get("available_start")), clock_minutes(out.get("available_end"))
    if start >= end:
        raise ValueError("可用结束时间必须晚于开始时间；1.0 支持同一天的连续时段")
    if out.get("observation", "unknown") not in ("unknown", "sun", "shade", "rain"):
        raise ValueError("未知现场观察")
    out.update(date=day.isoformat(), weather_mode=mode, wash_minutes=wash,
               observation=out.get("observation", "unknown"))
    return out


def sun_position(dt, lat, lon):
    """NOAA fractional-year approximation; local offset incl DST from aware datetime."""
    gamma = 2 * math.pi / 365 * (dt.timetuple().tm_yday - 1 + (dt.hour - 12) / 24)
    eq = 229.18 * (0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma)
                   - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma))
    dec = (0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma)
           - 0.006758 * math.cos(2 * gamma) + 0.000907 * math.sin(2 * gamma)
           - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma))
    solar_min = dt.hour * 60 + dt.minute + eq + 4 * lon - dt.utcoffset().total_seconds() / 60
    ha = math.radians(solar_min / 4 - 180)
    phi = math.radians(lat)
    cosz = math.sin(phi) * math.sin(dec) + math.cos(phi) * math.cos(dec) * math.cos(ha)
    elev = 90 - math.degrees(math.acos(max(-1, min(1, cosz))))
    az = (math.degrees(math.atan2(math.sin(ha), math.cos(ha) * math.sin(phi) - math.tan(dec) * math.cos(phi))) + 180) % 360
    return elev, az


def quality(row, dt, home):
    if home.get("latitude") is None or home.get("longitude") is None:
        return 0, "住宅位置尚未确认"
    fields = ("temperature_2m", "relative_humidity_2m", "precipitation_probability", "precipitation", "wind_speed_10m", "shortwave_radiation")
    if row is None or any(row.get(k) is None for k in fields):
        return 0, "数据不足"
    t, rh, prob, rain, wind, radiation = [row[k] for k in fields]
    if rain >= 0.1 or prob >= 40:
        return 0, "降雨风险"
    if wind >= 35:
        return 0, "风速偏大"
    if rh >= 85 or t < 10:
        return 0, "偏冷或潮湿"
    elevation, azimuth = sun_position(dt, home["latitude"], home["longitude"])
    if elevation <= 8:
        return 0, "日照时段外"
    balcony = home["balcony"]
    if balcony.get("facing_degrees") is None:
        return 0, "阳台朝向尚未确认"
    exposure = max(0, math.cos(math.radians(azimuth - balcony["facing_degrees"])))
    light = min(1.3, radiation / 600) * exposure * balcony["shade_factor"]
    airflow = min(1, wind * balcony["ventilation_factor"] / 15)
    # Dimensionless equivalent drying hours, not physical moisture removal.
    rate = (max(0.12, min(1.3, (t - 5) / 20)) * max(0.15, (100 - rh) / 50)
            * (0.45 + 0.4 * light + 0.3 * airflow))
    return round(max(0.1, min(1.5, rate)), 3), "候选晾晒" if rate >= 0.55 else "干燥偏慢"


def plan_laundry(args, home, weather, now=None):
    tz = ZoneInfo(home["timezone"])
    now = now or datetime.now(tz)
    args = validate_request(args, home, now)
    base = datetime.fromisoformat(args["date"]).replace(tzinfo=tz)
    start = base + timedelta(minutes=clock_minutes(args["available_start"]))
    end = base + timedelta(minutes=clock_minutes(args["available_end"]))
    sleep_end = clock_minutes(home["preferences"]["sleep_end"])
    sleep_start = clock_minutes(home["preferences"]["sleep_start"])
    start = max(start, base + timedelta(minutes=sleep_end))
    end = min(end, base + timedelta(minutes=sleep_start))
    if args["weather_mode"] == "live":
        start = max(start, now)
    start += timedelta(minutes=(-start.minute) % 15)
    if start.second or start.microsecond:
        start = start.replace(second=0, microsecond=0) + timedelta(minutes=15)
    rows = {datetime.fromisoformat(r["time"]).replace(minute=0, second=0, microsecond=0): r for r in weather["rows"]}
    def slot(at):
        return rows.get(at.replace(minute=0, second=0, microsecond=0))
    hourly = []
    for h in range(6, 21):
        dt = base + timedelta(hours=h)
        row = slot(dt)
        rate, reason = quality(row, dt, home)
        hourly.append({"hour": f"{h:02d}:00", "rate": rate, "reason": reason,
                       "temperature": row.get("temperature_2m") if row else None,
                       "humidity": row.get("relative_humidity_2m") if row else None,
                       "rain_probability": row.get("precipitation_probability") if row else None})
    warnings = ["干燥估计使用未经实测校准的规则，不能保证晒干；收衣前请检查。",
                "阳台没有传感器；网格天气和太阳位置仅用于估计，不是阳台实测。"]
    if base.weekday() < 5:
        warnings.append("工作日：本次按你主动提供的可用时段评估，系统不会主动推送洗晒建议。")
    if args["weather_mode"] != "live":
        warnings.append("正在使用合成演示天气；按所选日期的可用时段演算，不代表当天实际天气。")
    observation = args["observation"]
    candidates = []
    required = ITEMS[args["item"]]["load"] * 1.35
    cursor = start
    while cursor + timedelta(minutes=args["wash_minutes"] + 15) < end:
        hang = cursor + timedelta(minutes=args["wash_minutes"] + 15)
        progress = 0.0
        at = hang
        while at + timedelta(minutes=15) <= end:
            rate, _ = quality(slot(at), at, home)
            if rate == 0:
                break
            progress += rate * 0.25
            at += timedelta(minutes=15)
            if progress >= required:
                candidates.append({"start": cursor.strftime("%H:%M"), "hang": hang.strftime("%H:%M"),
                                   "finish": at.strftime("%H:%M"), "dry_minutes": int((at - hang).total_seconds() / 60)})
                break
        cursor += timedelta(minutes=15)
    data_missing = any(x["reason"] == "数据不足" for x in hourly if args["available_start"] <= x["hour"] < args["available_end"])
    status = "possible" if candidates else "insufficient"
    title = "有一个可尝试的洗晒窗口" if candidates else "所选时段没有足够可靠的洗晒窗口"
    if data_missing:
        warnings.append("部分时段缺少天气字段；缺失时段不参与可行方案计算。")
        if not candidates:
            status = "needs_data"
            title = "天气信息不足，暂时无法给出可靠计划"
    if home["balcony"].get("facing_degrees") is None:
        status, title, candidates = "needs_check", "先确认阳台朝向，再评估日照", []
        warnings.insert(0, "地址不能自动确定阳台朝向，请用户型图或指南针核对后填写。")
    if observation in ("rain", "shade"):
        status = "needs_check"
        title = "现场情况与预计条件有差异，先核实再开始"
        candidates = []
        warnings.insert(0, "你报告阳台" + ("正在下雨" if observation == "rain" else "被遮挡 / 没有阳光") + "；这次不直接给出可开始的结论，请更新现场情况后重算。")
    elif observation == "sun":
        warnings.append("当前阳台有阳光只说明此刻情况，不能保证后续时段持续晴朗。")
    best = candidates[0] if candidates else None
    if best:
        summary = f"建议 {best['start']} 开始洗涤，约 {best['hang']} 晾到阳台；按实验规则，约 {best['finish']} 起检查是否干透。"
    elif status == "needs_check":
        summary = "阳台朝向还没有确认，暂时不能判断日照窗口。可上传带指北针的户型图辅助确认。" if home["balcony"].get("facing_degrees") is None else "先确认阳台是否仍下雨或受遮挡。当前预报不能覆盖你的现场反馈。"
    elif status == "needs_data":
        summary = "可用时段存在天气缺失，不能判断是否来得及。请更新天气后重试；没有把未知条件当成好天气。"
    else:
        first_hang = start + timedelta(minutes=args["wash_minutes"] + 15)
        remaining = max(0, int((end - first_hang).total_seconds() / 60))
        risks = [x for x in hourly if first_hang.replace(minute=0).strftime("%H:%M") <= x["hour"] < end.strftime("%H:%M") and x["rate"] == 0]
        if start >= end or first_hang >= end:
            summary = "扣除当前时间、睡眠限制及洗涤晾挂时间后，已经没有可用的晾晒时段。"
        elif risks:
            risk = risks[0]
            summary = f"最早约 {first_hang:%H:%M} 晾出，但 {risk['hour']} 出现“{risk['reason']}”，连续晾晒时段被打断，当前规则未找到足够的干燥窗口。"
        else:
            summary = f"最早约 {first_hang:%H:%M} 晾出，到 {end:%H:%M} 只剩 {remaining // 60} 小时 {remaining % 60} 分钟；按当前物品的实验估计，剩余时间不够。"
        summary += " 可以比较其他日期；如考虑烘干，还需确认设备和洗护条件。"
    return {"status": status, "title": title, "summary": summary, "request": args,
            "best": best, "latest_start": candidates[-1]["start"] if candidates else None,
            "alternatives": candidates[1:4], "hourly": hourly, "warnings": warnings,
            "weather": {k: v for k, v in weather.items() if k not in ("rows", "key")},
            "assumptions": home["assumptions"], "method": VERSION,
            "method_detail": f"{ITEMS[args['item']]['name']}基准负载 {ITEMS[args['item']]['load']} 等效小时 × 1.35 余量；按 15 分钟累积规则分值，洗后预留 15 分钟晾挂。",
            "evaluated_at": now.isoformat(), "sources": home["sources"]}
