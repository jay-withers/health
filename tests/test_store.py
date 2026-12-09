"""Persistence: the log is the product, so these are mostly about losing nothing."""

from __future__ import annotations

import json
import pathlib
import types
from collections.abc import Callable

import azure.storage.blob
import pytest
from azure.core import MatchConditions
from azure.core.exceptions import (
    HttpResponseError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)

from health import settings as settings_module
from health import store
from health.model import Log

from .factories import block, entry, session


def test_a_missing_file_is_a_first_run_not_a_failure():
    log, etag = store.load()
    assert log == Log()
    assert etag is None


def test_a_saved_log_reads_back():
    original = Log(blocks=(block(),), sessions=(session("2026-09-15", "2026-09-01", "A", entry()),))
    store.save(original)
    assert store.load()[0] == original


def test_update_applies_and_persists():
    store.save(Log(blocks=(block(),)))
    store.update(lambda log: log.with_session(session("2026-09-15", "2026-09-01", "A", entry())))
    assert len(store.load()[0].sessions) == 1


def test_a_corrupt_document_raises_rather_than_starting_fresh(monkeypatch, tmp_path):
    """The failure mode this exists to prevent."""
    path = tmp_path / "broken.json"
    path.write_text("{ this is not json", encoding="utf-8")
    monkeypatch.setenv("LOCAL_STATE_PATH", str(path))
    from health import settings as settings_module

    settings_module.settings.cache_clear()

    with pytest.raises(json.JSONDecodeError):
        store.load()


def test_a_missing_local_garmin_session_is_not_a_failure():
    """Unlike the log itself: a first sync (or one older than this feature) just re-logs in."""
    assert store.load_garmin_session() is None


def test_a_saved_local_garmin_session_reads_back():
    store.save_garmin_session('{"di_token": "abc"}')
    assert store.load_garmin_session() == '{"di_token": "abc"}'


def test_a_local_write_is_atomic(monkeypatch, tmp_path):
    """Written via a temp file and renamed, so an interrupted write cannot truncate."""
    path = tmp_path / "log.json"
    monkeypatch.setenv("LOCAL_STATE_PATH", str(path))
    from health import settings as settings_module

    settings_module.settings.cache_clear()

    store.save(Log(blocks=(block(),)))
    assert path.exists()
    assert list(pathlib.Path(tmp_path).glob("*.tmp")) == []


# --- the blob ----------------------------------------------------------------
#
# The Azure path, faked at `BlobClient.from_blob_url`.


class _Stream:
    def __init__(self, body: bytes, etag: str) -> None:
        self._body = body
        self.properties = types.SimpleNamespace(etag=etag)

    def readall(self) -> bytes:
        return self._body


class _FakeBlob:
    """One blob in a fake container: the `BlobClient` calls `store` actually makes."""

    def __init__(self) -> None:
        self.url = ""
        self.credential: object = None
        self.content: bytes | None = None
        self.etag = '"read"'
        # Armed by a test. A list, so a retry's second attempt can succeed.
        self.download_raises: Exception | None = None
        self.upload_raises: list[Exception] = []
        # Called when an upload is refused: the other writer landing its own
        # document, which is what makes the retry read something different.
        self.on_conflict: Callable[[], None] | None = None
        self.uploads: list[dict] = []

    def download_blob(self) -> _Stream:
        if self.download_raises is not None:
            raise self.download_raises
        if self.content is None:
            raise ResourceNotFoundError("no such blob")
        return _Stream(self.content, self.etag)

    def upload_blob(self, body: bytes, **kwargs: object) -> dict[str, str]:
        self.uploads.append({"body": body, **kwargs})
        if self.upload_raises:
            if self.on_conflict is not None:
                self.on_conflict()
            raise self.upload_raises.pop(0)
        self.content = body
        return {"etag": '"written"'}


