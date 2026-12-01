"""The training log: blocks, sessions and the sets actually performed.

The shape exists to fix the one thing Gym_3.xlsx could not do. That sheet held a
single achieved-reps and weight cell per exercise, overwritten every session, so
`Gym_1` and `Gym_2` left nothing behind. Here `sessions` is **append-only** and
nothing is ever overwritten.

Two ideas carry the design:

- A **slot** (chest, back, legs, ...) is stable across blocks; the *exercise*
  filling it is not. Keeping the slot on every entry is what lets the chest slot
  be compared across an exercise change, which is exactly what rotating every
  eight weeks otherwise destroys.
- A **block** is the eight-week rotation. It owns the prescription — sets, rep
  range, rest — and the sessions reference it, so changing next block's
  prescription cannot retroactively alter what a past session was asked to do.

Everything here is a frozen dataclass with explicit JSON conversion rather than
pydantic models. The document is written by this app and read by this app; what
is wanted is a shape that survives being hand-edited in the portal and round
tripped, which `from_json` tolerating missing fields gives.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

# Zones 1-5. Every `zone_seconds` tuple has exactly this many entries, or is
# empty when a per-activity detail fetch failed — never a partial length.
GARMIN_ZONE_COUNT = 5

# Garmin's own `activityType.typeKey` values for a run, on a treadmill or
# not — a treadmill session is a distinct type from outdoor running, not a
# variant field on it, so a plain `== "running"` filter silently drops every
# treadmill run's distance from a "running" total.
RUNNING_ACTIVITY_TYPES = frozenset({"running", "treadmill_running"})

# Bumped when the shape changes incompatibly. A document from the future is left
# alone rather than overwritten — the alternative is a newer deployment silently
# discarding a training history it could not read.
SCHEMA_VERSION = 1

# The slots off the spreadsheet, in the order they are performed, plus `core`
# for manually-logged core work the sheet never tracked. `finisher` is
# deliberately last and deliberately untracked (see Exercise.tracked): Sled Push
# and Sandbag Lunges carried no sets, reps or weight in the sheet either.
DEFAULT_SLOTS: tuple[str, ...] = (
    "chest",
    "back",
    "legs",
    "shoulders",
    "triceps",
    "biceps",
    "core",
    "finisher",
)


@dataclass(frozen=True)
class Exercise:
    """One prescribed movement within a block: what to do, not what was done."""

    slot: str
    name: str
    sets: int = 0
    # The range to work within — the sheet's `Reps` beside `Sets`, `8-10` for DB
    # Step Ups. This is what double progression climbs, and what the session
    # screen shows above the inputs as the thing to aim at.
    rep_low: int = 0
    rep_high: int = 0
    # The number to hit on each set in turn — the sheet's `Reps` beside `Weight`,
    # written `10/12/12` when the sets differ. Held per set rather than reduced
    # to a range because which set is which is the whole point of writing it
    # that way. Empty for a movement the sheet gave no per-set numbers.
    rep_targets: tuple[int, ...] = ()
    rest_seconds: int = 0
    # The smallest useful jump *for this movement*. Per-exercise rather than
    # global because the logged weights are mixed — 7.5, 55, 24 and 5 all came
    # off the same sheet, and a cable stack, a machine and a dumbbell rack do
    # not share a step.
    increment: float = 2.5
    # The weight recorded in the spreadsheet at import, used only until the
    # first real session supersedes it. Not a log entry: it carries no date, and
    # inventing one would put a lie at the head of the history.
    seed_weight: float | None = None

    @property
    def rest_label(self) -> str:
        """`90s` under two minutes, `2:30` or `3 min` from there. Empty if none set.

        Seconds below two minutes because that is how rest is counted between
        sets; minutes above, where "150s" makes you do the sum.
        """
        if self.rest_seconds <= 0:
            return ""
        if self.rest_seconds < 120:
            return f"{self.rest_seconds}s"
        minutes, seconds = divmod(self.rest_seconds, 60)
        return f"{minutes} min" if not seconds else f"{minutes}:{seconds:02d}"

    @property
    def rep_range_label(self) -> str:
        """`8-10`, or a bare `10` when the range has no width. Empty if untracked."""
        if not self.rep_high:
            return ""
        if self.rep_low == self.rep_high:
            return str(self.rep_high)
        return f"{self.rep_low}\u2013{self.rep_high}"

    def target_for(self, position: int) -> int:
        """The rep target for set `position`, 0-based.

        Falls back to `rep_low` rather than raising for a position the sheet did
        not describe: a block edited by hand in the portal can carry fewer
        targets than sets, and a session form that renders is better than one
        that 500s over a placeholder.
        """
        if position < len(self.rep_targets):
            return self.rep_targets[position]
        return self.rep_low

    @property
    def tracked(self) -> bool:
        """Whether this movement takes a load and rep target at all.

        The finisher does not. It is performed and ticked off, and asking for
        three weighted sets of a sled push would be noise in every session.
        """
        return self.sets > 0 and self.rep_high > 0

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "slot": self.slot,
            "name": self.name,
            "sets": self.sets,
            "rep_low": self.rep_low,
            "rep_high": self.rep_high,
            "rest_seconds": self.rest_seconds,
            "increment": self.increment,
        }
        if self.rep_targets:
            payload["rep_targets"] = list(self.rep_targets)
        if self.seed_weight is not None:
            payload["seed_weight"] = self.seed_weight
        return payload

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Exercise:
        return cls(
            slot=str(payload.get("slot", "")),
            name=str(payload.get("name", "")),
            sets=int(payload.get("sets", 0) or 0),
            rep_low=int(payload.get("rep_low", 0) or 0),
            rep_high=int(payload.get("rep_high", 0) or 0),
            rep_targets=tuple(int(r) for r in payload.get("rep_targets", []) or ()),
            rest_seconds=int(payload.get("rest_seconds", 0) or 0),
            increment=float(payload.get("increment", 2.5) or 2.5),
            seed_weight=(
                float(payload["seed_weight"]) if payload.get("seed_weight") is not None else None
            ),
        )


@dataclass(frozen=True)
class Day:
    """One of the two weekly sessions. `label` is what the sheet called it."""

    label: str
    exercises: tuple[Exercise, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {"label": self.label, "exercises": [e.to_json() for e in self.exercises]}

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Day:
        return cls(
            label=str(payload.get("label", "")),
            exercises=tuple(
                Exercise.from_json(e) for e in payload.get("exercises", []) if isinstance(e, dict)
            ),
        )


@dataclass(frozen=True)
class Block:
    """An eight-week rotation. `id` is the start date, which is unique enough."""

    id: str
    name: str
    started: str
    weeks: int = 8
    days: dict[str, Day] = field(default_factory=dict)

    def week_of(self, today: date) -> int:
        """Which week of the block `today` falls in, 1-based.

        Runs past `weeks` rather than clamping: being in week 10 of an eight-week
        block is the signal to rotate, and hiding it behind a clamp would be
        hiding the one thing this number is for.
        """
        try:
            started = date.fromisoformat(self.started)
        except ValueError:
            return 1
        return max(1, (today - started).days // 7 + 1)

    def due(self, today: date) -> bool:
        return self.week_of(today) > self.weeks

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "started": self.started,
            "weeks": self.weeks,
            "days": {k: v.to_json() for k, v in self.days.items()},
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Block:
        return cls(
            id=str(payload.get("id", "")),
            name=str(payload.get("name", "")),
            started=str(payload.get("started", "")),
            weeks=int(payload.get("weeks", 8) or 8),
            days={
                str(k): Day.from_json(v)
                for k, v in (payload.get("days") or {}).items()
                if isinstance(v, dict)
            },
        )


@dataclass(frozen=True)
class SetLog:
    """One set, as performed."""

    reps: int
    weight: float

    def to_json(self) -> dict[str, Any]:
        return {"reps": self.reps, "weight": self.weight}

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> SetLog:
        return cls(reps=int(payload.get("reps", 0) or 0), weight=float(payload.get("weight", 0)))


@dataclass(frozen=True)
class Entry:
    """Every set performed on one exercise in one session.

    `exercise` is stored as a name rather than a reference into the block. The
    block's prescription can be edited afterwards; what was performed cannot, and
    a log that changes when you fix a typo in a rep range is not a log.
    """

    slot: str
    exercise: str
    sets: tuple[SetLog, ...] = ()
    note: str = ""
    # How long it took, for a movement timed rather than counted — the sled push
    # and the sandbag lunges. Optional even for those: the finisher is performed
    # whether or not anyone started a clock, so 0 means untimed, not zero
    # seconds, and `sets` stays empty because there is no load to record.
    seconds: int = 0

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "slot": self.slot,
            "exercise": self.exercise,
            "sets": [s.to_json() for s in self.sets],
        }
        if self.note:
            payload["note"] = self.note
        if self.seconds:
            payload["seconds"] = self.seconds
        return payload

    @property
    def top_set(self) -> SetLog | None:
        """The heaviest set, or None for a set-less entry like the finisher.

        Reps break a tie, or a 12 at the same weight as an earlier 10 would
        never show: `max` keeps the first.
        """
        return max(self.sets, key=lambda s: (s.weight, s.reps), default=None)

    @property
    def time_label(self) -> str:
        """`90` -> `1:30`, `45` -> `0:45`. Empty when untimed."""
        if not self.seconds:
            return ""
        return f"{self.seconds // 60}:{self.seconds % 60:02d}"

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Entry:
        return cls(
            slot=str(payload.get("slot", "")),
            exercise=str(payload.get("exercise", "")),
            sets=tuple(SetLog.from_json(s) for s in payload.get("sets", []) if isinstance(s, dict)),
            note=str(payload.get("note", "")),
            seconds=int(payload.get("seconds", 0) or 0),
        )


@dataclass(frozen=True)
class Achievement:
    """A milestone logged by hand — not derived from lift data."""

    id: str
    date: str
    title: str
    note: str = ""

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"id": self.id, "date": self.date, "title": self.title}
        if self.note:
            payload["note"] = self.note
        return payload

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Achievement:
        return cls(
            id=str(payload.get("id", "")),
            date=str(payload.get("date", "")),
            title=str(payload.get("title", "")),
            note=str(payload.get("note", "")),
        )


@dataclass(frozen=True)
class Condition:
    """An injury or medical condition. Resolved by resubmitting the same `id`."""

    id: str
    body_part: str
    started: str
    status: str = "active"
    resolved: str = ""
    note: str = ""

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "body_part": self.body_part,
            "started": self.started,
            "status": self.status,
        }
        if self.resolved:
            payload["resolved"] = self.resolved
        if self.note:
            payload["note"] = self.note
        return payload

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Condition:
        return cls(
            id=str(payload.get("id", "")),
            body_part=str(payload.get("body_part", "")),
            started=str(payload.get("started", "")),
            status=str(payload.get("status", "active") or "active"),
            resolved=str(payload.get("resolved", "")),
            note=str(payload.get("note", "")),
        )


# What a diet item can be, and the section of /diet it is listed under.
DIET_KINDS: tuple[str, ...] = ("food", "drink")


@dataclass(frozen=True)
class DietItem:
    """Something eaten or drunk routinely, and on how many days of a week.

    Not a food diary: the list is the typical week, edited when it changes,
    so nothing has to be entered day by day. `days_per_week` 0 means less
    than weekly, still worth listing (a takeaway, a weekend's drinks).

    `since` is when it started being had this way (blank when unknown, as
    for anything listed before v0.59.0), so the insight can tell a change
    from a habit. `stopped` is when it was given up: kept rather than
    deleted, so cutting something out is a change the insight can see.
    """

    id: str
    name: str
    kind: str = "food"
    days_per_week: int = 7
    amount: str = ""
    note: str = ""
    since: str = ""
    stopped: str = ""

    @property
    def days_label(self) -> str:
        if self.days_per_week >= 7:
            return "every day"
        if self.days_per_week <= 0:
            return "less than weekly"
        return f"{self.days_per_week} day{'s' if self.days_per_week > 1 else ''} a week"

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "days_per_week": self.days_per_week,
        }
        for key in ("amount", "note", "since", "stopped"):
            value = getattr(self, key)
            if value:
                payload[key] = value
        return payload

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> DietItem:
        days = payload.get("days_per_week", 7)
        return cls(
            id=str(payload.get("id", "")),
            name=str(payload.get("name", "")),
            kind=str(payload.get("kind", "food")),
            days_per_week=int(days if days is not None else 7),
            amount=str(payload.get("amount", "")),
            note=str(payload.get("note", "")),
            since=str(payload.get("since", "")),
            stopped=str(payload.get("stopped", "")),
        )


@dataclass(frozen=True)
class Diet:
    """A typical-day description, the shape v0.52.0 recorded the diet in.

    No longer written: the diet is now a list of `DietItem`s. Still read and
    written back, because the log may hold one and dropping it would lose
    what was typed (and fail the deploy's round trip). /diet shows any there
    are, to copy into the list and delete.
    """

    id: str
    since: str
    description: str
    calories: int = 0
    protein_g: int = 0

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "since": self.since,
            "description": self.description,
        }
        if self.calories:
            payload["calories"] = self.calories
        if self.protein_g:
            payload["protein_g"] = self.protein_g
        return payload

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Diet:
        return cls(
            id=str(payload.get("id", "")),
            since=str(payload.get("since", "")),
            description=str(payload.get("description", "")),
            calories=int(payload.get("calories", 0) or 0),
            protein_g=int(payload.get("protein_g", 0) or 0),
        )


@dataclass(frozen=True)
class Medication:
    """A medication or supplement being taken. Stopped by resubmitting the same `id`."""

    id: str
    name: str
    dose: str = ""
    frequency: str = ""
    started: str = ""
    status: str = "active"
    stopped: str = ""
    note: str = ""

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"id": self.id, "name": self.name, "status": self.status}
        for key in ("dose", "frequency", "started", "stopped", "note"):
            value = getattr(self, key)
            if value:
                payload[key] = value
        return payload

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Medication:
        return cls(
            id=str(payload.get("id", "")),
            name=str(payload.get("name", "")),
            dose=str(payload.get("dose", "")),
            frequency=str(payload.get("frequency", "")),
            started=str(payload.get("started", "")),
            status=str(payload.get("status", "active") or "active"),
            stopped=str(payload.get("stopped", "")),
            note=str(payload.get("note", "")),
        )


@dataclass(frozen=True)
class Goal:
    """A free-form target. Achieved by resubmitting the same `id`."""

    id: str
    title: str
    target_date: str = ""
    status: str = "active"
    note: str = ""

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"id": self.id, "title": self.title, "status": self.status}
        if self.target_date:
            payload["target_date"] = self.target_date
        if self.note:
            payload["note"] = self.note
        return payload

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Goal:
        return cls(
            id=str(payload.get("id", "")),
            title=str(payload.get("title", "")),
            target_date=str(payload.get("target_date", "")),
            status=str(payload.get("status", "active") or "active"),
            note=str(payload.get("note", "")),
        )


@dataclass(frozen=True)
class Insight:
    """An AI-generated training summary, written by generate_insight()."""

    id: str
    week_of: str
    summary: str
    generated_at: str

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "week_of": self.week_of,
            "summary": self.summary,
            "generated_at": self.generated_at,
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Insight:
        return cls(
            id=str(payload.get("id", "")),
            week_of=str(payload.get("week_of", "")),
            summary=str(payload.get("summary", "")),
            generated_at=str(payload.get("generated_at", "")),
        )


@dataclass(frozen=True)
class GarminActivity:
    """One Garmin-logged activity, synced by `health.garmin.sync_garmin`.

    `zone_seconds` is time in each heart rate reserve zone, counted by
    `health.garmin._zones` from the activity's heart rate samples — there is
    no whole-day equivalent, so heart rate zones are always scoped to a
    workout. Empty rather than missing when that failed, so a partial sync
    still keeps the activity itself.

    `zone_low_bpm` is the bpm each of those zones started at for this
    activity: from Garmin's max heart rate and that day's resting heart rate,
    so it moves a beat or two with resting heart rate.

    `max_zone_seconds`/`max_zone_low_bpm` are the same, counted against zones
    as a share of max heart rate instead (the "HR" zones beside the HRR ones).
    """

    id: str
    date: str
    activity_type: str
    duration_seconds: int = 0
    avg_hr: int = 0
    max_hr: int = 0
    distance_meters: int = 0
    zone_seconds: tuple[int, ...] = ()
    zone_low_bpm: tuple[int, ...] = ()
    max_zone_seconds: tuple[int, ...] = ()
    max_zone_low_bpm: tuple[int, ...] = ()

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "date": self.date,
            "activity_type": self.activity_type,
            "duration_seconds": self.duration_seconds,
            "avg_hr": self.avg_hr,
            "max_hr": self.max_hr,
            "distance_meters": self.distance_meters,
        }
        if self.zone_seconds:
            payload["zone_seconds"] = list(self.zone_seconds)
        if self.zone_low_bpm:
            payload["zone_low_bpm"] = list(self.zone_low_bpm)
        if self.max_zone_seconds:
            payload["max_zone_seconds"] = list(self.max_zone_seconds)
        if self.max_zone_low_bpm:
            payload["max_zone_low_bpm"] = list(self.max_zone_low_bpm)
        return payload

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> GarminActivity:
        return cls(
            id=str(payload.get("id", "")),
            date=str(payload.get("date", "")),
            activity_type=str(payload.get("activity_type", "")),
            duration_seconds=int(payload.get("duration_seconds", 0) or 0),
            avg_hr=int(payload.get("avg_hr", 0) or 0),
            max_hr=int(payload.get("max_hr", 0) or 0),
            distance_meters=int(payload.get("distance_meters", 0) or 0),
            zone_seconds=tuple(int(z) for z in payload.get("zone_seconds", []) or ()),
            zone_low_bpm=tuple(int(z) for z in payload.get("zone_low_bpm", []) or ()),
            max_zone_seconds=tuple(int(z) for z in payload.get("max_zone_seconds", []) or ()),
            max_zone_low_bpm=tuple(int(z) for z in payload.get("max_zone_low_bpm", []) or ()),
        )


@dataclass(frozen=True)
class GarminDay:
    """One day's Garmin summary — steps, resting heart rate, sleep, overnight HRV, stress."""

    date: str
    steps: int = 0
    resting_hr: int = 0
    sleep_seconds: int = 0
    hrv_ms: int = 0
    hrv_status: str = ""
    sleep_score: int = 0
    stress_avg: int = 0
    # Garmin's own daily target, which it moves on its own when auto goal is on,
    # so it is kept per day rather than once. 0 on days synced before it was.
    steps_goal: int = 0
    # The day's Body Battery peak and trough, 0-100.
    body_battery_high: int = 0
    body_battery_low: int = 0
    # Moderate plus twice vigorous, the way Garmin counts toward its weekly goal.
    intensity_minutes: int = 0
    # The morning's training readiness score (0-100) and Garmin's word for it.
    training_readiness: int = 0
    training_readiness_level: str = ""
    # The day's last weigh-in, in grams as Garmin keeps it; 0 on days without one.
    weight_grams: int = 0
    # The day's highest heart rate, from the same summary as resting_hr.
    max_hr: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "steps": self.steps,
            "resting_hr": self.resting_hr,
            "sleep_seconds": self.sleep_seconds,
            "hrv_ms": self.hrv_ms,
            "hrv_status": self.hrv_status,
            "sleep_score": self.sleep_score,
            "stress_avg": self.stress_avg,
            "steps_goal": self.steps_goal,
            "body_battery_high": self.body_battery_high,
            "body_battery_low": self.body_battery_low,
            "intensity_minutes": self.intensity_minutes,
            "training_readiness": self.training_readiness,
            "training_readiness_level": self.training_readiness_level,
            "weight_grams": self.weight_grams,
            "max_hr": self.max_hr,
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> GarminDay:
        return cls(
            date=str(payload.get("date", "")),
            steps=int(payload.get("steps", 0) or 0),
            resting_hr=int(payload.get("resting_hr", 0) or 0),
            sleep_seconds=int(payload.get("sleep_seconds", 0) or 0),
            hrv_ms=int(payload.get("hrv_ms", 0) or 0),
            hrv_status=str(payload.get("hrv_status", "") or ""),
            sleep_score=int(payload.get("sleep_score", 0) or 0),
            stress_avg=int(payload.get("stress_avg", 0) or 0),
            steps_goal=int(payload.get("steps_goal", 0) or 0),
            body_battery_high=int(payload.get("body_battery_high", 0) or 0),
            body_battery_low=int(payload.get("body_battery_low", 0) or 0),
            intensity_minutes=int(payload.get("intensity_minutes", 0) or 0),
            training_readiness=int(payload.get("training_readiness", 0) or 0),
            training_readiness_level=str(payload.get("training_readiness_level", "") or ""),
            weight_grams=int(payload.get("weight_grams", 0) or 0),
            max_hr=int(payload.get("max_hr", 0) or 0),
        )


@dataclass(frozen=True)
class GarminFitness:
    """VO2max and lactate threshold as Garmin reported them on `date`.

    Unlike `GarminDay`'s steps/resting-HR/sleep/HRV, which Garmin genuinely
    answers per historical date, these two fields are read as Garmin's latest
    reading rather than one for a given date — see `health.garmin._fitness`.
    So this is only ever created once per sync, for the day the sync actually
    ran, never backfilled for the rest of the trailing window the way a
    `GarminDay` is. A real trend still builds up over time, just from this
    app's own daily snapshots rather than from Garmin's history.
    """

    date: str
    vo2max: float = 0.0
    lactate_threshold_bpm: int = 0
    lactate_threshold_pace_seconds_per_km: int = 0
    # Garmin's 7-day (acute) and 28-day (chronic) training load, from the same
    # training status response as VO2max. Their ratio is the load balance.
    acute_load: int = 0
    chronic_load: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "vo2max": self.vo2max,
            "lactate_threshold_bpm": self.lactate_threshold_bpm,
            "lactate_threshold_pace_seconds_per_km": self.lactate_threshold_pace_seconds_per_km,
            "acute_load": self.acute_load,
            "chronic_load": self.chronic_load,
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> GarminFitness:
        return cls(
            date=str(payload.get("date", "")),
            vo2max=float(payload.get("vo2max", 0) or 0),
            lactate_threshold_bpm=int(payload.get("lactate_threshold_bpm", 0) or 0),
            lactate_threshold_pace_seconds_per_km=int(
                payload.get("lactate_threshold_pace_seconds_per_km", 0) or 0
            ),
            acute_load=int(payload.get("acute_load", 0) or 0),
            chronic_load=int(payload.get("chronic_load", 0) or 0),
        )


@dataclass(frozen=True)
class Session:
    """One training session, as performed.

    **Filled in as the session happens, then never touched again.** Each
    exercise is saved as it is finished, so a session grows an entry at a time
    over the hour it takes — losing the phone half way costs the exercise in
    progress rather than the whole morning.

    The append-only rule the log is built on is about *history*, and it still
    holds: `with_entry` only ever reaches the session for today's date and day.
    Yesterday's is as immutable as it ever was.
    """

    date: str
    block: str
    day: str
    entries: tuple[Entry, ...] = ()

    def with_entry(self, entry: Entry) -> Session:
        """Add `entry`, or replace the one already recorded for that exercise.

        Replacing rather than appending is what makes a correction possible: an
        11 typed where a 1 was meant is noticed on the next set, and the only
        way to fix it otherwise would be to leave both in the log.
        """
        others = tuple(e for e in self.entries if e.exercise != entry.exercise)
        if len(others) == len(self.entries):
            return replace(self, entries=(*self.entries, entry))
        # Rebuilt in place so re-saving an exercise does not move it to the end,
        # which would make the log disagree with the order they were performed.
        return replace(
            self,
            entries=tuple(entry if e.exercise == entry.exercise else e for e in self.entries),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "block": self.block,
            "day": self.day,
            "entries": [e.to_json() for e in self.entries],
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Session:
        return cls(
            date=str(payload.get("date", "")),
            block=str(payload.get("block", "")),
            day=str(payload.get("day", "")),
            entries=tuple(
                Entry.from_json(e) for e in payload.get("entries", []) if isinstance(e, dict)
            ),
        )


@dataclass(frozen=True)
class Log:
    """The whole document. One of these is the entire persisted state."""

    slots: tuple[str, ...] = DEFAULT_SLOTS
    blocks: tuple[Block, ...] = ()
    sessions: tuple[Session, ...] = ()
    achievements: tuple[Achievement, ...] = ()
    conditions: tuple[Condition, ...] = ()
    diet_items: tuple[DietItem, ...] = ()
    diet: tuple[Diet, ...] = ()
    medications: tuple[Medication, ...] = ()
    goals: tuple[Goal, ...] = ()
    insights: tuple[Insight, ...] = ()
    garmin_activities: tuple[GarminActivity, ...] = ()
    garmin_days: tuple[GarminDay, ...] = ()
    garmin_fitness: tuple[GarminFitness, ...] = ()
    garmin_synced_at: str = ""
    # YYYY-MM-DD from the Garmin profile, refreshed by each sync. The date,
    # not the age, so `age_on` is right the day after a birthday without a
    # sync in between. "" until a sync has read one.
    birth_date: str = ""
    # One note per exercise name — "seat on 4", "blue handle" — shown on that
    # exercise's session card until the next save replaces it. The one
    # deliberately overwritten thing in an append-only document: it is a
    # reminder for next time, not a record of what happened. Keyed by name,
    # the same key weight suggestions follow.
    exercise_notes: dict[str, str] = field(default_factory=dict)

    @property
    def current_block(self) -> Block | None:
        """The most recently started block, or None before the first import."""
        if not self.blocks:
            return None
        return max(self.blocks, key=lambda b: b.started)

    def block(self, block_id: str) -> Block | None:
        return next((b for b in self.blocks if b.id == block_id), None)

    def sessions_for(self, exercise: str) -> tuple[Session, ...]:
        """Every session containing `exercise`, most recent first."""
        return tuple(
            s
            for s in sorted(self.sessions, key=lambda s: s.date, reverse=True)
            if any(e.exercise == exercise for e in s.entries)
        )

    def last_entry(self, exercise: str) -> tuple[Entry, str] | None:
        """The most recent performance of `exercise`, with the date it happened."""
        for session in self.sessions_for(exercise):
            for entry in session.entries:
                # `or entry.seconds`: the finisher records a time and no sets,
                # and it is still the last thing that happened on that movement.
                if entry.exercise == exercise and (entry.sets or entry.seconds):
                    return entry, session.date
        return None

    def history(self, slot: str) -> tuple[tuple[str, str, SetLog], ...]:
        """Every logged set for a slot as (date, exercise, heaviest set), oldest first.

        Keyed on the slot rather than the exercise deliberately — that is the
        whole reason the slot is stored, and it is what makes a rotation
        comparable rather than a reset.
        """
        out: list[tuple[str, str, SetLog]] = []
        for session in sorted(self.sessions, key=lambda s: s.date):
            for entry in session.entries:
                top = entry.top_set
                if entry.slot == slot and top is not None:
                    out.append((session.date, entry.exercise, top))
        return tuple(out)

    def untracked_history(self, slot: str) -> tuple[tuple[str, Entry], ...]:
        """Every set-less entry for a slot as (date, entry), oldest first.

        The finisher records a tick and maybe a time, never a set, so `history`
        — which is about the heaviest set — has nothing to say about it. Kept
        apart rather than folded in because `history`'s callers all want a load.
        """
        return tuple(
            (session.date, entry)
            for session in sorted(self.sessions, key=lambda s: s.date)
            for entry in session.entries
            if entry.slot == slot and not entry.sets
        )

    def with_session(self, session: Session) -> Log:
        """Append a whole session."""
        return replace(self, sessions=(*self.sessions, session))

    def with_entry(self, when: str, block: str, day: str, entry: Entry) -> Log:
        """Record one exercise into today's session, starting it if need be.

        The session for a date and day is the unit, not the submit: six saves
        over an hour produce one row in the log, because one training session is
        what happened.
        """
        for index, session in enumerate(self.sessions):
            if session.date == when and session.day == day:
                updated = session.with_entry(entry)
                return replace(
                    self,
                    sessions=(*self.sessions[:index], updated, *self.sessions[index + 1 :]),
                )
        started = Session(date=when, block=block, day=day, entries=(entry,))
        return replace(self, sessions=(*self.sessions, started))

    def session_on(self, when: str, day: str) -> Session | None:
        """Today's session for `day`, if it has been started."""
        return next(
            (s for s in self.sessions if s.date == when and s.day == day),
            None,
        )

    def excluding(self, when: str, day: str) -> Log:
        """This log without one session.

        Used to work out what to suggest *for* a session while it is being
        filled in: with today's entries included, every suggestion would chase
        the set that had just been typed into it.
        """
        return replace(
            self,
            sessions=tuple(s for s in self.sessions if not (s.date == when and s.day == day)),
        )

    def within_block(self, block_id: str) -> Log:
        """This log with only the sessions recorded in one block."""
        return replace(self, sessions=tuple(s for s in self.sessions if s.block == block_id))

    def with_block(self, block: Block) -> Log:
        """Add or replace a block by id."""
        others = tuple(b for b in self.blocks if b.id != block.id)
        return replace(self, blocks=(*others, block))

    def ensuring_slot(self, slot: str) -> Log:
        """Track `slot` on the History-by-slot page, if it isn't already.

        For a slot typed in by hand against a manually-added exercise —
        "core", say — rather than one of the seven the sheet came with.
        """
        if not slot or slot in self.slots:
            return self
        return replace(self, slots=(*self.slots, slot))

    def with_achievement(self, achievement: Achievement) -> Log:
        """Add or replace an achievement by id — resubmitting edits it."""
        others = tuple(a for a in self.achievements if a.id != achievement.id)
        return replace(self, achievements=(*others, achievement))

    def without_achievement(self, achievement_id: str) -> Log:
        return replace(
            self, achievements=tuple(a for a in self.achievements if a.id != achievement_id)
        )

    def with_condition(self, condition: Condition) -> Log:
        """Add or replace a condition by id — resubmitting edits or resolves it."""
        others = tuple(c for c in self.conditions if c.id != condition.id)
        return replace(self, conditions=(*others, condition))

    def without_condition(self, condition_id: str) -> Log:
        return replace(self, conditions=tuple(c for c in self.conditions if c.id != condition_id))

    def diet_items_of(self, kind: str) -> tuple[DietItem, ...]:
        """One section of the current diet, most often first, then A to Z."""
        return tuple(
            sorted(
                (i for i in self.diet_items if i.kind == kind and not i.stopped),
                key=lambda i: (-i.days_per_week, i.name.lower()),
            )
        )

    @property
    def stopped_diet_items(self) -> tuple[DietItem, ...]:
        """What was given up, most recently first, then A to Z."""
        return tuple(
            sorted(
                sorted((i for i in self.diet_items if i.stopped), key=lambda i: i.name.lower()),
                key=lambda i: i.stopped,
                reverse=True,
            )
        )

    def with_diet_item(self, item: DietItem) -> Log:
        """Add or replace a diet item by id — resubmitting edits it."""
        others = tuple(i for i in self.diet_items if i.id != item.id)
        return replace(self, diet_items=(*others, item))

    def without_diet_item(self, item_id: str) -> Log:
        return replace(self, diet_items=tuple(i for i in self.diet_items if i.id != item_id))

    def without_diet(self, diet_id: str) -> Log:
        return replace(self, diet=tuple(d for d in self.diet if d.id != diet_id))

    def with_medication(self, medication: Medication) -> Log:
        """Add or replace a medication by id — resubmitting edits or stops it."""
        others = tuple(m for m in self.medications if m.id != medication.id)
        return replace(self, medications=(*others, medication))

    def without_medication(self, medication_id: str) -> Log:
        return replace(
            self, medications=tuple(m for m in self.medications if m.id != medication_id)
        )

    def with_goal(self, goal: Goal) -> Log:
        """Add or replace a goal by id — resubmitting edits or achieves it."""
        others = tuple(g for g in self.goals if g.id != goal.id)
        return replace(self, goals=(*others, goal))

    def without_goal(self, goal_id: str) -> Log:
        return replace(self, goals=tuple(g for g in self.goals if g.id != goal_id))

    def with_exercise_note(self, exercise: str, note: str) -> Log:
        """Set `exercise`'s note, replacing any previous one; blank removes it."""
        notes = {k: v for k, v in self.exercise_notes.items() if k != exercise}
        if note.strip():
            notes[exercise] = note.strip()
        return replace(self, exercise_notes=notes)

    def with_insight(self, insight: Insight) -> Log:
        """Append an insight."""
        return replace(self, insights=(*self.insights, insight))

    def without_insight(self, insight_id: str) -> Log:
        return replace(self, insights=tuple(i for i in self.insights if i.id != insight_id))

    def with_garmin_sync(
        self,
        activities: Iterable[GarminActivity],
        days: Iterable[GarminDay],
        keep_since: str,
        synced_at: str = "",
        fitness: Iterable[GarminFitness] = (),
        birth_date: str = "",
    ) -> Log:
        """Merge freshly-synced Garmin records and drop anything older than `keep_since`.

        Retention is enforced here, at write time, rather than by filtering on
        every read: a rolling window this way is a size the document can never
        outgrow, instead of a display filter over an archive that keeps growing
        underneath it. `fitness` is keyed and retained the same way as
        `activities`/`days` even though a sync only ever produces at most one
        entry for it (see `GarminFitness`) — one merge rule for all three
        rather than a special case for the one that happens to be sparse.

        `synced_at` is the caller's timestamp, not read from the wall clock
        here — same reasoning as `keep_since` being passed in rather than
        derived from `date.today()` inside this method: what "now" means is
        the caller's decision, this method just records it. Left blank rather
        than made required so a test can merge records without caring when.
        A blank `birth_date` (the profile call failed) keeps the one on record.
        """
        merged_activities = {a.id: a for a in self.garmin_activities} | {
            a.id: a for a in activities
        }
        merged_days = {d.date: d for d in self.garmin_days} | {d.date: d for d in days}
        merged_fitness = {f.date: f for f in self.garmin_fitness} | {f.date: f for f in fitness}
        return replace(
            self,
            garmin_activities=tuple(
                sorted(
                    (a for a in merged_activities.values() if a.date >= keep_since),
                    key=lambda a: a.date,
                )
            ),
            garmin_days=tuple(
                sorted(
                    (d for d in merged_days.values() if d.date >= keep_since),
                    key=lambda d: d.date,
                )
            ),
            garmin_fitness=tuple(
                sorted(
                    (f for f in merged_fitness.values() if f.date >= keep_since),
                    key=lambda f: f.date,
                )
            ),
            garmin_synced_at=synced_at or self.garmin_synced_at,
            birth_date=birth_date or self.birth_date,
        )

    def age_on(self, today: date) -> int | None:
        """Age in whole years on `today`, or None without a usable birth date."""
        try:
            born = date.fromisoformat(self.birth_date)
        except ValueError:
            return None
        before_birthday = (today.month, today.day) < (born.month, born.day)
        age = today.year - born.year - before_birthday
        return age if age >= 0 else None

    def garmin_zone_seconds_since(self, cutoff: str, of_max: bool = False) -> tuple[int, ...]:
        """Total time in each heart rate zone across activities on/after `cutoff`.

        HRR zones, or with `of_max` the zones as a share of max heart rate.

        Zone 1 is excluded (always 0) regardless of activity: it's dominated by
        the rest between sets in a strength session and by warm-up/cool-down
        drift elsewhere, so folding it into a "time in zone" figure would
        skew it toward whichever activity spends the most time barely moving
        rather than toward real training effort. Zones 2-5 are counted across
        every activity type, not just runs.
        """
        totals = [0] * GARMIN_ZONE_COUNT
        for activity in self.garmin_activities:
            zone_seconds = activity.max_zone_seconds if of_max else activity.zone_seconds
            if activity.date < cutoff or len(zone_seconds) != GARMIN_ZONE_COUNT:
                continue
            for zone, seconds in enumerate(zone_seconds):
                if zone == 0:
                    continue
                totals[zone] += seconds
        return tuple(totals)

    def garmin_running_distance_since(self, cutoff: str) -> tuple[int, int]:
        """(total metres, run count) for runs on/after `cutoff`.

        Scoped to `RUNNING_ACTIVITY_TYPES` — unlike time-in-zone, which
        counts every activity type, a "running" distance total mixed with a
        cycling or swimming session's metres would no longer mean anything
        as a running figure.
        """
        runs = [
            a
            for a in self.garmin_activities
            if a.date >= cutoff and a.activity_type in RUNNING_ACTIVITY_TYPES
        ]
        return sum(a.distance_meters for a in runs), len(runs)

    def garmin_running_distance_between(self, start: str, end: str) -> tuple[int, int]:
        """(total metres, run count) for runs in `[start, end]`, both inclusive.

        A separate method from `garmin_running_distance_since` rather than
        that one plus an unused upper bound: every existing caller wants
        "since X, through today", and adding a bound only one caller needs
        would leave the other passing `today` in every time for no reason.
        """
        runs = [
            a
            for a in self.garmin_activities
            if start <= a.date <= end and a.activity_type in RUNNING_ACTIVITY_TYPES
        ]
        return sum(a.distance_meters for a in runs), len(runs)

    def latest_garmin_zone_boundaries(self, of_max: bool = False) -> tuple[int, ...]:
        """The bpm each zone starts at, from the most recent activity that has them.

        HRR zones, or with `of_max` the zones as a share of max heart rate.
        Boundaries barely move day to day, so the latest activity's figures
        stand in for "current" rather than needing to be recomputed per
        activity. `garmin_activities` is sorted ascending by date, so the last
        match is the most recent.
        """
        for activity in reversed(self.garmin_activities):
            low_bpm = activity.max_zone_low_bpm if of_max else activity.zone_low_bpm
            if len(low_bpm) == GARMIN_ZONE_COUNT:
                return low_bpm
        return ()

    @property
    def latest_garmin_fitness(self) -> GarminFitness | None:
        """The most recent VO2max/lactate threshold snapshot, or None before the first one.

        `garmin_fitness` is sorted ascending by date (see `with_garmin_sync`),
        and every entry in it was worth keeping when it was recorded (`_fitness`
        only ever returns one when at least one of its two readings came back),
        so the last entry is simply the latest — no further filtering needed.
        """
        return self.garmin_fitness[-1] if self.garmin_fitness else None

    @property
    def latest_garmin_day(self) -> GarminDay | None:
        """The most recently synced day's steps/resting-HR/sleep/stress.

        None before the first sync. Unlike `latest_garmin_fitness`, this
        doesn't skip entries with zero fields — every synced day is kept in
        `garmin_days` regardless of
        which of its sub-fetches succeeded (see `garmin._day`), so the last
        one really is "today, as far as the last sync got."
        """
        return self.garmin_days[-1] if self.garmin_days else None

    def garmin_hrv_since(self, cutoff: str) -> tuple[GarminDay, ...]:
        """Days on/after `cutoff` with an overnight HRV reading, oldest first.

        Scoped to `hrv_ms > 0` rather than returning every day in range: a day
        the sync ran but Garmin had no overnight reading for (no watch worn
        overnight, say) should not show up as a zero-HRV night.
        """
        return tuple(d for d in self.garmin_days if d.date >= cutoff and d.hrv_ms > 0)

    def to_json(self) -> str:
        return json.dumps(
            {
                "schema": SCHEMA_VERSION,
                "slots": list(self.slots),
                "blocks": [b.to_json() for b in sorted(self.blocks, key=lambda b: b.started)],
                "sessions": [s.to_json() for s in sorted(self.sessions, key=lambda s: s.date)],
                "achievements": [
                    a.to_json() for a in sorted(self.achievements, key=lambda a: a.date)
                ],
                "conditions": [
                    c.to_json() for c in sorted(self.conditions, key=lambda c: c.started)
                ],
                "diet_items": [
                    i.to_json() for i in sorted(self.diet_items, key=lambda i: (i.kind, i.id))
                ],
                "diet": [d.to_json() for d in sorted(self.diet, key=lambda d: d.since)],
                "medications": [
                    m.to_json() for m in sorted(self.medications, key=lambda m: (m.started, m.id))
                ],
                "goals": [g.to_json() for g in sorted(self.goals, key=lambda g: g.id)],
                "insights": [i.to_json() for i in sorted(self.insights, key=lambda i: i.week_of)],
                "garmin_activities": [
                    a.to_json() for a in sorted(self.garmin_activities, key=lambda a: a.date)
                ],
                "garmin_days": [
                    d.to_json() for d in sorted(self.garmin_days, key=lambda d: d.date)
                ],
                "garmin_fitness": [
                    f.to_json() for f in sorted(self.garmin_fitness, key=lambda f: f.date)
                ],
                "garmin_synced_at": self.garmin_synced_at,
                "birth_date": self.birth_date,
                "exercise_notes": dict(sorted(self.exercise_notes.items())),
            },
            indent=2,
        )

    @classmethod
    def from_json(cls, raw: str) -> Log:
        """Parse a log document, tolerating anything but invalid JSON and a future schema.

        Every field is optional and defaulted: a document written by an older
        version, or edited by hand in the portal, should cost at most the fields
        it is missing.
        """
        payload: dict[str, Any] = json.loads(raw)
        version = int(payload.get("schema", SCHEMA_VERSION))
        if version > SCHEMA_VERSION:
            raise ValueError(
                f"log document is schema {version}, this build understands "
                f"{SCHEMA_VERSION}. Refusing to read it rather than overwriting it."
            )
        slots = tuple(str(s) for s in payload.get("slots") or ()) or DEFAULT_SLOTS
        return cls(
            slots=slots,
            blocks=tuple(
                Block.from_json(b) for b in payload.get("blocks", []) if isinstance(b, dict)
            ),
            sessions=tuple(
                Session.from_json(s) for s in payload.get("sessions", []) if isinstance(s, dict)
            ),
            achievements=tuple(
                Achievement.from_json(a)
                for a in payload.get("achievements", []) or ()
                if isinstance(a, dict)
            ),
            conditions=tuple(
                Condition.from_json(c)
                for c in payload.get("conditions", []) or ()
                if isinstance(c, dict)
            ),
            diet_items=tuple(
                DietItem.from_json(i)
                for i in payload.get("diet_items", []) or ()
                if isinstance(i, dict)
            ),
            diet=tuple(
                Diet.from_json(d) for d in payload.get("diet", []) or () if isinstance(d, dict)
            ),
            medications=tuple(
                Medication.from_json(m)
                for m in payload.get("medications", []) or ()
                if isinstance(m, dict)
            ),
            goals=tuple(
                Goal.from_json(g) for g in payload.get("goals", []) or () if isinstance(g, dict)
            ),
            insights=tuple(
                Insight.from_json(i)
                for i in payload.get("insights", []) or ()
                if isinstance(i, dict)
            ),
            garmin_activities=tuple(
                GarminActivity.from_json(a)
                for a in payload.get("garmin_activities", []) or ()
                if isinstance(a, dict)
            ),
            garmin_days=tuple(
                GarminDay.from_json(d)
                for d in payload.get("garmin_days", []) or ()
                if isinstance(d, dict)
            ),
            garmin_fitness=tuple(
                GarminFitness.from_json(f)
                for f in payload.get("garmin_fitness", []) or ()
                if isinstance(f, dict)
            ),
            garmin_synced_at=str(payload.get("garmin_synced_at", "") or ""),
            birth_date=str(payload.get("birth_date", "") or ""),
            exercise_notes={
                str(k): str(v)
                for k, v in (payload.get("exercise_notes") or {}).items()
                if str(v).strip()
            },
        )
