"""Structured JSON logging with a per-process run id.

Every log line carries the run id so a batch of validated queries can be traced
back to one invocation. Query text is never logged in full: the guardrail sits
next to a warehouse and generated SQL can contain values a user typed, so only a
sha256 prefix of the statement is emitted.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import uuid
from datetime import UTC, datetime

RUN_ID = os.environ.get("NL2SQL_GUARD_RUN_ID") or uuid.uuid4().hex[:12]

_RESERVED = {
    "args", "asctime", "created", "exc_info", "exc_text", "filename", "funcName",
    "levelname", "levelno", "lineno", "module", "msecs", "message", "msg", "name",
    "pathname", "process", "processName", "relativeCreated", "stack_info",
    "thread", "threadName", "taskName",
}


class JsonFormatter(logging.Formatter):
    """Render a LogRecord as a single JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "run_id": RUN_ID,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, sort_keys=False)


class TextFormatter(logging.Formatter):
    """Human readable fallback for local debugging."""

    def __init__(self) -> None:
        super().__init__(fmt="%(asctime)s %(levelname)-7s %(name)s %(message)s", datefmt="%H:%M:%S")


def setup_logging(level: str = "INFO", fmt: str = "json") -> logging.Logger:
    """Install a single stderr handler and return the package logger."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(stream=sys.stderr)
    handler.setFormatter(JsonFormatter() if fmt.lower() == "json" else TextFormatter())
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    return logging.getLogger("nl2sql_guard")


def sql_fingerprint(sql: str) -> str:
    """Stable short hash of a statement, safe to log."""
    return hashlib.sha256(sql.encode("utf-8")).hexdigest()[:12]
