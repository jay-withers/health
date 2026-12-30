"""Removing a logged exercise and reopening Manual, from the request alone."""

from __future__ import annotations

import html
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from health import store
from health.api.main import create_app
from health.model import Log

from .factories import block, entry, exercise, session
from .test_api import login
from .test_mcp import TOKEN, answer

TODAY = date.today().isoformat()
LAST_WEEK = (date.today() - timedelta(days=7)).isoformat()
STARTED = (date.today() - timedelta(days=14)).isoformat()

PAGES = (
    "/",
    "/strength",
    "/session/A",
    "/session/B",
    "/session/manual",
    "/sessions",
    "/exercises",
    "/exercises?all=1",
    "/block",
    "/insights/strength",
    "/insights/strength/e1rm",
    "/insights/strength/volume",
    "/insights/strength/stalled",
    "/insights/strength/records",
)
TOOLS = ("training_summary", "list_exercises", "training_plan", "training_sessions")


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MCP_TOKEN", TOKEN)
    plan = block(
        STARTED,
        exercise(slot="chest", name="Cable Flyes"),
        exercise(slot="back", name="Lat Pulldown"),
        exercise(slot="finisher", name="Sled Push", sets=0, rep_low=0, rep_high=0),
    )
    plan = type(plan)(**{**vars(plan), "days": {"A": plan.days["A"], "B": plan.days["A"]}})
    before = session(
        LAST_WEEK, STARTED, "A", entry("Cable Flyes", "chest", (12, 20), (12, 20), (12, 20))
    )
    store.save(Log(blocks=(plan,), sessions=(before,)))
    with TestClient(create_app(), base_url="https://testserver", follow_redirects=False) as entered:
        login(entered)
        yield entered


def _add(client: TestClient, name: str, day: str = "manual", slot: str = "core") -> None:
    form = {"date": TODAY, "name": name, "slot": slot, "reps_0": "10", "weight_0": "5"}
    assert client.post(f"/session/{day}/extra", data=form).status_code == 303


def _remove(client: TestClient, name: str, day: str = "A", when: str = TODAY) -> int:
    form = {"date": when, "exercise": name}
    return client.post(f"/session/{day}/remove", data=form).status_code


def _logged(day: str) -> list[str]:
    found = store.load()[0].session_on(TODAY, day)
    return [e.exercise for e in found.entries] if found else []


def _reads(client: TestClient) -> dict[str, str]:
    pages = {path: re.sub(r'nonce="[^"]*"', "", client.get(path).text) for path in PAGES}
    return pages | {tool: answer(client, tool) for tool in TOOLS}


def _changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return [name for name, text in before.items() if after[name] != text]


@pytest.mark.parametrize("day", ["A", "manual"])
def test_a_removed_test_exercise_leaves_no_trace_on_any_page_or_tool(client, day):
    before = _reads(client)
    _add(client, "Test", day)
    assert "training_sessions" in _changed(before, _reads(client))
    assert _remove(client, "Test", day) == 303
    assert _changed(before, _reads(client)) == []


@pytest.mark.parametrize("day", ["A", "manual"])
def test_a_removed_exercises_mistyped_slot_goes_with_it(client, day):
    """The slot typed with it is offered in the slot box and told to MCP from then on."""
    before = _reads(client)
    _add(client, "Test", day, slot="chset")
    _remove(client, "Test", day)
    assert _changed(before, _reads(client)) == []


def test_a_slot_another_exercise_still_uses_stays_when_one_is_removed(client):
    _add(client, "Farmer Carry", slot="grip")
    _add(client, "Plate Pinch", slot="grip")
    _remove(client, "Plate Pinch", "manual")
    assert '<option value="grip">' in client.get("/session/manual").text


