#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")/.."
exec vercel --global-config "$PWD/.vercel-cli" "$@"
