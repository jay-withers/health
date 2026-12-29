"""Where the training log lives: one JSON object in a bucket, read and written whole.

Every error raises: the log is the product, and an empty fallback would be
saved over a year of training. Only a never-created object reads as empty.
Writes match the generation read (0 for a create), and `update()` retries once
on a conflict. With no bucket configured the log is a local file, except on Cloud Run.
"""

from __future__ import annotations

import logging
import pathlib
from collections.abc import Callable, Collection
from typing import Any

from appkit.integrity import IntegrityError

from . import integrity
from .model import Log
from .settings import on_cloud_run, settings, storage_client

logger = logging.getLogger(__name__)

BLOB_NAME = "gymlog.json"

# A cached Garmin login session, so the job needn't re-authenticate with a password.
GARMIN_SESSION_BLOB_NAME = "garmin-session.json"

# Kept out of the log, so it neither grows that document nor races its generation.
CHAT_BLOB_NAME = "chat.json"


class ConflictError(RuntimeError):
    """The document changed between being read and being written."""


def load() -> tuple[Log, int | None]:
    """Read the log and its generation; a never-created object is an empty log, not a failure."""
    blob = _blob()
    if blob is None:
        return _load_local()

    raw = _download(blob)
    if raw is None:
        logger.info("no log document yet; starting an empty one")
        return Log(), None
    return Log.from_json(raw.decode("utf-8")), blob.generation


def save(log: Log, generation: int | None = None, *, tolerated: Collection[str] = ()) -> int | None:
    """Write the log, refusing to clobber a document that moved underneath us.

    `generation` None means "must be a create". `tolerated` are integrity
    problems the stored log already had, so an old violation can't block every save.
    """
    problems = [p for p in integrity.check(log) if p not in tolerated]
    if problems:
        raise IntegrityError(problems)

    blob = _blob()
    if blob is None:
        _save_local(log)
        return None  # a local file has no generation

    from google.api_core.exceptions import PreconditionFailed

    try:
        blob.upload_from_string(
            log.to_json().encode("utf-8"),
            content_type="application/json",
            if_generation_match=0 if generation is None else generation,
        )
    except PreconditionFailed as exc:
        raise ConflictError("the log changed while this session was being written") from exc

    written: int | None = blob.generation
    return written


def update(change: Callable[[Log], Log]) -> Log:
    """Read, apply `change`, write, retrying once if the document moved.

    `change` must be pure: on a conflict it runs a second time.
    """
    for attempt in (1, 2):
        log, generation = load()
        already = integrity.check(log)
        updated = change(log)
        try:
            save(updated, generation, tolerated=already)
        except ConflictError:
            if attempt == 2:
                raise
            logger.warning("log changed under us, retrying against the newer document")
            continue
        return updated
    raise AssertionError("unreachable")


def _blob(name: str = BLOB_NAME) -> Any:
    """The object `name` in the state bucket, or None when none is configured."""
    bucket = settings().state_bucket
    if not bucket:
        if on_cloud_run():
            # A file there goes with the instance, taking whatever was logged.
            raise RuntimeError("STATE_BUCKET is not set")
        return None
    return storage_client().bucket(bucket).blob(name)


def _download(blob: Any) -> bytes | None:
    """The object's bytes, or None if it has never been written."""
    from google.api_core.exceptions import NotFound

    try:
        data: bytes = blob.download_as_bytes()
    except NotFound:
        # A missing bucket is a 404 too, and must not read as a first run: listing raises for it.
        list(storage_client().list_blobs(settings().state_bucket, prefix=blob.name, max_results=1))
        return None
    return data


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
    """Persist the chat, overwriting it. No precondition: a lost race costs one exchange."""
    _save_side(CHAT_BLOB_NAME, conversation_json)


_LOCAL_SUFFIXES = {CHAT_BLOB_NAME: ".chat.json", GARMIN_SESSION_BLOB_NAME: ".garmin-session.json"}


def load_raw(name: str) -> bytes | None:
    """A document's bytes exactly as stored, for the backup, or None if never written."""
    blob = _blob(name)
    if blob is None:
        path = local_path() if name == BLOB_NAME else _local_side_path(name)
        return path.read_bytes() if path.exists() else None
    return _download(blob)


def replace_local(log: bytes, chat: bytes | None) -> None:
    """Make the local files a restored backup's bytes.

    With no chat the old one goes, as it was about another log. Everything is
    written before anything is replaced, so a full disk changes nothing.
    """
    chat_path = _local_side_path(CHAT_BLOB_NAME)
    staged = [(_stage(local_path(), log), local_path())]
    if chat is not None:
        staged.append((_stage(chat_path, chat), chat_path))
    for tmp, path in staged:
        tmp.replace(path)
    if chat is None:
        chat_path.unlink(missing_ok=True)


def _stage(path: pathlib.Path, raw: bytes) -> pathlib.Path:
    """`raw` in a temporary file beside `path`, ready to rename over it.

    Readable only by its owner: a restored log is the real one.
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.unlink(missing_ok=True)
    tmp.touch(mode=0o600)
    tmp.write_bytes(raw)
    return tmp


def _local_side_path(name: str) -> pathlib.Path:
    return local_path().with_suffix(_LOCAL_SUFFIXES[name])


def _load_side(name: str) -> str | None:
    """A small document beside the log, or None if it has never been written."""
    raw = load_raw(name)
    return None if raw is None else raw.decode("utf-8")


def _save_side(name: str, text: str) -> None:
    blob = _blob(name)
    if blob is None:
        path = _local_side_path(name)
        _stage(path, text.encode("utf-8")).replace(path)
        return

    blob.upload_from_string(text.encode("utf-8"), content_type="application/json")


def _load_local() -> tuple[Log, int | None]:
    path = local_path()
    if not path.exists():
        logger.info("no local log at %s; starting an empty one", path)
        return Log(), None
    return Log.from_json(path.read_text(encoding="utf-8")), None


def _save_local(log: Log) -> None:
    """Write via a temporary file and rename, which is atomic."""
    path = local_path()
    _stage(path, log.to_json().encode("utf-8")).replace(path)
    return None
