"""Opt-in real-model validation; temporary device database, no audio playback."""
import argparse
import asyncio
import json
import tempfile
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from .agent import Agent
from .automation import AutomationStore, ZONE
from .simulator import Simulator


async def main():
    reports = []
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        async def case(label, test):
            print("测试：" + label, flush=True)
            case_root = root / str(uuid.uuid4())
            sim = Simulator(case_root / "home.sqlite3")
            store = AutomationStore(sim)
            agent = Agent(sim.path, case_root)
            runs = []
            async def ask(message, room="living", followup=None):
                result = await agent.run(message, room, "codex", lambda trace: None, str(uuid.uuid4()), [], followup)
                runs.append({"message": message, **result})
                return result
            try:
                await test(sim, store, ask)
                report = {"case": label, "passed": True, "runs": runs}
            except Exception as exc:
                report = {"case": label, "passed": False, "error": str(exc), "runs": runs}
            reports.append(report)
            print("通过" if report["passed"] else "失败：" + report["error"], flush=True)

        async def delay(sim, store, ask):
            sim.apply("before", [{"room": "living", "settings": {"light_on": True}}])
            before = time.time()
            await ask("30分钟后关闭客厅灯光")
            tasks = store.overview()["tasks"]
            assert len(tasks) == 1, "没有建立唯一任务"
            assert tasks[0]["trigger"] == "delay" and 1790 <= tasks[0]["due_at"] - before <= 1850
            assert sim.snapshot(False)["rooms"]["living"]["light_on"], "预约被提前执行"

        async def condition(sim, store, ask):
            sim.apply("before", [{"room": "bedroom", "settings": {"ac_on": True, "dehumidifier_on": True}}])
            await ask("主卧温度降到25度并且湿度降到45%后，关闭主卧空调和除湿机")
            t = store.overview()["tasks"][0]
            assert len(t["conditions"]) == 2 and t["trigger"] == "condition"
            values = t["action"]["changes"][0]["settings"]
            assert values.get("ac_on") is False and values.get("dehumidifier_on") is False
            assert sim.snapshot(False)["rooms"]["bedroom"]["ac_on"], "条件任务被立即执行"

        async def wizard(sim, store, ask):
            sim.location("study")
            await ask("我需要设置一个工作模式，温度25度，湿度40%，灯光明亮用白光，通风良好", "study")
            m = store.overview()["modes"][0]
            assert m["name"] == "工作模式" and m["rooms"] == ["study"]
            v = m["configs"]["study"]
            assert v["target_temperature"] == 25 and v["target_humidity"] == 40
            assert v["brightness"] >= 80 and v["color_temperature"] >= 4500 and v["ventilation_level"] == 2
            assert v["fan_on"] is None and not sim.snapshot(False)["rooms"]["study"]["ac_on"]
            await ask("风扇关闭", "study", "工作模式")
            m = store.overview()["modes"][0]
            assert m["configs"]["study"]["fan_on"] is False and m["status"] == "ready"

        async def partial(sim, store, ask):
            sim.location("study")
            sim.apply("before", [{"room": "study", "settings": {"light_on": True, "brightness": 55}}])
            await ask("我要设定一个阅读模式，书房温度24度", "study")
            store.pause_wizard()
            m = store.overview()["modes"][0]
            assert m["configs"]["study"]["target_humidity"] is None
            await ask("进入阅读模式", "study")
            r = sim.snapshot(False)["rooms"]["study"]
            assert r["target_temperature"] == 24 and r["light_on"] and r["brightness"] == 55

        async def capture(sim, store, ask):
            await ask("将当前全屋状态保存为放松模式")
            modes = store.overview()["modes"]
            assert modes[0]["name"] == "放松模式" and len(modes[0]["rooms"]) == 4
            await ask("30分钟后全屋进入放松模式")
            t = store.overview()["tasks"][0]
            assert t["action"]["mode_name"] == "放松模式" and t["action"]["version"] == modes[0]["version"]

        async def sleep(sim, store, ask):
            r = await ask("全屋进入睡眠模式")
            assert not store.overview()["modes"], "首次参考方案不能自动当作用户保存的模式"
            rooms = sim.snapshot(False)["rooms"]
            assert all(not room["light_on"] and not room["fan_on"] for room in rooms.values())
            assert rooms["bedroom"]["target_temperature"] == 24
            assert any(x.get("result", {}).get("follow_up") for x in r["results"] if isinstance(x.get("result"), dict))

        async def at_time(sim, store, ask):
            await ask("明天晚上10点全屋进入睡眠模式")
            t = store.overview()["tasks"][0]
            due = datetime.fromtimestamp(t["due_at"], ZONE)
            assert due.hour == 22 and due.date() == (datetime.now(ZONE) + timedelta(days=1)).date()
            assert t["repeat"] == "once" and t["action"]["kind"] == "sleep_preset"
            assert not sim.snapshot(False)["rooms"]["bedroom"]["ac_on"], "预约睡眠模式被提前执行"

        for label, test in [("延时关灯不立即执行", delay), ("温湿度AND条件关闭指定设备", condition),
                            ("完整创建模式与无唤醒词补充回答", wizard), ("任意名称的部分模式只改已填参数", partial),
                            ("保存全屋当前状态并预约固定版本", capture), ("首次睡眠参考方案询问修改", sleep),
                            ("悉尼当地明晚22点一次任务", at_time)]:
            await case(label, test)
    output = Path(__file__).parent.parent / "runtime/wholehome-automation-verification.json"
    output.write_text(json.dumps(reports, ensure_ascii=False, indent=2))
    print(f"{sum(r['passed'] for r in reports)}/{len(reports)} 通过；记录：{output}")
    return all(r["passed"] for r in reports)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True)
    parser.parse_args()
    raise SystemExit(0 if asyncio.run(main()) else 1)
