"""Explicit task state and user-confirmed, inspectable household memory."""
import copy
import uuid
from datetime import datetime

from .planner import clock_minutes

MEMORY_LABELS = {
    "personal_notes": "我喜欢的生活方式",
    "has_dryer": "是否有烘干机", "prefer_weekends": "优先周末",
    "weekday_start": "工作日最早有空", "weekday_end": "工作日最晚收衣",
    "weekend_start": "周末最早有空", "weekend_end": "周末最晚收衣",
    "sleep_start": "开始睡眠", "sleep_end": "结束睡眠",
}
STATUS_LABELS = {"draft": "讨论中", "planned": "已确认计划", "washing": "已开始洗",
                 "hanging": "已晾出", "completed": "已收回", "cancelled": "已取消"}
TRANSITIONS = {"draft": {"washing", "hanging", "cancelled"},
               "planned": {"washing", "hanging", "cancelled"},
               "washing": {"hanging", "cancelled"}, "hanging": {"completed", "cancelled"},
               "completed": set(), "cancelled": set()}


def preferences(home, profile):
    prefs = copy.deepcopy(home["preferences"])
    for key, record in profile.items():
        if key in MEMORY_LABELS and key != "personal_notes":
            prefs[key] = record["value"]
    return prefs


def validate_memory(key, value, home, profile):
    if key not in MEMORY_LABELS:
        raise ValueError("不支持保存这一类偏好")
    if key == "personal_notes":
        if value is not None and (not isinstance(value, str) or not 1 <= len(value.strip()) <= 3000):
            raise ValueError("请填写 1—3000 字的个人偏好")
        return
    if value is not None and key in ("has_dryer", "prefer_weekends"):
        if value not in ("yes", "no"):
            raise ValueError("请使用 yes 或 no 表示是或否")
    elif value is not None:
        clock_minutes(value)
    proposed = copy.deepcopy(profile)
    if value is None:
        proposed.pop(key, None)
    else:
        proposed[key] = {"value": value}
    p = preferences(home, proposed)
    for prefix in ("weekday", "weekend"):
        if clock_minutes(p[prefix + "_start"]) >= clock_minutes(p[prefix + "_end"]):
            raise ValueError("有空的开始时间必须早于结束时间")
    if clock_minutes(p["sleep_end"]) >= clock_minutes(p["sleep_start"]):
        raise ValueError("本版支持夜间睡眠，例如 23:00—08:00")


def task_constraints(task, goal, deadline, now):
    if task["status"] in ("completed", "cancelled"):
        raise ValueError("这个任务已经结束。请点击新建对话开始另一件事")
    if goal is not None:
        if not isinstance(goal, str) or len(goal) > 300:
            raise ValueError("任务目标最多 300 字")
        task["goal"] = goal
    if deadline is not None:
        if deadline == "":
            task["deadline"] = None
        else:
            dt = datetime.fromisoformat(deadline)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=now.tzinfo)
            dt = dt.astimezone(now.tzinfo)
            if dt <= now:
                raise ValueError("需要完成的时间必须在现在之后")
            task["deadline"] = dt.isoformat()
    task["revision"] += 1


def transition(task, status, now):
    if status not in TRANSITIONS.get(task["status"], set()):
        raise ValueError("当前进度不能这样变更，请按实际进度操作")
    task["status"] = status
    task[status + "_at"] = now.isoformat()
    task["revision"] += 1
    task["events"].append({"status": status, "at": now.isoformat(), "source": "用户确认"})
    task["events"] = task["events"][-20:]
    if status in ("washing", "hanging"):
        task["schedule_note"] = "已记录实际进度；原计划时间仅供对照，尚未根据衣物实况重估干透时间。"
    if status == "cancelled":
        task["accepted_plan"] = None


def propose_memory(session, key, value, home, profile):
    validate_memory(key, value, home, profile)
    proposal = {"id": str(uuid.uuid4()), "kind": "memory", "key": key,
                "value": value, "expected": profile.get(key),
                "label": MEMORY_LABELS[key], "created_revision": session["task"]["revision"]}
    session["pending_changes"] = [p for p in session["pending_changes"] if p.get("key") != key][-7:] + [proposal]
    return proposal
