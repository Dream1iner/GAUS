#!/usr/bin/env python3
"""
GAUS - GoAnywhere Upgrade System

CLI tool that automates GoAnywhere MFT upgrades on EC2 instances.
Handles backups (AMI, EBS, RDS), service lifecycle, upgrade execution,
and post-upgrade health checks with Slack notifications.

Usage:
    python gaus.py upgrade --env nonprod
    python gaus.py pre-check --env nonprod
    python gaus.py backup --env nonprod
    python gaus.py run-upgrade --env nonprod
    python gaus.py status --env nonprod

Author: Murat Osmanov
"""

import argparse
import os
import re
import shlex
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

import yaml
from dotenv import load_dotenv

import core
from core import format_ga_version
from core.aws_manager import AWSManager
from core.log_manager import (
    ConfigError,
    GAUSError,
    setup_logger,
    get_logger,
)
from core.post_checks import PostChecks
from core.pre_checks import PreChecks
from core.slack_notifier import SlackNotifier
from core.ssh_manager import SSHManager
from core.upgrade_executor import UpgradeExecutor


# ---------------------------------------------------------------------------
# Configuration loading
# ---------------------------------------------------------------------------

def _load_env_file() -> None:
    """Load environment variables from ``.env`` in the project root."""
    project_root = Path(__file__).parent
    env_file = project_root / ".env"
    if env_file.exists():
        load_dotenv(env_file)


def _load_yaml_config(filename: str) -> Dict[str, Any]:
    """Load a YAML config file from the ``config/`` directory.

    Args:
        filename: YAML filename (e.g. ``environments.yaml``).

    Returns:
        Parsed YAML content as a dict.

    Raises:
        ConfigError: If the file is missing or invalid.
    """
    config_path = Path(__file__).parent / "config" / filename
    if not config_path.exists():
        raise ConfigError(f"Configuration file not found: {config_path}")

    try:
        with open(config_path, "r", encoding="utf-8") as config_file:
            return yaml.safe_load(config_file) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {config_path}: {exc}") from exc


def _get_environment_config(environment_name: str) -> Dict[str, Any]:
    """Load and merge environment + default configs.

    Args:
        environment_name: Key from ``environments.yaml`` (e.g. ``nonprod``).

    Returns:
        Merged configuration dict for the requested environment.

    Raises:
        ConfigError: If the environment is not defined.
    """
    environments = _load_yaml_config("environments.yaml")
    defaults = _load_yaml_config("defaults.yaml")

    if environment_name not in environments:
        available_environments = ", ".join(environments.keys())
        raise ConfigError(
            f"Unknown environment: '{environment_name}'. "
            f"Available: {available_environments}"
        )

    environment_config = environments[environment_name]
    # Attach defaults as a sub-key for easy access
    environment_config["defaults"] = defaults
    return environment_config


# ---------------------------------------------------------------------------
# Manager factory helpers
# ---------------------------------------------------------------------------

def _create_ssh_manager(environment_config: Dict[str, Any], defaults: Dict[str, Any]) -> SSHManager:
    """Build an SSHManager from environment config.

    Args:
        environment_config: Environment-specific config dict.
        defaults: Default config dict.

    Returns:
        Configured (but not yet connected) SSHManager.
    """
    ssh_config = environment_config["ssh"]
    ssh_defaults = defaults.get("ssh", {})

    return SSHManager(
        host=ssh_config["host"],
        user=ssh_config["user"],
        key_path=ssh_config["key_path"],
        port=ssh_config.get("port", 22),
        connection_timeout_seconds=ssh_defaults.get("connection_timeout_seconds", 30),
        command_timeout_seconds=ssh_defaults.get("command_timeout_seconds", 300),
        retry_attempts=ssh_defaults.get("retry_attempts", 3),
        retry_backoff_base_seconds=ssh_defaults.get("retry_backoff_base_seconds", 2),
    )


