import copy
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from wholehome.automation import AutomationStore, local_time, question
from wholehome.readback import SpeechPlayer, is_interrupt
from wholehome.server import App
from wholehome.simulator import Simulator


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sim = Simulator(Path(self.temp.name) / "home.sqlite3")
        self.store = AutomationStore(self.sim)
        self.now = datetime(2026, 11, 3, 13, 0, tzinfo=ZoneInfo("Australia/Sydney")).timestamp()

    def schedule(self, key="timer", **kwargs):
        args = {"trigger": {"kind": "delay", "delay_seconds": 30},
                "changes": [{"room": "living", "settings": {"light_on": False}}], "now": self.now}
        args.update(kwargs)
        return self.store.manage(key, "create_task", **args)["task"]

    def test_delay_is_not_immediate_and_fires_once_with_dedup(self):
        self.sim.apply("before", [{"room": "living", "settings": {"light_on": True}}])
        task = self.schedule()
        self.assertTrue(self.sim.snapshot(False)["rooms"]["living"]["light_on"])
        self.assertIsNone(self.store.claim_due(self.sim.snapshot(False), self.now + 29))
        due = self.store.claim_due(self.sim.snapshot(False), self.now + 30)
        changes, _ = self.store.task_changes(due)
        receipt = self.sim.apply("task-" + due["occurrence"] + "-1", changes)
        # Recover the same claimed occurrence with exactly the prepared payload.
        recovered = AutomationStore(self.sim).claim_due(self.sim.snapshot(False), self.now + 31)
        again, _ = self.store.task_changes(recovered)
        self.assertEqual(changes, again)
        self.assertTrue(self.sim.apply(receipt["command_id"], again)["deduplicated"])
        self.store.finish_task(task["id"], receipt, now=self.now + 31)
        self.assertIsNone(self.store.claim_due(self.sim.snapshot(False), self.now + 32))
        self.assertFalse(self.sim.snapshot(False)["rooms"]["living"]["light_on"])

    def test_condition_and_hold_offline_and_sampling_gap(self):
        self.schedule(trigger={"kind": "condition", "hold_seconds": 2, "conditions": [
            {"room": "living", "field": "temperature", "operator": "<=", "value": 25},
            {"room": "living", "field": "humidity", "operator": "<=", "value": 45}]})
        state = self.sim.snapshot(False)
        state["rooms"]["living"].update(temperature=25, humidity=50)
        self.assertIsNone(self.store.claim_due(state, self.now))
        state["rooms"]["living"]["humidity"] = 45
        state["rooms"]["living"]["online"] = False
        self.assertIsNone(self.store.claim_due(state, self.now + 1))
        state["rooms"]["living"]["online"] = True
        self.assertIsNone(self.store.claim_due(state, self.now + 2))
        self.assertIsNone(self.store.claim_due(state, self.now + 3))
        # A sleep/restart gap is not evidence of continuously satisfied conditions.
        self.assertIsNone(self.store.claim_due(state, self.now + 30))
        self.assertIsNone(self.store.claim_due(state, self.now + 31))
        self.assertEqual(self.store.claim_due(state, self.now + 32)["status"], "running")

    def test_task_cancel_expiry_and_missed_time(self):
        t = self.schedule()
        self.store.manage("cancel", "cancel_task", task_id=t["id"], now=self.now)
        self.assertIsNone(self.store.claim_due(self.sim.snapshot(False), self.now + 40))
        t = self.schedule("late")
        self.assertIsNone(self.store.claim_due(self.sim.snapshot(False), self.now + 400))
        self.assertEqual(next(x for x in self.store.overview()["tasks"] if x["id"] == t["id"])["status"], "missed")
        t = self.schedule("condition", trigger={"kind": "condition", "expires_seconds": 5, "conditions": [
            {"room": "living", "field": "humidity", "operator": "<=", "value": 10}]})
        self.assertIsNone(self.store.claim_due(self.sim.snapshot(False), self.now + 6))
        self.assertEqual(next(x for x in self.store.overview()["tasks"] if x["id"] == t["id"])["status"], "expired")

    def test_test_button_executes_future_once_without_replaying_original_time(self):
        task = self.schedule(trigger={"kind": "delay", "delay_seconds": 2400})
        advanced = self.store.manage("test-now", "run_task_now", task_id=task["id"], now=self.now + 1)["task"]
        self.assertEqual(advanced["original_due_at"], self.now + 2400)
        self.assertTrue(advanced["test_advanced"])
        due = self.store.claim_due(self.sim.snapshot(False), self.now + 1)
        changes, _ = self.store.task_changes(due)
        receipt = self.sim.apply("task-" + due["occurrence"] + "-1", changes)
        self.store.finish_task(task["id"], receipt, now=self.now + 2)
        self.assertIsNone(self.store.claim_due(self.sim.snapshot(False), self.now + 2401))
        condition = self.schedule("condition", trigger={"kind": "condition", "conditions": [
            {"room": "living", "field": "temperature", "operator": "<=", "value": 25}]})
        with self.assertRaises(ValueError):
            self.store.manage("no-fake-condition", "run_task_now", task_id=condition["id"], now=self.now)

    def test_invalid_names_and_values_never_change_devices(self):
        for name in ("工作", "模式", "睡眠模式;rm", " 工作模式"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.store.manage("bad", "upsert_mode", name=name, rooms=["study"], values={"target_temperature": 25})
        with self.assertRaises(ValueError):
            self.store.manage("bad-temp", "upsert_mode", name="工作模式", values={"target_temperature": 16})
        with self.assertRaises(ValueError):
            self.schedule(trigger={"kind": "delay", "delay_seconds": True})
        self.assertFalse(self.sim.snapshot(False)["rooms"]["study"]["ac_on"])

    def test_arbitrary_partial_mode_question_and_pause_persist(self):
        result = self.store.manage("one", "upsert_mode", name="创作模式", rooms=["study"], values={"target_temperature": 25}, now=self.now)
        self.assertIn("湿度", result["follow_up"])
        self.assertIsNone(result["mode"]["configs"]["study"]["target_humidity"])
        self.assertFalse(self.sim.snapshot(False)["rooms"]["study"]["ac_on"])
        result = self.store.manage("two", "upsert_mode", name="创作模式", values={"target_humidity": 40}, now=self.now)
        self.assertIn("亮度", result["follow_up"])
        self.store.pause_wizard()
        restored = AutomationStore(Simulator(self.sim.path)).overview()["modes"][0]
        self.assertEqual(restored["status"], "paused")
        self.assertEqual(restored["configs"]["study"]["target_temperature"], 25)
        self.assertEqual(restored["configs"]["study"]["target_humidity"], 40)
        self.assertIsNone(restored["configs"]["study"]["brightness"])
        self.assertIn("亮度", self.store.manage("resume", "resume_mode", name="创作模式", now=self.now)["follow_up"])

    def test_complete_utterance_keeps_all_given_parameters_and_only_asks_missing(self):
        result = self.store.manage("all", "upsert_mode", name="工作模式", rooms=["study"], values={
            "target_temperature": 25, "target_humidity": 40, "brightness": 85, "color_temperature": 5000, "ventilation_level": 2}, now=self.now)
        self.assertEqual(result["follow_up"], "风扇需要开启还是关闭？")
        result = self.store.manage("fan", "upsert_mode", name="工作模式", values={"fan_on": False}, now=self.now)
        self.assertEqual(result["mode"]["status"], "ready")
        self.assertEqual(result["follow_up"], "")
        applied = self.store.manage("apply-1", "apply_mode", name="工作模式")
        r = applied["receipt"]["rooms"]["study"]
        self.assertEqual((r["target_temperature"], r["target_humidity"], r["brightness"], r["color_temperature"], r["ventilation_level"]), (25, 40, 85, 5000, 2))

    def test_partial_mode_application_preserves_unspecified_devices(self):
        self.sim.apply("before", [{"room": "living", "settings": {"light_on": True, "brightness": 55, "fan_on": True}}])
        self.store.manage("draft", "upsert_mode", name="降温模式", rooms=["living"], values={"target_temperature": 24})
        self.store.manage("apply-1", "apply_mode", name="降温模式")
        r = self.sim.snapshot(False)["rooms"]["living"]
        self.assertEqual(r["target_temperature"], 24)
        self.assertTrue(r["light_on"])
        self.assertEqual(r["brightness"], 55)
        self.assertTrue(r["fan_on"])

    def test_capture_snapshot_excludes_readings_and_task_pins_mode_version(self):
        self.sim.apply("before", [{"room": "living", "settings": {"target_temperature": 20, "ac_on": True}}])
        first = self.store.manage("capture", "save_current_mode", name="观影模式", rooms=["living"])
        self.assertNotIn("temperature", first["mode"]["configs"]["living"])
        task = self.schedule("mode-task", name="观影模式", changes=[])
        self.store.manage("edit", "upsert_mode", name="观影模式", values={"target_temperature": 27})
        due = self.store.claim_due(self.sim.snapshot(False), self.now + 30)
        changes, info = self.store.task_changes(due)
        self.assertEqual(changes[0]["settings"]["target_temperature"], 20)
        self.assertEqual(info["version"], 1)
        self.assertEqual(task["action"]["version"], 1)

    def test_create_task_is_idempotent_and_sleep_preset_not_personal_mode(self):
        self.schedule("repeat")
        self.schedule("repeat")
        self.assertEqual(len(self.store.overview()["tasks"]), 1)
        result = self.store.manage("sleep-1", "apply_mode", name="睡眠模式")
        self.assertEqual(len(result["receipt"]["rooms"]), 4)
        self.assertIn("需要修改", result["follow_up"])
        self.assertTrue(result["sources"])
        self.assertEqual(self.store.overview()["modes"], [])

    def test_daily_local_clock_survives_dst_and_past_explicit_time_rejected(self):
        zone = ZoneInfo("Australia/Sydney")
        now = datetime(2026, 10, 3, 21, 0, tzinfo=zone).timestamp()
        task = self.schedule("daily", now=now, trigger={"kind": "at", "at_local": "22:00", "repeat": "daily"})
        due = self.store.claim_due(self.sim.snapshot(False), task["due_at"])
        self.store.finish_task(due["id"], receipt={"command_id": "x"}, now=task["due_at"] + 1)
        next_task = self.store.overview()["tasks"][0]
        self.assertIn("T22:00:00+11:00", next_task["due_local"])
        self.assertEqual(next_task["due_at"] - task["due_at"], 23 * 3600)
        with self.assertRaises(ValueError):
            local_time("2026-11-03T12:00:00+11:00", self.now)


class InterruptionTests(unittest.TestCase):
    def test_interrupt_semantics_and_no_device_command_confusion(self):
        for phrase in ("好了好了停止", "不用说了", "小方，别说了", "当前湿度百分之40。好了好了停止"):
            self.assertTrue(is_interrupt(phrase), phrase)
        for phrase in ("关闭空调", "温度达到25后关闭风扇", "好了，温度25度"):
            self.assertFalse(is_interrupt(phrase), phrase)

    def test_player_can_be_stopped_during_playback_and_before_start(self):
        player = SpeechPlayer()
        entered, finish = threading.Event(), threading.Event()
        proc = MagicMock()
        proc.returncode = 0
        proc.poll.return_value = None
        def communicate(*args, **kwargs):
            entered.set()
            self.assertTrue(finish.wait(3))
        def terminate():
            proc.returncode = -15
            finish.set()
        proc.communicate.side_effect = communicate
        proc.terminate.side_effect = terminate
        result = []
        with patch("wholehome.readback.subprocess.Popen", return_value=proc) as launch:
            thread = threading.Thread(target=lambda: result.append(player.play("房间状态", "voice")))
            thread.start()
            self.assertTrue(entered.wait(3))
            player.stop("voice")
            thread.join(3)
            self.assertEqual(result, [False])
            player.stop("never")
            self.assertFalse(player.play("不应播放", "never"))
            self.assertEqual(launch.call_count, 1)

    def test_unprefixed_answer_is_bound_to_draft_and_interrupt_retains_fields(self):
        with tempfile.TemporaryDirectory() as temp:
            app = App(temp)
            app.automations.manage("new", "upsert_mode", name="阅读模式", rooms=["study"], values={"target_temperature": 25})
            with patch("wholehome.server.threading.Thread"):
                job = app.submit({"message": "湿度40", "room": "living", "provider": "codex"})
            self.assertEqual(job["followup_mode"], "阅读模式")
            with patch.object(app.player, "stop") as stop:
                app.current_speech = "question"
                app.speaking = True
                app.interrupt()
                stop.assert_called_once_with("question")
            mode = app.automations.overview()["modes"][0]
            self.assertEqual(mode["configs"]["study"]["target_temperature"], 25)
            self.assertIsNone(mode["configs"]["study"]["target_humidity"])
            self.assertFalse(mode["wizard_active"])

    def test_actual_scheduler_thread_executes_a_delay_once_without_model(self):
        with tempfile.TemporaryDirectory() as temp:
            app = App(temp)
            app.readback_enabled = False
            app.sim.apply("before", [{"room": "living", "settings": {"light_on": True}}])
            task = app.automations.manage("timer", "create_task", trigger={"kind": "delay", "delay_seconds": 2400},
                    changes=[{"room": "living", "settings": {"light_on": False}}])["task"]
            app.direct_automation({"operation": "run_task_now", "task_id": task["id"]})
            deadline = time.monotonic() + 3
            while app.busy and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue(app.sim.snapshot(False)["rooms"]["living"]["light_on"])
            with patch.object(app.agent, "run") as model:
                app.start_scheduler()
                try:
                    deadline = time.monotonic() + 6
                    while time.monotonic() < deadline:
                        current = next(x for x in app.automations.overview()["tasks"] if x["id"] == task["id"])
                        if current["status"] == "completed" and not app.busy:
                            break
                        time.sleep(.05)
                    self.assertEqual(current["status"], "completed")
                    self.assertFalse(app.sim.snapshot(False)["rooms"]["living"]["light_on"])
                    self.assertEqual(len(current["history"]), 1)
                    self.assertEqual(app.sim.recent()[0]["source"], "automation")
                    model.assert_not_called()
                finally:
                    app.scheduler_stop.set()

    def test_due_task_preempts_long_readback_without_waiting_for_it(self):
        with tempfile.TemporaryDirectory() as temp:
            app = App(temp)
            release = threading.Event()
            now = time.time()
            for index, field in enumerate(("light_on", "fan_on"), 1):
                app.automations.manage(str(index), "create_task", trigger={"kind": "delay", "delay_seconds": index},
                    changes=[{"room": "living", "settings": {field: False}}], now=now)
            plays = []
            def playback(text, key):
                plays.append(key)
                if len(plays) == 1:
                    release.wait(5)
                    return False
                return True
            with patch.object(app.player, "play", side_effect=playback), patch.object(app.player, "stop", side_effect=lambda key: release.set()) as stop:
                app.start_scheduler()
                try:
                    deadline = time.monotonic() + 4.5
                    while time.monotonic() < deadline:
                        tasks = app.automations.overview()["tasks"]
                        if all(t["status"] == "completed" for t in tasks) and not app.busy:
                            break
                        time.sleep(.05)
                    self.assertTrue(all(t["status"] == "completed" for t in tasks))
                    self.assertTrue(stop.called)
                    self.assertEqual(len(plays), 2)
                finally:
                    release.set()
                    app.scheduler_stop.set()


if __name__ == "__main__":
    unittest.main()
