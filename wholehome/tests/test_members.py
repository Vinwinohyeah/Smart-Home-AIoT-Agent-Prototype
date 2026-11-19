import asyncio
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from wholehome.agent import Agent, rule_action
from wholehome.automation import AutomationStore
from wholehome.members import MemberStore
from wholehome.simulator import Simulator


class MemberTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "home.sqlite3"
        self.sim = Simulator(self.path)
        self.members = MemberStore(self.path)
        self.a = self.members.create("甲")
        self.b = self.members.create("乙")
        self.sa, self.sb = self.sim.for_user(self.a["id"]), self.sim.for_user(self.b["id"])

    def store(self, sim):
        return AutomationStore(sim)

    def timer(self, store, request="timer", now=None):
        return store.manage(request, "create_task", now=now, trigger={"kind": "delay", "delay_seconds": 1},
                            changes=[{"room": "living", "settings": {"light_on": False}}])["task"]

    def test_member_crud_validates_and_does_not_copy_another_members_profile(self):
        self.members.update(self.a["id"], profile={"temperature": 22, "quiet": True})
        self.assertEqual(self.members.get(self.a["id"])["profile"]["temperature"], 22)
        self.assertEqual(self.members.get(self.b["id"])["profile"]["temperature"], 25)
        with self.assertRaises(ValueError):
            self.members.create("甲")
        for value in (True, float("nan"), 16):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.members.update(self.a["id"], profile={"temperature": value})
        with self.assertRaises(ValueError):
            self.members.update(self.a["id"], profile={"humidity_min": 55})
        with self.assertRaises(ValueError):
            self.members.delete("default")
        self.assertEqual(len(self.members.list()), 3)

    def test_shared_devices_and_private_profile_location_survive_reset_and_restart(self):
        self.sa.profile({"temperature": 22, "humidity_min": 35, "humidity_max": 45, "quiet": True})
        self.sb.profile({"temperature": 27, "humidity_min": 45, "humidity_max": 60, "quiet": False})
        self.sa.location("study")
        self.sb.location("bedroom")
        self.sa.apply("light", [{"room": "living", "settings": {"light_on": True}}])
        self.assertTrue(self.sb.snapshot(False)["rooms"]["living"]["light_on"])
        self.assertEqual(self.sa.snapshot(False)["profile"]["temperature"], 22)
        self.assertEqual(self.sb.snapshot(False)["profile"]["temperature"], 27)
        self.assertIsNone(self.sim.snapshot(False)["user_room"])
        self.sb.reset("cold")
        restored = Simulator(self.path, self.a["id"]).snapshot(False)
        self.assertEqual((restored["user_room"], restored["profile"]["temperature"]), ("study", 22))
        self.assertEqual(self.sb.snapshot(False)["user_room"], "bedroom")

    def test_for_user_does_not_reinitialize_or_overwrite_shared_state(self):
        self.sim.apply("latest", [{"room": "study", "settings": {"desk_brightness": 91, "desk_light_on": True}}])
        with self.sim.db() as db:
            before = db.execute("SELECT data FROM state WHERE id=1").fetchone()[0]
        for _ in range(10):
            self.sim.for_user(self.b["id"]).snapshot(False)
        with self.sim.db() as db:
            after = db.execute("SELECT data FROM state WHERE id=1").fetchone()[0]
        self.assertEqual(before, after)

    def test_other_member_reset_and_reinitialization_never_replace_saved_default_profile(self):
        self.sim.profile({"temperature": 24, "humidity_min": 35, "humidity_max": 45, "quiet": True})
        self.members.update(self.b["id"], profile={"temperature": 27})
        self.sb.reset("cold")
        for _ in range(3):
            self.assertEqual(MemberStore(self.path).get("default")["profile"]["temperature"], 24)
            self.assertEqual(Simulator(self.path).snapshot(False)["profile"]["temperature"], 24)
            self.assertEqual(Simulator(self.path, self.b["id"]).snapshot(False)["profile"]["temperature"], 27)

    def test_same_command_and_history_ids_are_separate_for_each_member(self):
        self.sa.apply("same", [{"room": "living", "settings": {"light_on": True}}])
        receipt = self.sb.apply("same", [{"room": "living", "settings": {"light_on": False}}])
        self.assertEqual(receipt["user_id"], self.b["id"])
        self.assertTrue(self.sb.apply("same", [{"room": "living", "settings": {"light_on": False}}])["deduplicated"])
        self.assertFalse(self.sa.snapshot(False)["rooms"]["living"]["light_on"])
        for sim, text in ((self.sa, "甲的历史"), (self.sb, "乙的历史")):
            sim.save_run({"id": "same-run", "message": text, "text": text, "room": "living", "status": "done", "provider": "codex"})
            sim.save_voice_event({"id": "same-event", "transcript": "小方开灯", "wake_name": "小方", "woke": True, "job_id": "same-run"})
        self.assertEqual(self.sa.recent()[0]["message"], "甲的历史")
        self.assertEqual(self.sb.recent()[0]["message"], "乙的历史")
        self.assertEqual(self.sim.recent(), [])
        self.sa.mark_voice("same-event", True, False)
        self.assertFalse(self.sa.voice_audit()["events"][0]["correct"])
        self.assertNotIn("correct", self.sb.voice_audit()["events"][0])

    def test_new_speaker_uses_own_default_before_feedback_microadjustment(self):
        self.members.update(self.b["id"], profile={"temperature": 27})
        self.sa.apply("a-cool", [{"room": "living", "settings": {"ac_on": True, "target_temperature": 22}}])
        def target():
            action = rule_action("客厅有点热", "living", [{"result": self.sb.snapshot(False)}], 1)
            return action["changes"][0]["settings"]["target_temperature"]
        self.assertEqual(target(), 27)
        self.sb.apply("b-cool", [{"room": "living", "settings": {"ac_on": True, "target_temperature": 27}}])
        self.assertEqual(target(), 26.5)

    def test_same_mode_names_versions_and_followup_drafts_do_not_cross_members(self):
        a, b = self.store(self.sa), self.store(self.sb)
        a.manage("same-request", "upsert_mode", name="工作模式", rooms=["study"], values={"target_temperature": 22})
        b.manage("same-request", "upsert_mode", name="工作模式", rooms=["study"], values={"target_temperature": 27})
        self.assertEqual(a.overview()["active_wizard"]["configs"]["study"]["target_temperature"], 22)
        self.assertEqual(b.overview()["active_wizard"]["configs"]["study"]["target_temperature"], 27)
        self.assertIsNone(self.store(self.sim).overview()["active_wizard"])
        a.manage("answer", "upsert_mode", name="工作模式", values={"target_humidity": 40})
        self.assertEqual(a.overview()["modes"][0]["version"], 2)
        self.assertEqual(b.overview()["modes"][0]["version"], 1)
        self.assertIsNone(b.overview()["modes"][0]["configs"]["study"]["target_humidity"])
        a.pause_wizard()
        self.assertIsNone(a.overview()["active_wizard"])
        self.assertIsNotNone(b.overview()["active_wizard"])

    def test_tasks_cannot_be_viewed_cancelled_claimed_or_completed_by_another_member(self):
        a, b = self.store(self.sa), self.store(self.sb)
        now = time.time()
        task = self.timer(a, now=now)
        self.assertEqual(task["user_id"], self.a["id"])
        self.assertEqual(b.overview()["tasks"], [])
        for operation in ("cancel_task", "run_task_now"):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                b.manage(operation, operation, task_id=task["id"])
        self.assertIsNone(b.claim_due(self.sb.snapshot(False), now + 2))
        with self.assertRaises(ValueError):
            b.task_changes(task)
        with self.assertRaises(ValueError):
            b.finish_task(task["id"])
        due = a.claim_due(self.sa.snapshot(False), now + 2)
        changes, _ = a.task_changes(due)
        receipt = self.sa.apply("task-" + due["occurrence"], changes)
        a.finish_task(task["id"], receipt, now=now + 2)
        self.assertEqual(a.overview()["tasks"][0]["status"], "completed")

    def test_delete_removes_only_personal_records_and_keeps_shared_devices(self):
        a, b = self.store(self.sa), self.store(self.sb)
        self.timer(a)
        self.timer(b)
        a.manage("mode", "upsert_mode", name="阅读模式", rooms=["study"], values={"brightness": 80})
        self.sa.apply("turn-on", [{"room": "living", "settings": {"light_on": True}}])
        self.members.delete(self.a["id"])
        with self.assertRaises(ValueError):
            self.sa.snapshot(False)
        self.assertEqual(len(b.overview()["tasks"]), 1)
        self.assertTrue(self.sb.snapshot(False)["rooms"]["living"]["light_on"])
        with self.sim.db() as db:
            self.assertFalse(any(json.loads(row[0]).get("user_id") == self.a["id"]
                                 for row in db.execute("SELECT data FROM automation_tasks")))

    def test_real_mcp_subprocess_uses_trusted_member_context_and_private_defaults(self):
        self.members.update(self.b["id"], profile={"temperature": 27})
        self.store(self.sa).manage("draft", "upsert_mode", name="甲的模式", rooms=["study"], values={"brightness": 85})
        agent = Agent(self.path, Path(self.temp.name) / "agent")
        result = asyncio.run(agent.run("打开客厅空调", "living", "rules", lambda trace: None, "member-mcp", user_id=self.b["id"]))
        home = result["results"][0]["result"]
        self.assertEqual(home["member"]["id"], self.b["id"])
        self.assertEqual(home["profile"]["temperature"], 27)
        self.assertEqual(home["automations"]["modes"], [])
        self.assertEqual(self.sa.snapshot(False)["rooms"]["living"]["target_temperature"], 27)
        self.assertEqual(result["user_id"], self.b["id"])


