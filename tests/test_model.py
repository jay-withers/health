"""The log document: round-tripping, and the queries the pages depend on."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date

import pytest

from health.model import DEFAULT_SLOTS, Log, SetLog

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
    garmin_fitness,
    goal,
    insight,
    medication,
    session,
)


def test_round_trips_through_json():
    log = Log(
        blocks=(block(),),
        sessions=(session("2026-09-15", "2026-09-01", "A", entry()),),
        achievements=(achievement(),),
        conditions=(condition(),),
        diet_items=(
            diet_item(id="i2", kind="drink", since="2026-09-01", stopped="2026-09-10"),
            diet_item(amount="one bowl", note="am"),
        ),
        diet=(diet(calories=2400, protein_g=160),),
        medications=(medication(note="with breakfast"),),
        goals=(goal(),),
        insights=(insight(),),
        garmin_activities=(garmin_activity(),),
        garmin_days=(garmin_day(hrv_ms=58, hrv_status="BALANCED", sleep_score=85, stress_avg=31),),
        garmin_fitness=(garmin_fitness(),),
        garmin_synced_at="2026-09-15T07:00:00+00:00",
    )
    assert Log.from_json(log.to_json()) == log


def test_an_empty_document_reads_as_an_empty_log():
    assert Log.from_json('{"schema": 1}') == Log(slots=DEFAULT_SLOTS)


def test_a_future_schema_is_refused_rather_than_overwritten():
    """A newer deployment must not silently discard a history it cannot read."""
    with pytest.raises(ValueError, match="schema 99"):
        Log.from_json('{"schema": 99}')


def test_missing_fields_cost_only_themselves():
    """The document can be hand-edited in the portal; it should survive that."""
    log = Log.from_json('{"blocks": [{"id": "x"}], "sessions": [{"date": "2026-01-01"}]}')
    assert log.blocks[0].id == "x"
    assert log.blocks[0].weeks == 8
    assert log.sessions[0].entries == ()


def test_current_block_is_the_most_recently_started():
    log = Log(blocks=(block("2026-09-01"), block("2026-10-27"), block("2026-06-02")))
    assert log.current_block is not None
    assert log.current_block.id == "2026-10-27"


def test_last_entry_finds_the_most_recent_performance():
    log = Log(
        sessions=(
            session("2026-09-01", "b", "A", entry("Flyes", "chest", (10, 5.0))),
            session("2026-09-15", "b", "A", entry("Flyes", "chest", (12, 7.5))),
            session("2026-09-08", "b", "A", entry("Flyes", "chest", (11, 6.0))),
        )
    )
    found = log.last_entry("Flyes")
    assert found is not None
    found_entry, when = found
    assert when == "2026-09-15"
    assert found_entry.sets[0].weight == 7.5


def test_last_entry_skips_entries_with_no_sets():
    """A ticked-off finisher is a record of attendance, not a load to progress."""
    log = Log(
        sessions=(
            session("2026-09-01", "b", "A", entry("Flyes", "chest", (10, 5.0))),
            session("2026-09-15", "b", "A", entry("Flyes", "chest")),
        )
    )
    found = log.last_entry("Flyes")
    assert found is not None
    assert found[1] == "2026-09-01"


def test_history_is_keyed_on_the_slot_not_the_exercise():
    """The whole reason the slot is stored: a rotation must not reset the record."""
    log = Log(
        sessions=(
            session("2026-09-15", "b1", "A", entry("Cable Flyes", "chest", (12, 7.5))),
            session("2026-10-28", "b2", "A", entry("Incline DB Press", "chest", (11, 20.0))),
        )
    )
    rows = log.history("chest")
    assert [r[1] for r in rows] == ["Cable Flyes", "Incline DB Press"]
    # Oldest first, which is the order a chart wants.
    assert [r[0] for r in rows] == ["2026-09-15", "2026-10-28"]


def test_history_reports_the_heaviest_set():
    log = Log(
        sessions=(session("2026-09-15", "b", "A", entry("x", "chest", (12, 20.0), (8, 25.0))),)
    )
    assert log.history("chest")[0][2] == SetLog(reps=8, weight=25.0)


def test_history_breaks_a_weight_tie_on_reps():
    log = Log(
        sessions=(session("2026-09-15", "b", "A", entry("x", "chest", (10, 20.0), (12, 20.0))),)
    )
    assert log.history("chest")[0][2] == SetLog(reps=12, weight=20.0)


def test_garmin_activity_round_trips_both_zone_sets():
    activity = garmin_activity(
        max_zone_seconds=(1, 2, 3, 4, 5), max_zone_low_bpm=(10, 20, 30, 40, 50)
    )
    again = type(activity).from_json(activity.to_json())
    assert again == activity


def test_with_session_appends_and_never_replaces():
    """Append-only is the one property the spreadsheet did not have."""
    log = Log(sessions=(session("2026-09-15"),))
    grown = log.with_session(session("2026-09-15"))
    assert len(grown.sessions) == 2
    assert len(log.sessions) == 1  # frozen; the original is untouched


def test_without_entry_takes_one_exercise_out_of_one_session():
    flyes, rows = entry("Cable Flyes", "chest", (12, 7.5)), entry("Rows", "back", (10, 30))
    others = (
        session("2026-09-14", "2026-09-01", "A", flyes),
        session("2026-09-15", "2026-09-01", "B", flyes),
    )
    log = Log(sessions=(*others, session("2026-09-15", "2026-09-01", "A", flyes, rows)))
    left = log.without_entry("2026-09-15", "A", "Cable Flyes")
    assert left.sessions == (*others, session("2026-09-15", "2026-09-01", "A", rows))


def test_without_entry_touches_only_the_session_that_is_shown():
    """Two for one date and day is a broken rule, but an old log may hold it."""
    flyes = entry("Cable Flyes", "chest", (12, 7.5))
    second = session("2026-09-15", "2026-07-01", "A", flyes)
    log = Log(sessions=(session("2026-09-15", "2026-09-01", "A", flyes), second))
    assert log.without_entry("2026-09-15", "A", "Cable Flyes").sessions == (second,)


def test_without_entry_drops_a_session_left_empty():
    flyes = entry("Cable Flyes", "chest", (12, 7.5))
    kept = session("2026-09-14", "2026-09-01", "A", flyes)
    log = Log(sessions=(kept, session("2026-09-15", "2026-09-01", "A", flyes)))
    assert log.without_entry("2026-09-15", "A", "Cable Flyes").sessions == (kept,)


def test_with_block_replaces_by_id():
    log = Log(blocks=(block("2026-09-01", exercise(name="Old")),))
    updated = log.with_block(block("2026-09-01", exercise(name="New")))
    assert len(updated.blocks) == 1
    assert updated.blocks[0].days["A"].exercises[0].name == "New"


def test_ensuring_slot_adds_an_unseen_slot():
    log = Log()
    grown = log.ensuring_slot("mobility")
    assert "mobility" in grown.slots
    assert "mobility" not in log.slots  # frozen; the original is untouched


def test_ensuring_slot_does_not_duplicate_a_known_slot():
    log = Log()
    assert log.ensuring_slot("chest").slots.count("chest") == 1


def test_ensuring_slot_ignores_a_blank_slot():
    log = Log()
    assert log.ensuring_slot("").slots == log.slots


def test_with_achievement_appends_a_new_one():
    log = Log(achievements=(achievement(id="a1"),))
    grown = log.with_achievement(achievement(id="a2"))
    assert len(grown.achievements) == 2
    assert len(log.achievements) == 1  # frozen; the original is untouched


def test_with_achievement_replaces_by_id():
    """Editing an achievement is resubmitting the same id with new fields."""
    log = Log(achievements=(achievement(id="a1", title="Old title"),))
    edited = log.with_achievement(achievement(id="a1", title="New title"))
    assert len(edited.achievements) == 1
    assert edited.achievements[0].title == "New title"


def test_without_achievement_removes_by_id():
    log = Log(achievements=(achievement(id="a1"), achievement(id="a2")))
    shrunk = log.without_achievement("a1")
    assert [a.id for a in shrunk.achievements] == ["a2"]


def test_with_condition_replaces_by_id():
    """Resolving a condition is resubmitting the same id with a new status."""
    log = Log(conditions=(condition(id="c1", status="active"),))
    resolved = log.with_condition(condition(id="c1", status="resolved", resolved="2026-09-20"))
    assert len(resolved.conditions) == 1
    assert resolved.conditions[0].status == "resolved"
    assert resolved.conditions[0].resolved == "2026-09-20"


def test_without_condition_removes_by_id():
    log = Log(conditions=(condition(id="c1"), condition(id="c2")))
    shrunk = log.without_condition("c1")
    assert [c.id for c in shrunk.conditions] == ["c2"]


def test_with_goal_replaces_by_id():
    """Achieving a goal is resubmitting the same id with a new status."""
    log = Log(goals=(goal(id="g1", status="active"),))
    achieved = log.with_goal(goal(id="g1", status="achieved"))
    assert len(achieved.goals) == 1
    assert achieved.goals[0].status == "achieved"


def test_without_goal_removes_by_id():
    log = Log(goals=(goal(id="g1"), goal(id="g2")))
    shrunk = log.without_goal("g1")
    assert [g.id for g in shrunk.goals] == ["g2"]


def test_with_insight_appends():
    log = Log(insights=(insight(id="i1"),))
    grown = log.with_insight(insight(id="i2"))
    assert len(grown.insights) == 2
    assert len(log.insights) == 1  # frozen; the original is untouched


def test_without_insight_removes_by_id():
    log = Log(insights=(insight(id="i1"), insight(id="i2")))
    shrunk = log.without_insight("i1")
    assert [i.id for i in shrunk.insights] == ["i2"]


def test_with_garmin_sync_merges_new_records_and_dedupes_existing_ones():
    log = Log(
        garmin_activities=(garmin_activity(id="a1", date="2026-09-10"),),
        garmin_days=(garmin_day(date="2026-09-10", steps=1000),),
    )
    updated = log.with_garmin_sync(
        activities=[
            garmin_activity(id="a1", date="2026-09-10", avg_hr=150),
            garmin_activity(id="a2", date="2026-09-12"),
        ],
        days=[garmin_day(date="2026-09-12", steps=2000)],
        keep_since="2026-08-01",
    )
    assert [a.id for a in updated.garmin_activities] == ["a1", "a2"]
    assert updated.garmin_activities[0].avg_hr == 150  # replaced, not duplicated
    assert [d.date for d in updated.garmin_days] == ["2026-09-10", "2026-09-12"]


def test_with_garmin_sync_prunes_anything_older_than_keep_since():
    log = Log(
        garmin_activities=(garmin_activity(id="old", date="2026-08-01"),),
        garmin_days=(garmin_day(date="2026-08-01"),),
    )
    updated = log.with_garmin_sync(activities=[], days=[], keep_since="2026-09-01")
    assert updated.garmin_activities == ()
    assert updated.garmin_days == ()


def test_with_garmin_sync_records_when_it_ran():
    log = Log()
    updated = log.with_garmin_sync(
        activities=[], days=[], keep_since="2026-08-01", synced_at="2026-09-15T07:00:00+00:00"
    )
    assert updated.garmin_synced_at == "2026-09-15T07:00:00+00:00"


def test_with_garmin_sync_keeps_the_previous_timestamp_if_none_is_given():
    log = Log(garmin_synced_at="2026-09-15T07:00:00+00:00")
    updated = log.with_garmin_sync(activities=[], days=[], keep_since="2026-08-01")
    assert updated.garmin_synced_at == "2026-09-15T07:00:00+00:00"


def test_with_garmin_sync_merges_and_dedupes_fitness_readings():
    log = Log(garmin_fitness=(garmin_fitness(date="2026-09-10", vo2max=50.0),))
    updated = log.with_garmin_sync(
        activities=[],
        days=[],
        keep_since="2026-08-01",
        fitness=[
            garmin_fitness(date="2026-09-10", vo2max=51.0),
            garmin_fitness(date="2026-09-15", vo2max=52.0),
        ],
    )
    assert [f.date for f in updated.garmin_fitness] == ["2026-09-10", "2026-09-15"]
    assert updated.garmin_fitness[0].vo2max == 51.0  # replaced, not duplicated


def test_with_garmin_sync_prunes_fitness_readings_older_than_keep_since():
    log = Log(garmin_fitness=(garmin_fitness(date="2026-08-01"),))
    updated = log.with_garmin_sync(activities=[], days=[], keep_since="2026-09-01")
    assert updated.garmin_fitness == ()


def test_with_garmin_sync_defaults_to_no_fitness_change():
    """A caller that doesn't pass `fitness` (e.g. an older test) must not wipe
    out fitness readings a previous sync recorded."""
    log = Log(garmin_fitness=(garmin_fitness(date="2026-09-10"),))
    updated = log.with_garmin_sync(activities=[], days=[], keep_since="2026-08-01")
    assert updated.garmin_fitness == log.garmin_fitness


def test_latest_garmin_fitness_is_the_most_recent_entry():
    log = Log(
        garmin_fitness=(
            garmin_fitness(date="2026-09-10", vo2max=50.0),
            garmin_fitness(date="2026-09-15", vo2max=52.0),
        )
    )
    assert log.latest_garmin_fitness is not None
    assert log.latest_garmin_fitness.vo2max == 52.0


def test_latest_garmin_fitness_is_none_before_any_reading():
    assert Log().latest_garmin_fitness is None


def test_latest_garmin_day_is_the_most_recently_synced_one():
    log = Log(
        garmin_days=(
            garmin_day(date="2026-09-10", steps=1000),
            garmin_day(date="2026-09-15", steps=2000),
        )
    )
    assert log.latest_garmin_day is not None
    assert log.latest_garmin_day.steps == 2000


def test_latest_garmin_day_is_none_before_any_sync():
    assert Log().latest_garmin_day is None


def test_garmin_hrv_since_excludes_nights_with_no_reading():
    log = Log(
        garmin_days=(
            garmin_day(date="2026-09-10", hrv_ms=60),
            garmin_day(date="2026-09-11", hrv_ms=0),  # not worn overnight
            garmin_day(date="2026-09-12", hrv_ms=58),
        )
    )
    assert [d.date for d in log.garmin_hrv_since("2026-09-01")] == ["2026-09-10", "2026-09-12"]


def test_garmin_zone_seconds_since_sums_across_activities_on_or_after_cutoff():
    log = Log(
        garmin_activities=(
            garmin_activity(date="2026-09-01", zone_seconds=(10, 20, 30, 40, 50)),
            garmin_activity(date="2026-09-10", zone_seconds=(1, 2, 3, 4, 5)),
        )
    )
    assert log.garmin_zone_seconds_since("2026-09-05") == (0, 2, 3, 4, 5)
    assert log.garmin_zone_seconds_since("2026-08-01") == (0, 22, 33, 44, 55)


def test_garmin_zone_seconds_since_ignores_a_failed_zone_fetch():
    """`zone_seconds=()` (the per-activity detail call failed) contributes nothing."""
    log = Log(garmin_activities=(garmin_activity(zone_seconds=()),))
    assert log.garmin_zone_seconds_since("2026-01-01") == (0, 0, 0, 0, 0)


def test_garmin_zone_seconds_since_counts_every_activity_type():
    """Not runs only — a lift or ride's zones 2-5 count the same as a run's."""
    log = Log(
        garmin_activities=(
            garmin_activity(id="a1", activity_type="running", zone_seconds=(1, 2, 3, 4, 5)),
            garmin_activity(id="a2", activity_type="cycling", zone_seconds=(10, 20, 30, 40, 50)),
            garmin_activity(
                id="a3",
                activity_type="strength_training",
                zone_seconds=(10, 20, 30, 40, 50),
            ),
        )
    )
    assert log.garmin_zone_seconds_since("2026-01-01") == (0, 42, 63, 84, 105)


def test_garmin_zone_seconds_since_excludes_zone_one():
    """Zone 1 is mostly rest between sets or warm-up drift, not training effort."""
    log = Log(garmin_activities=(garmin_activity(zone_seconds=(999, 1, 1, 1, 1)),))
    assert log.garmin_zone_seconds_since("2026-01-01") == (0, 1, 1, 1, 1)


def test_garmin_running_distance_since_sums_only_runs_on_or_after_cutoff():
    log = Log(
        garmin_activities=(
            garmin_activity(id="a1", date="2026-09-01", distance_meters=5000),
            garmin_activity(id="a2", date="2026-09-10", distance_meters=10000),
            garmin_activity(
                id="a3", date="2026-09-10", activity_type="cycling", distance_meters=20000
            ),
        )
    )
    assert log.garmin_running_distance_since("2026-09-05") == (10000, 1)
    assert log.garmin_running_distance_since("2026-08-01") == (15000, 2)


def test_garmin_running_distance_between_sums_runs_inside_the_range_inclusive():
    log = Log(
        garmin_activities=(
            garmin_activity(id="a1", date="2026-09-05", distance_meters=5000),
            garmin_activity(id="a2", date="2026-09-10", distance_meters=1000),
            garmin_activity(id="a3", date="2026-09-11", distance_meters=999999),
            garmin_activity(
                id="a4", date="2026-09-08", activity_type="cycling", distance_meters=20000
            ),
        )
    )
    assert log.garmin_running_distance_between("2026-09-05", "2026-09-10") == (6000, 2)


def test_garmin_running_distance_since_counts_treadmill_runs_too():
    """A treadmill run is its own activity type and still counts as running."""
    log = Log(
        garmin_activities=(
            garmin_activity(id="a1", date="2026-09-01", distance_meters=5000),
            garmin_activity(
                id="a2",
                date="2026-09-10",
                activity_type="treadmill_running",
                distance_meters=8000,
            ),
            garmin_activity(
                id="a3", date="2026-09-10", activity_type="cycling", distance_meters=20000
            ),
        )
    )
    assert log.garmin_running_distance_since("2026-08-01") == (13000, 2)


def test_garmin_running_distance_between_counts_treadmill_runs_too():
    log = Log(
        garmin_activities=(
            garmin_activity(
                id="a1",
                date="2026-09-05",
                activity_type="treadmill_running",
                distance_meters=5000,
            ),
            garmin_activity(id="a2", date="2026-09-10", distance_meters=1000),
        )
    )
    assert log.garmin_running_distance_between("2026-09-01", "2026-09-10") == (6000, 2)


@pytest.mark.parametrize(
    ("today", "week", "due"),
    [
        (date(2026, 9, 1), 1, False),
        (date(2026, 9, 7), 1, False),
        (date(2026, 9, 8), 2, False),
        (date(2026, 10, 20), 8, False),
        (date(2026, 10, 27), 9, True),
    ],
)
def test_week_of_and_due(today, week, due):
    b = block("2026-09-01")
    assert b.week_of(today) == week
    assert b.due(today) is due


def test_week_of_survives_an_unparseable_start_date():
    """A hand-edited document should degrade, not raise, on a page load."""
    b = block("2026-09-01")
    b = type(b)(id=b.id, name=b.name, started="not-a-date", days=b.days)
    assert b.week_of(date(2026, 9, 19)) == 1


@pytest.mark.parametrize(
    ("low", "high", "label"),
    [
        (10, 12, "10\u201312"),
        # No width: the sheet writes a single number against some movements, and
        # `10-10` would read as a range that is not one.
        (10, 10, "10"),
        # The finisher, which takes no rep target at all.
        (0, 0, ""),
    ],
)
def test_the_rep_range_label(low, high, label):
    assert exercise(rep_low=low, rep_high=high).rep_range_label == label


# --- exercise notes: the one overwritten thing ---------------------------------


def test_an_exercise_note_replaces_the_previous_one():
    log = Log().with_exercise_note("Cable Flyes", "seat on 4")
    log = log.with_exercise_note("Cable Flyes", " seat on 5 ")
    assert log.exercise_notes == {"Cable Flyes": "seat on 5"}


def test_a_blank_exercise_note_removes_it():
    log = Log().with_exercise_note("Cable Flyes", "seat on 4").with_exercise_note("Cable Flyes", "")
    assert log.exercise_notes == {}


def test_exercise_notes_round_trip_and_default_to_none():
    log = Log().with_exercise_note("Cable Flyes", "blue handle")
    assert Log.from_json(log.to_json()).exercise_notes == {"Cable Flyes": "blue handle"}
    # A document written before notes existed has none, rather than failing.
    assert Log.from_json('{"schema": 1}').exercise_notes == {}


@pytest.mark.parametrize(
    ("seconds", "label"),
    [
        (0, ""),
        (60, "60s"),
        (90, "90s"),
        (119, "119s"),
        (120, "2 min"),
        (150, "2:30"),
        (185, "3:05"),
    ],
)
def test_rest_reads_in_seconds_then_minutes(seconds, label):
    assert exercise(rest_seconds=seconds).rest_label == label


# --- diet and medication ---------------------------------------------------------


def test_a_bare_diet_and_medication_round_trip():
    """The optional fields are left out when empty, and read back as empty."""
    log = Log(
        diet_items=(diet_item(),),
        medications=(medication(dose="", frequency="", started="", note=""),),
    )
    payload = log.to_json()
    assert '"amount"' not in payload
    assert '"dose"' not in payload
    assert Log.from_json(payload) == log


def test_a_diet_description_from_before_the_list_is_kept_until_deleted():
    """v0.52.0 stored the diet as described days. Dropping one would lose what
    was typed, and fail the deploy's round trip."""
    stored = '{"diet": [{"id": "d1", "since": "2026-11-22", "description": "oats"}]}'
    log = Log.from_json(stored)
    assert Log.from_json(log.to_json()) == log
    assert log.diet[0].description == "oats"
    assert log.without_diet("d1").diet == ()


