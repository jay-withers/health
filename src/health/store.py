"""Where the training log lives: one JSON object in a bucket, read and written whole.

Every error raises: the log is the product, and an empty fallback would be
saved over a year of training. Only a never-created object reads as empty.
Writes match the version read (a generation on Google, an ETag on the Azure standby),
and `update()` retries once on a conflict. With neither configured the log is a local
file, except on Cloud Run and in a container app.
"""

from __future__ import annotations

import logging
import pathlib
from collections.abc import Callable, Collection
from typing import Any, Literal

from appkit.integrity import IntegrityError

from . import azure_blobs, failover, integrity
from .model import Log
from .settings import on_cloud_run, on_container_app, replicating, settings, storage_client

logger = logging.getLogger(__name__)

BLOB_NAME = "gymlog.json"

# A cached Garmin login session, so the job needn't re-authenticate with a password.
GARMIN_SESSION_BLOB_NAME = "garmin-session.json"

# Kept out of the log, so it neither grows that document nor races its generation.
CHAT_BLOB_NAME = "chat.json"


# What a write is matched against: a Google generation or an Azure ETag.
Version = int | str


class ConflictError(RuntimeError):
    """The document changed between being read and being written."""


def load() -> tuple[Log, Version | None]:
    """Read the log and its version; a never-created object is an empty log, not a failure."""
    if _home() == "local":
        return _load_local()

    found = _read(BLOB_NAME)
    if found is None:
        logger.info("no log document yet; starting an empty one")
        return Log(), None
    raw, version = found
    return Log.from_json(raw.decode("utf-8")), version


def save(
    log: Log, version: Version | None = None, *, tolerated: Collection[str] = ()
) -> Version | None:
    """Write the log, refusing to clobber a document that moved underneath us.

    `version` None means "must be a create". `tolerated` are integrity
    problems the stored log already had, so an old violation can't block every save.
    One more of the same kind is still refused.
    """
    problems = integrity.added(tolerated, integrity.check(log))
    if problems:
        raise IntegrityError(problems)

    if _home() == "local":
        _save_local(log)
        return None  # a local file has no version
    return _write(BLOB_NAME, log.to_json().encode("utf-8"), version)


def update(change: Callable[[Log], Log]) -> Log:
    """Read, apply `change`, write, retrying once if the document moved.

    `change` must be pure: on a conflict it runs a second time.
    """
    for attempt in (1, 2):
        log, version = load()
        already = integrity.check(log)
        updated = change(log)
        try:
            save(updated, version, tolerated=already)
        except ConflictError:
            if attempt == 2:
                raise
            logger.warning("log changed under us, retrying against the newer document")
            continue
        return updated
    raise AssertionError("unreachable")


def _write(name: str, raw: bytes, version: Version | None) -> Version:
    """Write a document over the version it was read at, or create it if None."""
    if _home() == "azure":
        return _save_on_azure(name, raw, None if version is None else str(version))
    return _save_on_google(name, raw, 0 if version is None else int(version))


def _save_on_google(name: str, raw: bytes, expected: int) -> int:
    """Write one document to the bucket and, when that is on, copy it to the standby."""
    if not replicating():
        return write_bucket(name, raw, expected)

    azure_down = failover.begin_google_save()
    generation = write_bucket(name, raw, expected)
    if azure_down:
        failover.log_behind(name, azure_down)
    else:
        failover.copy_saved(name, raw, generation)
    return generation


def write_bucket(name: str, raw: bytes, expected: int | None) -> int:
    """Write an object if its generation is `expected` (0: it doesn't exist; None: any)."""
    from google.api_core.exceptions import PreconditionFailed

    blob = _blob(name)
    condition = {} if expected is None else {"if_generation_match": expected}
    try:
        blob.upload_from_string(raw, content_type="application/json", **condition)
    except PreconditionFailed as exc:
        raise ConflictError(f"{name} changed while this was being written") from exc
    generation: int = blob.generation
    return generation