def test_a_mistyped_weight_removed_does_not_change_the_next_suggestion(client):
    """Both as it is seen on another day: B prescribes the same lift."""
    before = client.get("/session/B").text
    typo = {"date": TODAY, "reps_0_0": "12", "weight_0_0": "200"}
    client.post("/session/A/0", data=typo)
    assert "200" in client.get("/session/B").text
    _remove(client, "Cable Flyes")
    strip = re.compile(r'nonce="[^"]*"')
    assert strip.sub("", client.get("/session/B").text) == strip.sub("", before)


def test_removing_a_recorded_finisher_frees_its_card_and_the_count(client):
    client.post("/session/A/2", data={"date": TODAY, "seconds_2": "1:28", "done_2": "1"})
    assert "1 of 3 recorded today" in client.get("/session/A").text
    assert 'aria-label="Remove Sled Push"' in client.get("/session/A").text
    _remove(client, "Sled Push")
    page = client.get("/session/A").text
    assert "0 of 3 recorded today" in page
    assert "Remove Sled Push" not in page
    assert _logged("A") == []


def test_removing_twice_takes_nothing_more(client):
    for name in ("Plank", "Dips"):
        _add(client, name)
    assert [_remove(client, "Plank", "manual") for _ in range(3)] == [303] * 3
    assert _logged("manual") == ["Dips"]


def test_removing_from_one_of_todays_sessions_leaves_the_other(client):
    for day in ("A", "manual"):
        _add(client, "Plank", day)
    _remove(client, "Plank", "manual")
    assert (_logged("A"), _logged("manual")) == (["Plank"], [])


@pytest.mark.parametrize(
    "name", ["Développé couché 🏋", "<b>Row</b>", 'O\'Brien "Rows" & Co', "a/b?c=1#d"]
)
def test_an_exercise_is_removed_by_exactly_the_name_its_button_posts(client, name):
    client.post("/session/A/0", data={"date": TODAY, "reps_0_0": "12", "weight_0_0": "20"})
    _add(client, name, "A")
    page = client.get("/session/A").text
    posted = [html.unescape(v) for v in re.findall(r'name="exercise" value="([^"]*)"', page)]
    assert posted == ["Cable Flyes", name]
    _remove(client, posted[1])
    assert _logged("A") == ["Cable Flyes"]


def test_a_removal_with_a_bad_date_is_refused_and_changes_nothing(client):
    _add(client, "Plank")
    raw = store.load_raw(store.BLOB_NAME)
    assert _remove(client, "Plank", "manual", "yesterday") == 422
    assert store.load_raw(store.BLOB_NAME) == raw


def test_a_removal_needs_signing_in(client):
    _add(client, "Plank")
    client.cookies.clear()
    response = client.post("/session/manual/remove", data={"date": TODAY, "exercise": "Plank"})
    assert response.status_code in (303, 401, 403)
    assert "/session" not in response.headers.get("location", "")
    assert _logged("manual") == ["Plank"]


def test_a_get_never_removes(client):
    _add(client, "Plank")
    client.get(f"/session/manual/remove?exercise=Plank&date={TODAY}")
    assert _logged("manual") == ["Plank"]


def test_manual_exercises_before_and_after_a_reopen_are_one_session(client):
    _add(client, "Plank")
    assert "<details" in client.get("/session/manual").text
    _add(client, "Dips")
    assert _logged("manual") == ["Plank", "Dips"]
    for name in ("Plank", "Dips"):
        _remove(client, name, "manual")
    _add(client, "Rows")
    today = [s for s in store.load()[0].sessions if s.date == TODAY]
    assert [e.exercise for s in today for e in s.entries] == ["Rows"]


def test_yesterdays_manual_session_is_not_offered_today(client):
    yesterday = (date.today() - timedelta(days=1)).isoformat()
    form = {"date": yesterday, "name": "Plank", "slot": "core", "reps_0": "10"}
    client.post("/session/manual/extra", data=form)
    page = client.get("/session/manual").text
    assert "<details" not in page
    assert "Remove Plank" not in page
