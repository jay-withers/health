"""Logging to stdout, as JSON on Cloud Run so Cloud Logging reads each line's severity.

Errors and page timings also go to Sentry, if it is set up.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import textwrap
import traceback
from types import TracebackType
from typing import Any

from appkit import sentry

from .settings import on_cloud_run, on_container_app, optional_secret, settings

# Stopping: how long open requests get, then the flush. Cloud Run allows 10 in all.
REQUESTS_SECONDS = 6
FLUSH_SECONDS = 3

logger = logging.getLogger(__name__)

# Chatty at INFO and say nothing useful about a session.
_NOISY = ("httpx", "httpcore", "google.auth", "urllib3", "azure")

# Its failures name the day or activity asked for. `garmin.py` logs each one without.
_PRIVATE = ("garminconnect.api",)

_PLAIN = "%(asctime)s %(levelname)-7s %(name)s %(message)s"


_CAUSE = "The above exception was the direct cause of the following exception:"
_CONTEXT = "During handling of the above exception, another exception occurred:"


def _without_messages(exc: BaseException, seen: frozenset[int] = frozenset()) -> str:
    """The traceback as Python prints it, but for the messages, which can quote the log."""
    seen |= {id(exc)}
    kind, frames = type(exc), "".join(traceback.format_tb(exc.__traceback__))
    module = "" if kind.__module__ == "builtins" else f"{kind.__module__}."
    header = f"Traceback (most recent call last):\n{frames}" if frames else ""
    text = f"{header}{module}{kind.__qualname__}"
    if isinstance(exc, BaseExceptionGroup):
        for member in exc.exceptions:
            if id(member) not in seen:
                text += "\n" + textwrap.indent(_without_messages(member, seen), "  ")

    before, joining = exc.__cause__, _CAUSE
    if before is None and not exc.__suppress_context__:
        before, joining = exc.__context__, _CONTEXT
    if before is None or id(before) in seen:
        return text
    return f"{_without_messages(before, seen)}\n\n{joining}\n\n{text}"


class _PrivateFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Another handler may have left its own traceback here, messages included.
        record.exc_text = None
        return super().format(record)

    def formatException(self, ei: Any) -> str:
        return _without_messages(ei[1]) if ei[1] else ""


class _CloudFormatter(_PrivateFormatter):
    def format(self, record: logging.LogRecord) -> str:
        # The base class appends the traceback, keeping it in the same entry.
        return json.dumps(
            {
                "severity": record.levelname,
                "message": super().format(record),
                "logger": record.name,
            }
        )


def _log_uncaught(
    kind: type[BaseException], exc: BaseException, trace: TracebackType | None
) -> None:
    logging.critical("uncaught exception", exc_info=(kind, exc, trace))


def configure() -> None:
    """Send every logger to stdout. A service or job on Cloud Run gets JSON."""
    handler = logging.StreamHandler(sys.stdout)
    if on_cloud_run():
        handler.setFormatter(_CloudFormatter())
    elif on_container_app():
        handler.setFormatter(_PrivateFormatter(_PLAIN))
    else:
        handler.setFormatter(logging.Formatter(_PLAIN))
    if on_cloud_run() or on_container_app():
        sys.excepthook = _log_uncaught
    logging.basicConfig(
        level=getattr(logging, settings().log_level.upper(), logging.INFO), handlers=[handler]
    )
    for noisy in _NOISY:
        logging.getLogger(noisy).setLevel(logging.WARNING)
    for private in _PRIVATE:
        logging.getLogger(private).setLevel(logging.CRITICAL + 1)


def send_errors(job: str = "") -> None:
    """Send our errors and page timings to Sentry, from Cloud Run only.

    `job` names a Cloud Run job, which sends only errors.
    """
    if not on_cloud_run():
        return
    try:
        dsn = optional_secret("SENTRY-DSN") or ""
    except Exception as exc:
        # The type alone: a message could quote the DSN.
        logger.warning("Sentry is off: %s", type(exc).__name__)
        return
    sentry.configure(
        service="health",
        version=os.environ.get("IMAGE_TAG", "").strip() or "unknown",
        cloud="gcp",
        environment=settings().environment,
        dsn=dsn,
        # The MCP SDK catches a crashed tool and logs it itself.
        loggers=["health", "mcp.server.mcpserver"],
        job=job,
        timings=True,
        # The failover Worker polls it.
        untimed=["/takeover"],
    )
