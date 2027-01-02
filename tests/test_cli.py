"""The single entrypoint: with no Terraform `command`, a broken subcommand is an outage."""

from __future__ import annotations

import logging
import signal
from datetime import date
from typing import Any

import pytest

from health import store, telemetry
from health.cli import _terminate, main
from health.model import Insight, Log

from .factories import block, garmin_activity, garmin_day, garmin_fitness, insight


def test_serve_runs_the_app_with_the_access_log_off(monkeypatch):
    """Access logs are noise, and the probes would dominate them."""
    import uvicorn

    calls: list[tuple] = []
    monkeypatch.setattr(uvicorn, "run", lambda target, **kwargs: calls.append((target, kwargs)))

    assert main(["serve", "--port", "9000"]) == 0

    target, kwargs = calls[0]
    # The import string rather than an app object: `--reload` cannot work
    # against one already constructed.
    assert target == "health.api.main:serving"
    assert kwargs["factory"] is True
    assert kwargs["port"] == 9000
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["access_log"] is False
    # uvicorn's own handlers would bypass the JSON ones.
    assert kwargs["log_config"] is None


def test_a_slow_request_leaves_time_to_flush_before_cloud_run_kills_the_app(monkeypatch):
    import uvicorn
    from fastapi.testclient import TestClient

    from health.api import main as api

    started: dict[str, Any] = {}
    flushed: list[int] = []
    monkeypatch.setenv("K_SERVICE", "health")
    monkeypatch.setattr(uvicorn, "run", lambda _target, **kwargs: started.update(kwargs))
    monkeypatch.setattr(api, "flush", flushed.append)
    main(["serve"])
    with TestClient(api.create_app()):
        assert flushed == []
    assert flushed == [3000]
    assert started["timeout_graceful_shutdown"] == 6


def test_off_cloud_run_open_requests_get_as_long_as_the_host_gives_them(monkeypatch):
    """Azure allows the standby 30 seconds, which a save retrying its storage can need."""
    import uvicorn

    started: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda _target, **kwargs: started.update(kwargs))
    main(["serve"])
    assert started["timeout_graceful_shutdown"] is None


def test_show_prints_the_document_as_the_bucket_holds_it(capsys):
    """`health show` is the operator's read of the real log, so it must be the real shape."""
    original = Log(blocks=(block(),))
    store.save(original)

    assert main(["show"]) == 0
    assert Log.from_json(capsys.readouterr().out) == original


def test_import_dates_the_block_today_by_default(monkeypatch):
    imported: list[dict] = []

    def fake_import(path, started, name):
        imported.append({"path": path, "started": started, "name": name})
        return block(started.isoformat())

    monkeypatch.setattr("health.importer.import_workbook", fake_import)

    assert main(["import", "Gym_3.xlsx"]) == 0
    assert imported[0]["path"] == "Gym_3.xlsx"
    assert imported[0]["started"] == date.today()


def test_import_takes_a_start_date_and_a_name(monkeypatch):
    """A block is nearly always imported after its first session, not before it."""
    monkeypatch.setattr(
        "health.importer.import_workbook",
        lambda path, started, name: block(started.isoformat()),
    )

    assert main(["import", "Gym_3.xlsx", "--started", "2026-09-01", "--name", "Block 3"]) == 0

    log, _generation = store.load()
    assert log.current_block is not None
    assert log.current_block.id == "2026-09-01"


def test_import_adds_a_block_rather_than_replacing_the_log(monkeypatch):
    """It goes through `store.update`, so an import cannot drop the sessions."""
    store.save(Log(blocks=(block("2026-07-01"),)))
    monkeypatch.setattr(
        "health.importer.import_workbook",
        lambda path, started, name: block("2026-09-01"),
    )

    main(["import", "Gym_3.xlsx"])

    log, _generation = store.load()
    assert [b.id for b in log.blocks] == ["2026-07-01", "2026-09-01"]


