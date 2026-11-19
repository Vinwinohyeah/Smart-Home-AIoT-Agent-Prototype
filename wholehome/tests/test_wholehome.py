import asyncio
import copy
import tempfile
import unittest
from pathlib import Path

from wholehome.agent import Agent, validate_action, validate_scope
from wholehome.simulator import Simulator, search_knowledge
from wholehome.wake import wake_command
from wholehome.server import App


class SimulatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sim = Simulator(Path(self.temp.name) / "home.sqlite3")

    def test_control_changes_environment_and_only_selected_room(self):
        before = self.sim.snapshot(False)
        changes = [{"room": "living", "settings": {"ac_on": True, "dehumidifier_on": True}}]
        receipt = self.sim.apply("one", changes)
        after = self.sim.advance(5)
        self.assertEqual(receipt["status"], "confirmed_simulated")
        self.assertLess(after["rooms"]["living"]["temperature"], before["rooms"]["living"]["temperature"] - 1)
        self.assertLess(after["rooms"]["living"]["humidity"], before["rooms"]["living"]["humidity"] - 4)
        self.assertFalse(after["rooms"]["bedroom"]["ac_on"])

    def test_atomic_batch_rejects_offline_room(self):
        self.sim.online("bedroom", False)
        with self.assertRaises(ValueError):
            self.sim.apply("bad", [{"room": "living", "settings": {"ac_on": True}},
                                   {"room": "bedroom", "settings": {"ac_on": True}}])
        self.assertFalse(self.sim.snapshot(False)["rooms"]["living"]["ac_on"])

    def test_command_dedup_and_payload_conflict(self):
        changes = [{"room": "living", "settings": {"ac_on": True}}]
        self.sim.apply("repeat", changes)
        self.assertTrue(self.sim.apply("repeat", changes)["deduplicated"])
        with self.assertRaises(ValueError):
            self.sim.apply("repeat", [{"room": "living", "settings": {"ac_on": False}}])
        self.assertEqual(len(self.sim.snapshot(False)["receipts"]), 1)

    def test_interlock_and_invalid_temperature_rejected(self):
        for settings in [{"dehumidifier_on": True, "humidifier_on": True},
                         {"target_temperature": 16}, {"ac_on": "true"}, {"target_temperature": float("nan")},
                         {"target_temperature": True}, {"shell": "x"}]:
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.sim.apply("invalid", [{"room": "living", "settings": settings}])
        self.assertFalse(self.sim.snapshot(False)["rooms"]["living"]["dehumidifier_on"])

    def test_explicit_preferences_survive_reset_and_restart(self):
        profile = {"temperature": 25, "humidity_min": 45, "humidity_max": 55, "quiet": True}
        self.sim.profile(profile)
        self.sim.reset("hot")
        other = Simulator(self.sim.path)
        self.assertEqual(other.snapshot(False)["profile"]["temperature"], 25)
        self.assertIn("用户", other.snapshot(False)["profile"]["source"])

    def test_retrieval_has_sources_and_no_results_when_unrelated(self):
        hits = search_knowledge("闷热 湿热")
        self.assertTrue(hits)
        self.assertIn("闷热", hits[0]["title"])
        self.assertEqual(hits[0]["source"], "climate.md")
        self.assertEqual(search_knowledge("xyzxyz"), [])

    def test_fan_does_not_cool_air_and_thermostat_does_not_overshoot(self):
        original = self.sim.snapshot(False)
        self.sim.apply("fan", [{"room": "living", "settings": {"fan_on": True}}])
        after = self.sim.advance(5)
        self.assertAlmostEqual(after["rooms"]["living"]["temperature"], after["rooms"]["bedroom"]["temperature"] - .3 * (.997 ** 25), places=2)
        self.sim.apply("ac", [{"room": "living", "settings": {"ac_on": True, "target_temperature": 26}}])
        for _ in range(10):
            after = self.sim.advance(10)
        self.assertGreaterEqual(after["rooms"]["living"]["temperature"], 26)


