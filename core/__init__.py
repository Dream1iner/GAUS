"""
GAUS - GoAnywhere Upgrade System

Core modules for automating GoAnywhere MFT upgrade workflows.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Optional, Tuple

if TYPE_CHECKING:
    from core.ssh_manager import SSHManager

__version__ = "1.2.0"


def format_ga_version(raw_version: str) -> str:
    """Format a compact GoAnywhere version string into dotted notation.

    Args:
        raw_version: Version string like ``784`` or ``7.8.4``.

    Returns:
        Dotted version string like ``7.8.4``.

    Examples:
        >>> format_ga_version("784")
        '7.8.4'
        >>> format_ga_version("7.8.4")
        '7.8.4'
    """
    if "." in raw_version:
        return raw_version

    return ".".join(raw_version)


def detect_version_from_upgrade_logs(
    ssh_manager: SSHManager,
    upgrade_log_dir: str,
) -> Tuple[Optional[str], Optional[str]]:
    """Parse the GoAnywhere version from upgrade log filenames on a remote host.

    Looks for the most recent file matching ``upgrade_<digits>_*.log``
    in the given directory and extracts the version number.

    Args:
        ssh_manager: Connected SSH manager for the target host.
        upgrade_log_dir: Remote directory containing upgrade logs.

    Returns:
        Tuple of (formatted_version, latest_log_path), or (None, None)
        if no logs are found or the version cannot be parsed.
    """
    stdout, _, _ = ssh_manager.execute(
        f"ls -1t {upgrade_log_dir}/upgrade_*.log 2>/dev/null || echo NO_LOGS",
        stream_output=False,
    )

    if stdout.strip() == "NO_LOGS":
        return None, None

    latest_log = stdout.strip().splitlines()[0].strip()
    version_match = re.search(r"upgrade_(\d+)_", latest_log)

    if not version_match:
        return None, latest_log

    return format_ga_version(version_match.group(1)), latest_log
