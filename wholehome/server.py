import argparse
import asyncio
import base64
import binascii
import json
import re
import secrets
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from laundry.model import codex_status
from .agent import Agent
from .simulator import Simulator, ROOMS
from .wake import wake_command
from .readback import build_report, SpeechPlayer, is_interrupt
from .automation import AutomationStore
from .members import MemberStore
from .speakers import SpeakerService, MAX_AUDIO_BYTES, MAX_AUDIO_JSON_BYTES

ROOT = Path(__file__).resolve().parent
APP_VERSION = "1.3.0"


class App:
    def __init__(self, runtime):
        self.runtime = Path(runtime)
        self.sim = Simulator(self.runtime / "wholehome.sqlite3")
        self.members = MemberStore(self.sim.path)
        self.speakers = SpeakerService(self.sim.path, self.runtime)
        self.current_user_id = "default"
        self.identity_source = "manual"
        self.auto_identify = False
        self.agent = Agent(self.sim.path, self.runtime / "wholehome")
        self.player = SpeechPlayer()
        self.current_speech = None
        self.speech_epoch = 0
        self.scheduler_stop = threading.Event()
        self.jobs = {}
        self.lock = threading.Lock()
        self.busy = False
        self.token = secrets.token_urlsafe(32)
        self.voice = {"status": "stopped", "transcript": "", "detail": "尚未开启语音监听", "enabled": False, "mode": "idle"}
        # A helper session belongs to one launched native process, never to a browser tab.
        self.voice_session = None
        self.helper_started_at = None
        self.helper_last_seen_at = None
        self.voice_context = {"room": "living", "provider": "codex"}
        self.settings_path = self.runtime / "wholehome-settings.json"
        try:
            settings = json.loads(self.settings_path.read_text())
            self.readback_enabled = settings.get("readback_enabled", True) is True
            self.auto_identify = settings.get("auto_identify", False) is True
            if any(m["id"] == settings.get("current_user_id") for m in self.members.list()):
                self.current_user_id = settings["current_user_id"]
        except (OSError, ValueError, AttributeError):
            self.readback_enabled = True
        self.speaking = False
        self.listen_after = 0

    def view(self, user_id=None):
        return self.sim.for_user(user_id or self.current_user_id)

    def automation_for(self, user_id=None):
        return AutomationStore(self.view(user_id))

    @property
    def automations(self):
        return self.automation_for()

    def save_settings(self):
        self.settings_path.write_text(json.dumps({"readback_enabled": self.readback_enabled,
            "auto_identify": self.auto_identify, "current_user_id": self.current_user_id}))

    def members_status(self):
        speaker = self.speakers.status()
        return {"members": self.members.list(), "current_user_id": self.current_user_id,
                "identity_source": self.identity_source, "auto_identify": self.auto_identify,
                "speaker": speaker}

    def capture_active(self):
        status = self.speakers.status()
        return bool(status.get("capture") or status.get("processing"))

    def current_voice_session(self, session):
        return self.voice_session is None or isinstance(session, str) and secrets.compare_digest(session, self.voice_session)

    @property
    def voice_mode(self):
        return self.voice["mode"]

    @voice_mode.setter
    def voice_mode(self, mode):
        if mode not in {"idle", "enrollment", "commands"}:
            raise ValueError("语音模式无效")
        if self.voice.get("mode") != mode:
            self.speech_epoch += 1
            self.voice["transcript"] = ""
            for key in ("job_id", "user_id", "identity_source", "identity_result"):
                self.voice.pop(key, None)
        self.voice["mode"] = mode

    def voice_status(self):
        if self.voice["enabled"] and self.voice_session is not None:
            now = time.monotonic()
            seen = self.helper_last_seen_at
            starting = seen is None and self.helper_started_at is not None and now - self.helper_started_at <= 8
            alive = seen is not None and now - seen <= 5
            compatible = APP_VERSION in str(self.voice.get("helper_version", ""))
            self.voice["helper_config_age_seconds"] = round(now - seen, 1) if seen is not None else None
            self.voice["helper_compatible"] = compatible
            if not alive and not starting:
                self.voice.update(enabled=False, status="disconnected", helper_alive=False,
                    detail="原生语音客户端已失联。重新点击语音监听或录入按钮，将自动恢复客户端；已保存的声纹片段保留。")
            elif alive and not compatible:
                self.voice.update(enabled=False, status="upgrade_required", helper_alive=True,
                    detail="原生语音客户端版本较旧。重新点击监听或录入按钮，将启动新版客户端；已保存片段保留。")
            else:
                self.voice["helper_alive"] = alive
        return dict(self.voice)

    def helper_poll(self, session, version=None):
        with self.lock:
            if not self.current_voice_session(session):
                return False
            self.helper_last_seen_at = time.monotonic()
            self.voice["helper_last_seen_at"] = time.time()
            if isinstance(version, str) and version:
                self.voice["helper_version"] = version[:100]
            self.voice["helper_alive"] = True
            self.voice["helper_restarting"] = False
            if self.voice_mode == "enrollment" and self.voice.get("status") == "starting":
                self.voice.update(status="enrollment", detail="声纹录入模式已就绪；空闲时麦克风关闭，不接收家居语音指令。")
            return True

    def start_voice(self, port, mode="commands"):
        if mode not in {"commands", "enrollment"}:
            raise ValueError("开始监听时请选择命令或声纹注册模式")
        with self.lock:
            if mode == "commands" and self.capture_active():
                raise ValueError("请先完成或取消当前声纹录音，再显式开启语音命令")
            self.voice_mode = mode
            if mode == "enrollment":
                self.voice["detail"] = "声纹注册模式：只按录音按钮采集，不识别或执行家居指令。"
            self.voice_status()
            now = time.monotonic()
            fresh = self.helper_last_seen_at is not None and now - self.helper_last_seen_at <= 5
            fresh = fresh and APP_VERSION in str(self.voice.get("helper_version", ""))
            starting = self.voice.get("status") == "starting" and self.helper_last_seen_at is None and self.helper_started_at is not None and now - self.helper_started_at <= 8
            if self.voice["enabled"] and self.voice_session is not None and (fresh or starting):
                return dict(self.voice)
            bundle = ROOT.parent / "runtime/小方语音.app"
            if not bundle.is_dir():
                raise ValueError("请先构建 Mac 语音组件：.venv-home/bin/python wholehome/build_voice.py")
            session = uuid.uuid4().hex
            self.voice_session = session
            self.helper_started_at, self.helper_last_seen_at = now, None
            recovering = self.voice.get("status") in {"disconnected", "upgrade_required", "error"}
            self.voice.update(enabled=True, status="starting", helper_alive=False, helper_restarting=recovering,
                detail=("正在恢复本机声纹录入组件；连接后可继续录入，不会开启家居指令监听。" if recovering else "正在启动本机声纹录入组件，请允许麦克风；不会开启家居指令监听。") if mode == "enrollment"
                else "正在启动指令监听，请允许麦克风与语音识别。")
            self.voice.pop("helper_last_seen_at", None)
            self.voice.pop("helper_version", None)
        try:
            result = subprocess.run(["/usr/bin/open", "-n", str(bundle), "--args", "--url",
                f"http://127.0.0.1:{port}", "--token", self.token, "--session", session], timeout=10, capture_output=True)
            if result.returncode:
                raise ValueError("Mac 语音客户端启动失败，请重新点击开始监听")
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            with self.lock:
                if self.voice_session == session:
                    self.voice.update(enabled=False, status="error", helper_alive=False, detail="Mac 语音客户端启动失败，请重新点击开始监听")
            raise ValueError("Mac 语音客户端启动失败，请重新点击开始监听") from exc
        return dict(self.voice)

    def stop_voice(self):
        with self.lock:
            self.voice_mode = "idle"
            # Retire the old session immediately; late callbacks cannot revive it.
            self.voice_session = uuid.uuid4().hex
            self.helper_started_at = self.helper_last_seen_at = None
            self.voice.update(enabled=False, status="stopped", helper_alive=False, detail="语音监听已停止")
        if self.capture_active():
            self.speakers.cancel()
        return dict(self.voice)

    @staticmethod
    def audio_bytes(data):
        value = data.get("audio_b64")
        if not isinstance(value, str) or not value or len(value) > MAX_AUDIO_JSON_BYTES:
            raise ValueError("缺少有效的本机 WAV 音频，或录音超过长度限制")
        try:
            result = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("音频编码无效")
        if len(result) > MAX_AUDIO_BYTES:
            raise ValueError("录音超过长度限制")
        return result

    def submit(self, data):
        if self.voice_mode == "enrollment":
            raise ValueError("当前为声纹注册模式，不执行家居指令；请退出注册后显式开启命令模式")
        user_id = data.get("user_id", self.current_user_id)
        self.members.get(user_id)
        sim, automation = self.view(user_id), self.automation_for(user_id)
        message, room, provider = data.get("message"), data.get("room"), data.get("provider")
        if not isinstance(message, str) or not 1 <= len(message.strip()) <= 2000 or room not in ROOMS or provider not in {"codex", "rules"}:
            raise ValueError("请输入有效消息、房间与模型模式")
        if is_interrupt(message) and (self.speaking or automation.overview()["active_wizard"]):
            self.interrupt(user_id)
            return {"status": "ignored", "text": "已停止播报并暂停当前模式问答；已填参数保留，未填项目仍未设置。设备状态保持原样。"}
        command = wake_command(message)
        followup = None
        if command is None:
            draft = automation.overview()["active_wizard"]
            if draft:
                command, followup = message.strip(), draft["name"]
            else:
                return {"status": "ignored", "text": "未检测到唤醒词 小方，保持待命；未调用模型或控制设备。"}
        if not command:
            return {"status": "ignored", "text": "我在，请把唤醒词和要求连着说，例如：小方，我觉得有点热了。"}
        with self.lock:
            if self.voice_mode == "enrollment":
                raise ValueError("当前为声纹注册模式，请先退出注册并显式开启命令模式")
            if self.capture_active():
                raise ValueError("正在录入或验证声纹，完成或取消后再控制设备")
            if self.busy:
                raise ValueError("上一轮尚未结束，请稍候")
            location = re.search(r"我(?:现在)?在(?:家里的|家里|的)?(客厅|主卧|卧室|书房|次卧)", command)
            if location:
                key = dict({v: k for k, v in ROOMS.items()}, 卧室="bedroom")[location[1]]
                sim.location(key, "用户本轮语音明确报告的位置（模拟）")
            room = sim.snapshot(False)["user_room"]
            if room is None:
                mentioned = re.search(r"客厅|主卧|卧室|书房|次卧|书桌|桌面|学习桌|全屋", command)
                if mentioned:
                    room = {"客厅": "living", "主卧": "bedroom", "卧室": "bedroom", "书房": "study", "次卧": "guest", "书桌": "study", "桌面": "study", "学习桌": "study", "全屋": "living"}[mentioned[0]]
                elif "模式" in command or followup or re.search(r"(?:查询|查看|列出|取消).*任务", command):
                    room = "living"  # Internal context only; no position is recorded or inferred.
                else:
                    return {"status": "ignored", "text": "小方 已唤醒。你在哪个房间？请先选取客户端区域，或说“小方，我在书房，房间太暗了”。尚未控制设备。"}
            self.busy = True
            for key in list(self.jobs):
                if self.jobs[key]["status"] != "running" and time.time() - self.jobs[key]["created"] > 3600:
                    del self.jobs[key]
            key = str(uuid.uuid4())
            job = {"id": key, "status": "running", "message": message.strip(), "room": room,
                   "provider": provider, "created": time.time(), "trace": [], "text": "", "command": command,
                   "followup_mode": followup}
            job.update(user_id=user_id, identity_source=data.get("identity_source", "manual"))
            self.jobs[key] = job
        threading.Thread(target=self.run, args=(job,), daemon=True).start()
        return job

    def run(self, job):
        job.setdefault("user_id", "default")
        def progress(trace):
            job["trace"] = trace
        try:
            history = [{"user": x["message"], "assistant": x.get("text", ""), "room": x["room"]}
                       for x in reversed(self.view(job["user_id"]).recent()[:4])]
            result = asyncio.run(self.agent.run(job["command"], job["room"], job["provider"], progress, job["id"], history, job.get("followup_mode"), job["user_id"]))
            job.update(result)
        except Exception as exc:
            job.update(status="error", text=f"本轮已停止：{str(exc)[:400]}。已执行动作请以工具回执为准；未切换付费 API。")
        finally:
            self.finish_job(job)

    def finish_job(self, job):
            try:
                report = build_report(job, self.view(job.get("user_id", "default")).snapshot())
                job["readback"] = report
                job["readback_status"] = "speaking" if self.readback_enabled and report["text"] else "disabled" if report["text"] else "not_needed"
                if job["status"] != "error":
                    job["status"] = "done"
                self.speaking = job["readback_status"] == "speaking"
                self.current_speech = job["id"] if self.speaking else None
                if self.speaking:
                    self.speech_epoch += 1
                    try:
                        completed = self.player.play(report["text"], job["id"])
                        job["readback_status"] = "spoken" if completed else "interrupted"
                    except (OSError, subprocess.SubprocessError):
                        job["readback_status"] = "failed"
                        job["readback_error"] = "系统语音播放失败；房间状态已保留在页面中。"
                self.view(job.get("user_id", "default")).save_run(dict(job))
            finally:
                if self.speaking:
                    self.speech_epoch += 1
                self.speaking = False
                self.current_speech = None
                self.listen_after = time.monotonic() + 1
                with self.lock:
                    self.busy = False

    def interrupt(self, user_id="selected"):
        speech_owner = self.jobs.get(self.current_speech, {}).get("user_id", "default") if self.current_speech else None
        if self.current_speech:
            self.player.stop(self.current_speech)
        if user_id is not None:
            user_id = self.current_user_id if user_id == "selected" else user_id
            if speech_owner is None or speech_owner == user_id:
                self.automation_for(user_id).pause_wizard()
        self.listen_after = time.monotonic() + .5
        self.voice["detail"] = ("播报已停止，已填写的模式参数保留；未填写项未设置" if user_id is not None
                                else "播报已停止；说话人尚未确认，模式草稿未修改。可明确选择成员后点击暂停配置。")

    def start_scheduler(self):
        def loop():
            while not self.scheduler_stop.wait(1):
                try:
                    with self.lock:
                        if self.capture_active() or self.busy and not self.speaking:
                            continue
                        task = None
                        for member in self.members.list():
                            owner = member["id"]
                            task = self.automation_for(owner).claim_due(self.view(owner).snapshot())
                            if task:
                                task["user_id"] = owner
                                break
                        if not task:
                            continue
                        preempt = self.current_speech if self.busy else None
                        if not self.busy:
                            self.busy = True
                            key = "task-" + task["occurrence"]
                            job = {"id": key, "status": "running", "message": task["label"], "room": "living", "provider": "scheduler",
                                   "created": time.time(), "trace": [], "text": "", "source": "automation", "task_id": task["id"], "user_id": task["user_id"]}
                            self.jobs[key] = job
                        else:
                            job = None
                    if preempt:
                        self.player.stop(preempt)
                        owner_job = self.jobs.get(preempt, {})
                        self.automation_for(owner_job.get("user_id", "default")).pause_wizard()
                        continue
                    if job is None:
                        continue
                    self.voice["job_id"] = key
                    threading.Thread(target=self.run_scheduled, args=(job, task), daemon=True).start()
                except Exception as exc:
                    self.voice["scheduler_error"] = str(exc)[:250]
                    with self.lock:
                        self.busy = False
        threading.Thread(target=loop, daemon=True).start()

    def run_scheduled(self, job, task):
        owner = job.get("user_id", "default")
        automation, sim = self.automation_for(owner), self.view(owner)
        try:
            changes, info = automation.task_changes(task)
            receipt = sim.apply(job["id"] + "-1", changes)
            job.update(text="预约任务已执行：" + task["label"],
                       results=[{"tool": "set_climate", "is_error": False, "result": receipt}],
                       trace=[{"node": "任务调度", "detail": "真实时钟/条件触发，已核验模拟回执", "elapsed": 0, "result": receipt}])
            if info.get("follow_up"):
                job["results"].append({"tool": "manage_automation", "is_error": False, "result": {"follow_up": info["follow_up"]}})
            automation.finish_task(task["id"], receipt=receipt)
        except Exception as exc:
            job.update(status="error", text="预约任务失败，未确认设备生效：" + str(exc))
            automation.finish_task(task["id"], error=str(exc))
        finally:
            self.finish_job(job)

    def direct_automation(self, data):
        user_id = self.current_user_id
        automation = self.automation_for(user_id)
        allowed = {"operation", "mode_name", "rooms", "parameters", "trigger", "changes", "task_id"}
        if not set(data) <= allowed:
            raise ValueError("自动化操作字段无效")
        with self.lock:
            if self.voice_mode == "enrollment":
                raise ValueError("当前为声纹注册模式，不执行模式或任务控制；请先退出注册")
            if self.capture_active():
                raise ValueError("正在录入或验证声纹，请先完成或取消")
            if self.busy:
                raise ValueError("上一轮正在执行或播报，请稍后")
            self.busy = True
            key = str(uuid.uuid4())
            job = {"id": key, "status": "running", "message": "客户端模式/任务操作", "room": "living", "provider": "scheduler",
                   "created": time.time(), "trace": [], "text": "", "user_id": user_id}
            self.jobs[key] = job
        def run():
            try:
                result = automation.manage(key + "-1", data.get("operation"), name=data.get("mode_name"), rooms=data.get("rooms"),
                                                 values=data.get("parameters"), trigger=data.get("trigger"), changes=data.get("changes"), task_id=data.get("task_id"))
                job.update(text=result.get("summary", "操作完成"), results=[{"tool": "manage_automation", "is_error": False, "result": result}],
                           trace=[{"node": "模式与任务", "detail": result.get("summary", "操作完成"), "result": result, "elapsed": 0}])
            except Exception as exc:
                job.update(status="error", text=str(exc))
            finally:
                self.finish_job(job)
        threading.Thread(target=run, daemon=True).start()
        return job

    def voice_event(self, data):
        status = data.get("status")
        if status not in {"listening", "stopped", "error"}:
            raise ValueError("语音事件无效")
        transcript = data.get("transcript")
        if self.voice_mode != "commands" and isinstance(transcript, str):
            # Discard the whole ASR event, including its transcript/detail and partial text.
            return {"ok": True, "ignored": True, "reason": "voice_mode_" + self.voice_mode, "mode": self.voice_mode}
        self.voice["status"] = status
        if status in {"stopped", "error"}:
            self.voice["enabled"] = False
        if isinstance(data.get("detail"), str):
            self.voice["detail"] = data["detail"][:500]
        if self.voice_mode != "commands":
            return {"ok": True, "mode": self.voice_mode}
        if not isinstance(transcript, str):
            return {"ok": True}
        # A barge-in may always stop audio, but an unidentified speaker cannot edit a wizard.
        if is_interrupt(transcript) and self.speaking:
            self.interrupt(None if self.auto_identify else self.current_user_id)
            if self.auto_identify:
                for key in ("user_id", "identity_source", "job_id"):
                    self.voice.pop(key, None)
            return {"ok": True, "interrupted": True}
        self.voice["transcript"] = transcript[:2000]
        if data.get("final") is not True or not self.voice["enabled"]:
            return {"ok": True}
        event = {"id": str(uuid.uuid4()), "at": time.time(), "transcript": transcript[:2000],
                 "wake_name": "小方", "raw_transcript": str(data.get("raw_transcript", transcript))[:2000],
                 "english_transcript": str(data.get("english_transcript", ""))[:2000],
                 "wake_method": data.get("wake_method", "original_transcript"),
                 "woke": wake_command(transcript) is not None}
        user_id, source = self.current_user_id, "manual_native"
        audit_user_id = None if self.auto_identify else user_id
        for key in ("user_id", "identity_source", "job_id"):
            self.voice.pop(key, None)
        if self.busy or self.speaking or self.capture_active() or time.monotonic() < self.listen_after:
            self.voice["detail"] = "正在执行、播报或录入声纹，本次语句未执行，请稍后重新唤醒"
        else:
            accepted = True
            if self.auto_identify:
                with self.lock:
                    if self.busy or self.capture_active():
                        raise ValueError("本机正在处理上一轮，请稍后重试")
                    self.busy = True
                try:
                    if not data.get("audio_b64"):
                        identity = {"status": "insufficient_audio", "reason": "未收到声纹音频，请重新说话或在网页明确选择成员后使用文字/浏览器备选"}
                    else:
                        try:
                            identity = self.speakers.identify(self.audio_bytes(data))
                        except ValueError as exc:
                            identity = {"status": "unknown", "user_id": None, "reason": str(exc)}
                    event["speaker_result"] = identity
                    self.voice["identity_result"] = identity
                    accepted = identity.get("status") == "matched" and bool(identity.get("user_id"))
                    if accepted:
                        user_id, source = identity["user_id"], "voiceprint"
                        self.members.get(user_id)
                        self.current_user_id, self.identity_source = user_id, source
                        audit_user_id = user_id
                    else:
                        self.voice["detail"] = "未确认说话人身份，未调用模型或控制设备。" + str(identity.get("reason", "请先注册或验证声纹"))
                finally:
                    with self.lock:
                        self.busy = False
            if accepted:
                event.update(user_id=user_id, identity_source=source)
                try:
                    job = self.submit(dict(self.voice_context, message=transcript[:2000], user_id=user_id, identity_source=source))
                    if job["status"] == "ignored":
                        self.voice["detail"] = job["text"]
                    else:
                        self.voice.update(job_id=job["id"], detail="小方 已唤醒，正在处理指令", user_id=user_id, identity_source=source)
                        event.update(woke=True, job_id=job["id"])
                except ValueError as exc:
                    self.voice["detail"] = str(exc)
        event["detail"] = self.voice["detail"]
        if audit_user_id is not None:
            self.view(audit_user_id).save_voice_event(event)
        return {"ok": True, "identity_status": event.get("speaker_result", {}).get("status")}


