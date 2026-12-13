"""The MCP server at /mcp: who gets in, what the tools say and what they never say."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2
import pytest
from anyio import fail_after
from anyio.from_thread import start_blocking_portal
from fastapi.testclient import TestClient
from google.api_core.exceptions import PermissionDenied
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from health import settings as settings_module
from health import store
from health.api.main import create_app
from health.model import Entry, Log, SetLog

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
from .test_api import login

TOKEN = "test-mcp-token"
HEADERS = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {TOKEN}"}
TOOLS = {"training_summary", "exercise_history", "list_exercises", "activity_and_recovery"}


def ago(days: int) -> str:
    return (datetime.now(UTC).date() - timedelta(days=days)).isoformat()


@pytest.fixture(autouse=True)
def token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_TOKEN", TOKEN)


@pytest.fixture
def client():
    with TestClient(create_app(), base_url="https://testserver", follow_redirects=False) as entered:
        yield entered


@pytest.fixture
def seeded() -> None:
    store.save(
        Log(
            blocks=(
                block(
                    ago(15),
                    exercise(slot="legs", name="Back Squat", increment=2.5),
                    exercise(slot="back", name="Pull Down", seed_weight=40.0),
                    exercise(slot="finisher", name="Sled Push", sets=0, rep_low=0, rep_high=0),
                    name="Winter block",
                ),
            ),
            sessions=(
                session(ago(10), ago(15), "A", entry("Back Squat", "legs", (12, 60), (12, 60))),
                session(ago(3), ago(15), "A", entry("back squat ", "legs", (8, 70))),
                session(ago(2), ago(15), "A", entry("Back Squat", "legs", (12, 62.5), (12, 62.5))),
            ),
            goals=(goal(title="Squat bodyweight"), goal("g2", "Old target", status="achieved")),
            garmin_activities=(
                garmin_activity("a1", ago(1), "running", 1800),
                garmin_activity("a2", ago(40), "cycling", 3600),
            ),
            garmin_days=(
                garmin_day(ago(1), steps=9000, resting_hr=50, sleep_seconds=28800),
                garmin_day(ago(2), steps=7000, resting_hr=54, sleep_seconds=25200),
                garmin_day(ago(40), steps=1, resting_hr=90, sleep_seconds=60),
            ),
        )
    )


def rpc(client: TestClient, method: str, params: dict[str, Any] | None = None, **headers: str):
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers={**HEADERS, **headers})


def call(client: TestClient, tool: str, **arguments: Any) -> tuple[bool, str]:
    """One tool call, as (is it an error, the text the model reads)."""
    response = rpc(client, "tools/call", {"name": tool, "arguments": arguments})
    assert response.status_code == 200
    result = response.json()["result"]
    return result.get("isError", False), "\n".join(c["text"] for c in result["content"])


def answer(client: TestClient, tool: str, **arguments: Any) -> str:
    failed, text = call(client, tool, **arguments)
    assert not failed, text
    return text


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every read of a stored document."""
    seen: list[str] = []

    def recording(name: str) -> None:
        real = getattr(store, name)

        def read(*args: Any) -> Any:
            seen.append(name)
            return real(*args)

        monkeypatch.setattr(store, name, read)

    for name in ("load", "load_raw", "load_chat"):
        recording(name)
    return seen


# --- who gets in -------------------------------------------------------------


@pytest.mark.parametrize(
    "authorization",
    [None, "", "Bearer", "Bearer ", "Bearer wrong", f"Basic {TOKEN}", TOKEN, "Bearer t\xe9st"],
)
def test_a_missing_wrong_or_blank_token_is_refused_without_reading_the_log(
    client, reads, authorization
):
    headers = {"Accept": HEADERS["Accept"]}
    if authorization is not None:
        headers["Authorization"] = authorization.encode("latin-1")
    response = client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers
    )
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert reads == []


@pytest.mark.parametrize("configured", ["", "   "])
def test_mcp_is_off_until_a_token_is_set(client, reads, monkeypatch, configured):
    monkeypatch.setenv("MCP_TOKEN", configured)
    settings_module.optional_secret.cache_clear()
    for presented in (f"Bearer {TOKEN}", f"Bearer {configured}", "Bearer "):
        assert rpc(client, "tools/list", Authorization=presented).status_code == 404
    assert client.get("/mcp").status_code == 404
    assert reads == []


