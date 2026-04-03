"""
GAUS Pre-Checks

Pre-upgrade validation routines that run before any destructive action.
Checks SSH connectivity, AWS credentials, disk space, GoAnywhere status,
current version, and the presence of the upgrade file.

Author: Murat Osmanov
"""

import os
from datetime import datetime
from typing import Any, Dict, Optional

from core import detect_version_from_upgrade_logs, format_ga_version
from core.aws_manager import AWSManager
from core.log_manager import PreCheckError, get_logger
from core.ssh_manager import SSHManager

# Maximum age for an upgrade file (days)
_MAX_UPGRADE_FILE_AGE_DAYS = 30


class PreChecks:
    """Pre-upgrade validation suite.

    All checks are non-destructive and read-only.  If any check fails,
    a ``PreCheckError`` is raised with a descriptive message.

    Args:
        ssh_manager: Connected SSH manager for the target host.
        aws_manager: Configured AWS manager for backup verification.
        environment_config: Environment-specific configuration dict.
    """

    def __init__(
        self,
        ssh_manager: SSHManager,
        aws_manager: AWSManager,
        environment_config: Dict[str, Any],
    ) -> None:
        self._ssh = ssh_manager
        self._aws = aws_manager
        self._env_config = environment_config
        self._logger = get_logger()

    # ------------------------------------------------------------------
    # Individual checks
    # ------------------------------------------------------------------

    def check_ssh_connectivity(self) -> None:
        """Verify SSH connection to the target EC2 instance.

        Raises:
            PreCheckError: If SSH is not connected or a basic command fails.
        """
        self._logger.info("Checking SSH connectivity...")
        if not self._ssh.is_connected:
            raise PreCheckError("SSH is not connected to the target host")

        stdout, stderr, return_code = self._ssh.execute("echo OK", stream_output=False)
        if return_code != 0 or stdout.strip() != "OK":
            raise PreCheckError(f"SSH echo test failed (rc={return_code}): {stderr}")

        self._logger.info(f"  SSH connectivity OK ({self._ssh.host})")

    def check_aws_credentials(self) -> Dict[str, str]:
        """Verify AWS credentials via STS.

        Returns:
            Identity dict with Account, Arn, UserId.

        Raises:
            PreCheckError: If AWS credentials are invalid.
        """
        self._logger.info("Checking AWS credentials...")
        try:
            identity = self._aws.verify_credentials()
            self._logger.info(f"  AWS credentials OK ({identity['Arn']})")
            return identity
        except Exception as exc:
            raise PreCheckError(f"AWS credential check failed: {exc}") from exc

    def check_disk_space(self, minimum_free_mb: int = 2048) -> int:
        """Check available disk space on the GoAnywhere install partition.

        Args:
            minimum_free_mb: Minimum free space required in MB.

        Returns:
            Available free space in MB.

        Raises:
            PreCheckError: If free space is below the threshold.
        """
        install_dir = self._env_config["goanywhere"]["install_dir"]
        self._logger.info(f"Checking disk space on {install_dir}...")

        stdout, stderr, return_code = self._ssh.execute(
            f"df -BM {install_dir} | tail -1 | awk '{{print $4}}'",
            stream_output=False,
        )
        if return_code != 0:
            raise PreCheckError(f"Failed to check disk space: {stderr}")

        # Parse the MB value (e.g. "4096M" -> 4096)
        raw_value = stdout.strip().rstrip("M")
        try:
            available_mb = int(raw_value)
        except ValueError:
            raise PreCheckError(f"Could not parse disk space value: '{stdout.strip()}'")

        if available_mb < minimum_free_mb:
            raise PreCheckError(
                f"Insufficient disk space: {available_mb} MB available, "
                f"{minimum_free_mb} MB required"
            )

        self._logger.info(f"  Disk space OK ({available_mb} MB available)")
        return available_mb

    def check_goanywhere_running(self) -> bool:
        """Verify that the GoAnywhere process is currently running.

        Returns:
            True if GoAnywhere is running.

        Raises:
            PreCheckError: If GoAnywhere is not running.
        """
        self._logger.info("Checking GoAnywhere process status...")

        stdout, stderr, return_code = self._ssh.execute(
            "pgrep -f 'GoAnywhere' || true",
            stream_output=False,
        )

        if not stdout.strip():
            raise PreCheckError(
                "GoAnywhere process is not running on the target host. "
                "The service must be running before starting an upgrade."
            )

        self._logger.info("  GoAnywhere process is running")
        return True

    def check_current_version(self) -> str:
        """Retrieve the current GoAnywhere version from upgrade log filenames.

        Parses the most recent log file matching the pattern
        ``upgrade_<version>_<date>.log`` in the upgrader/logs directory.

        Returns:
            Version string (e.g. ``7.8.4``).

        Raises:
            PreCheckError: If the version cannot be determined.
        """
        upgrade_log_dir = self._env_config["goanywhere"]["upgrade_dir"] + "/logs"
        self._logger.info("Checking current GoAnywhere version from upgrade logs...")

        version, latest_log = detect_version_from_upgrade_logs(self._ssh, upgrade_log_dir)

        if latest_log is None:
            raise PreCheckError(
                f"No upgrade logs found in {upgrade_log_dir}. "
                "Cannot determine current GoAnywhere version."
            )

        if version is None:
            raise PreCheckError(
                f"Could not parse version from upgrade log filename: {latest_log}"
            )

        self._logger.info(f"  Current GoAnywhere version: {version}")
        self._logger.info(f"  (from: {latest_log})")
        return version

    def check_upgrade_file(self, upgrade_file_path: Optional[str] = None) -> str:
        """Verify the upgrade file exists and is a valid JAR.

        If ``upgrade_file_path`` is provided it is treated as a **local** path
        (to be uploaded later).  Otherwise the predefined remote upgrade
        directory is checked.

        Args:
            upgrade_file_path: Optional local path to the upgrade JAR.

        Returns:
            The resolved path to the upgrade file (local or remote).

        Raises:
            PreCheckError: If the upgrade file is missing or invalid.
        """
        if upgrade_file_path:
            return self._check_local_upgrade_file(upgrade_file_path)
        return self._check_remote_upgrade_file()

    def _check_local_upgrade_file(self, local_path: str) -> str:
        """Validate a local upgrade file.

        Args:
            local_path: Path on the local machine.

        Returns:
            Resolved absolute path.

        Raises:
            PreCheckError: If the file is missing or not a JAR.
        """
        self._logger.info(f"Checking local upgrade file: {local_path}")
        resolved_path = os.path.expanduser(local_path)

        if not os.path.isfile(resolved_path):
            raise PreCheckError(f"Upgrade file not found: {resolved_path}")

        if not resolved_path.endswith(".jar"):
            raise PreCheckError(
                f"Upgrade file does not have .jar extension: {resolved_path}"
            )

        file_size_mb = os.path.getsize(resolved_path) / (1024 * 1024)
        if file_size_mb < 1:
            raise PreCheckError(
                f"Upgrade file is suspiciously small ({file_size_mb:.1f} MB): {resolved_path}"
            )

        # Check file age — reject files older than 30 days
        file_mtime = os.path.getmtime(resolved_path)
        file_modified_date = datetime.fromtimestamp(file_mtime)
        file_age_days = (datetime.now() - file_modified_date).days

        if file_age_days > _MAX_UPGRADE_FILE_AGE_DAYS:
            raise PreCheckError(
                f"Upgrade file is {file_age_days} days old (modified {file_modified_date:%Y-%m-%d}). "
                f"Maximum allowed age is {_MAX_UPGRADE_FILE_AGE_DAYS} days. "
                f"This may be a stale file from a previous upgrade."
            )

        self._logger.info(
            f"  Local upgrade file OK ({file_size_mb:.1f} MB, "
            f"modified {file_modified_date:%Y-%m-%d}, {file_age_days}d ago)"
        )
        return resolved_path

    def _check_remote_upgrade_file(self) -> str:
        """Check the predefined remote upgrade directory for a JAR file.

        Returns:
            Remote path to the upgrade file.

        Raises:
            PreCheckError: If no upgrade file is found in the upgrade directory.
        """
        upgrade_dir = self._env_config["goanywhere"]["upgrade_dir"]
        self._logger.info(f"Checking remote upgrade directory: {upgrade_dir}")

        remote_jar_path = f"{upgrade_dir}/ga_upgrade.jar"

        stdout, stderr, return_code = self._ssh.execute(
            f"test -f {remote_jar_path} && echo EXISTS || echo NOT_FOUND",
            stream_output=False,
        )

        if stdout.strip() != "EXISTS":
            raise PreCheckError(
                f"Upgrade file not found: {remote_jar_path}. "
                "Use --upgrade-file to specify a local JAR to upload."
            )

        # Check file age on remote host via stat
        stdout, stderr, return_code = self._ssh.execute(
            f"stat -c '%Y' {remote_jar_path} 2>/dev/null || "
            f"stat -f '%m' {remote_jar_path} 2>/dev/null || echo 'UNKNOWN'",
            stream_output=False,
        )
        mtime_raw = stdout.strip()

        if mtime_raw != "UNKNOWN":
            try:
                file_mtime = int(mtime_raw)
                file_modified_date = datetime.fromtimestamp(file_mtime)
                file_age_days = (datetime.now() - file_modified_date).days

                if file_age_days > _MAX_UPGRADE_FILE_AGE_DAYS:
                    raise PreCheckError(
                        f"Remote upgrade file is {file_age_days} days old "
                        f"(modified {file_modified_date:%Y-%m-%d}). "
                        f"Maximum allowed age is {_MAX_UPGRADE_FILE_AGE_DAYS} days. "
                        f"This may be a stale file from a previous upgrade."
                    )

                self._logger.info(
                    f"  Remote upgrade file found: {remote_jar_path} "
                    f"(modified {file_modified_date:%Y-%m-%d}, {file_age_days}d ago)"
                )
            except ValueError:
                self._logger.warning(
                    f"  Could not parse file modification time: '{mtime_raw}'"
                )
                self._logger.info(f"  Remote upgrade file found: {remote_jar_path}")
        else:
            self._logger.warning("  Could not determine remote file age, skipping age check")
            self._logger.info(f"  Remote upgrade file found: {remote_jar_path}")

        # Check file ownership and permissions
        stdout, stderr, return_code = self._ssh.execute(
            f"stat -c '%U %G %a' {remote_jar_path} 2>/dev/null || "
            f"stat -f '%Su %Sg %Lp' {remote_jar_path} 2>/dev/null || echo 'UNKNOWN'",
            stream_output=False,
        )
        stat_raw = stdout.strip()

        if stat_raw != "UNKNOWN":
            parts = stat_raw.split()
            if len(parts) >= 3:
                file_owner = parts[0]
                file_group = parts[1]
                file_perms = parts[2]

                if file_owner != "root":
                    raise PreCheckError(
                        f"Upgrade file is owned by '{file_owner}' but GoAnywhere "
                        f"runs as root. Expected owner: root. "
                        f"Fix with: sudo chown root:root {remote_jar_path}"
                    )

                if file_perms not in ("644", "664", "744", "755"):
                    raise PreCheckError(
                        f"Upgrade file has unexpected permissions: {file_perms}. "
                        f"Expected 644. "
                        f"Fix with: sudo chmod 644 {remote_jar_path}"
                    )

                self._logger.info(
                    f"  Ownership/permissions OK "
                    f"(owner={file_owner}, group={file_group}, mode={file_perms})"
                )
            else:
                self._logger.warning(
                    f"  Could not parse file stat output: '{stat_raw}'"
                )
        else:
            self._logger.warning(
                "  Could not determine file ownership, skipping ownership check"
            )

        return remote_jar_path

    # ------------------------------------------------------------------
    # Run all checks
    # ------------------------------------------------------------------

    def run_all(
        self,
        upgrade_file_path: Optional[str] = None,
        minimum_free_mb: int = 2048,
    ) -> Dict[str, Any]:
        """Execute all pre-upgrade checks in sequence.

        Args:
            upgrade_file_path: Optional local path to the upgrade JAR.
            minimum_free_mb: Minimum required disk space in MB.

        Returns:
            Dict with check results: ``current_version``, ``upgrade_file``,
            ``disk_space_mb``, ``aws_identity``.

        Raises:
            PreCheckError: If any individual check fails.
        """
        self._logger.info("=" * 50)
        self._logger.info("RUNNING PRE-UPGRADE CHECKS")
        self._logger.info("=" * 50)

        self.check_ssh_connectivity()
        aws_identity = self.check_aws_credentials()
        disk_space_mb = self.check_disk_space(minimum_free_mb)
        self.check_goanywhere_running()
        current_version = self.check_current_version()
        upgrade_file = self.check_upgrade_file(upgrade_file_path)

        self._logger.info("=" * 50)
        self._logger.info("ALL PRE-UPGRADE CHECKS PASSED")
        self._logger.info("=" * 50)

        return {
            "current_version": current_version,
            "upgrade_file": upgrade_file,
            "disk_space_mb": disk_space_mb,
            "aws_identity": aws_identity,
        }
