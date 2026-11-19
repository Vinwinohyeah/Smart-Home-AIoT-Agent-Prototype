"""Explicit household members and private preferences, without biometric claims."""
import copy
import json
import math
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

DEFAULT_USER_ID = "default"
DEFAULT_PROFILE = {"temperature": 25, "humidity_min": 40, "humidity_max": 50, "quiet": False,
                   "source": "资料参考起点 v2：25°C / 40—50%RH；非人人通用最优值"}
UNKNOWN_LOCATION = "尚未说明位置；请选择区域或通过语音说明"


def user_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        raise ValueError("成员ID无效")
    return value


def storage_key(owner, key):
    """Keep legacy default keys while separating every other member's ledger."""
    user_id(owner)
    if not isinstance(key, str):
        raise ValueError("记录ID无效")
    return key if owner == DEFAULT_USER_ID else f"{owner}::{key}"


def checked_profile(values, previous=None):
    fields = {"temperature", "humidity_min", "humidity_max", "quiet"}
    if not isinstance(values, dict) or not set(values) <= fields:
        raise ValueError("偏好字段错误")
    profile = {k: v for k, v in (previous or DEFAULT_PROFILE).items() if k in fields}
    profile.update(values)
    for key, low, high in (("temperature", 20, 28), ("humidity_min", 30, 60), ("humidity_max", 45, 65)):
        value = profile.get(key)
        if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"{key}应在{low}—{high}之间")
    if type(profile.get("quiet")) is not bool or profile["humidity_min"] >= profile["humidity_max"]:
        raise ValueError("请检查湿度范围和安静偏好")
    return dict(profile, source="用户在界面明确保存的偏好")


class MemberStore:
    def __init__(self, db_path):
        self.path = str(db_path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS home_members (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            if not db.execute("SELECT 1 FROM home_members WHERE id=?", (DEFAULT_USER_ID,)).fetchone():
                legacy = {}
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='state'").fetchone():
                    row = db.execute("SELECT data FROM state WHERE id=1").fetchone()
                    legacy = json.loads(row[0]) if row else {}
                now = time.time()
                member = {"id": DEFAULT_USER_ID, "name": "默认成员", "profile": copy.deepcopy(legacy.get("profile", DEFAULT_PROFILE)),
                          "user_room": legacy.get("user_room"), "location_source": legacy.get("location_source", UNKNOWN_LOCATION),
                          "created_at": now, "updated_at": now}
                self.put(db, member)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=15)
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def read(db, owner):
        user_id(owner)
        row = db.execute("SELECT data FROM home_members WHERE id=?", (owner,)).fetchone()
        if row is None:
            raise ValueError("成员不存在，请重新选择成员")
        return json.loads(row[0])

    @staticmethod
    def put(db, member):
        db.execute("INSERT OR REPLACE INTO home_members VALUES (?,?)", (member["id"], json.dumps(member, ensure_ascii=False)))

    def list(self):
        with self.db() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT data FROM home_members ORDER BY rowid")]

    def get(self, user_id):
        with self.db() as db:
            return self.read(db, user_id)

    def create(self, name):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 30 or any(ord(c) < 32 for c in name):
            raise ValueError("成员名称须为1—30字")
        name = name.strip()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if any(json.loads(row[0])["name"].casefold() == name.casefold() for row in db.execute("SELECT data FROM home_members")):
                raise ValueError("已有同名成员，请使用不同名称")
            now = time.time()
            member = {"id": uuid.uuid4().hex, "name": name, "profile": copy.deepcopy(DEFAULT_PROFILE),
                      "user_room": None, "location_source": UNKNOWN_LOCATION, "created_at": now, "updated_at": now}
            self.put(db, member)
            return member

    def update(self, user_id, profile=None):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            member = self.read(db, user_id)
            if profile is not None:
                member["profile"] = checked_profile(profile, member["profile"])
                member["updated_at"] = time.time()
                self.put(db, member)
            return member

    def delete(self, user_id):
        if user_id == DEFAULT_USER_ID:
            raise ValueError("默认成员不能删除")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            member = self.read(db, user_id)
            # Remove personal records only; shared sensors and device settings remain.
            for table, column in (("automation_modes", "data"), ("automation_tasks", "data"),
                                  ("automation_requests", "data"), ("runs", "data"),
                                  ("voice_events", "data"), ("commands", "receipt")):
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    continue
                for row in db.execute(f"SELECT id,{column} FROM {table}").fetchall():
                    if json.loads(row[1]).get("user_id", DEFAULT_USER_ID) == user_id:
                        db.execute(f"DELETE FROM {table} WHERE id=?", (row[0],))
            db.execute("DELETE FROM home_members WHERE id=?", (user_id,))
            return member
