"""Idempotent local server bootstrap used by the macOS app; no shell commands."""
import fcntl
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, ProxyHandler

ROOT = Path(__file__).resolve().parents[1]
URL = "http://127.0.0.1:8765"


def probe(base=URL):
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(base + "/api/health", timeout=2) as r:
            data = json.loads(r.read(4096))
        return data.get("service") == "qingjian" and data.get("project") == str(ROOT)
    except HTTPError as exc:
        if exc.code != 404:
            return False
        # Compatibility with an already running 2.0-preview server before this launcher.
        try:
            with opener.open(base + "/api/bootstrap", timeout=12) as r:
                data = json.loads(r.read(300000))
            return data.get("home", {}).get("id") == "sydney-public-01" and data.get("version") in ("1.0.0", "2.0-preview")
        except (OSError, ValueError):
            return False
    except (OSError, ValueError):
        return False


def port_busy():
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", 8765)) == 0


def ensure_server():
    runtime = ROOT / "runtime"
    runtime.mkdir(exist_ok=True)
    # Serialize concurrent launches, including repeated Finder / Dock clicks.
    with (runtime / "desktop-launch.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if probe():
            return {"url": URL, "started": False}
        if port_busy():
            raise RuntimeError("8765 端口被其他程序占用。请先关闭占用该端口的程序，再打开晴间。")
        python = ROOT / ".venv/bin/python"
        if not python.exists():
            python = Path(sys.executable)
        logfile = runtime / "desktop-server.log"
        if logfile.exists() and logfile.stat().st_size > 2_000_000:
            logfile.replace(runtime / "desktop-server.previous.log")
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONPYCACHEPREFIX"] = str(runtime / "pycache")
        with logfile.open("ab") as log:
            proc = subprocess.Popen([str(python), str(ROOT / "run.py"), "--port", "8765"],
                                    cwd=str(ROOT), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                    env=env, start_new_session=True)
        for _ in range(60):
            if probe():
                return {"url": URL, "started": True}
            if proc.poll() is not None:
                raise RuntimeError("本机服务未能启动。可查看 AI智能体/runtime/desktop-server.log。")
            time.sleep(0.25)
        raise RuntimeError("本机服务启动超时。稍后点击菜单“重新连接”；日志位于 runtime/desktop-server.log。")


if __name__ == "__main__":
    try:
        print(json.dumps(ensure_server(), ensure_ascii=False))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        sys.exit(1)
