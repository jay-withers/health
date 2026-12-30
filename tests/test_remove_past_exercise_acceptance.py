"""Removing an exercise from a past session, from the request alone."""

from __future__ import annotations

import html
import re
from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from health import store
from health.api.main import create_app
from health.model import Log

from .factories import block, entry, exercise, session
from .test_api import login
from .test_mcp import TOKEN, answer


def _ago(days: int) -> str:
    return (date.today() - timedelta(days=days)).isoformat()


OLD, NOW = _ago(90), _ago(28)
OLD_DAY, FIRST, LAST = _ago(80), _ago(14), _ago(7)

PAGES = (
    "/",
    "/strength",
    "/session/A",
    "/session/manual",
    "/sessions",
    "/exercises",
    "/exercises?all=1",
    "/exercise?name=Cable+Flyes",
    "/exercise?name=Typo",
    "/blocks",
    f"/blocks/view?id={OLD}",
    f"/blocks/view?id={NOW}",
    "/insights/strength",
    "/insights/strength/e1rm",
    "/insights/strength/volume",
    "/insights/strength/stalled",
    "/insights/strength/records",
)
TOOLS = ("training_summary", "list_exercises", "training_plan", "training_sessions")


def _log() -> Log:
    """An old block with a day C that the plan has since dropped, and the current one."""
    flyes = exercise(slot="chest", name="Cable Flyes")
    old = block(OLD, flyes, name="Summer & Sun")
    old = replace(old, days={"C": replace(old.days["A"], label="Thurs")})
    sets = ((12, 20.0), (12, 20.0), (12, 20.0))
    return Log(
        blocks=(old, block(NOW, flyes, exercise(slot="back", name="Lat Pulldown"))),
        sessions=(
            session(OLD_DAY, OLD, "C", entry("Cable Flyes", "chest", *sets)),
            session(FIRST, NOW, "A", entry("Cable Flyes", "chest", *sets)),
            session(LAST, NOW, "A", entry("Cable Flyes", "chest", *sets)),
            session(LAST, NOW, "manual", entry("Cable Flyes", "chest", *sets)),
        ),
    )


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MCP_TOKEN", TOKEN)
    store.save(_log())
    with TestClient(create_app(), base_url="https://testserver", follow_redirects=False) as entered:
        login(entered)
        yield entered


def _view(when: str, day: str, from_block: str = "") -> str:
    return f"/sessions/view?date={when}&day={day}" + (f"&block={from_block}" if from_block else "")


def _forms(client: TestClient, view: str) -> list[dict[str, str]]:
    """What each Remove on the page posts."""
    each = r'<form method="post" action="/sessions/remove".*?</form>'
    found = re.findall(each, _get(client, view), re.S)
    return [
        {k: html.unescape(v) for k, v in re.findall(r'name="([^"]*)" value="([^"]*)"', form)}
        for form in found
    ]


def _get(client: TestClient, path: str) -> str:
    return re.sub(r'nonce="[^"]*"', "", client.get(path).text)


def _post(client: TestClient, form: dict[str, str]) -> Any:
    return client.post("/sessions/remove", data=form)


def _put(when: str, day: str, *names: str, block_id: str = NOW) -> None:
    """Log each name by hand into that day, beside what it holds."""

    def add(log: Log) -> Log:
        for name in names:
            log = log.with_entry(when, block_id, day, entry(name, "chset", (5, 200.0)))
        return log.ensuring_slot("chset")

    store.update(add)


def _reads(client: TestClient) -> dict[str, str]:
    return {path: _get(client, path) for path in PAGES} | {
        tool: answer(client, tool) for tool in TOOLS
    }


def _names(when: str, day: str) -> list[str]:
    found = store.load()[0].session_on(when, day)
    return [e.exercise for e in found.entries] if found else []


@pytest.mark.parametrize(
    ("when", "day", "block_id"),
    [(OLD_DAY, "C", OLD), (LAST, "A", NOW), (LAST, "manual", NOW), (_ago(3), "B", NOW)],
)
def test_a_removed_past_exercise_leaves_no_trace_on_any_page_or_tool(client, when, day, block_id):
    """Its mistyped slot, its top weight and its count included."""
    stored, before = store.load()[0], _reads(client)
    _put(when, day, "Typo", block_id=block_id)
    during = _reads(client)
    assert "Typo" in during["training_sessions"] + during["/insights/strength/records"]
    typo = next(f for f in _forms(client, _view(when, day)) if f["exercise"] == "Typo")
    landed = _post(client, typo).headers["location"]
    client.get(landed)
    assert store.load()[0] == stored
    after = _reads(client)
    assert [name for name, text in before.items() if after[name] != text] == []


