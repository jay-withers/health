"""Persistence: the log is the product, so these are mostly about losing nothing."""

from __future__ import annotations

import io
import json
import pathlib
import types
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

import google.cloud.storage
import pytest
import requests
import urllib3
from google.api_core.exceptions import (
    Forbidden,
    NotFound,
    PreconditionFailed,
    ServiceUnavailable,
)
from google.auth.credentials import AnonymousCredentials

from health import settings as settings_module
from health import store
from health.model import Log

from .factories import block, entry, session


def test_a_missing_file_is_a_first_run_not_a_failure():
    log, generation = store.load()
    assert log == Log()
    assert generation is None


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


# --- the bucket --------------------------------------------------------------
#
# The Cloud Storage path, faked at `google.cloud.storage.Client`. The fake
# enforces generation preconditions itself, as the service does.

BUCKET = "test-log-bucket"


class _FakeBucketStore:
    def __init__(self) -> None:
        self.projects: list[str | None] = []
        self.bucket_name = ""
        self.bucket_exists = True
        self.objects: dict[str, tuple[bytes, int]] = {}
        self.uploads: list[dict] = []
        self.download_raises: Exception | None = None
        self.upload_raises: list[Exception] = []
        # Another writer, landing just before the next upload is judged.
        self.before_upload: list[Callable[[], None]] = []

    def put(self, name: str, content: bytes) -> int:
        generation = self.objects.get(name, (b"", 1000))[1] + 1
        self.objects[name] = (content, generation)
        return generation

    def content(self, name: str = "gymlog.json") -> bytes:
        return self.objects[name][0]


class _FakeBlob:
    def __init__(self, store_: _FakeBucketStore, name: str) -> None:
        self._store = store_
        self.name = name
        self.generation: int | None = None

    def download_as_bytes(self) -> bytes:
        if self._store.download_raises is not None:
            raise self._store.download_raises
        if not self._store.bucket_exists or self.name not in self._store.objects:
            raise NotFound("not there")
        content, self.generation = self._store.objects[self.name]
        return content

    def upload_from_string(
        self, data: bytes | str, content_type: str, if_generation_match: int | None = None
    ) -> None:
        body = data.encode("utf-8") if isinstance(data, str) else data
        self._store.uploads.append({"name": self.name, "match": if_generation_match})
        if self._store.before_upload:
            self._store.before_upload.pop(0)()
        if self._store.upload_raises:
            raise self._store.upload_raises.pop(0)
        if not self._store.bucket_exists:
            raise NotFound("no such bucket")
        current = self._store.objects.get(self.name, (b"", 0))[1]
        if if_generation_match is not None and if_generation_match != current:
            raise PreconditionFailed("the generation moved")
        self.generation = self._store.put(self.name, body)


@pytest.fixture
def bucket(monkeypatch):
    """Point the store at a fake bucket and hand it back."""
    monkeypatch.setenv("STATE_BUCKET", BUCKET)
    monkeypatch.setenv("GCP_PROJECT", "test-project")
    settings_module.settings.cache_clear()
    fake = _FakeBucketStore()

    class _Client:
        def __init__(self, project: str | None = None) -> None:
            fake.projects.append(project)

        def bucket(self, name: str) -> object:
            fake.bucket_name = name
            return types.SimpleNamespace(blob=lambda blob_name: _FakeBlob(fake, blob_name))

        def list_blobs(self, name: str, prefix: str, max_results: int) -> list[str]:
            if not fake.bucket_exists:
                raise NotFound("no such bucket")
            return [n for n in fake.objects if n.startswith(prefix)][:max_results]

    monkeypatch.setattr(google.cloud.storage, "Client", _Client)
    return fake


def _stored(log: Log) -> bytes:
    return log.to_json().encode("utf-8")


def _one(day: str, name: str = "A") -> Log:
    return Log(blocks=(block(),)).with_session(session(day, "2026-09-01", name))


def test_the_log_is_gymlog_json_in_the_state_bucket(bucket):
    store.save(Log())
    assert bucket.bucket_name == BUCKET
    assert list(bucket.objects) == ["gymlog.json"]
    assert bucket.projects == ["test-project"]


