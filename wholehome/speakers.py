"""Speaker enrollment and open-set matching; no raw recording persistence.

Embeddings are biometric data: kept in the local SQLite database, never sent
to the LLM. Matching scores are similarities, not calibrated probabilities.
"""
import atexit
import array
import base64
from contextlib import contextmanager
import hashlib
import io
import json
import math
from pathlib import Path
import selectors
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import wave

from .voice_policy import (CAPTURE_DURATION_SECONDS, CAPTURE_MAX_SECONDS,
    CAPTURE_SILENCE_SECONDS, CAPTURE_MANUAL_MIN_SECONDS, COMMAND_MAX_SECONDS,
    MAX_AUDIO_BYTES, MAX_AUDIO_JSON_BYTES)

MODEL_ID = "speechbrain/spkrec-ecapa-voxceleb"
REVISION = "0f99f2d0ebe89ac095bcc5903c4dd8f72b367286"
MODEL_VERSION = MODEL_ID + "@" + REVISION
DIMENSION = 192
REQUIRED_SAMPLES = 3
MATCH_THRESHOLD = .60
MATCH_MARGIN = .10
CAPTURE_READY_TIMEOUT = 15
CAPTURE_PROCESS_TIMEOUT = 45
PROMPTS = [
    "小方，我在客厅。今天我想把房间调整得舒适一些，请按照我的个人偏好来设置。",
    "小方，我在书房准备阅读。请把这里的灯光调亮一点，并保持安静和适当通风。",
    "小方，这是我的声音样本。以后我说房间有些闷热时，请先读取我的舒适偏好。",
]
VERIFY_PROMPT = "小方，请识别我是谁。我正在测试新的语音，请按照我的个人偏好调整房间。"


def normalise(vector):
    if not isinstance(vector, list) or len(vector) != DIMENSION:
        raise ValueError("声纹特征维度无效")
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in vector):
        raise ValueError("声纹特征数值无效")
    norm = math.sqrt(sum(x * x for x in vector))
    if norm < 1e-9:
        raise ValueError("未能提取有效声纹")
    return [x / norm for x in vector]


def cosine(a, b):
    return sum(x * y for x, y in zip(a, b))


def centroid(vectors):
    return normalise([sum(v[i] for v in vectors) / len(vectors) for i in range(DIMENSION)])


def validate_audio(raw, minimum_seconds=3, maximum_seconds=COMMAND_MAX_SECONDS):
    if not isinstance(raw, bytes) or not 44 <= len(raw) <= MAX_AUDIO_BYTES:
        raise ValueError("录音大小无效，请重新录制")
    try:
        with wave.open(io.BytesIO(raw), "rb") as audio:
            if audio.getnchannels() != 1 or audio.getframerate() != 16000 or audio.getsampwidth() != 2 or audio.getcomptype() != "NONE":
                raise ValueError("录音须为单声道16kHz PCM16 WAV")
            count = audio.getnframes()
            if not minimum_seconds * 16000 <= count <= maximum_seconds * 16000:
                raise ValueError(f"请连续说完整句子，录音至少{minimum_seconds}秒、最多{maximum_seconds}秒")
            pcm = audio.readframes(count)
            if len(pcm) != count * 2:
                raise ValueError("录音不完整，请重新录制")
    except (wave.Error, EOFError) as exc:
        raise ValueError("无法读取录音，请使用Mac声纹录入按钮") from exc
    values = array.array("h")
    values.frombytes(pcm)
    if sys.byteorder != "little":
        values.byteswap()
    rms = math.sqrt(sum(x * x for x in values) / len(values)) / 32768
    if rms < .004:
        raise ValueError("声音太轻或录到静音，请靠近麦克风并正常说话")
    clipped = sum(abs(x) >= 32700 for x in values) / len(values)
    if clipped > .04:
        raise ValueError("录音过载，请稍微远离麦克风后重录")
    active = 0
    for start in range(0, len(values), 320):
        frame = values[start:start + 320]
        if frame and math.sqrt(sum(x * x for x in frame) / len(frame)) / 32768 >= max(.006, rms * .2):
            active += len(frame)
    # This is an amplitude/duration quality gate, not a liveness detector.
    if active / 16000 < 2.2:
        raise ValueError("有效声音过短，请持续朗读提示句，不要只说“小方”")
    return {"duration_seconds": round(count / 16000, 2), "active_seconds": round(active / 16000, 2),
            "rms": round(rms, 5), "clipping_ratio": round(clipped, 5)}, hashlib.sha256(pcm).hexdigest()


