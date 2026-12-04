#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
link_file="$PWD/data/current-dashboard.url"
if [ ! -s "$link_file" ]; then
  printf '本机服务未启动；请先运行 start.command。\n' >&2
  exit 1
fi
open "$(cat "$link_file")"
