"""Errors and page timings sent to Sentry, with a stand-in for it on localhost."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import httpx2
import pytest
from appkit import secretmanager, sentry, testing
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from google.api_core.exceptions import NotFound, PermissionDenied

from health import chat, cli, integrity, seed, store, telemetry
from health.api import routes
from health.api.main import create_app
from health.model import Entry, Log, Session, SetLog

from . import fake_bucket
from .conftest import _clear
from .e2e.test_journeys import PAGES
from .factories import (
    achievement,
    block,
    condition,
    diet,
    diet_item,
    exercise,
    goal,
    insight,
    medication,
)
from .fake_sentry import KEY, FakeSentry
from .test_api import login_data
from .test_garmin import ACTIVITY_PAYLOAD, _with_activities

PASSCODE = "test-passcode"

TYPED = "Zqmarker"
LOAD = "473.9137"
ACTIVITY = 739153700146
PRIVATE = (TYPED, LOAD, str(ACTIVITY), "2026-08-17", "2026-08-18", "2026-08-19")

LOG = Log(
    blocks=(block("2026-08-18", exercise(name=TYPED, sets=1), name=TYPED),),
    achievements=(achievement(),),
    goals=(goal(),),
    conditions=(condition(),),
    diet_items=(diet_item(),),
    diet=(diet(),),
    medications=(medication(),),
    insights=(insight(summary=TYPED),),
)


@pytest.fixture
def fake(monkeypatch) -> Iterator[FakeSentry]:
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    fake = FakeSentry()
    yield fake
    fake.close()


@pytest.fixture(autouse=True)
def reset(monkeypatch) -> Iterator[None]:
    """Undo what appkit.sentry and telemetry change in the process."""
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    names = ("health", "appkit", "mcp.server.mcpserver")
    before = {name: list(logging.getLogger(name).handlers) for name in names}
    yield
    for name, handlers in before.items():
        logging.getLogger(name).handlers = handlers
    if sentry._reporter:
        sentry._reporter.client.close(timeout=0)
    sentry._reporter = None


@pytest.fixture
def google(monkeypatch) -> fake_bucket.FakeBucket:
    """The bucket, holding `LOG` and an empty chat."""
    bucket = fake_bucket.install(monkeypatch)
    bucket.put(store.BLOB_NAME, LOG.to_json().encode())
    bucket.put(store.CHAT_BLOB_NAME, b'{"messages": []}')
    return bucket


@pytest.fixture
def deployed(monkeypatch, google, fake) -> FakeSentry:
    """Settings as on Cloud Run."""
    for name, value in {
        "K_SERVICE": "health",
        "GCP_PROJECT": "test-project",
        "STATE_BUCKET": "test-bucket",
        "ENVIRONMENT": "staging",
        "IMAGE_TAG": "v1.2.3",
        "SENTRY_DSN": fake.dsn,
    }.items():
        monkeypatch.setenv(name, value)
    # Or its button's secret would be looked up.
    monkeypatch.setattr("health.api.deps.google.available", lambda: False)
    _clear()
    return fake


@pytest.fixture
def logs(monkeypatch) -> Iterator[Callable[[], str]]:
    """What reaches Cloud Logging at INFO and above, as text."""
    written = io.StringIO()
    handler = logging.StreamHandler(written)
    handler.setFormatter(telemetry._CloudFormatter())
    level = logging.root.level
    logging.root.addHandler(handler)
    logging.root.setLevel(logging.INFO)
    # The test client's own lines.
    monkeypatch.setattr(logging.getLogger("httpx2"), "disabled", True)
    yield written.getvalue
    logging.root.removeHandler(handler)
    logging.root.setLevel(level)


@pytest.fixture
def visitor(deployed) -> Iterator[TestClient]:
    """Signed in to the deployed app."""
    telemetry.send_errors()
    with TestClient(create_app(), base_url="https://testserver") as client:
        assert client.post("/login", data=login_data(client, PASSCODE)).status_code == 200
        yield client


def private_in(text: str) -> set[str]:
    return {private for private in PRIVATE if private in text}


def dates_in(text: str) -> set[str]:
    return set(re.findall(r"\d{4}-\d{2}-\d{2}", text))


def test_a_crashed_page_is_one_event_with_its_route_and_nothing_else_from_the_request(
    deployed, visitor, monkeypatch
):
    def broken(log: Log, *_args: object, **_kwargs: object) -> None:
        raise ValueError(f"can't show {log.blocks[0].name}")

    monkeypatch.setattr("health.store.load_chat", lambda: broken(LOG))
    answer = visitor.get(
        "/chat?q=query-value",
        headers={"User-Agent": "agent-value", "X-Forwarded-For": "203.0.113.9"},
    )
    assert answer.status_code == 500
    sentry.flush()
    assert len(deployed.events()) == 1
    (event,) = deployed.events()
    assert event["tags"] == {"service": "health", "cloud": "gcp"}
    assert event["release"] == "health@v1.2.3"
    assert event["environment"] == "staging"
    assert event["transaction"] == "GET /chat"
    crash = event["exception"]["values"][-1]
    assert crash["type"] == "ValueError"
    assert crash["stacktrace"]["frames"][-1]["function"].endswith("broken")
    cookies = list(visitor.cookies.values())
    assert cookies
    private = [TYPED, "query-value", "agent-value", "203.0.113.9", *cookies]
    assert [value for value in private if value in deployed.raw()] == []


def test_a_page_is_timed_by_its_route_with_nothing_from_the_request_or_the_log(
    deployed, google, visitor
):
    log = replace(LOG, goals=(goal(id=TYPED, title=TYPED, target_date="2026-08-17"),))
    google.put(store.BLOB_NAME, log.to_json().encode())
    visitor.cookies.set("marked", "cookie-value")
    answer = visitor.get(
        f"/goals/{TYPED}/edit?q=query-value",
        headers={"User-Agent": "agent-value", "X-Forwarded-For": "203.0.113.9"},
    )
    assert answer.status_code == 200
    assert TYPED in answer.text
    sentry.flush()
    (timing,) = [t for t in deployed.timings() if t["transaction"] == "GET /goals/{goal_id}/edit"]
    assert timing["tags"] == {"service": "health", "cloud": "gcp"}
    assert timing["contexts"]["trace"]["data"] == {"http.response.status_code": 200}
    assert timing["timestamp"] > timing["start_timestamp"]
    cookies = list(visitor.cookies.values())
    assert "cookie-value" in cookies
    private = [*PRIVATE, "query-value", "agent-value", "203.0.113.9", *cookies]
    assert [value for value in private if value in deployed.raw()] == []


def test_probes_icons_and_the_sign_in_callbacks_are_not_timed(deployed, visitor):
    sentry.flush()
    before = len(deployed.timings())
    for path in (
        "/health",
        "/healthz",
        "/ready",
        "/readyz",
        "/favicon.ico",
        "/icons/icon-192.png",
        "/manifest.json",
        "/login/google/callback?code=code-value",
        "/login/microsoft/callback?code=code-value",
        "/no-such-page",
    ):
        visitor.get(path, follow_redirects=False)
    visitor.get("/strength")
    sentry.flush()
    assert [timing["transaction"] for timing in deployed.timings()[before:]] == ["GET /strength"]


def test_the_failover_workers_check_is_not_timed(deployed, visitor):
    visitor.get("/takeover")
    sentry.flush()
    assert "GET /takeover" not in [timing["transaction"] for timing in deployed.timings()]


def call_tool(client: TestClient, tool: str, **arguments: object) -> dict[str, Any]:
    answer: dict[str, Any] = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers={"Accept": "application/json", "Authorization": "Bearer test-mcp-token"},
    ).json()
    return answer


def test_a_crashed_mcp_tool_is_one_event_without_its_arguments_or_the_exceptions_text(
    deployed, visitor, monkeypatch
):
    def broken(*_args: object, **_kwargs: object) -> None:
        raise ValueError(f"can't read {TYPED}")

    monkeypatch.setenv("MCP_TOKEN", "test-mcp-token")
    monkeypatch.setattr("health.store.load", broken)
    answer = call_tool(visitor, "exercise_history", exercise="Argmarker")
    assert answer["result"]["isError"] is True
    sentry.flush()
    assert len(deployed.events()) == 1
    (event,) = deployed.events()
    assert event["logentry"] == {"message": "Tool %r raised an unexpected exception"}
    crash = event["exception"]["values"][0]
    assert crash["type"] == "ValueError"
    assert crash["stacktrace"]["frames"][-1]["function"].endswith("broken")
    private = [TYPED, "Argmarker", "test-mcp-token"]
    assert [value for value in private if value in deployed.raw()] == []


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("exercise_history", {"exercise": TYPED + " unknown"}),
        ("training_summary", {"days": "many"}),
        ("no_such_tool", {}),
    ],
    ids=["unknown exercise", "invalid", "unknown tool"],
)
def test_what_a_caller_gets_wrong_at_mcp_makes_no_event(
    deployed, visitor, monkeypatch, logs, tool, arguments
):
    monkeypatch.setenv("MCP_TOKEN", "test-mcp-token")
    answer = call_tool(visitor, tool, **arguments)
    assert "error" in answer or answer["result"]["isError"] is True
    sentry.flush()
    assert deployed.events() == []
    assert private_in(logs()) == set()


def test_a_dsn_that_cant_be_read_costs_one_warning_naming_only_the_reason(
    deployed, monkeypatch, caplog
):
    def refuse(_name: str, _project: str) -> str:
        raise PermissionDenied(f"refused {deployed.dsn}")

    monkeypatch.delenv("SENTRY_DSN")
    monkeypatch.setattr(secretmanager, "_access", refuse)
    telemetry.send_errors()
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("WARNING", "Sentry is off: PermissionDenied")
    ]
    with TestClient(create_app(), base_url="https://testserver") as client:
        assert client.get("/ready").status_code == 200
        assert client.post("/login", data=login_data(client, PASSCODE)).status_code == 200
        assert client.get("/strength").status_code == 200


@pytest.mark.parametrize(
    "env",
    [{}, {"CONTAINER_APP_NAME": "ca-health-dev", "LOG_CONTAINER_URL": "https://azure.test/log"}],
    ids=["a laptop", "the standby"],
)
def test_only_cloud_run_sends_or_reads_the_stored_dsn(deployed, monkeypatch, env):
    for name in ("K_SERVICE", "STATE_BUCKET"):
        monkeypatch.delenv(name)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _clear()
    reads: list[str] = []
    monkeypatch.setattr(telemetry, "optional_secret", reads.append)
    telemetry.send_errors()
    assert reads == []
    assert sentry._reporter is None


@pytest.mark.parametrize(
    ("dsn", "warnings"),
    [
        ("", []),
        (f"not a dsn {KEY}", ["Sentry is off: BadDsn"]),
        (f"http://{KEY}@127.0.0.1:1/42", []),
    ],
    ids=["none", "bad", "down"],
)
def test_pages_work_without_a_usable_sentry_and_the_dsn_is_never_logged(
    deployed, google, monkeypatch, caplog, dsn, warnings
):
    google.put(store.BLOB_NAME, seed.sample_log().to_json().encode())

    def no_version(_name: str, _project: str) -> str:
        raise NotFound("no version")

    monkeypatch.setattr(secretmanager, "_access", no_version)
    monkeypatch.setenv("SENTRY_DSN", dsn)
    _clear()
    telemetry.send_errors()
    with TestClient(create_app(), base_url="https://testserver") as client:
        assert client.get("/ready").status_code == 200
        assert client.post("/login", data=login_data(client, PASSCODE)).status_code == 200
        logging.getLogger("health").error("for Sentry")
        for page in PAGES:
            assert client.get(page).status_code == 200, page
        assert client.post("/goals", data={"title": "Row 5k"}).status_code == 200
    about_sentry = [r.getMessage() for r in caplog.records if "Sentry is" in r.getMessage()]
    assert about_sentry == warnings
    assert KEY not in caplog.text


def test_importing_the_app_sends_nothing(fake):
    code = """