def _create_aws_manager(
    environment_config: Dict[str, Any],
    defaults: Dict[str, Any],
) -> AWSManager:
    """Build an AWSManager from environment config.

    Args:
        environment_config: Environment-specific config dict.
        defaults: Default config dict.

    Returns:
        Configured AWSManager.
    """
    aws_config = environment_config["aws"]
    aws_defaults = defaults.get("aws", {})

    # Unpack EBS volume config — supports both old flat list and new named format
    ebs_volumes_config = aws_config.get("ebs_volumes", [])
    if ebs_volumes_config and isinstance(ebs_volumes_config[0], dict):
        ebs_volume_ids = [v["volume_id"] for v in ebs_volumes_config]
        ebs_volume_names = {v["volume_id"]: v["name"] for v in ebs_volumes_config}
    else:
        # Backwards-compatible: flat list of volume ID strings
        ebs_volume_ids = aws_config.get("ebs_volume_ids", ebs_volumes_config)
        ebs_volume_names = {}

    return AWSManager(
        instance_id=aws_config["instance_id"],
        ebs_volume_ids=ebs_volume_ids,
        rds_instance_identifier=aws_config["rds_instance_identifier"],
        environment_name=environment_config.get("_env_name", "unknown"),
        aws_profile=os.environ.get("AWS_PROFILE"),
        aws_region=aws_config.get("region", os.environ.get("AWS_REGION", "us-west-1")), # us-west-1 here is the default region for AWS and should be changed to reflect actual region
        ami_wait_timeout_seconds=aws_defaults.get("ami_wait_timeout_seconds", 600),
        snapshot_wait_timeout_seconds=aws_defaults.get("snapshot_wait_timeout_seconds", 600),
        rds_snapshot_wait_timeout_seconds=aws_defaults.get(
            "rds_snapshot_wait_timeout_seconds", 900
        ),
        mandatory_tags=aws_config.get("mandatory_tags", {}),
        ec2_name=aws_config.get("ec2_name", ""),
        ebs_volume_names=ebs_volume_names,
        rds_cluster_identifier=aws_config.get("rds_cluster_identifier", ""),
    )


def _create_slack_notifier() -> SlackNotifier:
    """Build a SlackNotifier from environment variables.

    Returns:
        Configured SlackNotifier (may be unconfigured if no webhook is set).
    """
    return SlackNotifier(webhook_url=os.environ.get("SLACK_WEBHOOK_URL"))


# ---------------------------------------------------------------------------
# Production safety
# ---------------------------------------------------------------------------

def _confirm_production(environment_name: str) -> bool:
    """Require double confirmation for production environments.

    Args:
        environment_name: The environment name.

    Returns:
        True if the user confirms (twice), False otherwise.
    """
    if environment_name != "prod":
        return True

    print("\n" + "!" * 60, file=sys.stderr)
    print("  WARNING: You are about to operate on PRODUCTION", file=sys.stderr)
    print("!" * 60, file=sys.stderr)

    try:
        first_response = input(
            "\n  Type 'prod' to confirm this is a production operation: "
        ).strip()
        if first_response != "prod":
            print("Aborted: confirmation text did not match.", file=sys.stderr)
            return False

        second_response = input(
            "  Are you ABSOLUTELY sure? Type 'yes' to proceed: "
        ).strip().lower()
        if second_response != "yes":
            print("Aborted: second confirmation not received.", file=sys.stderr)
            return False

    except (EOFError, KeyboardInterrupt):
        print("\nAborted by user.", file=sys.stderr)
        return False

    return True


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------

