"""A realistic local log, for working on the app without Azure.

**The point is that the shape is identical.** This builds a `Log` and writes it
through `store.save`, so what a local run reads back has been through the same
`to_json`/`from_json` round trip as the blob — a field this forgets to set is a
field the deployed app would find missing, and the local run finds it missing
too rather than quietly rendering something the real document never contains.

The block mirrors Gym_3.xlsx in structure rather than copying it: two days,
seven slots, per-set targets inside a rep range, a finisher with no load. The
sessions are invented, and are chosen to put the session screen into every state
it has rather than to look like anyone's actual training:

- **chest** climbs inside the range, so the suggestion reads "go for one more".
- **back** hit the top of the range on every set, so the weight goes up.
- **legs** fell short, so the weight holds and the target line goes amber.
- **shoulders** has one session, the least history that is still history.
- **triceps** and **biceps** have none, so they show their seed weight.
- the **finisher** carries a time on some sessions and not others, because it is
  optional and that is worth being able to see.

Achievements, goals, injuries/conditions, diet, medication, the insight and
the Garmin section get the same treatment: a handful of invented entries chosen
to put those screens into more than one state (active and achieved, active and
resolved, food and drink)
rather than left empty, since an empty section is the one state local work
has the least reason to look at.
"""

from __future__ import annotations

from datetime import date, timedelta

from .model import (
    Achievement,
    Block,
    Condition,
    Day,
    DietItem,
    Entry,
    Exercise,
    GarminActivity,
    GarminDay,
    GarminFitness,
    Goal,
    Insight,
    Log,
    Medication,
    Session,
    SetLog,
)

# Deliberately not the real numbers off the sheet. Close enough in shape that
# the screen looks right, far enough that nobody mistakes this for the log.
_DAY_A: tuple[Exercise, ...] = (
    Exercise("chest", "Low-to-High Cable Flyes", 3, 10, 12, (12, 12, 12), 65, 2.5, 7.5),
    Exercise("back", "Wide Seated Machine Row", 3, 10, 12, (12, 12, 12), 90, 5.0, 55.0),
    Exercise("legs", "DB Step Ups", 3, 8, 10, (10, 10, 10), 90, 2.0, 24.0),
    Exercise("shoulders", "Lean Cable Lat Raises", 3, 12, 15, (15, 15, 15), 60, 1.0, 5.0),
    Exercise("triceps", "Overhead Cable Tricep Ext", 3, 10, 12, (10, 12, 12), 60, 2.5, 15.0),
    Exercise("biceps", "EZ-Bar Curls", 3, 10, 12, (10, 10, 12), 60, 1.25, 23.0),
    Exercise("finisher", "Sled Push"),
)

_DAY_B: tuple[Exercise, ...] = (
    Exercise("chest", "High-to-Low Cable Flyes", 3, 10, 12, (12, 12, 12), 90, 2.5, 12.5),
    Exercise("back", "Wide Lat Pulldown", 3, 8, 10, (10, 10, 10), 90, 5.0, 60.0),
    Exercise("legs", "Lying Leg Curls", 3, 8, 10, (10, 10, 10), 90, 2.5, 35.0),
    Exercise("shoulders", "DB Rear Delt Flyes", 3, 12, 15, (12, 12, 15), 60, 1.0, 8.0),
    Exercise("triceps", "Rope Pushdowns", 3, 10, 12, (10, 10, 12), 60, 2.5, 22.5),
    Exercise("biceps", "Incline DB Bicep Curls", 3, 10, 12, (10, 12, 12), 60, 1.0, 12.0),
    Exercise("finisher", "Sandbag Lunges"),
)


def sample_log(today: date | None = None) -> Log:
    """A block part-way through, with enough history to exercise every screen."""
    now = today or date.today()
    # Four weeks in: far enough to have history, not so far the block is due to
    # rotate, which is a banner worth having to ask for rather than always on.
    started = now - timedelta(days=21)
    block = Block(
        id=started.isoformat(),
        name="Sample block",
        started=started.isoformat(),
        days={"A": Day("Tues", _DAY_A), "B": Day("Thur", _DAY_B)},
    )
    return Log(
        blocks=(block,),
        sessions=_sessions(block, started),
        achievements=_achievements(now),
        conditions=_conditions(now),
        diet_items=_diet_items(now),
        medications=_medications(now),
        goals=_goals(now),
        insights=_insights(now),
        garmin_activities=_garmin_activities(now),
        garmin_days=_garmin_days(now),
        garmin_fitness=_garmin_fitness(now),
        garmin_synced_at=f"{now.isoformat()}T07:15:00+00:00",
    )


