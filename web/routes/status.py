"""
GAUS Web — Job Status Route

Provides a polling endpoint for checking the current state of a
background job.

Author: Murat Osmanov
"""

from typing import Any, Dict

from fastapi import APIRouter, HTTPException

from web.app import job_manager

router = APIRouter()


@router.get("/status/{job_id}")
async def get_job_status(job_id: str) -> Dict[str, Any]:
    """Return the current state of a background job.

    This endpoint is designed for polling (every ~3 seconds) from the
    browser to update status badges and detect job completion.

    Args:
        job_id: The unique job identifier.

    Returns:
        JSON dict with full job state including status, timestamps,
        result, and error fields.

    Raises:
        HTTPException: 404 if the job_id is not found.
    """
    job = job_manager.get_job(job_id)

    if job is None:
        raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")

    return job.to_dict()
