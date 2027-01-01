"""The Azure standby. One rule: a save reported as successful is never silently lost."""

from __future__ import annotations

import json
import logging
import pathlib
import re
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
import requests
from appkit import selfcheck as kit
from azure.core.exceptions import AzureError
from fastapi.testclient import TestClient
from google.api_core.exceptions import PreconditionFailed, ServiceUnavailable

from health import azure_blobs, chat, failback, selfcheck, store
from health import settings as settings_module
from health.api.main import app
from health.cli import main
from health.failover import NotWriterError
from health.model import Log

from . import fake_azure, fake_bucket
from .factories import block, session

LOG, CHAT = store.BLOB_NAME, store.CHAT_BLOB_NAME

GOOGLE = {
    "STATE_BUCKET": "test-log-bucket",
    "GCP_PROJECT": "test-project",
    "REPLICA_CONTAINER_URL": fake_azure.CONTAINER_URL,
    "REPLICA_TENANT_ID": "11111111-1111-1111-1111-111111111111",
    "REPLICA_CLIENT_ID": "22222222-2222-2222-2222-222222222222",
    "FAILOVER_URL": fake_azure.WORKER_URL,
    "FAILOVER_ADMIN_TOKEN": fake_azure.ADMIN_TOKEN,
}
STANDBY = {
    "CONTAINER_APP_NAME": "ca-health-dev",
    "LOG_CONTAINER_URL": fake_azure.CONTAINER_URL,
    "AZURE_CLIENT_ID": "33333333-3333-3333-3333-333333333333",
    "FAILOVER_URL": fake_azure.WORKER_URL,
    "IDENTITY_ENDPOINT": fake_azure.IDENTITY_URL,
    "IDENTITY_HEADER": "identity-header",
}


class Estate:
    """Both clouds and the Worker. Each `with` runs its body as that side's process."""

    def __init__(self, bucket: fake_bucket.FakeBucket, network: fake_azure.Network) -> None:
        self.bucket = bucket
        self.network = network
        self.azure = network.container
        self.worker = network.worker

    @contextmanager
    def on(self, side: dict[str, str]) -> Iterator[None]:
        with pytest.MonkeyPatch.context() as patch:
            for name in {*GOOGLE, *STANDBY}:
                patch.delenv(name, raising=False)
            for name, value in side.items():
                patch.setenv(name, value)
            _forget()
            yield
        _forget()

    def google(self):
        return self.on(GOOGLE)

    def standby(self):
        return self.on(STANDBY)

    def fail_over(self) -> None:
        self.worker.active = "azure"

    def writer(self) -> str | None:
        held = self.azure.blobs.get("writer.json")
        return json.loads(held.data)["writer"] if held else None

    def set_writer(self, writer: str) -> None:
        self.azure.put("writer.json", json.dumps({"writer": writer}).encode())

    def on_google(self, name: str = LOG) -> bytes | None:
        return self.bucket.objects[name][0] if name in self.bucket.objects else None

    def on_azure(self, name: str = LOG) -> bytes | None:
        return self.azure.blobs[name].data if name in self.azure.blobs else None


def _forget() -> None:
    settings_module.settings.cache_clear()
    settings_module.secret.cache_clear()
    settings_module.storage_client.cache_clear()
    azure_blobs._container.cache_clear()


@pytest.fixture
def estate(monkeypatch) -> Estate:
    return Estate(fake_bucket.install(monkeypatch), fake_azure.install(monkeypatch))


def _train(day: str) -> None:
    store.update(lambda log: log.with_session(session(day, "2026-09-01", "A")))


def _crash() -> None:
    raise KeyboardInterrupt


def _save(name: str, day: str) -> None:
    """A save of either document that mentions `day`."""
    if name == LOG:
        _train(day)
    else:
        store.save_chat(json.dumps({"messages": [day]}))


def _days(raw: bytes | None) -> list[str]:
    assert raw is not None
    return [s.date for s in Log.from_json(raw.decode()).sessions]


@pytest.fixture
def running(estate) -> Estate:
    """Google active, with a log and a chat already on both clouds."""
    with estate.google():
        store.save(Log(blocks=(block(),)))
        store.save_chat('{"messages": []}')
    return estate


# --- Google: copying each save -------------------------------------------------


def test_a_save_on_google_is_copied_with_its_generation(estate):
    with estate.google():
        generation = store.save(Log(blocks=(block(),)))
        store.save_chat('{"messages": []}')
    assert estate.on_azure() == estate.on_google()
    assert estate.on_azure(CHAT) == estate.on_google(CHAT)
    assert estate.azure.blobs[LOG].metadata == {"gcs_generation": str(generation)}
    assert estate.azure.blobs[CHAT].metadata == {
        "gcs_generation": str(estate.bucket.objects[CHAT][1])
    }


def test_google_signs_in_to_azure_with_its_own_identity_and_no_stored_key(running):
    assert set(running.network.assertions) == {fake_azure.GOOGLE_TOKEN}


DOWN = [requests.ConnectTimeout("no route"), requests.ReadTimeout("no answer")]


@pytest.mark.parametrize("error", DOWN)
def test_a_failed_copy_never_fails_the_save_and_says_only_what_is_behind(running, caplog, error):
    running.azure.fail("PUT", LOG, error)
    with running.google(), caplog.at_level(logging.WARNING, logger="health"):
        _train("2026-09-15")
    assert _days(running.on_google()) == ["2026-09-15"]
    assert _days(running.on_azure()) == []
    [line] = [r.getMessage() for r in caplog.records if "replica" in r.getMessage()]
    assert line.startswith("replica: behind gymlog.json (")
    assert "2026" not in line


def test_azure_down_costs_a_save_no_retries_and_seconds_not_minutes(running):
    running.network.azure_down = requests.ConnectTimeout("down")
    with running.google():
        running.network.hosts.clear()
        running.network.timeouts.clear()
        store.save_chat('{"messages": [1]}')
    assert running.on_google(CHAT) == b'{"messages": [1]}'
    assert running.network.timeouts == {(3, 3)}
    # One try at the sign-in, then the Worker. No copy, as Azure just failed.
    assert running.network.hosts == ["login.microsoftonline.com", "failover.test"]


def test_a_save_that_conflicts_on_google_is_not_copied(running):
    before = running.on_azure()
    running.bucket.upload_raises = [PreconditionFailed("moved")]
    with running.google(), pytest.raises(store.ConflictError):
        store.save(Log(), 1001)
    assert running.on_azure() == before


def test_an_older_copy_landing_late_never_replaces_a_newer_one(running):
    def newer() -> None:
        with running.google():
            _train("2026-09-18")

    with running.google():
        # The newer save runs between this one reading the copy's ETag and writing to it.
        running.azure.once_before("PUT", LOG, newer)
        _train("2026-09-15")
    assert _days(running.on_google()) == ["2026-09-15", "2026-09-18"]
    assert running.on_azure() == running.on_google()


