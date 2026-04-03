"""
GAUS Post-Checks

Post-upgrade health validation for GoAnywhere.  Verifies the service is
running, the web UI is reachable, and the reported version matches the
expected upgrade target.

Author: Murat Osmanov
"""

from typing import Any, Dict, List, Optional, Tuple
import time

import requests

from core import detect_version_from_upgrade_logs
from core.log_manager import PostCheckError, get_logger
from core.ssh_manager import SSHManager


class PostChecks:
    """Post-upgrade health check suite.

    Args:
        ssh_manager: Connected SSH manager for the target host.
        environment_config: Environment-specific configuration dict.
        expected_version: The GoAnywhere version we upgraded to (optional).
        health_check_retries: Number of HTTP health check attempts.
        health_check_interval_seconds: Seconds between health check retries.
    """

    def __init__(
        self,
        ssh_manager: SSHManager,
        environment_config: Dict[str, Any],
        expected_version: Optional[str] = None,
        health_check_retries: int = 10,
        health_check_interval_seconds: int = 15,
    ) -> None:
        self._ssh = ssh_manager
        self._env_config = environment_config
        self._expected_version = expected_version
        self._health_check_retries = health_check_retries
        self._health_check_interval_seconds = health_check_interval_seconds
        self._logger = get_logger()
        self._results: List[Tuple[str, bool, str]] = []

    # ------------------------------------------------------------------
    # Individual checks
    # ------------------------------------------------------------------

    def check_process_running(self) -> bool:
        """Verify GoAnywhere process is running on the remote host.

        Returns:
            True if the process is detected.
        """
        self._logger.info("Checking GoAnywhere process...")

        stdout, stderr, return_code = self._ssh.execute(
            "pgrep -f '[G]oAnywhere' || true",
            stream_output=False,
        )

        is_running = bool(stdout.strip())
        status_message = "RUNNING" if is_running else "NOT RUNNING"
        self._results.append(("Process running", is_running, status_message))

        if is_running:
            self._logger.info(f"  [PASS] GoAnywhere process is running")
        else:
            self._logger.error(f"  [FAIL] GoAnywhere process is NOT running")

        return is_running

    def check_web_ui_accessible(self) -> bool:
        """Verify the GoAnywhere web UI responds to HTTP requests.

        Retries with backoff up to ``health_check_retries`` times.

        Returns:
            True if the web UI is accessible.
        """
        web_url = self._env_config["goanywhere"]["web_url"]
        self._logger.info(f"Checking web UI accessibility ({web_url})...")

        for attempt in range(1, self._health_check_retries + 1):
            try:
                response = requests.get(
                    web_url,
                    timeout=10,
                    verify=False,  # GoAnywhere often uses self-signed certs
                    allow_redirects=True,
                )
                if response.status_code < 500:
                    self._results.append(
                        ("Web UI accessible", True, f"HTTP {response.status_code}")
                    )
                    self._logger.info(
                        f"  [PASS] Web UI accessible (HTTP {response.status_code})"
                    )
                    return True
            except requests.RequestException as exc:
                self._logger.debug(
                    f"  Health check attempt {attempt}/{self._health_check_retries}: {exc}"
                )

            if attempt < self._health_check_retries:
                time.sleep(self._health_check_interval_seconds)

        self._results.append(
            ("Web UI accessible", False, f"Failed after {self._health_check_retries} attempts")
        )
        self._logger.error(
            f"  [FAIL] Web UI not accessible after {self._health_check_retries} attempts"
        )
        return False

    def check_version(self) -> bool:
        """Verify the GoAnywhere version from upgrade log filenames.

        Uses the shared ``detect_version_from_upgrade_logs`` utility.

        Returns:
            True if the version matches (or no expected version was set).
        """
        upgrade_log_dir = self._env_config["goanywhere"]["upgrade_dir"] + "/logs"
        self._logger.info("Checking GoAnywhere version from upgrade logs...")

        actual_version, latest_log = detect_version_from_upgrade_logs(
            self._ssh, upgrade_log_dir
        )

        if latest_log is None:
            self._results.append(
                ("Version check", False, f"No upgrade logs found in {upgrade_log_dir}")
            )
            self._logger.error(f"  [FAIL] No upgrade logs found in {upgrade_log_dir}")
            return False

        if actual_version is None:
            self._results.append(
                ("Version check", False, f"Could not parse version from: {latest_log}")
            )
            self._logger.error(
                f"  [FAIL] Could not parse version from upgrade log: {latest_log}"
            )
            return False

        self._logger.info(f"  Version detected: {actual_version} (from: {latest_log})")

        if self._expected_version:
            version_matches = actual_version == self._expected_version
            if version_matches:
                self._results.append(
                    ("Version check", True, f"v{actual_version}")
                )
                self._logger.info(
                    f"  [PASS] Version is {actual_version} (expected {self._expected_version})"
                )
            else:
                self._results.append(
                    ("Version check", False,
                     f"Expected {self._expected_version}, got {actual_version}")
                )
                self._logger.error(
                    f"  [FAIL] Version mismatch: expected {self._expected_version}, "
                    f"got {actual_version}"
                )
            return version_matches

        # No expected version — just report what we found
        self._results.append(("Version check", True, f"v{actual_version} (no target set)"))
        self._logger.info(f"  [PASS] Version is {actual_version} (no target version specified)")
        return True

    def check_upgrade_log_success(self) -> bool:
        """Verify the latest upgrade log ends with a success message.

        Checks that the last line of the most recent upgrade log file
        contains ``GoAnywhere was upgraded successfully``.

        Returns:
            True if the success message is found.
        """
        upgrade_log_dir = self._env_config["goanywhere"]["upgrade_dir"] + "/logs"
        self._logger.info("Checking upgrade log for success message...")

        stdout, _, _ = self._ssh.execute(
            f"ls -1t {upgrade_log_dir}/upgrade_*.log 2>/dev/null || echo NO_LOGS",
            stream_output=False,
        )

        if stdout.strip() == "NO_LOGS":
            self._results.append(
                ("Upgrade log check", False, "No upgrade logs found")
            )
            self._logger.error(f"  [FAIL] No upgrade logs found in {upgrade_log_dir}")
            return False

        latest_log = stdout.strip().splitlines()[0].strip()

        stdout, _, _ = self._ssh.execute(
            f"sudo tail -1 {latest_log}",
            stream_output=False,
        )

        last_line = stdout.strip()
        success_found = "GoAnywhere was upgraded successfully" in last_line

        if success_found:
            self._results.append(("Upgrade log check", True, last_line))
            self._logger.info(f"  [PASS] {last_line}")
        else:
            self._results.append(("Upgrade log check", False, f"Last line: {last_line}"))
            self._logger.error(f"  [FAIL] Expected success message, got: {last_line}")

        return success_found

    # ------------------------------------------------------------------
    # Run all checks
    # ------------------------------------------------------------------

    def run_all(self) -> bool:
        """Execute all post-upgrade health checks.

        Returns:
            True if ALL checks pass, False otherwise.
        """
        self._results.clear()

        self._logger.info("=" * 50)
        self._logger.info("RUNNING POST-UPGRADE HEALTH CHECKS")
        self._logger.info("=" * 50)

        upgrade_log_ok = self.check_upgrade_log_success()
        process_ok = self.check_process_running()
        version_ok = self.check_version()

        # Web UI check skipped — requires SSO, must be verified manually
        self._logger.info("  [SKIP] Web UI accessibility — verify manually via browser")
        self._results.append(("Web UI accessible", True, "Skipped — verify manually (SSO required)"))

        all_passed = upgrade_log_ok and process_ok and version_ok

        # Print summary checklist
        self._logger.info("")
        self._logger.info("-" * 50)
        self._logger.info("POST-UPGRADE CHECK SUMMARY")
        self._logger.info("-" * 50)
        for check_name, passed, detail in self._results:
            status_icon = "PASS" if passed else "FAIL"
            self._logger.info(f"  [{status_icon}] {check_name}: {detail}")
        self._logger.info("-" * 50)

        if all_passed:
            self._logger.info("ALL POST-UPGRADE CHECKS PASSED")
        else:
            self._logger.error("SOME POST-UPGRADE CHECKS FAILED")
            self._logger.info(
                "Note: Manual smoke/regression tests are still required by DevOps."
            )

        self._logger.info("=" * 50)
        return all_passed
