#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
export TVB_HUMAN_HEADLESS=0
exec ./start.command --port 64198 --human-port 8766 --human-origin https://tvbmail.vercel.app
