"""
GAUS AWS Manager

Manages AWS backup operations for GoAnywhere upgrades: EC2 AMI creation,
EBS volume snapshots, and RDS database snapshots.  All resources are tagged
for traceability and rollback.

Author: Murat Osmanov
"""

import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from core.log_manager import AWSOperationError, get_logger


class AWSManager:
    """Manages AWS backup and tagging operations for GoAnywhere upgrades.

    Args:
        instance_id: EC2 instance ID to create AMI from.
        ebs_volume_ids: List of EBS volume IDs to snapshot.
        rds_instance_identifier: RDS instance identifier to snapshot.
        environment_name: Environment label (e.g. ``nonprod``, ``prod``).
        aws_profile: AWS CLI profile name (optional).
        aws_region: AWS region.
        ami_wait_timeout_seconds: Max seconds to wait for AMI availability.
        snapshot_wait_timeout_seconds: Max seconds to wait for EBS snapshots.
        rds_snapshot_wait_timeout_seconds: Max seconds to wait for RDS snapshot.
        mandatory_tags: Organization-required tags applied to every resource.
        ec2_name: Human-readable EC2 instance name for descriptions.
        ebs_volume_names: Mapping of volume ID to human-readable name.
        rds_cluster_identifier: Aurora cluster identifier (for descriptions).
    """

    def __init__(
        self,
        instance_id: str,
        ebs_volume_ids: List[str],
        rds_instance_identifier: str,
        environment_name: str,
        aws_profile: Optional[str] = None,
        aws_region: str = "us-west-1",   # us-west-1 here is the default region for AWS and should be changed to reflect actual region
        ami_wait_timeout_seconds: int = 600,
        snapshot_wait_timeout_seconds: int = 600,
        rds_snapshot_wait_timeout_seconds: int = 900,
        mandatory_tags: Optional[Dict[str, str]] = None,
        ec2_name: str = "",
        ebs_volume_names: Optional[Dict[str, str]] = None,
        rds_cluster_identifier: str = "",
    ) -> None:
        self.instance_id = instance_id
        self.ebs_volume_ids = ebs_volume_ids
        self.rds_instance_identifier = rds_instance_identifier
        self.rds_cluster_identifier = rds_cluster_identifier
        self.environment_name = environment_name
        self.ec2_name = ec2_name
        self.ebs_volume_names = ebs_volume_names or {}
        self.ami_wait_timeout_seconds = ami_wait_timeout_seconds
        self.snapshot_wait_timeout_seconds = snapshot_wait_timeout_seconds
        self.rds_snapshot_wait_timeout_seconds = rds_snapshot_wait_timeout_seconds
        self._mandatory_tags = mandatory_tags or {}
        self._logger = get_logger()

        session_kwargs: Dict[str, str] = {"region_name": aws_region}
        if aws_profile:
            session_kwargs["profile_name"] = aws_profile

        self._session = boto3.Session(**session_kwargs)
        self._ec2_client = self._session.client("ec2")
        self._rds_client = self._session.client("rds")
        self._sts_client = self._session.client("sts")

    # ------------------------------------------------------------------
    # Credential verification
    # ------------------------------------------------------------------

    def verify_credentials(self) -> Dict[str, str]:
        """Verify AWS credentials are valid via STS GetCallerIdentity.

        Returns:
            Dict with ``Account``, ``Arn``, and ``UserId``.

        Raises:
            AWSOperationError: If credentials are invalid or expired.
        """
        try:
            identity = self._sts_client.get_caller_identity()
            self._logger.info(
                f"AWS identity verified: {identity['Arn']} (account {identity['Account']})"
            )
            return {
                "Account": identity["Account"],
                "Arn": identity["Arn"],
                "UserId": identity["UserId"],
            }
        except (BotoCoreError, ClientError) as exc:
            raise AWSOperationError(f"AWS credential verification failed: {exc}") from exc

    # ------------------------------------------------------------------
    # Tagging helper
    # ------------------------------------------------------------------

    def _build_tags(self, resource_type: str, ga_version: str = "") -> List[Dict[str, str]]:
        """Build a standard set of AWS tags for a backup resource.

        Args:
            resource_type: Short label like ``ami``, ``ebs-snapshot``, ``rds-snapshot``.
            ga_version: GoAnywhere version string (may be empty pre-upgrade).

        Returns:
            List of ``{"Key": ..., "Value": ...}`` dicts.
        """
        timestamp_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
        name_value = f"gaus-{self.environment_name}-{resource_type}-{timestamp_tag}"

        tags = [
            {"Key": "Name", "Value": name_value},
            {"Key": "created-by", "Value": "gaus"},
            {"Key": "timestamp", "Value": timestamp_tag},
            {"Key": "resource-type", "Value": resource_type},
        ]
        if ga_version:
            tags.append({"Key": "ga-version", "Value": ga_version})

        # Append organization-mandatory tags from config
        for tag_key, tag_value in self._mandatory_tags.items():
            tags.append({"Key": tag_key, "Value": tag_value})

        return tags

    # ------------------------------------------------------------------
    # EC2 AMI
    # ------------------------------------------------------------------

    def create_ami(self, ga_version: str = "") -> str:
        """Create an AMI from the EC2 instance (no reboot).

        Args:
            ga_version: Current GoAnywhere version for tagging.

        Returns:
            The AMI ID.

        Raises:
            AWSOperationError: If the API call fails.
        """
        backup_timestamp = datetime.now(timezone.utc)
        timestamp_label = backup_timestamp.strftime("%Y%m%d-%H%M%S")
        timestamp_display = backup_timestamp.strftime("%Y-%m-%d %H:%M:%S UTC")
        ami_name = f"gaus-{self.environment_name}-{timestamp_label}"
        source_label = self.ec2_name or self.instance_id

        try:
            response = self._ec2_client.create_image(
                InstanceId=self.instance_id,
                Name=ami_name,
                Description=(
                    f"{timestamp_display} | AMI backup of {source_label} "
                    f"({self.instance_id}) | env={self.environment_name} | "
                    f"version={ga_version or 'unknown'}"
                ),
                NoReboot=True,
                TagSpecifications=[
                    {
                        "ResourceType": "image",
                        "Tags": self._build_tags("ami", ga_version),
                    }
                ],
            )
            ami_id = response["ImageId"]
            self._logger.info(
                f"AMI creation initiated: {ami_id} | "
                f"Name: {ami_name} | "
                f"Source: {source_label} ({self.instance_id})"
            )
            return ami_id
        except (BotoCoreError, ClientError) as exc:
            raise AWSOperationError(f"Failed to create AMI for {self.instance_id}: {exc}") from exc

    def wait_for_ami(self, ami_id: str) -> None:
        """Poll until the AMI reaches ``available`` state.

        Args:
            ami_id: The AMI ID to wait on.

        Raises:
            AWSOperationError: If the AMI does not become available within the timeout.
        """
        self._logger.info(f"Waiting for AMI {ami_id} to become available...")
        poll_interval_seconds = 15
        elapsed_seconds = 0

        while elapsed_seconds < self.ami_wait_timeout_seconds:
            try:
                response = self._ec2_client.describe_images(ImageIds=[ami_id])
                images = response.get("Images", [])
                if not images:
                    raise AWSOperationError(f"AMI {ami_id} not found (may have been deregistered)")
                state = images[0]["State"]
                if state == "available":
                    self._logger.info(f"AMI {ami_id} is now available")
                    return
                if state == "failed":
                    raise AWSOperationError(f"AMI {ami_id} entered 'failed' state")
                self._logger.debug(f"AMI {ami_id} state: {state} ({elapsed_seconds}s elapsed)")
            except (BotoCoreError, ClientError) as exc:
                raise AWSOperationError(f"Error checking AMI {ami_id} state: {exc}") from exc

            time.sleep(poll_interval_seconds)
            elapsed_seconds += poll_interval_seconds

        raise AWSOperationError(
            f"AMI {ami_id} did not become available within {self.ami_wait_timeout_seconds}s"
        )

    # ------------------------------------------------------------------
    # EBS Snapshots
    # ------------------------------------------------------------------

    def create_ebs_snapshots(self, ga_version: str = "") -> List[str]:
        """Create EBS snapshots for all configured volumes.

        Args:
            ga_version: Current GoAnywhere version for tagging.

        Returns:
            List of snapshot IDs.

        Raises:
            AWSOperationError: If any snapshot creation fails.
        """
        snapshot_ids: List[str] = []
        backup_timestamp = datetime.now(timezone.utc)
        timestamp_label = backup_timestamp.strftime("%Y-%m-%d_%H-%M-%S")
        timestamp_display = backup_timestamp.strftime("%Y-%m-%d %H:%M:%S")

        for volume_id in self.ebs_volume_ids:
            volume_name = self.ebs_volume_names.get(volume_id, volume_id)
            snapshot_name_tag = f"gaus-{self.environment_name}-ebs-snapshot-{timestamp_label}"
            try:
                response = self._ec2_client.create_snapshot(
                    VolumeId=volume_id,
                    Description=(
                        f"{timestamp_display} | EBS backup of {volume_name} "
                        f"({volume_id}) | env={self.environment_name}"
                    ),
                    TagSpecifications=[
                        {
                            "ResourceType": "snapshot",
                            "Tags": self._build_tags("ebs-snapshot", ga_version),
                        }
                    ],
                )
                snapshot_id = response["SnapshotId"]
                snapshot_ids.append(snapshot_id)
                self._logger.info(
                    f"EBS snapshot initiated: {snapshot_id} | "
                    f"Name: {snapshot_name_tag} | "
                    f"Source: {volume_name} ({volume_id})"
                )
            except (BotoCoreError, ClientError) as exc:
                raise AWSOperationError(
                    f"Failed to create snapshot for volume {volume_id}: {exc}"
                ) from exc

        return snapshot_ids

    def wait_for_ebs_snapshots(self, snapshot_ids: List[str]) -> None:
        """Poll until all EBS snapshots reach ``completed`` state.

        Args:
            snapshot_ids: List of snapshot IDs to wait on.

        Raises:
            AWSOperationError: If snapshots don't complete within the timeout.
        """
        if not snapshot_ids:
            return

        self._logger.info(f"Waiting for {len(snapshot_ids)} EBS snapshot(s) to complete...")
        poll_interval_seconds = 15
        elapsed_seconds = 0

        while elapsed_seconds < self.snapshot_wait_timeout_seconds:
            try:
                response = self._ec2_client.describe_snapshots(SnapshotIds=snapshot_ids)
                all_completed = True
                for snapshot in response["Snapshots"]:
                    if snapshot["State"] == "error":
                        raise AWSOperationError(
                            f"EBS snapshot {snapshot['SnapshotId']} entered 'error' state"
                        )
                    if snapshot["State"] != "completed":
                        all_completed = False
                        self._logger.debug(
                            f"Snapshot {snapshot['SnapshotId']}: {snapshot['State']} "
                            f"({snapshot.get('Progress', '?')})"
                        )
                if all_completed:
                    self._logger.info("All EBS snapshots completed")
                    return
            except (BotoCoreError, ClientError) as exc:
                raise AWSOperationError(f"Error checking EBS snapshot state: {exc}") from exc

            time.sleep(poll_interval_seconds)
            elapsed_seconds += poll_interval_seconds

        raise AWSOperationError(
            f"EBS snapshots did not complete within {self.snapshot_wait_timeout_seconds}s"
        )

    # ------------------------------------------------------------------
    # Aurora / RDS Snapshot
    # ------------------------------------------------------------------

    def create_rds_snapshot(self, ga_version: str = "") -> str:
        """Create a manual Aurora cluster snapshot or standard RDS snapshot.

        Uses the Aurora ``create_db_cluster_snapshot`` API when a
        ``rds_cluster_identifier`` is configured, otherwise falls back
        to the standard ``create_db_snapshot`` API.

        Args:
            ga_version: Current GoAnywhere version for tagging.

        Returns:
            The snapshot identifier.

        Raises:
            AWSOperationError: If the API call fails.
        """
        backup_timestamp = datetime.now(timezone.utc)
        timestamp_label = backup_timestamp.strftime("%Y%m%d-%H%M%S")
        snapshot_identifier = f"gaus-{self.environment_name}-{timestamp_label}"
        tags = self._build_tags("rds-snapshot", ga_version)

        if self.rds_cluster_identifier:
            return self._create_aurora_cluster_snapshot(
                snapshot_identifier, tags
            )
        return self._create_standard_rds_snapshot(
            snapshot_identifier, tags
        )

    def _create_aurora_cluster_snapshot(
        self,
        snapshot_identifier: str,
        tags: List[Dict[str, str]],
    ) -> str:
        """Create an Aurora cluster snapshot.

        Args:
            snapshot_identifier: Unique name for the snapshot.
            tags: List of AWS tag dicts.

        Returns:
            The snapshot identifier.

        Raises:
            AWSOperationError: If the API call fails.
        """
        try:
            self._rds_client.create_db_cluster_snapshot(
                DBClusterSnapshotIdentifier=snapshot_identifier,
                DBClusterIdentifier=self.rds_cluster_identifier,
                Tags=tags,
            )
            self._logger.info(
                f"Aurora cluster snapshot initiated: {snapshot_identifier} | "
                f"Source: {self.rds_cluster_identifier} "
                f"(instance: {self.rds_instance_identifier})"
            )
            return snapshot_identifier
        except (BotoCoreError, ClientError) as exc:
            raise AWSOperationError(
                f"Failed to create Aurora cluster snapshot for "
                f"{self.rds_cluster_identifier}: {exc}"
            ) from exc

    def _create_standard_rds_snapshot(
        self,
        snapshot_identifier: str,
        tags: List[Dict[str, str]],
    ) -> str:
        """Create a standard RDS instance snapshot (non-Aurora).

        Args:
            snapshot_identifier: Unique name for the snapshot.
            tags: List of AWS tag dicts.

        Returns:
            The snapshot identifier.

        Raises:
            AWSOperationError: If the API call fails.
        """
        try:
            self._rds_client.create_db_snapshot(
                DBSnapshotIdentifier=snapshot_identifier,
                DBInstanceIdentifier=self.rds_instance_identifier,
                Tags=tags,
            )
            self._logger.info(
                f"RDS snapshot initiated: {snapshot_identifier} | "
                f"Source: {self.rds_instance_identifier}"
            )
            return snapshot_identifier
        except (BotoCoreError, ClientError) as exc:
            raise AWSOperationError(
                f"Failed to create RDS snapshot for "
                f"{self.rds_instance_identifier}: {exc}"
            ) from exc

    def wait_for_rds_snapshot(self, snapshot_identifier: str) -> None:
        """Poll until the snapshot reaches ``available`` state.

        Automatically uses the Aurora cluster snapshot API when a
        ``rds_cluster_identifier`` is configured.

        Args:
            snapshot_identifier: The snapshot identifier to wait on.

        Raises:
            AWSOperationError: If the snapshot does not become available within the timeout.
        """
        is_aurora = bool(self.rds_cluster_identifier)
        snapshot_type_label = "Aurora cluster snapshot" if is_aurora else "RDS snapshot"

        self._logger.info(
            f"Waiting for {snapshot_type_label} {snapshot_identifier} to become available..."
        )
        poll_interval_seconds = 20
        elapsed_seconds = 0

        while elapsed_seconds < self.rds_snapshot_wait_timeout_seconds:
            try:
                status = self._poll_rds_snapshot_status(snapshot_identifier, is_aurora)
                if status == "available":
                    self._logger.info(
                        f"{snapshot_type_label} {snapshot_identifier} is now available"
                    )
                    return
                if status in ("failed", "error"):
                    raise AWSOperationError(
                        f"{snapshot_type_label} {snapshot_identifier} "
                        f"entered '{status}' state"
                    )
                self._logger.debug(
                    f"{snapshot_type_label} {snapshot_identifier}: "
                    f"{status} ({elapsed_seconds}s elapsed)"
                )
            except (BotoCoreError, ClientError) as exc:
                raise AWSOperationError(
                    f"Error checking {snapshot_type_label} "
                    f"{snapshot_identifier} state: {exc}"
                ) from exc

            time.sleep(poll_interval_seconds)
            elapsed_seconds += poll_interval_seconds

        raise AWSOperationError(
            f"{snapshot_type_label} {snapshot_identifier} did not become available "
            f"within {self.rds_snapshot_wait_timeout_seconds}s"
        )

    def _poll_rds_snapshot_status(
        self, snapshot_identifier: str, is_aurora: bool
    ) -> str:
        """Fetch the current status of a DB snapshot.

        Args:
            snapshot_identifier: The snapshot to check.
            is_aurora: If True, use the cluster snapshot API.

        Returns:
            The snapshot status string (e.g. ``creating``, ``available``).
        """
        if is_aurora:
            response = self._rds_client.describe_db_cluster_snapshots(
                DBClusterSnapshotIdentifier=snapshot_identifier
            )
            snapshots = response.get("DBClusterSnapshots", [])
            if not snapshots:
                raise AWSOperationError(
                    f"Aurora cluster snapshot {snapshot_identifier} not found"
                )
            return snapshots[0]["Status"]
        else:
            response = self._rds_client.describe_db_snapshots(
                DBSnapshotIdentifier=snapshot_identifier
            )
            snapshots = response.get("DBSnapshots", [])
            if not snapshots:
                raise AWSOperationError(
                    f"RDS snapshot {snapshot_identifier} not found"
                )
            return snapshots[0]["Status"]

    # ------------------------------------------------------------------
    # Full backup workflow
    # ------------------------------------------------------------------

    def create_all_backups(self, ga_version: str = "") -> Dict[str, Any]:
        """Create AMI, EBS snapshots, and RDS snapshot, then wait for all.

        Args:
            ga_version: Current GoAnywhere version for tagging.

        Returns:
            Dict with keys ``ami_id``, ``ebs_snapshot_ids``, ``rds_snapshot_id``.

        Raises:
            AWSOperationError: If any backup step fails.
        """
        step_pause_seconds = 5

        # Step 1: EC2 AMI
        self._logger.info("")
        self._logger.info("--- Step 1/3: EC2 AMI Backup ---")
        ami_id = self.create_ami(ga_version)
        self.wait_for_ami(ami_id)

        self._logger.info(f"Pausing {step_pause_seconds}s before next step...")
        time.sleep(step_pause_seconds)

        # Step 2: EBS Snapshots
        self._logger.info("")
        self._logger.info("--- Step 2/3: EBS Volume Snapshots ---")
        ebs_snapshot_ids = self.create_ebs_snapshots(ga_version)
        self.wait_for_ebs_snapshots(ebs_snapshot_ids)

        self._logger.info(f"Pausing {step_pause_seconds}s before next step...")
        time.sleep(step_pause_seconds)

        # Step 3: Aurora/RDS Snapshot
        self._logger.info("")
        self._logger.info("--- Step 3/3: Aurora/RDS Snapshot ---")
        rds_snapshot_id = self.create_rds_snapshot(ga_version)
        self.wait_for_rds_snapshot(rds_snapshot_id)

        # Build per-volume detail for the summary
        ebs_volume_details = []
        for volume_id, snapshot_id in zip(self.ebs_volume_ids, ebs_snapshot_ids):
            volume_name = self.ebs_volume_names.get(volume_id, volume_id)
            ebs_volume_details.append({
                "volume_id": volume_id,
                "volume_name": volume_name,
                "snapshot_id": snapshot_id,
            })

        rds_source_label = self.rds_cluster_identifier or self.rds_instance_identifier

        backup_summary = {
            "ami_id": ami_id,
            "ec2_name": self.ec2_name,
            "ec2_instance_id": self.instance_id,
            "ebs_snapshot_ids": ebs_snapshot_ids,
            "ebs_volumes": ebs_volume_details,
            "rds_snapshot_id": rds_snapshot_id,
            "rds_source": rds_source_label,
            "rds_instance_id": self.rds_instance_identifier,
        }

        self._print_backup_summary(backup_summary)
        self._print_rollback_instructions(backup_summary)
        return backup_summary

    def _print_backup_summary(self, backup_summary: Dict[str, Any]) -> None:
        """Log a detailed summary of all backed-up resources.

        Args:
            backup_summary: Dict from ``create_all_backups``.
        """
        self._logger.info("")
        self._logger.info("=" * 60)
        self._logger.info("BACKUP SUMMARY")
        self._logger.info("=" * 60)

        # AMI
        ec2_label = backup_summary.get("ec2_name") or backup_summary["ec2_instance_id"]
        self._logger.info(
            f"  AMI          : {backup_summary['ami_id']}"
        )
        self._logger.info(
            f"    Source     : {ec2_label} ({backup_summary['ec2_instance_id']})"
        )

        # EBS volumes
        for volume_detail in backup_summary.get("ebs_volumes", []):
            self._logger.info(
                f"  EBS Snapshot : {volume_detail['snapshot_id']}"
            )
            self._logger.info(
                f"    Source     : {volume_detail['volume_name']} ({volume_detail['volume_id']})"
            )

        # RDS
        self._logger.info(
            f"  RDS Snapshot : {backup_summary['rds_snapshot_id']}"
        )
        self._logger.info(
            f"    Source     : {backup_summary['rds_source']} ({backup_summary['rds_instance_id']})"
        )
        self._logger.info("=" * 60)

    def _print_rollback_instructions(self, backup_summary: Dict[str, Any]) -> None:
        """Log rollback instructions with specific resource IDs.

        Args:
            backup_summary: Dict from ``create_all_backups``.
        """
        self._logger.info("")
        self._logger.info("=" * 60)
        self._logger.info("ROLLBACK INSTRUCTIONS")
        self._logger.info("=" * 60)
        self._logger.info(f"  Environment : {self.environment_name}")

        ec2_label = backup_summary.get("ec2_name") or backup_summary["ec2_instance_id"]
        self._logger.info(f"  EC2 Instance: {ec2_label} ({backup_summary['ec2_instance_id']})")
        self._logger.info(f"  AMI ID      : {backup_summary['ami_id']}")

        for volume_detail in backup_summary.get("ebs_volumes", []):
            self._logger.info(
                f"  EBS Snapshot: {volume_detail['snapshot_id']} "
                f"<- {volume_detail['volume_name']} ({volume_detail['volume_id']})"
            )

        self._logger.info(
            f"  RDS Snapshot: {backup_summary['rds_snapshot_id']} "
            f"<- {backup_summary['rds_source']} ({backup_summary['rds_instance_id']})"
        )
        self._logger.info("-" * 60)
        self._logger.info("To rollback EC2:")
        self._logger.info(
            f"  1. Stop instance {backup_summary['ec2_instance_id']}"
        )
        self._logger.info(
            f"  2. Launch new instance from AMI {backup_summary['ami_id']}"
        )
        self._logger.info("To rollback RDS:")
        self._logger.info(
            f"  1. Restore DB from snapshot {backup_summary['rds_snapshot_id']}"
        )
        self._logger.info("=" * 60)
