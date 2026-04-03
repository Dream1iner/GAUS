#!/usr/bin/env bash
set -euo pipefail

PORT="${1:-8000}"
cd "$(dirname "$0")/.." || exit 1

PYTHON="${VIRTUAL_ENV:-venv}/bin/python3"
if [ ! -x "$PYTHON" ]; then
    echo "Error: Python not found at $PYTHON" >&2
    exit 1
fi

LOG_DIR="logs"
mkdir -p "$LOG_DIR"

nohup "$PYTHON" run_web.py --port "$PORT" > "$LOG_DIR/web_server.log" 2>&1 &
echo "Server started in background (PID: $!, port: $PORT, log: $LOG_DIR/web_server.log)"
