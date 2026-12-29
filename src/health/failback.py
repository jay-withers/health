"""`health replicate` catches Azure's copies up; `health failback` brings the data home.

Both run on Google. Neither logs a document's contents.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from . import azure_blobs, failover, integrity, store
from .settings import replicating, settings

logger = logging.getLogger(__name__)

DOCUMENTS = (store.BLOB_NAME, store.CHAT_BLOB_NAME)


class OnlyOnAzureError(RuntimeError):
    """Azure holds a document that Google doesn't."""


def _set_up() -> bool:
    try:
        if settings().state_bucket and replicating():
            return True
        logger.error("copying to the standby is off: this runs only on Google, with it on")
    except RuntimeError as exc:
        logger.error("%s", exc)
    return False


def replicate() -> int:
    """Copy every document whose copy is behind. 0 when all are current."""
    if not _set_up():
        return 1
    try:
        writer, _etag = failover.read_writer()
    except Exception as exc:
        logger.error("replica: can't read the writer (%s)", type(exc).__name__)
        return 1
    if writer != failover.GOOGLE_WRITES:
        logger.info("replica: the standby is the writer (%s), nothing copied", writer)
        return 0

    failed = False
    for name in DOCUMENTS:
        try:
            _catch_up(name)
        except Exception as exc:
            failover.log_behind(name, exc)
            failed = True
    if failed:
        return 1
    logger.info("replica: all documents current")
    return 0


def _catch_up(name: str) -> None:
    saved = store.read_bucket(name)
    if saved:
        failover.copy(name, *saved)
    elif azure_blobs.properties(name):
        raise OnlyOnAzureError(name)


def run(keep: str | None = None) -> int:
    """Move the standby's saves to Google and switch back to it. 0 when Google is active.

    Safe to run again after a crash at any point: until it finishes, neither side saves.
    """
    if not _set_up():
        return 1
    try:
        writer, _etag = failover.read_writer()
    except Exception as exc:
        logger.error(
            "failback: can't read who may save (%s); nothing was changed", type(exc).__name__
        )
        return 1
    try:
        failover.tell_worker("freeze")
    except Exception as exc:
        logger.error(
            "failback: the Worker didn't confirm the freeze (%s); no data was touched, but "
            "check its /status",
            type(exc).__name__,
        )
        return 1
    try:
        return _fail_back(keep, writer)
    except Exception as exc:
        logger.error(
            "failback: stopped (%s); saves stay frozen until you run it again", type(exc).__name__
        )
        return 1


def _fail_back(keep: str | None, before: str) -> int:
    try:
        writer, etag = failover.read_writer()
        if writer == failover.GOOGLE_WRITES:
            try:
                # The new ETag refuses a standby's first save already past its checks.
                failover.set_writer(failover.GOOGLE_WRITES, etag)
            except azure_blobs.MovedError:
                before = failover.AZURE_WRITES
                writer, etag = failover.read_writer()
    except Exception as exc:
        if before != failover.GOOGLE_WRITES:
            raise
        failover.tell_worker("activate", "google")
        logger.error(
            "failback: lost Azure (%s); the standby had saved nothing, so Google is active",
            type(exc).__name__,
        )
        return 1
    if writer == failover.GOOGLE_WRITES:
        logger.info("failback: Google is already the writer, so there is nothing to move")
        failover.tell_worker("activate", "google")
        logger.info("failback: Google is active")
        return 0
    if writer != failover.FAILING_BACK:
        etag = failover.set_writer(failover.FAILING_BACK, etag)
    logger.info("failback: neither side may save")

    # Every document is judged before any is written.
    pairs = [_Pair(name, store.read_bucket(name), azure_blobs.read(name)) for name in DOCUMENTS]
    pairs = [pair for pair in pairs if pair.google or pair.azure]
    diverged = [pair for pair in pairs if pair.newer == "both"]
    for pair in diverged:
        logger.warning("failback: %s: both sides changed it: %s", pair.name, pair.versions)
    winners = {pair.name: keep if pair in diverged else pair.newer for pair in pairs}

    if None in winners.values():
        logger.error(
            "failback: run it again with --keep azure or --keep google: that side's version "
            "is used, and the other stays in its store's older versions"
        )
        return _hand_back(etag, pairs)
    for pair in pairs:
        if winners[pair.name] != "azure" or pair.azure_parses:
            continue
        logger.error("failback: %s on Azure doesn't parse: %s", pair.name, pair.versions)
        if keep != "google" or not pair.google:
            logger.error("failback: run it again with --keep google to use Google's version")
            return _hand_back(etag, pairs)
        winners[pair.name] = "google"

    for pair in pairs:
        _settle(pair, winners[pair.name])
    failover.set_writer(failover.GOOGLE_WRITES, etag)
    failover.tell_worker("activate", "google")
    logger.info("failback: Google is active")
    return 0


def _hand_back(etag: str | None, pairs: list[_Pair]) -> int:
    same = [p.name for p in pairs if p.google and p.azure and p.google[0] == p.azure.data]
    settled = f"; already the same on both sides: {', '.join(same)}" if same else ""
    logger.error("failback: this run moved nothing%s", settled)
    failover.set_writer(failover.AZURE_WRITES, etag)
    failover.tell_worker("activate", "azure")
    logger.info("failback: the standby is active again")
    return 1


@dataclass(frozen=True)
class _Pair:
    """Both sides' versions of one document."""

    name: str
    google: tuple[bytes, int] | None
    azure: azure_blobs.Blob | None

    @property
    def newer(self) -> str:
        """Which side has every save: "google", "azure", or "both" if neither does."""
        if self.azure is None:
            return "google"
        if self.google is None:
            return "azure"
        raw, generation = self.google
        if raw == self.azure.data or not self.azure.changed_on_azure:
            return "google"
        return "azure" if self.azure.generation == generation else "both"

    @property
    def versions(self) -> str:
        google = f"generation {self.google[1]}" if self.google else "none"
        azure = f"ETag {self.azure.etag}, version {self.azure.version}" if self.azure else "none"
        return f"Google {google}; Azure {azure}"

    @property
    def azure_parses(self) -> bool:
        if self.name != store.BLOB_NAME or self.azure is None:
            return True
        try:
            integrity.parse(self.azure.data)
        except Exception:
            return False
        return True


def _settle(pair: _Pair, winner: str | None) -> None:
    """Put the winner's bytes on both sides.

    Azure's blob is written even when it already matches: the new ETag refuses a standby
    save that passed its writer check before this began.
    """
    if winner == "azure" and pair.azure:
        raw = pair.azure.data
        generation = store.write_bucket(pair.name, raw, pair.google[1] if pair.google else 0)
    elif pair.google:
        raw, generation = pair.google
    else:
        raise AssertionError("unreachable")
    etag = pair.azure.etag if pair.azure else None
    azure_blobs.write(pair.name, raw, etag, generation=generation)
    logger.info("failback: %s: %s's version is on both sides", pair.name, winner)
