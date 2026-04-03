"""
GAUS Slack Notifier

Sends Slack webhook notifications on upgrade success or failure.
Notification failures are logged but never break the upgrade workflow.

Author: Murat Osmanov
"""

from typing import Any, Dict, List, Optional

import requests

from core.log_manager import SlackNotificationError, get_logger


class SlackNotifier:
    """Sends formatted Slack messages via an incoming webhook.

    Args:
        webhook_url: Slack incoming webhook URL.
    """

    def __init__(self, webhook_url: Optional[str] = None) -> None:
        self._webhook_url = webhook_url
        self._logger = get_logger()

    @property
    def is_configured(self) -> bool:
        """Return True if a webhook URL has been set."""
        return bool(self._webhook_url)

    # ------------------------------------------------------------------
    # Core send
    # ------------------------------------------------------------------

    def _send_message(self, payload: Dict[str, Any]) -> None:
        """Post a JSON payload to the Slack webhook.

        Args:
            payload: Slack message payload dict.

        Raises:
            SlackNotificationError: If the request fails.
        """
        if not self.is_configured:
            self._logger.debug("Slack webhook not configured, skipping notification")
            return

        try:
            response = requests.post(
                self._webhook_url,
                json=payload,
                timeout=10,
            )
            if response.status_code != 200:
                raise SlackNotificationError(
                    f"Slack returned HTTP {response.status_code}: {response.text}"
                )
            self._logger.info("Slack notification sent successfully")
        except requests.RequestException as exc:
            raise SlackNotificationError(f"Slack notification failed: {exc}") from exc

    # ------------------------------------------------------------------
    # Public notification methods
    # ------------------------------------------------------------------

    def notify_success(
        self,
        environment_name: str,
        old_version: str,
        new_version: str,
        duration_seconds: float,
        backup_ids: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Send a success notification to Slack.

        Notification failures are logged as warnings but do NOT raise.

        Args:
            environment_name: Environment label (e.g. ``nonprod``).
            old_version: GoAnywhere version before upgrade.
            new_version: GoAnywhere version after upgrade.
            duration_seconds: Total upgrade duration.
            backup_ids: Optional dict with ``ami_id``, ``ebs_snapshot_ids``,
                ``rds_snapshot_id``.
        """
        duration_display = _format_duration(duration_seconds)

        fields: List[Dict[str, Any]] = [
            {"title": "Environment", "value": environment_name, "short": True},
            {"title": "Duration", "value": duration_display, "short": True},
            {"title": "Old Version", "value": old_version, "short": True},
            {"title": "New Version", "value": new_version, "short": True},
        ]

        if backup_ids:
            backup_text_lines = [f"AMI: `{backup_ids.get('ami_id', 'N/A')}`"]
            for snapshot_id in backup_ids.get("ebs_snapshot_ids", []):
                backup_text_lines.append(f"EBS: `{snapshot_id}`")
            backup_text_lines.append(
                f"RDS: `{backup_ids.get('rds_snapshot_id', 'N/A')}`"
            )
            fields.append({
                "title": "Backup IDs",
                "value": "\n".join(backup_text_lines),
                "short": False,
            })

        payload = {
            "attachments": [
                {
                    "color": "#36a64f",
                    "title": f"GoAnywhere Upgrade Succeeded ({environment_name})",
                    "fields": fields,
                    "footer": "GAUS — GoAnywhere Upgrade System",
                }
            ]
        }

        try:
            self._send_message(payload)
        except SlackNotificationError as exc:
            self._logger.warning(f"Failed to send Slack success notification: {exc}")

    def notify_failure(
        self,
        environment_name: str,
        failed_step: str,
        error_details: str,
        backup_ids: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Send a failure notification to Slack.

        Notification failures are logged as warnings but do NOT raise.

        Args:
            environment_name: Environment label.
            failed_step: Description of the step that failed.
            error_details: Error message or traceback excerpt.
            backup_ids: Optional backup IDs for rollback reference.
        """
        fields: List[Dict[str, Any]] = [
            {"title": "Environment", "value": environment_name, "short": True},
            {"title": "Failed Step", "value": failed_step, "short": True},
            {"title": "Error", "value": f"```{error_details[:500]}```", "short": False},
        ]

        if backup_ids:
            rollback_lines = [
                f"AMI: `{backup_ids.get('ami_id', 'N/A')}`",
                f"RDS: `{backup_ids.get('rds_snapshot_id', 'N/A')}`",
            ]
            fields.append({
                "title": "Rollback Resources",
                "value": "\n".join(rollback_lines),
                "short": False,
            })

        payload = {
            "attachments": [
                {
                    "color": "#ff0000",
                    "title": f"GoAnywhere Upgrade FAILED ({environment_name})",
                    "fields": fields,
                    "footer": "GAUS — GoAnywhere Upgrade System",
                }
            ]
        }

        try:
            self._send_message(payload)
        except SlackNotificationError as exc:
            self._logger.warning(f"Failed to send Slack failure notification: {exc}")

    def notify_upgrade_summary(
        self,
        environment_name: str,
        push_file_result: Optional[Dict[str, Any]] = None,
        status_result: Optional[Dict[str, Any]] = None,
        pre_check_result: Optional[Dict[str, Any]] = None,
        backup_result: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Send a single upgrade summary message to Slack.

        Aggregates results from the push-file, status, pre-check, and
        backup operations into one message.  Missing sections (operations
        not yet run) are shown as "Not available".

        Notification failures are logged as warnings but do NOT raise.

        Args:
            environment_name: Environment label (e.g. ``nonprod``).
            push_file_result: Result dict from the push-file operation.
            status_result: Result dict from the status operation.
            pre_check_result: Result dict from the pre-check operation.
            backup_result: Result dict from the backup operation.
        """
        sections: List[str] = []

        # --- Upgrade File ---
        sections.append("*Upgrade File*")
        if push_file_result:
            filename = push_file_result.get("original_filename", "N/A")
            size_mb = push_file_result.get("size_mb", "?")
            remote_path = push_file_result.get("remote_path", "N/A")
            sections.append(f"   `{filename}` ({size_mb} MB)")
            sections.append(f"   → `{remote_path}`")
        else:
            sections.append("   _Not available_")

        # --- EC2 Status ---
        sections.append("")
        sections.append("*EC2 Status*")
        if status_result:
            sections.append(f"   Host: `{status_result.get('host', 'N/A')}`")
            sections.append(f"   User: `{status_result.get('user', 'N/A')}`")
            sections.append(f"   Version: `{status_result.get('version', 'N/A')}`")
        else:
            sections.append("   _Not available_")

        # --- Pre-Check ---
        sections.append("")
        sections.append("*Pre-Check*")
        if pre_check_result:
            sections.append(
                f"   Current version: `{pre_check_result.get('current_version', 'N/A')}`"
            )
            sections.append(
                f"   Upgrade file: `{pre_check_result.get('upgrade_file', 'N/A')}`"
            )
            disk_space_mb = pre_check_result.get("disk_space_mb")
            if disk_space_mb is not None:
                disk_space_display = f"{disk_space_mb / 1024:.1f} GB" if disk_space_mb >= 1024 else f"{disk_space_mb} MB"
                sections.append(f"   Disk space: `{disk_space_display}` free")
        else:
            sections.append("   _Not available_")

        # --- AWS Backups ---
        sections.append("")
        sections.append("*AWS Backups*")
        if backup_result:
            ami_id = backup_result.get("ami_id", "N/A")
            ec2_name = backup_result.get("ec2_name", "")
            ami_label = f"`{ami_id}`"
            if ec2_name:
                ami_label += f" ({ec2_name})"
            sections.append(f"   AMI: {ami_label}")

            for volume_detail in backup_result.get("ebs_volumes", []):
                snapshot_id = volume_detail.get("snapshot_id", "N/A")
                volume_name = volume_detail.get("volume_name", "")
                volume_id = volume_detail.get("volume_id", "")
                sections.append(
                    f"   EBS: `{snapshot_id}` ← {volume_name} ({volume_id})"
                )

            rds_snapshot_id = backup_result.get("rds_snapshot_id", "N/A")
            rds_source = backup_result.get("rds_source", "")
            sections.append(f"   RDS: `{rds_snapshot_id}` ← {rds_source}")
        else:
            sections.append("   _Not available_")

        message_body = "\n".join(sections)

        payload = {
            "attachments": [
                {
                    "color": "#2196f3",
                    "title": f"GAUS — {environment_name} Upgrade Summary",
                    "text": message_body,
                    "mrkdwn_in": ["text"],
                    "footer": "GAUS — GoAnywhere Upgrade System",
                }
            ]
        }

        try:
            self._send_message(payload)
        except SlackNotificationError as exc:
            self._logger.warning(f"Failed to send Slack upgrade summary: {exc}")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _format_duration(seconds: float) -> str:
    """Format seconds into a human-readable duration string.

    Args:
        seconds: Duration in seconds.

    Returns:
        Formatted string like ``5m 32s`` or ``1h 12m``.
    """
    total_seconds = int(seconds)
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    remaining_seconds = total_seconds % 60

    if hours > 0:
        return f"{hours}h {minutes}m"
    if minutes > 0:
        return f"{minutes}m {remaining_seconds}s"
    return f"{remaining_seconds}s"
