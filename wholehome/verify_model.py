"""Opt-in subscription-backed integration checks; no real devices or audio."""
import argparse
import asyncio
import json
import tempfile
import uuid
from pathlib import Path
from .agent import Agent
from .simulator import Simulator


async def verify(extended_only=False):
    report = []
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        sim = Simulator(root / "home.sqlite3")
        agent = Agent(sim.path, root)
        cases = [
            ("主卧灯光太冷了，帮我温馨一点", lambda s: s["rooms"]["bedroom"]["light_on"] and s["rooms"]["bedroom"]["color_temperature"] <= 3200 and not s["rooms"]["living"]["light_on"]),
            ("书桌太暗了", lambda s: s["rooms"]["study"]["desk_light_on"] and s["rooms"]["study"]["desk_brightness"] >= 80 and not s["rooms"]["study"]["light_on"]),
            ("打开客厅空调，调到20度", lambda s: s["rooms"]["living"]["ac_on"] and s["rooms"]["living"]["target_temperature"] == 20 and not s["rooms"]["living"]["dehumidifier_on"]),
            ("打开客厅空调", lambda s: s["rooms"]["living"]["ac_on"] and s["rooms"]["living"]["target_temperature"] == 25 and not s["rooms"]["living"]["dehumidifier_on"]),
            ("我觉得书房有点冷，灯光也比较暗，你帮我调整一下", lambda s: s["rooms"]["study"]["light_on"] and not s["rooms"]["study"]["ac_on"] and not s["rooms"]["living"]["light_on"]),
            ("我觉得全屋有点闷热，帮我调舒服一点", lambda s: all(r["ac_on"] and r["ventilation_on"] for r in s["rooms"].values())),
        ]
        if extended_only:
            cases = cases[-2:]
        for message, check in cases:
            sim.reset("cold" if "有点冷" in message else "hot")
            print("测试：" + message, flush=True)
            try:
                result = await agent.run(message, "living", "codex", lambda trace: None, str(uuid.uuid4()))
                passed = check(sim.snapshot(False))
                item = {"message": message, "passed": passed, **result}
            except Exception as exc:
                item = {"message": message, "passed": False, "error": str(exc)}
            report.append(item)
            print("通过" if item["passed"] else "失败", flush=True)
    output = Path(__file__).parent.parent / "runtime/wholehome-model-verification.json"
    previous = json.loads(output.read_text()) if extended_only and output.exists() else []
    messages = {x["message"] for x in report}
    output.write_text(json.dumps([x for x in previous if x["message"] not in messages] + report, ensure_ascii=False, indent=2))
    print(f"{sum(x['passed'] for x in report)}/{len(report)} 通过；记录：{output}")
    return all(x["passed"] for x in report)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="消耗已登录Codex订阅额度的真实模型集成检查，不是语音验收。")
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--extended-only", action="store_true")
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(verify(args.extended_only)) else 1)
