"""AI insight generation: the prompt shape, and the call to Gemini, never really made."""

from __future__ import annotations

import json
from datetime import date

import pytest

from health import chat, insights
from health.insights import BLOCK_ENDING_SOON_WEEKS, RECENTLY_ENDED_WEEKS, _prompt, generate_insight
from health.model import Entry, Log, SetLog
from health.settings import settings

from .factories import (
    achievement,
    block,
    condition,
    diet,
    diet_item,
    entry,
    garmin_activity,
    garmin_day,
    goal,
    insight,
    medication,
    session,
)


def test_generates_a_new_insight_when_none_exists(monkeypatch):
    monkeypatch.setattr("health.insights._complete", lambda prompt: "Solid week.")

    result = generate_insight(Log(), today=date(2026, 9, 15))

    assert result.summary == "Solid week."
    assert result.week_of == "2026-09-15"
    assert result.generated_at == "2026-09-15"


def test_generates_even_when_the_last_insight_was_just_generated(monkeypatch):
    """No cooldown: running the job (or the CLI) again right away still produces one."""
    monkeypatch.setattr("health.insights._complete", lambda prompt: "Another one.")
    log = Log(insights=(insight(generated_at="2026-09-15"),))

    result = generate_insight(log, today=date(2026, 9, 15))

    assert result.summary == "Another one."


def _capture_prompts(monkeypatch) -> list[str]:
    """Every prompt sent, in order; each gets the reply "New."."""
    sent: list[str] = []

    def fake(prompt: str) -> str:
        sent.append(prompt)
        return "New."

    monkeypatch.setattr("health.insights._complete", fake)
    return sent


def test_the_previous_insight_is_sent_so_it_is_not_repeated(monkeypatch):
    sent = _capture_prompts(monkeypatch)
    log = Log(
        insights=(
            insight(id="i1", week_of="2026-09-01", summary="Oldest."),
            insight(id="i2", week_of="2026-09-08", summary="  Protein looks low.\n"),
            insight(id="i3", week_of="2026-09-08", summary="Protein still low."),
        )
    )

    generate_insight(log, today=date(2026, 9, 15))

    assert sent[0].endswith(
        "\n\nThe previous summary (2026-09-08), not to repeat:\nProtein still low."
    )
    assert "Oldest." not in sent[0]
    assert "Protein looks low." not in sent[0]


def test_the_first_insight_has_no_previous_section(monkeypatch):
    sent = _capture_prompts(monkeypatch)

    generate_insight(Log(), today=date(2026, 9, 15))

    assert "previous summary" not in sent[0]


def test_an_old_or_empty_previous_insight_is_not_sent(monkeypatch):
    sent = _capture_prompts(monkeypatch)

    # 2026-09-15 less 14 days is 2026-09-01: the day before is too old.
    generate_insight(Log(insights=(insight(week_of="2026-08-31"),)), today=date(2026, 9, 15))
    generate_insight(Log(insights=(insight(summary="  \n"),)), today=date(2026, 9, 15))
    generate_insight(Log(insights=(insight(week_of="2026-09-01"),)), today=date(2026, 9, 15))

    assert "previous summary" not in sent[0]
    assert "previous summary" not in sent[1]
    assert "The previous summary (2026-09-01)" in sent[2]