def test_with_diet_item_replaces_by_id():
    log = Log(diet_items=(diet_item(id="i1", days_per_week=7),))
    edited = log.with_diet_item(diet_item(id="i1", days_per_week=3))
    assert [(i.id, i.days_per_week) for i in edited.diet_items] == [("i1", 3)]
    added = log.with_diet_item(diet_item(id="i2"))
    assert [i.id for i in added.diet_items] == ["i1", "i2"]


def test_a_stopped_diet_item_leaves_its_section_for_the_stopped_list():
    log = Log(
        diet_items=(
            diet_item(id="i1", name="Porridge"),
            diet_item(id="i2", name="toast", stopped="2026-09-01"),
            diet_item(id="i3", name="Beer", kind="drink", stopped="2026-09-10"),
            diet_item(id="i4", name="Bagel", stopped="2026-09-01"),
        )
    )
    assert [i.id for i in log.diet_items_of("food")] == ["i1"]
    assert log.diet_items_of("drink") == ()
    assert [i.id for i in log.stopped_diet_items] == ["i3", "i4", "i2"]


def test_without_diet_item_removes_by_id():
    log = Log(diet_items=(diet_item(id="i1"), diet_item(id="i2")))
    assert [i.id for i in log.without_diet_item("i1").diet_items] == ["i2"]