@pytest.fixture
def blob(monkeypatch):
    """Point the store at a fake container and hand back the one blob in it."""
    monkeypatch.setenv("STATE_CONTAINER_URL", "https://acct.blob.core.windows.net/state/")
    settings_module.settings.cache_clear()
    # A sentinel, so the suite never depends on an Azure login.
    monkeypatch.setattr(store, "credential", lambda: "the-credential")

    fake = _FakeBlob()

    class _Client:
        @staticmethod
        def from_blob_url(url: str, credential: object) -> _FakeBlob:
            fake.url = url
            fake.credential = credential
            return fake

    monkeypatch.setattr(azure.storage.blob, "BlobClient", _Client)
    return fake


def test_the_document_is_named_under_the_container_url(blob):
    """A container URL with a trailing slash would otherwise give `state//gymlog.json`."""
    store.load()
    assert blob.url == "https://acct.blob.core.windows.net/state/gymlog.json"
    assert blob.credential == "the-credential"


def test_a_blob_that_has_never_existed_is_a_first_run(blob):
    """The one tolerated absence: no document yet is not a lost document."""
    log, etag = store.load()
    assert log == Log()
    assert etag is None


def test_an_unreadable_blob_raises_rather_than_reading_as_empty(blob):
    """A read error raises, or the empty log would be saved over the real one."""
    blob.download_raises = HttpResponseError("storage is having a day")
    with pytest.raises(HttpResponseError):
        store.load()


def test_a_read_hands_back_the_etag_to_write_against(blob):
    original = Log(blocks=(block(),))
    blob.content = original.to_json().encode("utf-8")

    log, etag = store.load()
    assert log == original
    assert etag == '"read"'


def test_a_first_write_refuses_to_overwrite(blob):
    """No ETag means "this must be a create", which is what stops two first runs racing."""
    store.save(Log())
    assert blob.uploads[0]["overwrite"] is False
    assert "etag" not in blob.uploads[0]


def test_a_later_write_carries_the_etag_it_read(blob):
    store.save(Log(), etag='"read"')
    upload = blob.uploads[0]
    assert upload["overwrite"] is True
    assert upload["etag"] == '"read"'
    assert upload["match_condition"] is MatchConditions.IfNotModified


@pytest.mark.parametrize(
    ("etag", "error"),
    [
        # Two first runs racing: the create lost.
        (None, ResourceExistsError("already there")),
        # The ordinary case: the document moved between the read and the write.
        ('"read"', ResourceModifiedError("moved")),
    ],
)
def test_a_write_that_lost_its_race_is_a_conflict(blob, etag, error):
    """Both SDK errors mean the same thing here, so both surface as one type."""
    blob.upload_raises = [error]
    with pytest.raises(store.ConflictError):
        store.save(Log(), etag=etag)


def test_update_retries_once_against_the_newer_document(blob):
    """A lost race costs a retry, not a session."""
    blob.content = Log(blocks=(block(),)).to_json().encode("utf-8")
    blob.upload_raises = [ResourceModifiedError("moved")]

    updated = store.update(lambda log: log.with_session(session("2026-09-15", "2026-09-01", "A")))

    assert len(updated.sessions) == 1
    assert len(blob.uploads) == 2
    # The second attempt read again first, so it wrote against the newer ETag
    # rather than re-sending the stale one.
    assert blob.uploads[1]["etag"] == '"read"'


def test_update_gives_up_after_the_second_conflict(blob):
    """Two in a row is not contention any more, and retrying forever would hide it."""
    blob.content = Log(blocks=(block(),)).to_json().encode("utf-8")
    blob.upload_raises = [ResourceModifiedError("moved"), ResourceModifiedError("again")]

    with pytest.raises(store.ConflictError):
        store.update(lambda log: log.with_session(session("2026-09-15", "2026-09-01", "A")))
    assert len(blob.uploads) == 2


def test_the_retry_applies_the_change_to_what_the_other_writer_left(blob):
    """`update` re-runs `change` against the newer log, which is why it must be pure."""
    first = Log(blocks=(block(),))
    blob.content = first.to_json().encode("utf-8")
    blob.upload_raises = [ResourceModifiedError("moved")]
    blob.on_conflict = lambda: setattr(
        blob,
        "content",
        first.with_session(session("2026-09-13", "2026-09-01", "B")).to_json().encode("utf-8"),
    )

    store.update(lambda log: log.with_session(session("2026-09-15", "2026-09-01", "A")))

    written = Log.from_json(blob.uploads[1]["body"].decode("utf-8"))
    assert [s.date for s in written.sessions] == ["2026-09-13", "2026-09-15"]