def _sessions(block: Block, started: date) -> tuple[Session, ...]:
    """Three weeks of day A, plus two of day B. Day A is deliberately ahead.

    Uneven on purpose: `_next_day` picks whichever was not done last, and two
    days with identical history would never show that working.
    """
    out: list[Session] = []
    for week in range(3):
        when = started + timedelta(days=week * 7)
        out.append(
            Session(
                date=when.isoformat(),
                block=block.id,
                day="A",
                entries=(
                    # Climbing inside the range: 10, then 11, then 12.
                    _even("chest", "Low-to-High Cable Flyes", 10 + week, 7.5),
                    # At the top every time, so the next suggestion adds weight.
                    _even("back", "Wide Seated Machine Row", 12, 55.0 + week * 5),
                    # Short of the bottom of 8-10 on the last one: stalled.
                    _even("legs", "DB Step Ups", 10 if week < 2 else 6, 24.0),
                    *((_even("shoulders", "Lean Cable Lat Raises", 13, 5.0),) if week == 2 else ()),
                    # Timed twice, untimed once: the field is optional.
                    Entry(
                        slot="finisher",
                        exercise="Sled Push",
                        note="done",
                        seconds=(0, 95, 88)[week],
                    ),
                ),
            )
        )

    for week in range(2):
        when = started + timedelta(days=week * 7 + 2)
        out.append(
            Session(
                date=when.isoformat(),
                block=block.id,
                day="B",
                entries=(
                    _even("chest", "High-to-Low Cable Flyes", 11, 12.5),
                    _even("back", "Wide Lat Pulldown", 9 + week, 60.0),
                    Entry(slot="finisher", exercise="Sandbag Lunges", note="done", seconds=120),
                ),
            )
        )
    return tuple(sorted(out, key=lambda s: s.date))


def _achievements(now: date) -> tuple[Achievement, ...]:
    return (
        Achievement(
            id="sample-5k",
            date=(now - timedelta(days=10)).isoformat(),
            title="Ran a 5k",
            note="Personal best, 24:10",
        ),
        Achievement(
            id="sample-bodyweight-row",
            date=(now - timedelta(days=3)).isoformat(),
            title="First strict bodyweight row",
        ),
    )


def _conditions(now: date) -> tuple[Condition, ...]:
    # `Log.to_json` writes these sorted by `started`, and a real document is
    # therefore always in that order once it has been saved once — built that
    # way here too, rather than insertion order, so the round trip in
    # test_seed.py holds the same way it would for a document that came from
    # the blob.
    return (
        Condition(
            id="sample-shoulder",
            body_part="left shoulder",
            started=(now - timedelta(days=60)).isoformat(),
            status="resolved",
            resolved=(now - timedelta(days=30)).isoformat(),
            note="Impingement from overhead pressing, cleared up with rehab band work",
        ),
        Condition(
            id="sample-lower-back",
            body_part="lower back",
            started=(now - timedelta(days=14)).isoformat(),
            status="active",
            note="Tight after deadlifts — mobility work before legs day",
        ),
    )


def _diet_items(now: date) -> tuple[DietItem, ...]:
    # Sorted by (kind, id), the order `Log.to_json` writes them in. Days
    # spread from every day to less than weekly, so every label shows; one
    # with a start date and one stopped, so both show too.
    return (
        DietItem(id="sample-beer", name="Beer", kind="drink", days_per_week=1, amount="2 pints"),
        DietItem(
            id="sample-coffee",
            name="Coffee",
            kind="drink",
            amount="2 cups",
            since=(now - timedelta(days=20)).isoformat(),
        ),
        DietItem(
            id="sample-energy-drink",
            name="Energy drink",
            kind="drink",
            days_per_week=3,
            stopped=(now - timedelta(days=12)).isoformat(),
        ),
        DietItem(id="sample-chicken-rice", name="Chicken and rice", days_per_week=5),
        DietItem(
            id="sample-porridge",
            name="Porridge with whey",
            amount="one bowl",
            note="after training, otherwise toast",
        ),
        DietItem(id="sample-takeaway", name="Takeaway", days_per_week=0, note="most Fridays"),
    )


def _medications(now: date) -> tuple[Medication, ...]:
    # Sorted by (`started`, `id`), the order `Log.to_json` writes them in.
    return (
        Medication(
            id="sample-ibuprofen",
            name="Ibuprofen",
            dose="400 mg",
            frequency="as needed",
            started=(now - timedelta(days=14)).isoformat(),
            status="stopped",
            stopped=(now - timedelta(days=7)).isoformat(),
            note="For the lower back",
        ),
        Medication(
            id="sample-creatine",
            name="Creatine",
            dose="5 g",
            frequency="daily",
            started=(now - timedelta(days=10)).isoformat(),
        ),
    )


def _goals(now: date) -> tuple[Goal, ...]:
    # Sorted by id, for the same reason `_conditions` is sorted by `started`.
    return (
        Goal(
            id="sample-5k-under-25",
            title="Run a 5k under 25 minutes",
            status="achieved",
            note="Hit 24:10 in September",
        ),
        Goal(
            id="sample-bench-100",
            title="Bench press 100kg",
            target_date=(now + timedelta(days=90)).isoformat(),
            status="active",
            note="Currently at 85kg for 3x8",
        ),
        Goal(id="sample-pullups", title="10 strict pull-ups"),
    )


