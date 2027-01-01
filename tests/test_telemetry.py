"""Logs as Cloud Logging reads them: one JSON object per line on stdout."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import traceback

import pytest

from health import settings as settings_module
from health import telemetry


@pytest.fixture
def configure(monkeypatch):
    """`telemetry.configure` against a bare root logger, as a real process starts with.

    pytest adds its own handlers just before the test body, so they are removed here, inside it.
    """

    def run() -> None:
        monkeypatch.setattr(logging.root, "handlers", [])
        monkeypatch.setattr(logging.root, "level", logging.root.level)
        monkeypatch.setattr(sys, "excepthook", sys.excepthook)
        telemetry.configure()

    return run


def _lines(capsys) -> list[dict]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


@pytest.mark.parametrize("marker", ["K_SERVICE", "CLOUD_RUN_JOB"])
def test_on_cloud_run_a_line_carries_severity_message_and_logger(
    configure, monkeypatch, capsys, marker
):
    monkeypatch.setenv(marker, "health")
    configure()
    logging.getLogger("health.store").warning("log changed under us, %s", "retrying")
    assert _lines(capsys) == [
        {
            "severity": "WARNING",
            "message": "log changed under us, retrying",
            "logger": "health.store",
        }
    ]


def test_a_traceback_stays_in_the_one_entry(configure, monkeypatch, capsys):
    monkeypatch.setenv("K_SERVICE", "health")
    configure()
    try:
        raise ValueError("boom")
    except ValueError:
        logging.getLogger("health").exception("save failed\nbadly")
    (entry,) = _lines(capsys)
    assert entry["severity"] == "ERROR"
    assert entry["message"].startswith("save failed\nbadly\nTraceback")
    assert entry["message"].endswith("\nValueError")


@pytest.mark.parametrize("explicit", [True, False])
def test_a_chained_traceback_is_laid_out_as_python_prints_it(
    configure, monkeypatch, capsys, explicit
):
    """gcp-observability names an error by the exception after the last `Traceback` line."""
    monkeypatch.setenv("K_SERVICE", "health")
    configure()
    try:
        try:
            raise KeyError
        except KeyError as exc:
            if explicit:
                raise RuntimeError from exc
            raise RuntimeError  # noqa: B904
    except RuntimeError as exc:
        printed = "".join(traceback.format_exception(exc)).rstrip("\n")
        logging.getLogger("health").exception("sync failed")
    (entry,) = _lines(capsys)
    assert entry["message"] == f"sync failed\n{printed}"


def test_a_groups_members_come_after_it_indented(configure, monkeypatch, capsys):
    """Unindented, the last of them would read as what failed."""
    monkeypatch.setenv("K_SERVICE", "health")
    configure()
    try:
        _raise_private()
    except ExceptionGroup:
        logging.getLogger("health").exception("sync failed")
    lines = _lines(capsys)[0]["message"].splitlines()
    unindented = [line for line in lines if line and not line.startswith(" ")]
    assert unindented == [
        "sync failed",
        "Traceback (most recent call last):",
        "ExceptionGroup",
    ]


def _raise_private() -> None:
    """An exception with a cause and a group, each with a message that quotes the log."""
    private = "Zq" + "marker"
    try:
        try:
            int(private)
        except ValueError as exc:
            raise KeyError(private) from exc
    except KeyError as exc:
        raise ExceptionGroup(private, [exc, OSError(private)]) from None


@pytest.mark.parametrize("marker", ["K_SERVICE", "CONTAINER_APP_NAME"])
def test_in_a_cloud_a_traceback_has_each_exceptions_type_and_lines_but_not_its_message(
    configure, monkeypatch, capsys, marker
):
    monkeypatch.setenv(marker, "health")
    configure()
    try:
        _raise_private()
    except ExceptionGroup:
        logging.getLogger("health").exception("sync failed")
    out = capsys.readouterr().out
    assert "Zqmarker" not in out
    for shown in ("ValueError", "KeyError", "OSError", "ExceptionGroup", "in _raise_private"):
        assert shown in out


def test_on_a_laptop_a_traceback_keeps_its_messages(configure, capsys):
    configure()
    try:
        raise ValueError("boom")
    except ValueError:
        logging.getLogger("health").exception("save failed")
    assert "ValueError: boom" in capsys.readouterr().out


@pytest.mark.parametrize("marker", ["CLOUD_RUN_JOB", "CONTAINER_APP_NAME"])
def test_what_ends_a_process_in_a_cloud_is_logged_without_its_message(marker):
    code = """
from health import telemetry
telemetry.configure()
value = "Zq" + "marker"
raise ValueError(value)
"""
    env = {**os.environ, marker: "health"}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert done.returncode == 1
    assert "ValueError" in done.stdout
    assert "Zqmarker" not in done.stdout + done.stderr


def test_garmins_library_logs_nothing_as_its_lines_name_days_and_activities(configure, capsys):
    configure()
    logging.getLogger("garminconnect.api._common").error("failed for path '/2026-08-17'")
    assert capsys.readouterr().out == ""


def test_appkit_lines_are_logged_too(configure, monkeypatch, capsys):
    """The selfcheck and backup report through appkit's loggers."""
    monkeypatch.setenv("CLOUD_RUN_JOB", "health-backup")
    configure()
    logging.getLogger("appkit.backup").info("backup: ok")
    assert _lines(capsys)[0]["logger"] == "appkit.backup"


def test_off_cloud_run_a_line_is_plain_text(configure, capsys):
    configure()
    logging.getLogger("health").info("seeded")
    out = capsys.readouterr().out
    assert "INFO" in out
    assert "health seeded" in out
    assert not out.startswith("{")


def test_the_level_comes_from_log_level(configure, monkeypatch, capsys):
    monkeypatch.setenv("LOG_LEVEL", "error")
    settings_module.settings.cache_clear()
    configure()
    logging.getLogger("health").warning("quiet")
    assert capsys.readouterr().out == ""


def test_the_chatty_loggers_are_quietened(configure, monkeypatch):
    """They say nothing about a session."""
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    settings_module.settings.cache_clear()
    configure()
    for name in ("httpx", "httpcore", "google.auth", "urllib3", "azure"):
        assert logging.getLogger(name).level == logging.WARNING


def test_a_process_that_only_imports_the_app_logs_as_json(tmp_path):
    """`--reload` serves from a child that never runs `main()`."""
    code = (
        "import logging, health.api.main;"
        "logging.getLogger('health').info('from the app');"
        "logging.getLogger('uvicorn.error').info('from the server')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "K_SERVICE": "health", "LOG_LEVEL": "INFO"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=True,
    )
    lines = [json.loads(line) for line in result.stdout.splitlines()]
    assert [line["message"] for line in lines] == ["from the app", "from the server"]
