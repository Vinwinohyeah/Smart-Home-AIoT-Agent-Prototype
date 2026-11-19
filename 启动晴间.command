#!/bin/bash
set -e
cd -- "$(dirname -- "$0")"
echo "打开浏览器访问 http://127.0.0.1:8765；按 Ctrl+C 停止。"
if [ -x .venv/bin/python ]; then
  exec .venv/bin/python run.py
else
  exec python3 run.py
fi