def test_a_mistyped_weight_removed_from_last_week_gives_back_the_old_suggestion(client):
    """Last week's typo is what today's card would build on."""
    store.save(replace(_log(), sessions=_log().sessions[:2]), store.load()[1])
    before = _get(client, "/session/A")
    typo = entry("Cable Flyes", "chest", (12, 200.0))
    store.update(lambda log: log.with_entry(LAST, NOW, "A", typo))
    assert "200" in _get(client, "/session/A")
    _post(client, _forms(client, _view(LAST, "A"))[0])
    assert _get(client, "/session/A") == before


def test_only_that_date_and_day_loses_the_exercise(client):
    _post(client, _forms(client, _view(LAST, "A"))[0])
    held = [(s.date, s.day) for s in store.load()[0].sessions]
    assert held == [(OLD_DAY, "C"), (FIRST, "A"), (LAST, "manual")]


ODD = ("Développé couché 🏋", "<b>Row</b>", 'O\'Brien "Rows" & Co', "a/b?c=1#d; e", "100%20", "\\n+")


@pytest.mark.parametrize("name", ODD)
def test_an_odd_name_is_removed_named_and_escaped(client, name):
    _put(LAST, "A", name)
    form = _forms(client, _view(LAST, "A"))[1]
    assert form["exercise"] == name
    page = client.get(_post(client, form).headers["location"]).text
    note = re.search(r'id="removed"[^>]*>([^<]*)<', page)
    assert note and html.unescape(note[1]) == f"Removed {name}."
    assert _names(LAST, "A") == ["Cable Flyes"]


def test_repeat_taps_and_a_stale_page_take_nothing_more(client):
    _put(LAST, "A", "Typo", "Dips")
    typo = next(f for f in _forms(client, _view(LAST, "A")) if f["exercise"] == "Typo")
    for _ in range(3):
        assert client.get(_post(client, typo).headers["location"]).status_code == 200
    assert _names(LAST, "A") == ["Cable Flyes", "Dips"]


def test_a_stale_tap_after_the_session_went_still_lands_somewhere(client):
    form = _forms(client, _view(OLD_DAY, "C", OLD))[0]
    for _ in range(2):
        landed = _post(client, form).headers["location"]
        page = client.get(landed)
        assert (page.status_code, landed.startswith("/blocks/view")) == (200, True)
    assert len(store.load()[0].sessions) == 3


def test_a_set_saved_at_the_same_moment_is_kept(client, monkeypatch):
    _put(LAST, "A", "Typo")
    form = _forms(client, _view(LAST, "A"))[1]
    real = store.save
    raced: list[bool] = []

    def save(log: Log, version: Any = None, **kwargs: Any) -> Any:
        if not raced:
            raced.append(True)
            newer, held = store.load()
            rows = entry("Lat Pulldown", "back", (9, 50.0))
            real(newer.with_entry(LAST, NOW, "A", rows), held)
            raise store.ConflictError("changed underneath")
        return real(log, version, **kwargs)

    monkeypatch.setattr(store, "save", save)
    assert _post(client, form).status_code == 303
    assert _names(LAST, "A") == ["Cable Flyes", "Lat Pulldown"]


def test_a_past_removal_needs_signing_in_and_a_post(client):
    form = _forms(client, _view(LAST, "A"))[0]
    raw = store.load_raw(store.BLOB_NAME)
    client.get("/sessions/remove", params=form)
    client.cookies.clear()
    response = _post(client, form)
    assert response.status_code in (303, 401, 403)
    assert "/sessions" not in response.headers.get("location", "")
    assert store.load_raw(store.BLOB_NAME) == raw


def test_every_past_session_can_be_reached_by_links(client):
    """More sessions in the current block than Recent sessions lists: an eight-week
    block of two a week holds sixteen."""
    many = tuple(
        session(_ago(n), NOW, "A", entry("Cable Flyes", "chest", (12, 20.0))) for n in range(1, 13)
    )
    store.save(replace(_log(), sessions=(_log().sessions[0], *many)), store.load()[1])
    seen, queue = set[str](), ["/"]
    while queue:
        path = queue.pop()
        if path in seen:
            continue
        seen.add(path)
        for link in re.findall(r'<a [^>]*href="(/[^"#]*)', client.get(path).text):
            queue.append(html.unescape(link))
    reached = {m[1] for path in seen if (m := re.match(r"/sessions/view\?date=([\d-]+)", path))}
    assert {s.date for s in store.load()[0].sessions} - reached == set()
