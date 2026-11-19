"""Install the optional local speaker worker in an isolated environment."""
from pathlib import Path
import subprocess
import sys
import venv

root = Path(__file__).resolve().parent.parent
environment = root / ".venv-speaker"
venv.create(environment, with_pip=True)
python = environment / "bin/python"
requirements = root / "wholehome/requirements-speaker.lock"
if not requirements.exists():
    requirements = root / "wholehome/requirements-speaker.txt"
subprocess.run([str(python), "-m", "pip", "install", "--disable-pip-version-check", "-r",
                str(requirements)], check=True)
print("本地声纹依赖已就绪。在页面点击“准备声纹模型”下载公开模型；声音不上传。")