@pytest.mark.parametrize(
    "days, label",
    [(7, "every day"), (5, "5 days a week"), (1, "1 day a week"), (0, "less than weekly")],
)
def test_a_diet_item_says_how_often(days, label):
    assert diet_item(days_per_week=days).days_label == label


def test_a_diet_item_missing_its_days_reads_as_every_day_but_zero_stays_zero():
    missing = Log.from_json('{"diet_items": [{"id": "i", "name": "x"}]}')
    assert missing.diet_items[0].days_per_week == 7
    stored = '{"diet_items": [{"id": "i", "name": "x", "days_per_week": 0}]}'
    assert Log.from_json(stored).diet_items[0].days_per_week == 0


def test_with_medication_replaces_by_id():
    """Stopping a medication is resubmitting the same id with a new status."""
    log = Log(medications=(medication(id="m1"),))
    stopped = log.with_medication(medication(id="m1", status="stopped", stopped="2026-10-01"))
    assert len(stopped.medications) == 1
    assert stopped.medications[0].status == "stopped"
    assert stopped.medications[0].stopped == "2026-10-01"


def test_without_medication_removes_by_id():
    log = Log(medications=(medication(id="m1"), medication(id="m2", name="Ibuprofen")))
    assert [m.id for m in log.without_medication("m1").medications] == ["m2"]


