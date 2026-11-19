"""Durable local schedules, condition triggers and named partial modes."""
import copy
import json
import math
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .simulator import ROOMS
from .members import DEFAULT_USER_ID, storage_key

ZONE = ZoneInfo("Australia/Sydney")
FIELDS = {"ac_on", "target_temperature", "dehumidifier_on", "humidifier_on", "target_humidity",
          "fan_on", "ventilation_on", "ventilation_level", "light_on", "brightness", "color_temperature",
          "desk_light_on", "desk_brightness", "desk_color_temperature"}
BOUNDS = {"target_temperature": (20, 28), "target_humidity": (30, 65), "ventilation_level": (1, 3),
          "brightness": (1, 100), "color_temperature": (2700, 6500),
          "desk_brightness": (1, 100), "desk_color_temperature": (2700, 6500)}
LABELS = {"ac_on": "空调", "dehumidifier_on": "除湿机", "humidifier_on": "加湿器", "fan_on": "风扇",
          "ventilation_on": "新风", "light_on": "主灯", "desk_light_on": "书桌灯", "target_temperature": "空调设温",
          "target_humidity": "湿度目标", "brightness": "亮度", "color_temperature": "色温", "ventilation_level": "通风档位"}
SLEEP_SOURCES = [
    {"title": "NIH：睡眠环境宜凉爽、安静、黑暗", "url": "https://www.nhlbi.nih.gov/health/sleep-deprivation/healthy-sleep-habits"},
    {"title": "EPA：室内相对湿度参考30—50%", "url": "https://www.epa.gov/indoor-air-quality-iaq/care-your-air-guide-indoor-air-quality"}]


def finite(value, low, high):
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"数值须在{low}至{high}之间")
    return value


def mode_name(name):
    if not isinstance(name, str) or not re.fullmatch(r"[\w\u4e00-\u9fff -]{1,24}模式", name) or name != name.strip():
        raise ValueError("模式名称必须是“××模式”，例如阅读模式；长度不超过26字")
    return name


def room_ids(rooms):
    if not isinstance(rooms, list) or len(rooms) > 4 or any(r not in ROOMS for r in rooms) or len(set(rooms)) != len(rooms):
        raise ValueError("模式或任务的房间范围无效")
    return rooms


def parameters(values):
    if not isinstance(values, dict) or not set(values) <= FIELDS:
        raise ValueError("设备参数字段无效")
    output = {k: v for k, v in values.items() if v is not None}
    for k, value in output.items():
        if k.endswith("_on"):
            if type(value) is not bool:
                raise ValueError("设备开关须为布尔值")
        else:
            finite(value, *BOUNDS[k])
            if k == "ventilation_level" and value not in (1, 2, 3):
                raise ValueError("通风档位只能为1、2、3")
    if output.get("dehumidifier_on") and output.get("humidifier_on"):
        raise ValueError("加湿和除湿不能同时开启")
    return output


def validate_changes(changes):
    if not isinstance(changes, list) or not 1 <= len(changes) <= 4:
        raise ValueError("设备动作须包含1至4个房间")
    seen, output = set(), []
    for item in changes:
        if not isinstance(item, dict) or set(item) != {"room", "settings"} or item["room"] not in ROOMS or item["room"] in seen:
            raise ValueError("设备动作的房间无效或重复")
        seen.add(item["room"])
        values = parameters(item["settings"])
        if not values or item["room"] != "study" and any(k.startswith("desk_") for k in values):
            raise ValueError("设备动作为空，或书桌灯不属于该房间")
        output.append({"room": item["room"], "settings": values})
    return output


def local_time(value, now):
    if not isinstance(value, str):
        raise ValueError("需要悉尼当地执行时间")
    current = datetime.fromtimestamp(now, ZONE)
    if re.fullmatch(r"\d{2}:\d{2}", value):
        hour, minute = map(int, value.split(":"))
        candidate = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate.timestamp() <= now:
            candidate += timedelta(days=1)
    else:
        candidate = datetime.fromisoformat(value)
        if candidate.tzinfo is None:
            candidate = candidate.replace(tzinfo=ZONE)
    candidate = candidate.astimezone(ZONE)
    roundtrip = candidate.astimezone(timezone.utc).astimezone(ZONE)
    if roundtrip.replace(tzinfo=None) != candidate.replace(tzinfo=None):
        raise ValueError("该当地时间因夏令时不存在，请重新指定")
    if not now < candidate.timestamp() <= now + 366 * 86400:
        raise ValueError("执行时间须在未来一年内；已过去的今晚时间不能自动当成明天")
    return candidate