def test_a_log_that_has_never_existed_is_a_first_run(bucket):
    log, generation = store.load()
    assert log == Log()
    assert generation is None


def test_a_missing_bucket_raises_rather_than_reading_as_empty(bucket):
    """A mistyped bucket must not look like a first run."""
    bucket.bucket_exists = False
    with pytest.raises(NotFound):
        store.load()
    with pytest.raises(NotFound):
        store.load_raw(store.BLOB_NAME)


@pytest.mark.parametrize("error", [ServiceUnavailable("down"), Forbidden("no access")])
def test_an_unreadable_log_raises_rather_than_reading_as_empty(bucket, error):
    bucket.download_raises = error
    with pytest.raises(type(error)):
        store.load()
    with pytest.raises(type(error)):
        store.load_raw(store.BLOB_NAME)


def test_a_read_hands_back_the_generation_to_write_against(bucket):
    original = Log(blocks=(block(),))
    generation = bucket.put("gymlog.json", _stored(original))
    assert store.load() == (original, generation)


def test_a_first_write_only_creates(bucket):
    store.save(Log())
    assert bucket.uploads == [{"name": "gymlog.json", "match": 0}]


def test_a_first_write_never_replaces_an_existing_log(bucket):
    existing = _stored(_one("2026-09-13"))
    bucket.put("gymlog.json", existing)
    with pytest.raises(store.ConflictError):
        store.save(Log())
    assert bucket.content() == existing


def test_a_later_write_matches_the_generation_it_read(bucket):
    generation = bucket.put("gymlog.json", _stored(Log()))
    written = store.save(_one("2026-09-15"), generation)
    assert bucket.uploads[0]["match"] == generation
    assert written == bucket.objects["gymlog.json"][1]


def test_a_write_against_a_stale_generation_is_a_conflict_and_changes_nothing(bucket):
    stale = bucket.put("gymlog.json", _stored(Log()))
    newer = _stored(_one("2026-09-13"))
    bucket.put("gymlog.json", newer)
    with pytest.raises(store.ConflictError):
        store.save(Log(), stale)
    assert bucket.content() == newer


@pytest.mark.parametrize("error", [ServiceUnavailable("down"), Forbidden("no access")])
def test_a_failed_write_raises(bucket, error):
    bucket.upload_raises = [error]
    with pytest.raises(type(error)):
        store.save(Log())


def test_update_retries_once_and_keeps_what_the_other_writer_left(bucket):
    bucket.put("gymlog.json", _stored(Log(blocks=(block(),))))
    bucket.before_upload = [lambda: bucket.put("gymlog.json", _stored(_one("2026-09-13", "B")))]

    store.update(lambda log: log.with_session(session("2026-09-15", "2026-09-01", "A")))

    written = Log.from_json(bucket.content().decode("utf-8"))
    assert [s.date for s in written.sessions] == ["2026-09-13", "2026-09-15"]
    assert len(bucket.uploads) == 2


def test_update_gives_up_after_the_second_conflict(bucket):
    bucket.put("gymlog.json", _stored(Log(blocks=(block(),))))
    bucket.upload_raises = [PreconditionFailed("moved"), PreconditionFailed("again")]
    with pytest.raises(store.ConflictError):
        store.update(lambda log: log.with_session(session("2026-09-15", "2026-09-01", "A")))
    assert len(bucket.uploads) == 2


def test_the_side_documents_are_named_beside_the_log(bucket):
    store.save_garmin_session('{"di_token": "abc"}')
    store.save_chat('{"messages": []}')
    assert sorted(bucket.objects) == ["chat.json", "garmin-session.json"]
    assert store.load_garmin_session() == '{"di_token": "abc"}'
    assert store.load_chat() == '{"messages": []}'


def test_a_side_document_that_has_never_existed_is_none(bucket):
    assert store.load_garmin_session() is None
    assert store.load_chat() is None


def test_a_saved_side_document_is_overwritten(bucket):
    store.save_chat('{"messages": [1]}')
    store.save_chat('{"messages": [2]}')
    assert store.load_chat() == '{"messages": [2]}'


def test_a_failed_side_write_raises(bucket):
    bucket.upload_raises = [Forbidden("no access")]
    with pytest.raises(Forbidden):
        store.save_chat("{}")


