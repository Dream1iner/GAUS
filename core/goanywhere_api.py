"""
GAUS — GoAnywhere REST API Client

Lightweight client for executing GoAnywhere projects via the REST API
and polling job status.  Used by the regress-test operation to trigger
a regression project after an upgrade.

Auth is via ``Authorization: Bearer {token}`` header.
SSL verification is disabled by default to accommodate self-signed certs,
consistent with the pattern in ``post_checks.py``.

**API behaviour discovered via live testing (2026-02-14):**

- Execute: ``POST /projects`` with body
  ``{"runParameters": {"project": "/path/to/project"}}``
  returns a **plain-text** job ID (e.g. ``1000000829528``).
- Job log: ``GET /jobs/{jobId}`` returns **plain-text** log output.
  Completion is detected by the presence of ``"Finished project"``
  in the log text; errors by ``"ERROR"`` lines.

Author: Murat Osmanov
"""

import logging
import re
import time
from typing import Any, Dict, Optional

import requests
import urllib3

from core.log_manager import GoAnywhereAPIError

# Suppress InsecureRequestWarning when verify=False is used
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


class GoAnywhereAPIClient:
    """GoAnywhere MFT REST API client.

    Args:
        base_api_url: Root URL for the GA REST API
            (e.g. ``https://host:8001/goanywhere/rest/gacmd/v1``).
        api_token: Bearer token for the ``Authorization`` header.
        logger: Python logger instance for status messages.
        verify_ssl: Whether to verify TLS certificates.  Defaults to
            ``False`` for self-signed certs.
        request_timeout_seconds: Timeout for individual HTTP requests.
        domain: Optional GoAnywhere domain name (e.g. ``PROD``).
            Required when the API user belongs to multiple domains.
    """

    def __init__(
        self,
        base_api_url: str,
        api_token: str,
        logger: logging.Logger,
        verify_ssl: bool = False,
        request_timeout_seconds: int = 30,
        domain: Optional[str] = None,
    ) -> None:
        self._base_url = base_api_url.rstrip("/")
        self._api_token = api_token
        self._domain = domain
        self._logger = logger
        self._verify_ssl = verify_ssl
        self._request_timeout_seconds = request_timeout_seconds

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _headers(self) -> Dict[str, str]:
        """Return common request headers."""
        return {
            "Authorization": f"Bearer {self._api_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> requests.Response:
        """Send an HTTP request and raise on non-2xx status.

        Args:
            method: HTTP method (GET, POST, etc.).
            path: URL path appended to ``base_api_url``.
            json_body: Optional JSON payload for the request body.

        Returns:
            The :class:`requests.Response` object.

        Raises:
            GoAnywhereAPIError: On HTTP errors or connection failures.
        """
        url = f"{self._base_url}{path}"
        safe_headers = {
            k: ("Bearer ***" if k == "Authorization" else v)
            for k, v in self._headers().items()
        }
        self._logger.info(f"GA API {method} {url}")
        self._logger.info(f"  Headers: {safe_headers}")
        if json_body:
            self._logger.info(f"  Body: {json_body}")

        try:
            response = requests.request(
                method=method,
                url=url,
                headers=self._headers(),
                json=json_body,
                timeout=self._request_timeout_seconds,
                verify=self._verify_ssl,
            )
        except requests.ConnectionError as connection_error:
            raise GoAnywhereAPIError(
                f"Failed to connect to GoAnywhere API at {url}: {connection_error}"
            ) from connection_error
        except requests.Timeout as timeout_error:
            raise GoAnywhereAPIError(
                f"GoAnywhere API request timed out ({self._request_timeout_seconds}s): {url}"
            ) from timeout_error
        except requests.RequestException as request_error:
            raise GoAnywhereAPIError(
                f"GoAnywhere API request failed: {request_error}"
            ) from request_error

        if not response.ok:
            error_detail = response.text[:500] if response.text else "(empty body)"
            raise GoAnywhereAPIError(
                f"GoAnywhere API returned HTTP {response.status_code} "
                f"for {method} {url}: {error_detail}"
            )

        return response

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def execute_project(self, project_path: str) -> str:
        """Execute a GoAnywhere project and return the job ID.

        Args:
            project_path: Absolute path of the GA project to execute
                (must start with ``/``, e.g. ``/OPS/TEST/workspace_test``).

        Returns:
            The plain-text job ID string returned by the API.

        Raises:
            GoAnywhereAPIError: If the API call fails or the response
                cannot be parsed as a job ID.
        """
        if not project_path.startswith("/"):
            project_path = f"/{project_path}"

        self._logger.info(f"Executing GoAnywhere project: {project_path}")

        run_parameters: Dict[str, Any] = {"project": project_path}
        if self._domain:
            run_parameters["domain"] = self._domain

        response = self._request(
            "POST",
            "/projects",
            json_body={"runParameters": run_parameters},
        )

        # API returns the job ID as plain text (e.g. "1000000829528")
        job_id = response.text.strip()
        if not job_id:
            raise GoAnywhereAPIError(
                "GoAnywhere API returned an empty response when executing "
                f"project '{project_path}'"
            )

        self._logger.info(f"GoAnywhere job started — jobId: {job_id}")
        return job_id

    def get_job_log(self, job_id: str) -> str:
        """Retrieve the log output for a GoAnywhere job.

        The GA REST API returns the full job log as plain text.

        Args:
            job_id: The GA job identifier returned by :meth:`execute_project`.

        Returns:
            The raw log text from the API.

        Raises:
            GoAnywhereAPIError: If the API call fails.
        """
        response = self._request("GET", f"/jobs/{job_id}")
        return response.text

    def wait_for_job(
        self,
        job_id: str,
        poll_interval_seconds: int = 5,
        timeout_seconds: int = 300,
    ) -> str:
        """Poll a GoAnywhere job until it reaches a terminal state.

        Completion is detected by parsing the plain-text log output
        for known markers:

        - **Success**: log contains ``"Finished project"``
        - **Error**: log contains ``"ERROR"`` (case-sensitive, as GA
          uses uppercase for log levels)

        The full log text is streamed to the logger line-by-line as
        new output appears.

        Args:
            job_id: The GA job identifier.
            poll_interval_seconds: Seconds between status polls.
            timeout_seconds: Maximum total wait time before raising.

        Returns:
            The final log text on success.

        Raises:
            GoAnywhereAPIError: If the job fails, times out, or the API
                becomes unreachable during polling.
        """
        previous_line_count = 0
        _error_pattern = re.compile(r'\bERROR\b')
        start_time = time.monotonic()

        while (time.monotonic() - start_time) < timeout_seconds:
            job_log_text = self.get_job_log(job_id)
            log_lines = job_log_text.strip().splitlines()

            for line in log_lines[previous_line_count:]:
                self._logger.info(f"  [GA] {line}")
            previous_line_count = len(log_lines)

            if "Finished project" in job_log_text:
                self._logger.info(
                    f"GoAnywhere job {job_id} completed successfully"
                )
                return job_log_text

            if _error_pattern.search(job_log_text):
                error_lines = [
                    line for line in log_lines if _error_pattern.search(line)
                ]
                error_summary = "; ".join(error_lines[:5])
                raise GoAnywhereAPIError(
                    f"GoAnywhere job {job_id} failed: {error_summary}"
                )

            time.sleep(poll_interval_seconds)

        raise GoAnywhereAPIError(
            f"GoAnywhere job {job_id} did not complete within "
            f"{timeout_seconds} seconds"
        )
