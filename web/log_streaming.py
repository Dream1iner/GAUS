"""
GAUS Web — Real-Time Log Streaming

Provides a custom ``logging.Handler`` that captures log records from the
``gaus`` logger into per-subscriber queues.  An async SSE generator yields
those records as ``text/event-stream`` events for the browser.

Author: Murat Osmanov
"""

import asyncio
import json
import logging
import queue
import re
import threading
import time
from datetime import datetime
from typing import AsyncGenerator, Dict, Optional


_ANSI_ESCAPE_PATTERN = re.compile(r"\033\[[0-9;]*m")


class LogStreamHandler(logging.Handler):
    """Logging handler that fans out log records to subscriber queues.

    Each subscriber (identified by a string key) receives a dedicated
    ``queue.Queue``.  Log records are formatted and placed into every
    active subscriber's queue.
    """

    def __init__(self) -> None:
        super().__init__()
        self._subscribers: Dict[str, queue.Queue] = {}
        self._lock = threading.Lock()

    def subscribe(self, subscriber_id: str) -> queue.Queue:
        """Register a new subscriber and return its queue.

        Args:
            subscriber_id: Unique identifier for the subscriber.

        Returns:
            A ``queue.Queue`` that will receive formatted log entries.
        """
        log_queue: queue.Queue = queue.Queue(maxsize=1000)
        with self._lock:
            self._subscribers[subscriber_id] = log_queue
        return log_queue

    def unsubscribe(self, subscriber_id: str) -> None:
        """Remove a subscriber and discard its queue.

        Args:
            subscriber_id: The subscriber to remove.
        """
        with self._lock:
            self._subscribers.pop(subscriber_id, None)

    def emit(self, record: logging.LogRecord) -> None:
        """Distribute a log record to all active subscribers.

        Records that cannot be placed (queue full) are silently dropped
        to avoid backpressure on the logging pipeline.

        Args:
            record: The log record emitted by the ``gaus`` logger.
        """
        log_entry = self._format_record(record)
        with self._lock:
            subscriber_ids = list(self._subscribers.keys())

        for subscriber_id in subscriber_ids:
            subscriber_queue = self._subscribers.get(subscriber_id)
            if subscriber_queue is not None:
                try:
                    subscriber_queue.put_nowait(log_entry)
                except queue.Full:
                    # Drop the message rather than blocking the logger
                    pass

    @staticmethod
    def _format_record(record: logging.LogRecord) -> Dict[str, str]:
        """Convert a log record into a JSON-serializable dict.

        ANSI escape codes are stripped so the browser receives clean text.

        Args:
            record: The raw log record.

        Returns:
            Dict with ``timestamp``, ``level``, and ``message`` keys.
        """
        clean_message = _ANSI_ESCAPE_PATTERN.sub("", record.getMessage())

        return {
            "timestamp": datetime.fromtimestamp(record.created).strftime("%H:%M:%S"),
            "level": record.levelname,
            "message": clean_message,
        }


# Module-level singleton for the stream handler
_stream_handler: Optional[LogStreamHandler] = None


def setup_log_streaming() -> LogStreamHandler:
    """Attach the ``LogStreamHandler`` to the ``gaus`` logger.

    Safe to call multiple times — the handler is only added once.

    Returns:
        The singleton ``LogStreamHandler`` instance.
    """
    global _stream_handler

    if _stream_handler is not None:
        return _stream_handler

    _stream_handler = LogStreamHandler()
    _stream_handler.setLevel(logging.DEBUG)

    gaus_logger = logging.getLogger("gaus")
    gaus_logger.addHandler(_stream_handler)

    return _stream_handler


def get_stream_handler() -> Optional[LogStreamHandler]:
    """Return the singleton stream handler, or None if not yet initialized."""
    return _stream_handler


async def log_stream_generator(
    subscriber_id: str,
    stream_handler: LogStreamHandler,
    keepalive_interval_seconds: float = 15.0,
) -> AsyncGenerator[str, None]:
    """Async generator that yields SSE-formatted log events.

    Polls the subscriber's queue in a non-blocking loop and yields
    ``data:`` lines suitable for a ``text/event-stream`` response.
    Sends a keepalive comment every ``keepalive_interval_seconds``
    to prevent proxy/browser timeouts.

    Args:
        subscriber_id: The subscriber to stream logs for.
        stream_handler: The ``LogStreamHandler`` with the subscriber queue.
        keepalive_interval_seconds: Seconds between keepalive pings.

    Yields:
        SSE-formatted strings (``data: {...}\\n\\n`` or ``: keepalive\\n\\n``).
    """
    log_queue = stream_handler.subscribe(subscriber_id)
    last_keepalive_time = time.monotonic()

    try:
        while True:
            try:
                log_entry = log_queue.get_nowait()
                yield f"data: {json.dumps(log_entry)}\n\n"
                last_keepalive_time = time.monotonic()
            except queue.Empty:
                # Send keepalive if enough time has elapsed
                elapsed_since_keepalive = time.monotonic() - last_keepalive_time
                if elapsed_since_keepalive >= keepalive_interval_seconds:
                    yield ": keepalive\n\n"
                    last_keepalive_time = time.monotonic()

                # Yield control to the event loop briefly
                await asyncio.sleep(0.1)
    finally:
        stream_handler.unsubscribe(subscriber_id)
