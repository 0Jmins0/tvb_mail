#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
token_file="$PWD/.tools/cloudflared.token"
if [ ! -s "$token_file" ]; then
  printf '缺少 Tunnel 令牌文件：%s\n' "$token_file" >&2
  exit 1
fi
interface="${TVB_TUNNEL_INTERFACE:-en0}"
local_ip="$(ifconfig "$interface" | awk '$1 == "inet" { print $2; exit }')"
if [ -z "$local_ip" ]; then
  printf '无法获取网卡 %s 的 IPv4 地址；请设置 TVB_TUNNEL_INTERFACE。\n' "$interface" >&2
  exit 1
fi
# Clash 的全局代理会把 Tunnel 域名解析到 198.18.0.0/15 假地址。
# 绑定物理网卡并使用 Cloudflare 公布的真实 Edge 地址，避免该路径。
exec "$PWD/.tools/cloudflared" tunnel \
  --edge-bind-address "$local_ip" \
  --edge 198.41.192.7:7844 --edge 198.41.200.13:7844 \
  --protocol http2 --no-autoupdate run --token-file "$token_file"