class LocalSpeakerModel:
    def __init__(self, runtime):
        self.runtime = Path(runtime).resolve()
        self.python = Path(__file__).resolve().parent.parent / ".venv-speaker/bin/python"
        self.process = None
        self.ready = False
        self.lock = threading.RLock()
        self.log = None
        atexit.register(self.close)

    def _read(self, timeout):
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            if not selector.select(timeout):
                raise TimeoutError("本机声纹模型响应超时")
            line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("本机声纹模型进程已退出，请重新准备模型")
        result = json.loads(line)
        if result.get("error"):
            raise RuntimeError(result["error"])
        return result

    def prepare(self):
        with self.lock:
            if self.ready and self.process and self.process.poll() is None:
                return
            if not self.python.exists():
                raise RuntimeError("缺少独立声纹环境，请先运行 wholehome/setup_speaker.py")
            self.close()
            self.runtime.mkdir(parents=True, exist_ok=True)
            self.log = (self.runtime / "speaker-model.log").open("a", encoding="utf-8")
            self.process = subprocess.Popen(
                [str(self.python), "-u", "-m", "wholehome.speaker_worker", "--runtime", str(self.runtime)],
                cwd=Path(__file__).resolve().parent.parent,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
                text=True, bufsize=1)
            try:
                response = self._read(240)
                self.ready = response.get("ready") is True
                if not self.ready:
                    raise RuntimeError("声纹模型未就绪")
            except Exception:
                self.close()
                raise

    def encode(self, audio):
        with self.lock:
            if not self.ready or not self.process or self.process.poll() is not None:
                self.ready = False
                raise ValueError("声纹模型尚未就绪，请先点击准备模型")
            try:
                self.process.stdin.write(json.dumps({"audio_b64": base64.b64encode(audio).decode("ascii")}) + "\n")
                self.process.stdin.flush()
                return normalise(self._read(30)["embedding"])
            except Exception:
                self.close()
                raise

    def close(self):
        with self.lock:
            if self.process:
                if self.process.poll() is None:
                    if self.process.stdin and not self.process.stdin.closed:
                        self.process.stdin.close()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=2)
                for pipe in (self.process.stdin, self.process.stdout):
                    if pipe and not pipe.closed:
                        pipe.close()
                self.process = None
            if self.log:
                self.log.close()
                self.log = None
            self.ready = False