def test_a_copy_already_newer_is_left_alone(running):
    running.azure.put(LOG, b"newer", gcs_generation="999999")
    with running.google():
        _train("2026-09-15")
    assert running.on_azure() == b"newer"


def test_loading_on_google_never_touches_azure(running):
    running.network.hosts.clear()
    with running.google():
        store.load()
        store.load_chat()
        store.load_raw(LOG)
    assert running.network.hosts == []


def test_the_garmin_session_is_never_copied(running):
    with running.google():
        store.save_garmin_session("{}")
    assert sorted(running.azure.blobs) == [CHAT, LOG]


# --- Google: who may write -----------------------------------------------------


def _refused_on_google(estate: Estate) -> None:
    before = dict(estate.bucket.objects), dict(estate.azure.blobs)
    with estate.google():
        for save in (lambda: _train("2026-10-05"), lambda: store.save_chat('{"messages": [1]}')):
            with pytest.raises(NotWriterError):
                save()
    assert (estate.bucket.objects, estate.azure.blobs) == before


@pytest.mark.parametrize("writer", ["azure", "failback", "someone", ""])
def test_google_refuses_saves_unless_it_is_the_writer(running, writer):
    running.set_writer(writer)
    _refused_on_google(running)


def test_google_refuses_saves_when_the_writer_makes_no_sense(running):
    running.azure.put("writer.json", b"[")
    _refused_on_google(running)


def test_google_saves_when_named_the_writer(running):
    running.set_writer("gcp")
    with running.google():
        _train("2026-09-15")
    assert running.on_azure() == running.on_google()


def _no_container(estate: Estate) -> None:
    estate.azure.exists = False


def _azure_down(estate: Estate) -> None:
    estate.network.azure_down = requests.ReadTimeout("down")


UNREADABLE = pytest.mark.parametrize("breaks", [_no_container, _azure_down])


@UNREADABLE
def test_with_the_writer_unreadable_google_saves_if_the_worker_says_google(running, caplog, breaks):
    breaks(running)
    with running.google(), caplog.at_level(logging.WARNING, logger="health"):
        _train("2026-09-15")
    assert _days(running.on_google()) == ["2026-09-15"]
    assert "replica: behind gymlog.json (" in caplog.text


@UNREADABLE
@pytest.mark.parametrize(
    "answer",
    [{"active": "azure"}, {"frozen": True}, {"silent": True}, {"active": "both"}],
)
def test_with_the_writer_unreadable_google_refuses_on_any_other_answer(running, breaks, answer):
    breaks(running)
    for name, value in answer.items():
        setattr(running.worker, name, value)
    _refused_on_google(running)


# --- settings ------------------------------------------------------------------

REPLICA = ("REPLICA_CONTAINER_URL", "REPLICA_TENANT_ID", "REPLICA_CLIENT_ID", "FAILOVER_URL")


@pytest.mark.parametrize("missing", REPLICA)
def test_a_half_set_up_copy_refuses_every_save_and_names_what_is_missing(estate, missing):
    with estate.on({**GOOGLE, missing: ""}):
        for save in (lambda: store.save(Log()), lambda: store.save_chat("{}")):
            with pytest.raises(RuntimeError, match=missing):
                save()
    assert estate.bucket.objects == {}


def test_a_process_cant_be_both_google_and_the_standby(estate):
    with estate.on({**STANDBY, "STATE_BUCKET": "test-log-bucket"}):
        for use in (store.load, lambda: store.save(Log())):
            with pytest.raises(RuntimeError, match="LOG_CONTAINER_URL and STATE_BUCKET"):
                use()


@pytest.mark.parametrize("bucket", ["", "test-log-bucket"])
def test_in_a_container_app_no_container_is_an_error_not_a_local_file(estate, bucket):
    with estate.on({**STANDBY, "LOG_CONTAINER_URL": "", "STATE_BUCKET": bucket}):
        for use in (store.load, lambda: store.save(Log()), lambda: store.save_chat("{}")):
            with pytest.raises(RuntimeError, match="LOG_CONTAINER_URL is not set"):
                use()
    assert not store.local_path().exists()


def test_with_no_failover_settings_nothing_of_azure_is_imported():
    script = (
        "import sys; from health import store; from health.model import Log;"
        "import health.api.main;"
        "store.save(Log()); store.save_chat('{}'); store.load();"
        "sys.exit(any(m == 'azure' or m.startswith('azure.') for m in sys.modules))"
    )
    assert subprocess.run([sys.executable, "-c", script]).returncode == 0
    assert store.local_path().exists()


# --- the standby ---------------------------------------------------------------


def test_the_standby_reads_what_google_saved(running):
    with running.standby():
        log, etag = store.load()
        assert log == Log(blocks=(block(),))
        assert etag == running.azure.blobs[LOG].etag
        assert store.load_chat() == '{"messages": []}'
        assert store.load_raw(LOG) == running.on_google()


def test_a_document_never_copied_reads_as_never_written(estate):
    with estate.standby():
        assert store.load() == (Log(), None)
        assert store.load_chat() is None


def test_a_missing_container_raises_rather_than_reading_as_empty(estate):
    estate.azure.exists = False
    with estate.standby():
        for read in (store.load, store.load_chat):
            with pytest.raises(Exception, match="ContainerNotFound"):
                read()


@pytest.mark.parametrize("writer", [None, "gcp"])
def test_the_standbys_first_save_takes_over_writing(running, writer):
    """`gcp` is what an earlier failback leaves."""
    if writer:
        running.set_writer(writer)
    copied = running.azure.blobs[LOG].metadata["gcs_generation"]
    running.fail_over()
    with running.standby():
        _train("2026-09-15")
        _train("2026-09-18")
    assert running.writer() == "azure"
    assert _days(running.on_azure()) == ["2026-09-15", "2026-09-18"]
    assert running.azure.blobs[LOG].metadata == {
        "gcs_generation": copied,
        "changed_on_azure": "1",
    }


def test_the_standby_creates_a_document_that_was_never_copied(estate):
    estate.fail_over()
    with estate.standby():
        store.save_chat('{"messages": [1]}')
        store.save(Log())
    assert estate.on_azure(CHAT) == b'{"messages": [1]}'
    assert estate.azure.blobs[LOG].metadata == {"changed_on_azure": "1"}


def test_a_first_save_on_the_standby_never_replaces_an_existing_log(running):
    running.fail_over()
    before = running.on_azure()
    with running.standby(), pytest.raises(store.ConflictError):
        store.save(Log())
    assert running.on_azure() == before