def question(mode):
    values = dict(mode.get("parameters", {}))
    configs = [mode.get("configs", {}).get(r, {}) for r in mode.get("rooms", [])]
    for field in FIELDS:
        if field not in values and configs and all(c.get(field) is not None for c in configs):
            values[field] = configs[0][field]
    if not mode.get("rooms"):
        return "这个模式用于哪个房间，还是全屋？"
    if values.get("target_temperature") is None and values.get("ac_on") is not False:
        return "空调需要设为多少度？也可以说关闭空调。"
    if values.get("target_humidity") is None and not (values.get("dehumidifier_on") is False and values.get("humidifier_on") is False):
        return "相对湿度目标设为百分之多少？也可以说关闭加湿和除湿。"
    if values.get("brightness") is None and values.get("light_on") is not False:
        return "灯光亮度要设为百分之多少？也可以说关闭灯光。"
    if values.get("color_temperature") is None and values.get("light_on") is not False:
        return "灯光需要暖光、自然光、白光，还是指定色温？"
    if values.get("ventilation_level") is None and values.get("ventilation_on") is not False:
        return "通风系统关闭，还是设为一档、二档或三档？"
    if values.get("fan_on") is None:
        return "风扇需要开启还是关闭？"
    return ""


def materialize(configs, snapshot):
    changes = []
    for key, config in configs.items():
        values = parameters(config)
        if not values:
            continue
        if "target_temperature" in values and "ac_on" not in values:
            values["ac_on"] = True
        if "target_humidity" in values and "dehumidifier_on" not in values and "humidifier_on" not in values:
            humidity, target = snapshot["rooms"][key]["humidity"], values["target_humidity"]
            values.update(dehumidifier_on=humidity > target + .2, humidifier_on=humidity < target - .2)
        if any(k in values for k in ("brightness", "color_temperature")) and "light_on" not in values:
            values["light_on"] = True
        if "ventilation_level" in values and "ventilation_on" not in values:
            values["ventilation_on"] = True
        if any(k in values for k in ("desk_brightness", "desk_color_temperature")) and "desk_light_on" not in values:
            values["desk_light_on"] = True
        changes.append({"room": key, "settings": values})
    if not changes:
        raise ValueError("该模式还没有可执行参数，请先继续配置")
    return validate_changes(changes)


def sleep_preset(snapshot, rooms):
    configs = {}
    for key in rooms:
        bedroom = key in ("bedroom", "guest")
        r = snapshot["rooms"][key]
        values = {"ac_on": bedroom and r["temperature"] > 24, "target_temperature": 24,
                  "target_humidity": 45, "dehumidifier_on": bedroom and r["humidity"] > 50,
                  "humidifier_on": bedroom and r["humidity"] < 40, "fan_on": False,
                  "ventilation_on": bedroom, "ventilation_level": 1,
                  "light_on": False, "brightness": 10, "color_temperature": 2700}
        if key == "study":
            values.update(desk_light_on=False, desk_brightness=10, desk_color_temperature=2700)
        configs[key] = values
    return configs