import logging
from appkit import sentry
import health.api.main
logging.getLogger("health").error("imported")
sentry.flush()
"""
    env = {"K_SERVICE": "health", "SENTRY_DSN": fake.dsn}
    subprocess.run([sys.executable, "-c", code], env={**os.environ, **env}, check=True)
    assert fake.events() == []


@pytest.fixture
def slow() -> Iterator[Callable[[float], FakeSentry]]:
    """Starts a stand-in that takes so many seconds to answer."""
    started: list[FakeSentry] = []

    def start(seconds: float) -> FakeSentry:
        started.append(FakeSentry(seconds))
        return started[-1]

    yield start
    for fake in started:
        fake.close()


def served(tmp_path: Path, dsn: str) -> tuple[list[dict[str, str]], float]:
    """Serve as Cloud Run does, open a page that breaks, and stop it with SIGTERM.

    Returns what it logged, and how many seconds it took to stop.
    """
    port, output = testing.free_port(), tmp_path / "output"
    env = {
        # With no STATE_BUCKET, every read of the log raises.
        "K_SERVICE": "health",
        "REQUIRE_PASSCODE": "false",
        "SENTRY_DSN": dsn,
        "NO_PROXY": "127.0.0.1",
    }
    with output.open("w") as out:
        process = subprocess.Popen(
            [testing.console_script("health"), "serve", "--port", str(port)],
            env={**os.environ, **env},
            stdout=out,
            stderr=subprocess.STDOUT,
        )
        try:
            until = time.monotonic() + 30
            # trust_env: never through a proxy.
            with httpx2.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
                while True:
                    try:
                        assert client.get("/strength").status_code == 500
                        break
                    except httpx2.TransportError:
                        if time.monotonic() > until or process.poll() is not None:
                            pytest.fail(f"it never answered: {output.read_text()}")
                        time.sleep(0.05)
            stopping = time.monotonic()
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=30) == 0, output.read_text()
            seconds = time.monotonic() - stopping
        finally:
            process.kill()
            process.wait()
    return [json.loads(line) for line in output.read_text().splitlines()], seconds


def test_what_is_still_being_sent_arrives_when_cloud_run_stops_the_app(tmp_path, slow):
    fake = slow(1)
    served(tmp_path, fake.dsn)
    assert [event["transaction"] for event in fake.events()] == ["GET /strength"]


def test_a_sentry_that_hangs_holds_up_stopping_only_for_the_one_flush(tmp_path, slow):
    _, seconds = served(tmp_path, slow(20).dsn)
    # The SDK times its flush by the wall clock, which WSL can set back a second or more.
    assert seconds < telemetry.FLUSH_SECONDS + 5


def test_a_dead_sentry_adds_no_error_to_the_logs_and_the_dsn_stays_out_of_them(tmp_path):
    lines, _ = served(tmp_path, f"http://{KEY}@127.0.0.1:{testing.free_port()}/42")
    assert [line["logger"] for line in lines if line["severity"] not in ("INFO", "WARNING")] == [
        "appkit.headers"
    ]
    assert KEY not in json.dumps(lines)


def test_a_line_logged_as_the_app_fails_to_start_is_sent(deployed, slow, monkeypatch):
    fake = slow(0.5)
    monkeypatch.setenv("SENTRY_DSN", fake.dsn)
    _clear()
    telemetry.send_errors()
    monkeypatch.delenv("APP_PASSCODE")
    monkeypatch.setenv("GCP_PROJECT", "")
    _clear()
    logging.getLogger("health").error("starting")
    with pytest.raises(RuntimeError, match="APP-PASSCODE"), TestClient(create_app()):
        pass
    assert [event["logentry"]["message"] for event in fake.events()] == ["starting"]


# --- what the log holds stays out of both --------------------------------------


def _writes() -> list[tuple[str, dict[str, str]]]:
    """A form for each route that writes, with something recognisable in every box."""
    on, name, note = {"date": "2026-08-17"}, {"name": TYPED}, {"note": TYPED}
    started, title = {"started": "2026-08-17"}, {"title": TYPED}
    extra = {"name": f"{TYPED} curl", "slot": TYPED, "reps_0": "10", "weight_0": LOAD, **on}
    food = {**name, **note, "amount": TYPED, "since": "2026-08-17"}
    medicine = {**name, **note, **started, "dose": TYPED, "frequency": TYPED}
    return [
        (
            "/session/A/0",
            {**on, "reps_0_0": "10", "weight_0_0": LOAD, "note_0": TYPED, "height_0": "5"},
        ),
        ("/session/A/extra", {**extra, **note}),
        ("/session/A/remove", {**on, **name}),
        ("/session/A/extra", {**extra, **on, "name": f"{TYPED} row"}),
        ("/sessions/remove", {**on, "day": "A", "block": "2026-08-18", "name": f"{TYPED} row"}),
        ("/block/edit", {"started": "2026-08-18", "weeks": "9", "name_A_0": TYPED}),
        ("/block", {"started": "2026-08-19", **name, "name_A_0": TYPED}),
        ("/achievements", {**on, **title, **note}),
        ("/achievements/ach1", {**on, **title, **note}),
        ("/achievements/ach1/delete", {}),
        ("/goals", {**title, **note, "target_date": "2026-08-17"}),
        ("/goals/goal1", {**title, **note, "target_date": "2026-08-17"}),
        ("/goals/goal1/achieve", {}),
        ("/goals/goal1/delete", {}),
        ("/conditions", {"body_part": TYPED, **started, **note}),
        ("/conditions/cond1", {"body_part": TYPED, **started, **note}),
        ("/conditions/cond1/resolve", {}),
        ("/conditions/cond1/delete", {}),
        ("/diet", food),
        ("/diet/item1", food),
        ("/diet/item1/stop", {}),
        ("/diet/item1/resume", {}),
        ("/diet/item1/delete", {}),
        ("/diet/description/diet1/delete", {}),
        ("/medications", medicine),
        ("/medications/med1", medicine),
        ("/medications/med1/stop", {}),
        ("/medications/med1/delete", {}),
        ("/insights/ai", {}),
        ("/insights/ai/ins1/delete", {}),
        ("/chat", {"message": TYPED}),
        ("/garmin/sync", {}),
        ("/chat/clear", {}),
    ]


@pytest.fixture
def outside(monkeypatch) -> None:
    """Gemini and Garmin, answering with something recognisable."""
    reply = (chat.Message(role="assistant", content=TYPED, at="2026-08-17T09:00:00"),)
    monkeypatch.setattr("health.chat.send", lambda *_args: reply)
    monkeypatch.setattr(
        "health.insights.generate_insight", lambda _log: insight(id="new", summary=TYPED)
    )
    refused = RuntimeError(f"no such activity: {ACTIVITY}")
    client = _with_activities(
        {**ACTIVITY_PAYLOAD, "activityId": ACTIVITY},
        details_by_activity={str(ACTIVITY): refused},
    )
    monkeypatch.setattr("garminconnect.Garmin", client)
    monkeypatch.setenv("GARMIN_EMAIL", f"{TYPED}@example.com")
    monkeypatch.setenv("GARMIN_PASSWORD", TYPED)


def test_a_save_logs_nothing_typed_or_stored_and_sends_nothing(
    deployed, visitor, google, outside, logs, monkeypatch
):
    monkeypatch.setattr("health.api.routes._today", lambda: date(2026, 9, 20))
    for action, form in _writes():
        answer = visitor.post(action, data=form, headers={"accept": "text/html"})
        assert answer.status_code == 200, action
    saved = b"".join(content for _, content in google.versions).decode()
    assert private_in(saved) == set(PRIVATE)
    sentry.flush()
    assert deployed.events() == []
    for line in (
        "recorded a planned exercise",
        "recorded an extra exercise",
        "started a new block",
        "could not fetch heart rate for an activity",
    ):
        assert line in logs()
    assert private_in(logs()) == set()
    assert dates_in(logs()) == set()


def test_a_crashed_save_keeps_what_was_typed_out_of_both(
    deployed, visitor, outside, logs, monkeypatch
):
    monkeypatch.setattr("health.api.routes._today", lambda: date(2026, 9, 20))
    monkeypatch.setattr(sentry, "_PER_WINDOW", 1000)

    def crash(log: Log, *_args: object, **_kwargs: object) -> None:
        raise ValueError(log.to_json() if isinstance(log, Log) else log)

    save, save_chat, update_chat = store.save, store.save_chat, store.update_chat
    for action, form in _writes():
        for name in ("save", "save_chat", "update_chat"):
            monkeypatch.setattr(store, name, crash)
        visitor.post(action, data=form, headers={"accept": "text/html"})
        monkeypatch.setattr(store, "save", save)
        monkeypatch.setattr(store, "save_chat", save_chat)
        monkeypatch.setattr(store, "update_chat", update_chat)
        assert visitor.post(action, data=form).status_code < 500, action
    sentry.flush()
    posts = {
        f"POST {r.path}"
        for r in routes.router.routes
        if isinstance(r, APIRoute) and "POST" in (r.methods or ())
    }
    assert posts - {"POST /logout"} - {e["transaction"] for e in deployed.events()} == set()
    assert posts - {"POST /logout"} - {t["transaction"] for t in deployed.timings()} == set()
    assert private_in(deployed.raw()) == set()
    assert private_in(logs()) == set()


def test_a_refused_save_logs_which_lists_are_wrong_and_tells_only_the_person_more(
    deployed, visitor, logs, monkeypatch
):
    """A problem names the session's date and day, or the repeated id."""
    impossible = Entry(slot=TYPED, exercise=TYPED, sets=(SetLog(reps=-1, weight=1),))
    broken = Log(
        blocks=(*LOG.blocks, *LOG.blocks),
        sessions=(
            Session(date="2026-08-17", block="2026-08-18", day=TYPED, entries=(impossible,)),
        ),
    )
    answers = iter([[], integrity.check(broken)])
    monkeypatch.setattr("health.store.integrity.check", lambda _log: next(answers))
    answer = visitor.post("/goals", data={"title": TYPED})
    assert answer.status_code == 422
    assert "date 2026-08-17" in answer.json()["detail"]
    assert "write refused: 2 problem(s) in blocks, sessions" in logs()
    assert private_in(logs()) == set()
    sentry.flush()
    (event,) = deployed.events()
    assert event["logentry"] == {"message": "write refused: %s"}
    assert private_in(deployed.raw()) == set()