def _handle_upgrade(args: argparse.Namespace) -> int:
    """Full upgrade workflow: pre-check -> backup -> upgrade -> post-check.

    Args:
        args: Parsed CLI arguments.

    Returns:
        Exit code (0 = success, 1 = failure).
    """
    logger = get_logger()
    environment_config = _get_environment_config(args.env)
    environment_config["_env_name"] = args.env
    defaults = environment_config["defaults"]

    if not _confirm_production(args.env):
        return 1

    slack_notifier = _create_slack_notifier()
    backup_ids: Optional[Dict[str, Any]] = None
    start_time = time.time()
    old_version = "unknown"

    ssh_manager = _create_ssh_manager(environment_config, defaults)
    aws_manager = _create_aws_manager(environment_config, defaults)

    try:
        with ssh_manager:
            # --- Pre-checks ---
            pre_checks = PreChecks(ssh_manager, aws_manager, environment_config)
            pre_check_results = pre_checks.run_all(
                upgrade_file_path=args.upgrade_file,
                minimum_free_mb=defaults.get("upgrade", {}).get("min_disk_space_mb", 2048),
            )
            old_version = pre_check_results["current_version"]
            upgrade_file = pre_check_results["upgrade_file"]

            # --- Backups ---
            if not args.skip_backup:
                logger.info("")
                logger.info("Verifying AWS credentials before backup...")
                aws_manager.verify_credentials()
                logger.info("Creating backups before upgrade...")
                if args.dry_run:
                    logger.info("[DRY RUN] Would create AMI, EBS, and RDS backups")
                else:
                    backup_ids = aws_manager.create_all_backups(ga_version=old_version)
            else:
                logger.warning("Backup step SKIPPED (--skip-backup)")

            # --- Upgrade ---
            executor = UpgradeExecutor(
                ssh_manager=ssh_manager,
                environment_config=environment_config,
                upgrade_file=upgrade_file,
                auto_confirm=args.yes,
                dry_run=args.dry_run,
            )
            executor.run_all_steps()

            # --- Post-checks ---
            post_checks = PostChecks(
                ssh_manager=ssh_manager,
                environment_config=environment_config,
                health_check_retries=defaults.get("upgrade", {}).get(
                    "health_check_retries", 10
                ),
                health_check_interval_seconds=defaults.get("upgrade", {}).get(
                    "health_check_interval_seconds", 15
                ),
            )
            all_checks_passed = post_checks.run_all()

        # --- Slack notification ---
        elapsed_seconds = time.time() - start_time
        if all_checks_passed:
            slack_notifier.notify_success(
                environment_name=args.env,
                old_version=old_version,
                new_version="see post-check output",
                duration_seconds=elapsed_seconds,
                backup_ids=backup_ids,
            )
            return 0
        else:
            slack_notifier.notify_failure(
                environment_name=args.env,
                failed_step="post-upgrade-checks",
                error_details="One or more post-upgrade health checks failed",
                backup_ids=backup_ids,
            )
            return 1

    except GAUSError as exc:
        elapsed_seconds = time.time() - start_time
        logger.error(f"Upgrade failed: {exc}")
        slack_notifier.notify_failure(
            environment_name=args.env,
            failed_step=str(type(exc).__name__),
            error_details=str(exc),
            backup_ids=backup_ids,
        )
        return 1


def _handle_pre_check(args: argparse.Namespace) -> int:
    """Run pre-upgrade validation checks only.

    Args:
        args: Parsed CLI arguments.

    Returns:
        Exit code (0 = success, 1 = failure).
    """
    logger = get_logger()
    environment_config = _get_environment_config(args.env)
    environment_config["_env_name"] = args.env
    defaults = environment_config["defaults"]

    ssh_manager = _create_ssh_manager(environment_config, defaults)
    aws_manager = _create_aws_manager(environment_config, defaults)

    try:
        with ssh_manager:
            pre_checks = PreChecks(ssh_manager, aws_manager, environment_config)
            results = pre_checks.run_all(
                upgrade_file_path=args.upgrade_file,
                minimum_free_mb=defaults.get("upgrade", {}).get("min_disk_space_mb", 2048),
            )
            logger.info(f"Current version: {results['current_version']}")
            logger.info(f"Upgrade file: {results['upgrade_file']}")
            return 0
    except GAUSError as exc:
        logger.error(f"Pre-check failed: {exc}")
        return 1