class AutomationStore:
    def __init__(self, sim):
        self.sim = sim
        with sim.db() as db:
            for table in ("automation_modes", "automation_tasks", "automation_requests"):
                db.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY, data TEXT NOT NULL)")

    def get(self, db, table, key):
        self.sim.members.read(db, self.sim.user_id)
        if not isinstance(key, str):
            return None
        row = db.execute(f"SELECT data FROM {table} WHERE id=?", (storage_key(self.sim.user_id, key),)).fetchone()
        value = json.loads(row[0]) if row else None
        if value is None or value.get("user_id", DEFAULT_USER_ID) != self.sim.user_id:
            return None
        for nested in ("mode", "task"):
            if isinstance(value.get(nested), dict):
                value[nested].setdefault("user_id", self.sim.user_id)
        return dict(value, user_id=self.sim.user_id)

    def put(self, db, table, key, value):
        self.sim.members.read(db, self.sim.user_id)
        if value.get("user_id", self.sim.user_id) != self.sim.user_id:
            raise ValueError("不能修改其他成员的模式或任务")
        value["user_id"] = self.sim.user_id
        db.execute(f"INSERT OR REPLACE INTO {table} VALUES (?,?)", (storage_key(self.sim.user_id, key), json.dumps(value, ensure_ascii=False)))

    def records(self, db, table, descending=True):
        self.sim.members.read(db, self.sim.user_id)
        values = (json.loads(row[0]) for row in db.execute(f"SELECT data FROM {table} ORDER BY rowid {'DESC' if descending else 'ASC'}"))
        return [dict(v, user_id=self.sim.user_id) for v in values if v.get("user_id", DEFAULT_USER_ID) == self.sim.user_id]

    def overview(self, compact=False):
        with self.sim.db() as db:
            modes = self.records(db, "automation_modes")[:40]
            tasks = self.records(db, "automation_tasks")
            tasks = sorted(tasks, key=lambda t: t["status"] not in ("pending", "running"))[:60]
        active = next((m for m in modes if m.get("wizard_active") and m.get("awaiting_until", 0) > time.time()), None)
        if active:
            active = dict(active, question=question(active))
        if compact:
            modes = [{k: m.get(k) for k in ("name", "rooms", "version", "status", "source", "user_id")} for m in modes]
            tasks = [{k: t.get(k) for k in ("id", "label", "status", "due_local", "trigger", "repeat", "user_id")} for t in tasks[:15]]
        return {"user_id": self.sim.user_id, "now": datetime.now(ZONE).isoformat(), "timezone": str(ZONE), "clock": "真实当地时间，不随模拟推进按钮快进",
                "modes": modes, "tasks": tasks, "active_wizard": active,
                "requirements": "Mac保持唤醒且本机服务运行；错过超过5分钟的定时不补做；条件一次触发"}

    def pause_wizard(self):
        with self.sim.db() as db:
            db.execute("BEGIN IMMEDIATE")
            for m in self.records(db, "automation_modes"):
                if m.get("wizard_active"):
                    m.update(wizard_active=False, awaiting_until=0, status="paused" if question(m) else "ready")
                    self.put(db, "automation_modes", m["name"], m)

    def manage(self, request_id, operation, name=None, rooms=None, values=None, trigger=None, changes=None, task_id=None, now=None):
        now = time.time() if now is None else now
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 120:
            raise ValueError("自动化请求ID无效")
        rooms = room_ids(rooms or [])
        values = parameters(values or {})
        if operation not in ("upsert_mode", "resume_mode"):
            self.pause_wizard()
        if operation == "list":
            return self.overview()
        if operation == "apply_mode":
            return self.apply_mode(request_id, name, rooms)
        with self.sim.db() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = self.get(db, "automation_requests", request_id)
            if previous:
                return previous
            if operation in ("save_current_mode", "upsert_mode", "resume_mode"):
                mode_name(name)
                old = self.get(db, "automation_modes", name)
                if old is None and len(self.records(db, "automation_modes")) >= 40:
                    raise ValueError("最多保存40个模式，请修改已有模式")
                snapshot = self.sim.read(db)
                if operation == "save_current_mode":
                    rooms = rooms or list(ROOMS)
                    configs = {r: {k: v for k, v in snapshot["rooms"][r].items() if k in FIELDS} for r in rooms}
                    m = {"name": name, "rooms": rooms, "configs": configs, "parameters": {}, "source": "用户明确保存当前状态",
                         "status": "ready", "wizard_active": False, "awaiting_until": 0}
                else:
                    if operation == "resume_mode" and old is None:
                        raise ValueError("没有这个模式的配置记录")
                    # Only one conversational draft may consume unprefixed replies.
                    for other in self.records(db, "automation_modes"):
                        if other.get("wizard_active") and other["name"] != name:
                            other.update(wizard_active=False, awaiting_until=0)
                            self.put(db, "automation_modes", other["name"], other)
                    m = old or {"name": name, "rooms": [], "parameters": {}, "configs": {}, "source": "用户逐项设置"}
                    if rooms:
                        m["rooms"] = rooms
                    pending = dict(m["parameters"]) if not m["configs"] else {}
                    m["parameters"].update(values)
                    for r in m["rooms"]:
                        cfg = m["configs"].setdefault(r, {k: None for k in FIELDS if r == "study" or not k.startswith("desk_")})
                        cfg.update({k: v for k, v in {**pending, **values}.items() if r == "study" or not k.startswith("desk_")})
                    if changes:
                        for change in validate_changes(changes):
                            r = change["room"]
                            if r not in m["rooms"]:
                                raise ValueError("局部参数不属于此模式的房间范围")
                            m["configs"][r].update(change["settings"])
                    prompt = question(m)
                    m.update(status="incomplete" if prompt else "ready", wizard_active=bool(prompt), awaiting_until=now + 180 if prompt else 0)
                m.update(version=(old or {}).get("version", 0) + 1, updated_at=now)
                self.put(db, "automation_modes", name, m)
                prompt = question(m) if m.get("wizard_active") else ""
                result = {"status": "mode_saved", "mode": m, "follow_up": prompt,
                          "summary": f"已保存{name}的已填参数，未填写项目保持未设置，尚未改变设备。" if operation != "save_current_mode" else f"已将当前状态保存为{name}。"}
            elif operation == "create_task":
                pending = self.records(db, "automation_tasks")
                if sum(t["status"] in ("pending", "running") for t in pending) >= 50:
                    raise ValueError("最多保留50个等待/执行中的任务，请先取消不需要的任务")
                if not isinstance(trigger, dict):
                    raise ValueError("需要定时或条件触发信息")
                kind = trigger.get("kind")
                repeat = trigger.get("repeat", "once")
                if repeat not in ("once", "daily") or repeat == "daily" and kind != "at":
                    raise ValueError("只有明确每天的指定时刻任务支持每日重复")
                if kind == "delay":
                    due = now + finite(trigger.get("delay_seconds"), 1, 7 * 86400)
                elif kind == "at":
                    due = local_time(trigger.get("at_local"), now).timestamp()
                elif kind == "condition":
                    due = now
                else:
                    raise ValueError("触发类型必须为delay、at或condition")
                conditions = trigger.get("conditions") or []
                if kind == "condition" and not conditions:
                    raise ValueError("条件任务必须说明传感器、比较方向和阈值")
                if repeat == "daily" and conditions:
                    raise ValueError("每日时刻任务与一次性条件任务请分开建立")
                if len(conditions) > 8:
                    raise ValueError("条件过多")
                for condition in conditions:
                    if not isinstance(condition, dict) or set(condition) != {"room", "field", "operator", "value"} or condition["room"] not in ROOMS or condition["field"] not in ("temperature", "humidity") or condition["operator"] not in ("<=", ">="):
                        raise ValueError("条件格式无效，仅支持房间温度/湿度阈值")
                    finite(condition["value"], -10 if condition["field"] == "temperature" else 0, 50 if condition["field"] == "temperature" else 100)
                hold = finite(trigger.get("hold_seconds", 2), 0, 3600)
                expiry = finite(trigger.get("expires_seconds", 86400), 1, 7 * 86400)
                if name:
                    mode_name(name)
                    m = self.get(db, "automation_modes", name)
                    if m:
                        configs = {r: m["configs"][r] for r in (rooms or m["rooms"]) if r in m["configs"]}
                        if not configs or rooms and any(r not in m["configs"] for r in rooms):
                            raise ValueError("模式不包含指定房间")
                        materialize(configs, self.sim.read(db))
                        action = {"kind": "mode", "mode_name": name, "configs": configs, "version": m["version"]}
                    elif name == "睡眠模式":
                        action = {"kind": "sleep_preset", "mode_name": name, "rooms": rooms or list(ROOMS), "sources": SLEEP_SOURCES}
                    else:
                        raise ValueError("这个模式尚未配置，请先创建并填写模式参数，再预约")
                    if changes:
                        raise ValueError("预约模式与临时设备动作请分开设置，避免覆盖不明确")
                else:
                    action = {"kind": "changes", "changes": validate_changes(changes)}
                key = str(uuid.uuid4())
                local = datetime.fromtimestamp(due, ZONE).isoformat()
                if name:
                    description = name + (f" v{action['version']}" if "version" in action else "（参考初始方案）")
                else:
                    description = "；".join(ROOMS[c["room"]] + "：" + "、".join(LABELS.get(k, k) +
                        (("开启" if v else "关闭") if type(v) is bool else str(v)) for k, v in c["settings"].items()) for c in action["changes"])
                label = description + (" · 条件达到后执行" if kind == "condition" else f" · {local}")
                t = {"id": key, "label": label, "status": "pending", "created_at": now, "due_at": due,
                     "due_local": local, "timezone": str(ZONE), "repeat": repeat, "trigger": kind,
                     "conditions": conditions, "hold_seconds": hold, "expires_at": due + expiry,
                     "action": action, "condition_since": None, "last_checked": None, "history": []}
                self.put(db, "automation_tasks", key, t)
                result = {"status": "task_created", "task": t, "summary": f"已创建{label}。当前未执行设备动作。计时使用真实悉尼时间，Mac需保持唤醒且本机服务运行。"}
            elif operation == "cancel_task":
                task = self.get(db, "automation_tasks", task_id)
                if not task or task["status"] != "pending":
                    raise ValueError("只能取消等待中的任务；已执行或正在执行的任务不能撤销")
                task.update(status="cancelled", finished_at=now)
                self.put(db, "automation_tasks", task_id, task)
                result = {"status": "task_cancelled", "summary": f"已取消任务：{task['label']}"}
            elif operation == "run_task_now":
                task = self.get(db, "automation_tasks", task_id)
                if not task or task["status"] != "pending" or task["repeat"] != "once" or task["trigger"] == "condition":
                    raise ValueError("提前测试仅用于等待中的一次性定时任务；条件须实际满足，每日任务可用短延时的一次任务验证")
                task.update(original_due_at=task["due_at"], original_due_local=task["due_local"], test_advanced=True,
                            due_at=now, due_local=datetime.fromtimestamp(now, ZONE).isoformat(),
                            label="【测试提前执行】" + task["label"])
                self.put(db, "automation_tasks", task_id, task)
                result = {"status": "task_advanced", "task": task,
                          "summary": "本次任务已标记为测试提前执行，调度器将马上处理；完成后不会在原预约时间重复执行。"}
            else:
                raise ValueError("未知自动化操作")
            self.put(db, "automation_requests", request_id, result)
            return result

    def resolve_mode(self, name, rooms=None):
        mode_name(name)
        room_ids(rooms or [])
        with self.sim.db() as db:
            mode = self.get(db, "automation_modes", name)
        snapshot = self.sim.snapshot()
        if mode:
            selected = rooms or mode["rooms"]
            if any(r not in mode["configs"] for r in selected):
                raise ValueError("该模式未配置指定房间")
            configs = {r: mode["configs"][r] for r in selected}
            return materialize(configs, snapshot), {"mode_name": name, "version": mode["version"], "source": "用户保存的模式", "follow_up": ""}
        if name == "睡眠模式":
            selected = rooms or list(ROOMS)
            return materialize(sleep_preset(snapshot, selected), snapshot), {"mode_name": name, "source": "参考初始方案，尚未保存为个人模式", "sources": SLEEP_SOURCES,
                "follow_up": "这是凉爽、安静、黑暗原则下的参考初始方案，具体数值是可修改的演示起点。你需要修改哪些地方？调整满意后，可说将当前状态保存为睡眠模式。"}
        raise ValueError("此模式尚未配置，请说创建该模式并逐项填写参数")

    def apply_mode(self, request_id, name, rooms=None):
        # Command ledger handles replay after an interrupted application.
        with self.sim.db() as db:
            old = self.get(db, "automation_requests", request_id)
        if old and old.get("status") != "prepared":
            return old
        if old:
            changes, info = old["changes"], old["info"]
        else:
            changes, info = self.resolve_mode(name, rooms)
            with self.sim.db() as db:
                db.execute("BEGIN IMMEDIATE")
                concurrent = self.get(db, "automation_requests", request_id)
                if concurrent:
                    if concurrent.get("status") != "prepared":
                        return concurrent
                    changes, info = concurrent["changes"], concurrent["info"]
                else:
                    self.put(db, "automation_requests", request_id, {"status": "prepared", "changes": changes, "info": info})
        receipt = self.sim.apply(request_id, changes)
        result = {"status": "mode_applied", "receipt": receipt, **info, "summary": f"已应用{name}，设备参数以回执为准。"}
        with self.sim.db() as db:
            self.put(db, "automation_requests", request_id, result)
        return result

    def claim_due(self, snapshot, now=None):
        now = time.time() if now is None else now
        with self.sim.db() as db:
            db.execute("BEGIN IMMEDIATE")
            tasks = self.records(db, "automation_tasks", descending=False)
            for t in tasks:
                if t["status"] == "running":
                    return t  # Same occurrence and command ID; SQLite control ledger deduplicates.
                if t["status"] != "pending" or t["due_at"] > now:
                    continue
                if t["trigger"] != "condition" and now - t["due_at"] > 300:
                    if t["repeat"] == "daily":
                        self.next_day(t, now)
                        t["last_outcome"] = "missed"
                    else:
                        t.update(status="missed", note="错过执行时间超过5分钟，未补做")
                    self.put(db, "automation_tasks", t["id"], t)
                    continue
                if t["conditions"]:
                    if now > t["expires_at"]:
                        t.update(status="expired", note="条件等待超时，未执行")
                        self.put(db, "automation_tasks", t["id"], t)
                        continue
                    matched = all(snapshot["rooms"][c["room"]]["online"] and
                                  ((snapshot["rooms"][c["room"]][c["field"]] <= c["value"]) if c["operator"] == "<=" else
                                   (snapshot["rooms"][c["room"]][c["field"]] >= c["value"])) for c in t["conditions"])
                    if not matched or t.get("last_checked") is None or now - t["last_checked"] > 5:
                        t["condition_since"] = now if matched else None
                    elif t["condition_since"] is None:
                        t["condition_since"] = now
                    t["last_checked"] = now
                    self.put(db, "automation_tasks", t["id"], t)
                    if not matched or now - t["condition_since"] < t["hold_seconds"]:
                        continue
                t.update(status="running", occurrence=f"{t['id']}:{int(t['due_at'] * 1000)}", started_at=now)
                self.put(db, "automation_tasks", t["id"], t)
                return t
        return None

    @staticmethod
    def next_day(task, now):
        dt = datetime.fromtimestamp(task["due_at"], ZONE)
        while dt.timestamp() <= now:
            dt += timedelta(days=1)
        task.update(due_at=dt.timestamp(), due_local=dt.isoformat(), status="pending", condition_since=None)
        task.pop("resolved_changes", None)
        task.pop("resolved_info", None)

    def task_changes(self, task):
        if task.get("user_id", DEFAULT_USER_ID) != self.sim.user_id:
            raise ValueError("任务不属于当前成员")
        with self.sim.db() as db:
            saved = self.get(db, "automation_tasks", task.get("id"))
        if saved is None:
            raise ValueError("任务不存在或不属于当前成员")
        task = saved
        if "resolved_changes" in task:
            return task["resolved_changes"], task.get("resolved_info", {})
        action = task["action"]
        snapshot = self.sim.snapshot()
        if action["kind"] == "changes":
            changes, info = action["changes"], {}
        elif action["kind"] == "mode":
            changes, info = materialize(action["configs"], snapshot), {"mode_name": action["mode_name"], "version": action["version"]}
        else:
            changes = materialize(sleep_preset(snapshot, action["rooms"]), snapshot)
            info = {"mode_name": action["mode_name"], "sources": SLEEP_SOURCES, "follow_up": "首次睡眠模式参考方案已执行。你需要修改哪些地方？满意后可明确保存为睡眠模式。"}
        with self.sim.db() as db:
            db.execute("BEGIN IMMEDIATE")
            saved = self.get(db, "automation_tasks", task["id"])
            if saved is None:
                raise ValueError("任务不存在或不属于当前成员")
            saved.update(resolved_changes=changes, resolved_info=info)
            self.put(db, "automation_tasks", task["id"], saved)
        return changes, info

    def finish_task(self, key, receipt=None, error=None, now=None):
        now = time.time() if now is None else now
        with self.sim.db() as db:
            db.execute("BEGIN IMMEDIATE")
            t = self.get(db, "automation_tasks", key)
            if t is None:
                raise ValueError("任务不存在或不属于当前成员")
            outcome = "failed" if error else "completed"
            t["history"] = (t["history"] + [{"at": now, "status": outcome, "error": error, "command_id": (receipt or {}).get("command_id")}])[-12:]
            t.update(last_outcome=outcome, last_error=error, last_receipt=receipt, finished_at=now, status=outcome)
            if t["repeat"] == "daily":
                self.next_day(t, now)
            self.put(db, "automation_tasks", key, t)
