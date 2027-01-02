"""`health backup`, against an in-memory R2 fake and real age keys."""

from __future__ import annotations

import json
import logging
import pathlib
import re
from datetime import UTC, datetime
from typing import Any

import pyrage
import pytest
from pyrage import x25519

from health import backup, store
from health import settings as settings_module
from health.cli import main
from health.model import Log

OWNER = x25519.Identity.generate()
DRILL = x25519.Identity.generate()
BUCKET = "test-backups"
ROOT = pathlib.Path(__file__).resolve().parent.parent

MID_MONTH = datetime(2026, 11, 15, 2, 30, 5, tzinfo=UTC)
DAILY = "daily/health/2026-11-15T023005Z/gymlog.json.age"
MONTHLY = "monthly/health/2026-11/gymlog.json.age"


class _Body:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data


class FakeR2:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.puts: list[str] = []
        self.listed: list[dict[str, Any]] = []
        # Armed by a test: rewrite what comes back, as a corrupted store would.
        self.tamper = False
        # Armed by a test: refuse uploads whose key contains this.
        self.refuse = ""

    def put_object(self, *, Bucket: str, Key: str, Body: bytes) -> None:
        assert Bucket == BUCKET
        if self.refuse and self.refuse in Key:
            raise ConnectionError("R2 is having a day")
        self.puts.append(Key)
        self.objects[Key] = Body

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        assert Bucket == BUCKET
        data = self.objects[Key]
        if self.tamper:
            data = pyrage.encrypt(b"something else", [DRILL.to_public()])
        return {"Body": _Body(data)}

    def list_objects_v2(self, *, Bucket: str, Prefix: str, MaxKeys: int) -> dict[str, Any]:
        assert Bucket == BUCKET
        self.listed.append({"Bucket": Bucket, "Prefix": Prefix, "MaxKeys": MaxKeys})
        keys = sorted(k for k in self.objects if k.startswith(Prefix))[:MaxKeys]
        return {"Contents": [{"Key": k} for k in keys]} if keys else {}


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("BACKUP_BUCKET", BUCKET)
    monkeypatch.setenv("BACKUP_R2_ENDPOINT", "https://acc.eu.r2.cloudflarestorage.com")
    monkeypatch.setenv("BACKUP_AGE_RECIPIENT", str(OWNER.to_public()))
    # As a secret store returns it when set from a file: with a trailing newline.
    monkeypatch.setenv("BACKUP_AGE_DRILL_KEY", f"{DRILL}\n")


@pytest.fixture
def r2() -> FakeR2:
    return FakeR2()


@pytest.fixture
def a_log():
    store.save(Log())
    return store.load_raw(store.BLOB_NAME)


def a_chat() -> None:
    store.save_chat(json.dumps({"messages": [{"role": "user", "content": "hi", "at": "x"}]}))


def test_copies_the_log_encrypted_and_the_owner_can_decrypt_it(configured, r2, a_log):
    assert backup.run(client=r2, now=MID_MONTH) == 0

    sealed = r2.objects[DAILY]
    assert a_log not in sealed
    assert pyrage.decrypt(sealed, [OWNER]) == a_log


def test_the_missed_backup_alert_counts_the_line_a_successful_run_logs(
    configured, r2, a_log, caplog
):
    caplog.set_level(logging.INFO)
    assert backup.run(client=r2, now=MID_MONTH) == 0

    terraform = (ROOT / "terraform/main.monitoring.tf").read_text()
    (counted,) = re.findall(r'jsonPayload\.message="(backup: [^"]+)"', terraform)
    assert counted in [r.getMessage() for r in caplog.records if r.name == "appkit.backup"]


def test_the_drill_key_decrypts_it_too(configured, r2, a_log):
    backup.run(client=r2, now=MID_MONTH)
    assert pyrage.decrypt(r2.objects[DAILY], [DRILL]) == a_log


def test_the_first_run_in_a_month_also_keeps_a_monthly_copy(configured, r2, a_log):
    assert backup.run(client=r2, now=MID_MONTH) == 0
    assert set(r2.objects) == {DAILY, MONTHLY}


def test_later_runs_that_month_keep_only_the_daily(configured, r2, a_log):
    backup.run(client=r2, now=MID_MONTH)
    later = datetime(2026, 11, 16, 2, 30, tzinfo=UTC)
    backup.run(client=r2, now=later)
    assert r2.puts.count(MONTHLY) == 1
    assert "daily/health/2026-11-16T023000Z/gymlog.json.age" in r2.objects


def test_a_month_whose_first_run_failed_still_gets_its_monthly_copy(configured, r2, a_log):
    r2.refuse = "health"
    assert backup.run(client=r2, now=datetime(2026, 12, 1, 2, 30, tzinfo=UTC)) == 1
    r2.refuse = ""
    assert backup.run(client=r2, now=datetime(2026, 12, 2, 2, 30, tzinfo=UTC)) == 0
    assert "monthly/health/2026-12/gymlog.json.age" in r2.objects


