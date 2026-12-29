"""Which cloud may save, and the copy Google keeps on Azure.

`writer.json` in the standby's container names the one writer. Never written means
Google; not being able to read it never does.
"""

from __future__ import annotations

import json
import logging

import requests

from . import azure_blobs
from .settings import secret, settings

logger = logging.getLogger(__name__)

WRITER_BLOB = "writer.json"
GOOGLE_WRITES = "gcp"
AZURE_WRITES = "azure"
FAILING_BACK = "failback"

TIMEOUT = (3, 3)


class NotWriterError(RuntimeError):
    """This side may not save now. Nothing was written."""


class ChangedOnAzureError(RuntimeError):
    """The standby has saved this document, so Google's copy may not replace it."""


def read_writer() -> tuple[str, str | None]:
    """Who may write, and the ETag to change that against. Raises if it can't be read."""
    held = azure_blobs.read(WRITER_BLOB)
    if held is None:
        return GOOGLE_WRITES, None
    try:
        return str(json.loads(held.data)["writer"]), held.etag
    except (ValueError, KeyError, TypeError):
        return "unreadable", held.etag


def set_writer(writer: str, etag: str | None) -> str:
    return azure_blobs.write(WRITER_BLOB, json.dumps({"writer": writer}).encode(), etag)


def begin_google_save() -> Exception | None:
    """Raise unless Google may save. Returns why the copy can't be made, if Azure is down."""
    try:
        writer, _etag = read_writer()
    except Exception as exc:
        if _side_taking_saves() != "google":
            raise NotWriterError("can't confirm that Google is the active side") from exc
        return exc
    if writer != GOOGLE_WRITES:
        raise NotWriterError(f"the writer is {writer}")
    return None


def save_on_standby(name: str, raw: bytes, etag: str | None) -> str:
    """Write over the version `etag` names, or create if None.

    `etag` must have been read before this checks the writer: a failback that starts
    after the check then changes the ETag, and the write is refused.
    """
    held = azure_blobs.properties(name)
    _claim()
    return azure_blobs.write(
        name, raw, etag, generation=held.generation if held else None, changed_on_azure=True
    )


def _claim() -> None:
    """Raise unless the standby may save, taking over from Google if the Worker has."""
    writer, etag = read_writer()
    if writer == AZURE_WRITES:
        return
    if writer != GOOGLE_WRITES:
        raise NotWriterError(f"the writer is {writer}")
    if _side_taking_saves() != "azure":
        raise NotWriterError("can't confirm that the standby is the active side")
    set_writer(AZURE_WRITES, etag)


def copy_saved(name: str, raw: bytes, generation: int) -> None:
    """Copy what Google just saved. Never raises: the save has already succeeded."""
    try:
        copy(name, raw, generation)
    except Exception as exc:
        log_behind(name, exc)


def log_behind(name: str, why: Exception) -> None:
    logger.warning("replica: behind %s (%s)", name, type(why).__name__)


def copy(name: str, raw: bytes, generation: int) -> None:
    """Bring Azure's copy up to `generation`, unless it is there or past it already."""
    for attempt in (1, 2):
        held = azure_blobs.properties(name)
        if held and held.changed_on_azure:
            raise ChangedOnAzureError(name)
        if held and (held.generation or 0) >= generation:
            return
        try:
            azure_blobs.write(name, raw, held.etag if held else None, generation=generation)
            return
        except azure_blobs.MovedError:
            if attempt == 2:
                raise


def _side_taking_saves() -> str | None:
    """The side the Worker sends people to, or None if saves are frozen or it doesn't say."""
    url = settings().failover_url
    if not url:
        return None
    try:
        response = requests.get(f"{url.rstrip('/')}/status", timeout=TIMEOUT)
        response.raise_for_status()
        answer = response.json()
        return str(answer["active"]) if answer["frozen"] is False else None
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        logger.warning("the failover Worker gave no answer (%s)", type(exc).__name__)
        return None


def tell_worker(action: str, side: str | None = None) -> None:
    """Freeze saves, or activate `side` and unfreeze. Raises unless the Worker confirms."""
    response = requests.post(
        f"{settings().failover_url.rstrip('/')}/{action}",
        json={"side": side} if side else None,
        headers={"Authorization": f"Bearer {secret('FAILOVER-ADMIN-TOKEN').strip()}"},
        timeout=TIMEOUT,
        allow_redirects=False,
    )
    if response.status_code >= 300:
        raise requests.HTTPError(f"{action}: HTTP {response.status_code}")