def test_a_diet_section_is_most_often_first_then_a_to_z():
    log = Log(
        diet_items=(
            diet_item(id="1", name="toast", days_per_week=2),
            diet_item(id="2", name="Eggs", days_per_week=2),
            diet_item(id="3", name="Oats"),
            diet_item(id="4", name="Tea", kind="drink"),
        )
    )
    assert [i.name for i in log.diet_items_of("food")] == ["Oats", "Eggs", "toast"]
    assert [i.name for i in log.diet_items_of("drink")] == ["Tea"]


def test_a_stored_kind_is_kept_as_it_is():
    """Coerced on read, a stored empty kind would change in the round trip."""
    stored = '{"diet_items": [{"id": "i", "name": "x", "kind": ""}]}'
    assert Log.from_json(stored).diet_items[0].kind == ""


# --- age ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("today", "age"),
    [
        (date(2026, 3, 13), 39),  # the day before the birthday
        (date(2026, 3, 14), 40),  # the birthday itself
        (date(2026, 11, 25), 40),
    ],
)
def test_age_turns_over_on_the_birthday(today, age):
    assert Log(birth_date="1986-03-14").age_on(today) == age


def test_a_leap_day_birthday_turns_over_on_the_first_of_march():
    log = Log(birth_date="2000-02-29")
    assert log.age_on(date(2026, 2, 28)) == 25
    assert log.age_on(date(2026, 3, 1)) == 26


