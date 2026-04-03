#!/usr/bin/env bash
set -euo pipefail

PORT="${1:-8000}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

bash "$SCRIPT_DIR/kill_server.sh" "$PORT"
sleep 2
bash "$SCRIPT_DIR/start_server.sh" "$PORT"