def handler(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def valid_host(self):
            return self.headers.get("Host") in {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}

        def capture_failed(self, data, detail):
            if not app.current_voice_session(self.headers.get("X-Voice-Session")):
                return
            capture_id = data.get("capture_id") if isinstance(data, dict) else None
            capture_id = capture_id or self.headers.get("X-Speaker-Capture")
            capture = app.speakers.status().get("capture")
            if capture and isinstance(capture_id, str) and capture.get("id") == capture_id:
                try:
                    app.speakers.capture_event(capture_id, "error", detail)
                except ValueError:
                    return  # A simultaneous cancel/expiry must not affect a newer capture.
                app.voice["detail"] = detail
                app.speech_epoch += 1
                app.listen_after = time.monotonic() + .5

        def do_GET(self):
            if not self.valid_host():
                return self.json({"error": "Invalid host"}, 403)
            path = urlparse(self.path).path
            if path == "/api/state":
                return self.json({"state": app.view().snapshot(), "busy": app.busy, "voice": app.voice_status(), "speaking": app.speaking,
                                  "current_user_id": app.current_user_id, "speaker": app.speakers.status()})
            if path == "/api/members":
                return self.json(app.members_status())
            if path == "/api/voice/config":
                if self.headers.get("X-Home-Token") != app.token:
                    return self.json({"error": "无效令牌"}, 403)
                if not app.helper_poll(self.headers.get("X-Voice-Session"), self.headers.get("X-Voice-Client")):
                    return self.json({"enabled": False, "paused": True, "speaker_capture": None,
                                      "mode": "idle", "stale_session": True, "recognition_epoch": app.speech_epoch})
                speaker = app.speakers.status()
                return self.json({"enabled": app.voice_status()["enabled"], "speaking": app.speaking,
                                  "mode": app.voice_mode,
                                  "recognition_epoch": app.speech_epoch,
                                  "auto_identify": app.auto_identify, "speaker_capture": speaker.get("capture"),
                                  "paused": app.voice_mode != "commands" or bool(speaker.get("capture") or speaker.get("processing")) or (app.busy and not app.speaking) or time.monotonic() < app.listen_after})
            if path == "/api/automations":
                return self.json(app.automations.overview())
            if path == "/api/voice/audit":
                return self.json(app.view().voice_audit())
            if path == "/api/bootstrap":
                return self.json({"version": APP_VERSION, "state": app.view().snapshot(), "token": app.token, "model": codex_status(),
                                  "recent": app.view().recent(), "busy": app.busy, "voice": app.voice_status(),
                                  "members": app.members_status(),
                                  "readback_enabled": app.readback_enabled,
                                  "active_job": next((dict(j) for j in app.jobs.values() if j["status"] == "running" and j.get("user_id", "default") == app.current_user_id), None)})
            if path.startswith("/api/jobs/"):
                job = app.jobs.get(path.rsplit("/", 1)[-1])
                if job and job.get("user_id", "default") != app.current_user_id:
                    return self.json({"error": "此任务属于另一位成员，请切换成员查看"}, 403)
                return self.json(dict(job) if job else {"error": "任务不存在"}, 200 if job else 404)
            files = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"), "/style.css": ("style.css", "text/css")}
            if path not in files:
                return self.json({"error": "Not found"}, 404)
            filename, mime = files[path]
            body = (ROOT / "web" / filename).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if not self.valid_host() or self.headers.get("X-Home-Token") != app.token:
                return self.json({"error": "请刷新页面后重试"}, 403)
            path = urlparse(self.path).path
            data = None
            if path in {"/api/voice/event", "/api/speaker/audio", "/api/speaker/event"} and not app.current_voice_session(self.headers.get("X-Voice-Session")):
                if path == "/api/voice/event":
                    return self.json({"ok": True, "ignored": True, "reason": "stale_voice_session"})
                return self.json({"error": "旧语音客户端会话已失效，请使用当前客户端重新录音"}, 403)
            try:
                length = int(self.headers.get("Content-Length", 0))
                limit = MAX_AUDIO_JSON_BYTES if path in {"/api/speaker/audio", "/api/voice/event"} else 16000
                if not 0 < length <= limit:
                    raise ValueError("请求长度无效")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("请求格式无效")
                if path == "/api/voice/event" and length > 16000 and not isinstance(data.get("audio_b64"), str):
                    raise ValueError("普通语音事件长度无效")
                if path == "/api/members":
                    app.members.create(data.get("name"))
                    return self.json(app.members_status())
                if path == "/api/members/select":
                    app.members.get(data.get("user_id"))
                    if app.capture_active():
                        raise ValueError("请先完成或取消当前声纹录音")
                    app.current_user_id, app.identity_source = data["user_id"], "manual"
                    app.save_settings()
                    return self.json(app.members_status())
                if path == "/api/members/delete":
                    user_id = data.get("user_id")
                    if data.get("confirm") is not True:
                        raise ValueError("请明确确认删除成员")
                    with app.lock:
                        if app.busy or app.capture_active():
                            raise ValueError("正在执行任务或录入声纹，请稍后删除")
                        app.members.get(user_id)
                        if user_id == "default":
                            raise ValueError("默认成员不能删除，可清除其声纹")
                        app.speakers.delete(user_id)
                        app.members.delete(user_id)
                        if app.current_user_id == user_id:
                            app.current_user_id, app.identity_source = "default", "manual"
                        app.save_settings()
                    return self.json(app.members_status())
                if path == "/api/speaker/prepare":
                    return self.json(app.speakers.prepare_async())
                if path == "/api/speaker/settings":
                    if type(data.get("auto_identify")) is not bool:
                        raise ValueError("声纹自动识别开关无效")
                    if app.capture_active():
                        raise ValueError("请先完成或取消录音")
                    if data["auto_identify"] and not any(p.get("ready") and p.get("verified") for p in app.speakers.status()["profiles"]):
                        raise ValueError("请先为至少一位成员录满三段并通过独立声音验证")
                    app.auto_identify = data["auto_identify"]
                    if not app.auto_identify:
                        app.identity_source = "manual"
                    app.save_settings()
                    return self.json(app.members_status())
                if path == "/api/speaker/capture":
                    with app.lock:
                        if app.busy or app.speaking:
                            raise ValueError("请等待当前执行和播报结束后再录音")
                        user_id = data.get("user_id", app.current_user_id)
                        app.members.get(user_id)
                        app.voice_mode = "enrollment"
                        result = app.speakers.start_capture(data.get("kind"), user_id, consent=data.get("consent") is True)
                        app.speech_epoch += 1
                    return self.json(result)
                if path == "/api/speaker/cancel":
                    result = app.speakers.cancel()
                    app.speech_epoch += 1
                    app.listen_after = time.monotonic() + .5
                    return self.json(result)
                if path == "/api/speaker/finish":
                    return self.json(app.speakers.finish_capture(data.get("capture_id")))
                if path == "/api/speaker/exit":
                    return self.json({"voice": app.stop_voice(), "speaker": app.speakers.status()})
                if path == "/api/speaker/audio":
                    result = app.speakers.accept_audio(data.get("capture_id"), app.audio_bytes(data))
                    app.speech_epoch += 1
                    app.listen_after = time.monotonic() + .5
                    return self.json(result)
                if path == "/api/speaker/event":
                    result = app.speakers.capture_event(data.get("capture_id"), data.get("status"), data.get("detail", ""))
                    if data.get("status") == "error":
                        app.voice["detail"] = str(data.get("detail") or "本段录音失败，请重试；已保存片段保留")[:500]
                        app.speech_epoch += 1
                        app.listen_after = time.monotonic() + .5
                    return self.json(result)
                if path == "/api/speaker/delete":
                    if data.get("confirm") is not True:
                        raise ValueError("请明确确认清除声纹")
                    app.members.get(data.get("user_id"))
                    if app.busy or app.capture_active():
                        raise ValueError("请等待当前操作结束后再清除声纹")
                    return self.json(app.speakers.delete(data["user_id"]))
                if path == "/api/chat":
                    return self.json(dict(app.submit(data)))
                if path == "/api/interrupt":
                    app.interrupt()
                    return self.json({"ok": True, "message": "已停止播报，已填参数保留"})
                if path == "/api/automation/action":
                    return self.json(dict(app.direct_automation(data)))
                if path == "/api/readback":
                    if type(data.get("enabled")) is not bool:
                        raise ValueError("播报开关无效")
                    app.readback_enabled = data["enabled"]
                    app.save_settings()
                    return self.json({"enabled": app.readback_enabled})
                if path == "/api/voice/mark":
                    return self.json(app.view().mark_voice(data.get("id"), data.get("expected_wake"), data.get("correct")))
                if path == "/api/voice/missed":
                    app.view().save_voice_event({"id": str(uuid.uuid4()), "at": time.time(), "transcript": "未产生转写（用户记录的真实漏识别）",
                                              "wake_name": "小方",
                                              "raw_transcript": "", "wake_method": "user_reported_miss", "woke": False,
                                              "expected_wake": True, "correct": False, "detail": "本条作为语音失败样本计入分母"})
                    return self.json(app.view().voice_audit())
                if path in {"/api/voice/start", "/api/voice/context"}:
                    if data.get("room") not in ROOMS or data.get("provider") not in {"codex", "rules"}:
                        raise ValueError("语音房间或模型无效")
                    app.voice_context = {"room": data["room"], "provider": data["provider"]}
                    if path == "/api/voice/start":
                        app.start_voice(self.server.server_port, mode=data.get("mode", "commands"))
                    return self.json({"voice": dict(app.voice)})
                if path == "/api/voice/stop":
                    return self.json({"voice": app.stop_voice()})
                if path == "/api/voice/event":
                    return self.json(app.voice_event(data))
                with app.lock:
                    if app.voice_mode == "enrollment" and path in {"/api/reset", "/api/advance", "/api/online"}:
                        raise ValueError("当前为声纹注册模式，不修改设备或场景；请先退出注册")
                    if app.busy or app.capture_active():
                        raise ValueError("正在执行或录入声纹，请等待完成再修改场景或偏好")
                    if path == "/api/reset":
                        state = app.view().reset(data.get("scenario", "hot"))
                    elif path == "/api/advance":
                        app.sim.advance(data.get("minutes", 5))
                        state = app.view().snapshot(False)
                    elif path == "/api/profile":
                        state = app.view().profile(data)
                    elif path == "/api/online":
                        state = app.view().online(data.get("room"), data.get("online"))
                    elif path == "/api/location":
                        state = app.view().location(data.get("room"))
                    else:
                        return self.json({"error": "Not found"}, 404)
                return self.json({"state": state})
            except (ValueError, TypeError) as exc:
                if path in {"/api/speaker/audio", "/api/speaker/event"}:
                    self.capture_failed(data, "本段录音未完成上传或无法处理，请重录本段；已保存的声纹片段保留。")
                    return self.json({"error": str(exc), "speaker": app.speakers.status()}, 400)
                return self.json({"error": str(exc)}, 400)

    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8877)
    parser.add_argument("--runtime", default=str(ROOT.parent / "runtime"))
    args = parser.parse_args()
    app = App(args.runtime)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler(app))
    app.start_scheduler()
    print(f"晴间全屋模拟已启动：http://127.0.0.1:{args.port}（Ctrl+C 停止）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.scheduler_stop.set()
        if app.current_speech:
            app.player.stop(app.current_speech)
        app.speakers.engine.close()
        server.server_close()


if __name__ == "__main__":
    main()
