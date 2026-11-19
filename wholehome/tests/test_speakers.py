"""Control-plane tests use synthetic signals and fake embeddings.

These tests prove validation/isolation, never real-world biometric accuracy.
"""
import array
import io
import math
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import wave

from wholehome.speakers import SpeakerService, validate_audio, DIMENSION


def audio(seed=0, seconds=7, amplitude=.12):
    pcm = array.array("h", (max(-32768, min(32767, int(amplitude * 32767 * math.sin((i + seed) * 2 * math.pi * (170 + seed) / 16000))))
                            for i in range(int(seconds * 16000))))
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(pcm.tobytes())
    return out.getvalue()


def vector(index=0, second=None):
    v = [0.] * DIMENSION
    v[index] = 1.
    if second is not None:
        v[1] = second
    return v


class FakeEngine:
    ready = True

    def __init__(self):
        self.vector = vector()
        self.calls = 0

    def encode(self, raw):
        self.calls += 1
        return self.vector


class SpeakerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "home.db"
        self.engine = FakeEngine()
        self.now = [1000.]
        self.service = SpeakerService(self.path, self.temp.name, engine=self.engine, clock=lambda: self.now[0])

    def tearDown(self):
        self.temp.cleanup()

    def enroll(self, user="a", seed=0):
        for n in range(3):
            capture = self.service.start_capture("enroll", user, consent=True)["capture"]
            self.service.accept_audio(capture["id"], audio(seed + n))

    def test_requires_consent_and_three_distinct_samples_persist_without_audio(self):
        with self.assertRaises(ValueError):
            self.service.start_capture("enroll", "a")
        self.enroll()
        status = self.service.status()
        self.assertEqual(status["profiles"][0]["samples"], 3)
        self.assertTrue(status["profiles"][0]["ready"])
        self.assertFalse(status["profiles"][0]["verified"])
        again = SpeakerService(self.path, self.temp.name, engine=self.engine)
        self.assertEqual(again.status()["profiles"][0]["samples"], 3)
        db = sqlite3.connect(self.path)
        try:
            stored = db.execute("SELECT data FROM speaker_templates").fetchone()[0]
        finally:
            db.close()
        self.assertNotIn("audio_b64", stored)
        self.assertNotIn("RIFF", stored)
        self.assertEqual(list(Path(self.temp.name).glob("*.wav")), [])

    def test_silence_short_malformed_and_clipped_audio_never_add_sample(self):
        samples = [audio(amplitude=0), audio(seconds=1), b"not a wav", audio(amplitude=1.1)]
        for raw in samples:
            capture = self.service.start_capture("enroll", "a", consent=True)["capture"]
            with self.assertRaises((ValueError, OverflowError)):
                self.service.accept_audio(capture["id"], raw)
            self.assertIsNone(self.service.status()["capture"])
            self.assertEqual(self.service.status()["profiles"], [])

    def test_cancel_expiry_and_duplicate_submission_do_not_write(self):
        capture = self.service.start_capture("enroll", "a", consent=True)["capture"]
        self.service.cancel()
        with self.assertRaises(ValueError):
            self.service.accept_audio(capture["id"], audio())
        capture = self.service.start_capture("enroll", "a", consent=True)["capture"]
        self.now[0] += 91
        with self.assertRaises(ValueError):
            self.service.accept_audio(capture["id"], audio())
        capture = self.service.start_capture("enroll", "a", consent=True)["capture"]
        self.service.accept_audio(capture["id"], audio())
        with self.assertRaises(ValueError):
            self.service.accept_audio(capture["id"], audio())
        self.assertEqual(self.service.status()["profiles"][0]["samples"], 1)

    def test_distinct_sample_and_same_speaker_checks(self):
        first = self.service.start_capture("enroll", "a", consent=True)["capture"]
        self.service.accept_audio(first["id"], audio())
        second = self.service.start_capture("enroll", "a", consent=True)["capture"]
        with self.assertRaises(ValueError):
            self.service.accept_audio(second["id"], audio())
        second = self.service.start_capture("enroll", "a", consent=True)["capture"]
        self.engine.vector = vector(1)
        with self.assertRaises(ValueError):
            self.service.accept_audio(second["id"], audio(1))
        self.assertEqual(self.service.status()["profiles"][0]["samples"], 1)

    def test_verification_requires_new_audio_and_expected_person(self):
        self.enroll()
        capture = self.service.start_capture("verify", "a")["capture"]
        with self.assertRaises(ValueError):
            self.service.accept_audio(capture["id"], audio())
        capture = self.service.start_capture("verify", "a")["capture"]
        result = self.service.accept_audio(capture["id"], audio(4))
        self.assertTrue(result["last_result"]["passed"])
        self.assertTrue(result["profiles"][0]["verified"])
        self.assertFalse(result["processing"])

    def test_unknown_and_ambiguous_speakers_are_rejected(self):
        self.enroll("a")
        capture = self.service.start_capture("verify", "a")["capture"]
        self.service.accept_audio(capture["id"], audio(6))
        self.engine.vector = vector(1)
        self.enroll("b", seed=10)
        capture = self.service.start_capture("verify", "b")["capture"]
        self.service.accept_audio(capture["id"], audio(16))
        self.engine.vector = vector(2)
        self.assertEqual(self.service.identify(audio(20))["status"], "unknown")
        self.engine.vector = vector(0, second=1)
        self.assertEqual(self.service.identify(audio(21))["status"], "unknown")
        self.engine.vector = vector(1)
        self.assertEqual(self.service.identify(audio(22))["user_id"], "b")
        self.assertEqual(self.service.identify(audio(seconds=1))["status"], "insufficient_audio")

    def test_unverified_enrollment_is_not_accepted_for_automatic_identity(self):
        self.enroll("a")
        self.assertEqual(self.service.identify(audio(5))["status"], "unknown")
        capture = self.service.start_capture("verify", "a")["capture"]
        self.service.accept_audio(capture["id"], audio(6))
        self.assertEqual(self.service.identify(audio(7))["user_id"], "a")

    def test_duplicate_member_voice_and_deletion(self):
        self.enroll("a")
        capture = self.service.start_capture("enroll", "b", consent=True)["capture"]
        with self.assertRaises(ValueError):
            self.service.accept_audio(capture["id"], audio(10))
        self.service.delete("a")
        self.assertEqual(self.service.status()["profiles"], [])
        self.assertEqual(self.service.identify(audio(12))["status"], "unknown")

    def test_cancel_during_inference_does_not_commit_late_result(self):
        entered, release = threading.Event(), threading.Event()
        def encode(raw):
            entered.set()
            release.wait(3)
            return vector()
        self.engine.encode = encode
        capture = self.service.start_capture("enroll", "a", consent=True)["capture"]
        errors = []
        def upload():
            try:
                self.service.accept_audio(capture["id"], audio())
            except ValueError as exc:
                errors.append(str(exc))
        thread = threading.Thread(target=upload)
        thread.start()
        self.assertTrue(entered.wait(3))
        self.service.cancel()
        release.set()
        thread.join(3)
        self.assertTrue(errors)
        self.assertEqual(self.service.status()["profiles"], [])
        self.assertFalse(self.service.status()["processing"])

    def test_second_capture_ack_starts_countdown_and_accepts_next_sample(self):
        first = self.service.start_capture("enroll", "a", consent=True)["capture"]
        self.service.accept_audio(first["id"], audio())
        second = self.service.start_capture("enroll", "a", consent=True)["capture"]
        self.assertEqual(second["sample_number"], 2)
        self.assertEqual(second["phase"], "waiting")
        self.assertIsNone(second["recording_started_at"])
        self.now[0] += 3
        state = self.service.capture_event(second["id"], "recording")
        started = state["capture"]["recording_started_at"]
        deadline = state["capture"]["expires_at"]
        self.now[0] += 1
        repeated = self.service.capture_event(second["id"], "recording")
        self.assertEqual(repeated["capture"]["recording_started_at"], started)
        self.assertEqual(repeated["capture"]["expires_at"], deadline)
        self.now[0] += 7
        state = self.service.capture_event(second["id"], "processing")
        self.assertFalse(state["processing"], "upload announcement must not take the inference lock")
        self.assertEqual(state["capture"]["phase"], "processing")
        result = self.service.accept_audio(second["id"], audio(1))
        self.assertEqual(result["profiles"][0]["samples"], 2)
        self.assertIsNone(result["capture"])

    def test_missing_microphone_ack_fails_early_without_losing_first_sample(self):
        first = self.service.start_capture("enroll", "a", consent=True)["capture"]
        self.service.accept_audio(first["id"], audio())
        second = self.service.start_capture("enroll", "a", consent=True)["capture"]
        self.now[0] += 16
        state = self.service.status()
        self.assertIsNone(state["capture"])
        self.assertEqual(state["profiles"][0]["samples"], 1)
        self.assertEqual(state["last_result"]["status"], "expired")
        self.assertEqual(state["last_result"]["phase"], "waiting")
        self.assertIn("麦克风", state["last_result"]["reason"])
        self.assertEqual(self.service.start_capture("enroll", "a", consent=True)["capture"]["sample_number"], 2)

    def test_native_capture_failure_releases_session_and_old_events_are_rejected(self):
        first = self.service.start_capture("enroll", "a", consent=True)["capture"]
        self.service.accept_audio(first["id"], audio())
        second = self.service.start_capture("enroll", "a", consent=True)["capture"]
        failed = self.service.capture_event(second["id"], "error", "麦克风输入设备暂不可用")
        self.assertEqual(failed["last_result"]["reason"], "麦克风输入设备暂不可用")
        self.assertIsNone(failed["capture"])
        self.assertEqual(failed["profiles"][0]["samples"], 1)
        retry = self.service.start_capture("enroll", "a", consent=True)["capture"]
        with self.assertRaises(ValueError):
            self.service.capture_event(second["id"], "error", "迟到的旧错误")
        self.assertEqual(self.service.status()["capture"]["id"], retry["id"])
        with self.service._db() as db:
            records = db.execute("SELECT data FROM speaker_capture_events").fetchall()
        self.assertTrue(records)
        self.assertTrue(all("audio_b64" not in record[0] and "embedding" not in record[0] for record in records))

    def test_enrollment_policy_is_fifteen_to_thirty_seconds_and_ack_deadline_covers_max(self):
        capture = self.service.start_capture("enroll", "a", consent=True)["capture"]
        self.assertEqual(capture["duration_seconds"], 15)
        self.assertEqual(capture["min_duration_seconds"], 15)
        self.assertEqual(capture["max_duration_seconds"], 30)
        self.assertEqual(capture["silence_seconds"], 1.6)
        self.assertFalse(capture["finish_requested"])
        self.service.capture_event(capture["id"], "recording")
        self.now[0] += 30
        self.assertEqual(self.service.status()["capture"]["phase"], "recording")
        self.service.capture_event(capture["id"], "processing")
        accepted = self.service.accept_audio(capture["id"], audio(seconds=30))
        self.assertEqual(accepted["profiles"][0]["samples"], 1)
        self.assertEqual(accepted["last_result"]["quality"]["duration_seconds"], 30)

    def test_manual_finish_requires_started_audio_and_does_not_cancel_or_take_processing_lock(self):
        capture = self.service.start_capture("enroll", "a", consent=True)["capture"]
        with self.assertRaises(ValueError):
            self.service.finish_capture(capture["id"])
        self.service.capture_event(capture["id"], "recording")
        self.now[0] += 4.9
        with self.assertRaises(ValueError):
            self.service.finish_capture(capture["id"])
        self.now[0] += .2
        first = self.service.finish_capture(capture["id"])
        self.assertTrue(first["capture"]["finish_requested"])
        self.assertFalse(first["processing"])
        repeated = self.service.finish_capture(capture["id"])
        self.assertEqual(repeated["capture"]["expires_at"], first["capture"]["expires_at"])
        self.service.capture_event(capture["id"], "processing")
        with self.assertRaises(ValueError):
            self.service.finish_capture(capture["id"])
        result = self.service.accept_audio(capture["id"], audio(seconds=5.1))
        self.assertEqual(result["profiles"][0]["samples"], 1)

    def test_long_capture_limits_do_not_expand_ordinary_command_duration(self):
        quality, _ = validate_audio(audio(seconds=30), minimum_seconds=5, maximum_seconds=30)
        self.assertEqual(quality["duration_seconds"], 30)
        with self.assertRaises(ValueError):
            validate_audio(audio(seconds=30.1), minimum_seconds=5, maximum_seconds=30)
        rejected = self.service.identify(audio(seconds=30))
        self.assertEqual(rejected["status"], "insufficient_audio")
        self.assertIn("16秒", rejected["reason"])
        self.assertEqual(self.engine.calls, 0)


if __name__ == "__main__":
    unittest.main()