def _insights(now: date) -> tuple[Insight, ...]:
    return (
        Insight(
            id="sample-insight",
            week_of=now.isoformat(),
            summary=(
                "Solid week: chest and back both climbed inside their rep ranges, "
                "with back ready for a weight increase next session. Legs fell just "
                "short of the bottom of the range on the last set, so that weight "
                "holds rather than drops — nothing to worry about after three good "
                "weeks in a row. The lower back is still listed as an active "
                "condition, so keep the mobility work in before leg day."
            ),
            generated_at=now.isoformat(),
        ),
    )


def _garmin_activities(now: date) -> tuple[GarminActivity, ...]:
    # `Log.to_json` writes these sorted by `date`, same reasoning as
    # `_conditions` — built in that order here so the round trip in
    # test_seed.py holds. One with a full zone breakdown, one where the
    # detail call failed (`()`), so the Heart Rate Zones subsection and the
    # Garmin page both show what each state actually looks like.
    return (
        GarminActivity(
            id="sample-cycle",
            date=(now - timedelta(days=6)).isoformat(),
            activity_type="cycling",
            duration_seconds=2700,
            avg_hr=128,
            max_hr=155,
        ),
        GarminActivity(
            id="sample-run",
            date=(now - timedelta(days=2)).isoformat(),
            activity_type="running",
            duration_seconds=1800,
            avg_hr=142,
            max_hr=168,
            # Max 203 and resting 55, as `_garmin_days`. The same run lands
            # higher under % of max, whose boundaries sit lower.
            zone_seconds=(120, 480, 720, 420, 60),
            zone_low_bpm=(129, 144, 159, 173, 188),
            max_zone_seconds=(0, 240, 600, 840, 120),
            max_zone_low_bpm=(102, 122, 142, 162, 183),
        ),
    )


# Garmin's words for each sample day's readiness score below.
READINESS_LEVELS = ("HIGH", "MODERATE", "HIGH", "MODERATE", "MODERATE", "HIGH", "LOW")


def _garmin_days(now: date) -> tuple[GarminDay, ...]:
    # Oldest first, matching how `Log.to_json` sorts these by date — same
    # reasoning as `_garmin_activities` above. Eight weeks, so the weekly steps
    # and sleep charts have a line to draw: a week's pattern repeated, nudged
    # by how many weeks back it is so the weekly averages actually move.
    def day(offset: int) -> GarminDay:
        weekday, weeks_ago = offset % 7, offset // 7
        drift = [0, 600, -400, 900, -800, 300, 1200, -200][weeks_ago]
        return GarminDay(
            date=(now - timedelta(days=offset)).isoformat(),
            steps=[9200, 4100, 11300, 7600, 6200, 10500, 5300][weekday] + drift,
            resting_hr=55,
            max_hr=[148, 121, 171, 132, 158, 117, 176][weekday],
            sleep_seconds=[27000, 24600, 29400, 25200, 26100, 28200, 23400][weekday] + drift * 2,
            sleep_score=[82, 71, 88, 74, 77, 85, 66][weekday],
            stress_avg=[28, 41, 24, 35, 31, 26, 44][weekday],
            hrv_ms=[61, 54, 66, 58, 57, 63, 52][weekday] + drift // 150,
            hrv_status="BALANCED",
            steps_goal=8500,
            body_battery_high=[86, 64, 92, 71, 75, 88, 58][weekday],
            body_battery_low=[18, 12, 25, 15, 20, 22, 9][weekday],
            intensity_minutes=[44, 0, 62, 10, 38, 0, 70][weekday],
            training_readiness=[78, 52, 84, 61, 66, 80, 43][weekday],
            training_readiness_level=READINESS_LEVELS[weekday],
            # One weigh-in a week, drifting down.
            weight_grams=(81400 - 150 * (7 - weeks_ago)) if weekday == 0 else 0,
        )

    return tuple(day(offset) for offset in range(55, -1, -1))


def _garmin_fitness(now: date) -> tuple[GarminFitness, ...]:
    # A sync only ever records today's reading (see `GarminFitness`), so a real
    # trend is one reading per sync. Weekly here, oldest first, creeping up so
    # the VO2max trend has a shape; the lactate threshold card reads the last.
    return tuple(
        GarminFitness(
            date=(now - timedelta(weeks=weeks_ago)).isoformat(),
            vo2max=[51.9, 51.6, 51.2, 51.3, 50.9, 50.8][weeks_ago],
            lactate_threshold_bpm=172,
            lactate_threshold_pace_seconds_per_km=285,
            acute_load=[340, 365, 390, 372, 401, 428][weeks_ago],
            chronic_load=[352, 358, 366, 370, 379, 390][weeks_ago],
        )
        for weeks_ago in range(5, -1, -1)
    )


def _even(slot: str, name: str, reps: int, weight: float) -> Entry:
    """Three sets at the same reps and weight.

    Even sets rather than a tapering 12/11/9, because `suggest` keys off the
    weakest set — sample data that tapered would make every suggestion look like
    it was ignoring the first two sets.
    """
    return Entry(
        slot=slot,
        exercise=name,
        sets=tuple(SetLog(reps=reps, weight=weight) for _ in range(3)),
    )
