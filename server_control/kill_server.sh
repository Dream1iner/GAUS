#!/usr/bin/env bash
set -euo pipefail

PORT="${1:-8000}"

PID=$(lsof -ti:"$PORT" 2>/dev/null || true)
if [ -n "$PID" ]; then
    kill "$PID" 2>/dev/null || true
    sleep 2
    # Escalate to SIGKILL only if still running
    if kill -0 "$PID" 2>/dev/null; then
        kill -9 "$PID" 2>/dev/null || true
    fi
    echo "Server killed (PID: $PID, port: $PORT)"
else
    echo "No server running on port $PORT"
fi
