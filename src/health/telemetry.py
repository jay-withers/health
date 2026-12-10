"""Logging to stdout, as JSON on Cloud Run so Cloud Logging reads each line's severity."""

from __future__ import annotations

import json
import logging
import os
import sys

from .settings import settings

# Chatty at INFO and say nothing useful about a session.
_NOISY = ("httpx", "httpcore", "google.auth", "urllib3")


class _CloudFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # The base class appends the traceback, keeping it in the same entry.
        return json.dumps(
            {
                "severity": record.levelname,
                "message": super().format(record),
                "logger": record.name,
            }
        )


def configure() -> None:
    """Send every logger to stdout. A service or job on Cloud Run gets JSON."""
    handler = logging.StreamHandler(sys.stdout)
    if os.environ.get("K_SERVICE") or os.environ.get("CLOUD_RUN_JOB"):
        handler.setFormatter(_CloudFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s %(message)s"))
    logging.basicConfig(
        level=getattr(logging, settings().log_level.upper(), logging.INFO), handlers=[handler]
    )
    for noisy in _NOISY:
        logging.getLogger(noisy).setLevel(logging.WARNING)