def test_prompt_includes_recent_sessions_and_excludes_old_ones():
    log = Log(
        sessions=(
            session("2026-09-14", "b", "A", entry("Cable Flyes", "chest", (10, 7.5))),
            session("2026-08-01", "b", "A", entry("Old Move", "chest", (10, 5.0))),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert "Cable Flyes" in prompt
    assert "Old Move" not in prompt


def test_prompt_shows_reps_and_weight_for_every_set():
    """A set count alone hides a stall; the reps at each weight are what show one."""
    log = Log(
        sessions=(
            session(
                "2026-09-14",
                "b",
                "A",
                entry("DB Step Ups", "legs", (10, 24.0), (10, 24.0), (6, 24.0)),
                entry("Lat Pulldown", "back", (10, 60.0), (8, 65.0)),
                entry("Pull-ups", "back", (8, 0.0), (6, 0.0)),
            ),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert "DB Step Ups (10/10/6 x 24kg)" in prompt
    assert "Lat Pulldown (10 x 60kg, 8 x 65kg)" in prompt
    assert "Pull-ups (8/6 reps)" in prompt


def test_prompt_includes_active_conditions_with_their_start_but_not_long_resolved_ones():
    log = Log(
        conditions=(
            condition(id="c1", body_part="lower back", status="active", note="from deadlifts"),
            condition(id="c2", body_part="knee", status="resolved", resolved="2026-07-01"),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert "- lower back (since 2026-09-01): from deadlifts" in prompt
    assert "knee" not in prompt
    assert "Resolved in the last" not in prompt


def test_prompt_lists_conditions_resolved_recently_newest_first():
    log = Log(
        conditions=(
            condition(id="c1", body_part="knee", status="resolved", resolved="2026-09-01"),
            condition(id="c2", body_part="shoulder", status="resolved", resolved="2026-09-10"),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert (
        "Active injuries/conditions to avoid aggravating:\n- none\n"
        f"Resolved in the last {RECENTLY_ENDED_WEEKS} weeks (build back gradually):\n"
        "- shoulder (since 2026-09-01), resolved 2026-09-10\n"
        "- knee (since 2026-09-01), resolved 2026-09-01"
    ) in prompt


def test_a_recently_resolved_condition_keeps_its_note():
    log = Log(
        conditions=(
            condition(
                body_part="lower back",
                started="2026-08-01",
                status="resolved",
                resolved="2026-09-10",
                note="from deadlifts",
            ),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert "- lower back (since 2026-08-01), resolved 2026-09-10: from deadlifts" in prompt


def test_a_condition_resolved_exactly_at_the_window_edge_is_still_listed():
    # 2026-09-15 less six weeks is 2026-08-04: that day is in, the day before out.
    log = Log(
        conditions=(
            condition(id="c1", body_part="knee", status="resolved", resolved="2026-08-04"),
            condition(id="c2", body_part="wrist", status="resolved", resolved="2026-08-03"),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert "- knee (since 2026-09-01), resolved 2026-08-04" in prompt
    assert "wrist" not in prompt


def test_prompt_includes_active_goals_but_not_achieved_ones():
    log = Log(
        goals=(
            goal(id="g1", title="Bench 100kg", status="active"),
            goal(id="g2", title="Squat 120kg", status="achieved"),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert "Bench 100kg" in prompt
    assert "Squat 120kg" not in prompt


def test_prompt_includes_achievements_logged_that_week():
    log = Log(achievements=(achievement(date="2026-09-14", title="Ran a 5k"),))
    prompt = _prompt(log, date(2026, 9, 15))
    assert "Ran a 5k" in prompt


def test_prompt_says_no_block_when_none_started():
    prompt = _prompt(Log(), date(2026, 9, 15))
    assert "Current training block:\n- none" in prompt


def test_prompt_includes_current_block_week_when_not_ending_soon():
    log = Log(blocks=(block("2026-08-01", weeks=8),))
    prompt = _prompt(log, date(2026, 8, 15))
    assert "Test block, week 3 of 8" in prompt
    assert "(due for rotation)" not in prompt
    assert "ending soon" not in prompt


def test_prompt_does_not_flag_ending_soon_with_weeks_of_headroom():
    log = Log(
        blocks=(block("2026-07-01", weeks=8),),
        sessions=(
            session("2026-08-10", "2026-07-01", "A", entry("Bench Press", "chest", (8, 60.0))),
        ),
    )
    prompt = _prompt(log, date(2026, 8, 5))
    assert "ending soon" not in prompt
    assert "chest:" not in prompt


def test_prompt_flags_block_ending_soon_with_recent_slot_progression():
    assert BLOCK_ENDING_SOON_WEEKS == 1
    log = Log(
        blocks=(block("2026-07-01", weeks=8),),
        sessions=(
            session("2026-08-10", "2026-07-01", "A", entry("Bench Press", "chest", (8, 60.0))),
        ),
    )
    prompt = _prompt(log, date(2026, 8, 19))
    assert "week 8 of 8" in prompt
    assert "ending soon" in prompt
    assert "chest: 2026-08-10 Bench Press (8x60.0kg)" in prompt


def test_prompt_flags_an_overdue_block_as_due_and_ending_soon():
    log = Log(blocks=(block("2026-06-01", weeks=8),))
    prompt = _prompt(log, date(2026, 9, 15))
    assert "(due for rotation)" in prompt
    assert "ending soon" in prompt


def test_prompt_omits_the_garmin_section_when_nothing_has_ever_synced():
    prompt = _prompt(Log(), date(2026, 9, 15))
    assert "Garmin" not in prompt


def test_prompt_includes_recent_garmin_activity_with_its_zone_breakdown():
    log = Log(
        garmin_activities=(
            garmin_activity(
                date="2026-09-14",
                activity_type="running",
                duration_seconds=1800,
                avg_hr=140,
                max_hr=165,
                zone_seconds=(60, 300, 900, 480, 60),
            ),
            garmin_activity(id="old", date="2026-08-01", activity_type="cycling"),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert "2026-09-14 running: 30 min, avg 140 bpm, max 165 bpm" in prompt
    assert "Z2 5m" in prompt
    assert "heart rate zones are % of heart rate reserve" in prompt
    assert "2026-08-01" not in prompt  # outside the 7-day window


def test_prompt_includes_recovery_averages_from_recent_garmin_days():
    log = Log(
        garmin_days=(
            garmin_day(date="2026-09-13", steps=8000, resting_hr=54, sleep_seconds=27000),
            garmin_day(date="2026-09-14", steps=10000, resting_hr=56, sleep_seconds=25200),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert "average 9000 steps/day" in prompt
    assert "average resting heart rate 55 bpm" in prompt
    assert "average sleep 435m/night" in prompt


def test_prompt_notes_no_activities_when_only_days_are_synced():
    log = Log(garmin_days=(garmin_day(date="2026-09-14"),))
    prompt = _prompt(log, date(2026, 9, 15))
    assert "no activities logged" in prompt


def test_prompt_lists_food_then_drinks_most_often_first():
    log = Log(
        diet_items=(
            diet_item(id="i1", name="Takeaway", days_per_week=0, note="Fridays"),
            diet_item(id="i2", name="Porridge", amount="one bowl"),
            diet_item(id="i3", name="Beer", kind="drink", days_per_week=2, amount="2 pints"),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert (
        "Typical diet (food and drink in a usual week):\n"
        "Food:\n"
        "- Porridge (one bowl): every day\n"
        "- Takeaway: less than weekly; Fridays\n"
        "Drinks:\n"
        "- Beer (2 pints): 2 days a week\n"
    ) in prompt


def test_prompt_gives_a_diet_item_s_start_and_recent_stops():
    log = Log(
        diet_items=(
            diet_item(id="i1", name="Coffee", kind="drink", since="2026-09-01"),
            diet_item(
                id="i2",
                name="Beer",
                kind="drink",
                days_per_week=2,
                amount="2 pints",
                stopped="2026-09-10",
            ),
            diet_item(id="i3", name="Cola", kind="drink", stopped="2026-07-01"),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert (
        "Drinks:\n- Coffee: every day (since 2026-09-01)\n"
        f"Stopped in the last {RECENTLY_ENDED_WEEKS} weeks:\n"
        "- Beer (2 pints), 2 days a week: stopped 2026-09-10"
    ) in prompt
    assert "Cola" not in prompt


def test_a_diet_with_everything_stopped_says_none_then_what_stopped():
    log = Log(diet_items=(diet_item(name="Beer", kind="drink", stopped="2026-09-10"),))
    prompt = _prompt(log, date(2026, 9, 15))
    assert (
        "Typical diet (food and drink in a usual week):\n- none recorded\n"
        f"Stopped in the last {RECENTLY_ENDED_WEEKS} weeks:\n- Beer, every day: stopped 2026-09-10"
    ) in prompt


def test_prompt_says_when_no_diet_or_medication_is_recorded():
    prompt = _prompt(Log(), date(2026, 9, 15))
    assert "Typical diet (food and drink in a usual week):\n- none recorded" in prompt
    assert "Current medication and supplements:\n- none" in prompt


def test_prompt_includes_current_medication_with_its_start_but_not_long_stopped():
    log = Log(
        medications=(
            medication(id="m1", name="Creatine", dose="5 g", frequency="daily", note="am"),
            medication(id="m2", name="Ibuprofen", status="stopped", stopped="2026-07-01"),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert "- Creatine 5 g daily (since 2026-09-01): am" in prompt
    assert "Ibuprofen" not in prompt
    assert "Stopped in the last" not in prompt


def test_prompt_leaves_the_start_out_when_none_was_given():
    log = Log(medications=(medication(name="Vitamin D", dose="", frequency="", started=""),))
    assert "- Vitamin D\n" in _prompt(log, date(2026, 9, 15))


def test_prompt_lists_medication_stopped_recently_newest_first():
    log = Log(
        medications=(
            medication(
                id="m1", name="Ibuprofen", dose="400 mg", status="stopped", stopped="2026-09-01"
            ),
            medication(
                id="m2", name="Propranolol", dose="", status="stopped", stopped="2026-09-12"
            ),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert (
        "Current medication and supplements:\n- none\n"
        f"Stopped in the last {RECENTLY_ENDED_WEEKS} weeks:\n"
        "- Propranolol: stopped 2026-09-12\n- Ibuprofen 400 mg: stopped 2026-09-01"
    ) in prompt


def test_a_description_from_before_the_list_is_still_sent_and_stays_one_item():
    log = Log(diet=(diet(since="2026-11-22", description="Breakfast: oats\r\n\nLunch: wrap\n"),))
    prompt = _prompt(log, date(2026, 11, 22))
    assert (
        "Described in words before the list (from 2026-11-22):\n- Breakfast: oats\n  Lunch: wrap\n"
    ) in prompt


def test_only_the_latest_old_description_is_sent_under_its_own_heading_with_figures():
    """An older one was replaced by it, and inside the drinks list it would read as a drink."""
    log = Log(
        diet_items=(diet_item(name="Coffee", kind="drink"),),
        diet=(
            diet(id="old", since="2026-01-01", description="pasta every night"),
            diet(id="now", since="2026-11-01", description="oats", calories=2400, protein_g=160),
        ),
    )
    prompt = _prompt(log, date(2026, 11, 22))
    assert "pasta" not in prompt
    assert (
        "Drinks:\n- Coffee: every day\n"
        "Described in words before the list (from 2026-11-01):\n- oats\n"
        "- a typical day: ~2400 kcal, ~160 g protein\n"
    ) in prompt


def test_prompt_gives_their_age_from_the_garmin_birth_date():
    prompt = _prompt(Log(birth_date="1986-03-14"), date(2026, 11, 25))
    assert prompt.startswith("Their age: 40.")


def test_prompt_leaves_age_out_before_a_sync_has_read_it():
    assert "Their age" not in _prompt(Log(), date(2026, 11, 25))


def test_a_medication_stopped_then_restarted_is_listed_only_as_current():
    log = Log(
        medications=(
            medication(id="m1", name="creatine", status="stopped", stopped="2026-09-01"),
            medication(id="m2", name="Creatine", started="2026-09-08"),
        )
    )
    prompt = _prompt(log, date(2026, 9, 15))
    assert "- Creatine 5 g daily (since 2026-09-08)" in prompt
    assert "Stopped in the last" not in prompt


def _hard(reps: int = 11, weight: float = 40.0, name: str = "Cable Flyes") -> Entry:
    return Entry(slot="chest", exercise=name, sets=(SetLog(reps, weight),), struggled=True)


def test_the_prompt_marks_a_struggled_session_and_says_not_to_go_heavier():
    log = Log(sessions=(session("2026-09-14", "b", "A", _hard()),))
    prompt = _prompt(log, date(2026, 9, 15))
    assert "- 2026-09-14 (A): Cable Flyes (11 x 40kg, struggled)" in prompt
    assert (
        "Struggled with last time (don't suggest going heavier on these):\n"
        "- Cable Flyes: 11 x 40kg on 2026-09-14"
    ) in prompt


def test_a_struggle_older_than_the_week_is_still_said_until_the_exercise_is_done_again():
    log = Log(sessions=(session("2026-08-01", "b", "A", _hard()),))
    assert "- Cable Flyes: 11 x 40kg on 2026-08-01" in _prompt(log, date(2026, 9, 15))

    again = entry("cable flyes ", "chest", (12, 40.0))
    log = log.with_session(session("2026-09-14", "b", "A", again))
    assert "Struggled" not in _prompt(log, date(2026, 9, 15))


def test_another_spelling_in_the_same_session_does_not_drop_the_struggle():
    """History marks that session struggled, so the insight and Chat must still be told."""
    again = entry("cable flyes", "chest", (10, 40.0))
    log = Log(sessions=(session("2026-09-14", "b", "A", _hard(), again),))
    assert "don't suggest going heavier" in _prompt(log, date(2026, 9, 15))


# --- the call to Gemini ------------------------------------------------------


def _reply(*parts: dict[str, object], finish: str = "STOP") -> dict[str, object]:
    return {"candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": finish}]}


@pytest.fixture
def gemini(monkeypatch):
    """Requests passed to urlopen, captured instead of sent; set `.reply` to choose the answer."""

    class _Gemini:
        def __init__(self):
            self.reply = _reply({"text": "Solid week."})
            self.requests = []
            self.timeouts = []

        def body(self):
            return json.loads(self.requests[-1].data)

    fake = _Gemini()

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self):
            return json.dumps(fake.reply).encode()

    def _urlopen(request, timeout):
        fake.requests.append(request)
        fake.timeouts.append(timeout)
        return _Response()

    monkeypatch.setattr("urllib.request.urlopen", _urlopen)
    monkeypatch.setattr(insights, "google_auth_headers", lambda: {"authorization": "Bearer tok"})
    monkeypatch.setenv("GCP_PROJECT", "test-project")
    settings.cache_clear()
    return fake


def _user(text: str) -> list[dict[str, str]]:
    return [{"role": "user", "content": text}]


def test_the_model_is_called_in_the_eu_as_the_projects_identity(gemini):
    assert insights.complete(_user("hi")) == "Solid week."

    (request,) = gemini.requests
    assert request.get_method() == "POST"
    assert request.full_url == (
        "https://aiplatform.eu.rep.googleapis.com/v1/projects/test-project/locations/eu"
        "/publishers/google/models/gemini-3.5-flash-lite:generateContent"
    )
    assert request.get_header("Authorization") == "Bearer tok"
    assert request.get_header("Content-type") == "application/json"
    assert gemini.timeouts == [60]


def test_no_project_is_refused_before_any_credential_or_network_call(gemini, monkeypatch):
    monkeypatch.delenv("GCP_PROJECT")
    settings.cache_clear()
    monkeypatch.setattr(insights, "google_auth_headers", lambda: pytest.fail("asked for a token"))

    with pytest.raises(RuntimeError, match="GCP_PROJECT"):
        insights.complete(_user("hi"))
    assert gemini.requests == []


def test_messages_are_sent_in_geminis_shape(gemini):
    insights.complete(
        [
            {"role": "system", "content": "Be kind."},
            {"role": "system", "content": "The log."},
            {"role": "user", "content": "How am I doing?"},
            {"role": "assistant", "content": "Well."},
            {"role": "user", "content": "Really?"},
        ]
    )

    assert gemini.body() == {
        "systemInstruction": {"parts": [{"text": "Be kind.\n\nThe log."}]},
        "contents": [
            {"role": "user", "parts": [{"text": "How am I doing?"}]},
            {"role": "model", "parts": [{"text": "Well."}]},
            {"role": "user", "parts": [{"text": "Really?"}]},
        ],
        "generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}},
    }


def test_leading_assistant_turns_are_dropped(gemini):
    assistant = {"role": "assistant", "content": "Earlier reply."}

    insights.complete([assistant, assistant, *_user("And now?")])

    assert gemini.body()["contents"] == [{"role": "user", "parts": [{"text": "And now?"}]}]


def test_a_long_chat_still_starts_with_the_users_turn(gemini):
    history = tuple(
        chat.Message(role="user" if i % 2 == 0 else "assistant", content=f"m{i}", at="")
        for i in range(chat.CONTEXT_MESSAGES + 10)
    )

    conversation = chat.send(Log(), history, "latest", today=date(2026, 9, 15))

    contents = gemini.body()["contents"]
    assert len(contents) == chat.CONTEXT_MESSAGES - 1
    assert contents[0] == {"role": "user", "parts": [{"text": "m12"}]}
    assert contents[-1] == {"role": "user", "parts": [{"text": "latest"}]}
    assert conversation[-1].content == "Solid week."


def test_the_reply_is_every_text_part_without_the_thinking(gemini):
    gemini.reply = _reply(
        {"text": "Let me think.", "thought": True},
        {"text": " Solid "},
        {"text": "week.\n", "thoughtSignature": "c2ln"},
    )
    assert insights.complete(_user("hi")) == "Solid week."


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        ({"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}, "PROHIBITED_CONTENT"),
        ({}, "no candidates"),
        (_reply({"text": "private reply"}, finish="MAX_TOKENS"), "MAX_TOKENS"),
        ({"candidates": [{"finishReason": "SAFETY"}]}, "SAFETY"),
        ({"candidates": [{"content": {"parts": [{"text": "private reply"}]}}]}, "no finish reason"),
        (_reply({"text": " \n"}), "empty"),
        (_reply({"text": "private reply", "thought": True}), "empty"),
        ({"candidates": [{"finishReason": "STOP"}]}, "empty"),
    ],
)
def test_an_unusable_reply_raises_without_quoting_it_or_the_prompt(gemini, reply, reason):
    gemini.reply = reply

    with pytest.raises(RuntimeError, match=reason) as raised:
        insights.complete(_user("private prompt"))
    assert "private" not in str(raised.value)
