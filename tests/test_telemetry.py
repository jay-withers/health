"""Logs as Cloud Logging reads them: one JSON object per line on stdout."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys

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
    assert "ValueError: boom" in entry["message"]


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
