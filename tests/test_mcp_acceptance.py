"""`/mcp` as asked for, driven over HTTP: the gate, the tools, what they say."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from appkit import secretmanager
from fastapi.testclient import TestClient

from health import store
from health.api.main import create_app
from health.model import Log

from .factories import (
    achievement,
    block,
    condition,
    diet,
    diet_item,
    entry,
    exercise,
    garmin_activity,
    garmin_day,
    goal,
    insight,
    medication,
    session,
)

TOKEN = "correct-horse-mcp-token"
RECORD_TOOLS = (
    "training_plan",
    "training_sessions",
    "goals_and_achievements",
    "medical_history",
    "diet",
    "garmin_records",
    "saved_insights",
    "chat_history",
)
TOOLS = {
    "training_summary",
    "exercise_history",
    "list_exercises",
    "activity_and_recovery",
    *RECORD_TOOLS,
}
MARKER = "zzrecord"


def ago(days: int) -> str:
    return (datetime.now(UTC).date() - timedelta(days=days)).isoformat()


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setenv("MCP_TOKEN", TOKEN)


@pytest.fixture
def client():
    with TestClient(create_app(), base_url="https://testserver", follow_redirects=False) as c:
        yield c


def rpc(client, method, params=None, auth=f"Bearer {TOKEN}", **headers):
    sent = {"Accept": "application/json, text/event-stream", **headers}
    if auth is not None:
        sent["Authorization"] = auth
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", json=body, headers=sent)


def call(client, tool, /, **arguments) -> tuple[bool, str]:
    response = rpc(client, "tools/call", {"name": tool, "arguments": arguments})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    return result.get("isError", False), "\n".join(c["text"] for c in result["content"])


def ok(client, tool, /, **arguments) -> str:
    failed, text = call(client, tool, **arguments)
    assert not failed, text
    return text


def every_tool(client) -> str:
    """Everything the server will say about the log, at its widest."""
    names = ["Bench Press", "Plank", "Manual Thing"]
    return "\n".join(
        [
            ok(client, "training_summary", days=365),
            ok(client, "training_summary"),
            ok(client, "list_exercises"),
            ok(client, "activity_and_recovery", days=365),
            *(ok(client, tool) for tool in RECORD_TOOLS),
            *(ok(client, "exercise_history", exercise=n) for n in names),
            call(client, "exercise_history", exercise="nope")[1],
            rpc(client, "tools/list").text,
            rpc(client, "initialize", INIT).text,
            rpc(client, "resources/list").text,
            rpc(client, "prompts/list").text,
        ]
    )


INIT = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "test", "version": "1"},
}


def marked_log() -> Log:
    """Every health or free-text field holds a marker."""
    bench = entry("Bench Press", "chest", (8, 60.0))
    manual = entry("Manual Thing", "chest", (5, 10.0))
    plank = entry("Plank", "finisher")
    return Log(
        blocks=(
            block(
                ago(20),
                exercise(name="Bench Press"),
                exercise(slot="finisher", name="Plank", sets=0, rep_low=0, rep_high=0),
            ),
        ),
        sessions=(
            session(
                ago(2),
                ago(20),
                "A",
                replace(bench, note=f"{MARKER}-entry"),
                replace(manual, note=f"{MARKER}-manual"),
                replace(plank, note=f"{MARKER}-timed", seconds=61),
                replace(plank, exercise="Untimed", note=f"{MARKER}-untimed"),
            ),
        ),
        exercise_notes={"Bench Press": f"{MARKER}-seat"},
        cable_heights={"Bench Press": f"{MARKER}-height"},
        achievements=(achievement(title=f"{MARKER}-ach", note=f"{MARKER}-achnote"),),
        conditions=(condition(body_part=f"{MARKER}-knee", note=f"{MARKER}-condnote"),),
        medications=(
            medication(
                name=f"{MARKER}-med",
                dose=f"{MARKER}-dose",
                note=f"{MARKER}-mednote",
                started=ago(1),
            ),
        ),
        diet_items=(diet_item(name=f"{MARKER}-food", note=f"{MARKER}-dietnote", since=ago(1)),),
        diet=(diet(description=f"{MARKER}-diet"),),
        goals=(
            goal(title="Active goal", note=f"{MARKER}-goalnote"),
            goal(id="g2", title=f"{MARKER}-done-goal", status="achieved"),
        ),
        insights=(insight(summary=f"{MARKER}-insight", week_of=ago(1), generated_at=ago(1)),),
        garmin_activities=(garmin_activity(date=ago(1)),),
        garmin_days=(garmin_day(date=ago(1), weight_grams=98765),),
    )


# --- the gate ----------------------------------------------------------------


@pytest.fixture
def unreadable_log(monkeypatch):
    """Any look at the log or its side files fails the test."""
    touched: list[str] = []

    def touch(*args, **kwargs):
        touched.append("read")
        raise AssertionError("the log was read")

    for name in ("load", "load_raw", "load_chat", "load_garmin_session", "update", "save"):
        monkeypatch.setattr(store, name, touch)
    return touched


@pytest.mark.parametrize(
    "auth",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        "Bearer    ",
        "Bearer wrong",
        f"Bearer {TOKEN[:-1]}",
        f"Bearer {TOKEN}x",
        f"Bearer {TOKEN.upper()}",
        TOKEN,
        f"Basic {TOKEN}",
        "Bearer test-passcode",
        b"Bearer t\xc3\xb6ken",
    ],
)
def test_a_bad_token_is_refused_without_reading_the_log(token, client, unreadable_log, auth):
    response = rpc(client, "tools/call", {"name": "training_summary"}, auth=auth)
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")
    assert not unreadable_log


def test_the_token_in_a_query_string_or_cookie_does_not_count(token, client, unreadable_log):
    client.cookies.set("Authorization", TOKEN)
    for path in (f"/mcp?token={TOKEN}", f"/mcp?access_token={TOKEN}"):
        assert client.post(path, json={}).status_code == 401
    assert not unreadable_log


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
def test_no_method_opens_mcp_without_the_token(token, client, unreadable_log, method):
    assert client.request(method, "/mcp").status_code in {401, 405}
    assert not unreadable_log


@pytest.mark.parametrize("configured", [None, "", "   ", "\n"])
def test_with_no_token_configured_mcp_is_off(monkeypatch, unreadable_log, configured):
    if configured is None:
        monkeypatch.delenv("MCP_TOKEN", raising=False)
    else:
        monkeypatch.setenv("MCP_TOKEN", configured)
    with TestClient(create_app(), base_url="https://testserver") as c:
        for auth in (None, "Bearer ", "Bearer    ", "Bearer None", f"Bearer {TOKEN}"):
            assert rpc(c, "tools/list", auth=auth).status_code == 404, auth
    assert not unreadable_log


def test_the_website_session_does_not_open_mcp(token, client):
    from appkit import csrf

    data = {"passcode": "test-passcode", "csrf_token": csrf.token_in(client.get("/login").text)}
    assert client.post("/login", data=data).status_code == 303
    assert client.get("/strength").status_code == 200
    assert rpc(client, "tools/list", auth=None).status_code == 401


@pytest.mark.parametrize("path", ["/", "/strength", "/medications", "/diet", "/chat"])
def test_the_token_does_not_open_the_pages(token, client, path):
    response = client.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code in {303, 401}
    assert "/login" in response.headers.get("location", "/login")


def test_the_pages_are_still_refused_a_cross_site_post(token, client):
    response = client.post("/login", data={}, headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


@pytest.mark.parametrize("host", ["health.jaywithers.uk", "health-abc123-ew.a.run.app"])
def test_answers_on_the_hosts_it_is_served_from(token, client, host):
    assert rpc(client, "tools/list", Host=host).status_code == 200


def test_an_unreadable_token_secret_leaves_the_app_up(monkeypatch):
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    real = secretmanager.resolve_optional

    def resolve_optional(name, **kwargs):
        if name == "MCP-TOKEN":
            raise PermissionError("Secret Manager said no")
        return real(name, **kwargs)

    monkeypatch.setattr(secretmanager, "resolve_optional", resolve_optional)
    with TestClient(create_app(), base_url="https://testserver", follow_redirects=False) as c:
        response = rpc(c, "tools/list")
        assert response.status_code == 503
        assert "Secret Manager said no" not in response.text
        assert c.get("/health").status_code == 200
        assert c.get("/ready").status_code == 200
        assert c.get("/login").status_code == 200


# --- the tools ---------------------------------------------------------------


def test_exactly_these_tools_each_read_only(token, client):
    tools = rpc(client, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in tools} == TOOLS
    assert len(tools) == len(TOOLS)
    assert all(t["annotations"]["readOnlyHint"] is True for t in tools)


def test_health_and_free_text_records_are_returned(token, client):
    log = marked_log()
    store.save(log)
    store.save_chat(
        json.dumps({"messages": [{"role": "user", "content": f"{MARKER}-chat", "at": ago(1)}]})
    )
    said = every_tool(client)
    for marker in sorted(set(re.findall(rf"{MARKER}-\w+(?:-\w+)*", log.to_json()))):
        assert marker in said, marker
    assert f"{MARKER}-chat" in said
    assert "98765" in said


def test_nothing_writes_to_the_log(token, client, monkeypatch, tmp_path):
    store.save(marked_log())
    store.save_chat('{"messages": []}')
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}

    def refuse(*args, **kwargs):
        raise AssertionError("something wrote")

    for name in ("save", "update", "save_chat", "update_chat", "save_garmin_session"):
        monkeypatch.setattr(store, name, refuse)
    every_tool(client)
    after = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    assert after == before


def test_every_tool_copes_with_an_empty_log(token, client, tmp_path):
    for tool in TOOLS - {"exercise_history"}:
        assert ok(client, tool)
    failed, text = call(client, "exercise_history", exercise="Squat")
    assert failed and "exercise" in text
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["Deadlift", "", "   ", "../etc/passwd", "x" * 5000, "\U0001f4a5"])
def test_an_unknown_exercise_is_a_clear_error(token, client, name):
    store.save(marked_log())
    failed, text = call(client, "exercise_history", exercise=name)
    assert failed, text
    assert "Traceback" not in text
    assert "exercise" in text.lower()


@pytest.mark.parametrize("tool", ["training_summary", "activity_and_recovery"])
@pytest.mark.parametrize("days", [0, -1, 366, 10**18, 1.5, "lots", None])
def test_a_silly_day_range_is_a_clear_error(token, client, tool, days):
    failed, text = call(client, tool, days=days)
    assert failed, text
    assert "days" in text
    assert "Traceback" not in text


@pytest.mark.parametrize("tool", ["training_summary", "activity_and_recovery"])
@pytest.mark.parametrize("days", [1, 365])
def test_the_ends_of_the_day_range_work(token, client, tool, days):
    store.save(marked_log())
    ok(client, tool, days=days)


@pytest.mark.parametrize("typed", ["bench press", "  BENCH PRESS  ", "Bench Press"])
def test_an_exercise_is_found_however_it_is_typed(token, client, typed):
    store.save(marked_log())
    assert "60" in ok(client, "exercise_history", exercise=typed)


def test_history_spans_blocks_and_holds_every_set(token, client):
    store.save(
        Log(
            blocks=(
                block(ago(100), exercise(name="Back Squat")),
                block(ago(20), exercise(name="Développé couché")),
            ),
            sessions=(
                session(ago(90), ago(100), "A", entry("Back Squat", "legs", (8, 80), (7, 82.5))),
                session(ago(80), ago(100), "A", entry("back squat ", "legs", (6, 85))),
            ),
        )
    )
    text = ok(client, "exercise_history", exercise="Back Squat")
    for expected in (ago(90), ago(80), "80", "82.5", "85"):
        assert expected in text
    assert "back squat" in ok(client, "list_exercises")
    # In the block but never lifted is known, not unknown.
    ok(client, "exercise_history", exercise="développé COUCHÉ")


def test_the_log_is_read_afresh_on_every_call(token, client):
    store.save(marked_log())
    assert "Zercher Squat" not in ok(client, "list_exercises")
    store.save(Log(blocks=(block(ago(1), exercise(name="Zercher Squat")),)))
    assert "Zercher Squat" in ok(client, "list_exercises")


def test_recovery_and_activities_stay_inside_the_window(token, client):
    store.save(
        Log(
            garmin_activities=(
                garmin_activity(id="old", date=ago(40), activity_type="rowing"),
                garmin_activity(id="new", date=ago(3), activity_type="cycling"),
            ),
            garmin_days=(
                garmin_day(date=ago(40), steps=50000),
                garmin_day(date=ago(3), steps=4000, resting_hr=50),
                garmin_day(date=ago(2), steps=6000, resting_hr=0),
            ),
        )
    )
    text = ok(client, "activity_and_recovery", days=14)
    assert "cycling" in text and "rowing" not in text
    assert "5000 steps" in text
    # A day with no reading doesn't drag the average down.
    assert "50 bpm" in text


def test_a_finisher_ticked_done_without_a_time_reads_as_done(token, client):
    """The session page stores this as `note="done"`, no sets and no time."""
    done = replace(entry("Sled Push", "finisher"), note="done")
    store.save(
        Log(
            blocks=(
                block(ago(20), exercise(slot="finisher", name="Sled Push", sets=0, rep_high=0)),
            ),
            sessions=(session(ago(1), ago(20), "A", done),),
        )
    )
    for text in (
        ok(client, "training_summary"),
        ok(client, "exercise_history", exercise="Sled Push"),
    ):
        assert "no sets" not in text, text