def _save_on_azure(name: str, raw: bytes, etag: str | None) -> str:
    try:
        return failover.save_on_standby(name, raw, etag)
    except azure_blobs.MovedError as exc:
        raise ConflictError(f"{name} changed while this was being written") from exc


def _home() -> Literal["local", "google", "azure"]:
    """Where this process keeps its documents. Raises if the settings don't make sense."""
    cfg = settings()
    if cfg.log_container_url and cfg.state_bucket:
        raise RuntimeError("LOG_CONTAINER_URL and STATE_BUCKET are both set")
    # A file in either goes with the instance, taking whatever was logged.
    if on_cloud_run() and not cfg.state_bucket:
        raise RuntimeError("STATE_BUCKET is not set")
    if on_container_app() and not cfg.log_container_url:
        raise RuntimeError("LOG_CONTAINER_URL is not set")
    if cfg.log_container_url:
        return "azure"
    return "google" if cfg.state_bucket else "local"


def _read(name: str) -> tuple[bytes, Version] | None:
    """A stored document and its version, or None if it has never been written."""
    if _home() == "google":
        return read_bucket(name)
    held = azure_blobs.read(name)
    return None if held is None else (held.data, held.etag)


def _blob(name: str) -> Any:
    return storage_client().bucket(settings().state_bucket).blob(name)


def read_bucket(name: str) -> tuple[bytes, int] | None:
    """An object and its generation, or None if it has never been written."""
    from google.api_core.exceptions import NotFound

    blob = _blob(name)
    try:
        data: bytes = blob.download_as_bytes()
    except NotFound:
        # A missing bucket is a 404 too, and must not read as a first run: listing raises for it.
        list(storage_client().list_blobs(settings().state_bucket, prefix=name, max_results=1))
        return None
    return data, blob.generation


def local_path() -> pathlib.Path:
    return pathlib.Path(settings().local_state_path)


def load_garmin_session() -> str | None:
    """The cached Garmin login session, or None; absence just means a fresh login."""
    _refuse_on_standby()
    return _load_side(GARMIN_SESSION_BLOB_NAME)


def save_garmin_session(token_json: str) -> None:
    """Persist a refreshed Garmin login session, overwriting any previous one."""
    _refuse_on_standby()
    _save_side(GARMIN_SESSION_BLOB_NAME, token_json)


def _refuse_on_standby() -> None:
    if _home() == "azure":
        raise RuntimeError("the standby doesn't sync from Garmin")


def load_chat() -> str | None:
    """The saved chat conversation as raw JSON, or None if there has never been one."""
    return _load_side(CHAT_BLOB_NAME)


def save_chat(conversation_json: str) -> None:
    """Replace the whole chat, whatever it holds."""
    update_chat(lambda _current: conversation_json)


def update_chat(change: Callable[[str | None], str]) -> None:
    """Read the chat, apply `change`, write, retrying once if it moved, as `update` does."""
    if _home() == "local":
        _save_side(CHAT_BLOB_NAME, change(load_chat()))
        return
    for attempt in (1, 2):
        found = _read(CHAT_BLOB_NAME)
        raw, version = found or (None, None)
        updated = change(None if raw is None else raw.decode("utf-8")).encode("utf-8")
        try:
            _write(CHAT_BLOB_NAME, updated, version)
            return
        except ConflictError:
            if attempt == 2:
                raise
            logger.warning("chat changed under us, retrying against the newer one")


_LOCAL_SUFFIXES = {CHAT_BLOB_NAME: ".chat.json", GARMIN_SESSION_BLOB_NAME: ".garmin-session.json"}


def load_raw(name: str) -> bytes | None:
    """A document's bytes exactly as stored, for the backup, or None if never written."""
    if _home() == "local":
        path = local_path() if name == BLOB_NAME else _local_side_path(name)
        return path.read_bytes() if path.exists() else None
    found = _read(name)
    return None if found is None else found[0]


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
    raw = text.encode("utf-8")
    if _home() == "local":
        path = _local_side_path(name)
        _stage(path, raw).replace(path)
    else:
        write_bucket(name, raw, None)


def _load_local() -> tuple[Log, Version | None]:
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