# --- the Garmin session blob --------------------------------------------------


def test_the_garmin_session_is_named_under_the_container_url(blob):
    store.load_garmin_session()
    assert blob.url == "https://acct.blob.core.windows.net/state/garmin-session.json"


def test_a_garmin_session_blob_that_has_never_existed_is_none(blob):
    assert store.load_garmin_session() is None


def test_a_saved_garmin_session_blob_reads_back(blob):
    store.save_garmin_session('{"di_token": "abc"}')
    assert store.load_garmin_session() == '{"di_token": "abc"}'


# --- the chat blob -------------------------------------------------------------


def test_the_chat_is_named_under_the_container_url(blob):
    store.load_chat()
    assert blob.url == "https://acct.blob.core.windows.net/state/chat.json"


def test_a_chat_blob_that_has_never_existed_is_none(blob):
    assert store.load_chat() is None


def test_a_saved_chat_blob_reads_back(blob):
    store.save_chat('{"messages": []}')
    assert store.load_chat() == '{"messages": []}'


def test_the_chat_is_stored_apart_from_the_log():
    """Conversation must never land in, or clobber, the training document."""
    store.save_chat('{"messages": []}')
    assert not store.local_path().exists()


def test_load_raw_returns_the_blob_exactly_as_stored(blob):
    """The backup copies bytes, not this version's re-serialisation of them."""
    blob.content = b'{"blocks": [], "odd spacing":  1}'
    assert store.load_raw(store.BLOB_NAME) == b'{"blocks": [], "odd spacing":  1}'
    assert blob.url.endswith("/state/gymlog.json")


def test_load_raw_of_a_blob_that_never_existed_is_none(blob):
    assert store.load_raw(store.CHAT_BLOB_NAME) is None


def test_load_raw_does_not_swallow_a_storage_error(blob):
    blob.download_raises = HttpResponseError("storage is having a day")
    with pytest.raises(HttpResponseError):
        store.load_raw(store.BLOB_NAME)


def test_load_raw_reads_the_local_files_without_a_container():
    store.local_path().write_bytes(b"log bytes")
    store.save_chat('{"chat": 1}')
    assert store.load_raw(store.BLOB_NAME) == b"log bytes"
    assert store.load_raw(store.CHAT_BLOB_NAME) == b'{"chat": 1}'
    assert store.load_raw(store.GARMIN_SESSION_BLOB_NAME) is None


# --- the integrity guard --------------------------------------------------------


def _broken() -> Log:
    return Log(
        blocks=(block("2026-09-01"),),
        sessions=(session("2026-09-15", "2026-09-01", "A", entry("Row", "back", (-1, 50.0))),),
    )


def test_a_broken_log_is_refused_and_the_local_file_is_untouched():
    from appkit.integrity import IntegrityError

    store.save(Log(blocks=(block("2026-09-01"),)))
    before = store.local_path().read_bytes()
    with pytest.raises(IntegrityError, match="negative reps"):
        store.save(_broken())
    assert store.local_path().read_bytes() == before


def test_a_broken_log_is_never_sent_to_the_blob(blob):
    from appkit.integrity import IntegrityError

    with pytest.raises(IntegrityError):
        store.save(_broken(), etag='"read"')
    assert blob.uploads == []


def test_a_violation_already_stored_does_not_block_the_next_session():
    """Otherwise one old bad set makes the log read-only, the fix included."""
    store.local_path().write_text(_broken().to_json(), encoding="utf-8")
    store.update(lambda log: log.with_entry("2026-09-18", "2026-09-01", "A", entry("Squat")))
    assert len(store.load()[0].sessions) == 2


def test_a_change_that_adds_a_violation_is_still_refused():
    from appkit.integrity import IntegrityError

    store.local_path().write_text(_broken().to_json(), encoding="utf-8")
    with pytest.raises(IntegrityError, match="2026-09-18"):
        store.update(
            lambda log: log.with_entry(
                "2026-09-18", "2026-09-01", "A", entry("Squat", "legs", (5, -1.0))
            )
        )
