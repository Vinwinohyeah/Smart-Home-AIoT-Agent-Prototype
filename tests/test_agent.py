import copy
import json
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from unittest.mock import patch

from laundry.agent import AgentRun, RuleLoop
from laundry.model import ModelError
from laundry.protocol import action, validate
from laundry.server import App
from laundry.state import transition
from test_core import ARGS, NOW


class ScriptedModel:
    name = "测试模型（不联网）"

    def __init__(self, *steps):
        self.steps, self.contexts = list(steps), []

    def decide(self, context):
        self.contexts.append(copy.deepcopy(context))
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step(context) if callable(step) else copy.deepcopy(step)


def finish(context):
    a = action("answer")
    plans = [p for r in context["tool_results"] for p in r["output"].get("plans", [])]
    a["message"] = "已核对实际工具结果。"
    a["evidence_ids"] = [p["id"] for p in plans]
    return a


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = App(self.tmp.name)
        self.app.now = lambda: NOW
        self.session = self.app.store.get(None, dict(ARGS))

    def run_agent(self, model, args=None, message="帮我安排洗被套"):
        run = AgentRun(self.app, self.session, args or ARGS, message, model)
        text, plan, trace = run.run()
        return run, text, plan, trace

    def control(self, **data):
        self.app.store.save(self.session)
        result = self.app.control(dict(session_id=self.session["id"], revision=self.session["task"]["revision"], **data))
        self.session = result["session"]
        return result

    def test_model_observes_failure_then_compares_then_answers(self):
        model = ScriptedModel(action("evaluate_laundry", available_start="14:00"), action("compare_days"), finish)
        run, text, plan, trace = self.run_agent(model)
        self.assertEqual(len(model.contexts), 3)
        first = model.contexts[1]["tool_results"][0]["output"]["plans"][0]
        self.assertEqual(first["status"], "insufficient")
        self.assertIn("15:15", first["summary"])
        self.assertTrue(any(p["status"] == "possible" for p in self.session["candidates"]))
        self.assertEqual(self.session["request"]["available_start"], "14:00")
        self.assertEqual(self.session["task"]["status"], "draft")
        self.assertEqual([x["tool"] for x in trace], ["evaluate_laundry", "compare_days"])

    def test_deadline_excludes_late_candidates(self):
        model = ScriptedModel(action("update_task", deadline="2026-09-26T12:00", goal="中午要用"),
                              action("compare_days"), finish)
        self.run_agent(model)
        self.assertTrue(self.session["candidates"])
        self.assertTrue(all(p["request"]["date"] == "2026-09-26" for p in self.session["candidates"]))
        self.assertTrue(all(p["request"]["available_end"] <= "12:00" for p in self.session["candidates"]))
        self.assertFalse(any(p["best"] for p in self.session["candidates"]))

    def test_memory_proposal_does_not_write_until_confirmed(self):
        model = ScriptedModel(action("propose_memory", memory_key="has_dryer", memory_value="no"), finish)
        self.run_agent(model, message="记住我没有烘干机")
        self.assertEqual(self.app.store.profile(), {})
        pid = self.session["pending_changes"][0]["id"]
        self.control(operation="confirm", proposal_id=pid)
        self.assertEqual(App(self.tmp.name).store.profile()["has_dryer"]["value"], "no")
        self.assertEqual(self.app.store.get(None, ARGS)["task"]["status"], "draft")

    def test_memory_delete_and_conflicting_edit(self):
        self.control(operation="memory_save", key="has_dryer", value="yes", expected=None)
        with self.assertRaises(ValueError):
            self.control(operation="memory_save", key="has_dryer", value="no", expected=None)
        old = self.app.store.profile()["has_dryer"]
        self.control(operation="memory_delete", key="has_dryer", expected=old)
        self.assertEqual(self.app.store.profile(), {})

    def test_invalid_memory_never_persisted(self):
        with self.assertRaises(ValueError):
            self.control(operation="memory_save", key="weekday_start", value="25:00", expected=None)
        self.assertEqual(self.app.store.profile(), {})

    def test_adoption_status_and_restart(self):
        self.run_agent(ScriptedModel(action("evaluate_laundry"), finish))
        self.control(operation="adopt", plan_id=self.session["candidates"][0]["id"])
        self.assertEqual(self.session["task"]["status"], "planned")
        self.control(operation="status", status="washing")
        self.control(operation="status", status="hanging")
        self.control(operation="status", status="completed")
        saved = App(self.tmp.name).store.get(self.session["id"], {})
        self.assertEqual(saved["task"]["status"], "completed")
        self.assertEqual(len(saved["task"]["events"]), 4)

    def test_cancel_blocks_replanning_and_clears_proposals(self):
        self.control(operation="status", status="cancelled")
        run, text, plan, trace = self.run_agent(ScriptedModel(action("evaluate_laundry"), finish))
        self.assertIsNone(plan)
        self.assertEqual(trace[0]["status"], "error")
        self.assertIsNone(self.session["task"]["accepted_plan"])

    def test_impossible_transition_rejected(self):
        with self.assertRaises(ValueError):
            self.control(operation="status", status="completed")
        self.assertEqual(self.session["task"]["status"], "draft")

    def test_status_proposal_requires_confirmation(self):
        self.run_agent(ScriptedModel(action("propose_status", status="washing"), finish))
        self.assertEqual(self.session["task"]["status"], "draft")
        self.control(operation="confirm", proposal_id=self.session["pending_changes"][0]["id"])
        self.assertEqual(self.session["task"]["status"], "washing")

    def test_model_failure_preserves_completed_evidence(self):
        run, text, plan, trace = self.run_agent(ScriptedModel(action("evaluate_laundry"), ModelError("测试超时")))
        self.assertIn("测试超时", text)
        self.assertEqual(plan["status"], "possible")
        self.assertEqual(len(trace), 1)

    def test_duplicate_loop_stops(self):
        run, text, plan, trace = self.run_agent(ScriptedModel(action("read_profile"), action("read_profile")))
        self.assertIn("重复", text)
        self.assertEqual(len(trace), 1)

    def test_iteration_budget_does_not_execute_fifth_tool(self):
        model = ScriptedModel(*(action("update_task", goal=str(i)) for i in range(5)))
        run, text, plan, trace = self.run_agent(model)
        self.assertEqual(run.calls, 5)
        self.assertEqual(len(trace), 4)
        self.assertIn("上限", text)

    def test_unknown_tool_and_false_evidence_fail_closed(self):
        bad = action("shell")
        with self.assertRaises(ModelError):
            validate(bad)
        a = action("answer")
        a["message"], a["evidence_ids"] = "瞎编时间", ["P-fake"]
        run, text, plan, trace = self.run_agent(ScriptedModel(action("evaluate_laundry"), a))
        self.assertNotIn("瞎编时间", text)
        self.assertIn("编号", text)

    def test_bad_tool_args_return_to_model_without_write(self):
        model = ScriptedModel(action("propose_memory", memory_key="password", memory_value="x"), finish)
        self.run_agent(model)
        self.assertEqual(model.contexts[1]["tool_results"][0]["status"], "error")
        self.assertEqual(self.session["pending_changes"], [])

    def test_profile_change_invalidates_candidate(self):
        self.run_agent(ScriptedModel(action("evaluate_laundry"), finish))
        pid = self.session["candidates"][0]["id"]
        self.app.store.set_memory("has_dryer", "no", NOW.isoformat())
        with self.assertRaises(ValueError):
            self.control(operation="adopt", plan_id=pid)

    def test_expired_live_plan_cannot_be_adopted(self):
        self.run_agent(ScriptedModel(action("evaluate_laundry"), finish))
        p = self.session["candidates"][0]
        p["weather"].update(mode="live", fetched_at=(NOW - timedelta(hours=1)).isoformat())
        with self.assertRaises(ValueError):
            self.control(operation="adopt", plan_id=p["id"])

    def test_old_session_migrates_without_losing_messages(self):
        old = {"id": self.session["id"], "request": ARGS, "messages": [{"role": "user", "text": "旧消息"}], "last_plan": None}
        self.app.store.save(old)
        migrated = self.app.store.get(old["id"], {})
        self.assertEqual(migrated["messages"][0]["text"], "旧消息")
        self.assertEqual(migrated["task"]["status"], "draft")

    def test_job_integration_persists_loop_and_evidence(self):
        self.app.model = ScriptedModel(action("evaluate_laundry"), finish)
        self.app.jobs["test"] = {"status": "running"}
        self.app.run_job("test", self.session, {"request": ARGS, "message": "帮我安排", "provider": "codex"}, "chat")
        job = self.app.jobs["test"]
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["session"]["last_run"]["model_calls"], 2)
        self.assertEqual(len(job["session"]["messages"]), 2)

    def test_rules_are_explicit_and_also_receive_tool_output(self):
        run, text, plan, trace = self.run_agent(RuleLoop(), dict(ARGS, available_start="14:00"), "帮我安排")
        self.assertEqual(run.calls, 3)
        self.assertIn("规则模式", text)
        self.assertEqual(len(trace), 2)

    def test_temp_constraint_does_not_change_long_term_memory(self):
        self.run_agent(ScriptedModel(action("update_task", goal="今天临时加班"), finish))
        self.assertEqual(self.app.store.profile(), {})
        self.assertEqual(self.session["task"]["goal"], "今天临时加班")

    def test_confirmed_sleep_is_used_by_planner(self):
        self.control(operation="memory_save", key="sleep_end", value="17:00", expected=None)
        p = self.app.evaluate(ARGS)
        self.assertEqual(p["status"], "insufficient")

    def test_dismiss_memory_proposal_does_not_save(self):
        self.run_agent(ScriptedModel(action("propose_memory", memory_key="has_dryer", memory_value="yes"), finish))
        self.control(operation="dismiss", proposal_id=self.session["pending_changes"][0]["id"])
        self.assertEqual(self.app.store.profile(), {})
        self.assertEqual(self.session["pending_changes"], [])


if __name__ == "__main__":
    unittest.main()