def test_a_stored_token_with_a_trailing_newline_still_matches(client, monkeypatch):
    monkeypatch.setenv("MCP_TOKEN", f"{TOKEN}\n")
    assert rpc(client, "tools/list").status_code == 200


def test_the_session_cookie_does_not_open_mcp(client, reads):
    login(client)
    response = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response.status_code == 401
    assert reads == []


def test_the_token_does_not_open_the_pages(client):
    response = client.get("/strength", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 303
    assert response.headers["Location"] == "/login"


@pytest.mark.parametrize("method", ["GET", "DELETE", "PUT"])
def test_only_post_is_served_so_no_stream_holds_the_instance_up(client, method):
    response = client.request(method, "/mcp", headers=HEADERS)
    assert response.status_code == 405
    assert response.headers["Allow"] == "POST"
    assert client.request(method, "/mcp").status_code == 401


def test_no_subscription_stream_can_be_opened_either():
    version = "2026-07-28"
    meta = {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    params = {"_meta": meta, "notifications": {"toolsListChanged": True}}
    body = {"jsonrpc": "2.0", "id": 1, "method": "subscriptions/listen", "params": params}
    headers = {**HEADERS, "MCP-Protocol-Version": version, "Mcp-Method": "subscriptions/listen"}

    async def main() -> httpx2.Response:
        app = create_app()
        transport = httpx2.ASGITransport(app=app)
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(transport=transport, base_url="https://testserver") as http,
        ):
            # A stream never ends, so without a limit a regression would hang the run.
            with fail_after(5):
                return await http.post("/mcp", json=body, headers=headers)

    with start_blocking_portal() as portal:
        response = portal.call(main)
    assert response.status_code == 404
    assert response.json()["error"]["message"] == "Method not found"


def test_nothing_else_under_mcp_exists(client):
    assert client.post("/mcp/tools", headers=HEADERS).status_code == 404


def test_a_server_to_server_post_passes_the_cross_site_check(client):
    response = rpc(client, "tools/list")
    assert "origin" not in response.request.headers
    assert "sec-fetch-site" not in response.request.headers
    assert response.status_code == 200


@pytest.mark.parametrize("host", ["health.jaywithers.uk", "health-abc123-ew.a.run.app"])
def test_the_deployed_hostnames_are_served(client, host):
    assert rpc(client, "tools/list", Host=host).status_code == 200


@pytest.mark.parametrize("failure", [PermissionDenied("no grant"), RuntimeError("no network")])
def test_an_unreadable_token_refuses_mcp_and_leaves_the_app_working(monkeypatch, reads, failure):
    def unreadable(name: str, *, project: str) -> str:
        raise failure

    monkeypatch.setattr("health.settings.secretmanager.resolve_optional", unreadable)
    with TestClient(create_app(), base_url="https://testserver", follow_redirects=False) as app:
        assert rpc(app, "tools/list").status_code == 503
        assert reads == []
        assert app.get("/health").status_code == 200
        login(app)
        assert app.get("/strength").status_code == 200


# --- the tools ---------------------------------------------------------------


def test_only_the_four_tools_are_listed_each_marked_read_only(client):
    tools = rpc(client, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in tools} == TOOLS
    assert all(t["annotations"]["readOnlyHint"] is True for t in tools)
    assert all(t["description"] for t in tools)


def test_the_sdk_client_can_connect_and_call_a_tool(seeded):
    async def main() -> str:
        app = create_app()
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                headers={"Authorization": f"Bearer {TOKEN}"},
            ) as http,
            Client(streamable_http_client("https://testserver/mcp", http_client=http)) as mcp,
        ):
            result = await mcp.call_tool("list_exercises", {})
            return result.content[0].text  # type: ignore[union-attr]

    # Its own thread: the browser tests leave a loop running in this one.
    with start_blocking_portal() as portal:
        assert "Back Squat" in portal.call(main)