@pytest.fixture
def unreadable(google) -> None:
    """A stored log with a name where a number goes, which the error quotes."""
    damaged = json.loads(LOG.to_json())
    damaged["blocks"][0]["weeks"] = TYPED
    google.put(store.BLOB_NAME, json.dumps(damaged).encode())


def test_an_unreadable_log_puts_nothing_it_holds_in_an_event_or_the_logs(
    deployed, visitor, unreadable, logs, monkeypatch
):
    monkeypatch.setenv("MCP_TOKEN", "test-mcp-token")
    assert visitor.get("/ready").status_code == 503
    assert visitor.get("/strength").status_code == 500
    assert visitor.post("/goals", data={"title": TYPED}).status_code == 500
    assert call_tool(visitor, "training_plan")["result"]["isError"] is True
    sentry.flush()
    assert [event.get("transaction") for event in deployed.events()] == [
        "GET /strength",
        "POST /goals",
        None,
    ]
    assert "readiness check failed: the log doesn't parse (ValueError)" in logs()
    assert private_in(deployed.raw()) == set()
    assert private_in(logs()) == set()


def test_gemini_or_garmin_failing_puts_nothing_from_its_answer_in_an_event_or_the_logs(
    deployed, visitor, outside, logs, monkeypatch
):
    def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(f"{TYPED} {ACTIVITY}")

    monkeypatch.setattr("health.chat.send", fail)
    monkeypatch.setattr("garminconnect.Garmin.login", fail)
    assert visitor.post("/chat", data={"message": TYPED}).status_code == 502
    assert visitor.post("/garmin/sync").status_code == 502
    sentry.flush()
    assert [event["logentry"] for event in deployed.events()] == [{"message": "chat reply failed"}]
    assert "manual garmin sync failed" in logs()
    assert private_in(deployed.raw()) == set()
    assert private_in(logs()) == set()


