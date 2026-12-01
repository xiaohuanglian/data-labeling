#!/bin/bash
set -e
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "请先安装 Python 3，再运行此脚本。"
  exit 1
fi

venv=".venv"
if [ ! -x "$venv/bin/python" ]; then
  python3 -m venv "$venv"
fi
if [ ! -f "$venv/.dependencies-installed" ] || [ requirements.txt -nt "$venv/.dependencies-installed" ]; then
  "$venv/bin/python" -m pip install -r requirements.txt
  touch "$venv/.dependencies-installed"
fi
exec "$venv/bin/python" app.py "$@"
