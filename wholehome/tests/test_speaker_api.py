"""Local HTTP identity boundaries; fake embeddings never claim microphone accuracy."""
import array
import base64
import io
import json
import math
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from wholehome.server import APP_VERSION, MAX_AUDIO_BYTES, MAX_AUDIO_JSON_BYTES, App, handler
from wholehome.speakers import DIMENSION, SpeakerService


class FakeEngine:
    ready = True

    def encode(self, audio):
        return [1.0] + [0.0] * (DIMENSION - 1)

    def close(self):
        pass


def wav_audio(seconds=7, frequency=.08):
    stream = io.BytesIO()
    samples = array.array("h", (int(5000 * math.sin(i * frequency)) for i in range(int(seconds * 16000))))
    with wave.open(stream, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(samples.tobytes())
    return stream.getvalue()


class SpeakerHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = App(self.temp.name)
        self.app.readback_enabled = False
        self.app.speakers = SpeakerService(self.app.sim.path, Path(self.temp.name), engine=FakeEngine())
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler(self.app))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:" + str(self.server.server_port)

    def tearDown(self):
        self.app.scheduler_stop.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)
        self.app.speakers.engine.close()
        self.temp.cleanup()

    def request(self, path, data=None, headers=None):
        values = {"X-Home-Token": self.app.token, "Content-Type": "application/json"}
        values.update(headers or {})
        request = urllib.request.Request(self.base + path,
            data=json.dumps(data).encode() if data is not None else None, headers=values)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as response:
            return response.code, json.load(response)

    def member(self, name):
        code, result = self.request("/api/members", {"name": name})
        self.assertEqual(code, 200)
        return next(m["id"] for m in result["members"] if m["name"] == name)

    def select(self, uid):
        self.assertEqual(self.request("/api/members/select", {"user_id": uid})[0], 200)

    def test_members_keep_profiles_locations_and_modes_separate(self):
        a, b = self.member("成员甲"), self.member("成员乙")
        self.select(a)
        self.request("/api/profile", {"temperature": 22, "humidity_min": 40, "humidity_max": 50, "quiet": True})
        self.request("/api/location", {"room": "study"})
        self.app.automation_for(a).manage("a-mode", "upsert_mode", name="阅读模式", rooms=["study"], values={"target_temperature": 22})
        self.select(b)
        self.request("/api/profile", {"temperature": 27, "humidity_min": 40, "humidity_max": 50, "quiet": False})
        _, result = self.request("/api/state")
        self.assertEqual(result["state"]["profile"]["temperature"], 27)
        self.assertIsNone(result["state"]["user_room"])
        self.assertEqual(self.request("/api/automations")[1]["modes"], [])
        self.select(a)
        state = self.request("/api/state")[1]["state"]
        self.assertEqual((state["profile"]["temperature"], state["user_room"]), (22, "study"))
        self.assertEqual(self.request("/api/automations")[1]["modes"][0]["name"], "阅读模式")

    def test_unknown_and_short_voice_do_not_call_model_or_write_devices(self):
        self.app.voice_mode = "commands"
        self.app.auto_identify = True
        self.app.voice["enabled"] = True
        original = self.app.sim.snapshot(False)["rooms"]
        with patch.object(self.app.speakers, "identify", return_value={"status": "unknown", "user_id": None, "reason": "未匹配"}), patch.object(self.app, "submit") as submit:
            code, result = self.request("/api/voice/event", {"status": "listening", "final": True,
                "transcript": "小方，把客厅空调调到20度", "audio_b64": base64.b64encode(b"sample").decode()})
            self.assertEqual((code, result["identity_status"]), (200, "unknown"))
            submit.assert_not_called()
        with patch.object(self.app, "submit") as submit:
            code, result = self.request("/api/voice/event", {"status": "listening", "final": True,
                "transcript": "小方，客厅太热", "audio_b64": base64.b64encode(wav_audio(.5)).decode()})
            self.assertEqual((code, result["identity_status"]), (200, "insufficient_audio"))
            submit.assert_not_called()
        current = self.app.sim.snapshot(False)["rooms"]
        for room in original:
            self.assertEqual(current[room]["target_temperature"], original[room]["target_temperature"])
        with self.app.sim.db() as db:
            stored = " ".join(r[0] for r in db.execute("SELECT data FROM voice_events"))
            self.assertNotIn("audio_b64", stored)
            self.assertEqual(stored, "")
        self.assertNotIn("user_id", self.app.voice)
        self.assertNotIn("job_id", self.app.voice)

    def test_job_owner_survives_ui_member_switch(self):
        a, b = self.member("甲"), self.member("乙")
        self.select(a)
        held = []
        with patch.object(self.app, "run", side_effect=lambda job: held.append(job)):
            code, job = self.request("/api/chat", {"message": "小方，客厅有点热", "room": "living", "provider": "rules"})
        self.assertEqual(code, 200)
        self.select(b)
        self.assertEqual(self.request("/api/jobs/" + job["id"])[0], 403)
        with patch.object(self.app.agent, "run", new=AsyncMock(return_value={"status": "done", "text": "完成", "trace": []})) as model:
            App.run(self.app, held[0])
            self.assertEqual(model.await_args.args[-1], a)
        self.assertEqual(self.app.view(a).recent()[0]["user_id"], a)
        self.assertEqual(self.app.view(b).recent(), [])

    def test_matched_native_voice_binds_the_identified_member(self):
        a, b = self.member("甲"), self.member("乙")
        self.select(a)
        self.app.voice_mode = "commands"
        self.app.auto_identify, self.app.voice["enabled"] = True, True
        held = []
        with patch.object(self.app.speakers, "identify", return_value={"status": "matched", "user_id": b, "score": .8, "margin": .2}), patch.object(self.app, "run", side_effect=lambda job: held.append(job)):
            code, result = self.request("/api/voice/event", {"status": "listening", "final": True,
                "transcript": "小方，客厅太热", "audio_b64": base64.b64encode(b"in-memory-only").decode()})
        self.assertEqual((code, result["identity_status"]), (200, "matched"))
        self.assertEqual((held[0]["user_id"], held[0]["identity_source"]), (b, "voiceprint"))
        self.assertEqual(self.app.current_user_id, b)
        self.assertEqual(self.app.view(a).voice_audit()["events"], [])
        self.assertEqual(self.app.view(b).voice_audit()["events"][0]["user_id"], b)
        self.app.busy = False

    def test_scheduler_executes_an_unselected_members_task(self):
        b = self.member("乙")
        store = self.app.automation_for(b)
        self.app.sim.apply("lights", [{"room": "living", "settings": {"light_on": True}}])
        task = store.manage("timer", "create_task", trigger={"kind": "delay", "delay_seconds": 30},
            changes=[{"room": "living", "settings": {"light_on": False}}])["task"]
        store.manage("advance", "run_task_now", task_id=task["id"])
        self.assertEqual(self.app.current_user_id, "default")
        with patch.object(self.app.agent, "run") as model:
            self.app.start_scheduler()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                current = next(t for t in store.overview()["tasks"] if t["id"] == task["id"])
                if current["status"] == "completed" and not self.app.busy:
                    break
                time.sleep(.05)
            self.assertEqual(current["status"], "completed")
            model.assert_not_called()
        self.assertFalse(self.app.sim.snapshot(False)["rooms"]["living"]["light_on"])
        self.assertEqual(self.app.view(b).recent()[0]["user_id"], b)
        self.assertEqual(self.app.view("default").recent(), [])

    def test_capture_gates_control_cancel_rejects_late_audio(self):
        code, result = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        self.assertEqual(code, 200)
        capture = result["capture"]
        config = self.request("/api/voice/config")[1]
        self.assertTrue(config["paused"])
        self.assertEqual(config["speaker_capture"]["id"], capture["id"])
        self.assertEqual(self.request("/api/chat", {"message": "小方，客厅开灯", "room": "living", "provider": "rules"})[0], 400)
        self.assertEqual(self.request("/api/speaker/cancel", {})[0], 200)
        self.assertEqual(self.request("/api/speaker/audio", {"capture_id": capture["id"], "audio_b64": base64.b64encode(wav_audio()).decode()})[0], 400)
        self.assertEqual(self.app.speakers.status()["profiles"], [])

    def test_expired_capture_does_not_accept_audio(self):
        clock = [time.time()]
        self.app.speakers.clock = lambda: clock[0]
        _, result = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        capture_id = result["capture"]["id"]
        clock[0] += 91
        self.assertIsNone(self.request("/api/voice/config")[1]["speaker_capture"])
        self.assertEqual(self.request("/api/speaker/audio", {"capture_id": capture_id, "audio_b64": base64.b64encode(wav_audio()).decode()})[0], 400)

    def test_only_audio_routes_allow_large_requests_and_require_local_token(self):
        self.assertEqual(self.request("/api/members", {"name": "a"}, {"X-Home-Token": "bad"})[0], 403)
        self.assertEqual(self.request("/api/members", headers={"Host": "example.com"})[0], 403)
        self.assertEqual(self.request("/api/chat", {"message": "x" * 17000})[0], 400)
        self.assertEqual(self.request("/api/voice/event", {"status": "listening", "detail": "x" * 17000})[0], 400)
        _, result = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        code, accepted = self.request("/api/speaker/audio", {"capture_id": result["capture"]["id"], "audio_b64": base64.b64encode(wav_audio()).decode()})
        self.assertEqual(code, 200)
        self.assertEqual(accepted["profiles"][0]["samples"], 1)
        with self.app.sim.db() as db:
            row = db.execute("SELECT data FROM speaker_templates").fetchone()[0]
            self.assertNotIn("audio_b64", row)
            self.assertNotIn("RIFF", row)

    def test_unknown_barge_in_only_stops_audio_not_another_members_draft(self):
        a, b = self.member("甲"), self.member("乙")
        self.app.automation_for(a).manage("draft", "upsert_mode", name="工作模式", rooms=["study"], values={"target_temperature": 24})
        self.select(b)
        self.app.jobs["speaking-a"] = {"user_id": a}
        self.app.voice_mode = "commands"
        self.app.current_speech, self.app.speaking = "speaking-a", True
        with patch.object(self.app.player, "stop") as stop:
            code, result = self.request("/api/voice/event", {"status": "listening", "transcript": "不用说了", "final": False})
            self.assertEqual((code, result["interrupted"]), (200, True))
            stop.assert_called_once_with("speaking-a")
        self.assertIsNotNone(self.app.automation_for(a).overview()["active_wizard"])

    def test_delete_and_auto_identify_require_explicit_valid_state(self):
        uid = self.member("测试成员")
        self.assertEqual(self.request("/api/members/delete", {"user_id": uid})[0], 400)
        self.assertEqual(self.request("/api/speaker/settings", {"auto_identify": True})[0], 400)
        self.assertEqual(self.request("/api/members/delete", {"user_id": uid, "confirm": True})[0], 200)
        self.assertEqual(self.request("/api/members/delete", {"user_id": "default", "confirm": True})[0], 400)

    def test_old_helper_cannot_close_new_helper_or_refresh_heartbeat(self):
        self.app.voice_session = "new-session"
        self.app.voice.update(enabled=True, status="listening", detail="new helper", helper_version=APP_VERSION)
        self.app.helper_last_seen_at = time.monotonic()
        previous = dict(self.app.voice)
        seen = self.app.helper_last_seen_at
        code, result = self.request("/api/voice/config", headers={"X-Voice-Session": "old-session", "X-Voice-Client": "1.2.0"})
        self.assertEqual(code, 200)
        self.assertFalse(result["enabled"])
        self.assertEqual(self.app.helper_last_seen_at, seen)
        self.assertEqual(self.app.voice, previous)
        code, result = self.request("/api/voice/event", {"status": "stopped", "detail": "old helper exiting"}, {"X-Voice-Session": "old-session"})
        self.assertEqual((code, result["ignored"]), (200, True))
        self.assertEqual(self.app.voice, previous)
        _, capture = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        capture_id = capture["capture"]["id"]
        for path, data in (("/api/speaker/event", {"capture_id": capture_id, "status": "error", "detail": "old failure"}),
                           ("/api/speaker/audio", {"capture_id": capture_id, "audio_b64": "invalid"})):
            self.assertEqual(self.request(path, data, {"X-Voice-Session": "old-session"})[0], 403)
        self.assertEqual(self.app.speakers.status()["capture"]["id"], capture_id)

    def test_stale_heartbeat_restarts_helper_and_grace_avoids_double_launch(self):
        self.app.voice_session = "old-session"
        self.app.voice.update(enabled=True, status="listening", helper_version=APP_VERSION)
        self.app.helper_last_seen_at = time.monotonic() - 10
        body = {"room": "living", "provider": "rules"}
        with patch("wholehome.server.subprocess.run", return_value=Mock(returncode=0)) as launch, patch("wholehome.server.Path.is_dir", return_value=True):
            code, result = self.request("/api/voice/start", body)
            self.assertEqual(code, 200)
            self.assertTrue(result["voice"]["helper_restarting"])
            session = self.app.voice_session
            self.assertNotEqual(session, "old-session")
            self.assertIn("--session", launch.call_args.args[0])
            self.assertEqual(launch.call_args.args[0][-1], session)
            self.assertEqual(self.request("/api/voice/start", body)[0], 200)
            self.assertEqual(launch.call_count, 1)
            code, config = self.request("/api/voice/config", headers={"X-Voice-Session": session, "X-Voice-Client": APP_VERSION})
            self.assertEqual(code, 200)
            self.assertTrue(config["enabled"])
            self.assertEqual(self.app.voice["helper_version"], APP_VERSION)
            self.request("/api/voice/start", body)
            self.assertEqual(launch.call_count, 1)
            self.request("/api/voice/stop", {})
            self.assertFalse(self.request("/api/voice/config", headers={"X-Voice-Session": session})[1]["enabled"])
            self.request("/api/voice/start", body)
            self.assertEqual(launch.call_count, 2)
            self.assertNotEqual(self.app.voice_session, session)

    def test_fresh_but_old_version_and_unacknowledged_start_are_restarted(self):
        body = {"room": "living", "provider": "rules"}
        self.app.voice_session = "old-version"
        self.app.voice.update(enabled=True, status="listening", helper_version="1.2.0")
        self.app.helper_last_seen_at = time.monotonic()
        with patch("wholehome.server.subprocess.run", return_value=Mock(returncode=0)) as launch, patch("wholehome.server.Path.is_dir", return_value=True):
            self.assertEqual(self.request("/api/voice/start", body)[0], 200)
            self.assertEqual(launch.call_count, 1)
            first = self.app.voice_session
            self.app.helper_started_at = time.monotonic() - 9
            self.assertEqual(self.request("/api/voice/start", body)[0], 200)
            self.assertEqual(launch.call_count, 2)
            self.assertNotEqual(self.app.voice_session, first)

    def test_capture_error_is_immediate_and_preserves_first_sample(self):
        _, first = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        self.request("/api/speaker/audio", {"capture_id": first["capture"]["id"], "audio_b64": base64.b64encode(wav_audio()).decode()})
        _, second = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        capture_id = second["capture"]["id"]
        code, recording = self.request("/api/speaker/event", {"capture_id": capture_id, "status": "recording"})
        self.assertEqual((code, recording["capture"]["phase"]), (200, "recording"))
        code, uploading = self.request("/api/speaker/event", {"capture_id": capture_id, "status": "processing"})
        self.assertEqual((code, uploading["capture"]["phase"], uploading["processing"]), (200, "processing", False))
        code, failed = self.request("/api/speaker/event", {"capture_id": capture_id, "status": "error", "detail": "麦克风没有输入，请重试"})
        self.assertEqual(code, 200)
        self.assertIsNone(failed["capture"])
        self.assertEqual(failed["profiles"][0]["samples"], 1)
        self.assertEqual(failed["last_result"]["status"], "error")
        self.assertIn("麦克风", self.request("/api/members")[1]["speaker"]["last_result"]["reason"])
        _, retry = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        self.assertEqual(retry["capture"]["sample_number"], 2)

    def test_no_native_ready_ack_times_out_in_fifteen_seconds(self):
        clock = [time.time()]
        self.app.speakers.clock = lambda: clock[0]
        _, result = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        self.assertEqual(result["capture"]["phase"], "waiting")
        clock[0] += 16
        speaker = self.request("/api/members")[1]["speaker"]
        self.assertIsNone(speaker["capture"])
        self.assertEqual(speaker["last_result"]["phase"], "waiting")
        self.assertIn("就绪确认", speaker["last_result"]["reason"])

    def test_malformed_audio_is_released_only_for_exact_capture_and_session(self):
        self.app.voice_session = "current-session"
        _, result = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        capture_id = result["capture"]["id"]
        headers = {"X-Home-Token": self.app.token, "Content-Type": "application/json", "X-Voice-Session": "current-session", "X-Speaker-Capture": "old-capture"}
        request = urllib.request.Request(self.base + "/api/speaker/audio", data=b"{", headers=headers)
        with self.assertRaises(urllib.error.HTTPError) as failed:
            urllib.request.urlopen(request, timeout=5)
        failed.exception.close()
        self.assertEqual(self.app.speakers.status()["capture"]["id"], capture_id)
        headers["X-Speaker-Capture"] = capture_id
        request = urllib.request.Request(self.base + "/api/speaker/audio", data=b"{", headers=headers)
        with self.assertRaises(urllib.error.HTTPError) as failed:
            urllib.request.urlopen(request, timeout=5)
        failed.exception.close()
        self.assertIsNone(self.app.speakers.status()["capture"])
        self.assertEqual(self.app.speakers.status()["last_result"]["status"], "error")

    def test_idle_and_enrollment_never_process_partial_or_final_asr(self):
        self.assertEqual(self.app.voice_mode, "idle")
        self.assertEqual(self.request("/api/state")[1]["voice"]["mode"], "idle")
        self.assertEqual(self.request("/api/voice/config")[1]["mode"], "idle")
        with patch.object(self.app, "submit") as submit, patch.object(self.app.speakers, "identify") as identify:
            for mode in ("idle", "enrollment"):
                self.app.voice_mode = mode
                self.app.voice["enabled"] = True
                for final in (False, True):
                    code, result = self.request("/api/voice/event", {"status": "listening", "transcript": "小方，客厅空调调到20度", "final": final, "detail": "不能显示注册句"})
                    self.assertEqual((code, result["ignored"], result["mode"]), (200, True, mode))
                config = self.request("/api/voice/config")[1]
                self.assertTrue(config["paused"])
                self.assertEqual(config["mode"], mode)
                self.assertEqual(self.app.voice["transcript"], "")
            submit.assert_not_called()
            identify.assert_not_called()
        self.assertEqual(self.app.sim.voice_audit()["events"], [])

    def test_successful_enrollment_and_verification_stay_out_of_commands(self):
        for index, frequency in enumerate((.08, .09, .10), 1):
            _, result = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
            self.assertEqual(self.app.voice_mode, "enrollment")
            self.assertEqual((result["capture"]["duration_seconds"], result["capture"]["max_duration_seconds"]), (15, 30))
            code, accepted = self.request("/api/speaker/audio", {"capture_id": result["capture"]["id"], "audio_b64": base64.b64encode(wav_audio(7, frequency)).decode()})
            self.assertEqual((code, accepted["profiles"][0]["samples"]), (200, index))
            self.assertEqual(self.app.voice_mode, "enrollment")
            config = self.request("/api/voice/config")[1]
            self.assertTrue(config["paused"])
            self.assertIsNone(config["speaker_capture"])
        _, result = self.request("/api/speaker/capture", {"kind": "verify", "user_id": "default"})
        with patch("wholehome.server.subprocess.run") as launch:
            self.assertEqual(self.request("/api/voice/start", {"room": "living", "provider": "rules", "mode": "commands"})[0], 400)
            launch.assert_not_called()
        code, verified = self.request("/api/speaker/audio", {"capture_id": result["capture"]["id"], "audio_b64": base64.b64encode(wav_audio(7, .11)).decode()})
        self.assertEqual(code, 200)
        self.assertTrue(verified["last_result"]["passed"])
        self.assertEqual(self.app.voice_mode, "enrollment")
        with patch.object(self.app, "submit") as submit:
            self.request("/api/voice/event", {"status": "listening", "transcript": "小方，客厅开灯", "final": True})
            submit.assert_not_called()

    def test_cancel_failure_and_exit_require_an_explicit_commands_start(self):
        self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        self.request("/api/speaker/cancel", {})
        self.assertEqual(self.app.voice_mode, "enrollment")
        self.assertEqual(self.request("/api/chat", {"message": "小方，客厅开灯", "room": "living", "provider": "rules"})[0], 400)
        self.assertEqual(self.request("/api/automation/action", {"operation": "list_modes"})[0], 400)
        self.assertEqual(self.request("/api/profile", {"temperature": 24, "humidity_min": 40, "humidity_max": 50, "quiet": False})[0], 200)
        self.assertEqual(self.request("/api/advance", {"minutes": 5})[0], 400)
        _, result = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        self.request("/api/speaker/event", {"capture_id": result["capture"]["id"], "status": "error", "detail": "录音中断"})
        self.assertEqual(self.app.voice_mode, "enrollment")
        code, result = self.request("/api/speaker/exit", {})
        self.assertEqual((code, result["voice"]["mode"], result["voice"]["enabled"]), (200, "idle", False))
        held = []
        with patch("wholehome.server.subprocess.run", return_value=Mock(returncode=0)), patch("wholehome.server.Path.is_dir", return_value=True), patch.object(self.app, "run", side_effect=lambda job: held.append(job)):
            code, started = self.request("/api/voice/start", {"room": "living", "provider": "rules", "mode": "commands"})
            self.assertEqual((code, started["voice"]["mode"]), (200, "commands"))
            self.app.listen_after = 0
            self.request("/api/voice/event", {"status": "listening", "transcript": "小方，客厅开灯", "final": True}, {"X-Voice-Session": self.app.voice_session})
        self.assertEqual(len(held), 1)
        self.app.busy = False

    def test_enrollment_mode_is_set_before_starting_native_helper(self):
        def launch(*args, **kwargs):
            self.assertEqual(self.app.voice_mode, "enrollment")
            return Mock(returncode=0)
        with patch("wholehome.server.subprocess.run", side_effect=launch), patch("wholehome.server.Path.is_dir", return_value=True):
            code, result = self.request("/api/voice/start", {"room": "living", "provider": "rules", "mode": "enrollment"})
        self.assertEqual((code, result["voice"]["mode"]), (200, "enrollment"))
        config = self.request("/api/voice/config", headers={"X-Voice-Session": self.app.voice_session, "X-Voice-Client": APP_VERSION})[1]
        self.assertTrue(config["paused"])
        self.assertEqual(config["mode"], "enrollment")
        self.assertIsNone(config["speaker_capture"])

    def test_finish_button_requires_recording_and_five_seconds(self):
        clock = [time.time()]
        self.app.speakers.clock = lambda: clock[0]
        _, result = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        capture_id = result["capture"]["id"]
        self.assertEqual(self.request("/api/speaker/finish", {"capture_id": capture_id})[0], 400)
        self.request("/api/speaker/event", {"capture_id": capture_id, "status": "recording"})
        clock[0] += 4.9
        self.assertEqual(self.request("/api/speaker/finish", {"capture_id": capture_id})[0], 400)
        clock[0] += .1
        code, result = self.request("/api/speaker/finish", {"capture_id": capture_id})
        self.assertEqual(code, 200)
        self.assertTrue(result["capture"]["finish_requested"])
        self.assertFalse(result["processing"])
        self.assertEqual(self.app.voice_mode, "enrollment")

    def test_thirty_second_enrollment_audio_fits_but_command_audio_stays_bounded(self):
        audio = wav_audio(30)
        self.assertLess(len(audio), MAX_AUDIO_BYTES)
        _, capture = self.request("/api/speaker/capture", {"kind": "enroll", "user_id": "default", "consent": True})
        body = {"capture_id": capture["capture"]["id"], "audio_b64": base64.b64encode(audio).decode()}
        self.assertGreater(len(json.dumps(body)), 1000000)
        self.assertLess(len(json.dumps(body)), MAX_AUDIO_JSON_BYTES)
        code, accepted = self.request("/api/speaker/audio", body)
        self.assertEqual((code, accepted["profiles"][0]["samples"]), (200, 1))
        self.assertEqual(self.app.voice_mode, "enrollment")
        self.app.voice_mode = "commands"
        self.app.auto_identify, self.app.voice["enabled"] = True, True
        self.app.listen_after = 0
        with patch.object(self.app, "submit") as submit:
            code, result = self.request("/api/voice/event", {"status": "listening", "transcript": "小方，客厅开灯", "final": True, "audio_b64": base64.b64encode(audio).decode()})
            self.assertEqual((code, result["identity_status"]), (200, "insufficient_audio"))
            submit.assert_not_called()
        self.assertEqual(self.request("/api/chat", {"message": "x" * 17000})[0], 400)
        with self.assertRaises(ValueError):
            self.app.audio_bytes({"audio_b64": base64.b64encode(b"x" * (MAX_AUDIO_BYTES + 1)).decode()})


if __name__ == "__main__":
    unittest.main()