def test_the_chat_is_stored_apart_from_the_log():
    """Conversation must never land in, or clobber, the training document."""
    store.save_chat('{"messages": []}')
    assert not store.local_path().exists()


def test_load_raw_returns_the_object_exactly_as_stored(bucket):
    """The backup copies bytes, not this version's re-serialisation of them."""
    bucket.put("gymlog.json", b'{"blocks": [], "odd spacing":  1}\n')
    assert store.load_raw(store.BLOB_NAME) == b'{"blocks": [], "odd spacing":  1}\n'


def test_load_raw_of_an_object_that_never_existed_is_none(bucket):
    assert store.load_raw(store.CHAT_BLOB_NAME) is None


def test_load_raw_reads_the_local_files_without_a_bucket():
    store.local_path().write_bytes(b"log bytes")
    store.save_chat('{"chat": 1}')
    assert store.load_raw(store.BLOB_NAME) == b"log bytes"
    assert store.load_raw(store.CHAT_BLOB_NAME) == b'{"chat": 1}'
    assert store.load_raw(store.GARMIN_SESSION_BLOB_NAME) is None


@pytest.mark.parametrize("marker", ["K_SERVICE", "CLOUD_RUN_JOB"])
def test_on_cloud_run_no_bucket_is_an_error_not_a_local_file(monkeypatch, marker):
    """A file there goes with the instance, and an empty one reads as a first run."""
    monkeypatch.setenv(marker, "health")
    for operation in (
        store.load,
        lambda: store.save(Log()),
        lambda: store.load_raw(store.BLOB_NAME),
        lambda: store.save_chat("{}"),
    ):
        with pytest.raises(RuntimeError, match="STATE_BUCKET"):
            operation()
    assert not store.local_path().exists()


# --- the real client library -------------------------------------------------
#
# The conflict check rests on the library reporting the generation it downloaded
# and sending it back, which the fake above takes on trust.


class _Session(requests.Session):
    """The HTTP the library sends, answered with no network."""

    is_mtls = False

    def __init__(self, upload_status: int = 200) -> None:
        super().__init__()
        self.sent: list[tuple[str, str]] = []
        self.upload_status = upload_status

    def request(self, method: str, url: str, *args: object, **kwargs: object) -> requests.Response:  # type: ignore[override]
        self.sent.append((method, url))
        response = requests.Response()
        response.request = requests.Request(method, url).prepare()
        if method == "GET":
            body = Log(blocks=(block(),)).to_json().encode("utf-8")
            response.status_code = 200
            response.headers["X-Goog-Generation"] = "1234"
        else:
            body = b'{"generation": "1235"}'
            response.status_code = self.upload_status
            response.headers["Content-Type"] = "application/json"
        response.headers["Content-Length"] = str(len(body))
        response.raw = urllib3.HTTPResponse(body=io.BytesIO(body), preload_content=False)
        return response


def _real_client(monkeypatch, session: _Session) -> None:
    client = google.cloud.storage.Client(
        project="test-project", credentials=AnonymousCredentials(), _http=session
    )
    monkeypatch.setenv("STATE_BUCKET", BUCKET)
    settings_module.settings.cache_clear()
    monkeypatch.setattr(store, "storage_client", lambda: client)


def _preconditions(session: _Session) -> list[list[str]]:
    return [
        parse_qs(urlsplit(url).query)["ifGenerationMatch"]
        for method, url in session.sent
        if method != "GET"
    ]


def test_the_library_writes_back_the_generation_it_read(monkeypatch):
    session = _Session()
    _real_client(monkeypatch, session)

    log, generation = store.load()
    assert generation == 1234
    assert store.save(log, generation) == 1235
    store.save(log)
    assert _preconditions(session) == [["1234"], ["0"]]


def test_the_librarys_precondition_failure_is_a_conflict(monkeypatch):
    _real_client(monkeypatch, _Session(upload_status=412))
    with pytest.raises(store.ConflictError):
        store.save(Log(), 1234)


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


def test_a_broken_log_is_never_sent_to_the_bucket(bucket):
    from appkit.integrity import IntegrityError

    with pytest.raises(IntegrityError):
        store.save(_broken(), 1001)
    assert bucket.uploads == []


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
