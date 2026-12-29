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
ADMIN_TOKEN = "FAILOVER-ADMIN-TOKEN"  # noqa: S105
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
        if side_taking_saves() != "google":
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
    written = azure_blobs.write(
        name, raw, etag, generation=held.generation if held else None, changed_on_azure=True
    )
    if etag is None:
        _confirm_created(name, written)
    return written


def _confirm_created(name: str, etag: str) -> None:
    """Take back a new document if a failback began first.

    There was no ETag for it to change, so it may have finished without seeing this.
    """
    writer, _etag = read_writer()
    if writer != AZURE_WRITES:
        azure_blobs.delete(name, etag)
        raise NotWriterError(f"the writer became {writer}")


def _claim() -> None:
    """Raise unless the standby may save, taking over from Google if the Worker has."""
    writer, etag = read_writer()
    if writer == AZURE_WRITES:
        return
    if writer != GOOGLE_WRITES:
        raise NotWriterError(f"the writer is {writer}")
    if side_taking_saves() != "azure":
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


def side_taking_saves() -> str | None:
    """The side the Worker sends people to, or None if saves are frozen or it doesn't say."""
    url = settings().failover_url
    if not url:
        return None
    try:
        active, frozen = _state(
            requests.get(f"{url.rstrip('/')}/status", timeout=TIMEOUT, allow_redirects=False)
        )
        return None if frozen else active
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        logger.warning("the failover Worker gave no answer (%s)", type(exc).__name__)
        return None


def _state(response: requests.Response) -> tuple[str, bool]:
    """The active side and whether saves are frozen, as every answer of the Worker's says."""
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}")
    answer = response.json()
    if answer["active"] not in ("google", "azure") or not isinstance(answer["frozen"], bool):
        raise ValueError("not a state")
    return answer["active"], answer["frozen"]


def tell_worker(action: str, side: str | None = None) -> None:
    """`freeze` saves, or `activate` a side and unfreeze. Raises unless the Worker did it."""
    response = requests.post(
        f"{settings().failover_url.rstrip('/')}/{action}",
        json={"side": side} if side else None,
        headers={"Authorization": f"Bearer {secret(ADMIN_TOKEN).strip()}"},
        timeout=TIMEOUT,
        allow_redirects=False,
    )
    active, frozen = _state(response)
    if frozen != (action == "freeze") or side not in (None, active):
        raise ValueError(f"the Worker didn't {action}")
