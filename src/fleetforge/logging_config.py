"""Structured single-line JSON logging on stdout for Fleetforge services."""

from __future__ import annotations

import datetime as dt
import json
import logging
import sys

_QUIET_LOGGERS = ("httpx", "httpcore")


class JsonLineFormatter(logging.Formatter):
    """Serialize each log record with `json.dumps` so quotes and newlines stay valid JSON."""

    def format(self, record: logging.LogRecord) -> str:
        ts = dt.datetime.fromtimestamp(record.created, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%S%z")
        payload: dict[str, str] = {
            "ts": ts,
            "level": record.levelname,
            "severity": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info and any(record.exc_info):
            payload["exc_info"] = self.formatException(record.exc_info)
        elif record.exc_text:
            payload["exc_info"] = record.exc_text
        if record.stack_info:
            payload["stack_info"] = self.formatStack(record.stack_info)
        # Replace lone UTF-16 surrogates so strict UTF-8 stdout never raises UnicodeEncodeError.
        return (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            .encode("utf-8", errors="replace")
            .decode("utf-8")
        )


def configure_logging(level: int = logging.INFO) -> None:
    """Route root logs to stdout as single-line JSON and suppress HTTP client INFO noise."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLineFormatter())
    logging.basicConfig(level=level, handlers=[handler], force=True)
    quiet_level = max(level, logging.WARNING)
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(quiet_level)