def test_days_garmin_wont_give_are_logged_without_their_dates(
    deployed, visitor, outside, logs, monkeypatch
):
    def refuse(_client: object, *asked: object, **_kwargs: object) -> None:
        raise ConnectionError(f"/wellness/{asked}")

    daily = ("user_summary", "sleep_data", "hrv_data", "stress_data", "training_readiness")
    others = ("daily_weigh_ins", "training_status", "lactate_threshold")
    for reading in (*daily, *others):
        monkeypatch.setattr(f"tests.test_garmin._FakeGarmin.get_{reading}", refuse)
    assert visitor.post("/garmin/sync").status_code == 200
    assert logs().count(" for a day") == 8 * len(daily) + 8 + 2
    assert dates_in(logs()) == set()


# --- the jobs ------------------------------------------------------------------


def run_job(dsn: str, *args: str, **env: str) -> tuple[int, str, float]:
    """Run the command as its Cloud Run job does: its exit code, output and seconds."""
    # With no STATE_BUCKET, every read of the log raises.
    job = {"CLOUD_RUN_JOB": "health-job", "SENTRY_DSN": dsn, "NO_PROXY": "127.0.0.1"}
    started = time.monotonic()
    done = subprocess.run(
        [testing.console_script("health"), *args],
        env={**os.environ, **job, **env},
        capture_output=True,
        text=True,
        timeout=60,
    )
    return done.returncode, done.stdout + done.stderr, time.monotonic() - started