def test_the_summary_gives_the_block_week_prescription_and_goals(client, seeded):
    text = answer(client, "training_summary")
    assert "Winter block, week 3 of 8" in text
    assert "legs: Back Squat, 3 sets of 10\u201312 reps" in text
    assert "finisher: Sled Push" in text
    assert "Squat bodyweight" in text
    assert "Old target" not in text


def test_the_summary_covers_only_the_days_asked_for(client, seeded):
    week = answer(client, "training_summary")
    assert ago(2) in week and ago(3) in week
    assert ago(10) not in week
    assert ago(10) in answer(client, "training_summary", days=14)
    assert "12/12 x 62.5kg" in week


def test_history_gathers_every_spelling_newest_first(client, seeded):
    text = answer(client, "exercise_history", exercise="  BACK SQUAT")
    newest, middle, oldest = (text.index(ago(n)) for n in (2, 3, 10))
    assert newest < middle < oldest
    assert f"{ago(3)}: 8 x 70kg" in text


def test_history_suggests_the_next_weight(client, seeded):
    text = answer(client, "exercise_history", exercise="Back Squat")
    assert "65kg for 10 reps" in text
    assert "12+ on every set at 62.5kg" in text


def test_the_next_weight_counts_a_session_logged_today(client, seeded):
    store.update(
        lambda log: log.with_entry(
            ago(0), ago(15), "A", entry("Back Squat", "legs", (12, 65), (12, 65))
        )
    )
    assert "67.5kg for 10 reps" in answer(client, "exercise_history", exercise="Back Squat")


def test_history_of_an_exercise_not_yet_logged_gives_its_starting_weight(client, seeded):
    text = answer(client, "exercise_history", exercise="Pull Down")
    assert "Nothing logged yet" in text
    assert "40kg for 10 reps" in text


def test_history_from_an_earlier_block_is_not_called_never_logged(client, seeded):
    store.update(
        lambda log: log.with_entry(ago(30), "old", "A", entry("Pull Down", "back", (10, 45)))
    )
    text = answer(client, "exercise_history", exercise="Pull Down")
    assert "10 x 45kg" in text
    assert "not done yet in this block" in text
    assert "nothing logged" not in text.casefold()


def test_history_of_an_exercise_no_longer_prescribed_suggests_nothing(client, seeded):
    store.update(
        lambda log: log.with_entry(ago(1), "old", "manual", entry("Deadlift", "back", (5, 100)))
    )
    text = answer(client, "exercise_history", exercise="Deadlift")
    assert "5 x 100kg" in text
    assert "Not in the current block" in text


def test_list_exercises_names_each_once(client, seeded):
    text = answer(client, "list_exercises")
    assert text.casefold().count("back squat") == 1
    assert "Pull Down" in text and "Sled Push" in text


def test_activity_and_recovery_covers_only_the_days_asked_for(client, seeded):
    week = answer(client, "activity_and_recovery")
    assert "running: 30 min" in week
    assert "cycling" not in week
    assert "last 7 days" in week
    assert "average 8000 steps/day" in week
    assert "resting heart rate 52 bpm" in week
    assert "sleep 450m/night" in week
    wide = answer(client, "activity_and_recovery", days=60)
    assert "cycling: 60 min" in wide
    assert "last 60 days" in wide


@pytest.mark.parametrize("tool", sorted(TOOLS))
def test_an_empty_log_is_answered_not_failed(client, tool):
    arguments = {"exercise": "Squat"} if tool == "exercise_history" else {}
    failed, text = call(client, tool, **arguments)
    assert text
    assert failed == (tool == "exercise_history")


