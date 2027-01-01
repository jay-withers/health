"""`health replicate` catches Azure's copies up; `health failback` brings the data home.

Both run on Google. Neither logs a document's contents.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from . import azure_blobs, failover, integrity, store
from .settings import replicating, settings

logger = logging.getLogger(__name__)

# Terraform's `max_retries` for the replicate job.
REPLICATE_RETRIES = 1

DOCUMENTS = (store.BLOB_NAME, store.CHAT_BLOB_NAME)


class OnlyOnAzureError(RuntimeError):
    """Azure holds a document that Google doesn't."""


def _set_up() -> bool:
    try:
        if settings().state_bucket and replicating():
            return True
        logger.error("copying to the standby is off: this runs only on Google, with it on")
    except RuntimeError as exc:
        logger.error("can't copy to the standby: %s", exc)
    return False


def _last_attempt() -> bool:
    """Whether Cloud Run won't retry this run. Anywhere else there is no retry."""
    return int(os.environ.get("CLOUD_RUN_TASK_ATTEMPT", REPLICATE_RETRIES)) >= REPLICATE_RETRIES


def replicate() -> int:
    """Copy every document whose copy is behind. 0 when all are current."""
    # An error makes a Sentry issue, which an outage over by the retry isn't worth.
    failure = logging.ERROR if _last_attempt() else logging.WARNING
    if not _set_up():
        return 1
    try:
        writer, _etag = failover.read_writer()
    except Exception as exc:
        logger.log(failure, "replica: can't read the writer (%s)", type(exc).__name__)
        return 1
    if writer == failover.AZURE_WRITES:
        logger.info("replica: the standby is the writer, nothing copied")
        return 0
    if writer != failover.GOOGLE_WRITES:
        logger.error("replica: neither side may save (the writer is %s): run failback", writer)
        return 1

    failures: list[Exception] = []
    for name in DOCUMENTS:
        try:
            _catch_up(name)
        except Exception as exc:
            failover.log_behind(name, exc)
            failures.append(exc)
    if failures:
        logger.log(
            failure, "replica: %d document(s) not copied", len(failures), exc_info=failures[0]
        )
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
    # Then no standby save can have landed since that read, whatever fails below.
    google_active = writer == failover.GOOGLE_WRITES and failover.side_taking_saves() == "google"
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
        return _fail_back(keep, google_active)
    except Exception as exc:
        logger.error(
            "failback: stopped (%s); saves stay frozen until you run it again", type(exc).__name__
        )
        return 1


def _fail_back(keep: str | None, google_active: bool) -> int:
    stranded = False
    try:
        writer, etag = failover.read_writer()
        if writer == failover.GOOGLE_WRITES:
            try:
                # The new ETag refuses a standby's first save already past its checks.
                etag = failover.set_writer(failover.GOOGLE_WRITES, etag)
            except azure_blobs.MovedError:
                google_active = False
                writer, etag = failover.read_writer()
            else:
                stranded = any(_changed_on_azure(name) for name in DOCUMENTS)
    except Exception as exc:
        if not google_active:
            raise
        failover.tell_worker("activate", "google")
        logger.error(
            "failback: lost Azure (%s); the standby had saved nothing, so Google is active",
            type(exc).__name__,
        )
        return 1
    if writer == failover.GOOGLE_WRITES and not stranded:
        logger.info("failback: Google is already the writer, so there is nothing to move")
        failover.tell_worker("activate", "google")
        logger.info("failback: Google is active")
        return 0
    # A save stranded on Azure by a crash sends nobody back to the standby.
    home = writer if writer == failover.GOOGLE_WRITES else failover.AZURE_WRITES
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
        return _hand_back(etag, pairs, home)
    for pair in pairs:
        if winners[pair.name] != "azure" or pair.azure_parses:
            continue
        logger.error("failback: %s on Azure doesn't parse: %s", pair.name, pair.versions)
        if keep != "google" or not pair.google:
            logger.error("failback: run it again with --keep google to use Google's version")
            return _hand_back(etag, pairs, home)
        winners[pair.name] = "google"

    for pair in pairs:
        _settle(pair, winners[pair.name])
    failover.set_writer(failover.GOOGLE_WRITES, etag)
    failover.tell_worker("activate", "google")
    logger.info("failback: Google is active")
    return 0


def _changed_on_azure(name: str) -> bool:
    held = azure_blobs.properties(name)
    return held is not None and held.changed_on_azure


def _hand_back(etag: str | None, pairs: list[_Pair], writer: str) -> int:
    same = [p.name for p in pairs if p.google and p.azure and p.google[0] == p.azure.data]
    settled = f"; already the same on both sides: {', '.join(same)}" if same else ""
    logger.error("failback: this run moved nothing%s", settled)
    side = "google" if writer == failover.GOOGLE_WRITES else "azure"
    failover.set_writer(writer, etag)
    failover.tell_worker("activate", side)
    logger.info("failback: %s is active again", "Google" if side == "google" else "the standby")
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
