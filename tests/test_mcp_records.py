"""Every stored record is retrievable through `/mcp`, a page at a time."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import fields, is_dataclass
from itertools import count
from types import NoneType
from typing import Any, get_args, get_origin, get_type_hints

import pytest
from fastapi.testclient import TestClient

from health import chat, store
from health.api.main import create_app
from health.model import Entry, Log, SetLog

from .factories import (
    achievement,
    block,
    condition,
    diet,
    diet_item,
    entry,
    garmin_activity,
    garmin_day,
    garmin_fitness,
    goal,
    insight,
    medication,
    session,
)
from .test_mcp import TOKEN, ago, answer, call, rpc

# Fields deliberately not sent, as (class, field name).
WITHHELD: set[tuple[type, str]] = set()

# Each tool that returns records as JSON, and the lists it pages.
PAGED = {
    "training_plan": ("blocks",),
    "training_sessions": ("sessions",),
    "goals_and_achievements": ("goals", "achievements"),
    "medical_history": ("conditions", "medications"),
    "diet": ("diet_items", "diet"),
    "garmin_records": ("garmin_activities", "garmin_days", "garmin_fitness"),
    "saved_insights": ("insights",),
    "chat_history": ("messages",),
}
DATED = ("training_sessions", "garmin_records")


@pytest.fixture(autouse=True)
def token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_TOKEN", TOKEN)


@pytest.fixture
def client():
    with TestClient(create_app(), base_url="https://testserver") as entered:
        yield entered


def records(client: TestClient, tool: str, **arguments: Any) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(answer(client, tool, **arguments))
    return payload


def filled(kind: Any, numbers: Iterator[int]) -> Any:
    """A `kind` with a value of its own in every field, however deep."""
    if isinstance(kind, type) and is_dataclass(kind):
        hints = get_type_hints(kind)
        return kind(**{f.name: filled(hints[f.name], numbers) for f in fields(kind)})
    args = get_args(kind)
    if NoneType in args:
        return filled(next(a for a in args if a is not NoneType), numbers)
    if get_origin(kind) is tuple:
        return (filled(args[0], numbers),)
    if get_origin(kind) is dict:
        return {filled(args[0], numbers): filled(args[1], numbers)}
    if kind is bool:
        return True
    n = next(numbers)
    return {str: f"value{n}", int: 1000 + n, float: 1000.5 + n}[kind]


def plain(value: Any) -> Any:
    if is_dataclass(value):
        return {
            f.name: plain(getattr(value, f.name))
            for f in fields(value)
            if (type(value), f.name) not in WITHHELD
        }
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [plain(v) for v in value]
    return value


def covers(sent: Any, stored: Any) -> bool:
    if isinstance(stored, dict):
        return isinstance(sent, dict) and all(
            k in sent and covers(sent[k], v) for k, v in stored.items()
        )
    if isinstance(stored, list):
        return (
            isinstance(sent, list) and len(sent) == len(stored) and all(map(covers, sent, stored))
        )
    return type(sent) is type(stored) and sent == stored


def test_every_field_of_every_stored_record_can_be_fetched(client, monkeypatch):
    numbers = count()
    log = filled(Log, numbers)
    message = filled(chat.Message, numbers)
    monkeypatch.setattr(store, "load", lambda: (log, None))
    monkeypatch.setattr(store, "load_chat", lambda: json.dumps({"messages": [message.to_json()]}))

    answers = [records(client, tool) for tool in PAGED]

    stored = {f.name: plain(getattr(log, f.name)) for f in fields(log)}
    stored["messages"] = [plain(message)]
    for name, value in stored.items():
        if (Log, name) in WITHHELD:
            continue
        assert any(name in a and covers(a[name], value) for a in answers), name


def big_log() -> Log:
    """Five of everything that is listed."""
    days = [ago(n) for n in range(5)]
    return Log(
        blocks=tuple(block(day) for day in days),
        sessions=tuple(
            session(day, day, "A", entry("Squat", "legs", (5, 50 + n)))
            for n, day in enumerate(days)
        ),
        goals=tuple(goal(f"g{n}") for n in range(5)),
        achievements=tuple(achievement(f"a{n}", days[n]) for n in range(5)),
        conditions=tuple(condition(f"c{n}", started=days[n]) for n in range(5)),
        medications=tuple(medication(f"m{n}", started=days[n]) for n in range(5)),
        diet_items=tuple(diet_item(f"i{n}", since=days[n]) for n in range(5)),
        diet=tuple(diet(f"d{n}", since=days[n]) for n in range(5)),
        insights=tuple(insight(f"s{n}", week_of=days[n]) for n in range(5)),
        garmin_activities=tuple(garmin_activity(f"x{n}", days[n]) for n in range(5)),
        garmin_days=tuple(garmin_day(day) for day in days),
        garmin_fitness=tuple(garmin_fitness(day) for day in days),
    )


@pytest.fixture
def big() -> None:
    store.save(big_log())
    chat.save(tuple(chat.Message("user", f"message {n}", ago(4 - n)) for n in range(5)))


@pytest.mark.parametrize("tool", sorted(PAGED))
def test_a_cut_answer_says_so_and_how_to_get_the_rest(client, big, tool):
    pages = [records(client, tool, limit=2, offset=offset) for offset in (0, 2, 4)]
    for name in PAGED[tool]:
        assert [len(page[name]) for page in pages] == [2, 2, 1]
        assert all(page["total"][name] == 5 for page in pages)
        assert len({json.dumps(r) for page in pages for r in page[name]}) == 5
        for page, offset in zip(pages[:2], (2, 4), strict=True):
            assert any(
                note.startswith(f"{name}:") and f"offset={offset}" in note for note in page["cut"]
            )
    assert "cut" not in pages[2]
    assert "cut" not in records(client, tool)


@pytest.mark.parametrize("tool", sorted(PAGED))
def test_a_long_history_is_cut_without_being_asked(client, monkeypatch, tool):
    log = big_log()
    many = Log(
        **{
            f.name: getattr(log, f.name) * 100
            for f in fields(log)
            if f.name != "slots" and isinstance(getattr(log, f.name), tuple)
        }
    )
    monkeypatch.setattr(store, "load", lambda: (many, None))
    chat.save(tuple(chat.Message("user", str(n), ago(0)) for n in range(chat.STORED_MESSAGES)))
    page = records(client, tool)
    for name in PAGED[tool]:
        assert len(page[name]) <= 100 < page["total"][name]
        assert any(note.startswith(f"{name}:") for note in page["cut"])


@pytest.mark.parametrize("tool", sorted(PAGED))
@pytest.mark.parametrize("arguments", [{"limit": 0}, {"limit": 10**9}, {"offset": -1}])
def test_a_silly_page_is_a_clear_error(client, tool, arguments):
    failed, text = call(client, tool, **arguments)
    assert failed
    assert next(iter(arguments)) in text


def test_chat_starts_at_the_newest_and_reads_in_order(client, big):
    page = records(client, "chat_history", limit=2)
    assert [m["content"] for m in page["messages"]] == ["message 3", "message 4"]


def test_records_still_current_come_before_those_that_ended(client):
    store.save(
        Log(
            conditions=(
                condition("old", started=ago(1), status="resolved", resolved=ago(0)),
                condition("now", started=ago(50)),
            ),
            medications=(
                medication("old", started=ago(1), status="stopped", stopped=ago(0)),
                medication("now", started=ago(50)),
            ),
            diet_items=(
                diet_item("old", since=ago(1), stopped=ago(0)),
                diet_item("now", since=ago(50)),
            ),
            goals=(goal("old", status="achieved"), goal("now")),
        )
    )
    for tool in ("medical_history", "diet", "goals_and_achievements"):
        page = records(client, tool, limit=1)
        for name in PAGED[tool]:
            assert [r["id"] for r in page[name]] in (["now"], [])


@pytest.mark.parametrize("tool", DATED)
def test_a_date_window_holds_only_its_days(client, big, tool):
    page = records(client, tool, since=ago(3), until=ago(1))
    for name in PAGED[tool]:
        assert [r["date"] for r in page[name]] == [ago(1), ago(2), ago(3)]
        assert page["total"][name] == 3


@pytest.mark.parametrize("tool", DATED)
@pytest.mark.parametrize("name", ["since", "until"])
def test_a_date_that_is_not_one_is_a_clear_error(client, tool, name):
    failed, text = call(client, tool, **{name: "last tuesday"})
    assert failed
    assert name in text


def test_sessions_name_their_day_and_keep_every_spelling_and_note(client):
    squat = entry("Squat", "legs", (5, 50))
    store.save(
        Log(
            blocks=(block(ago(20)),),
            sessions=(
                session(
                    ago(1),
                    ago(20),
                    "A",
                    squat.__class__("legs", "Squat", squat.sets, "first note"),
                    squat.__class__("legs", "squat ", squat.sets, "second note"),
                ),
            ),
        )
    )
    (logged,) = records(client, "training_sessions")["sessions"]
    assert logged["day_label"] == "Tues"
    assert [e["note"] for e in logged["entries"]] == ["first note", "second note"]
    for tool, arguments in (("training_summary", {}), ("exercise_history", {"exercise": "squat"})):
        said = answer(client, tool, **arguments)
        assert "first note" in said and "second note" in said


def test_history_gives_the_reminder_note_and_rope_height(client):
    store.save(
        Log(
            blocks=(block(ago(20)),),
            exercise_notes={"cable flyes ": "seat on four"},
            cable_heights={"Cable Flyes": "18"},
        )
    )
    said = answer(client, "exercise_history", exercise="Cable Flyes")
    assert "seat on four" in said
    assert "Rope height: 18" in said


def test_a_long_exercise_history_is_cut_and_can_be_paged(client, big):
    first = answer(client, "exercise_history", exercise="Squat", limit=2)
    assert ago(0) in first and ago(1) in first and ago(2) not in first
    assert "offset=2" in first
    rest = answer(client, "exercise_history", exercise="Squat", limit=3, offset=2)
    assert all(ago(n) in rest for n in (2, 3, 4))
    assert "offset=" not in rest


def test_a_page_past_the_end_of_a_history_is_not_called_never_logged(client, big):
    said = answer(client, "exercise_history", exercise="Squat", offset=50)
    assert "Nothing logged" not in said


def test_the_age_comes_with_the_birth_date(client):
    store.save(Log(birth_date="1971-01-01"))
    assert records(client, "medical_history")["age"] >= 55


def test_the_garmin_session_and_secrets_are_never_returned(client, big, monkeypatch):
    monkeypatch.setenv("GARMIN_PASSWORD", "zz-garmin-password")
    store.save_garmin_session('{"token": "zz-session-token"}')

    def refuse() -> str:
        raise AssertionError("the Garmin session was read")

    monkeypatch.setattr(store, "load_garmin_session", refuse)
    said = [answer(client, tool) for tool in PAGED]
    said.append(rpc(client, "tools/list").text)
    for text in said:
        for secret in ("zz-session-token", "zz-garmin-password", TOKEN, "test-passcode"):
            assert secret not in text


def follow(client: TestClient, tool: str, **arguments: Any) -> dict[str, list[Any]]:
    """Everything `tool` holds, reached only by doing what each cut note says."""
    got: dict[str, list[Any]] = {name: [] for name in PAGED[tool]}
    offset = 0
    while True:
        page = records(client, tool, offset=offset, **arguments)
        for name in got:
            # Chat pages go back in time, each in the order it was said.
            older_first = tool == "chat_history"
            got[name] = page[name] + got[name] if older_first else got[name] + page[name]
        if "cut" not in page:
            return got
        (offset,) = {int(note.split("offset=")[1].split()[0]) for note in page["cut"]}


@pytest.mark.parametrize("limit", [None, 1, 7])
def test_following_the_cut_notes_reaches_every_record_once(client, limit):
    """Lists of different lengths share one offset, and every date ties."""
    day = ago(1)
    store.save(
        Log(
            goals=tuple(goal(f"g{n:03}") for n in range(230)),
            achievements=tuple(achievement(f"a{n:03}", day) for n in range(3)),
            garmin_activities=tuple(garmin_activity(f"x{n:03}", day) for n in range(75)),
            garmin_days=(garmin_day(day),),
        )
    )
    arguments = {} if limit is None else {"limit": limit}
    for tool, name, total in (
        ("goals_and_achievements", "goals", 230),
        ("garmin_records", "garmin_activities", 75),
    ):
        got = follow(client, tool, **arguments)
        assert len(got[name]) == len({r["id"] for r in got[name]}) == total
    assert len(follow(client, "goals_and_achievements", **arguments)["achievements"]) == 3
    assert len(follow(client, "garmin_records", **arguments)["garmin_days"]) == 1


def test_the_whole_chat_can_be_walked_back_in_order(client):
    said = [str(n) for n in range(chat.STORED_MESSAGES)]
    chat.save(tuple(chat.Message("user", text, ago(0)) for text in said))
    assert [m["content"] for m in follow(client, "chat_history")["messages"]] == said


@pytest.mark.parametrize(("held", "cut"), [(19, False), (20, False), (21, True)])
def test_a_page_is_called_cut_only_when_something_is_left(client, held, cut):
    squat = entry("Squat", "legs", (5, 50))
    store.save(Log(sessions=tuple(session(ago(n), "b", "A", squat) for n in range(held))))
    page = records(client, "training_sessions")
    assert ("cut" in page) is cut
    said = answer(client, "exercise_history", exercise="Squat", limit=20)
    assert ("offset=" in said) is cut


@pytest.mark.parametrize("offset", [5, 6, 10**30])
@pytest.mark.parametrize("tool", sorted(PAGED))
def test_a_page_past_the_end_is_empty_and_still_counts(client, big, tool, offset):
    page = records(client, tool, offset=offset)
    assert "cut" not in page
    for name in PAGED[tool]:
        assert page[name] == []
        assert page["total"][name] == 5


@pytest.mark.parametrize("tool", DATED)
def test_a_one_day_window_holds_that_day(client, big, tool):
    page = records(client, tool, since=ago(2), until=ago(2))
    for name in PAGED[tool]:
        assert [r["date"] for r in page[name]] == [ago(2)]


def test_no_stored_document_has_appeared_that_the_tools_were_not_told_about():
    """A new side file needs a tool, or a deliberate line here saying why not."""
    stored = {getattr(store, n) for n in dir(store) if n.endswith("BLOB_NAME")}
    assert stored == {store.BLOB_NAME, store.CHAT_BLOB_NAME, store.GARMIN_SESSION_BLOB_NAME}


def test_a_timed_finisher_is_not_also_noted_done(client):
    push = Entry("finisher", "Sled Push", note="done", seconds=90)
    squat = Entry("legs", "Squat", (SetLog(5, 50),), note="done")
    store.save(Log(sessions=(session(ago(1), "b", "A", push, squat),)))
    assert "1:30 (note" not in answer(client, "exercise_history", exercise="Sled Push")
    summary = answer(client, "training_summary")
    assert "1:30 (note" not in summary
    # Typed beside real sets, it is the lifter's own note.
    assert "5 x 50kg (note: done)" in summary


@pytest.mark.parametrize("tool", DATED)
def test_a_cut_note_says_to_keep_the_date_window(client, big, tool):
    page = records(client, tool, since=ago(3), limit=1)
    assert all("with the same arguments and offset=1" in note for note in page["cut"])


def test_history_prefers_the_prescribed_spellings_reminder_and_rope_height(client):
    old = {"cable flyes": "old seat", "Cable Flyes ": "older seat"}
    store.save(
        Log(
            blocks=(block(ago(20)),),
            exercise_notes={**old, "Cable Flyes": "new seat"},
            cable_heights={"cable flyes": "3", "Cable Flyes": "18"},
        )
    )
    said = answer(client, "exercise_history", exercise="cable flyes")
    assert "Your note: new seat" in said and "old" not in said
    assert "Rope height: 18" in said and "Rope height: 3" not in said
    plan = records(client, "training_plan")
    assert plan["exercise_notes"] == {**old, "Cable Flyes": "new seat"}
    assert plan["cable_heights"] == {"cable flyes": "3", "Cable Flyes": "18"}


def test_history_falls_back_to_other_spellings_for_each_it_lacks(client):
    store.save(
        Log(
            blocks=(block(ago(20)),),
            exercise_notes={"Cable Flyes": "new seat"},
            cable_heights={"cable flyes": "3"},
        )
    )
    said = answer(client, "exercise_history", exercise="Cable Flyes")
    assert "new seat" in said and "Rope height: 3" in said
