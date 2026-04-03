"""
GAUS Log Manager

Provides structured logging with colored console output, file logging,
and step-counter context for upgrade workflow tracking.

Author: Murat Osmanov
"""

import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Custom Exception Hierarchy
# ---------------------------------------------------------------------------

class GAUSError(Exception):
    """Base exception for all GAUS errors."""
    pass


class SSHConnectionError(GAUSError):
    """Raised when SSH connection or command execution fails."""
    pass


class AWSOperationError(GAUSError):
    """Raised when an AWS API operation fails."""
    pass


class PreCheckError(GAUSError):
    """Raised when a pre-upgrade validation check fails."""
    pass


class UpgradeError(GAUSError):
    """Raised when an upgrade step fails."""
    pass


class PostCheckError(GAUSError):
    """Raised when a post-upgrade health check fails."""
    pass


class ConfigError(GAUSError):
    """Raised when configuration loading or validation fails."""
    pass


class SlackNotificationError(GAUSError):
    """Raised when a Slack notification fails to send."""
    pass


class GoAnywhereAPIError(GAUSError):
    """Raised when a GoAnywhere REST API call fails."""
    pass


# ---------------------------------------------------------------------------
# ANSI Color Codes
# ---------------------------------------------------------------------------

class _Colors:
    """ANSI escape codes for terminal colors."""
    RESET = "\033[0m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    RED = "\033[31m"
    CYAN = "\033[36m"
    BOLD = "\033[1m"
    DIM = "\033[2m"


# ---------------------------------------------------------------------------
# Colored Console Formatter
# ---------------------------------------------------------------------------

class ColoredFormatter(logging.Formatter):
    """Logging formatter that applies ANSI color codes based on log level.

    Colors:
        DEBUG    - dim
        INFO     - green
        WARNING  - yellow
        ERROR    - red
        CRITICAL - bold red
    """

    LEVEL_COLORS = {
        logging.DEBUG: _Colors.DIM,
        logging.INFO: _Colors.GREEN,
        logging.WARNING: _Colors.YELLOW,
        logging.ERROR: _Colors.RED,
        logging.CRITICAL: f"{_Colors.BOLD}{_Colors.RED}",
    }

    def __init__(self, fmt: str, datefmt: Optional[str] = None, use_colors: bool = True) -> None:
        super().__init__(fmt, datefmt)
        self.use_colors = use_colors

    def format(self, record: logging.LogRecord) -> str:
        if self.use_colors:
            color = self.LEVEL_COLORS.get(record.levelno, _Colors.RESET)
            original_msg = record.msg
            record.msg = f"{color}{record.msg}{_Colors.RESET}"
            result = super().format(record)
            record.msg = original_msg
            return result
        return super().format(record)


# ---------------------------------------------------------------------------
# Step Context Manager
# ---------------------------------------------------------------------------

class StepContext:
    """Tracks the current step number for structured log output.

    Usage:
        step_context = StepContext(total_steps=6)
        with step_context.step("Creating AMI backup"):
            # ... do work ...
            logger.info("AMI created successfully")
    """

    def __init__(self, total_steps: int) -> None:
        self.total_steps = total_steps
        self.current_step = 0

    def step(self, description: str) -> "_StepScope":
        """Advance to the next step and return a context manager.

        Args:
            description: Human-readable description of the step.

        Returns:
            A context manager that logs step entry/exit.
        """
        self.current_step += 1
        return _StepScope(self, description)

    @property
    def prefix(self) -> str:
        """Return the current step prefix string, e.g. '[STEP 3/6]'."""
        if self.current_step == 0:
            return ""
        return f"[STEP {self.current_step}/{self.total_steps}]"


class _StepScope:
    """Context manager that logs step boundaries."""

    def __init__(self, context: StepContext, description: str) -> None:
        self._context = context
        self._description = description

    def __enter__(self) -> StepContext:
        logger = logging.getLogger("gaus")
        logger.info(f"{self._context.prefix} {self._description}")
        return self._context

    def __exit__(self, exc_type: type, exc_val: Exception, exc_tb: object) -> None:
        logger = logging.getLogger("gaus")
        if exc_type is not None:
            logger.error(
                f"{self._context.prefix} FAILED - {self._description}: {exc_val}"
            )


# ---------------------------------------------------------------------------
# Logger Setup
# ---------------------------------------------------------------------------

def setup_logger(
    log_dir: str = "logs",
    log_level: str = "INFO",
    use_colors: bool = True,
) -> logging.Logger:
    """Configure and return the GAUS logger with console and file handlers.

    Creates a timestamped log file under ``log_dir`` and attaches a colored
    console handler to stderr.

    Args:
        log_dir: Directory for log files (created if missing).
        log_level: Logging level name (DEBUG, INFO, WARNING, ERROR).
        use_colors: Whether to apply ANSI colors in console output.

    Returns:
        Configured ``logging.Logger`` instance named ``gaus``.
    """
    logger = logging.getLogger("gaus")
    logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))

    # Avoid duplicate handlers on repeated calls
    if logger.handlers:
        return logger

    # --- File handler ---
    project_root = Path(__file__).parent.parent
    log_directory = project_root / log_dir
    log_directory.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file_path = log_directory / f"upgrade_{timestamp}.log"

    file_formatter = logging.Formatter(
        fmt="[%(asctime)s] [%(levelname)-8s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    file_handler = logging.FileHandler(str(log_file_path), encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(file_formatter)
    logger.addHandler(file_handler)

    # --- Console handler (stderr so stdout stays clean for piping) ---
    console_formatter = ColoredFormatter(
        fmt="[%(asctime)s] [%(levelname)-8s] %(message)s",
        datefmt="%H:%M:%S",
        use_colors=use_colors,
    )
    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    console_handler.setFormatter(console_formatter)
    logger.addHandler(console_handler)

    logger.info(f"Log file: {log_file_path}")
    return logger


def get_logger() -> logging.Logger:
    """Return the shared GAUS logger (must call ``setup_logger`` first).

    Returns:
        The ``gaus`` logger instance.
    """
    return logging.getLogger("gaus")