def test_no_command_logs_a_blocks_name_or_the_date_of_anything(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(
        "health.importer.import_workbook",
        lambda path, started, name: block("2026-09-01", name=name),
    )
    monkeypatch.setattr("health.insights.generate_insight", lambda log: insight())
    monkeypatch.setattr("health.mailer.send_insight", lambda _insight: None)
    main(["import", "Gym_3.xlsx", "--name", "Zqmarker"])
    main(["insight", "--email"])
    assert [r.getMessage() for r in caplog.records if r.name == "health"] == [
        "imported a block; 1 now recorded",
        "recorded an insight",
        "emailed an insight",
    ]


def test_insight_records_what_generate_insight_returns(monkeypatch):
    generated = insight(id="i1", week_of="2026-09-15")
    monkeypatch.setattr("health.insights.generate_insight", lambda log: generated)

    assert main(["insight"]) == 0

    log, _generation = store.load()
    assert log.insights == (generated,)


def test_insight_does_not_email_unless_asked(monkeypatch):
    sent: list[Insight] = []
    monkeypatch.setattr("health.insights.generate_insight", lambda log: insight())
    monkeypatch.setattr("health.mailer.send_insight", sent.append)

    assert main(["insight"]) == 0

    assert sent == []


def test_insight_email_sends_what_was_recorded(monkeypatch):
    generated = insight(id="i1")
    sent: list[Insight] = []
    monkeypatch.setattr("health.insights.generate_insight", lambda log: generated)
    monkeypatch.setattr("health.mailer.send_insight", sent.append)

    assert main(["insight", "--email"]) == 0

    assert sent == [generated]


def test_insight_is_kept_when_the_email_fails(monkeypatch):
    """The log is the product; a failed send fails the run but loses nothing."""
    generated = insight(id="i1")
    monkeypatch.setattr("health.insights.generate_insight", lambda log: generated)

    def _fail(_insight):
        raise RuntimeError("resend is down")

    monkeypatch.setattr("health.mailer.send_insight", _fail)

    with pytest.raises(RuntimeError, match="resend is down"):
        main(["insight", "--email"])

    log, _generation = store.load()
    assert log.insights == (generated,)


def test_garmin_sync_records_what_sync_garmin_returns(monkeypatch):
    # Today: the sync drops anything past the retention window.
    today = date.today().isoformat()
    activity = garmin_activity(id="a1", date=today)
    day = garmin_day(date=today)
    fitness = garmin_fitness(date=today)
    monkeypatch.setattr(
        "health.garmin.sync_garmin", lambda days=None: ([activity], [day], [fitness], "1986-03-14")
    )

    assert main(["garmin-sync"]) == 0

    log, _generation = store.load()
    assert log.garmin_activities == (activity,)
    assert log.garmin_days == (day,)
    assert log.garmin_fitness == (fitness,)
    assert log.birth_date == "1986-03-14"


def test_garmin_sync_days_flag_is_passed_through_for_a_one_off_backfill(monkeypatch):
    seen_days: list[int | None] = []

    def fake_sync_garmin(days=None):
        seen_days.append(days)
        return [], [], [], ""

    monkeypatch.setattr("health.garmin.sync_garmin", fake_sync_garmin)

    assert main(["garmin-sync", "--days", "30"]) == 0

    assert seen_days == [30]


def test_a_missing_subcommand_is_refused(capsys):
    """`args` on the Cloud Run service is what picks one; an empty one must not serve."""
    with pytest.raises(SystemExit):
        main([])


def test_logging_is_configured_before_the_command_runs(monkeypatch):
    calls: list[str] = []

    def show() -> int:
        calls.append("show")
        return 0

    monkeypatch.setattr(telemetry, "configure", lambda: calls.append("logging"))
    monkeypatch.setattr("health.cli._show", show)

    main(["show"])
    assert calls == ["logging", "show"]


def test_sigterm_becomes_an_exception_so_finally_blocks_run(monkeypatch):
    installed: list[tuple] = []
    monkeypatch.setattr(
        signal, "signal", lambda signum, handler: installed.append((signum, handler))
    )

    main(["show"])
    assert installed[0][0] == signal.SIGTERM

    with pytest.raises(SystemExit, match="terminated by signal"):
        _terminate(signal.SIGTERM, None)


def test_a_service_stopped_by_sigterm_exits_cleanly(monkeypatch):
    """Cloud Run stops an idle instance with SIGTERM; a non-zero exit would read as a crash."""
    import uvicorn

    # uvicorn re-raises the signal into the handler `main` installed, once it has shut down.
    monkeypatch.setattr(uvicorn, "run", lambda *_a, **_k: _terminate(signal.SIGTERM, None))

    assert main(["serve"]) == 0


def test_a_job_stopped_by_sigterm_fails(monkeypatch):
    """For a job it means the task timed out or was cancelled."""
    monkeypatch.setattr("health.cli._show", lambda: _terminate(signal.SIGTERM, None))

    with pytest.raises(SystemExit, match="terminated by signal"):
        main(["show"])