@pytest.mark.parametrize("birth_date", ["", "not a date", "2099-01-01"])
def test_no_age_without_a_usable_birth_date(birth_date):
    assert Log(birth_date=birth_date).age_on(date(2026, 11, 25)) is None


def test_birth_date_round_trips_through_json():
    assert Log.from_json(Log(birth_date="1986-03-14").to_json()).birth_date == "1986-03-14"


def test_with_garmin_sync_records_the_birth_date_and_keeps_it_when_none_came_back():
    log = Log().with_garmin_sync(
        activities=[], days=[], keep_since="2026-08-01", birth_date="1986-03-14"
    )
    assert log.birth_date == "1986-03-14"
    assert log.with_garmin_sync(activities=[], days=[], keep_since="2026-08-01").birth_date == (
        "1986-03-14"
    )


# --- cable exercises and struggled sessions ------------------------------------


@pytest.mark.parametrize(
    ("name", "cable"),
    [("Lean CABLE Raises", True), ("Rope Pushdowns", True), ("Leg Press", False)],
)
def test_an_exercise_never_marked_is_a_cable_one_by_its_name(name, cable):
    assert exercise(name=name).is_cable is cable


@pytest.mark.parametrize("choice", [True, False])
def test_a_cable_choice_wins_over_the_name_and_round_trips(choice):
    marked = replace(exercise(name="Leg Press" if choice else "Cable Flyes"), cable=choice)
    log = Log(blocks=(block("2026-09-01", marked),))
    stored = Log.from_json(log.to_json())
    assert stored.blocks[0].days["A"].exercises[0].is_cable is choice


