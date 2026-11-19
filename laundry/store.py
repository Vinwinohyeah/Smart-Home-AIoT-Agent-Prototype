import json
import sqlite3
import uuid
from pathlib import Path


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS profile (key TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS photos (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS captures (id TEXT PRIMARY KEY, data TEXT NOT NULL)")

    def get(self, sid, defaults, home_id=None):
        try:
            sid = str(uuid.UUID(sid))
        except (ValueError, TypeError, AttributeError):
            sid = str(uuid.uuid4())
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT data FROM sessions WHERE id=?", (sid,)).fetchone()
        data = json.loads(row[0]) if row else {"id": sid, "request": defaults, "messages": [], "last_plan": None}
        # Lazy migration: retain all existing conversations and plans.
        data.setdefault("task", {"status": "draft", "goal": "", "deadline": None,
                                 "accepted_plan": None, "events": [], "revision": 0})
        if not row and home_id:
            data["task"]["home_id"] = home_id
        data.setdefault("candidates", [])
        data.setdefault("pending_changes", [])
        return data

    def residences(self):
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT data FROM settings WHERE key='residences'").fetchone()
        return json.loads(row[0]) if row else {"revision": 0, "selected": "sydney-public-01", "homes": {}}

    def set_residences(self, data, expected_revision):
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM settings WHERE key='residences'").fetchone()
            current = json.loads(row[0]) if row else {"revision": 0}
            if current["revision"] != expected_revision:
                raise ValueError("住宅资料已在其他页面更新，请刷新后再试")
            data["revision"] = expected_revision + 1
            db.execute("INSERT INTO settings(key,data) VALUES('residences',?) ON CONFLICT(key) DO UPDATE SET data=excluded.data",
                       (json.dumps(data, ensure_ascii=False),))

    def photos(self, home_id):
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT data FROM photos ORDER BY rowid DESC").fetchall()
        return [json.loads(r[0]) for r in rows if json.loads(r[0])["home_id"] == home_id]

    def photo(self, photo_id):
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT data FROM photos WHERE id=?", (photo_id,)).fetchone()
        if not row:
            raise ValueError("照片不存在")
        return json.loads(row[0])

    def save_photo(self, data):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO photos(id,data) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                       (data["id"], json.dumps(data, ensure_ascii=False)))

    def captures(self, home_id):
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT data FROM captures ORDER BY rowid DESC").fetchall()
        return [json.loads(r[0]) for r in rows if json.loads(r[0])["home_id"] == home_id]

    def capture(self, capture_id):
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT data FROM captures WHERE id=?", (capture_id,)).fetchone()
        if not row:
            raise ValueError("阳台资料组不存在")
        return json.loads(row[0])

    def save_capture(self, data, photos=()):
        with sqlite3.connect(self.path) as db:
            for photo in photos:
                db.execute("INSERT INTO photos(id,data) VALUES(?,?)", (photo["id"], json.dumps(photo, ensure_ascii=False)))
            db.execute("INSERT INTO captures(id,data) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                       (data["id"], json.dumps(data, ensure_ascii=False)))

    def recent(self):
        with sqlite3.connect(self.path) as db:
            rows = db.execute("SELECT data FROM sessions ORDER BY rowid DESC LIMIT 20").fetchall()
        result = []
        for row in rows:
            data = json.loads(row[0]); task = data.get("task", {})
            result.append({"id": data["id"], "title": task.get("goal") or data.get("request", {}).get("date", "洗晒任务"),
                           "status": task.get("status", "draft")})
        return result

    def profile(self):
        with sqlite3.connect(self.path) as db:
            return {key: json.loads(raw) for key, raw in db.execute("SELECT key,data FROM profile")}

    def set_memory(self, key, value, now, expected=None):
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT data FROM profile WHERE key=?", (key,)).fetchone()
            current = json.loads(row[0]) if row else None
            if current != expected:
                raise ValueError("这条偏好已在其他页面更新，请重新查看后保存")
            if value is None:
                db.execute("DELETE FROM profile WHERE key=?", (key,))
            else:
                record = {"value": value, "confirmed_at": now, "source": "用户确认"}
                db.execute("INSERT INTO profile(key,data) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET data=excluded.data",
                           (key, json.dumps(record, ensure_ascii=False)))

    def save(self, data):
        data["messages"] = data["messages"][-40:]
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO sessions(id,data) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                       (data["id"], json.dumps(data, ensure_ascii=False)))