class SpeakerService:
    def __init__(self, db_path, runtime, engine=None, clock=time.time):
        self.path, self.runtime = str(db_path), Path(runtime)
        self.engine = engine or LocalSpeakerModel(runtime)
        self.clock = clock
        self.lock = threading.RLock()
        self.model_state = "ready" if self.engine.ready else "missing"
        self.detail = "本机声纹模型已就绪" if self.engine.ready else "首次需要准备本地声纹模型"
        self.capture = None
        self.processing = False
        self.last_result = None
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS speaker_templates (user_id TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS speaker_capture_events (id TEXT PRIMARY KEY, at REAL NOT NULL, data TEXT NOT NULL)")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=15)
        try:
            with db:
                yield db
        finally:
            db.close()

    def _rows(self):
        with self._db() as db:
            rows = [json.loads(row[0]) for row in db.execute("SELECT data FROM speaker_templates")]
        return [row for row in rows if row.get("model") == MODEL_VERSION]

    def _save(self, row):
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO speaker_templates VALUES (?,?)",
                       (row["user_id"], json.dumps(row, allow_nan=False)))

    def _capture_log(self, capture, event, detail=""):
        """Persist stages/errors only, never sound, embeddings or transcripts."""
        record = {"capture_id": capture["id"], "user_id": capture["user_id"],
                  "kind": capture["kind"], "sample_number": capture.get("sample_number"),
                  "phase": capture.get("phase", "waiting"), "event": event,
                  "at": self.clock(), "detail": str(detail)[:350]}
        with self._db() as db:
            db.execute("INSERT INTO speaker_capture_events VALUES (?,?,?)",
                       (uuid.uuid4().hex, record["at"], json.dumps(record, ensure_ascii=False)))
            db.execute("DELETE FROM speaker_capture_events WHERE rowid NOT IN (SELECT rowid FROM speaker_capture_events ORDER BY rowid DESC LIMIT 100)")

    def capture_event(self, capture_id, status, detail=""):
        if status not in {"recording", "processing", "error"} or not isinstance(detail, str) or len(detail) > 500:
            raise ValueError("录音阶段事件无效")
        with self.lock:
            self.status()
            if not self.capture or self.capture["id"] != capture_id:
                raise ValueError("本段录音已取消或过期，已忽略旧客户端事件")
            capture = self.capture
            if status == "recording":
                # Retried ACKs must not restart the recording deadline.
                if capture.get("phase") == "waiting":
                    capture.update(phase="recording", recording_started_at=self.clock(),
                                   expires_at=self.clock() + capture.get("max_duration_seconds", CAPTURE_MAX_SECONDS) + 12)
                    self._capture_log(capture, "recording", "Mac麦克风已开始采集")
            elif status == "processing":
                if capture.get("phase") != "processing":
                    capture.update(phase="processing", processing_started_at=self.clock(),
                                   expires_at=self.clock() + CAPTURE_PROCESS_TIMEOUT)
                    self._capture_log(capture, "uploading", "本段采集已结束，等待本机音频上传")
                # Not the inference lock: accept_audio still needs to accept the upload.
            else:
                reason = detail or "Mac录音组件未完成本段录音，请重新录制"
                self._capture_log(capture, "error", reason)
                self.last_result = {"kind": capture["kind"], "status": "error", "user_id": capture["user_id"],
                                    "capture_id": capture_id, "at": self.clock(), "reason": reason,
                                    "samples_preserved": True}
                self.capture = None
            return self.status()

    def finish_capture(self, capture_id):
        """Explicit user finish request; the microphone still sends its own PCM."""
        with self.lock:
            self.status()
            if not self.capture or self.capture["id"] != capture_id:
                raise ValueError("本段录音已结束或取消")
            capture = self.capture
            if capture.get("phase") != "recording" or self.processing:
                raise ValueError("麦克风尚未开始录音，或正在处理音频")
            started = capture.get("recording_started_at")
            if not isinstance(started, (int, float)) or self.clock() - started < CAPTURE_MANUAL_MIN_SECONDS:
                raise ValueError("请至少朗读5秒后再结束本段")
            if not capture.get("finish_requested"):
                capture["finish_requested"] = True
                self._capture_log(capture, "finish_requested", "用户明确要求结束本段录音")
            return self.status()

    def status(self):
        with self.lock:
            if self.capture and self.clock() > self.capture["expires_at"]:
                capture = self.capture
                phase = capture.get("phase", "waiting")
                reason = {"waiting": "未收到Mac麦克风就绪确认。请检查小方语音窗口和麦克风权限，再重新录制本段。",
                          "recording": "Mac录音未能按时完成，请检查输入设备后重新录制本段。",
                          "processing": "本段音频上传或本机处理超时，请重新录制本段。"}[phase]
                self._capture_log(capture, "expired", reason)
                self.capture = None
                self.last_result = {"status": "expired", "kind": capture["kind"], "user_id": capture["user_id"],
                                    "capture_id": capture["id"], "at": self.clock(), "phase": phase,
                                    "reason": reason, "samples_preserved": True}
            if self.model_state == "ready" and not self.engine.ready:
                self.model_state, self.detail = "error", "声纹进程已停止，请重新准备模型"
            profiles = [{"user_id": row["user_id"], "samples": len(row["vectors"]),
                         "required_samples": REQUIRED_SAMPLES, "ready": len(row["vectors"]) >= REQUIRED_SAMPLES,
                         "verified": bool(row.get("verified_at")), "updated_at": row["updated_at"]} for row in self._rows()]
            return {"model": {"state": self.model_state, "detail": self.detail, "name": MODEL_ID,
                              "revision": REVISION, "match_threshold": MATCH_THRESHOLD, "margin_threshold": MATCH_MARGIN},
                    "capture": dict(self.capture) if self.capture else None, "processing": self.processing,
                    "profiles": profiles, "last_result": dict(self.last_result) if self.last_result else None}

    def prepare_async(self):
        with self.lock:
            if self.model_state in ("ready", "preparing"):
                return self.status()
            self.model_state, self.detail = "preparing", "正在加载本机模型；首次准备需要下载公开模型权重，不上传录音"
        def load():
            try:
                self.engine.prepare()
                with self.lock:
                    self.model_state, self.detail = "ready", "本机声纹模型已就绪，可开始录入"
            except Exception as exc:
                with self.lock:
                    self.model_state, self.detail = "error", "声纹模型准备失败：" + str(exc)[:350]
        threading.Thread(target=load, daemon=True).start()
        return self.status()

    def start_capture(self, kind, user_id, consent=False):
        with self.lock:
            state = self.status()
            if kind not in ("enroll", "verify") or not isinstance(user_id, str) or not 1 <= len(user_id) <= 80:
                raise ValueError("声纹录制参数无效")
            if self.model_state != "ready":
                raise ValueError("请先准备本地声纹模型，等待就绪后再录制")
            if self.capture or self.processing:
                raise ValueError("上一段录音尚未结束，请等待或取消")
            row = next((row for row in self._rows() if row["user_id"] == user_id), None)
            count = len(row["vectors"]) if row else 0
            if kind == "enroll":
                if consent is not True:
                    raise ValueError("请先确认本人同意在本机录入并保存声纹特征")
                if count >= REQUIRED_SAMPLES:
                    raise ValueError("该成员已录入三段，请验证声音；重新录入前请明确删除旧声纹")
                prompt = PROMPTS[count]
            else:
                if count < REQUIRED_SAMPLES:
                    raise ValueError("请先完成三段声纹录入")
                prompt = VERIFY_PROMPT
            self.capture = {"id": str(uuid.uuid4()), "kind": kind, "user_id": user_id,
                            "prompt": prompt, "duration_seconds": CAPTURE_DURATION_SECONDS,
                            "min_duration_seconds": CAPTURE_DURATION_SECONDS,
                            "max_duration_seconds": CAPTURE_MAX_SECONDS,
                            "silence_seconds": CAPTURE_SILENCE_SECONDS, "finish_requested": False,
                            "sample_number": count + 1 if kind == "enroll" else None,
                            "started_at": self.clock(), "requested_at": self.clock(),
                            "phase": "waiting", "recording_started_at": None,
                            "expires_at": self.clock() + CAPTURE_READY_TIMEOUT}
            self.last_result = None
            self._capture_log(self.capture, "requested", "等待Mac麦克风就绪确认")
            return self.status()

    def cancel(self):
        with self.lock:
            if self.capture:
                self._capture_log(self.capture, "cancelled", "用户取消本段录音")
            self.capture = None
            self.last_result = {"status": "cancelled", "at": self.clock(), "reason": "已取消本段录音，已录入的声纹样本保留"}
            return self.status()

    def delete(self, user_id):
        with self.lock:
            if self.processing:
                raise ValueError("声纹处理尚未结束，请稍后删除")
            if self.capture and self.capture["user_id"] == user_id:
                self.capture = None
            with self._db() as db:
                db.execute("DELETE FROM speaker_templates WHERE user_id=?", (user_id,))
            self.last_result = {"status": "deleted", "user_id": user_id, "reason": "该成员声纹已删除，可重新录入"}
            return self.status()

    def _match(self, vector, require_verified=False):
        rows = [row for row in self._rows() if len(row["vectors"]) >= REQUIRED_SAMPLES]
        scores = sorted([(cosine(vector, centroid(row["vectors"])), row["user_id"]) for row in rows], reverse=True)
        if not scores:
            return {"status": "unknown", "user_id": None, "score": None, "margin": None, "reason": "尚无完成录入的成员，请先注册声纹"}
        score, user_id = scores[0]
        margin = score - scores[1][0] if len(scores) > 1 else None
        matched = score >= MATCH_THRESHOLD and (margin is None or margin >= MATCH_MARGIN)
        awaiting_verification = require_verified and not next(row for row in rows if row["user_id"] == user_id).get("verified_at")
        if awaiting_verification:
            matched = False
        return {"status": "matched" if matched else "unknown", "user_id": user_id if matched else None,
                "score": round(score, 4), "margin": round(margin, 4) if margin is not None else None,
                "reason": "已匹配本机成员声纹" if matched else "该成员声纹尚未通过独立验证，请先验证声音" if awaiting_verification else "声音匹配不够明确，请重说完整句或手动确认身份"}

    def identify(self, audio):
        try:
            quality, _ = validate_audio(audio)
        except ValueError as exc:
            return {"status": "insufficient_audio", "user_id": None, "score": None, "margin": None, "reason": str(exc)}
        with self.lock:
            if self.capture or self.processing:
                raise ValueError("声纹录入或验证正在进行，请稍后下达指令")
            if self.model_state != "ready":
                raise ValueError("本机声纹模型未就绪，未执行设备控制")
            self.processing = True
        try:
            vector = normalise(self.engine.encode(audio))
            with self.lock:
                result = self._match(vector, require_verified=True)
                result["quality"] = quality
                self.last_result = result
                return result
        finally:
            with self.lock:
                self.processing = False

    def accept_audio(self, capture_id, audio):
        with self.lock:
            self.status()
            if not self.capture or self.capture["id"] != capture_id:
                raise ValueError("本段录音已取消或过期，未保存声纹")
            if self.processing:
                raise ValueError("正在处理本段录音，请勿重复提交")
            capture = dict(self.capture)
            self.capture.update(phase="processing", processing_started_at=self.clock(),
                                expires_at=self.clock() + CAPTURE_PROCESS_TIMEOUT)
            self._capture_log(self.capture, "audio_received", "本机已收到音频，正在检查并提取特征")
            self.processing = True
        try:
            quality, digest = validate_audio(audio, minimum_seconds=CAPTURE_MANUAL_MIN_SECONDS,
                                             maximum_seconds=CAPTURE_MAX_SECONDS)
            vector = normalise(self.engine.encode(audio))
            with self.lock:
                self.status()
                if not self.capture or self.capture["id"] != capture_id:
                    raise ValueError("录音已取消，未保存本段结果")
                rows = self._rows()
                row = next((row for row in rows if row["user_id"] == capture["user_id"]), None)
                if capture["kind"] == "enroll":
                    if row is None:
                        row = {"user_id": capture["user_id"], "model": MODEL_VERSION, "vectors": [], "hashes": [],
                               "qualities": [], "consent_at": self.clock(), "verified_at": None}
                    if digest in row["hashes"]:
                        raise ValueError("请录制新的语音样本，不能重复提交同一段录音")
                    if row["vectors"] and cosine(vector, centroid(row["vectors"])) < .35:
                        raise ValueError("本段与前面的声音差异较大，请确认由同一位成员重新录制")
                    for other in rows:
                        if other["user_id"] != row["user_id"] and len(other["vectors"]) >= REQUIRED_SAMPLES and cosine(vector, centroid(other["vectors"])) >= .72:
                            raise ValueError("声音与另一位已注册成员过于相似，请确认成员选择，避免重复注册同一人")
                    row["vectors"].append(vector)
                    row["hashes"].append(digest)
                    row["qualities"].append(quality)
                    row["verified_at"] = None
                    row["updated_at"] = self.clock()
                    self._save(row)
                    self.last_result = {"kind": "enroll", "status": "enrolled", "user_id": row["user_id"],
                                        "capture_id": capture_id, "at": self.clock(),
                                        "samples": len(row["vectors"]), "quality": quality,
                                        "reason": f"已保存第{len(row['vectors'])}/3段声纹特征；原始录音未保存"}
                else:
                    if digest in row["hashes"]:
                        raise ValueError("验证需录制新的句子，不能使用注册时的同一段录音")
                    result = self._match(vector)
                    passed = result["status"] == "matched" and result["user_id"] == capture["user_id"]
                    if passed:
                        row["verified_at"] = self.clock()
                        row["updated_at"] = self.clock()
                        self._save(row)
                    self.last_result = {**result, "kind": "verify", "expected_user_id": capture["user_id"],
                                        "capture_id": capture_id, "at": self.clock(),
                                        "passed": passed, "quality": quality,
                                        "reason": "独立语音验证通过，可测试自动识别" if passed else "未匹配当前成员，请本人重试或重新录入声纹"}
                self._capture_log(self.capture, "accepted" if capture["kind"] == "enroll" else "verified" if passed else "verification_failed", self.last_result["reason"])
                self.capture = None
                self.processing = False
                return self.status()
        except Exception as exc:
            with self.lock:
                # A cancelled/expired session must never be resurrected by a late reply.
                if self.capture and self.capture["id"] == capture_id:
                    self._capture_log(self.capture, "error", str(exc)[:350])
                    self.capture = None
                    self.last_result = {"kind": capture["kind"], "status": "error", "user_id": capture["user_id"],
                                        "capture_id": capture_id, "at": self.clock(), "reason": str(exc)[:350]}
            if isinstance(exc, ValueError):
                raise
            raise ValueError("本机声纹提取失败：" + str(exc)[:250]) from exc
        finally:
            with self.lock:
                self.processing = False
