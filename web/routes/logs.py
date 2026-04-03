"""
GAUS Web — Log Streaming Route

Provides an SSE (Server-Sent Events) endpoint that streams real-time
log output from the ``gaus`` logger to the browser, and a REST endpoint
that returns stored log entries for completed jobs.

Author: Murat Osmanov
"""

import uuid
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from web.app import job_manager, stream_handler
from web.log_streaming import log_stream_generator

router = APIRouter()


@router.get("/logs/{job_id}")
async def get_job_logs(job_id: str) -> Dict[str, Any]:
    """Return stored log entries for a completed (or failed) job.

    Args:
        job_id: The job whose logs to retrieve.

    Returns:
        JSON dict with ``job_id``, ``status``, and ``log_entries`` list.
    """
    job = job_manager.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")

    return {
        "job_id": job.job_id,
        "operation": job.operation,
        "environment": job.environment,
        "status": job.status.value,
        "log_entries": job.log_entries,
    }


@router.get("/logs/stream/{job_id}")
async def stream_logs(job_id: str) -> StreamingResponse:
    """Stream live log output as Server-Sent Events.

    The ``job_id`` is used as part of the subscriber key so that each
    browser tab gets its own independent log stream.  All subscribers
    receive the same log entries (fan-out from the ``gaus`` logger).

    Args:
        job_id: The job whose logs to stream.  Currently all subscribers
            receive all ``gaus`` logger output regardless of job_id.

    Returns:
        A ``text/event-stream`` response that never closes until the
        client disconnects.
    """
    if stream_handler is None:
        raise HTTPException(
            status_code=503,
            detail="Log streaming is not initialized",
        )

    subscriber_id = f"{job_id}-{uuid.uuid4().hex[:6]}"

    return StreamingResponse(
        log_stream_generator(
            subscriber_id=subscriber_id,
            stream_handler=stream_handler,
            keepalive_interval_seconds=15.0,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
