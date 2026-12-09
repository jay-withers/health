"""`health backup`: copy the log off Azure, encrypted, and prove the copy restores.

Each copy is encrypted to the owner's offline key and to a drill key in Key
Vault, so every run can decrypt what it uploaded and check it round-trips. A
document that fails to parse is still uploaded, then fails the run. The Garmin
session blob is not copied: it is a login token, and the next sync makes a new one.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any

from appkit import integrity as kit
from appkit.backup import Backup, Document

from . import integrity, store
from .settings import secret, settings

# Kept from before the rename: every earlier copy is under gym-log/.
APP = "gym-log"


# The bytes the last copy read, so `run` judges what is in R2, not the blob since.
_copied: list[bytes] = []


def _log(raw: bytes) -> None:
    """What "restores" means: the copy parses. A rule-breaking log still gets its copy."""
    _copied.append(raw)
    integrity.parse(raw)


def _chat(raw: bytes) -> None:
    from .chat import parse

    parse(raw.decode("utf-8"))


def _load(name: str) -> Callable[[], bytes | None]:
    return lambda: store.load_raw(name)


# A missing chat (none started yet) is skipped; a missing log fails.
JOB = Backup(
    APP,
    [
        Document(store.BLOB_NAME, _load(store.BLOB_NAME), _log, required=True),
        Document(store.CHAT_BLOB_NAME, _load(store.CHAT_BLOB_NAME), _chat, required=False),
    ],
    settings=settings,
    secret=secret,
)

logger = logging.getLogger(__name__)


def run(client: Any | None = None, now: datetime | None = None) -> int:
    """Back up, then judge the copied log's rules and round trip: 1 if either fails.

    Judged after the copies are in R2, so a bad log alerts with every copy safe.
    """
    _copied.clear()
    failed = JOB.run(client=client, now=now)
    if not _copied:
        return failed  # nothing was read (not configured, or the read failed)
    raw = _copied[0]
    found = kit.problems(raw, integrity.parse, integrity.dump, integrity.check_parsed)
    if found:
        logger.error("integrity: FAIL %s", kit.IntegrityError(found))
        return 1
    logger.info("integrity: ok %s", store.BLOB_NAME)
    return failed


keys = JOB.keys
check_bucket = JOB.check_bucket
r2_client = JOB.r2_client
daily_key = JOB.daily_key
monthly_key = JOB.monthly_key
