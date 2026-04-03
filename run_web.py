#!/usr/bin/env python3
"""
GAUS Web UI — Uvicorn Launcher

Starts the FastAPI development server for the GAUS web dashboard.

Usage:
    python run_web.py
    python run_web.py --port 9000
    python run_web.py --reload

Author: Murat Osmanov
"""

import argparse
import sys
from pathlib import Path

# Ensure the project root is on sys.path
_PROJECT_ROOT = Path(__file__).parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))


def main() -> None:
    """Parse arguments and launch Uvicorn."""
    parser = argparse.ArgumentParser(
        description="GAUS Web UI — Launch the local dashboard server",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind address (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Bind port (default: 8000)",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Enable auto-reload for development",
    )

    args = parser.parse_args()

    import uvicorn

    print(f"Starting GAUS Web UI at http://{args.host}:{args.port}")
    print("Press Ctrl+C to stop\n")

    uvicorn.run(
        "web.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        log_level="info",
    )


if __name__ == "__main__":
    main()