def _refused_on_standby(estate: Estate, side: dict[str, str] = STANDBY) -> None:
    before = dict(estate.azure.blobs)
    with estate.on(side):
        for save in (lambda: _train("2026-10-05"), lambda: store.save_chat('{"messages": [1]}')):
            with pytest.raises(NotWriterError):
                save()
    assert estate.azure.blobs == before


@pytest.mark.parametrize("answer", [{}, {"frozen": True}, {"silent": True}])
@pytest.mark.parametrize("writer", [None, "gcp"])
def test_the_standby_only_takes_over_when_the_worker_says_so(running, writer, answer):
    if writer:
        running.set_writer(writer)
    if answer:
        running.fail_over()
    for name, value in answer.items():
        setattr(running.worker, name, value)
    _refused_on_standby(running)


def test_the_standby_without_a_worker_is_read_only(running):
    running.fail_over()
    _refused_on_standby(running, {**STANDBY, "FAILOVER_URL": ""})


def test_the_standby_refuses_saves_during_a_failback(running):
    running.fail_over()
    running.set_writer("failback")
    _refused_on_standby(running)


def test_two_first_saves_on_the_standby_both_land(running):
    """Both try to take over, and only one of them can."""
    running.fail_over()
    with running.standby():
        running.azure.once_before("PUT", "writer.json", lambda: _train("2026-09-15"))
        store.save_chat('{"messages": [1]}')
    assert _days(running.on_azure()) == ["2026-09-15"]
    assert running.on_azure(CHAT) == b'{"messages": [1]}'


def test_a_racing_save_on_the_standby_is_retried_on_the_newer_log(running):
    running.fail_over()
    with running.standby():
        running.azure.once_before("PUT", LOG, lambda: _train("2026-09-15"))
        _train("2026-09-18")
    assert _days(running.on_azure()) == ["2026-09-15", "2026-09-18"]


@pytest.mark.parametrize("name", [LOG, CHAT])
def test_a_late_copy_from_google_never_replaces_what_the_standby_saved(running, caplog, name):
    """Google checked the writer, then lost touch while the standby took over."""
    running.fail_over()

    def on_the_standby() -> None:
        with running.standby():
            _save(name, "2026-09-18")

    with running.google():
        running.azure.once_before("PUT", name, on_the_standby)
        _save(name, "2026-09-15")
    assert b"2026-09-18" in (running.on_azure(name) or b"")
    assert b"2026-09-15" in (running.on_google(name) or b"")
    assert f"replica: behind {name} (ChangedOnAzureError)" in caplog.text


def test_a_standby_save_never_replaces_a_copy_it_hasnt_read(running):
    """Google's last save is copied between the standby's writer check and its write."""
    running.set_writer("azure")
    newer = Log(blocks=(block(),)).with_session(session("2026-09-15", "2026-09-01", "A"))

    def late_copy() -> None:
        running.azure.put(LOG, newer.to_json().encode(), gcs_generation="1002")

    with running.standby():
        running.azure.after.append(("GET", "writer.json", late_copy))
        _train("2026-09-18")
    assert _days(running.on_azure()) == ["2026-09-15", "2026-09-18"]
    assert running.azure.blobs[LOG].metadata["gcs_generation"] == "1002"


def test_the_standby_keeps_no_garmin_session(running):
    running.set_writer("azure")
    with running.standby():
        for use in (store.load_garmin_session, lambda: store.save_garmin_session("{}")):
            with pytest.raises(RuntimeError, match="Garmin"):
                use()
    assert store.GARMIN_SESSION_BLOB_NAME not in running.azure.blobs


@pytest.mark.parametrize("command", [["seed", "--force"], ["restore", "gymlog.json.age"]])
def test_local_only_commands_refuse_to_run_on_the_standbys_container(running, command, caplog):
    before = dict(running.azure.blobs)
    with running.standby():
        assert main(command) == 1
    assert "LOG_CONTAINER_URL is set" in caplog.text
    assert running.azure.blobs == before


# --- Google comes back after Azure took over -----------------------------------


@pytest.mark.parametrize("first", [LOG, CHAT])
@pytest.mark.parametrize("azure_reachable", [True, False])
def test_google_returning_after_the_standby_saved_refuses_the_log_and_the_chat(
    running, first, azure_reachable
):
    """Whichever document the standby saved first, it blocks both."""
    running.fail_over()
    with running.standby():
        _save(first, "2026-09-18")
    if not azure_reachable:
        _azure_down(running)
    _refused_on_google(running)


# --- replicate -----------------------------------------------------------------

CURRENT = "replica: all documents current"


def _run(estate: Estate, caplog, *command: str) -> tuple[int, str]:
    caplog.clear()
    with estate.google(), caplog.at_level(logging.INFO, logger="health"):
        code = main(list(command))
    return code, caplog.text


def _messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records]


def test_replicate_copies_a_save_whose_copy_never_happened(running, caplog):
    """A crash between the save and the copy."""
    running.azure.once_before("PUT", LOG, _crash)
    with running.google(), pytest.raises(KeyboardInterrupt):
        _train("2026-09-15")
    assert _days(running.on_google()) == ["2026-09-15"]
    assert _days(running.on_azure()) == []

    code, _text = _run(running, caplog, "replicate")
    assert code == 0
    assert running.on_azure() == running.on_google()
    assert CURRENT in _messages(caplog)


def test_replicate_with_nothing_written_yet_is_current(estate, caplog):
    code, _text = _run(estate, caplog, "replicate")
    assert code == 0
    assert CURRENT in _messages(caplog)


def test_replicate_leaves_current_copies_alone(running, caplog):
    before = dict(running.azure.blobs)
    assert _run(running, caplog, "replicate")[0] == 0
    assert running.azure.blobs == before


@pytest.mark.parametrize("writer, exits", [("azure", 0), ("failback", 1)])
def test_replicate_copies_nothing_while_google_isnt_the_writer(running, caplog, writer, exits):
    running.set_writer(writer)
    running.bucket.put(LOG, b"newer")
    before = dict(running.azure.blobs)
    code, text = _run(running, caplog, "replicate")
    assert code == exits
    assert CURRENT not in text
    assert running.azure.blobs == before


@pytest.mark.parametrize("writer", ["gcp", "azure"])
def test_the_alert_counts_a_run_with_nothing_left_to_copy(running, caplog, writer):
    """Reworded, the line would no longer hold off the alert."""
    terraform = (pathlib.Path(__file__).parents[1] / "terraform/main.monitoring.tf").read_text()
    exact = re.search(r'message="(replica: [^"]+)"', terraform)
    prefix = re.search(r'message=~"\^(replica: [^"]+)"', terraform)
    assert exact and prefix
    running.set_writer(writer)
    assert _run(running, caplog, "replicate")[0] == 0
    said = _messages(caplog)
    if writer == "gcp":
        assert exact[1] in said
    else:
        assert any(line.startswith(prefix[1]) for line in said)


