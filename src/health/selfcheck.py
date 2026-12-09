"""`health selfcheck`: prove a job's container could do a real run, and do nothing.

Loads settings, resolves every secret the jobs read and reads the log, but
writes, sends and calls nothing. Exits 1 on any failure, never printing a value.
"""

from __future__ import annotations

from appkit import selfcheck as kit

# Checked only in the job given a bucket, so a missing R2 key fails that job alone.
from appkit.backup import SECRETS as BACKUP_SECRETS

SECRETS = (
    "DEEPSEEK-API-KEY",
    "RESEND-API-KEY",
    "INSIGHT-EMAIL-TO",
    "GARMIN-EMAIL",
    "GARMIN-PASSWORD",
)

__all__ = ["BACKUP_SECRETS", "SECRETS", "checks", "run"]


def checks() -> list[kit.Check]:
    from . import backup, integrity, store
    from .settings import secret, settings

    return [
        ("settings", settings),
        *kit.secret_checks(SECRETS, secret),
        ("storage", store.load),
        # The round trip only: one old rule violation would otherwise block every release.
        *kit.integrity_checks(
            store.BLOB_NAME,
            lambda: store.load_raw(store.BLOB_NAME),
            integrity.parse,
            integrity.dump,
        ),
        *kit.backup_checks(backup.JOB),
    ]


def run() -> int:
    return kit.run(checks())