def _handle_backup(args: argparse.Namespace) -> int:
    """Create AMI, EBS, and RDS backups only.

    Args:
        args: Parsed CLI arguments.

    Returns:
        Exit code (0 = success, 1 = failure).
    """
    logger = get_logger()
    environment_config = _get_environment_config(args.env)
    environment_config["_env_name"] = args.env
    defaults = environment_config["defaults"]

    if not _confirm_production(args.env):
        return 1

    aws_manager = _create_aws_manager(environment_config, defaults)

    # Optionally get version via SSH for tagging
    current_version = ""
    ssh_manager = _create_ssh_manager(environment_config, defaults)
    try:
        with ssh_manager:
            stdout, _, return_code = ssh_manager.execute(
                f"cat {shlex.quote(environment_config['goanywhere']['install_dir'])}/version.txt 2>/dev/null || echo ''",
                stream_output=False,
            )
            current_version = stdout.strip()
    except GAUSError:
        logger.warning("Could not retrieve current version for backup tags")

    try:
        if args.dry_run:
            logger.info("[DRY RUN] Would create AMI, EBS snapshots, and RDS snapshot")
            logger.info(f"  Instance: {environment_config['aws']['instance_id']}")
            logger.info(f"  Volumes: {environment_config['aws']['ebs_volumes']}")
            logger.info(f"  RDS: {environment_config['aws']['rds_instance_identifier']}")
            return 0

        backup_ids = aws_manager.create_all_backups(ga_version=current_version)
        logger.info("All backups created successfully")
        return 0
    except GAUSError as exc:
        logger.error(f"Backup failed: {exc}")
        return 1


def _handle_run_upgrade(args: argparse.Namespace) -> int:
    """Run upgrade steps only (backups assumed already done).

    Args:
        args: Parsed CLI arguments.

    Returns:
        Exit code (0 = success, 1 = failure).
    """
    logger = get_logger()
    environment_config = _get_environment_config(args.env)
    environment_config["_env_name"] = args.env
    defaults = environment_config["defaults"]

    if not _confirm_production(args.env):
        return 1

    slack_notifier = _create_slack_notifier()
    ssh_manager = _create_ssh_manager(environment_config, defaults)
    start_time = time.time()

    try:
        with ssh_manager:
            # Detect upgrade file
            pre_checks = PreChecks(
                ssh_manager,
                _create_aws_manager(environment_config, defaults),
                environment_config,
            )
            upgrade_file = pre_checks.check_upgrade_file(args.upgrade_file)

            executor = UpgradeExecutor(
                ssh_manager=ssh_manager,
                environment_config=environment_config,
                upgrade_file=upgrade_file,
                auto_confirm=args.yes,
                dry_run=args.dry_run,
            )
            executor.run_all_steps()

            # Post-checks
            post_checks = PostChecks(
                ssh_manager=ssh_manager,
                environment_config=environment_config,
                health_check_retries=defaults.get("upgrade", {}).get(
                    "health_check_retries", 10
                ),
                health_check_interval_seconds=defaults.get("upgrade", {}).get(
                    "health_check_interval_seconds", 15
                ),
            )
            all_checks_passed = post_checks.run_all()

        elapsed_seconds = time.time() - start_time
        if all_checks_passed:
            slack_notifier.notify_success(
                environment_name=args.env,
                old_version="pre-backup",
                new_version="see post-check output",
                duration_seconds=elapsed_seconds,
            )
            return 0
        else:
            slack_notifier.notify_failure(
                environment_name=args.env,
                failed_step="post-upgrade-checks",
                error_details="One or more post-upgrade health checks failed",
            )
            return 1

    except GAUSError as exc:
        logger.error(f"Upgrade failed: {exc}")
        slack_notifier.notify_failure(
            environment_name=args.env,
            failed_step=str(type(exc).__name__),
            error_details=str(exc),
        )
        return 1