@pytest.mark.parametrize("writer", ["failback", "nonsense"])
def test_the_alert_hears_about_a_writer_that_lets_neither_side_save(running, caplog, writer):
    """A failback that stopped, or a corrupt writer: every save is being refused."""
    running.set_writer(writer)
    code, text = _run(running, caplog, "replicate")
    assert code == 1
    assert "the standby is the writer" not in text and CURRENT not in text


def test_replicate_fails_when_one_document_cant_be_copied_but_still_copies_the_other(
    running, caplog
):
    running.bucket.put(LOG, b"newer log")
    running.bucket.put(CHAT, b"newer chat")
    running.azure.fail("PUT", LOG, requests.ReadTimeout("down"))
    code, text = _run(running, caplog, "replicate")
    assert code == 1
    assert "replica: behind gymlog.json" in text
    assert CURRENT not in text
    assert running.on_azure(CHAT) == b"newer chat"


def test_replicate_says_as_an_error_that_a_copy_failed_and_why(running, caplog):
    """Only errors reach Sentry, and each document's own line is a warning."""
    running.bucket.put(LOG, b"newer log")
    running.azure.fail("PUT", LOG, requests.ReadTimeout("down"))
    _run(running, caplog, "replicate")
    (line,) = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert line.getMessage() == "replica: 1 document(s) not copied"
    assert line.exc_info and isinstance(line.exc_info[1], AzureError)


@pytest.mark.parametrize("breaks", ["the writer", "a copy"])
@pytest.mark.parametrize(("attempt", "level"), [("0", "WARNING"), ("1", "ERROR")])
def test_replicate_only_calls_a_failure_an_error_once_its_retry_fails_too(
    running, caplog, monkeypatch, attempt, level, breaks
):
    """Sentry hears only of errors, and a short Azure outage is over by the retry."""
    monkeypatch.setenv("CLOUD_RUN_TASK_ATTEMPT", attempt)
    if breaks == "the writer":
        _azure_down(running)
    else:
        running.bucket.put(LOG, b"newer log")
        running.azure.fail("PUT", LOG, requests.ReadTimeout("down"))
    code, _text = _run(running, caplog, "replicate")
    assert code == 1
    assert [r.levelname for r in caplog.records if r.name == "health.failback"] == [level]


def test_replicate_knows_how_often_terraform_retries_it():
    terraform = pathlib.Path(__file__).parents[1] / "terraform/main.cloud-run-job.failover.tf"
    job = terraform.read_text().split('resource "google_cloud_run_v2_job" "replicate"')[1]
    retries = re.search(r"max_retries\s*=\s*(\d+)", job)
    assert retries and int(retries[1]) == failback.REPLICATE_RETRIES


def test_replicate_fails_when_the_writer_cant_be_read(running, caplog):
    _azure_down(running)
    code, text = _run(running, caplog, "replicate")
    assert code == 1
    assert CURRENT not in text


def test_replicate_fails_when_google_cant_be_read(running, caplog):
    running.bucket.download_raises = ServiceUnavailable("down")
    code, text = _run(running, caplog, "replicate")
    assert code == 1
    assert CURRENT not in text


def test_replicate_fails_on_a_document_only_azure_has(running, caplog):
    """It isn't one that was never written, so it can't be called current."""
    del running.bucket.objects[CHAT]
    code, text = _run(running, caplog, "replicate")
    assert code == 1
    assert "replica: behind chat.json" in text


@pytest.mark.parametrize("command", ["replicate", "failback"])
@pytest.mark.parametrize("side", [{}, {"STATE_BUCKET": "test-log-bucket"}, STANDBY])
def test_the_failover_commands_need_google_with_copying_on(estate, caplog, command, side):
    with estate.on(side):
        assert main([command]) == 1
    assert "copying to the standby is off" in caplog.text
    assert estate.worker.posts == []


def test_the_failover_commands_fail_on_half_the_settings(estate, caplog):
    with estate.on({**GOOGLE, "REPLICA_CLIENT_ID": ""}):
        assert main(["replicate"]) == 1
    assert "REPLICA_CLIENT_ID not set" in caplog.text
    assert [r.msg for r in caplog.records] == ["can't copy to the standby: %s"]


# --- failback ------------------------------------------------------------------


@pytest.fixture
def failed_over(running) -> Estate:
    """The standby has saved both documents since Google went down."""
    running.fail_over()
    with running.standby():
        _train("2026-09-15")
        store.save_chat('{"messages": ["on azure"]}')
    return running


def _home_again(estate: Estate) -> None:
    """Google is active with everything, both copies agree, and only Google may save."""
    assert estate.writer() in (None, "gcp")
    assert (estate.worker.active, estate.worker.frozen) == ("google", False)
    for name in (LOG, CHAT):
        assert estate.on_azure(name) == estate.on_google(name)
        if name in estate.bucket.objects:
            assert estate.azure.blobs[name].metadata == {
                "gcs_generation": str(estate.bucket.objects[name][1])
            }
    _refused_on_standby(estate)
    with estate.google():
        _train("2026-10-01")
    assert _days(estate.on_azure())[-1] == "2026-10-01"


def test_failback_brings_the_standbys_saves_to_google(failed_over, caplog):
    log, chat = failed_over.on_azure(LOG), failed_over.on_azure(CHAT)
    assert _run(failed_over, caplog, "failback")[0] == 0
    assert (failed_over.on_google(LOG), failed_over.on_google(CHAT)) == (log, chat)
    assert failed_over.worker.posts == ["freeze", "activate"]
    _home_again(failed_over)


def test_failback_that_cant_freeze_saves_changes_nothing(failed_over, caplog):
    failed_over.worker.refuse = {"freeze"}
    before = dict(failed_over.bucket.objects), dict(failed_over.azure.blobs)
    assert _run(failed_over, caplog, "failback")[0] == 1
    assert (failed_over.bucket.objects, failed_over.azure.blobs) == before
    assert failed_over.worker.active == "azure"


@pytest.mark.parametrize("writer", [None, "gcp"])
def test_failback_with_nothing_saved_on_the_standby_only_switches_back(running, caplog, writer):
    if writer:
        running.set_writer(writer)
    running.fail_over()
    before = dict(running.bucket.objects), running.azure.blobs[LOG], running.azure.blobs[CHAT]
    assert _run(running, caplog, "failback")[0] == 0
    assert (
        running.bucket.objects,
        running.azure.blobs[LOG],
        running.azure.blobs[CHAT],
    ) == before
    _home_again(running)


