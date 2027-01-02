"""`health selfcheck`: prove a job's container could do a real run, and do nothing.

Loads settings, resolves every secret the jobs read and reads the log, but
writes, sends and calls nothing. Exits 1 on any failure, never printing a value.
"""

from __future__ import annotations

import logging

from appkit import selfcheck as kit

# Checked only in the job given a bucket, so a missing R2 key fails that job alone.
from appkit.backup import SECRETS as BACKUP_SECRETS
from appkit.integrity import roundtrip

SECRETS = (
    "RESEND-API-KEY",
    "INSIGHT-EMAIL-TO",
    "GARMIN-EMAIL",
    "GARMIN-PASSWORD",
)

logger = logging.getLogger(__name__)

__all__ = ["BACKUP_SECRETS", "SECRETS", "checks", "run"]


def checks() -> list[kit.Check]:
    from . import backup, store
    from .settings import secret, settings

    return [
        ("settings", settings),
        *kit.secret_checks(SECRETS, secret),
        ("storage", store.load),
        ("failover", _failover),
        *kit.secret_checks(_failover_secrets(), secret),
        # The round trip only: one old rule violation would otherwise block every release.
        (f"integrity {store.BLOB_NAME}", _round_trip),
        *kit.backup_checks(backup.JOB),
    ]


def _round_trip() -> None:
    from . import integrity, store

    raw = store.load_raw(store.BLOB_NAME)
    found = roundtrip(raw, integrity.parse, integrity.dump) if raw is not None else []
    if found:
        raise RuntimeError(integrity.summary(found))


def _failover_secrets() -> tuple[str, ...]:
    from .failover import ADMIN_TOKEN
    from .settings import replicating

    try:
        return (ADMIN_TOKEN,) if replicating() else ()
    except (RuntimeError, ValueError):
        return ()  # the checks of the settings themselves report it


def _failover() -> None:
    """Fail on half the settings. Azure being down only warns: it must not hold a release."""
    from . import azure_blobs, failback, failover
    from .settings import replicating

    if not replicating():
        return
    try:
        failover.read_writer()
        for name in failback.DOCUMENTS:
            azure_blobs.properties(name)
    except Exception as exc:
        logger.warning("the standby's container can't be read (%s)", type(exc).__name__)


def run() -> int:
    return kit.run(checks())
