#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
umask 077
trap 'printf "\n按回车关闭此窗口……"; read -r _unused' EXIT
PYTHON_BIN=''
for candidate in python3 /opt/anaconda3/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
    PYTHON_BIN="$candidate"
    break
  fi
done
if [ -z "$PYTHON_BIN" ]; then
  printf '请先从 https://www.python.org/downloads/macos/ 安装 Python 3.10 或更新版本。\n'
  exit 1
fi
if [ -z "${HTTPS_PROXY:-}" ] && command -v nc >/dev/null 2>&1 && nc -G 1 -z 127.0.0.1 7890 >/dev/null 2>&1; then
  export HTTPS_PROXY='http://127.0.0.1:7890'
  export HTTP_PROXY="$HTTPS_PROXY"
  printf '已使用本机代理 127.0.0.1:7890 下载依赖。\n'
fi
export PLAYWRIGHT_BROWSERS_PATH="$PWD/.playwright-browsers"
# 从本机终端启动时，人工验证会话显示为可直接操作的浏览器窗口。
export TVB_HUMAN_HEADLESS="${TVB_HUMAN_HEADLESS:-0}"
if [ ! -x .venv/bin/python ]; then
  "$PYTHON_BIN" -m venv .venv
fi
if ! .venv/bin/python -c 'import playwright.sync_api' >/dev/null 2>&1; then
  printf '首次启动：正在安装浏览器自动化组件……\n'
  .venv/bin/python -m pip install -r requirements.txt
fi
.venv/bin/python -m playwright install --no-shell chromium
.venv/bin/python app.py "$@"