def test_failback_keeps_a_google_save_that_was_never_copied(running, caplog):
    """The standby only saved the chat, so Google's newer log is the one to keep."""
    running.azure.fail("PUT", LOG, requests.ReadTimeout("down"))
    with running.google():
        _train("2026-09-15")
    running.fail_over()
    with running.standby():
        store.save_chat('{"messages": ["on azure"]}')
    assert _run(running, caplog, "failback")[0] == 0
    assert _days(running.on_google()) == ["2026-09-15"]
    assert running.on_google(CHAT) == b'{"messages": ["on azure"]}'
    _home_again(running)


def test_failback_brings_back_a_document_google_never_had(estate, caplog):
    with estate.google():
        store.save(Log(blocks=(block(),)))
    estate.fail_over()
    with estate.standby():
        store.save_chat('{"messages": ["on azure"]}')
    assert _run(estate, caplog, "failback")[0] == 0
    assert estate.on_google(CHAT) == b'{"messages": ["on azure"]}'
    _home_again(estate)


def test_failback_with_no_chat_on_either_side_makes_none(estate, caplog):
    with estate.google():
        store.save(Log(blocks=(block(),)))
    estate.fail_over()
    with estate.standby():
        _train("2026-09-15")
    assert _run(estate, caplog, "failback")[0] == 0
    assert CHAT not in estate.bucket.objects
    _home_again(estate)


# Freeze, the writer, each document on Google then its mark on Azure, the writer, activate.
FAILBACK_WRITES = 8


@pytest.mark.parametrize("after", range(1, FAILBACK_WRITES + 1))
def test_a_failback_that_crashes_after_any_write_is_finished_by_a_rerun(failed_over, caplog, after):
    log, chat = failed_over.on_azure(LOG), failed_over.on_azure(CHAT)
    left = [after]

    def crash_in_time() -> None:
        left[0] -= 1
        if left[0] == 0:
            raise KeyboardInterrupt

    writers = (failed_over.bucket, failed_over.azure, failed_over.worker)
    for fake in writers:
        fake.wrote = crash_in_time
    with failed_over.google(), pytest.raises(KeyboardInterrupt):
        main(["failback"])
    for fake in writers:
        fake.wrote = lambda: None

    if 2 <= after < FAILBACK_WRITES - 1:
        _refused_on_google(failed_over)
        _refused_on_standby(failed_over)
    assert _run(failed_over, caplog, "failback")[0] == 0
    assert (failed_over.on_google(LOG), failed_over.on_google(CHAT)) == (log, chat)
    _home_again(failed_over)


@pytest.fixture
def diverged(running) -> Estate:
    """Both sides trained: Google's save was never copied before it went down."""
    running.azure.fail("PUT", LOG, requests.ReadTimeout("down"))
    with running.google():
        _train("2026-09-15")
    running.fail_over()
    with running.standby():
        _train("2026-09-18")
        store.save_chat('{"messages": ["on azure"]}')
    return running


def test_a_divergence_keeps_both_and_hands_back_to_the_standby(diverged, caplog):
    google = dict(diverged.bucket.objects)
    azure = {name: diverged.azure.blobs[name] for name in (LOG, CHAT)}
    generation, etag = google[LOG][1], azure[LOG].etag

    code, text = _run(diverged, caplog, "failback")
    assert code == 1
    assert diverged.bucket.objects == google
    assert {name: diverged.azure.blobs[name] for name in (LOG, CHAT)} == azure
    assert (diverged.worker.active, diverged.worker.frozen) == ("azure", False)

    assert f"gymlog.json: both sides changed it: Google generation {generation}" in text
    assert etag in text and f"version-{etag}" in text
    assert "--keep" in text
    assert "this run moved nothing" in text and "already the same" not in text
    assert "chat.json: both" not in text
    assert "2026-09" not in "".join(_messages(caplog))

    with diverged.standby():
        _train("2026-09-22")
    assert _days(diverged.on_azure()) == ["2026-09-18", "2026-09-22"]


@pytest.mark.parametrize("keep, kept", [("azure", ["2026-09-18"]), ("google", ["2026-09-15"])])
def test_a_divergence_is_settled_by_naming_the_side_to_keep(diverged, caplog, keep, kept):
    """And only that document: the chat, which didn't diverge, still comes home."""
    versions = diverged.on_google(), diverged.on_azure()
    assert _run(diverged, caplog, "failback", "--keep", keep)[0] == 0
    assert _days(diverged.on_google()) == kept
    assert diverged.on_google(CHAT) == b'{"messages": ["on azure"]}'
    # What lost is still there to restore, on the side that held it.
    assert (LOG, versions[1]) in diverged.azure.versions
    assert (LOG, versions[0]) in diverged.bucket.versions
    assert "generation" in caplog.text and "version-" in caplog.text
    _home_again(diverged)


@pytest.mark.parametrize("name", [LOG, CHAT])
@pytest.mark.parametrize("first", [LOG, CHAT])
@pytest.mark.parametrize("moment", ["after the check", "before the write"])
def test_a_standby_save_caught_by_a_whole_failback_is_refused(running, caplog, name, first, moment):
    """It passed the writer check, then writes only once the failback has finished."""
    running.fail_over()
    with running.standby():
        _save(first, "2026-09-15")

    def fail_back() -> None:
        assert _run(running, caplog, "failback")[0] == 0

    with running.standby():
        if moment == "before the write":
            running.azure.once_before("PUT", name, fail_back)
        else:
            running.azure.after.append(("GET", "writer.json", fail_back))
        with pytest.raises(NotWriterError):
            _save(name, "2026-09-18")
    assert b"2026-09-18" not in (running.on_google(name) or b"")
    _home_again(running)


@pytest.mark.parametrize("name", [LOG, CHAT])
def test_a_standby_save_landing_mid_failback_stops_it_and_is_not_lost(failed_over, caplog, name):
    """It passed the check before the mark and lands after the failback read the blob."""

    def late_save() -> None:
        held = failed_over.azure.blobs[name]
        newer = held.data.replace(b"2026-09-15", b"2026-09-16").replace(b"on azure", b"later")
        failed_over.azure.put(name, newer, **held.metadata)

    failed_over.azure.after.append(("GET", name, late_save))
    code, _text = _run(failed_over, caplog, "failback")
    assert code == 1
    assert failed_over.writer() == "failback"
    _refused_on_google(failed_over)
    _refused_on_standby(failed_over)

    late = failed_over.on_azure(name)
    # Google now holds the save before it, so the rerun can't tell which is newer.
    if _run(failed_over, caplog, "failback")[0] == 1:
        assert failed_over.on_azure(name) == late
        assert _run(failed_over, caplog, "failback", "--keep", "azure")[0] == 0
    assert failed_over.on_google(name) == late
    _home_again(failed_over)


