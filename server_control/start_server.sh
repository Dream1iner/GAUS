#!/usr/bin/env bash
set -euo pipefail

PORT="${1:-8000}"
cd "$(dirname "$0")/.." || exit 1

PYTHON="${VIRTUAL_ENV:-venv}/bin/python3"
if [ ! -x "$PYTHON" ]; then
    echo "Error: Python not found at $PYTHON" >&2
    exit 1
fi

"$PYTHON" run_web.py --port "$PORT"