class MCPGraphTests(unittest.TestCase):
    def test_wake_and_location_gate_precede_model_and_devices(self):
        with tempfile.TemporaryDirectory() as temp:
            app = App(temp)
            app.agent.run = lambda *args: self.fail("未唤醒或位置未知时不应调用模型")
            self.assertIsNone(wake_command("我觉得有点热"))
            self.assertIsNone(wake_command("我说 小方 我热"))
            self.assertIsNone(wake_command("小明 我热"))
            self.assertEqual(wake_command("小方，房间太暗了"), "房间太暗了")
            self.assertEqual(wake_command("小芳，我热"), "我热")
            self.assertIsNone(app.sim.snapshot(False)["user_room"])
            for text in ("我热", "房间太暗了", "小方，房间太暗了"):
                result = app.submit({"message": text, "room": "living", "provider": "rules"})
                self.assertEqual(result["status"], "ignored")
                self.assertFalse(app.busy)
                self.assertEqual(app.jobs, {})
            app.sim.location("study")
            self.assertEqual(app.sim.snapshot(False)["user_room"], "study")
            app.sim.location(None)
            self.assertIsNone(app.sim.snapshot(False)["user_room"])

    def test_room_and_desk_scope_guard(self):
        validate_scope("书桌太暗了", "living", [{"room": "study", "settings": {"desk_light_on": True}}])
        for message, changes in [
            ("书桌太暗了", [{"room": "study", "settings": {"light_on": True}}]),
            ("房间太暗了", [{"room": "living", "settings": {"light_on": True}}]),
            ("主卧不够温馨", [{"room": "guest", "settings": {"light_on": True}}]),
        ]:
            with self.subTest(message=message), self.assertRaises(ValueError):
                validate_scope(message, "bedroom", changes)

    def test_mcp_lighting_desk_and_explicit_temperature(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp)
            sim = Simulator(p / "home.sqlite3")
            agent = Agent(sim.path, p)
            async def run(message, key):
                return await agent.run(message, "living", "rules", lambda trace: None, key)
            asyncio.run(run("书桌太暗了", "desk"))
            state = sim.snapshot(False)
            self.assertTrue(state["rooms"]["study"]["desk_light_on"])
            self.assertFalse(state["rooms"]["study"]["light_on"])
            self.assertFalse(state["rooms"]["living"]["light_on"])
            asyncio.run(run("主卧不够温馨", "warm"))
            state = sim.snapshot(False)
            self.assertEqual(state["rooms"]["bedroom"]["color_temperature"], 2700)
            self.assertTrue(state["rooms"]["bedroom"]["light_on"])
            asyncio.run(run("打开空调调到20度", "explicit"))
            state = sim.snapshot(False)
            self.assertEqual(state["rooms"]["living"]["target_temperature"], 20)
            self.assertFalse(state["rooms"]["living"]["dehumidifier_on"])
            asyncio.run(run("打开空调", "default"))
            self.assertEqual(sim.snapshot(False)["rooms"]["living"]["target_temperature"], 25)

    def test_real_mcp_transport_rules_feedback_and_offline(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp)
            sim = Simulator(p / "home.sqlite3")
            agent = Agent(sim.path, p)
            profile = {"temperature": 25, "humidity_min": 45, "humidity_max": 55, "quiet": True}
            sim.profile(profile)
            async def run(message, key):
                return await agent.run(message, "living", "rules", lambda trace: None, key)
            hot = asyncio.run(run("我觉得客厅有点闷热", "hot"))
            self.assertIn("回读确认", hot["text"])
            room = sim.snapshot(False)["rooms"]["living"]
            self.assertEqual(room["target_temperature"], 25)
            self.assertTrue(room["ac_on"])
            self.assertTrue(room["dehumidifier_on"])
            self.assertFalse(room["fan_on"])
            self.assertTrue(any(x["tool"] == "search_device_knowledge" for x in hot["results"]))
            asyncio.run(run("现在有点冷", "cold"))
            self.assertEqual(sim.snapshot(False)["rooms"]["living"]["target_temperature"], 25.5)
            self.assertFalse(sim.snapshot(False)["rooms"]["living"]["fan_on"])
            self.assertEqual(sim.snapshot(False)["profile"]["temperature"], 25)
            sim.online("living", False)
            failed = asyncio.run(run("客厅闷热", "offline"))
            self.assertTrue(failed["results"][-1]["is_error"])
            self.assertIn("失败", failed["text"])


if __name__ == "__main__":
    unittest.main()