def test_a_google_save_landing_mid_failback_stops_it(failed_over, caplog):
    failed_over.bucket.before_upload = [lambda: failed_over.bucket.put(LOG, b"late")]
    code, _text = _run(failed_over, caplog, "failback")
    assert code == 1
    assert failed_over.on_google() == b"late"
    assert _days(failed_over.on_azure()) == ["2026-09-15"]
    assert failed_over.writer() == "failback"


def test_a_log_that_doesnt_parse_never_replaces_googles(failed_over, caplog):
    held = failed_over.azure.blobs[LOG]
    failed_over.azure.put(LOG, b"{ not json", **held.metadata)
    google = dict(failed_over.bucket.objects)
    code, text = _run(failed_over, caplog, "failback")
    assert code == 1
    assert failed_over.bucket.objects == google
    assert "gymlog.json on Azure doesn't parse" in text
    # Nothing was moved, so saves go on where they were.
    assert failed_over.writer() == "azure"
    assert (failed_over.worker.active, failed_over.worker.frozen) == ("azure", False)


def test_a_failback_that_cant_switch_traffic_says_to_rerun(failed_over, caplog):
    failed_over.worker.refuse = {"activate"}
    code, text = _run(failed_over, caplog, "failback")
    assert code == 1
    assert "run it again" in text
    failed_over.worker.refuse = set()
    assert _run(failed_over, caplog, "failback")[0] == 0
    _home_again(failed_over)


def test_a_failback_that_loses_azure_says_saves_are_still_frozen(failed_over, caplog):
    failed_over.worker.wrote = lambda: _azure_down(failed_over)
    code, text = _run(failed_over, caplog, "failback")
    failed_over.worker.wrote = lambda: None
    assert code == 1
    assert "saves stay frozen" in text
    failed_over.network.azure_down = None
    assert _run(failed_over, caplog, "failback")[0] == 0
    _home_again(failed_over)


def test_failback_needs_the_workers_token(failed_over, caplog):
    with failed_over.on({**GOOGLE, "FAILOVER_ADMIN_TOKEN": "wrong"}):
        assert main(["failback"]) == 1
    assert failed_over.writer() == "azure"
    assert failed_over.worker.posts == []


# --- the app and the release check ---------------------------------------------


@pytest.mark.parametrize(
    "path, form",
    [
        ("/chat/clear", {}),
        ("/achievements", {"title": "First pull-up", "date": "2026-09-15"}),
        ("/session/A/remove", {"exercise": "Cable Flyes", "date": "2026-09-15"}),
        ("/sessions/remove", {"exercise": "Dips", "date": "2026-09-15", "day": "A"}),
    ],
)
def test_a_refused_save_is_a_503_that_says_nothing_was_saved(running, path, form):
    running.set_writer("failback")
    with running.on({**GOOGLE, "REQUIRE_PASSCODE": "false"}):
        client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
        response = client.post(path, data=form, follow_redirects=False)
    assert response.status_code == 503
    assert response.json()["detail"].startswith("Not saved: saving is paused while health moves")


def _failover_check(estate: Estate, side: dict[str, str], caplog) -> str:
    """What selfcheck said about the failover settings."""
    caplog.clear()
    with estate.on(side), caplog.at_level(logging.INFO):
        kit.run([check for check in selfcheck.checks() if check[0] == "failover"])
    return caplog.text


@pytest.mark.parametrize("side", [{}, GOOGLE, STANDBY])
def test_selfcheck_passes_with_the_failover_settings_all_set_or_all_empty(running, side, caplog):
    text = _failover_check(running, side, caplog)
    assert "selfcheck: ok failover" in text
    assert "WARNING" not in text


@pytest.mark.parametrize("missing", REPLICA)
def test_selfcheck_fails_on_half_the_failover_settings(running, missing, caplog):
    text = _failover_check(running, {**GOOGLE, missing: ""}, caplog)
    assert "selfcheck: FAIL failover: RuntimeError: copying to the standby is half" in text
    assert f"{missing} not set" in text


@pytest.mark.parametrize("side, wanted", [({}, False), (STANDBY, False), (GOOGLE, True)])
def test_selfcheck_wants_the_workers_token_only_where_failback_runs(
    estate, monkeypatch, side, wanted
):
    """Missing, it would be found out during a failback."""
    monkeypatch.delenv("FAILOVER_ADMIN_TOKEN", raising=False)
    with estate.on(side):
        assert any("FAILOVER-ADMIN-TOKEN" in name for name, _check in selfcheck.checks()) is wanted


def test_selfcheck_still_reports_when_the_settings_cant_be_read(estate, caplog):
    with estate.on({**GOOGLE, "REPLICA_CLIENT_ID": ""}):
        assert selfcheck.run() == 1


@pytest.mark.parametrize("breaks", [_no_container, _azure_down])
def test_azure_being_unreachable_only_warns_at_a_release(running, breaks, caplog):
    breaks(running)
    text = _failover_check(running, GOOGLE, caplog)
    assert "selfcheck: ok failover" in text
    assert "WARNING" in text and "the standby's container can't be read" in text


def test_selfcheck_reads_the_writer_and_both_copies_and_writes_nothing(running, caplog):
    running.azure.requests.clear()
    _failover_check(running, GOOGLE, caplog)
    assert sorted(running.azure.requests) == [
        ("GET", "writer.json"),
        ("HEAD", CHAT),
        ("HEAD", LOG),
    ]


# --- what the review found -----------------------------------------------------


@pytest.mark.parametrize("name", [LOG, CHAT])
def test_a_standby_create_that_outlives_a_failback_is_taken_back(estate, caplog, name):
    """A document on neither side has no ETag for the failback to change."""
    other = CHAT if name == LOG else LOG
    estate.fail_over()
    with estate.standby():
        _save(other, "2026-09-15")
        estate.azure.once_before("PUT", name, lambda: _run(estate, caplog, "failback"))
        with pytest.raises(NotWriterError):
            _save(name, "2026-09-18")
    assert name not in estate.azure.blobs
    assert _run(estate, caplog, "replicate")[0] == 0


def test_a_standby_create_a_failback_already_moved_isnt_deleted(estate, caplog):
    """The failback saw it, so the ETag has changed by the time this looks at the writer."""
    estate.fail_over()
    with estate.standby():
        _train("2026-09-15")
        estate.azure.after.append(("PUT", CHAT, lambda: _run(estate, caplog, "failback")))
        with pytest.raises(NotWriterError):
            store.save_chat('{"messages": ["on azure"]}')
    assert estate.on_google(CHAT) == b'{"messages": ["on azure"]}'
    _home_again(estate)