def _handle_test_slack(args: argparse.Namespace) -> int:
    """Send sample success and failure messages to Slack for testing.

    Args:
        args: Parsed CLI arguments.

    Returns:
        Exit code (0 = success, 1 = failure).
    """
    logger = get_logger()
    slack_notifier = _create_slack_notifier()

    if not slack_notifier.is_configured:
        logger.error(
            "SLACK_WEBHOOK_URL is not set. "
            "Add it to .env or export it as an environment variable."
        )
        return 1

    logger.info("Sending test SUCCESS notification to Slack...")
    slack_notifier.notify_success(
        environment_name="nonprod (TEST)",
        old_version="7.4.0",
        new_version="7.4.1",
        duration_seconds=342,
        backup_ids={
            "ami_id": "ami-0123456789abcdef0",
            "ebs_snapshot_ids": ["snap-0123456789abcdef0", "snap-0123456789abcdef1"],
            "rds_snapshot_id": "gaus-nonprod-20260212-120000",
        },
    )

    logger.info("Sending test FAILURE notification to Slack...")
    slack_notifier.notify_failure(
        environment_name="nonprod (TEST)",
        failed_step="step_5_run_upgrade",
        error_details="Upgrade script exited with code 1\nstderr: java.lang.OutOfMemoryError",
        backup_ids={
            "ami_id": "ami-0123456789abcdef0",
            "rds_snapshot_id": "gaus-nonprod-20260212-120000",
        },
    )

    logger.info("Slack test complete — check your Slack channel for both messages")
    return 0


def _handle_status(args: argparse.Namespace) -> int:
    """Check current GoAnywhere version and process status.

    Args:
        args: Parsed CLI arguments.

    Returns:
        Exit code (0 = success, 1 = failure).
    """
    logger = get_logger()
    environment_config = _get_environment_config(args.env)
    environment_config["_env_name"] = args.env
    defaults = environment_config["defaults"]

    ssh_manager = _create_ssh_manager(environment_config, defaults)

    try:
        with ssh_manager:
            upgrade_log_dir = environment_config["goanywhere"]["upgrade_dir"] + "/logs"

            # Verify connectivity
            stdout, _, _ = ssh_manager.execute("whoami", stream_output=False)
            connected_user = stdout.strip()
            logger.info(f"Connected as: {connected_user}")

            # Determine version from upgrade log filenames
            # Pattern: upgrade_784_yyyymmdd.log -> version 784
            stdout, _, _ = ssh_manager.execute(
                f"ls -1t {shlex.quote(upgrade_log_dir)}/upgrade_*.log 2>/dev/null || echo 'NO_LOGS'",
                stream_output=False,
            )

            version = "UNKNOWN"
            if stdout.strip() != "NO_LOGS":
                log_files = stdout.strip().splitlines()
                recent_log_files = log_files[:3]
                logger.info(f"Upgrade logs (showing {len(recent_log_files)} of {len(log_files)}):")
                for log_file in recent_log_files:
                    logger.info(f"  {log_file}")
                # Parse version from the most recent log filename
                # e.g. /path/upgrade_784_20250101.log -> 784
                latest_log = log_files[0].strip()
                version_match = re.search(r"upgrade_(\d+)_", latest_log)
                if version_match:
                    version = format_ga_version(version_match.group(1))

            logger.info("")
            logger.info(f"Environment : {args.env}")
            logger.info(f"Host        : {environment_config['ssh']['host']}")
            logger.info(f"User        : {connected_user}")
            logger.info(f"Version     : {version}")
            return 0

    except GAUSError as exc:
        logger.error(f"Status check failed: {exc}")
        return 1


# ---------------------------------------------------------------------------
# CLI argument parsing
# ---------------------------------------------------------------------------

