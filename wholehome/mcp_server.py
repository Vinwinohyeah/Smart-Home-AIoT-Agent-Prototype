"""Actual MCP stdio service, shared by the demo agent and other MCP clients."""
import os
from pathlib import Path
from mcp.server.fastmcp import FastMCP
from .simulator import Simulator, search_knowledge
from .automation import AutomationStore

mcp = FastMCP("晴间全屋模拟设备")
sim = Simulator(Path(os.environ.get("WHOLEHOME_DB", Path(__file__).parent.parent / "runtime/wholehome.sqlite3")),
                user_id=os.environ.get("WHOLEHOME_USER_ID", "default"))
automations = AutomationStore(sim)


@mcp.tool()
def get_home_state() -> dict:
    """读取全屋共享模拟设备，以及服务端已选定成员的偏好、位置与个人模式。身份不能由工具参数切换。"""
    s = sim.snapshot()
    return {**{k: s[k] for k in ("simulated", "minutes", "profile", "rooms", "user_room", "location_source", "user_id", "member")},
            "automations": automations.overview(compact=True)}


@mcp.tool()
def search_device_knowledge(query: str) -> list[dict]:
    """检索本地模拟设备规则，返回带来源、版本与段落的知识供回答引用。"""
    return search_knowledge(query)


@mcp.tool()
def set_climate(command_id: str, changes: list[dict]) -> dict:
    """原子调整模拟房间环境和灯光。changes=[{room:living|bedroom|study|guest,settings:{ac_on:bool,fan_on:bool,dehumidifier_on:bool,humidifier_on:bool,target_temperature:20..28,target_humidity:30..65,light_on:bool,brightness:1..100,color_temperature:2700..6500}}]。只填需修改的属性。返回关联命令ID的模拟属性回读。"""
    return sim.apply(command_id, changes)


@mcp.tool()
def manage_automation(request_id: str, operation: str, mode_name: str | None = None,
                      rooms: list[str] | None = None, parameters: dict | None = None,
                      trigger: dict | None = None, changes: list[dict] | None = None,
                      task_id: str | None = None) -> dict:
    """通用模式及定时/条件任务。operation=list/upsert_mode/resume_mode/save_current_mode/apply_mode/create_task/cancel_task/run_task_now。run_task_now仅用于用户明确提前测试的一次性定时任务，执行后原时刻不重复。模式名须以模式结尾。upsert_mode只存已填parameters并逐项询问，绝不立即控制；save_current_mode保存选定rooms当前状态。create_task的trigger.kind=delay/at/condition，delay_seconds或at_local悉尼时间，repeat=once/daily，conditions=[{room,field:temperature|humidity,operator:<=|>=,value}]，hold_seconds默认2，expires_seconds默认86400。changes为将来设备动作；指定mode_name则预约模式配置快照，不能同时有changes。"""
    return automations.manage(request_id, operation, name=mode_name, rooms=rooms, values=parameters,
                              trigger=trigger, changes=changes, task_id=task_id)


if __name__ == "__main__":
    mcp.run(transport="stdio")
