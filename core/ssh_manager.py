"""
GAUS SSH Manager

Manages SSH connections to EC2 instances using paramiko.  Provides remote
command execution with streaming output, SCP file transfers, retry logic,
and context-manager support.

Author: Murat Osmanov
"""

import os
import time
from pathlib import Path
from typing import Optional, Tuple

import paramiko

from core.log_manager import SSHConnectionError, get_logger


class SSHManager:
    """SSH connection manager for remote GoAnywhere EC2 instances.

    Supports context-manager usage::

        with SSHManager(host, user, key_path) as ssh:
            stdout, stderr, rc = ssh.execute("uname -a")

    Args:
        host: Remote hostname or IP address.
        user: SSH username.
        key_path: Path to PEM private key file.
        port: SSH port (default 22).
        connection_timeout_seconds: Timeout for the initial TCP connection.
        command_timeout_seconds: Default timeout for remote commands.
        retry_attempts: Number of connection retries on failure.
        retry_backoff_base_seconds: Base seconds for exponential backoff.
    """

    def __init__(
        self,
        host: str,
        user: str,
        key_path: str,
        port: int = 22,
        connection_timeout_seconds: int = 30,
        command_timeout_seconds: int = 300,
        retry_attempts: int = 3,
        retry_backoff_base_seconds: int = 2,
    ) -> None:
        self.host = host
        self.user = user
        self.key_path = str(Path(key_path).expanduser())
        self.port = port
        self.connection_timeout_seconds = connection_timeout_seconds
        self.command_timeout_seconds = command_timeout_seconds
        self.retry_attempts = retry_attempts
        self.retry_backoff_base_seconds = retry_backoff_base_seconds
        self._client: Optional[paramiko.SSHClient] = None
        self._logger = get_logger()

    # ------------------------------------------------------------------
    # Context manager
    # ------------------------------------------------------------------

    def __enter__(self) -> "SSHManager":
        self.connect()
        return self

    def __exit__(self, exc_type: type, exc_val: Exception, exc_tb: object) -> None:
        self.disconnect()

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def connect(self) -> None:
        """Open an SSH connection with retry and exponential backoff.

        Raises:
            SSHConnectionError: If all retry attempts are exhausted.
        """
        if self._client is not None:
            return

        if not os.path.isfile(self.key_path):
            raise SSHConnectionError(f"SSH key file not found: {self.key_path}")

        last_exception: Optional[Exception] = None

        for attempt in range(1, self.retry_attempts + 1):
            try:
                client = paramiko.SSHClient()
                client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                client.connect(
                    hostname=self.host,
                    port=self.port,
                    username=self.user,
                    key_filename=self.key_path,
                    timeout=self.connection_timeout_seconds,
                    allow_agent=False,
                    look_for_keys=False,
                )
                self._client = client
                self._logger.info(f"SSH connected to {self.user}@{self.host}:{self.port}")
                return
            except paramiko.AuthenticationException as exc:
                # No point retrying auth failures
                raise SSHConnectionError(
                    f"SSH authentication failed for {self.user}@{self.host}: {exc}"
                ) from exc
            except Exception as exc:
                last_exception = exc
                if attempt < self.retry_attempts:
                    wait_seconds = self.retry_backoff_base_seconds ** attempt
                    self._logger.warning(
                        f"SSH connection attempt {attempt}/{self.retry_attempts} failed: {exc}. "
                        f"Retrying in {wait_seconds}s..."
                    )
                    time.sleep(wait_seconds)

        raise SSHConnectionError(
            f"SSH connection to {self.host} failed after {self.retry_attempts} attempts: "
            f"{last_exception}"
        ) from last_exception

    def disconnect(self) -> None:
        """Close the SSH connection if open."""
        if self._client is not None:
            self._client.close()
            self._client = None
            self._logger.info(f"SSH disconnected from {self.host}")

    @property
    def is_connected(self) -> bool:
        """Return True if the SSH transport is active."""
        if self._client is None:
            return False
        transport = self._client.get_transport()
        return transport is not None and transport.is_active()

    # ------------------------------------------------------------------
    # Remote command execution
    # ------------------------------------------------------------------

    def execute(
        self,
        command: str,
        timeout_seconds: Optional[int] = None,
        stream_output: bool = True,
    ) -> Tuple[str, str, int]:
        """Execute a command on the remote host.

        Args:
            command: Shell command to run.
            timeout_seconds: Override the default command timeout.
            stream_output: If True, log stdout lines as they arrive.

        Returns:
            Tuple of (stdout, stderr, return_code).

        Raises:
            SSHConnectionError: If not connected or the command times out.
        """
        if not self.is_connected:
            raise SSHConnectionError("SSH client is not connected")

        effective_timeout = timeout_seconds or self.command_timeout_seconds
        self._logger.info(f"SSH exec [{self.host}]: {command}")

        try:
            stdin, stdout_channel, stderr_channel = self._client.exec_command(
                command, timeout=effective_timeout
            )
            stdin.close()

            stdout_lines: list[str] = []
            stderr_lines: list[str] = []

            # Read stdout with optional streaming
            for line in stdout_channel:
                stripped_line = line.rstrip("\n")
                stdout_lines.append(stripped_line)
                if stream_output:
                    self._logger.info(f"  [stdout] {stripped_line}")

            for line in stderr_channel:
                stripped_line = line.rstrip("\n")
                stderr_lines.append(stripped_line)
                if stream_output:
                    self._logger.info(f"  [stderr] {stripped_line}")

            return_code = stdout_channel.channel.recv_exit_status()

            stdout_text = "\n".join(stdout_lines)
            stderr_text = "\n".join(stderr_lines)

            if return_code != 0:
                self._logger.warning(
                    f"Command exited with code {return_code}: {command}"
                )

            return stdout_text, stderr_text, return_code

        except paramiko.SSHException as exc:
            raise SSHConnectionError(
                f"SSH command execution failed on {self.host}: {exc}"
            ) from exc

    def execute_checked(
        self,
        command: str,
        timeout_seconds: Optional[int] = None,
        error_message: Optional[str] = None,
    ) -> Tuple[str, str]:
        """Execute a command and raise on non-zero exit code.

        Args:
            command: Shell command to run.
            timeout_seconds: Override the default command timeout.
            error_message: Custom error message prefix on failure.

        Returns:
            Tuple of (stdout, stderr).

        Raises:
            SSHConnectionError: If the command exits with a non-zero code.
        """
        stdout, stderr, return_code = self.execute(command, timeout_seconds)
        if return_code != 0:
            prefix = error_message or f"Command failed (exit {return_code})"
            raise SSHConnectionError(
                f"{prefix}: {command}\nstdout: {stdout}\nstderr: {stderr}"
            )
        return stdout, stderr

    # ------------------------------------------------------------------
    # SCP file transfer
    # ------------------------------------------------------------------

    def upload_file(self, local_path: str, remote_path: str) -> None:
        """Upload a local file to the remote host via SFTP.

        Args:
            local_path: Absolute path to the local file.
            remote_path: Destination path on the remote host.

        Raises:
            SSHConnectionError: If not connected or the transfer fails.
        """
        if not self.is_connected:
            raise SSHConnectionError("SSH client is not connected")

        resolved_local_path = str(Path(local_path).expanduser().resolve())
        if not os.path.isfile(resolved_local_path):
            raise SSHConnectionError(f"Local file not found: {resolved_local_path}")

        sftp = None
        try:
            sftp = self._client.open_sftp()
            file_size_bytes = os.path.getsize(resolved_local_path)
            file_size_mb = file_size_bytes / (1024 * 1024)
            self._logger.info(
                f"Uploading {resolved_local_path} ({file_size_mb:.1f} MB) -> "
                f"{self.host}:{remote_path}"
            )

            last_reported_percent = [0]

            def _progress_callback(bytes_transferred: int, total_bytes: int) -> None:
                if total_bytes == 0:
                    return
                percent = int(bytes_transferred * 100 / total_bytes)
                if percent >= last_reported_percent[0] + 10:
                    last_reported_percent[0] = (percent // 10) * 10
                    transferred_mb = bytes_transferred / (1024 * 1024)
                    total_mb = total_bytes / (1024 * 1024)
                    self._logger.info(
                        f"Upload progress: {last_reported_percent[0]}% "
                        f"({transferred_mb:.1f} / {total_mb:.1f} MB)"
                    )

            sftp.put(resolved_local_path, remote_path, callback=_progress_callback)
            self._logger.info("Upload complete (100%)")
        except Exception as exc:
            raise SSHConnectionError(
                f"File upload failed ({resolved_local_path} -> {self.host}:{remote_path}): {exc}"
            ) from exc
        finally:
            if sftp is not None:
                sftp.close()

    def download_file(self, remote_path: str, local_path: str) -> None:
        """Download a file from the remote host via SFTP.

        Args:
            remote_path: Path to the file on the remote host.
            local_path: Destination path on the local machine.

        Raises:
            SSHConnectionError: If not connected or the transfer fails.
        """
        if not self.is_connected:
            raise SSHConnectionError("SSH client is not connected")

        sftp = None
        try:
            sftp = self._client.open_sftp()
            self._logger.info(
                f"Downloading {self.host}:{remote_path} -> {local_path}"
            )
            sftp.get(remote_path, local_path)
            self._logger.info("Download complete")
        except Exception as exc:
            raise SSHConnectionError(
                f"File download failed ({self.host}:{remote_path} -> {local_path}): {exc}"
            ) from exc
        finally:
            if sftp is not None:
                sftp.close()