def _build_argument_parser() -> argparse.ArgumentParser:
    """Build the argparse parser with all subcommands and flags.

    Returns:
        Configured ArgumentParser.
    """
    parser = argparse.ArgumentParser(
        prog="gaus",
        description="GAUS - GoAnywhere Upgrade System",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python gaus.py upgrade --env nonprod\n"
            "  python gaus.py upgrade --env nonprod --upgrade-file /path/to/file.jar\n"
            "  python gaus.py upgrade --env prod\n"
            "  python gaus.py pre-check --env nonprod\n"
            "  python gaus.py backup --env nonprod\n"
            "  python gaus.py run-upgrade --env nonprod\n"
            "  python gaus.py status --env nonprod\n"
            "  python gaus.py upgrade --env nonprod --dry-run\n"
        ),
    )

    # Global flags
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable verbose (DEBUG-level) logging",
    )

    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
        help="Available commands",
    )

    # --- Shared arguments ---
    def _add_common_args(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "--env", "-e",
            required=True,
            help="Target environment (e.g. nonprod, prod)",
        )

    def _add_upgrade_args(subparser: argparse.ArgumentParser) -> None:
        _add_common_args(subparser)
        subparser.add_argument(
            "--upgrade-file", "-f",
            default=None,
            help="Local path to the upgrade JAR file (optional; auto-detects on remote)",
        )
        subparser.add_argument(
            "--dry-run",
            action="store_true",
            help="Show steps without executing any commands",
        )
        subparser.add_argument(
            "--yes", "-y",
            action="store_true",
            help="Skip interactive confirmations",
        )

    # --- upgrade ---
    upgrade_parser = subparsers.add_parser(
        "upgrade",
        help="Full upgrade workflow (pre-check + backup + upgrade + post-check)",
    )
    _add_upgrade_args(upgrade_parser)
    upgrade_parser.add_argument(
        "--skip-backup",
        action="store_true",
        help="Skip the backup step (use if backups were already created)",
    )
    upgrade_parser.set_defaults(handler=_handle_upgrade)

    # --- pre-check ---
    precheck_parser = subparsers.add_parser(
        "pre-check",
        help="Run pre-upgrade validation checks only",
    )
    _add_common_args(precheck_parser)
    precheck_parser.add_argument(
        "--upgrade-file", "-f",
        default=None,
        help="Local path to the upgrade JAR file (optional)",
    )
    precheck_parser.set_defaults(handler=_handle_pre_check)

    # --- backup ---
    backup_parser = subparsers.add_parser(
        "backup",
        help="Create AMI, EBS, and RDS backups only",
    )
    _add_common_args(backup_parser)
    backup_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be backed up without creating snapshots",
    )
    backup_parser.set_defaults(handler=_handle_backup)

    # --- run-upgrade ---
    run_upgrade_parser = subparsers.add_parser(
        "run-upgrade",
        help="Run upgrade steps only (assumes backups already done)",
    )
    _add_upgrade_args(run_upgrade_parser)
    run_upgrade_parser.set_defaults(handler=_handle_run_upgrade)

    # --- status ---
    status_parser = subparsers.add_parser(
        "status",
        help="Check current GoAnywhere version and process status",
    )
    _add_common_args(status_parser)
    status_parser.set_defaults(handler=_handle_status)

    # --- test-slack ---
    test_slack_parser = subparsers.add_parser(
        "test-slack",
        help="Send test success/failure notifications to Slack",
    )
    test_slack_parser.set_defaults(handler=_handle_test_slack, env="test", command="test-slack")

    return parser


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    """CLI entry point.

    Returns:
        Exit code (0 for success, 1 for failure).
    """
    _load_env_file()
    parser = _build_argument_parser()
    args = parser.parse_args()

    # Setup logging
    log_level = "DEBUG" if args.verbose else "INFO"
    setup_logger(log_level=log_level)
    logger = get_logger()

    logger.info(f"GAUS - GoAnywhere Upgrade System v{core.__version__}")
    logger.info(f"Command: {args.command} | Environment: {args.env}")

    try:
        return args.handler(args)
    except ConfigError as exc:
        logger.error(f"Configuration error: {exc}")
        return 1
    except KeyboardInterrupt:
        logger.warning("Operation cancelled by user")
        return 1
    except Exception as exc:
        logger.critical(f"Unexpected error: {exc}", exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
