#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
link_file="$PWD/data/current-dashboard.url"
if [ ! -s "$link_file" ]; then
  printf '本机服务未启动；请先运行 start.command。\n' >&2
  exit 1
fi
dashboard_link=$(cat "$link_file")
dashboard_link=${dashboard_link%%#*}
if open "$dashboard_link" >/dev/null 2>&1; then
  exit 0
fi
for browser in 'Google Chrome' Safari; do
  if open -a "$browser" "$dashboard_link" >/dev/null 2>&1; then
    exit 0
  fi
done
printf '无法自动打开浏览器，请手动访问 %s\n' "$dashboard_link" >&2
exit 1
