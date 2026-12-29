"""The standby's blob container: whole blobs, every write conditional on what was read.

On the standby it is the only store; on Google it holds the copy of each save.
Google reaches it on every save, so a call gives up in seconds and never retries.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from .settings import settings

TIMEOUT_SECONDS = 3
_LIMITS: dict[str, Any] = {
    "retry_total": 0,
    "connection_timeout": TIMEOUT_SECONDS,
    "read_timeout": TIMEOUT_SECONDS,
}


class MovedError(RuntimeError):
    """The blob isn't the one this write was based on."""


@dataclass(frozen=True)
class Blob:
    etag: str
    # Azure's own ID for this version, which survives being overwritten.
    version: str | None
    # The Google generation this holds, or was based on when the standby changed it.
    generation: int | None
    changed_on_azure: bool
    data: bytes = b""


def read(name: str) -> Blob | None:
    """The blob, or None if it was never written. A missing container raises."""
    return _found(lambda: _download(name))


def properties(name: str) -> Blob | None:
    """`read` without the contents."""
    return _found(lambda: _blob(_client(name).get_blob_properties()))


def write(
    name: str,
    data: bytes,
    etag: str | None,
    *,
    generation: int | None = None,
    changed_on_azure: bool = False,
) -> str:
    """Replace the version `etag` names, or create if None. Returns the new ETag."""
    from azure.core import MatchConditions
    from azure.core.exceptions import ResourceExistsError, ResourceModifiedError
    from azure.storage.blob import ContentSettings

    metadata = {}
    if generation is not None:
        metadata["gcs_generation"] = str(generation)
    if changed_on_azure:
        metadata["changed_on_azure"] = "1"
    condition: dict[str, Any] = {"overwrite": False}
    if etag is not None:
        condition = {
            "overwrite": True,
            "etag": etag,
            "match_condition": MatchConditions.IfNotModified,
        }
    try:
        written = _client(name).upload_blob(
            data,
            metadata=metadata,
            content_settings=ContentSettings(content_type="application/json"),
            **condition,
        )
    except (ResourceModifiedError, ResourceExistsError) as exc:
        raise MovedError(f"{name} changed on Azure") from exc
    return str(written["etag"])


def _download(name: str) -> Blob:
    stream = _client(name).download_blob()
    return _blob(stream.properties, stream.readall())


def _blob(found: Any, data: bytes = b"") -> Blob:
    generation = found.metadata.get("gcs_generation")
    return Blob(
        etag=found.etag,
        version=found.version_id,
        generation=int(generation) if generation else None,
        changed_on_azure="changed_on_azure" in found.metadata,
        data=data,
    )


def _found(fetch: Callable[[], Blob]) -> Blob | None:
    from azure.core.exceptions import ResourceNotFoundError

    try:
        return fetch()
    except ResourceNotFoundError as exc:
        # A missing container is a 404 too, and must not read as never written.
        if getattr(exc, "error_code", None) == "BlobNotFound":
            return None
        raise


def _client(name: str) -> Any:
    return _container().get_blob_client(name)


@lru_cache(maxsize=1)
def _container() -> Any:
    from azure.identity import ClientAssertionCredential, ManagedIdentityCredential
    from azure.storage.blob import ContainerClient

    cfg = settings()
    credential: Any
    if cfg.log_container_url:
        url = cfg.log_container_url
        credential = ManagedIdentityCredential(client_id=cfg.azure_client_id or None, **_LIMITS)
    else:
        url = cfg.replica_container_url
        credential = ClientAssertionCredential(
            cfg.replica_tenant_id, cfg.replica_client_id, _google_token, **_LIMITS
        )
    return ContainerClient.from_container_url(url.rstrip("/"), credential=credential, **_LIMITS)


def _google_token() -> str:
    from google.auth.transport.requests import Request
    from google.oauth2 import id_token

    token: str = id_token.fetch_id_token(Request(), "api://AzureADTokenExchange")
    return token