def test_private_records_never_appear_in_any_answer(client, seeded):
    marker = "ZZPRIVATE"
    log, generation = store.load()
    note = f"{marker} note"
    started = ago(15)
    private = Log(
        blocks=log.blocks,
        sessions=(
            *log.sessions,
            session(
                ago(1),
                started,
                "A",
                Entry(slot="legs", exercise="Pull Down", sets=(SetLog(10, 40),), note=note),
            ),
        ),
        goals=(goal(title="Squat bodyweight"),),
        achievements=(achievement(date=ago(1), title=f"{marker} achievement", note=note),),
        medications=(medication(name=f"{marker} medication", note=note),),
        conditions=(condition(body_part=f"{marker} condition", note=note),),
        diet_items=(diet_item(name=f"{marker} diet item", note=note),),
        diet=(diet(description=f"{marker} old diet"),),
        insights=(insight(summary=f"{marker} insight"),),
        exercise_notes={"Back Squat": note, "Pull Down": note},
        cable_heights={"Back Squat": note},
        garmin_activities=log.garmin_activities,
        garmin_days=log.garmin_days,
        birth_date="1971-03-04",
    )
    assert marker in private.to_json()
    store.save(private, generation)
    store.save_chat(f'[{{"role": "user", "content": "{marker} chat"}}]')

    answers = [
        answer(client, "training_summary", days=365),
        answer(client, "list_exercises"),
        answer(client, "activity_and_recovery", days=365),
        *(
            answer(client, "exercise_history", exercise=name)
            for name in ("Back Squat", "Pull Down", "Sled Push")
        ),
        rpc(client, "tools/list").text,
    ]
    for text in answers:
        assert marker not in text
        assert "1971" not in text


def test_the_chat_is_never_read(client, seeded, reads):
    for tool in TOOLS:
        call(client, tool, **({"exercise": "Back Squat"} if tool == "exercise_history" else {}))
    assert set(reads) == {"load"}


def test_an_unknown_exercise_says_how_to_find_the_names(client, seeded):
    failed, text = call(client, "exercise_history", exercise="Moon Walk")
    assert failed
    assert "list_exercises" in text


@pytest.mark.parametrize("tool", ["training_summary", "activity_and_recovery"])
@pytest.mark.parametrize("days", [0, -3, 100000, "soon"])
def test_a_silly_day_range_is_a_clear_error(client, seeded, tool, days):
    failed, text = call(client, tool, days=days)
    assert failed
    assert "days" in text


def test_the_next_weight_follows_an_outing_spelled_differently(client, seeded):
    store.update(
        lambda log: log.with_entry(
            ago(1), ago(15), "A", entry(" pull DOWN", "back", (12, 45), (12, 45))
        )
    )
    text = answer(client, "exercise_history", exercise="Pull Down")
    assert "47.5kg for 10 reps" in text
    assert "not done yet" not in text


def test_the_next_weight_counts_every_spelling_within_a_session(client, seeded):
    store.update(
        lambda log: log.with_entry(
            ago(1), ago(15), "A", entry("Back Squat", "legs", (12, 65))
        ).with_entry(ago(1), ago(15), "A", entry("back squat", "legs", (10, 65)))
    )
    assert "65kg for 11 reps" in answer(client, "exercise_history", exercise="Back Squat")


def test_todays_unfinished_steps_stay_out_of_the_average(client, seeded):
    store.update(
        lambda log: log.with_garmin_sync(
            (), (garmin_day(ago(0), steps=100, resting_hr=52, sleep_seconds=36000),), ago(90)
        )
    )
    text = answer(client, "activity_and_recovery")
    assert "average 8000 steps/day" in text
    # Last night's sleep is filed under today and is complete.
    assert "sleep 500m/night" in text


def test_a_window_of_only_today_gives_no_step_average(client):
    store.save(Log(garmin_days=(garmin_day(ago(0), steps=100),)))
    text = answer(client, "activity_and_recovery", days=1)
    assert "steps" not in text
    assert "sleep 450m/night" in text


@pytest.mark.parametrize("tool", ["training_summary", "activity_and_recovery"])
def test_the_last_n_days_are_n_calendar_days_including_today(client, tool):
    store.save(
        Log(
            sessions=tuple(
                session(ago(n), "none", "A", entry("Squat", "legs", (5, 50))) for n in (6, 7)
            ),
            garmin_activities=tuple(garmin_activity(f"a{n}", ago(n)) for n in (6, 7)),
        )
    )
    text = answer(client, tool, days=7)
    assert ago(6) in text
    assert ago(7) not in text


def test_a_manual_days_session_is_labelled_as_the_app_labels_it(client, seeded):
    store.update(
        lambda log: log.with_entry(ago(1), ago(15), "manual", entry("Deadlift", "back", (5, 100)))
    )
    assert f"{ago(1)} (Manual):" in answer(client, "training_summary")
