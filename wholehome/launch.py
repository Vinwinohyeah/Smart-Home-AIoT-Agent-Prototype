"""Double-click entry point for the local demonstration."""
import json
import subprocess
import time
import urllib.request
from pathlib import Path

root = Path(__file__).resolve().parent.parent
python = root / ".venv-home/bin/python"
url = "http://127.0.0.1:8877"


def ready():
    try:
        with urllib.request.urlopen(url + "/api/bootstrap", timeout=2) as response:
            data = json.load(response)
            return data.get("state", {}).get("simulated") is True and "token" in data
    except Exception:
        return False


if not python.is_file():
    raise SystemExit("缺少独立虚拟环境，请按 wholehome/README.md 安装依赖。")
if not ready():
    runtime = root / "runtime"
    runtime.mkdir(exist_ok=True)
    with (runtime / "wholehome-server.log").open("a") as log:
        subprocess.Popen([str(python), "-m", "wholehome.server"], cwd=root, stdout=log, stderr=log, start_new_session=True)
    for _ in range(40):
        if ready():
            break
        time.sleep(.25)
    else:
        raise SystemExit("启动失败，请检查 runtime/wholehome-server.log 或8877端口占用。")
subprocess.run(["/usr/bin/open", url], check=True)
print("小方已打开。声纹录入与指令监听分别开启；需要控制设备时，点击开始指令监听，再说：小方，我在客厅，有点闷热。")