def test_a_rerun_adds_a_copy_and_never_replaces_one(configured, r2, a_log):
    backup.run(client=r2, now=MID_MONTH)
    first = r2.objects[DAILY]
    store.local_path().write_bytes(b"{gone bad")
    backup.run(client=r2, now=datetime(2026, 11, 15, 14, 0, tzinfo=UTC))
    assert r2.objects[DAILY] == first
    assert r2.objects[MONTHLY] == first
    assert len(r2.puts) == len(set(r2.puts))


def test_the_chat_is_copied_when_there_is_one(configured, r2, a_log):
    a_chat()
    assert backup.run(client=r2, now=MID_MONTH) == 0
    assert "daily/health/2026-11-15T023005Z/chat.json.age" in r2.objects


def test_a_chat_the_app_could_not_read_fails(configured, r2, a_log, caplog):
    store.save_chat(json.dumps(["not", "the", "stored", "shape"]))
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert "FAIL chat.json" in caplog.text


def test_no_chat_yet_is_skipped_not_failed(configured, r2, a_log, caplog):
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 0
    assert "skip chat.json" in caplog.text


def test_the_garmin_login_is_never_copied(configured, r2, a_log):
    store.save_garmin_session('{"oauth": "token"}')
    backup.run(client=r2, now=MID_MONTH)
    assert not any("garmin" in key for key in r2.objects)


def test_a_missing_log_fails(configured, r2, caplog):
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert "FAIL gymlog.json" in caplog.text
    assert r2.objects == {}


def test_a_copy_that_comes_back_different_fails(configured, r2, a_log, caplog):
    r2.tamper = True
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert "differs" in caplog.text


def test_a_bad_copy_never_takes_the_months_slot(configured, r2, a_log):
    """The monthly copy comes only from a daily copy that restored."""
    good = store.load_raw(store.BLOB_NAME)
    assert good is not None
    store.local_path().write_bytes(b"{not json")
    assert backup.run(client=r2, now=datetime(2026, 12, 1, 2, 30, tzinfo=UTC)) == 1
    assert "monthly/health/2026-12/gymlog.json.age" not in r2.objects

    store.local_path().write_bytes(good)
    assert backup.run(client=r2, now=datetime(2026, 12, 2, 2, 30, tzinfo=UTC)) == 0
    monthly = r2.objects["monthly/health/2026-12/gymlog.json.age"]
    assert pyrage.decrypt(monthly, [OWNER]) == good


def test_a_failed_monthly_lookup_still_keeps_the_daily(configured, r2, a_log, monkeypatch, caplog):
    def broken(**_: object) -> None:
        raise ConnectionError("R2 is having a day")

    monkeypatch.setattr(r2, "list_objects_v2", broken)
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert DAILY in r2.objects
    assert f"FAIL gymlog.json -> {MONTHLY}: ConnectionError" in caplog.text


def test_keys_rejects_a_malformed_drill_key_without_echoing_it(configured, monkeypatch):
    monkeypatch.setenv("BACKUP_AGE_DRILL_KEY", "AGE-SECRET-KEY-NOTAKEY")
    with pytest.raises(ValueError, match="BACKUP-AGE-DRILL-KEY is not") as raised:
        backup.keys()
    assert "NOTAKEY" not in str(raised.value)


def test_keys_rejects_a_malformed_recipient(configured, monkeypatch):
    monkeypatch.setenv("BACKUP_AGE_RECIPIENT", "age1nope")
    settings_module.settings.cache_clear()
    with pytest.raises(ValueError, match="BACKUP_AGE_RECIPIENT is not"):
        backup.keys()


def test_a_corrupt_log_is_still_copied_then_fails(configured, r2, caplog):
    store.local_path().write_bytes(b"{not json")
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert pyrage.decrypt(r2.objects[DAILY], [OWNER]) == b"{not json"


@pytest.mark.parametrize("name", ["gymlog.json", "chat.json"])
def test_a_document_that_doesnt_parse_is_reported_without_what_it_holds(
    configured, r2, a_log, caplog, name
):
    """The parser's own message quotes the value it refuses."""
    if name == "gymlog.json":
        store.local_path().write_text('{"blocks": [{"weeks": "Zqmarker"}]}')
    else:
        a_chat()
        store.local_side_path(name).write_text('{"messages": ["Zqmarker"]}')
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert f"FAIL {name} -> " in caplog.text
    assert " doesn't parse (" in caplog.text
    assert "Zqmarker" not in caplog.text


def test_a_failed_upload_is_counted_and_the_rest_still_go(configured, r2, a_log, caplog):
    a_chat()
    r2.refuse = "gymlog.json"
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert "FAIL gymlog.json" in caplog.text
    assert "daily/health/2026-11-15T023005Z/chat.json.age" in r2.objects