def test_struggled_and_rope_heights_round_trip():
    log = Log(sessions=(session("2026-09-15", "b", "A", replace(entry(), struggled=True)),))
    log = log.with_cable_height("Cable Flyes", " 12 ")
    stored = Log.from_json(log.to_json())
    assert stored.sessions[0].entries[0].struggled
    assert stored.cable_heights == {"Cable Flyes": "12"}


def test_a_log_from_before_cables_and_struggles_gains_nothing():
    log = Log(blocks=(block(),), sessions=(session("2026-09-15", "b", "A", entry()),))
    written = log.to_json()
    assert '"cable"' not in written
    assert "struggled" not in written
    assert Log.from_json('{"schema": 1}').cable_heights == {}
    assert Log.from_json(written).blocks[0].days["A"].exercises[0].cable is None


def test_a_rope_height_of_only_spaces_removes_it():
    log = Log().with_cable_height("Cable Flyes", "7").with_cable_height("Cable Flyes", "   ")
    assert log.cable_heights == {}


def test_a_whole_log_from_before_this_writes_back_with_only_empty_heights_added():
    old = Log(
        blocks=(block(),),
        sessions=(session("2026-09-15", "2026-09-01", "A", entry("x", "chest", (12, 10.0))),),
    )
    payload = json.loads(old.to_json())
    del payload["cable_heights"]

    written = json.loads(Log.from_json(json.dumps(payload)).to_json())

    assert written.pop("cable_heights") == {}
    assert written == payload
