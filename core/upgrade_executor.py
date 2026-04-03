"""
GAUS Upgrade Executor

Orchestrates the six-step GoAnywhere upgrade workflow on a remote EC2
instance.  Each step prints what it will do, optionally asks for
confirmation, executes via SSH, and validates the result.

Upgrade Steps
-------------
1. Stop GoAnywhere service (``./goanywhere.sh stop``) and verify shutdown
2. Clean workspace — remove numeric job subdirectories from ``userdata/workspace``
3. Verify JDBC driver — confirm SQL Server JDBC driver version matches expected
4. Rotate catalina.out — rename with timestamp suffix before upgrade
5. Run upgrade — execute the GoAnywhere upgrade script
6. Start GoAnywhere service and verify it is running

Note: Upgrade file upload/preparation is handled separately by the
``push-file`` operation before the upgrade workflow begins.

Author: Murat Osmanov
"""

import shlex
import time
from datetime import datetime
from typing import Any, Callable, Dict, Optional

from core.log_manager import StepContext, UpgradeError, get_logger
from core.ssh_manager import SSHManager


# Total number of upgrade steps in the workflow
_TOTAL_UPGRADE_STEPS = 6


class UpgradeExecutor:
    """Executes the GoAnywhere upgrade workflow step by step.

    Args:
        ssh_manager: Connected SSH manager for the target host.
        environment_config: Environment-specific configuration dict.
        upgrade_file: Path to the upgrade JAR (local or remote).
        auto_confirm: If True, skip interactive confirmations (``--yes``).
        dry_run: If True, print steps without executing them.
    """

    def __init__(
        self,
        ssh_manager: SSHManager,
        environment_config: Dict[str, Any],
        upgrade_file: str,
        auto_confirm: bool = False,
        dry_run: bool = False,
    ) -> None:
        self._ssh = ssh_manager
        self._env_config = environment_config
        self._upgrade_file = upgrade_file
        self._auto_confirm = auto_confirm
        self._dry_run = dry_run
        self._logger = get_logger()
        self._ga_config = environment_config["goanywhere"]
        self._step_context = StepContext(total_steps=_TOTAL_UPGRADE_STEPS)

    # ------------------------------------------------------------------
    # Confirmation helper
    # ------------------------------------------------------------------

    def _confirm(self, action_description: str) -> bool:
        """Prompt the user for confirmation before a destructive action.

        In auto-confirm mode (``--yes``) or dry-run mode, returns True
        without prompting.

        Args:
            action_description: Human-readable description of the action.

        Returns:
            True if the user confirms, False otherwise.
        """
        if self._auto_confirm or self._dry_run:
            return True

        try:
            response = input(f"\n  Proceed with: {action_description}? [y/N] ").strip().lower()
            return response in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            self._logger.warning("User cancelled")
            return False

    def _execute_step(
        self,
        description: str,
        command: Optional[str] = None,
        action: Optional[Callable[[], None]] = None,
    ) -> None:
        """Execute a single upgrade step with logging and dry-run support.

        Exactly one of ``command`` or ``action`` must be provided.

        Args:
            description: Human-readable step description.
            command: Remote SSH command to execute.
            action: Local callable to execute instead of a remote command.

        Raises:
            UpgradeError: If the user declines or the step fails.
        """
        with self._step_context.step(description):
            if not self._confirm(description):
                raise UpgradeError(f"User declined step: {description}")

            if self._dry_run:
                if command:
                    self._logger.info(f"  [DRY RUN] Would execute: {command}")
                else:
                    self._logger.info(f"  [DRY RUN] Would execute local action")
                return

            if command:
                stdout, stderr, return_code = self._ssh.execute(command)
                if return_code != 0:
                    raise UpgradeError(
                        f"Step failed (exit {return_code}): {description}\n"
                        f"stdout: {stdout}\nstderr: {stderr}"
                    )
            elif action:
                action()

    # ------------------------------------------------------------------
    # Individual upgrade steps
    # ------------------------------------------------------------------

    def step_1_stop_goanywhere(self) -> None:
        """Step 1: Stop the GoAnywhere service.

        Uses the vendor-recommended ``./goanywhere.sh stop`` command.
        Waits 20 seconds for the service to shut down, then checks
        process status and asks the user to confirm before proceeding.

        In auto-confirm mode (web UI), proceeds automatically after
        logging the process status.

        Raises:
            UpgradeError: If the user declines to proceed.
        """
        service_script = self._ga_config["service_script"]

        with self._step_context.step("Stop GoAnywhere service"):
            if not self._confirm("Stop GoAnywhere service"):
                raise UpgradeError("User declined to stop GoAnywhere")

            if self._dry_run:
                self._logger.info(f"  [DRY RUN] Would execute: sudo {service_script} stop")
                return

            self._ssh.execute_checked(
                f"sudo {shlex.quote(service_script)} stop",
                error_message="Failed to stop GoAnywhere",
            )

            stop_wait = int(
                self._env_config.get("defaults", {}).get("upgrade", {}).get(
                    "service_stop_wait_seconds", 20
                )
            )
            self._logger.info(f"  Waiting {stop_wait}s for GoAnywhere to shut down...")
            time.sleep(stop_wait)

            # Check if processes are still running (informational)
            stdout, _, _ = self._ssh.execute(
                "pgrep -f '[G]oAnywhere' || true",
                stream_output=False,
            )

            if stdout.strip():
                self._logger.warning(
                    f"  GoAnywhere processes still detected: {stdout.strip()}"
                )
            else:
                self._logger.info("  No GoAnywhere processes detected")

            # Ask user to confirm processes are stopped before proceeding
            if not self._confirm("Confirm GoAnywhere processes are stopped — proceed with upgrade"):
                raise UpgradeError("User declined to proceed after stop command")

    def step_2_clean_workspace(self) -> None:
        """Step 2: Clean numeric workspace subdirectories.

        Per vendor instructions, deletes the older files and subfolders
        from ``install_dir/userdata/workspace``.  Only removes
        numeric-named subdirectories (e.g. ``1000000819736``) which are
        GoAnywhere job workspace files.  Other workspace content is
        preserved.

        Raises:
            UpgradeError: If the cleanup fails.
        """
        workspace_dir = self._ga_config["workspace_dir"]
        self._execute_step(
            description=f"Clean numeric workspace subdirectories ({workspace_dir})",
            command=(
                f"sudo find {shlex.quote(workspace_dir)} -mindepth 1 -maxdepth 1 -type d "
                f"-regex '.*/[0-9]+' -exec rm -rf {{}} + && "
                f"echo 'Workspace job directories cleaned'"
            ),
        )

    def step_3_check_jdbc_driver(self) -> None:
        """Step 3: Verify the SQL Server JDBC driver version is 12.8.0.

        Raises:
            UpgradeError: If the driver version doesn't match.
        """
        expected_jdbc_version = self._ga_config.get("jdbc_driver_version", "12.8.0")
        install_dir = self._ga_config["install_dir"]

        with self._step_context.step(f"Verify JDBC driver version = {expected_jdbc_version}"):
            if self._dry_run:
                self._logger.info(
                    f"  [DRY RUN] Would check JDBC driver version = {expected_jdbc_version}"
                )
                return

            stdout, stderr, return_code = self._ssh.execute(
                f"ls {shlex.quote(install_dir)}/lib/mssql-jdbc-*.jar 2>/dev/null || echo 'NOT_FOUND'",
                stream_output=False,
            )

            if "NOT_FOUND" in stdout:
                raise UpgradeError(
                    "SQL Server JDBC driver JAR not found in "
                    f"{install_dir}/lib/"
                )

            if expected_jdbc_version not in stdout:
                raise UpgradeError(
                    f"JDBC driver version mismatch. Expected {expected_jdbc_version}, "
                    f"found: {stdout.strip()}"
                )

            self._logger.info(f"  JDBC driver version OK: {expected_jdbc_version}")

    def step_4_rotate_catalina_log(self) -> None:
        """Step 4: Rename catalina.out with a timestamp suffix.

        Always rotates regardless of file size, per upgrade procedure.

        Raises:
            UpgradeError: If the rotation fails.
        """
        catalina_log = self._ga_config["catalina_log"]
        timestamp_suffix = datetime.now().strftime("%Y%m%d_%H%M%S")
        rotated_name = f"{catalina_log}.{timestamp_suffix}"

        self._execute_step(
            description=f"Rotate catalina.out -> {rotated_name}",
            command=(
                f"if [ -f {shlex.quote(catalina_log)} ]; then "
                f"  sudo mv {shlex.quote(catalina_log)} {shlex.quote(rotated_name)} && "
                f"  echo 'Rotated to {rotated_name}'; "
                f"else "
                f"  echo 'catalina.out not found, skipping rotation'; "
                f"fi"
            ),
        )

    def step_5_run_upgrade(self) -> None:
        """Step 5: Execute the GoAnywhere upgrade script and capture all output.

        Raises:
            UpgradeError: If the upgrade script exits with non-zero.
        """
        upgrade_script = self._ga_config["upgrade_script"]

        with self._step_context.step("Run GoAnywhere upgrade"):
            if not self._confirm("Execute GoAnywhere upgrade script"):
                raise UpgradeError("User declined upgrade execution")

            if self._dry_run:
                self._logger.info(
                    f"  [DRY RUN] Would execute: {upgrade_script}"
                )
                return

            self._logger.info(f"  Executing: {upgrade_script}")
            self._logger.info("  (This may take several minutes...)")

            upgrade_timeout = int(
                self._env_config.get("defaults", {}).get("upgrade", {}).get(
                    "upgrade_script_timeout_seconds", 600
                )
            )
            stdout, stderr, return_code = self._ssh.execute(
                f"cd {shlex.quote(self._ga_config['upgrade_dir'])} && sudo {shlex.quote(upgrade_script)}",
                timeout_seconds=upgrade_timeout,
                stream_output=True,
            )

            if return_code != 0:
                raise UpgradeError(
                    f"Upgrade script exited with code {return_code}\n"
                    f"stdout: {stdout}\nstderr: {stderr}"
                )

            self._logger.info("  Upgrade script completed successfully")

    def step_6_start_goanywhere(self) -> None:
        """Step 6: Start the GoAnywhere service and verify it is running.

        Raises:
            UpgradeError: If the service fails to start.
        """
        service_script = self._ga_config["service_script"]
        service_start_wait = int(
            self._env_config.get("upgrade", {}).get("service_start_wait_seconds", 60)
        )

        with self._step_context.step("Start GoAnywhere service"):
            if not self._confirm("Start GoAnywhere service"):
                raise UpgradeError("User declined to start GoAnywhere")

            if self._dry_run:
                self._logger.info(f"  [DRY RUN] Would execute: {service_script} start")
                return

            self._ssh.execute_checked(
                f"sudo {shlex.quote(service_script)} start",
                error_message="Failed to start GoAnywhere",
            )

            self._logger.info(
                f"  Waiting {service_start_wait}s for GoAnywhere to initialize..."
            )
            time.sleep(service_start_wait)

            # Verify the process is running
            stdout, stderr, return_code = self._ssh.execute(
                "pgrep -f '[G]oAnywhere' || true",
                stream_output=False,
            )

            if not stdout.strip():
                raise UpgradeError(
                    "GoAnywhere process not detected after start command"
                )

            self._logger.info("  GoAnywhere service started successfully")

    # ------------------------------------------------------------------
    # Full upgrade workflow
    # ------------------------------------------------------------------

    def run_all_steps(self) -> None:
        """Execute all six upgrade steps in sequence.

        Raises:
            UpgradeError: If any step fails.
        """
        self._logger.info("=" * 60)
        mode_label = "[DRY RUN] " if self._dry_run else ""
        self._logger.info(f"{mode_label}STARTING GOANYWHERE UPGRADE")
        self._logger.info(f"  Upgrade file: {self._upgrade_file}")
        self._logger.info("=" * 60)

        # Step 1: Stop GoAnywhere service (./goanywhere.sh stop) and verify shutdown
        self.step_1_stop_goanywhere()
        # Step 2: Clean workspace — remove numeric job subdirectories only
        self.step_2_clean_workspace()
        # Step 3: Verify SQL Server JDBC driver version matches expected
        self.step_3_check_jdbc_driver()
        # Step 4: Rotate catalina.out — rename with timestamp suffix before upgrade
        self.step_4_rotate_catalina_log()
        # Step 5: Run upgrade — execute the GoAnywhere upgrade script
        self.step_5_run_upgrade()
        # Step 6: Start GoAnywhere service and verify it is running
        self.step_6_start_goanywhere()

        self._logger.info("=" * 60)
        self._logger.info(f"{mode_label}GOANYWHERE UPGRADE COMPLETED SUCCESSFULLY")
        self._logger.info("=" * 60)
