"""SQLite-backed simulator. Every command is validated and committed atomically."""
import copy
import json
import math
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .members import DEFAULT_PROFILE, DEFAULT_USER_ID, MemberStore, checked_profile, storage_key, user_id as validate_user_id

ROOT = Path(__file__).resolve().parent
ROOMS = {"living": "客厅", "bedroom": "主卧", "study": "书房", "guest": "次卧"}


def number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"参数应在 {low}—{high} 之间")
    return value


class Simulator:
    def __init__(self, path, user_id=DEFAULT_USER_ID):
        self.path = str(path)
        self.user_id = validate_user_id(user_id)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS commands (id TEXT PRIMARY KEY, payload TEXT NOT NULL, receipt TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS voice_events (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            if not db.execute("SELECT 1 FROM state WHERE id=1").fetchone():
                self.write(db, self.fresh())
            else:
                s = self.read(db)
                before = copy.deepcopy(s)
                s.setdefault("user_room", None)
                s.setdefault("location_source", "尚未说明位置；请选择区域或通过语音说明")
                if s["location_source"].startswith("演示初始位置"):
                    s["user_room"] = None
                    s["location_source"] = "尚未说明位置；请选择区域或通过语音说明"
                s["rooms"]["bedroom"]["name"] = "主卧"
                for r in s["rooms"].values():
                    for key, value in {"light_on": False, "brightness": 70, "color_temperature": 4000,
                                       "ventilation_on": False, "ventilation_level": 2, "air_speed": .05}.items():
                        r.setdefault(key, value)
                desk = s["rooms"]["study"]
                for key, value in {"desk_light_on": False, "desk_brightness": 70, "desk_color_temperature": 4000}.items():
                    desk.setdefault(key, value)
                if s["profile"].get("source", "").startswith("演示默认值"):
                    s["profile"] = copy.deepcopy(DEFAULT_PROFILE)
                if s != before:
                    self.write(db, s)
        self.members = MemberStore(self.path)
        self.members.get(self.user_id)

    def for_user(self, user_id):
        """A cheap scoped view, without rerunning migrations or rewriting shared state."""
        self.members.get(user_id)
        view = object.__new__(type(self))
        view.path, view.user_id, view.members = self.path, user_id, self.members
        return view

    def scoped_state(self, db, state):
        member = self.members.read(db, self.user_id)
        state.update(profile=member["profile"], user_room=member["user_room"], location_source=member["location_source"],
                     user_id=self.user_id, member={"id": member["id"], "name": member["name"]})
        state["receipts"] = [x for x in state.get("receipts", []) if x.get("user_id", DEFAULT_USER_ID) == self.user_id]
        return state

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=15)
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def fresh(scenario="hot"):
        temperatures = {"hot": (30, 73), "comfortable": (26, 54), "cold": (23, 48), "dry": (27, 32)}
        if scenario not in temperatures:
            raise ValueError("未知场景")
        t, h = temperatures[scenario]
        rooms = {key: {"name": name, "temperature": t + i * .3, "humidity": h,
                       "online": True, "ac_on": False, "target_temperature": 26,
                       "fan_on": False, "dehumidifier_on": False, "humidifier_on": False,
                       "light_on": False, "brightness": 70, "color_temperature": 4000,
                       "ventilation_on": False, "ventilation_level": 2, "air_speed": .05,
                       "target_humidity": 55, "last_command": None}
                 for i, (key, name) in enumerate(ROOMS.items())}
        rooms["study"].update(desk_light_on=False, desk_brightness=70, desk_color_temperature=4000)
        return {"simulated": True, "scenario": scenario, "minutes": 0, "speed": 30,
                "user_room": None, "location_source": "尚未说明位置；请选择区域或通过语音说明",
                "wall": time.time(), "profile": copy.deepcopy(DEFAULT_PROFILE), "rooms": rooms,
                "history": [{"minute": 0, "rooms": copy.deepcopy(rooms)}], "receipts": []}

    @staticmethod
    def read(db):
        return json.loads(db.execute("SELECT data FROM state WHERE id=1").fetchone()[0])

    @staticmethod
    def write(db, state):
        db.execute("INSERT OR REPLACE INTO state VALUES (1,?)", (json.dumps(state, ensure_ascii=False),))

    def snapshot(self, advance=True):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            s = self.read(db)
            if advance:
                # Cap sleeping/background gaps: demo must not silently advance hours.
                dt = min(10, max(0, time.time() - s["wall"])) * s["speed"] / 60
                self.evolve(s, dt)
                self.write(db, s)
            return self.scoped_state(db, s)

    @staticmethod
    def evolve(s, minutes):
        s["wall"] = time.time()
        if minutes <= 0:
            return
        # Small steps avoid numerical overshoot when advancing five simulated minutes.
        remaining = minutes
        while remaining > 1e-8:
            dt = min(.2, remaining)
            for r in s["rooms"].values():
                if not r["online"]:
                    continue
                r["temperature"] += (29 - r["temperature"]) * .015 * dt
                r["humidity"] += (65 - r["humidity"]) * .008 * dt
                if r["ac_on"] and r["temperature"] > r["target_temperature"]:
                    r["temperature"] = max(r["target_temperature"], r["temperature"] - .35 * dt)
                    r["humidity"] = max(40, r["humidity"] - .12 * dt)
                if r["dehumidifier_on"] and r["humidity"] > r["target_humidity"]:
                    r["humidity"] = max(r["target_humidity"], r["humidity"] - 1.1 * dt)
                if r["humidifier_on"] and r["humidity"] < r["target_humidity"]:
                    r["humidity"] = min(r["target_humidity"], r["humidity"] + 1.2 * dt)
            remaining -= dt
        s["minutes"] = round(s["minutes"] + minutes, 3)
        for r in s["rooms"].values():
            r["temperature"] = round(r["temperature"], 3)
            r["humidity"] = round(r["humidity"], 3)
        s["history"].append({"minute": s["minutes"], "rooms": copy.deepcopy(s["rooms"])})
        s["history"] = s["history"][-180:]

    def reset(self, scenario):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = self.read(db)
            s = self.fresh(scenario)
            s["profile"] = old["profile"]
            s["user_room"], s["location_source"] = old["user_room"], old["location_source"]
            self.write(db, s)
            return self.scoped_state(db, s)

    def advance(self, minutes=5):
        number(minutes, 0, 10)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            s = self.read(db)
            self.evolve(s, minutes)
            self.write(db, s)
            return self.scoped_state(db, s)

    def profile(self, profile):
        if set(profile) != {"temperature", "humidity_min", "humidity_max", "quiet"}:
            raise ValueError("偏好字段错误")
        profile = checked_profile(profile)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            member = self.members.read(db, self.user_id)
            member.update(profile=profile, updated_at=time.time())
            self.members.put(db, member)
            s = self.read(db)
            return self.scoped_state(db, s)

    def online(self, room, online):
        if room not in ROOMS or type(online) is not bool:
            raise ValueError("无效设备状态")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            s = self.read(db)
            s["rooms"][room]["online"] = online
            self.write(db, s)
            return self.scoped_state(db, s)

    def location(self, room, source="用户在页面选择的模拟位置"):
        if room is not None and room not in ROOMS:
            raise ValueError("未知房间位置")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            member = self.members.read(db, self.user_id)
            member.update(user_room=room, location_source=source if room else "尚未说明位置；请选择区域或通过语音说明", updated_at=time.time())
            self.members.put(db, member)
            s = self.read(db)
            return self.scoped_state(db, s)

    def apply(self, command_id, changes):
        if not isinstance(command_id, str) or not 1 <= len(command_id) <= 120:
            raise ValueError("命令 ID 无效")
        if not isinstance(changes, list) or not 1 <= len(changes) <= 4:
            raise ValueError("一个批次应包含 1—4 个房间")
        allowed = {"ac_on", "fan_on", "dehumidifier_on", "humidifier_on", "target_temperature", "target_humidity", "light_on", "brightness", "color_temperature", "ventilation_on", "ventilation_level", "desk_light_on", "desk_brightness", "desk_color_temperature"}
        payload = json.dumps(changes, sort_keys=True)
        ledger_key = storage_key(self.user_id, command_id)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self.members.read(db, self.user_id)
            previous = db.execute("SELECT payload,receipt FROM commands WHERE id=?", (ledger_key,)).fetchone()
            if previous:
                if json.loads(previous[1]).get("user_id", DEFAULT_USER_ID) != self.user_id:
                    raise ValueError("命令ID不属于当前成员")
                if previous[0] != payload:
                    raise ValueError("相同命令 ID 不能用于不同参数")
                return dict(json.loads(previous[1]), deduplicated=True)
            s = self.read(db)
            changed = []
            for change in changes:
                if not isinstance(change, dict) or set(change) != {"room", "settings"}:
                    raise ValueError("控制字段无效")
                room, settings = change["room"], change["settings"]
                if room not in ROOMS or room in changed or not isinstance(settings, dict) or not settings or not set(settings) <= allowed:
                    raise ValueError("房间或属性无效")
                if any(k.startswith("desk_") for k in settings) and room != "study":
                    raise ValueError("书桌灯只属于书房，不能控制其他房间")
                r = s["rooms"][room]
                if not r["online"]:
                    raise ValueError(f"{r['name']}设备离线，整个批次未执行")
                for key, value in settings.items():
                    if key.endswith("_on"):
                        if type(value) is not bool:
                            raise ValueError("开关必须是布尔值")
                    else:
                        bounds = {"target_temperature": (20, 28), "target_humidity": (30, 65),
                                  "brightness": (1, 100), "color_temperature": (2700, 6500),
                                  "desk_brightness": (1, 100), "desk_color_temperature": (2700, 6500),
                                  "ventilation_level": (1, 3)}
                        number(value, *bounds[key])
                        if key == "ventilation_level" and value not in (1, 2, 3):
                            raise ValueError("通风档位只能为1、2、3")
                r.update(settings)
                if "target_temperature" in settings or "ac_on" in settings:
                    r["last_temperature_user_id"] = self.user_id
                r["air_speed"] = round((.05 + .05 * r["ventilation_level"] if r["ventilation_on"] else .05) + (.1 if r["fan_on"] else 0), 2)
                if r["dehumidifier_on"] and r["humidifier_on"]:
                    raise ValueError("除湿与加湿不能同时开启，整个批次未执行")
                r["last_command"] = command_id
                changed.append(room)
            receipt = {"command_id": command_id, "status": "confirmed_simulated", "simulated": True,
                       "at": time.time(), "user_id": self.user_id, "rooms": {key: copy.deepcopy(s["rooms"][key]) for key in changed},
                       "note": "模拟属性回读已确认；尚不代表温湿度达到目标"}
            s["receipts"] = (s["receipts"] + [receipt])[-30:]
            self.write(db, s)
            db.execute("INSERT INTO commands VALUES (?,?,?)", (ledger_key, payload, json.dumps(receipt)))
            return receipt

    def save_run(self, run):
        with self.db() as db:
            self.members.read(db, self.user_id)
            run = dict(run, user_id=self.user_id)
            db.execute("INSERT OR REPLACE INTO runs VALUES (?,?)", (storage_key(self.user_id, run["id"]), json.dumps(run, ensure_ascii=False)))

    def recent(self):
        with self.db() as db:
            self.members.read(db, self.user_id)
            rows = (json.loads(r[0]) for r in db.execute("SELECT data FROM runs ORDER BY rowid DESC"))
            return [dict(r, user_id=self.user_id) for r in rows if r.get("user_id", DEFAULT_USER_ID) == self.user_id][:8]

    def save_voice_event(self, event):
        with self.db() as db:
            self.members.read(db, self.user_id)
            event = dict(event, user_id=self.user_id)
            db.execute("INSERT OR REPLACE INTO voice_events VALUES (?,?)", (storage_key(self.user_id, event["id"]), json.dumps(event, ensure_ascii=False)))

    def voice_audit(self):
        with self.db() as db:
            self.members.read(db, self.user_id)
            events = [json.loads(row[0]) for row in db.execute("SELECT data FROM voice_events ORDER BY rowid DESC")]
            events = [e for e in events if e.get("user_id", DEFAULT_USER_ID) == self.user_id][:100]
            # Keep the discontinued English-name experiment out of the Chinese-name score.
            events = [e for e in events if e.get("wake_name") == "小方" or "小方" in e.get("detail", "") or e.get("transcript", "").startswith(("小方", "小芳"))]
            for event in events:
                if event.get("job_id"):
                    row = db.execute("SELECT data FROM runs WHERE id=?", (storage_key(self.user_id, event["job_id"]),)).fetchone()
                    if row:
                        run = json.loads(row[0])
                        event["response"] = run.get("text", "")
                        event["job_status"] = run["status"]
                        event["provider"] = run.get("provider")
        positives = [x for x in events if x.get("expected_wake") is True]
        negatives = [x for x in events if x.get("expected_wake") is False]
        passed = sum(x.get("correct") is True and x.get("woke") is True and x.get("job_status") == "done" and x.get("provider") == "codex" for x in positives)
        false_wakes = sum(x.get("woke") is True for x in negatives)
        rate = round(passed / len(positives) * 100, 1) if positives else None
        return {"events": events, "positive_total": len(positives), "positive_passed": passed,
                "positive_rate": rate, "negative_total": len(negatives), "false_wakes": false_wakes,
                "accepted": len(positives) >= 20 and rate >= 85 and len(negatives) >= 5 and false_wakes == 0}

    def mark_voice(self, key, expected_wake, correct):
        if type(expected_wake) is not bool or type(correct) is not bool:
            raise ValueError("验收标记无效")
        with self.db() as db:
            self.members.read(db, self.user_id)
            ledger_key = storage_key(self.user_id, key)
            row = db.execute("SELECT data FROM voice_events WHERE id=?", (ledger_key,)).fetchone()
            if not row:
                raise ValueError("语音记录不存在")
            event = json.loads(row[0])
            if event.get("user_id", DEFAULT_USER_ID) != self.user_id:
                raise ValueError("语音记录不属于当前成员")
            event.update(expected_wake=expected_wake, correct=correct)
            db.execute("UPDATE voice_events SET data=? WHERE id=?", (json.dumps(event, ensure_ascii=False), ledger_key))
        return self.voice_audit()


def tokens(text):
    chars = re.findall(r"[\u4e00-\u9fff]|[a-z0-9]+", text.lower())
    return set(chars + [a + b for a, b in zip(chars, chars[1:])])


def search_knowledge(query):
    """Local lexical retrieval; returned passages are supplied to the model (RAG)."""
    if not isinstance(query, str) or not 1 <= len(query) <= 1000:
        raise ValueError("检索词长度无效")
    q = tokens(query)
    hits = []
    for file in sorted((ROOT / "knowledge").glob("*.md")):
        for i, chunk in enumerate(file.read_text().split("\n## ")[1:]):
            title, _, body = chunk.partition("\n")
            terms = tokens(title + body)
            score = len(q & terms) / max(1, len(q))
            if score:
                hits.append({"source": file.name, "chunk": i + 1, "title": title,
                             "text": body.strip(), "score": round(score, 3)})
    return sorted(hits, key=lambda x: -x["score"])[:3]
