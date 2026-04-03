# GAUS — GoAnywhere Upgrade System

Automates GoAnywhere MFT upgrades on EC2 instances. Handles pre-checks, AWS backups (AMI, EBS, RDS/Aurora snapshots), service lifecycle, upgrade execution, post-upgrade health checks, and Slack notifications.

Available as both a **CLI tool** and a **Web UI dashboard**.

## Security Notice

The Web UI has **no built-in authentication**. It is designed as a single-operator local dashboard and should only be accessed via `localhost` or through a VPN/SSH tunnel. **Do not expose it to the public internet** — anyone with network access to the port can trigger production operations.

## Prerequisites

- Python 3.10+
- SSH access to GoAnywhere EC2 instances (key-based auth)
- AWS credentials with permissions for EC2, EBS, and RDS operations
- (Optional) Slack incoming webhook for notifications

## Setup

### 1. Clone and install dependencies

```bash
git clone https://github.com/Dream1iner/GAUS.git && cd GAUS
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure environment variables

```bash
cp .env.example .env
```

Edit `.env` with your values:

| Variable | Description |
|----------|-------------|
| `AWS_PROFILE` | AWS CLI profile name |
| `AWS_REGION` | AWS region for backup operations |
| `GA_API_USER_NONPROD` | GoAnywhere API username for nonprod |
| `GA_API_TOKEN_NONPROD` | GoAnywhere API token for nonprod |
| `GA_API_USER_PROD` | GoAnywhere API username for prod |
| `GA_API_TOKEN_PROD` | GoAnywhere API token for prod |
| `SLACK_WEBHOOK_URL` | Slack incoming webhook URL (optional) |

### 3. Configure target environments

```bash
cp config/environments.yaml.example config/environments.yaml
```

Edit `config/environments.yaml` with your environment details — SSH hosts, AWS resource IDs, GoAnywhere paths, etc. See the example file for the full structure.

### 4. Defaults (optional)

Tunable timeouts and thresholds live in `config/defaults.yaml`. The shipped defaults work for most setups.

## Usage

### CLI

```bash
# Full upgrade workflow (pre-check → backup → upgrade → post-check)
python gaus.py upgrade --env nonprod

# Individual steps
python gaus.py pre-check --env nonprod
python gaus.py backup --env nonprod
python gaus.py run-upgrade --env nonprod
python gaus.py status --env nonprod

# Test Slack integration
python gaus.py test-slack

# Dry run (show steps without executing)
python gaus.py upgrade --env nonprod --dry-run

# Skip interactive confirmations
python gaus.py upgrade --env nonprod --yes

# Provide upgrade JAR explicitly
python gaus.py upgrade --env nonprod --upgrade-file /path/to/ga_upgrade.jar

# Verbose logging
python gaus.py upgrade --env nonprod --verbose
```

### Web UI

```bash
python run_web.py                    # http://127.0.0.1:8000
python run_web.py --port 9000        # custom port
python run_web.py --reload           # auto-reload for development
```

Or use the shell scripts:

```bash
server_control/start_server.sh              # foreground
server_control/start_server_background.sh   # background (nohup)
server_control/restart_server.sh            # restart
server_control/kill_server.sh               # stop
```

## Project Structure

```
GAUS_public/
├── gaus.py                  # CLI entry point
├── run_web.py               # Web UI launcher
├── requirements.txt
├── config/
│   ├── defaults.yaml        # Timeouts, thresholds, logging defaults
│   └── environments.yaml    # Target environment definitions (not tracked)
├── core/
│   ├── __init__.py          # Version and utilities
│   ├── aws_manager.py       # AMI, EBS, RDS/Aurora backup operations
│   ├── goanywhere_api.py    # GoAnywhere REST API client
│   ├── log_manager.py       # Logger setup and exception hierarchy
│   ├── post_checks.py       # Post-upgrade health checks
│   ├── pre_checks.py        # Pre-upgrade validation
│   ├── slack_notifier.py    # Slack webhook notifications
│   ├── ssh_manager.py       # SSH connection manager (paramiko)
│   └── upgrade_executor.py  # 6-step upgrade workflow
├── web/
│   ├── app.py               # FastAPI application
│   ├── jobs.py              # Background job manager
│   ├── log_streaming.py     # SSE log streaming
│   ├── routes/
│   │   ├── dashboard.py     # Dashboard page
│   │   ├── operations.py    # API endpoints for upgrade operations
│   │   ├── logs.py          # Log streaming endpoints
│   │   └── status.py        # Status API
│   ├── templates/           # Jinja2 HTML templates
│   └── static/              # CSS and JavaScript
└── server_control/          # Shell scripts for server management
```

## How It Works

1. **Pre-checks** — Validates SSH connectivity, disk space, current GoAnywhere version, and upgrade file presence
2. **Backups** — Creates an EC2 AMI, EBS volume snapshots, and an RDS/Aurora snapshot with consistent tagging
3. **Upgrade** — Stops GoAnywhere, runs the upgrade JAR, restarts the service
4. **Post-checks** — Verifies the service is running, confirms the new version, runs a regression test project
5. **Notification** — Sends a Slack summary with all results

## Rollback

GAUS creates tagged backups before every upgrade. If an upgrade fails or the new version has issues:

1. **EC2**: Stop the instance, launch a new one from the AMI shown in the backup summary
2. **EBS**: Create volumes from the EBS snapshots and attach to the instance
3. **RDS/Aurora**: Restore the database from the snapshot

Specific resource IDs are printed in the CLI output and sent to Slack after each backup run.

## Troubleshooting

| Problem | Solution |
|---------|----------|
| `SSH key file not found` | Verify `key_path` in `environments.yaml` points to a valid PEM file |
| `SSH authentication failed` | Check that the key matches the remote `authorized_keys` |
| `AWS credential verification failed` | Run `aws sts get-caller-identity --profile <profile>` to test |
| `Port 8000 already in use` | Run `server_control/kill_server.sh` or pick a different port |
| `No upgrade logs found` | GoAnywhere has never been upgraded on this host — version detection requires at least one prior upgrade log |

## Author

Murat Osmanov

## License

Custom restrictive license — see [LICENSE](LICENSE). Commercial use, resale, and competing forks are prohibited without written consent.
