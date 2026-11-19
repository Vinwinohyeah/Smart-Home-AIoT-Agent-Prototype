"""Bounded observe/act loop. Tool evidence survives model failures; writes require UI confirmation."""
import copy
import json
import time
import uuid
from datetime import datetime, timedelta

from . import protocol
from .residence import public_home
from .model import ModelError, PROPERTIES, RuleAdapter
from .planner import validate_request
from .state import preferences, propose_memory, task_constraints, TRANSITIONS, STATUS_LABELS
from .weather import WeatherError
from .feedback import validate_feedback, reassess, LABELS as FEEDBACK_LABELS

MAX_CALLS = 5
MAX_SECONDS = 210


def brief(plan):
    keys = ("id", "status", "summary", "request", "best", "latest_start", "weather", "warnings", "evaluated_at", "method_detail")
    return {k: plan[k] for k in keys if k in plan}


class RuleLoop:
    name = "规则体验 · 未调用大模型"

    def decide(self, context):
        results = context["tool_results"]
        if results:
            last = results[-1]
            plans = last["output"].get("plans", [])
            if (last["tool"] == "evaluate_laundry" and plans and plans[0]["status"] == "insufficient"
                    and any(w in context["message"] for w in ("比较", "其他", "改天", "安排"))):
                return protocol.action("compare_days")
            a = protocol.action("answer")
            a["message"] = ("规则模式已完成本轮工具执行。" + ("\n" + plans[0]["summary"] if plans else "\n" + str(last["output"].get("message", "请查看任务面板。"))))
            a["evidence_ids"] = [p["id"] for p in plans + last["output"].get("reviews", [])]
            return a
        msg = context["message"]
        if not any(w in msg for w in ("如果", "假如", "是否", "了吗", "？", "?")):
            for phrases, status in ((('取消任务', '不洗了', '取消这次'), 'cancelled'),
                                    (('已经开始洗', '我开始洗了'), 'washing'),
                                    (('已晾好', '已经晾出', '晾好了'), 'hanging'),
                                    (('已收回', '收回来了'), 'completed')):
                if any(p in msg for p in phrases):
                    return protocol.action('propose_status', status=status)
            if '记住' in msg and '烘干机' in msg:
                return protocol.action('propose_memory', memory_key='has_dryer', memory_value='no' if '没有' in msg else 'yes')
        if context["task"]["status"] in ("washing", "hanging"):
            # Rules only offer a proposal for a narrow, unambiguous actual report.
            if any(w in msg for w in ("如果", "假如", "会不会", "怎么办", "？", "?")):
                return protocol.action("assess_progress")
            for phrase, kind in (("还有点潮", "damp"), ("还没干", "damp"), ("仍然很湿", "wet"), ("正在下雨", "rain"), ("已经干透", "dry")):
                if phrase in msg:
                    return protocol.action("propose_feedback", feedback=kind)
            return protocol.action("assess_progress")
        if context["task"]["status"] in ("completed", "cancelled"):
            a = protocol.action("answer")
            a["message"] = "当前进度：" + STATUS_LABELS[context["task"]["status"]] + "。可以在本次任务中记录后续进度；新一轮洗晒请新建对话。当前不会自动监测或提醒。"
            return a
        if "比较" in msg:
            return protocol.action("compare_days")
        if "安排" in msg and not any(w in msg for w in ("点", "明天", "今天", "被子", "被套", "衣服")):
            return protocol.action("evaluate_laundry")
        old = RuleAdapter().decide(context)
        a = protocol.action(old["tool"], **old["arguments"])
        a["message"] = old["message"]
        return a


