"""
GAUS Web — Operations API Routes

Accepts POST requests to trigger GAUS operations (pre-check, backup,
upgrade, status) as background jobs.  Each operation wraps the existing
core modules without any modifications to them.

Author: Murat Osmanov
"""

import os
import re
import shlex
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from core import format_ga_version
from core.aws_manager import AWSManager
from core.goanywhere_api import GoAnywhereAPIClient
from core.log_manager import GAUSError, get_logger
from core.post_checks import PostChecks
from core.pre_checks import PreChecks
from core.slack_notifier import SlackNotifier
from core.ssh_manager import SSHManager
from core.upgrade_executor import UpgradeExecutor
from web.app import job_manager
from web.jobs import EnvironmentBusyError, JobStatus

router = APIRouter()

_PROJECT_ROOT = Path(__file__).parent.parent.parent


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

class OperationRequest(BaseModel):
    """Request body for triggering an operation."""

    environment: str
    upgrade_file: Optional[str] = None
    dry_run: bool = False


class OperationResponse(BaseModel):
    """Response returned when a job is successfully submitted."""

    job_id: str
    message: str


# ---------------------------------------------------------------------------
# Config + factory helpers (mirrors gaus.py without modifying it)
# ---------------------------------------------------------------------------

def _load_yaml_config(filename: str) -> Dict[str, Any]:
    """Load a YAML config from the project's ``config/`` directory."""
    import yaml

    config_path = _PROJECT_ROOT / "config" / filename
    if not config_path.exists():
        raise GAUSError(f"Configuration file not found: {config_path}")

    with open(config_path, "r", encoding="utf-8") as config_file:
        return yaml.safe_load(config_file) or {}


def _get_environment_config(environment_name: str) -> Dict[str, Any]:
    """Load and merge environment + default configs."""
    environments = _load_yaml_config("environments.yaml")
    defaults = _load_yaml_config("defaults.yaml")

    if environment_name not in environments:
        available_environment_names = ", ".join(environments.keys())
        raise GAUSError(
            f"Unknown environment: '{environment_name}'. "
            f"Available: {available_environment_names}"
        )

    environment_config = environments[environment_name]
    environment_config["defaults"] = defaults
    environment_config["_env_name"] = environment_name
    return environment_config


def _create_ssh_manager(
    environment_config: Dict[str, Any],
    defaults: Dict[str, Any],
) -> SSHManager:
    """Build an SSHManager from environment config."""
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
    """Build an AWSManager from environment config."""
    aws_config = environment_config["aws"]
    aws_defaults = defaults.get("aws", {})

    # Unpack EBS volume config — supports both old flat list and new named format
    ebs_volumes_config = aws_config.get("ebs_volumes", [])
    if ebs_volumes_config and isinstance(ebs_volumes_config[0], dict):
        ebs_volume_ids = [v["volume_id"] for v in ebs_volumes_config]
        ebs_volume_names = {v["volume_id"]: v["name"] for v in ebs_volumes_config}
    else:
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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_latest_job_result(
    operation: str,
    environment: str,
) -> Optional[Dict[str, Any]]:
    """Find the most recent completed job result for an operation/environment.

    Searches the in-memory job history (current session only).

    Args:
        operation: Operation name (e.g. ``status``, ``pre-check``).
        environment: Target environment name.

    Returns:
        The result dict from the most recent completed job, or None.
    """
    recent_jobs = job_manager.get_recent_jobs(limit=50)
    for job in recent_jobs:
        if (
            job.operation == operation
            and job.environment == environment
            and job.status == JobStatus.COMPLETED
            and job.result is not None
        ):
            return job.result
    return None


# ---------------------------------------------------------------------------
# Work functions — each runs inside the background thread
# ---------------------------------------------------------------------------

def _work_status(environment_name: str) -> Optional[Dict[str, Any]]:
    """Check GoAnywhere version and connectivity for an environment."""
    logger = get_logger()
    environment_config = _get_environment_config(environment_name)
    defaults = environment_config["defaults"]
    ssh_manager = _create_ssh_manager(environment_config, defaults)

    with ssh_manager:
        stdout, _, _ = ssh_manager.execute("whoami", stream_output=False)
        connected_user = stdout.strip()
        logger.info(f"Connected as: {connected_user}")

        upgrade_log_dir = environment_config["goanywhere"]["upgrade_dir"] + "/logs"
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
            latest_log = log_files[0].strip()
            version_match = re.search(r"upgrade_(\d+)_", latest_log)
            if version_match:
                version = format_ga_version(version_match.group(1))

        logger.info("")
        logger.info(f"Environment : {environment_name}")
        logger.info(f"Host        : {environment_config['ssh']['host']}")
        logger.info(f"User        : {connected_user}")
        logger.info(f"Version     : {version}")
        logger.info("")
        logger.info("[Slack] EC2 status captured — will send summary after AWS Backup")

        return {
            "environment": environment_name,
            "host": environment_config["ssh"]["host"],
            "user": connected_user,
            "version": version,
        }


