import argparse
import base64
import copy
import json
import mimetypes
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from zoneinfo import ZoneInfo

from . import captures
from .residence import validate_home, public_home, normalized_png, geocode, PHOTO_SCHEMA, PHOTO_PROMPT, validate_photo_result
from .model import CodexAdapter, RuleAdapter, ModelError, codex_status
from .planner import ITEMS, plan_laundry, validate_request
from .store import Store
from .weather import WeatherClient, demo_weather, WeatherError
from .agent import AgentRun, RuleLoop, brief
from .feedback import record_feedback, reassess, LABELS as FEEDBACK_LABELS
from .state import preferences, validate_memory, task_constraints, transition, MEMORY_LABELS, STATUS_LABELS

ROOT = Path(__file__).resolve().parent.parent


class App:
    def __init__(self, runtime=None):
        self.example_home = json.loads((ROOT / "data/home.json").read_text(encoding="utf-8"))
        self.runtime = Path(runtime or ROOT / "runtime")
        self.store = Store(self.runtime / "sessions.sqlite3")
        self.weather = WeatherClient(self.runtime)
        self.model = CodexAdapter(self.runtime / "model")
        self.vision = self.model  # Separate visual workflow; same subscription adapter, no extra API billing.
        self.token = secrets.token_urlsafe(32)
        self.jobs = {}
        self.active = set()
        self.lock = threading.Lock()

    @property
    def home(self):
        data = self.store.residences()
        return data["homes"].get(data["selected"], self.example_home)

    def home_for(self, session):
        task = session["task"]
        if task.get("home_snapshot"):
            return task["home_snapshot"]
        home_id = task.get("home_id", self.example_home["id"])
        return self.store.residences()["homes"].get(home_id, self.example_home)

    def get_session(self, sid):
        session = self.store.get(sid, self.defaults(), home_id=self.home["id"])
        # Legacy sessions remain on their original public residence.
        if not sid:
            session["task"]["home_id"] = self.home["id"]
        return session

    def now_for(self, home):
        return self.now().astimezone(ZoneInfo(home["timezone"]))

    def now(self):
        return datetime.now(ZoneInfo(self.home["timezone"]))

    def defaults(self):
        today = self.now().date()
        day = today + timedelta(days=(5 - today.weekday()) % 7 if today.weekday() < 5 else 0)
        prefs = preferences(self.home, self.store.profile())
        return {"date": day.isoformat(), "item": "cover", "wash_minutes": 60,
                "available_start": prefs["weekend_start"], "available_end": prefs["weekend_end"],
                "weather_mode": "live", "observation": "unknown"}

    def bootstrap(self, sid):
        session = self.get_session(sid)
        return {"token": self.token, "home": self.home_for(session), "residences": self.store.residences(), "now": self.now().isoformat(),
                "items": ITEMS, "session": session, "profile": self.store.profile(), "recent_sessions": self.store.recent(),
                "memory_labels": MEMORY_LABELS, "status_labels": STATUS_LABELS,
                "model": codex_status(), "version": "2.4", "feedback_labels": FEEDBACK_LABELS}

    def evaluate(self, request, force=False, home=None):
        home = copy.deepcopy(home or self.home)
        if home.get("latitude") is None or home.get("longitude") is None:
            raise ValueError("请先在住宅资料中查询并确认位置，或手动填写经纬度")
        args = validate_request(request, home, self.now_for(home))
        weather = self.weather.get(home, force=force) if args["weather_mode"] == "live" else demo_weather(args["date"], args["weather_mode"], home["timezone"])
        home_snapshot = copy.deepcopy(home)
        home["preferences"] = preferences(home, self.store.profile())
        result = plan_laundry(args, home, weather, self.now_for(home))
        result["home_snapshot"] = home_snapshot
        result["trace"] = [
            {"tool": "read_home_profile", "result": "已读取本次任务住宅的已确认资料及实验假设"},
            {"tool": "get_hourly_weather", "result": weather["label"] + (" · 30 分钟内缓存" if weather["cached"] else "")},
            {"tool": "evaluate_laundry", "result": result["title"]}]
        return result

    def submit(self, data, kind):
        with self.lock:
            session = self.get_session(data.get("session_id"))
            if session["id"] in self.active:
                raise ValueError("当前对话还有请求在处理，请稍候")
            self.active.add(session["id"])
            # Bound completed-job memory. In-flight jobs are not removed.
            for key in list(self.jobs):
                if self.jobs[key]["status"] != "running" and time.time() - self.jobs[key]["created"] > 900:
                    del self.jobs[key]
            job_id = str(uuid.uuid4())
            self.jobs[job_id] = {"status": "running", "created": time.time(), "session_id": session["id"], "progress": "准备任务", "trace": []}
        threading.Thread(target=self.run_job, args=(job_id, session, data, kind), daemon=True).start()
        return {"job_id": job_id, "session_id": session["id"]}

    def run_job(self, job_id, session, data, kind):
        try:
            if kind == "capture_analysis":
                result = captures.analyze(self, data)
                self.jobs[job_id].update(status="done", capture=result, residences=self.store.residences())
                return
            home = self.home_for(session)
            incoming = data.get("request", session["request"])
            # An old saved date must not prevent asking the model to move to tomorrow.
            if (kind in ("chat", "photo_analysis") or session["task"]["status"] in ("washing", "hanging")) and isinstance(incoming, dict) and incoming.get("weather_mode") == "live":
                request = validate_request(dict(incoming, weather_mode="sunny"), home, self.now_for(home))
                request["weather_mode"] = "live"
            else:
                request = validate_request(incoming, home, self.now_for(home))
            if kind == "photo_analysis":
                photo = self.store.photo(data.get("photo_id"))
                if photo.get("removed"):
                    raise ValueError("这张照片已被移除，请先恢复")
                if data.get("consent") is not True:
                    raise ValueError("请先确认将所选照片交给模型分析")
                path = self.runtime / "photos" / (photo["id"] + ".png")
                answer = self.model.complete({"kind": photo["kind"], "call_timeout": 60}, PHOTO_SCHEMA, PHOTO_PROMPT, [path])
                analysis = validate_photo_result(answer, photo["kind"])
                with self.lock:
                    latest = self.store.photo(photo["id"])
                    if latest.get("removed"):
                        raise ValueError("照片已被移除，分析结果未保存")
                    latest["analysis"] = analysis
                    self.store.save_photo(latest)
                self.jobs[job_id].update(status="done", photo=latest)
                return
            result = None
            provider = "Python 计算 · 未调用大模型"
            if kind == "plan":
                run = AgentRun(self, session, request, "", RuleLoop())
                result = run.add_plan(request)
                text = result["summary"]
                session["candidates"] = [result]
                session["request"] = request
                trace = result["trace"]
            else:
                message = data.get("message")
                if not isinstance(message, str) or not 1 <= len(message.strip()) <= 2000:
                    raise ValueError("请输入 1—2000 字的消息")
                provider_id = data.get("provider", "codex")
                if provider_id not in ("codex", "rules"):
                    raise ValueError("未知模型接入方式")
                adapter = self.model if provider_id == "codex" else RuleLoop()
                provider = adapter.name
                def progress(label, trace):
                    self.jobs[job_id].update(progress=label, trace=list(trace))
                run = AgentRun(self, session, request, message, adapter, progress)
                text, result, trace = run.run()
                session["messages"].append({"role": "user", "text": message})
            if result:
                session["last_plan"] = result
            session["messages"].append({"role": "assistant", "text": text, "provider": provider,
                                        "trace": trace})
            self.store.save(session)
            self.jobs[job_id].update(status="done", session=session, result=result, profile=self.store.profile())
        except (ValueError, ModelError, WeatherError) as exc:
            self.jobs[job_id].update(status="error", error=str(exc))
        except Exception:
            self.jobs[job_id].update(status="error", error="本轮处理出现异常，未生成新的建议。请检查输入后重试。")
        finally:
            with self.lock:
                self.active.discard(session["id"])

    def residence_control(self, data):
        op = data.get('operation')
        if op == 'lookup':
            if data.get('consent') is not True:
                raise ValueError('查询前请确认将街道地址发送给 Apple 地址查询服务')
            return geocode(data.get('address'), ROOT)
        with self.lock:
            config = self.store.residences()
            if op in ('save', 'select'):
                if self.active:
                    raise ValueError('还有请求正在处理，请完成后再修改住宅')
                if data.get('home_revision') != config['revision']:
                    raise ValueError('住宅已在其他页面修改，请刷新后重试')
                if op == 'save':
                    home_id = data.get('home_id') or str(uuid.uuid4())
                    if home_id == self.example_home['id']:
                        raise ValueError('公开样例保留不变，请新建自己的住宅档案')
                    if home_id not in config['homes'] and len(config['homes']) >= 10:
                        raise ValueError('当前最多保存10份住宅档案')
                    home = validate_home(data.get('home'), self.example_home)
                    name = data.get('name', '').strip()
                    if not 1 <= len(name) <= 60:
                        raise ValueError('住宅名称需为1—60字')
                    home.update(id=home_id, name=name)
                    previous = config['homes'].get(home_id, {})
                    home['photo_observations'] = previous.get('photo_observations', [])
                    config['homes'][home_id] = home
                else:
                    home_id = data.get('home_id')
                    if home_id not in config['homes'] and home_id != self.example_home['id']:
                        raise ValueError('住宅不存在')
                    config['selected'] = home_id
                self.store.set_residences(config, data['home_revision'])
                return {'residences': config}
            home_id = data.get('home_id')
            if home_id not in config['homes']:
                raise ValueError('请先保存这份住宅档案，再添加照片')
            if op == 'captures' or isinstance(op, str) and op.startswith('capture_'):
                return captures.control(self, data, config)
            if op == 'photos':
                return {'photos': self.store.photos(home_id)}
            if op == 'upload':
                if len([p for p in self.store.photos(home_id) if not p.get('removed')]) >= 8:
                    raise ValueError('每套住宅最多保留8张照片，请先移除不需要的图片')
                raw = normalized_png(data.get('image'))
                kind = data.get('kind')
                if kind not in ('balcony', 'floorplan'):
                    raise ValueError('请选择阳台照片或户型图')
                photo_id = str(uuid.uuid4())
                folder = self.runtime / 'photos'; folder.mkdir(exist_ok=True)
                (folder / (photo_id + '.png')).write_bytes(raw)
                photo = {'id': photo_id, 'home_id': home_id, 'kind': kind, 'created_at': self.now().isoformat(), 'analysis': None,
                         'label': '阳台照片' if kind == 'balcony' else '户型图', 'removed': False}
                self.store.save_photo(photo)
                return {'photo': photo}
            photo = self.store.photo(data.get('photo_id'))
            if photo['home_id'] != home_id:
                raise ValueError('这张照片不属于当前住宅')
            if op == 'photo_get':
                raw = (self.runtime / 'photos' / (photo['id'] + '.png')).read_bytes()
                return {'image': 'data:image/png;base64,' + base64.b64encode(raw).decode('ascii')}
            if op in ('photo_remove', 'photo_restore'):
                if self.active:
                    raise ValueError('请等待当前分析完成后再移除或恢复照片')
                if op == 'photo_restore' and len([p for p in self.store.photos(home_id) if not p.get('removed')]) >= 8:
                    raise ValueError('当前已有8张照片，请先移除其他图片')
                photo['removed'] = op == 'photo_remove'
                self.store.save_photo(photo)
                # Removing a photo also removes its confirmed observations from future context.
                if photo['removed']:
                    config['homes'][home_id]['photo_observations'] = [x for x in config['homes'][home_id].get('photo_observations', []) if x.get('photo_id') != photo['id'] and x.get('capture_id') not in {c['id'] for c in self.store.captures(home_id) if any(v.get('photo_id') == photo['id'] for v in c['views'])}]
                    self.store.set_residences(config, config['revision'])
                return {'photo': photo, 'residences': config}
            if op == 'confirm_photo':
                if self.active:
                    raise ValueError('请等待当前处理完成')
                if photo.get('removed') or not photo.get('analysis'):
                    raise ValueError('照片不存在可确认的分析')
                if data.get('home_revision') != config['revision']:
                    raise ValueError('住宅资料已更新，请刷新后确认')
                observations = [x for x in config['homes'][home_id].get('photo_observations', []) if x.get('photo_id') != photo['id']]
                observations.append({'photo_id': photo['id'], 'features': photo['analysis']['visible_features'], 'source': '图片分析后用户确认', 'confirmed_at': self.now().isoformat()})
                config['homes'][home_id]['photo_observations'] = observations
                self.store.set_residences(config, config['revision'])
                return {'residences': config}
            raise ValueError('未知住宅操作')

    def review_progress(self, session, force=False):
        review = reassess(self, session, force)
        session["messages"].append({"role": "assistant", "provider": "进度评估 · Python 工具结论",
            "text": review["summary"] + "\n" + review["reason"] + "\n依据：" + review["id"] + " · " + review["weather"]["label"],
            "trace": [{"tool": "assess_progress", "result": review["summary"], "output": review}]})
        return review

    def control(self, data):
        """UI-authored mutations; serialized with jobs, task revisions and memory CAS."""
        with self.lock:
            session = self.get_session(data.get("session_id"))
            if session["id"] in self.active:
                raise ValueError("正在处理当前任务，请完成后再修改")
            task = session["task"]
            if data.get("revision") != task["revision"]:
                raise ValueError("任务已在其他页面更新，请刷新后操作")
            op = data.get("operation")
            now = self.now_for(self.home_for(session))
            if op == "constraints":
                if task["status"] not in ("draft", "planned"):
                    raise ValueError("任务已开始或结束，不能改写原始目标；请记录进度或新建任务")
                task_constraints(task, data.get("goal"), data.get("deadline"), now)
                task["accepted_plan"] = None
                task["status"] = "draft"
                session["candidates"], session["last_plan"] = [], None
            elif op == "feedback":
                session["task"].setdefault("home_snapshot", copy.deepcopy(self.home_for(session)))
                record_feedback(session, data, now)
                self.review_progress(session)
            elif op == "review":
                self.review_progress(session, force=True)
            elif op == "status":
                if data.get("status") in ("washing", "hanging"):
                    session["task"].setdefault("home_snapshot", copy.deepcopy(self.home_for(session)))
                    record_feedback(session, {"feedback": data["status"]}, now)
                    self.review_progress(session)
                else:
                    transition(task, data.get("status"), now)
                    session["last_review"] = None
                session["candidates"], session["pending_changes"], session["last_plan"] = [], [], None
            elif op == "adopt":
                if task["status"] not in ("draft", "planned"):
                    raise ValueError("任务已开始或结束，不能采纳新的洗涤计划")
                plan = next((p for p in session["candidates"] if p["id"] == data.get("plan_id")), None)
                if not plan or plan["status"] != "possible" or plan["task_revision"] != task["revision"]:
                    raise ValueError("该候选不存在、不可行或已失效，请重新计算")
                if plan.get("home_snapshot", self.example_home) != self.home_for(session):
                    raise ValueError("住宅资料已经改变，请重新计算")
                if plan["profile_snapshot"] != self.store.profile():
                    raise ValueError("偏好已经改变，请重新计算后确认")
                if plan["weather"]["mode"] == "live":
                    fetched = datetime.fromisoformat(plan["weather"]["fetched_at"])
                    begin = datetime.fromisoformat(plan["request"]["date"] + "T" + plan["best"]["start"]).replace(tzinfo=now.tzinfo)
                    if (now - fetched).total_seconds() > 1800 or begin < now:
                        raise ValueError("天气或开始时间已过期，请重新计算")
                task["status"], task["accepted_plan"] = "planned", copy.deepcopy(plan)
                task["revision"] += 1
                task["events"].append({"status": "planned", "at": now.isoformat(), "source": "用户确认", "plan_id": plan["id"]})
                session["request"], session["last_plan"] = plan["request"], plan
                session["candidates"] = []
            elif op in ("memory_save", "memory_delete"):
                key = data.get("key")
                value = None if op == "memory_delete" else data.get("value")
                validate_memory(key, value, self.home_for(session), self.store.profile())
                self.store.set_memory(key, value, now.isoformat(), data.get("expected"))
                session["candidates"], session["last_plan"] = [], None
                task["revision"] += 1
                if task["status"] == "planned":
                    task["status"], task["accepted_plan"] = "draft", None
            elif op in ("confirm", "dismiss"):
                proposal = next((p for p in session["pending_changes"] if p["id"] == data.get("proposal_id")), None)
                if not proposal:
                    raise ValueError("这项变更已处理或不存在")
                if op == "confirm":
                    if proposal["kind"] == "memory":
                        validate_memory(proposal["key"], proposal["value"], self.home_for(session), self.store.profile())
                        self.store.set_memory(proposal["key"], proposal["value"], now.isoformat(), proposal["expected"])
                        task["revision"] += 1
                        if task["status"] == "planned":
                            task["status"], task["accepted_plan"] = "draft", None
                    elif proposal["kind"] == "feedback":
                        if proposal["created_revision"] != task["revision"]:
                            raise ValueError("反馈提议已过期，请根据当前实际情况重新记录")
                        session["task"].setdefault("home_snapshot", copy.deepcopy(self.home_for(session)))
                        record_feedback(session, proposal["feedback_data"], now)
                        self.review_progress(session)
                    else:
                        if proposal["created_revision"] != task["revision"]:
                            raise ValueError("进度提议已过期，请按当前实际进度操作")
                        if proposal["status"] in ("washing", "hanging"):
                            session["task"].setdefault("home_snapshot", copy.deepcopy(self.home_for(session)))
                            record_feedback(session, {"feedback": proposal["status"]}, now)
                            self.review_progress(session)
                        else:
                            transition(task, proposal["status"], now)
                            session["last_review"] = None
                    session["candidates"], session["last_plan"] = [], None
                session["pending_changes"] = [p for p in session["pending_changes"] if p["id"] != proposal["id"]]
            else:
                raise ValueError("未知操作")
            self.store.save(session)
            return {"session": session, "profile": self.store.profile()}


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass  # Don't put conversation content in access logs.

        def reply(self, status, obj):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)

        def valid_host(self):
            return self.headers.get("Host") in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")

        def do_GET(self):
            if not self.valid_host():
                return self.reply(403, {"error": "仅允许本机访问"})
            url = urlparse(self.path)
            if url.path == "/api/health":
                return self.reply(200, {"service": "qingjian", "project": str(ROOT), "version": "2.4"})
            if url.path == "/api/bootstrap":
                return self.reply(200, app.bootstrap(parse_qs(url.query).get("session_id", [None])[0]))
            if url.path.startswith("/api/jobs/"):
                job = app.jobs.get(url.path.rsplit("/", 1)[-1])
                return self.reply(200 if job else 404, job or {"error": "任务不存在"})
            name = {"/": "index.html", "/app.js": "app.js", "/balcony3d.js": "balcony3d.js", "/style.css": "style.css"}.get(url.path)
            if not name:
                return self.reply(404, {"error": "页面不存在"})
            raw = (ROOT / "web" / name).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", (mimetypes.guess_type(name)[0] or "text/plain") + "; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            origin = self.headers.get("Origin")
            expected = (f"http://127.0.0.1:{self.server.server_port}", f"http://localhost:{self.server.server_port}")
            if not self.valid_host() or (origin and origin not in expected) or self.headers.get("X-Local-Token") != app.token:
                return self.reply(403, {"error": "本地请求校验失败，请刷新页面"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= ((85*1024*1024 if self.path == "/api/capture-upload" else 18*1024*1024) if self.path in ("/api/residence", "/api/capture-upload") else 16000):
                    raise ValueError("请求大小不正确")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("请求必须为对象")
                if self.path == "/api/capture-upload":
                    data["operation"] = "capture_upload"
                    return self.reply(200, app.residence_control(data))
                if self.path == "/api/residence":
                    return self.reply(200, app.residence_control(data))
                if self.path == "/api/control":
                    return self.reply(200, app.control(data))
                kind = {"/api/plan": "plan", "/api/chat": "chat", "/api/photo-analysis": "photo_analysis", "/api/capture-analysis": "capture_analysis"}.get(self.path)
                if not kind:
                    return self.reply(404, {"error": "接口不存在"})
                return self.reply(202, app.submit(data, kind))
            except (ValueError, TypeError) as exc:
                return self.reply(400, {"error": str(exc)})
    return Handler


def main():
    parser = argparse.ArgumentParser(description="晴间 2.4 · 本地阳台洗晒管家")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    app = App()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(app))
    print(f"晴间 2.4已启动：http://127.0.0.1:{args.port} · Ctrl+C 停止", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
