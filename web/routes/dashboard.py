"""
GAUS Web — Dashboard Route

Serves the main dashboard page with environment cards loaded from
the YAML configuration.

Author: Murat Osmanov
"""

from pathlib import Path
from typing import Any, Dict, List

import yaml
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from web.app import APP_VERSION, job_manager, templates

router = APIRouter()

_CONFIG_DIR = Path(__file__).parent.parent.parent / "config"


def _load_environments() -> Dict[str, Any]:
    """Load environment definitions from ``config/environments.yaml``.

    Returns:
        Dict mapping environment names to their configuration.
    """
    environments_file = _CONFIG_DIR / "environments.yaml"
    if not environments_file.exists():
        return {}

    with open(environments_file, "r", encoding="utf-8") as config_file:
        return yaml.safe_load(config_file) or {}


@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request) -> HTMLResponse:
    """Render the main dashboard page.

    Loads environment definitions and current job statuses, then renders
    the ``dashboard.html`` template.
    """
    environments = _load_environments()

    environment_cards: List[Dict[str, Any]] = []
    for environment_name, environment_config in environments.items():
        is_busy = job_manager.is_environment_busy(environment_name)
        environment_cards.append({
            "name": environment_name,
            "description": environment_config.get("description", ""),
            "host": environment_config.get("ssh", {}).get("host", "N/A"),
            "is_prod": environment_name == "prod",
            "is_busy": is_busy,
        })

    recent_jobs = job_manager.get_recent_jobs(limit=10)
    recent_jobs_data = [job.to_dict() for job in recent_jobs]

    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "environments": environment_cards,
            "recent_jobs": recent_jobs_data,
            "app_version": APP_VERSION,
        },
    )