def _work_pre_check(
    environment_name: str,
    upgrade_file: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Run all pre-upgrade checks for an environment."""
    logger = get_logger()
    environment_config = _get_environment_config(environment_name)
    defaults = environment_config["defaults"]

    ssh_manager = _create_ssh_manager(environment_config, defaults)
    aws_manager = _create_aws_manager(environment_config, defaults)

    with ssh_manager:
        pre_checks = PreChecks(ssh_manager, aws_manager, environment_config)
        results = pre_checks.run_all(
            upgrade_file_path=upgrade_file,
            minimum_free_mb=defaults.get("upgrade", {}).get("min_disk_space_mb", 2048),
        )
        logger.info(f"Current version: {results['current_version']}")
        logger.info(f"Upgrade file: {results['upgrade_file']}")
        logger.info("")
        logger.info("[Slack] Pre-check results captured — will send summary after AWS Backup")
        return results


def _work_backup(environment_name: str) -> Optional[Dict[str, Any]]:
    """Create AMI, EBS, and RDS backups for an environment."""
    logger = get_logger()
    environment_config = _get_environment_config(environment_name)
    defaults = environment_config["defaults"]

    ssh_manager = _create_ssh_manager(environment_config, defaults)
    aws_manager = _create_aws_manager(environment_config, defaults)

    # Get current version for tagging
    current_version = ""
    try:
        with ssh_manager:
            install_dir = environment_config["goanywhere"]["install_dir"]
            stdout, _, _ = ssh_manager.execute(
                f"cat {shlex.quote(install_dir)}/version.txt 2>/dev/null || echo ''",
                stream_output=False,
            )
            current_version = stdout.strip()
    except GAUSError:
        logger.warning("Could not retrieve current version for backup tags")

    logger.info("Verifying AWS credentials...")
    aws_manager.verify_credentials()

    logger.info("Creating all backups (AMI, EBS, RDS)...")
    backup_ids = aws_manager.create_all_backups(ga_version=current_version)
    logger.info("All backups created successfully")

    # --- Send Slack upgrade summary ------------------------------------
    logger.info("")
    logger.info("[Slack] Collecting results from current session...")

    push_file_result = _get_latest_job_result("push-file", environment_name)
    status_result = _get_latest_job_result("status", environment_name)
    pre_check_result = _get_latest_job_result("pre-check", environment_name)

    webhook_url = os.environ.get("SLACK_WEBHOOK_URL")
    slack_notifier = SlackNotifier(webhook_url=webhook_url)

    if slack_notifier.is_configured:
        logger.info("[Slack] Sending upgrade summary to Slack...")
        slack_notifier.notify_upgrade_summary(
            environment_name=environment_name,
            push_file_result=push_file_result,
            status_result=status_result,
            pre_check_result=pre_check_result,
            backup_result=backup_ids,
        )
    else:
        logger.info("[Slack] Webhook not configured, skipping notification")

    return backup_ids


def _work_upgrade(
    environment_name: str,
    upgrade_file: Optional[str] = None,
    dry_run: bool = False,
) -> Optional[Dict[str, Any]]:
    """Run the upgrade workflow for an environment.

    Backups are NOT performed here — the web UI requires backup to
    complete as a prerequisite before the Upgrade button is enabled.
    The CLI ``upgrade`` command handles its own backup logic separately.
    """
    logger = get_logger()
    environment_config = _get_environment_config(environment_name)
    defaults = environment_config["defaults"]

    ssh_manager = _create_ssh_manager(environment_config, defaults)
    aws_manager = _create_aws_manager(environment_config, defaults)

    with ssh_manager:
        # Pre-checks
        pre_checks = PreChecks(ssh_manager, aws_manager, environment_config)
        pre_check_results = pre_checks.run_all(
            upgrade_file_path=upgrade_file,
            minimum_free_mb=defaults.get("upgrade", {}).get("min_disk_space_mb", 2048),
        )
        resolved_upgrade_file = pre_check_results["upgrade_file"]

        # Upgrade execution
        executor = UpgradeExecutor(
            ssh_manager=ssh_manager,
            environment_config=environment_config,
            upgrade_file=resolved_upgrade_file,
            auto_confirm=True,  # Web UI skips interactive prompts
            dry_run=dry_run,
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

        if not all_checks_passed:
            raise GAUSError("One or more post-upgrade health checks failed")

        return {
            "post_checks_passed": all_checks_passed,
        }


def _work_push_file(
    environment_name: str,
    local_file_path: str,
    original_filename: str,
    temp_directory: str,
) -> Optional[Dict[str, Any]]:
    """Upload a file to the remote server's upgrade directory as ga_upgrade.jar."""
    logger = get_logger()
    environment_config = _get_environment_config(environment_name)
    defaults = environment_config["defaults"]
    ssh_manager = _create_ssh_manager(environment_config, defaults)

    upgrade_dir = environment_config["goanywhere"]["upgrade_dir"]
    remote_target_path = f"{upgrade_dir}/ga_upgrade.jar"

    file_size_mb = os.path.getsize(local_file_path) / (1024 * 1024)
    logger.info(f"File received: {original_filename} ({file_size_mb:.1f} MB)")
    logger.info(f"Target: {environment_config['ssh']['host']}:{remote_target_path}")

    remote_temp_path = f"/tmp/ga_upgrade_{os.path.basename(temp_directory)}.jar"

    try:
        with ssh_manager:
            # Step 1: Upload to /tmp/ (no elevated permissions needed)
            logger.info("Uploading file via SFTP to /tmp/...")
            ssh_manager.upload_file(local_file_path, remote_temp_path)

            # Step 2: sudo mv to the upgrade directory
            logger.info(f"Moving to {remote_target_path} via sudo...")
            ssh_manager.execute(
                f"sudo mv {remote_temp_path} {remote_target_path}",
                stream_output=False,
            )

            # Step 3: Set ownership and permissions
            ssh_manager.execute(
                f"sudo chown root:root {remote_target_path}",
                stream_output=False,
            )
            ssh_manager.execute(
                f"sudo chmod 644 {remote_target_path}",
                stream_output=False,
            )

            # Step 4: Verify the file landed
            stdout, _, exit_code = ssh_manager.execute(
                f"ls -la {remote_target_path}", stream_output=False
            )
            if exit_code == 0:
                logger.info(f"Verified: {stdout.strip()}")
            else:
                raise GAUSError("File verification failed on remote server")

            logger.info("File pushed successfully as ga_upgrade.jar")
            logger.info("")
            logger.info("[Slack] Upgrade file info captured — will send summary after AWS Backup")

        return {
            "environment": environment_name,
            "original_filename": original_filename,
            "remote_path": remote_target_path,
            "size_mb": round(file_size_mb, 1),
        }
    finally:
        shutil.rmtree(temp_directory, ignore_errors=True)


def _work_regress_test(environment_name: str) -> Optional[Dict[str, Any]]:
    """Execute a GoAnywhere regression test project via the REST API.

    Reads the API token from the ``GA_API_TOKEN_{ENV}`` environment
    variable and uses the ``api_url`` / ``regression_project`` fields
    from the environment's ``goanywhere`` config section.
    """
    logger = get_logger()
    environment_config = _get_environment_config(environment_name)
    goanywhere_config = environment_config["goanywhere"]

    # --- Resolve API settings -------------------------------------------
    api_url = goanywhere_config.get("api_url")
    if not api_url:
        raise GAUSError(
            f"No 'api_url' configured under goanywhere section for "
            f"environment '{environment_name}'"
        )

    regression_project_name = goanywhere_config.get("regression_project")
    if not regression_project_name:
        raise GAUSError(
            f"No 'regression_project' configured under goanywhere section for "
            f"environment '{environment_name}'"
        )

    # --- Resolve API token from environment variable --------------------
    token_env_variable_name = f"GA_API_TOKEN_{environment_name.upper()}"
    api_token = os.environ.get(token_env_variable_name)
    if not api_token:
        raise GAUSError(
            f"Environment variable '{token_env_variable_name}' is not set. "
            f"Set it to the GoAnywhere API token for the "
            f"'{environment_name}' environment."
        )

    # --- Execute the regression project ---------------------------------
    user_env_variable_name = f"GA_API_USER_{environment_name.upper()}"
    api_user = os.environ.get(user_env_variable_name, "unknown")
    token_preview = f"{api_token[:4]}...{api_token[-2:]}" if len(api_token) > 8 else "***"
    logger.info(f"Regression test for environment: {environment_name}")
    logger.info(f"API URL: {api_url}")
    logger.info(f"API User: {api_user} (token: {token_preview})")
    logger.info(f"Project: {regression_project_name}")

    api_domain = goanywhere_config.get("api_domain")
    api_client = GoAnywhereAPIClient(
        base_api_url=api_url,
        api_token=api_token,
        logger=logger,
        domain=api_domain,
    )

    ga_job_id = api_client.execute_project(regression_project_name)
    logger.info(f"Waiting for GoAnywhere job {ga_job_id} to complete...")

    api_client.wait_for_job(ga_job_id)

    logger.info("Regression test completed successfully")

    return {
        "environment": environment_name,
        "project": regression_project_name,
        "ga_job_id": ga_job_id,
    }


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

@router.post("/operations/status", response_model=OperationResponse)
async def trigger_status(request_body: OperationRequest) -> OperationResponse:
    """Check GoAnywhere version and process status for an environment."""
    try:
        job_id = job_manager.submit_job(
            operation="status",
            environment=request_body.environment,
            work_fn=lambda: _work_status(request_body.environment),
        )
    except EnvironmentBusyError as error:
        raise HTTPException(status_code=409, detail=str(error))

    return OperationResponse(
        job_id=job_id,
        message=f"Status check started for {request_body.environment}",
    )


@router.post("/operations/pre-check", response_model=OperationResponse)
async def trigger_pre_check(request_body: OperationRequest) -> OperationResponse:
    """Run pre-upgrade validation checks for an environment."""
    try:
        job_id = job_manager.submit_job(
            operation="pre-check",
            environment=request_body.environment,
            work_fn=lambda: _work_pre_check(
                request_body.environment,
                upgrade_file=request_body.upgrade_file,
            ),
        )
    except EnvironmentBusyError as error:
        raise HTTPException(status_code=409, detail=str(error))

    return OperationResponse(
        job_id=job_id,
        message=f"Pre-check started for {request_body.environment}",
    )


@router.post("/operations/backup", response_model=OperationResponse)
async def trigger_backup(request_body: OperationRequest) -> OperationResponse:
    """Create AWS backups (AMI, EBS, RDS) for an environment."""
    try:
        job_id = job_manager.submit_job(
            operation="backup",
            environment=request_body.environment,
            work_fn=lambda: _work_backup(request_body.environment),
        )
    except EnvironmentBusyError as error:
        raise HTTPException(status_code=409, detail=str(error))

    return OperationResponse(
        job_id=job_id,
        message=f"Backup started for {request_body.environment}",
    )


@router.post("/operations/upgrade", response_model=OperationResponse)
async def trigger_upgrade(request_body: OperationRequest) -> OperationResponse:
    """Run the full upgrade workflow for an environment."""
    try:
        job_id = job_manager.submit_job(
            operation="upgrade",
            environment=request_body.environment,
            work_fn=lambda: _work_upgrade(
                request_body.environment,
                upgrade_file=request_body.upgrade_file,
                dry_run=request_body.dry_run,
            ),
        )
    except EnvironmentBusyError as error:
        raise HTTPException(status_code=409, detail=str(error))

    return OperationResponse(
        job_id=job_id,
        message=f"Upgrade started for {request_body.environment}",
    )


@router.post("/operations/push-file", response_model=OperationResponse)
async def trigger_push_file(
    environment: str = Form(...),
    file: UploadFile = File(...),
) -> OperationResponse:
    """Upload a file from the browser and push it to the remote server.

    The file is saved to a temporary location, then SFTP'd to the
    environment's upgrade directory as ``ga_upgrade.jar``.
    """
    # Sanitize filename to prevent path traversal
    original_filename = os.path.basename(file.filename or "uploaded_file")

    # Enforce a file size limit (500 MB)
    max_size_bytes = 500 * 1024 * 1024
    temp_directory = tempfile.mkdtemp(prefix="gaus_upload_")
    temp_file_path = os.path.join(temp_directory, original_filename)

    try:
        bytes_written = 0
        with open(temp_file_path, "wb") as temp_file:
            while chunk := await file.read(1024 * 1024):
                bytes_written += len(chunk)
                if bytes_written > max_size_bytes:
                    shutil.rmtree(temp_directory, ignore_errors=True)
                    raise HTTPException(
                        status_code=413,
                        detail=f"File too large (limit: {max_size_bytes // (1024 * 1024)} MB)",
                    )
                temp_file.write(chunk)
    except HTTPException:
        raise
    except Exception as exc:
        shutil.rmtree(temp_directory, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"Failed to save uploaded file: {exc}")

    try:
        job_id = job_manager.submit_job(
            operation="push-file",
            environment=environment,
            work_fn=lambda: _work_push_file(
                environment, temp_file_path, original_filename, temp_directory
            ),
        )
    except EnvironmentBusyError as error:
        shutil.rmtree(temp_directory, ignore_errors=True)
        raise HTTPException(status_code=409, detail=str(error))

    return OperationResponse(
        job_id=job_id,
        message=f"File push started for {environment}",
    )


@router.post("/operations/regress-test", response_model=OperationResponse)
async def trigger_regress_test(request_body: OperationRequest) -> OperationResponse:
    """Execute a GoAnywhere regression test project via the REST API."""
    try:
        job_id = job_manager.submit_job(
            operation="regress-test",
            environment=request_body.environment,
            work_fn=lambda: _work_regress_test(request_body.environment),
        )
    except EnvironmentBusyError as error:
        raise HTTPException(status_code=409, detail=str(error))

    return OperationResponse(
        job_id=job_id,
        message=f"Regress test started for {request_body.environment}",
    )
