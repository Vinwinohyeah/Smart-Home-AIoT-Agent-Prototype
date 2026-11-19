import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from wholehome.readback import build_report
from wholehome.server import App
from wholehome.simulator import Simulator


class ReadbackTests(unittest.TestCase):
    def test_reports_affected_room_and_current_measurement_not_target(self):
        with tempfile.TemporaryDirectory() as temp:
            sim = Simulator(Path(temp) / "home.sqlite3")
            receipt = sim.apply("run-1", [{"room": "study", "settings": {"ac_on": True, "target_temperature": 20,
                                "desk_light_on": True, "desk_brightness": 85, "desk_color_temperature": 2700}}])
            job = {"id": "run", "status": "done", "room": "living", "results": [
                {"tool": "set_climate", "is_error": False, "result": receipt}]}
            report = build_report(job, sim.snapshot(False))
            self.assertEqual(report["rooms"], ["study"])
            self.assertIn("书房当前温度30.6度", report["text"])
            self.assertIn("空调设为20度", report["text"])
            self.assertIn("书桌灯亮度百分之85", report["text"])
            self.assertNotIn("客厅", report["text"])
            self.assertIn("仍在变化", report["text"])

    def test_partial_failure_preserves_receipt_and_does_not_claim_full_success(self):
        with tempfile.TemporaryDirectory() as temp:
            sim = Simulator(Path(temp) / "home.sqlite3")
            receipt = sim.apply("run-1", [{"room": "bedroom", "settings": {"light_on": True}}])
            job = {"id": "run", "status": "error", "trace": [{"result": receipt}]}
            report = build_report(job, sim.snapshot(False))
            self.assertIn("本轮未全部完成", report["text"])
            self.assertEqual(report["rooms"], ["bedroom"])
            job = {"id": "other", "status": "error", "trace": [{"result": receipt}]}
            self.assertIn("未确认成功", build_report(job, sim.snapshot(False))["text"])

    def test_playback_state_and_saved_readback_without_extra_model_call(self):
        with tempfile.TemporaryDirectory() as temp:
            app = App(temp)
            receipt = app.sim.apply("run-1", [{"room": "living", "settings": {"light_on": True}}])
            async def result(*args):
                return {"text": "模型的说明", "results": [{"tool": "set_climate", "result": receipt, "is_error": False}]}
            app.agent.run = result
            app.busy = True
            job = {"id": "run", "status": "running", "message": "小方，客厅开灯", "command": "客厅开灯",
                   "room": "living", "provider": "rules", "trace": []}
            def verify_audio(text):
                self.assertTrue(app.speaking)
                self.assertTrue(app.busy)
                self.assertIn("客厅当前温度", text)
                self.assertNotEqual(text, "模型的说明")
            with patch.object(app.player, "play", side_effect=lambda text, key: (verify_audio(text), True)[1]) as audio:
                app.run(job)
                audio.assert_called_once()
            self.assertEqual(job["readback_status"], "spoken")
            self.assertFalse(app.speaking)
            self.assertFalse(app.busy)
            self.assertEqual(app.speech_epoch, 2)
            self.assertGreater(app.listen_after, time.monotonic())
            self.assertEqual(app.sim.recent()[0]["readback_status"], "spoken")
            app.readback_enabled = False
            with patch.object(app.player, "play") as audio:
                app.run(job)
                audio.assert_not_called()


if __name__ == "__main__":
    unittest.main()