def test_an_unreadable_document_is_counted_and_the_rest_still_go(
    configured, r2, a_log, monkeypatch, caplog
):
    a_chat()
    real = store.load_raw

    def flaky(name: str) -> bytes | None:
        if name == store.BLOB_NAME:
            raise RuntimeError("bucket down")
        return real(name)

    monkeypatch.setattr(store, "load_raw", flaky)
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert "FAIL gymlog.json: RuntimeError" in caplog.text
    assert "daily/health/2026-11-15T023005Z/chat.json.age" in r2.objects


@pytest.mark.parametrize("unset", ["BACKUP_BUCKET", "BACKUP_R2_ENDPOINT", "BACKUP_AGE_RECIPIENT"])
def test_refuses_to_run_half_configured(configured, r2, a_log, monkeypatch, unset, caplog):
    monkeypatch.delenv(unset)
    settings_module.settings.cache_clear()
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert unset in caplog.text
    assert r2.objects == {}


def test_never_logs_a_key(configured, r2, a_log, caplog):
    with caplog.at_level(logging.DEBUG):
        backup.run(client=r2, now=MID_MONTH)
    assert "AGE-SECRET-KEY" not in caplog.text


def test_check_bucket_lists_this_apps_prefix_and_writes_nothing(configured, r2):
    backup.check_bucket(r2)
    assert r2.listed == [{"Bucket": BUCKET, "Prefix": "daily/health/", "MaxKeys": 1}]
    assert r2.objects == {}


def test_r2_client_points_at_the_endpoint_with_the_vault_keys(configured, monkeypatch):
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "the-id")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "the-secret")
    client = backup.r2_client()
    assert client.meta.endpoint_url == "https://acc.eu.r2.cloudflarestorage.com"
    assert client.meta.region_name == "auto"


def test_is_dispatched_from_the_cli(monkeypatch):
    monkeypatch.setattr(backup, "run", lambda: 0)
    assert main(["backup"]) == 0


def test_a_secret_store_error_is_reported_as_itself_not_as_a_bad_key(
    configured, r2, a_log, monkeypatch, caplog
):
    """A drill key the secret store can't hand over is not a malformed one (from career #148)."""
    monkeypatch.delenv("BACKUP_AGE_DRILL_KEY")
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert "FAIL setup: RuntimeError: BACKUP-AGE-DRILL-KEY is not set" in caplog.text
    assert "not an age secret key" not in caplog.text
    assert r2.objects == {}


def test_an_r2_client_that_cannot_be_built_is_logged_not_raised(
    configured, a_log, monkeypatch, caplog
):
    def no_client() -> None:
        raise RuntimeError("R2-ACCESS-KEY-ID is not set")

    monkeypatch.setattr(backup.JOB, "r2_client", no_client)
    with caplog.at_level(logging.INFO):
        assert backup.run(now=MID_MONTH) == 1
    assert "FAIL setup: RuntimeError: R2-ACCESS-KEY-ID is not set" in caplog.text


def test_a_log_that_breaks_a_rule_keeps_both_copies_then_fails(configured, r2, caplog):
    """Copy first, judge second: the month's slot is not lost to a bad set."""
    from .factories import block, entry, session

    bad = Log(
        blocks=(block("2026-09-01"),),
        sessions=(session("2026-09-15", "2026-09-01", "A", entry("Row", "back", (-1, 50.0))),),
    )
    raw = bad.to_json().encode("utf-8")
    store.local_path().write_bytes(raw)
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert {DAILY, MONTHLY} <= set(r2.objects)
    assert pyrage.decrypt(r2.objects[MONTHLY], [OWNER]) == raw
    (line,) = [r for r in caplog.records if r.name == "health.backup"]
    assert line.getMessage() == "integrity: FAIL 1 problem(s) in sessions"
    assert line.msg == "integrity: FAIL %s"


def test_a_good_log_logs_its_integrity_pass(configured, r2, a_log, caplog):
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 0
    assert "integrity: ok gymlog.json" in caplog.text


def test_the_verdict_is_on_the_bytes_copied_not_a_later_read(configured, r2, monkeypatch, caplog):
    """A session saved after the copy must not change what the night reports."""
    from .factories import block, entry, session

    bad = Log(
        blocks=(block("2026-09-01"),),
        sessions=(session("2026-09-15", "2026-09-01", "A", entry("Row", "back", (-1, 50.0))),),
    )
    store.local_path().write_bytes(bad.to_json().encode("utf-8"))
    real_run = backup.JOB.run

    def run_then_fix(**kwargs: Any) -> int:
        failed = real_run(**kwargs)
        store.local_path().write_bytes(Log().to_json().encode("utf-8"))
        return failed

    monkeypatch.setattr(backup.JOB, "run", run_then_fix)
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert "integrity: FAIL" in caplog.text


def test_nothing_read_means_nothing_judged(configured, r2, caplog):
    """A missing log fails the backup itself; there's nothing to judge."""
    with caplog.at_level(logging.INFO):
        assert backup.run(client=r2, now=MID_MONTH) == 1
    assert "integrity:" not in caplog.text
