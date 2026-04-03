"""
GAUS Web — Background Job Manager

Manages background execution of GAUS operations using a single-worker
ThreadPoolExecutor.  Provides per-environment locking to prevent
double-triggering and in-memory job state tracking.

Author: Murat Osmanov
"""

import enum
import queue
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional


class JobStatus(str, enum.Enum):
    """Possible states for a background job."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class Job:
    """Represents a single background job submitted to the JobManager.

    Attributes:
        job_id: Unique identifier for this job.
        operation: The operation name (e.g. ``pre-check``, ``backup``).
        environment: The target environment (e.g. ``nonprod``, ``prod``).
        status: Current execution status.
        created_at: Timestamp when the job was created.
        started_at: Timestamp when execution began.
        completed_at: Timestamp when execution finished.
        error: Error message if the job failed.
        result: Arbitrary result data returned by the work function.
    """

    job_id: str
    operation: str
    environment: str
    status: JobStatus = JobStatus.PENDING
    created_at: datetime = field(default_factory=datetime.now)
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    error: Optional[str] = None
    result: Optional[Dict[str, Any]] = None
    log_entries: List[Dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize the job to a JSON-safe dictionary."""
        return {
            "job_id": self.job_id,
            "operation": self.operation,
            "environment": self.environment,
            "status": self.status.value,
            "created_at": self.created_at.isoformat(),
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "error": self.error,
            "result": self.result,
        }


class EnvironmentBusyError(Exception):
    """Raised when an operation is submitted for an already-busy environment."""

    pass


class JobManager:
    """Manages background GAUS operations with a single-worker thread pool.

    The single worker ensures that SSHManager (which is not thread-safe) is
    never accessed concurrently.  Per-environment locks prevent submitting
    a second job for the same environment while one is already running.

    Usage::

        job_manager = JobManager()
        job_id = job_manager.submit_job("pre-check", "nonprod", work_fn)
        job = job_manager.get_job(job_id)
    """

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1)
        self._jobs: Dict[str, Job] = {}
        self._environment_active_jobs: Dict[str, str] = {}
        self._lock = threading.Lock()

    def submit_job(
        self,
        operation: str,
        environment: str,
        work_fn: Callable[[], Optional[Dict[str, Any]]],
    ) -> str:
        """Submit a new background job for execution.

        Args:
            operation: Name of the operation (e.g. ``pre-check``).
            environment: Target environment name.
            work_fn: Callable that performs the actual work.  It should
                return an optional result dict and raise on failure.

        Returns:
            The unique job_id assigned to this job.

        Raises:
            EnvironmentBusyError: If the environment already has an active job.
        """
        with self._lock:
            if self.is_environment_busy(environment):
                active_job_id = self._environment_active_jobs.get(environment, "unknown")
                raise EnvironmentBusyError(
                    f"Environment '{environment}' is busy "
                    f"(active job: {active_job_id})"
                )

            job_id = str(uuid.uuid4())[:8]
            job = Job(job_id=job_id, operation=operation, environment=environment)
            self._jobs[job_id] = job
            self._environment_active_jobs[environment] = job_id

        future: Future = self._executor.submit(self._run_job, job_id, work_fn)
        return job_id

    def _run_job(
        self,
        job_id: str,
        work_fn: Callable[[], Optional[Dict[str, Any]]],
    ) -> None:
        """Execute a job inside the thread pool worker.

        Subscribes to the log stream handler to capture all log entries
        produced during execution.  Updates job status and timestamps as
        the work progresses.  Automatically releases the environment lock
        on completion.

        Args:
            job_id: The job to execute.
            work_fn: The work callable.
        """
        from web.log_streaming import get_stream_handler

        job = self._jobs[job_id]
        job.status = JobStatus.RUNNING
        job.started_at = datetime.now()

        # Subscribe to capture logs for this job
        subscriber_id = f"job-capture-{job_id}"
        stream_handler = get_stream_handler()
        log_queue: Optional[queue.Queue] = None
        if stream_handler is not None:
            log_queue = stream_handler.subscribe(subscriber_id)

        try:
            result = work_fn()
            job.status = JobStatus.COMPLETED
            job.result = result
        except Exception as exception:
            job.status = JobStatus.FAILED
            job.error = str(exception)
        finally:
            # Drain the queue and store all captured log entries on the job
            if log_queue is not None:
                while True:
                    try:
                        log_entry = log_queue.get_nowait()
                        job.log_entries.append(log_entry)
                    except queue.Empty:
                        break
                stream_handler.unsubscribe(subscriber_id)

            job.completed_at = datetime.now()
            with self._lock:
                active_job_for_env = self._environment_active_jobs.get(job.environment)
                if active_job_for_env == job_id:
                    del self._environment_active_jobs[job.environment]

    def get_job(self, job_id: str) -> Optional[Job]:
        """Retrieve a job by its ID.

        Args:
            job_id: The unique job identifier.

        Returns:
            The Job instance, or None if not found.
        """
        return self._jobs.get(job_id)

    def get_recent_jobs(self, limit: int = 20) -> List[Job]:
        """Return the most recent jobs ordered by creation time descending.

        Args:
            limit: Maximum number of jobs to return.

        Returns:
            List of Job instances.
        """
        sorted_jobs = sorted(
            self._jobs.values(),
            key=lambda j: j.created_at,
            reverse=True,
        )
        return sorted_jobs[:limit]

    def is_environment_busy(self, environment: str) -> bool:
        """Check whether an environment currently has an active job.

        Args:
            environment: The environment name to check.

        Returns:
            True if a job is running for this environment.
        """
        active_job_id = self._environment_active_jobs.get(environment)
        if active_job_id is None:
            return False

        active_job = self._jobs.get(active_job_id)
        if active_job is None:
            return False

        return active_job.status in (JobStatus.PENDING, JobStatus.RUNNING)

    def shutdown(self) -> None:
        """Shut down the thread pool executor gracefully."""
        self._executor.shutdown(wait=False)