def test_a_standby_create_before_a_failback_begins_is_kept(estate):
    estate.fail_over()
    with estate.standby():
        store.save_chat('{"messages": ["on azure"]}')
    assert estate.on_azure(CHAT) == b'{"messages": ["on azure"]}'


def test_a_late_first_claim_cant_lock_google_out_after_a_failback(running, caplog):
    running.fail_over()
    with running.standby():
        running.azure.once_before("PUT", "writer.json", lambda: _run(running, caplog, "failback"))
        with pytest.raises(NotWriterError):
            _train("2026-09-15")
    _home_again(running)


def test_a_claim_landing_as_a_failback_starts_is_moved_like_any_other(running, caplog):
    running.fail_over()

    def claim() -> None:
        running.set_writer("azure")
        held = running.azure.blobs[LOG]
        saved = Log.from_json(held.data.decode()).with_session(
            session("2026-09-15", "2026-09-01", "A")
        )
        running.azure.put(LOG, saved.to_json().encode(), changed_on_azure="1", **held.metadata)

    running.azure.once_before("PUT", "writer.json", claim)
    assert _run(running, caplog, "failback")[0] == 0
    assert _days(running.on_google()) == ["2026-09-15"]
    _home_again(running)


@pytest.mark.parametrize("side", [GOOGLE, STANDBY])
def test_a_chat_exchange_joins_whatever_was_saved_meanwhile(running, side):
    if side is STANDBY:
        running.fail_over()
    with running.on(side):
        first, second = (chat.Message("user", text, "") for text in ("first", "second"))

        def meanwhile() -> None:
            chat.append((first,))

        if side is STANDBY:
            running.azure.once_before("PUT", CHAT, meanwhile)
        else:
            running.bucket.before_upload.append(meanwhile)
        chat.append((second,))
        assert [m.content for m in chat.load()] == ["first", "second"]


def test_a_google_chat_stuck_through_a_whole_failover_keeps_what_came_back(running, caplog):
    def failover_and_back() -> None:
        running.fail_over()
        with running.standby():
            chat.append((chat.Message("user", "on azure", ""),))
        assert _run(running, caplog, "failback")[0] == 0

    with running.google():
        running.bucket.before_upload.append(failover_and_back)
        chat.append((chat.Message("user", "on google", ""),))
        assert [m.content for m in chat.load()] == ["on azure", "on google"]
    _home_again(running)


@pytest.mark.parametrize("path", ["/chat", "/chat/clear"])
def test_a_chat_that_keeps_conflicting_is_reported_as_not_saved(running, monkeypatch, path):
    monkeypatch.setattr("health.insights.complete", lambda _messages: "a reply")
    running.bucket.upload_raises = [PreconditionFailed("moved"), PreconditionFailed("again")]
    before = running.on_google(CHAT)
    with running.on({**GOOGLE, "REQUIRE_PASSCODE": "false"}):
        client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
        response = client.post(path, data={"message": "hello"}, follow_redirects=False)
    assert response.status_code == 409
    assert running.on_google(CHAT) == before


@pytest.mark.parametrize("active", ["google", "azure"])
def test_a_failback_that_cant_reach_azure_never_freezes_anything(failed_over, caplog, active):
    failed_over.worker.active = active
    _azure_down(failed_over)
    code, text = _run(failed_over, caplog, "failback")
    assert code == 1
    assert "nothing was changed" in text
    assert failed_over.worker.posts == []


@pytest.mark.parametrize("method", ["GET", "PUT"])
def test_a_failback_that_loses_azure_with_nothing_to_move_leaves_google_saving(
    running, caplog, method
):
    """It was started by mistake: Google is active, and Azure goes down part-way."""

    def lose() -> None:
        running.azure.fail(method, "writer.json", requests.ReadTimeout("down"))

    running.worker.wrote = lose
    assert _run(running, caplog, "failback")[0] == 1
    assert (running.worker.active, running.worker.frozen) == ("google", False)


@pytest.mark.parametrize("method", ["GET", "PUT"])
def test_a_failback_that_loses_azure_stays_frozen_if_the_standby_was_active(
    running, caplog, method
):
    """Its first save may have landed since the writer was read, and mustn't be stranded."""
    running.fail_over()

    def claim_then_lose() -> None:
        running.set_writer("azure")
        running.azure.fail(method, "writer.json", requests.ReadTimeout("down"))

    running.worker.wrote = claim_then_lose
    code, text = _run(running, caplog, "failback")
    assert code == 1
    assert "saves stay frozen" in text
    assert running.worker.frozen


def _orphan(estate: Estate, caplog) -> None:
    """A standby save that landed after a failback, whose process then died."""
    held = estate.azure.blobs.get(CHAT)
    estate.azure.put(
        CHAT, b'{"messages": ["orphan"]}', changed_on_azure="1", **(held.metadata if held else {})
    )
    assert _run(estate, caplog, "replicate")[0] == 1


def test_failback_brings_home_a_save_stranded_while_google_is_the_writer(running, caplog):
    _orphan(running, caplog)
    assert _run(running, caplog, "failback")[0] == 0
    assert running.on_google(CHAT) == b'{"messages": ["orphan"]}'
    _home_again(running)


def test_a_stranded_save_that_diverged_leaves_google_active_until_settled(running, caplog):
    _orphan(running, caplog)
    with running.google():
        store.save_chat('{"messages": ["on google"]}')
    code, text = _run(running, caplog, "failback")
    assert code == 1 and "--keep" in text
    assert (running.worker.active, running.worker.frozen) == ("google", False)
    with running.google():
        _train("2026-09-15")
    assert _run(running, caplog, "failback", "--keep", "google")[0] == 0
    assert running.on_google(CHAT) == b'{"messages": ["on google"]}'
    _home_again(running)


def test_keep_google_settles_a_log_on_azure_that_doesnt_parse(failed_over, caplog):
    held = failed_over.azure.blobs[LOG]
    failed_over.azure.put(LOG, b"{ not json", **held.metadata)
    google = failed_over.on_google()
    code, text = _run(failed_over, caplog, "failback")
    assert code == 1
    assert "--keep google" in text
    assert _run(failed_over, caplog, "failback", "--keep", "google")[0] == 0
    assert failed_over.on_google() == google
    assert failed_over.on_google(CHAT) == b'{"messages": ["on azure"]}'
    _home_again(failed_over)


def test_a_rerun_says_what_an_earlier_one_already_moved(diverged, caplog):
    """The log was settled with --keep, then the chat changed on Google before its turn."""

    diverged.azure.after.append(("PUT", LOG, _crash))
    with diverged.google(), pytest.raises(KeyboardInterrupt):
        main(["failback", "--keep", "azure"])
    diverged.bucket.put(CHAT, b'{"messages": ["on google"]}')
    code, text = _run(diverged, caplog, "failback")
    assert code == 1
    assert "nothing was moved" not in text
    assert "this run moved nothing" in text
    assert "already the same on both sides: gymlog.json" in text


