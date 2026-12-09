"""Where the training log lives: one JSON blob, read whole and written whole.

Every error raises: the log is the product, and an empty fallback would be
saved over a year of training. Only a never-created blob reads as empty.
Writes carry `If-Match`, and `update()` retries once on a conflict. With no
container configured the log is a local file.
"""

from __future__ import annotations

import logging
import pathlib
from collections.abc import Callable, Collection
from typing import Any

from appkit.integrity import IntegrityError

from . import integrity
from .model import Log
from .settings import credential, settings

logger = logging.getLogger(__name__)

BLOB_NAME = "gymlog.json"

# A cached Garmin login session, so the job needn't re-authenticate with a password.
GARMIN_SESSION_BLOB_NAME = "garmin-session.json"

# Kept out of the log, so it neither grows that document nor races its ETag.
CHAT_BLOB_NAME = "chat.json"


class ConflictError(RuntimeError):
    """The document changed between being read and being written."""


def load() -> tuple[Log, str | None]:
    """Read the log and its ETag; a never-created blob is an empty log, not a failure."""
    blob = _blob()
    if blob is None:
        return _load_local()

    from azure.core.exceptions import ResourceNotFoundError

    try:
        stream = blob.download_blob()
        raw = stream.readall()
    except ResourceNotFoundError:
        logger.info("no log document yet; starting an empty one")
        return Log(), None

    etag = stream.properties.etag
    return Log.from_json(raw.decode("utf-8")), etag


def save(log: Log, etag: str | None = None, *, tolerated: Collection[str] = ()) -> str | None:
    """Write the log, refusing to clobber a document that moved underneath us.

    `etag` None means "must be a create". `tolerated` are integrity problems
    the stored log already had, so an old violation can't block every save.
    """
    problems = [p for p in integrity.check(log) if p not in tolerated]
    if problems:
        raise IntegrityError(problems)

    blob = _blob()
    if blob is None:
        _save_local(log)
        return None  # a local file has no etag

    from azure.core import MatchConditions
    from azure.core.exceptions import ResourceExistsError, ResourceModifiedError

    body = log.to_json().encode("utf-8")
    try:
        if etag is None:
            result = blob.upload_blob(body, overwrite=False)
        else:
            result = blob.upload_blob(
                body,
                overwrite=True,
                etag=etag,
                match_condition=MatchConditions.IfNotModified,
            )
    except (ResourceModifiedError, ResourceExistsError) as exc:
        raise ConflictError("the log changed while this session was being written") from exc

    return result.get("etag") if isinstance(result, dict) else None


def update(change: Callable[[Log], Log]) -> Log:
    """Read, apply `change`, write, retrying once if the document moved.

    `change` must be pure: on a conflict it runs a second time.
    """
    for attempt in (1, 2):
        log, etag = load()
        already = integrity.check(log)
        updated = change(log)
        try:
            save(updated, etag, tolerated=already)
        except ConflictError:
            if attempt == 2:
                raise
            logger.warning("log changed under us, retrying against the newer document")
            continue
        return updated
    raise AssertionError("unreachable")


def _blob(name: str = BLOB_NAME) -> Any:
    """A client for `name` in the state container, or None when none is configured."""
    url = settings().state_container_url
    if not url:
        return None

    from azure.storage.blob import BlobClient

    return BlobClient.from_blob_url(f"{url.rstrip('/')}/{name}", credential=credential())


def local_path() -> pathlib.Path:
    return pathlib.Path(settings().local_state_path)


def load_garmin_session() -> str | None:
    """The cached Garmin login session, or None; absence just means a fresh login."""
    return _load_side(GARMIN_SESSION_BLOB_NAME)


def save_garmin_session(token_json: str) -> None:
    """Persist a refreshed Garmin login session, overwriting any previous one."""
    _save_side(GARMIN_SESSION_BLOB_NAME, token_json)


def load_chat() -> str | None:
    """The saved chat conversation as raw JSON, or None if there has never been one."""
    return _load_side(CHAT_BLOB_NAME)


def save_chat(conversation_json: str) -> None:
    """Persist the chat, overwriting it. No ETag: a lost race costs one exchange."""
    _save_side(CHAT_BLOB_NAME, conversation_json)


_LOCAL_SUFFIXES = {CHAT_BLOB_NAME: ".chat.json", GARMIN_SESSION_BLOB_NAME: ".garmin-session.json"}


def load_raw(name: str) -> bytes | None:
    """A document's bytes exactly as stored, for the backup, or None if never written."""
    blob = _blob(name)
    if blob is None:
        path = local_path() if name == BLOB_NAME else _local_side_path(name)
        return path.read_bytes() if path.exists() else None

    from azure.core.exceptions import ResourceNotFoundError

    try:
        data: bytes = blob.download_blob().readall()
    except ResourceNotFoundError:
        return None
    return data


def _local_side_path(name: str) -> pathlib.Path:
    return local_path().with_suffix(_LOCAL_SUFFIXES[name])


def _load_side(name: str) -> str | None:
    """A small blob beside the log, or None if it has never been written."""
    raw = load_raw(name)
    return None if raw is None else raw.decode("utf-8")


def _save_side(name: str, text: str) -> None:
    blob = _blob(name)
    if blob is None:
        path = _local_side_path(name)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
        return

    blob.upload_blob(text.encode("utf-8"), overwrite=True)


def _load_local() -> tuple[Log, str | None]:
    path = local_path()
    if not path.exists():
        logger.info("no local log at %s; starting an empty one", path)
        return Log(), None
    return Log.from_json(path.read_text(encoding="utf-8")), None


def _save_local(log: Log) -> None:
    """Write via a temporary file and rename, which is atomic."""
    path = local_path()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(log.to_json(), encoding="utf-8")
    tmp.replace(path)
    return None
