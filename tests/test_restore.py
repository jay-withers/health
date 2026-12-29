"""`health restore`: a downloaded backup becomes the local log, with real age keys."""

from __future__ import annotations

import getpass
import json
import pathlib
import stat

import pyrage
import pytest
from pyrage import x25519

from health import store
from health.cli import main
from health.seed import sample_log

OWNER = x25519.Identity.generate()
DRILL = x25519.Identity.generate()
LOG = sample_log().to_json().encode()
CHAT = json.dumps({"messages": [{"role": "user", "content": "hi", "at": "2026-12-01"}]}).encode()


def _sealed(path: pathlib.Path, raw: bytes) -> str:
    path.write_bytes(pyrage.encrypt(raw, [OWNER.to_public(), DRILL.to_public()]))
    return str(path)


@pytest.fixture
def log_file(tmp_path: pathlib.Path) -> str:
    return _sealed(tmp_path / "gymlog.json.age", LOG)


@pytest.fixture(autouse=True)
def typed_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(getpass, "getpass", lambda *_a, **_k: f"  {OWNER}\n")


def test_the_restored_log_is_byte_for_byte_the_backup(log_file: str) -> None:
    assert main(["restore", log_file]) == 0
    assert store.local_path().read_bytes() == LOG


def test_only_the_owner_can_read_the_restored_log(log_file: str) -> None:
    main(["restore", log_file])
    assert stat.S_IMODE(store.local_path().stat().st_mode) == 0o600


def test_the_chat_comes_back_with_it(log_file: str, tmp_path: pathlib.Path) -> None:
    chat = _sealed(tmp_path / "chat.json.age", CHAT)
    assert main(["restore", log_file, "--chat", chat]) == 0
    assert store.load_raw(store.CHAT_BLOB_NAME) == CHAT


def test_a_wrong_key_writes_nothing(
    log_file: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(getpass, "getpass", lambda *_a, **_k: str(x25519.Identity.generate()))
    assert main(["restore", log_file]) == 1
    assert not store.local_path().exists()
    assert "this key doesn't open" in caplog.text


def test_a_mistyped_key_is_refused_and_never_logged(
    log_file: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(getpass, "getpass", lambda *_a, **_k: "AGE-SECRET-KEY-1NOPE")
    assert main(["restore", log_file]) == 1
    assert "not an age secret key" in caplog.text
    assert "NOPE" not in caplog.text


def test_an_unreadable_log_writes_nothing(tmp_path: pathlib.Path) -> None:
    broken = _sealed(tmp_path / "broken.age", b"not json")
    assert main(["restore", broken]) == 1
    assert not store.local_path().exists()


def test_a_bad_chat_leaves_the_log_unwritten_too(log_file: str, tmp_path: pathlib.Path) -> None:
    chat = _sealed(tmp_path / "chat.json.age", b"not json")
    assert main(["restore", log_file, "--chat", chat]) == 1
    assert not store.local_path().exists()


def test_a_log_breaking_a_rule_is_restored_with_a_warning(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    payload = json.loads(LOG)
    payload["blocks"].append(payload["blocks"][0])
    sealed = _sealed(tmp_path / "gymlog.json.age", json.dumps(payload).encode())
    assert main(["restore", sealed]) == 0
    assert store.local_path().exists()
    assert "is used 2 times" in caplog.text


def test_an_existing_local_log_needs_force(log_file: str) -> None:
    store.local_path().write_text("mine")
    assert main(["restore", log_file]) == 1
    assert store.local_path().read_text() == "mine"
    assert main(["restore", log_file, "--force"]) == 0
    assert store.local_path().read_bytes() == LOG


def test_an_old_chat_never_stays_beside_a_restored_log(log_file: str) -> None:
    store.save_chat(CHAT.decode())
    assert main(["restore", log_file]) == 1
    assert main(["restore", log_file, "--force"]) == 0
    assert store.load_chat() is None


def test_refuses_with_a_bucket_configured(log_file: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from health.settings import settings

    monkeypatch.setenv("STATE_BUCKET", "real-log")
    settings.cache_clear()
    assert main(["restore", log_file]) == 1
    assert not store.local_path().exists()


def test_a_missing_file_is_an_error_not_a_traceback(tmp_path: pathlib.Path) -> None:
    assert main(["restore", str(tmp_path / "nope.age")]) == 1


def test_swapped_files_are_refused(log_file: str, tmp_path: pathlib.Path) -> None:
    """Both parsers forgive missing keys, so a chat would restore as an empty log."""
    chat = _sealed(tmp_path / "chat.json.age", CHAT)
    assert main(["restore", chat]) == 1
    assert main(["restore", log_file, "--chat", log_file]) == 1
    assert not store.local_path().exists()


def test_a_tilde_the_shell_left_alone_still_works(
    log_file: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """zsh doesn't expand the one in `FILE=~/Downloads/...`."""
    monkeypatch.setenv("HOME", str(tmp_path))
    assert main(["restore", "~/gymlog.json.age"]) == 0


def test_a_failed_write_leaves_the_old_log_and_chat(
    log_file: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store.local_path().write_text("mine")
    store.save_chat(CHAT.decode())

    def full(*_args: object) -> int:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(pathlib.Path, "write_bytes", full)
    assert main(["restore", log_file, "--force"]) == 1
    assert store.local_path().read_text() == "mine"
    assert store.load_chat() == CHAT.decode()
    assert "No space left" in caplog.text


def test_later_saves_stay_private(log_file: str) -> None:
    main(["restore", log_file])
    store.update(lambda log: log)
    store.save_chat(CHAT.decode())
    for path in (store.local_path(), store.local_path().with_suffix(".chat.json")):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_field_this_version_would_drop_is_warned_about(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    payload = json.loads(LOG) | {"from_a_newer_release": [1]}
    sealed = _sealed(tmp_path / "gymlog.json.age", json.dumps(payload).encode())
    assert main(["restore", sealed]) == 0
    assert "from_a_newer_release" in caplog.text