@pytest.mark.parametrize("method, name", [("GET", LOG), ("HEAD", LOG), ("GET", "writer.json")])
def test_the_standby_rides_out_a_blip(failed_over, method, name):
    failed_over.azure.fail(method, name, requests.ConnectTimeout("blip"))
    with failed_over.standby():
        _train("2026-09-18")
    assert _days(failed_over.on_azure()) == ["2026-09-15", "2026-09-18"]


def test_the_standby_rides_out_a_sign_in_blip(running, monkeypatch):
    answers = [requests.ConnectTimeout("blip")]
    send = running.network.send

    def blip(adapter: object, request: requests.PreparedRequest, **options: object):
        if "identity.test" in (request.url or "") and answers:
            raise answers.pop()
        return send(adapter, request, **options)

    monkeypatch.setattr(running.network, "send", blip)
    with running.standby():
        assert store.load()[0].blocks


@pytest.mark.parametrize("written", [LOG, CHAT, "writer.json"])
@pytest.mark.parametrize("exists", [True, False])
def test_a_standby_write_whose_answer_was_lost_is_saved_exactly_once(estate, written, exists):
    """The retry finds its own write there, which mustn't read as someone else's."""
    estate.fail_over()
    if exists:
        with estate.google():
            store.save(Log())
            chat.save(())

    def lost() -> None:
        raise requests.ReadTimeout("the answer was lost")

    estate.azure.after.append(("PUT", written, lost))
    with estate.standby():
        chat.append((chat.Message("user", "hello", ""),))
        _train("2026-09-15")
        assert [m.content for m in chat.load()] == ["hello"]
    assert _days(estate.on_azure()) == ["2026-09-15"]
    assert estate.writer() == "azure"


OPEN_STANDBY = {**STANDBY, "REQUIRE_PASSCODE": "false"}


@pytest.fixture
def visitor() -> TestClient:
    return TestClient(app, base_url="https://testserver", raise_server_exceptions=False)


def test_the_standby_is_ready_once_its_container_can_be_read(estate, visitor):
    """Even if empty, or it couldn't be deployed before copying is switched on."""
    with estate.on(OPEN_STANDBY):
        assert visitor.get("/ready").status_code == 200
        assert visitor.get("/readyz").status_code == 200
        estate.azure.exists = False
        assert visitor.get("/ready").status_code == 503
        estate.azure.exists = True
        estate.network.azure_down = requests.ConnectTimeout("no route")
        assert visitor.get("/ready").status_code == 503


def _takeover(visitor: TestClient) -> tuple[int, object]:
    response = visitor.get("/takeover", follow_redirects=False)
    return response.status_code, response.json()


def test_the_standby_may_take_over_once_google_has_copied_the_log_to_it(estate, visitor, caplog):
    """And not before: people would see an empty log. Asked without signing in."""
    with estate.standby():
        assert _takeover(visitor) == (503, {"ready": False})
    assert "never copied" in caplog.text
    with estate.google():
        store.save(Log())
    with estate.standby():
        assert _takeover(visitor) == (200, {"ready": True})


def test_a_standby_that_would_refuse_every_save_may_not_take_over(running, visitor, caplog):
    """It asks the Worker before its first save, so it needs the Worker's address."""
    with running.on({**STANDBY, "FAILOVER_URL": ""}):
        assert _takeover(visitor) == (503, {"ready": False})
    assert "FAILOVER_URL" in caplog.text


def _missing(estate) -> None:
    estate.azure.exists = False


def _unreachable(estate) -> None:
    estate.network.azure_down = requests.ConnectTimeout("no route")


def _damaged(estate) -> None:
    estate.azure.put(LOG, b'{"blocks": [{"weeks": "Zqmarker"}]}')


@pytest.mark.parametrize("broken", [_missing, _unreachable, _damaged])
def test_a_standby_that_cant_read_the_log_may_not_take_over_and_only_logs_why(
    running, visitor, caplog, broken
):
    with running.standby():
        broken(running)
        assert _takeover(visitor) == (503, {"ready": False})
    assert "not ready to take over" in caplog.text
    assert "Zqmarker" not in caplog.text


def test_google_never_offers_to_take_over(running, visitor):
    with running.google():
        assert _takeover(visitor) == (503, {"ready": False})


def test_google_is_ready_with_no_log_yet(estate, visitor):
    with estate.google():
        assert visitor.get("/ready").status_code == 200


@pytest.mark.parametrize("url", ["http://failover.test", "failover.test"])
def test_the_workers_address_must_be_https(estate, url):
    with estate.on({**GOOGLE, "FAILOVER_URL": url}):
        with pytest.raises(ValueError, match="FAILOVER_URL"):
            settings_module.settings()
        assert selfcheck.run() == 1


def _answering(estate: Estate, monkeypatch, status: int, body: object, **headers: str) -> None:
    monkeypatch.setattr(
        estate.worker,
        "answer",
        lambda request: fake_azure._response(request, status, json.dumps(body).encode(), headers),
    )


@pytest.mark.parametrize("status", [201, 302, 500])
def test_only_a_plain_200_status_from_the_worker_counts(running, monkeypatch, status):
    _azure_down(running)
    body = {"active": "google", "frozen": False}
    _answering(running, monkeypatch, status, body, Location="https://elsewhere.test/")
    _refused_on_google(running)


@pytest.mark.parametrize(
    "status, body",
    [
        (200, {}),
        (200, []),
        (200, {"active": "azure", "frozen": False}),
        (202, {"active": "azure", "frozen": True}),
        (302, {"active": "azure", "frozen": True}),
    ],
)
def test_a_freeze_the_worker_doesnt_confirm_stops_the_failback(
    failed_over, monkeypatch, caplog, status, body
):
    before = dict(failed_over.bucket.objects), dict(failed_over.azure.blobs)
    _answering(failed_over, monkeypatch, status, body)
    assert _run(failed_over, caplog, "failback")[0] == 1
    assert (failed_over.bucket.objects, failed_over.azure.blobs) == before


def test_an_activation_the_worker_doesnt_confirm_fails_the_failback(
    failed_over, monkeypatch, caplog
):
    answer = failed_over.worker.answer

    def ignores_activate(request: requests.PreparedRequest) -> requests.Response:
        if (request.url or "").endswith("/activate"):
            return fake_azure._json(request, {"active": "azure", "frozen": True})
        return answer(request)

    monkeypatch.setattr(failed_over.worker, "answer", ignores_activate)
    code, text = _run(failed_over, caplog, "failback")
    assert code == 1
    assert "run it again" in text