def terraforms_jobs() -> dict[str, list[str]]:
    """Each Cloud Run job's command line, by its subcommand."""
    found = {}
    for file in (Path(__file__).parents[1] / "terraform").glob("main.cloud-run-job.*.tf"):
        for args in re.findall(r"^ +args += (\[.+\])$", file.read_text(), re.M):
            command = json.loads(args)
            found[command[0]] = command
    return found


def test_every_job_terraform_runs_sends_its_errors():
    assert sorted(terraforms_jobs()) == sorted(cli.JOBS)


@pytest.mark.parametrize(
    ("job", "kind"),
    [
        ("insight", "RuntimeError"),
        ("garmin-sync", "RuntimeError"),
        ("backup", None),
        ("replicate", None),
        ("failback", None),
    ],
)
def test_a_job_that_fails_sends_one_event_with_its_name_before_it_exits(slow, job, kind):
    """The first two crash; the others log an error and exit 1."""
    fake = slow(1)
    code, output, _ = run_job(fake.dsn, *terraforms_jobs()[job])
    assert code == 1, output
    (event,) = fake.events()
    assert event["tags"] == {"service": "health", "cloud": "gcp", "job": job}
    if kind:
        assert event["exception"]["values"][-1]["type"] == kind
    else:
        assert "exception" not in event


@pytest.mark.parametrize(
    "args",
    [
        ("selfcheck",),
        ("show",),
        ("seed",),
        ("import", "no-such.xlsx"),
        ("restore", "no-such.json.age"),
    ],
    ids=lambda args: args[0],
)
def test_any_other_command_sends_nothing_however_it_fails(fake, args):
    # `seed` and `restore` refuse a bucket, and no credentials can read it.
    code, _, _ = run_job(fake.dsn, *args, STATE_BUCKET="test-bucket", GCE_METADATA_HOST="127.0.0.1")
    assert code != 0
    assert fake.bodies == []


def test_a_sentry_that_hangs_costs_a_failing_job_only_the_flush(slow):
    code, output, seconds = run_job(slow(20).dsn, "backup")
    assert code == 1
    assert "backup: not configured" in output
    assert seconds < 5 + 5


@pytest.mark.parametrize("dsn", ["", f"not a dsn {KEY}", f"http://{KEY}@127.0.0.1:1/42"])
def test_a_job_fails_as_before_without_a_usable_sentry(dsn):
    code, output, _ = run_job(dsn, "backup")
    assert code == 1
    assert "backup: not configured" in output
    assert KEY not in output