class AgentRun:
    def __init__(self, app, session, request, message, adapter, progress=None):
        self.app, self.session = app, session
        self.home = app.home_for(session)
        self.now = lambda: app.now_for(self.home)
        self.request = dict(request)
        self.message, self.adapter = message, adapter
        self.progress = progress or (lambda text, trace: None)
        self.results, self.trace, self.plans = [], [], []
        self.reviews = []
        self.seen = set()
        self.started = time.monotonic()
        self.calls = 0

    def add_plan(self, args):
        task = self.session["task"]
        if task["status"] not in ("draft", "planned"):
            raise ValueError("此任务已开始执行或结束，不能重新安排一次洗涤；请记录实际进度或新建任务")
        args = dict(args)
        deadline = task.get("deadline")
        if deadline:
            limit = datetime.fromisoformat(deadline).astimezone(self.now().tzinfo)
            if args["date"] > limit.date().isoformat():
                raise ValueError("候选日期晚于本次完成期限")
            if args["date"] == limit.date().isoformat():
                args["available_end"] = min(args["available_end"], limit.strftime("%H:%M"))
        for previous in self.plans:
            if previous["request"] == args and previous["task_revision"] == task["revision"]:
                return previous
        plan = self.app.evaluate(args, home=self.home)
        plan["id"] = "P-" + uuid.uuid4().hex[:8]
        plan["task_revision"] = task["revision"]
        plan["profile_snapshot"] = self.app.store.profile()
        self.plans.append(plan)
        return plan

    def dispatch(self, tool, raw):
        args = {k: v for k, v in raw.items() if v is not None}
        allowed = {"read_profile": set(), "compare_days": set(),
                   "evaluate_laundry": set(PROPERTIES), "update_task": {"goal", "deadline"},
                   "propose_memory": {"memory_key", "memory_value"}, "propose_status": {"status"}, "assess_progress": set(),
                   "propose_feedback": {"feedback", "occurred_at", "can_handle", "available_until"}}
        if set(args) - allowed[tool]:
            raise ValueError("工具包含无关参数，请只提交该工具需要的字段")
        if tool == "assess_progress":
            review = reassess(self.app, self.session)
            self.reviews.append(review)
            return {"reviews": [review], "message": review["summary"] + " " + review["reason"]}
        if tool == "propose_feedback":
            fact = validate_feedback(self.session["task"], args, self.now())
            p = {"id": str(uuid.uuid4()), "kind": "feedback", "feedback_data": fact,
                 "label": FEEDBACK_LABELS[fact["feedback"]] + " · " + fact["occurred_at"],
                 "created_revision": self.session["task"]["revision"]}
            self.session["pending_changes"] = [x for x in self.session["pending_changes"] if x["kind"] != "feedback"][-7:] + [p]
            return {"message": "反馈待你在页面确认；确认后会记录实际情况并重新评估。", "proposal": p}
        if tool == "read_profile":
            return {"home": public_home(self.home), "confirmed_preferences": self.app.store.profile()}
        if tool == "update_task":
            if self.session["task"]["status"] not in ("draft", "planned"):
                raise ValueError("任务已经开始或结束，不能改写原始目标；请记录实际进度或新建任务")
            candidate = copy.deepcopy(self.session["task"])
            task_constraints(candidate, args.get("goal"), args.get("deadline"), self.now())
            candidate["accepted_plan"] = None
            if candidate["status"] == "planned":
                candidate["status"] = "draft"
            self.session["task"] = candidate
            self.session["candidates"] = []
            self.session["last_plan"] = None
            self.plans = []
            return {"task": candidate, "message": "已更新本次约束；旧候选失效，未记为长期偏好。"}
        if tool == "propose_memory":
            p = propose_memory(self.session, args.get("memory_key"), raw["memory_value"],
                               self.home, self.app.store.profile())
            return {"message": "偏好变更待页面确认，尚未写入长期记忆。", "proposal": p}
        if tool == "propose_status":
            status = args.get("status")
            if status not in TRANSITIONS.get(self.session["task"]["status"], set()):
                raise ValueError("该进度与当前状态不符")
            p = {"id": str(uuid.uuid4()), "kind": "status", "status": status,
                 "label": STATUS_LABELS[status], "created_revision": self.session["task"]["revision"]}
            self.session["pending_changes"] = [x for x in self.session["pending_changes"] if x["kind"] != "status"] + [p]
            return {"message": "请在任务面板确认实际进度；尚未变更。", "proposal": p}
        if tool == "evaluate_laundry":
            proposed = validate_request(dict(self.request, **args), self.home, self.now())
            p = self.add_plan(proposed)
            self.request = proposed
            return {"plans": [brief(p)]}
        # Compare a bounded horizon. Never silently change user's current form or adopt a plan.
        prefs = preferences(self.home, self.app.store.profile())
        start = max(datetime.fromisoformat(self.request["date"]).date(), self.now().date())
        end = self.now().date() + timedelta(days=6)
        if self.request["weather_mode"] != "live":
            end = start + timedelta(days=6)
        if self.session["task"].get("deadline"):
            end = min(end, datetime.fromisoformat(self.session["task"]["deadline"]).astimezone(self.now().tzinfo).date())
        compared, errors = [], []
        day = start
        while day <= end and len(compared) + len(errors) < 7:
            args = dict(self.request, date=day.isoformat())
            if day.isoformat() != self.request["date"]:
                prefix = "weekend" if day.weekday() >= 5 else "weekday"
                args.update(available_start=prefs[prefix + "_start"], available_end=prefs[prefix + "_end"], observation="unknown")
            try:
                p = self.add_plan(args)
                compared.append(brief(p))
            except ValueError as exc:
                errors.append({"date": day.isoformat(), "error": str(exc)})
            except WeatherError as exc:
                errors.append({"date": day.isoformat(), "error": str(exc)})
                break  # One outage must not become seven identical network retries.
            day += timedelta(days=1)
        preferred = prefs.get("prefer_weekends", "yes") == "yes"
        compared.sort(key=lambda p: (p["status"] != "possible",
                                     preferred and datetime.fromisoformat(p["request"]["date"]).weekday() < 5,
                                     p["request"]["date"]))
        order = {p["id"]: i for i, p in enumerate(compared)}
        self.plans.sort(key=lambda p: order.get(p["id"], len(order)))
        return {"plans": compared, "errors": errors,
                "message": "已比较所列日期，未采纳任何方案。其他日期使用已确认作息或标明的实验默认作息，现场观察未沿用。",
                "note": "合成情景的跨日比较不代表未来天气" if self.request["weather_mode"] != "live" else "仅比较7天预报范围；非阳台实测"}

    def context(self):
        last = self.session.get("last_plan")
        task_context = copy.deepcopy(self.session["task"])
        if task_context.get("accepted_plan"):
            task_context["accepted_plan"] = brief(task_context["accepted_plan"])
        if task_context.get("home_snapshot"):
            task_context["home_snapshot"] = public_home(task_context["home_snapshot"])
        task_context["events"] = task_context.get("events", [])[-8:]
        task_context["feedback"] = task_context.get("feedback", [])[-8:]
        return {"agent_loop": True, "now": self.now().isoformat(), "message": self.message,
                "home": public_home(self.home), "current_request": self.request, "task": task_context, "last_review": self.session.get("last_review"),
                "confirmed_preferences": self.app.store.profile(),
                "experimental_defaults": self.home["preferences"],
                "history": [{"role": m["role"], "text": m["text"]} for m in self.session["messages"][-8:]], "last_plan": brief(last) if last else None,
                "tool_results": self.results, "tools": protocol.TOOLS,
                "remaining_calls": MAX_CALLS - self.calls,
                "call_timeout": max(1, min(60, int(MAX_SECONDS - (time.monotonic() - self.started))))}

    def run(self):
        text, stop_reason = "", "completed"
        for step in range(MAX_CALLS):
            if time.monotonic() - self.started >= MAX_SECONDS:
                stop_reason = "达到本轮时间上限"
                break
            self.progress(f"第 {step + 1}/{MAX_CALLS} 次决策 · 正在检查目标与工具结果", self.trace)
            try:
                context = self.context()
                self.calls += 1
                action = protocol.validate(self.adapter.decide(context))
            except (ModelError, OSError) as exc:
                stop_reason = str(exc)
                break
            tool = action["tool"]
            if tool in ("answer", "ask_user"):
                valid_ids = {p["id"] for p in self.plans + self.reviews}
                if set(action["evidence_ids"]) - valid_ids or ((self.plans or self.reviews) and tool == "answer" and not action["evidence_ids"]):
                    stop_reason = "模型回复没有引用有效的本轮计算编号，已保留工具原始结论"
                    break
                text = action["message"]
                stop_reason = "waiting_for_user" if tool == "ask_user" else "completed"
                break
            if step == MAX_CALLS - 1:
                stop_reason = "达到5次决策上限，未继续执行工具"
                break
            signature = json.dumps([tool, action["arguments"]], sort_keys=True)
            if signature in self.seen:
                stop_reason = "检测到重复工具请求，已停止循环"
                break
            self.seen.add(signature)
            self.progress("正在执行：" + tool, self.trace)
            try:
                output = self.dispatch(tool, action["arguments"])
                status = "ok"
            except (ValueError, TypeError, WeatherError) as exc:
                output, status = {"error": str(exc), "message": "工具未完成，请说明失败或修正参数。"}, "error"
                if tool in ("evaluate_laundry", "compare_days") and not self.plans:
                    self.session["last_plan"], self.session["candidates"] = None, []
            entry = {"tool": tool, "arguments": action["arguments"], "output": output, "status": status}
            self.results.append(entry)
            desc = output.get("message") or (output.get("plans", [{}])[0].get("summary", "已完成") if output.get("plans") else "已读取")
            if status == "error":
                desc = output["error"]
            self.trace.append({"tool": tool, "result": desc, "status": status, "output": output})
        else:
            stop_reason = "达到5次决策上限"
        if not text:
            text = "本轮已停止：" + stop_reason + "。"
            if self.plans:
                text += "\n已完成的计算：" + self.plans[-1]["summary"]
            elif not self.reviews:
                text += "\n没有生成新的可用洗晒结论。"
        if self.reviews:
            if stop_reason not in ("completed", "waiting_for_user"):
                text += "\n已完成进度评估：" + self.reviews[-1]["summary"]
            text += "\n\n进度依据：" + "、".join(r["id"] for r in self.reviews)
        if self.plans:
            text += "\n\n计算依据：" + "、".join(p["id"] for p in self.plans) + "。时间为待校准估计，请检查实际干燥情况。"
            self.session["candidates"] = self.plans[-14:]
            chosen = next((p for p in self.plans if p["status"] == "possible"), self.plans[0])
            self.session["last_plan"] = chosen
        else:
            chosen = None
        self.session["request"] = self.request
        self.session["last_run"] = {"model_calls": self.calls, "stop_reason": stop_reason, "trace": self.trace}
        return text, chosen, self.trace