class LegacyMigrationTests(unittest.TestCase):
    def test_legacy_preferences_location_history_and_modes_belong_only_to_default(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "legacy.sqlite3"
            state = Simulator.fresh()
            state["profile"]["temperature"] = 23
            state["user_room"] = "study"
            state["location_source"] = "用户旧版选择"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE state (id INTEGER PRIMARY KEY,data TEXT NOT NULL)")
                db.execute("INSERT INTO state VALUES (1,?)", (json.dumps(state),))
                db.execute("CREATE TABLE runs (id TEXT PRIMARY KEY,data TEXT NOT NULL)")
                db.execute("INSERT INTO runs VALUES ('old',?)", (json.dumps({"id": "old", "message": "旧对话"}),))
                db.execute("CREATE TABLE automation_modes (id TEXT PRIMARY KEY,data TEXT NOT NULL)")
                mode = {"name": "旧模式", "rooms": ["study"], "configs": {"study": {"target_temperature": 23}},
                        "parameters": {}, "version": 1, "status": "ready", "wizard_active": False}
                db.execute("INSERT INTO automation_modes VALUES ('旧模式',?)", (json.dumps(mode),))
                db.execute("CREATE TABLE automation_tasks (id TEXT PRIMARY KEY,data TEXT NOT NULL)")
                db.execute("INSERT INTO automation_tasks VALUES ('old-task',?)", (json.dumps({"id": "old-task", "status": "pending"}),))
                db.commit()
            sim = Simulator(path)
            members = MemberStore(path)
            other = sim.for_user(members.create("新成员")["id"])
            self.assertEqual(sim.snapshot(False)["profile"]["temperature"], 23)
            self.assertEqual(sim.snapshot(False)["user_room"], "study")
            self.assertEqual(sim.recent()[0]["message"], "旧对话")
            self.assertEqual(AutomationStore(sim).overview()["modes"][0]["user_id"], "default")
            self.assertEqual(AutomationStore(sim).overview()["tasks"][0]["user_id"], "default")
            self.assertEqual(other.snapshot(False)["profile"]["temperature"], 25)
            self.assertIsNone(other.snapshot(False)["user_room"])
            self.assertEqual(other.recent(), [])
            self.assertEqual(AutomationStore(other).overview()["modes"], [])
            self.assertEqual(AutomationStore(other).overview()["tasks"], [])


if __name__ == "__main__":
    unittest.main()
