"""
GAUS Web — FastAPI Application

Configures the FastAPI app with lifespan management, static files,
Jinja2 templates, and route registration.

Author: Murat Osmanov
"""

import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from web.jobs import JobManager
from web.log_streaming import setup_log_streaming

# Ensure the project root is on sys.path so ``core`` imports work
_PROJECT_ROOT = Path(__file__).parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# Load .env at import time so environment variables are available
from dotenv import load_dotenv

_env_file = _PROJECT_ROOT / ".env"
if _env_file.exists():
    load_dotenv(_env_file)

# Ensure the ``gaus`` logger exists with at least a basic config
from core.log_manager import setup_logger

setup_logger(
    log_dir="logs",
    log_level=os.environ.get("GAUS_LOG_LEVEL", "INFO"),
    use_colors=False,
)


# ---------------------------------------------------------------------------
# Build number (auto-incremented each server start)
# ---------------------------------------------------------------------------

_BUILD_FILE = _PROJECT_ROOT / ".build_number"


def _increment_build_number() -> int:
    """Read, increment, and persist the build number."""
    current_build_number = 0
    if _BUILD_FILE.exists():
        try:
            current_build_number = int(_BUILD_FILE.read_text().strip())
        except (ValueError, OSError):
            current_build_number = 0
    current_build_number += 1
    _BUILD_FILE.write_text(str(current_build_number))
    return current_build_number


BUILD_NUMBER: int = _increment_build_number()
APP_VERSION: str = f"1.2.{BUILD_NUMBER}"


# ---------------------------------------------------------------------------
# Shared instances (populated during lifespan)
# ---------------------------------------------------------------------------

job_manager: JobManager = JobManager()
stream_handler = setup_log_streaming()

# Paths
_WEB_DIR = Path(__file__).parent
_TEMPLATES_DIR = _WEB_DIR / "templates"
_STATIC_DIR = _WEB_DIR / "static"

templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan: startup and shutdown hooks."""
    # Startup — resources are already initialized at module level
    yield
    # Shutdown
    job_manager.shutdown()


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(
    title="GAUS — GoAnywhere Upgrade System",
    version=APP_VERSION,
    lifespan=lifespan,
)

# Mount static files
app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

# Register route modules
from web.routes.dashboard import router as dashboard_router
from web.routes.operations import router as operations_router
from web.routes.logs import router as logs_router
from web.routes.status import router as status_router

app.include_router(dashboard_router)
app.include_router(operations_router, prefix="/api")
app.include_router(logs_router, prefix="/api")
app.include_router(status_router, prefix="/api")
