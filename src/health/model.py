"""The training log: blocks, sessions and the sets actually performed.

`sessions` only grows, apart from fixing what was typed today or removing an
exercise. A slot (chest, back, ...) is stable across blocks while its
exercise changes, so a slot can be compared across a rotation; a block owns
the prescription, so editing one can't rewrite a past session.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

# Every `zone_seconds` has exactly this many entries, or none: never a partial length.
GARMIN_ZONE_COUNT = 5

# Treadmill running is its own type, so `== "running"` alone would drop it.
RUNNING_ACTIVITY_TYPES = frozenset({"running", "treadmill_running"})

# A document from a newer schema is left alone rather than overwritten.
SCHEMA_VERSION = 1

# The sheet's slots in the order performed, plus `core`. `finisher` is last and untracked.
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


# Days a session can be logged on that no block prescribes.
LOOSE_DAYS: dict[str, str] = {"manual": "Manual"}


def _with_text(texts: dict[str, str], key: str, text: str) -> dict[str, str]:
    """A copy of `texts` with `key` set to `text`, or without it when blank."""
    kept = {k: v for k, v in texts.items() if k != key}
    if text.strip():
        kept[key] = text.strip()
    return kept


def _texts(payload: Any) -> dict[str, str]:
    return {str(k): str(v) for k, v in (payload or {}).items() if str(v).strip()}


@dataclass(frozen=True)
class Exercise:
    """One prescribed movement within a block: what to do, not what was done."""

    slot: str
    name: str
    sets: int = 0
    # The range to work within: what double progression climbs.
    rep_low: int = 0
    rep_high: int = 0
    # The number to hit on each set in turn (`10/12/12`); empty if the sheet gave none.
    rep_targets: tuple[int, ...] = ()
    rest_seconds: int = 0
    # Per movement: a cable stack, a machine and a dumbbell rack don't share a step.
    increment: float = 2.5
    # The sheet's weight at import, used only until the first real session.
    seed_weight: float | None = None
    # None until chosen in Edit block, so the name decides.
    cable: bool | None = None

    @property
    def is_cable(self) -> bool:
        if self.cable is not None:
            return self.cable
        return any(word in self.name.lower() for word in ("cable", "rope"))

    @property
    def rest_label(self) -> str:
        """`90s` under two minutes, `2:30` or `3 min` from there. Empty if none set."""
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
        """The rep target for set `position`, 0-based; `rep_low` past the last target."""
        if position < len(self.rep_targets):
            return self.rep_targets[position]
        return self.rep_low

    @property
    def tracked(self) -> bool:
        """Whether this movement takes a load and rep target; the finisher doesn't."""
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
        if self.cable is not None:
            payload["cable"] = self.cable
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
            cable=bool(payload["cable"]) if payload.get("cable") is not None else None,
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
        """Which week of the block `today` falls in, 1-based. Not clamped: week 10 says rotate."""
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

    `exercise` is a name, not a reference, so editing the block can't rewrite it.
    """

    slot: str
    exercise: str
    sets: tuple[SetLog, ...] = ()
    note: str = ""
    # For a timed movement; 0 means untimed, not zero seconds.
    seconds: int = 0
    # The reps and weight were hard going, so don't go up next time.
    struggled: bool = False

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
        if self.struggled:
            payload["struggled"] = True
        return payload

    @property
    def top_set(self) -> SetLog | None:
        """The heaviest set, reps breaking a tie, or None for a set-less entry."""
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
            struggled=bool(payload.get("struggled", False)),
        )


def exercise_key(name: str) -> str:
    """One exercise however it was typed: case and surrounding space aside."""
    return name.strip().casefold()


def merged_spellings(entries: Iterable[Entry]) -> tuple[Entry, ...]:
    """One entry per exercise in a session, spellings merged. For display and prompts only."""
    merged: dict[str, Entry] = {}
    for entry in entries:
        key = exercise_key(entry.exercise)
        before = merged.get(key)
        merged[key] = (
            entry
            if before is None
            else replace(
                entry,
                sets=(*before.sets, *entry.sets),
                seconds=entry.seconds or before.seconds,
                struggled=before.struggled or entry.struggled,
            )
        )
    return tuple(merged.values())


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


DIET_KINDS: tuple[str, ...] = ("food", "drink")


@dataclass(frozen=True)
class DietItem:
    """Something eaten or drunk routinely, and on how many days of a week (0: less often).

    `stopped` is kept rather than deleted, so the insight can see the change.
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
    """A typical-day description, the diet's old shape. Still read and written
    back so the round trip doesn't drop it."""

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

    `zone_seconds` is time in each heart rate reserve zone, from `zone_low_bpm`
    up; `max_zone_*` the same against % of max heart rate. Empty when the
    detail fetch failed, so the activity itself is still kept.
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
    # Kept per day: Garmin moves it on its own when auto goal is on.
    steps_goal: int = 0
    body_battery_high: int = 0
    body_battery_low: int = 0
    intensity_minutes: int = 0
    training_readiness: int = 0
    training_readiness_level: str = ""
    # Grams, as Garmin keeps it; 0 on days without a weigh-in.
    weight_grams: int = 0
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

    Garmin only gives the latest reading, so one is made per sync, never backfilled.
    """

    date: str
    vo2max: float = 0.0
    lactate_threshold_bpm: int = 0
    lactate_threshold_pace_seconds_per_km: int = 0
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

    Filled in, or corrected, an exercise at a time on the day; later only removals.
    """

    date: str
    block: str
    day: str
    entries: tuple[Entry, ...] = ()

    def with_entry(self, entry: Entry) -> Session:
        """Add `entry`, or replace the one already recorded for that exercise, to fix a typo."""
        others = tuple(e for e in self.entries if e.exercise != entry.exercise)
        if len(others) == len(self.entries):
            return replace(self, entries=(*self.entries, entry))
        # Rebuilt in place, so re-saving keeps the order they were performed.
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
    # The date, not the age, so `age_on` stays right after a birthday.
    birth_date: str = ""
    # One note per exercise name, overwritten on save: a reminder, not a record.
    exercise_notes: dict[str, str] = field(default_factory=dict)
    # The cable stack's rope height by exercise name, kept like the notes.
    cable_heights: dict[str, str] = field(default_factory=dict)

    @property
    def current_block(self) -> Block | None:
        """The most recently started block, or None before the first import."""
        if not self.blocks:
            return None
        return max(self.blocks, key=lambda b: b.started)

    def block(self, block_id: str) -> Block | None:
        return next((b for b in self.blocks if b.id == block_id), None)

    def day_label(self, session: Session) -> str:
        """A session's day as its own block named it, else as a loose day, else its key."""
        block = self.block(session.block)
        day = block.days.get(session.day) if block else None
        return (day.label if day else "") or LOOSE_DAYS.get(session.day, session.day)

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
                # `or entry.seconds`: the finisher records a time and no sets.
                if entry.exercise == exercise and (entry.sets or entry.seconds):
                    return entry, session.date
        return None

    def history(self, slot: str) -> tuple[tuple[str, str, SetLog], ...]:
        """Every logged set for a slot as (date, exercise, heaviest set), oldest first."""
        out: list[tuple[str, str, SetLog]] = []
        for session in sorted(self.sessions, key=lambda s: s.date):
            for entry in session.entries:
                top = entry.top_set
                if entry.slot == slot and top is not None:
                    out.append((session.date, entry.exercise, top))
        return tuple(out)

    def with_session(self, session: Session) -> Log:
        """Append a whole session."""
        return replace(self, sessions=(*self.sessions, session))

    def with_entry(self, when: str, block: str, day: str, entry: Entry) -> Log:
        """Record one exercise into the session for a date and day, starting it if need be."""
        for index, session in enumerate(self.sessions):
            if session.date == when and session.day == day:
                updated = session.with_entry(entry)
                return replace(
                    self,
                    sessions=(*self.sessions[:index], updated, *self.sessions[index + 1 :]),
                )
        started = Session(date=when, block=block, day=day, entries=(entry,))
        return replace(self, sessions=(*self.sessions, started))

    def without_entry(self, when: str, day: str, *names: str) -> Log:
        """Take an exercise out of a session by its `names`, and the session if that empties it.

        A hand-typed slot that nothing else uses goes with it.
        """
        kept = []
        slots: set[str] = set()
        shown = self.session_on(when, day)
        for session in self.sessions:
            if session is shown:
                entries = tuple(e for e in session.entries if e.exercise not in names)
                slots.update(e.slot for e in session.entries if e.exercise in names)
                if not entries:
                    continue
                session = replace(session, entries=entries)
            kept.append(session)
        slots -= {*DEFAULT_SLOTS, *(e.slot for s in kept for e in s.entries)}
        slots -= {e.slot for b in self.blocks for d in b.days.values() for e in d.exercises}
        return replace(
            self,
            sessions=tuple(kept),
            slots=tuple(s for s in self.slots if s not in slots),
        )

    def session_on(self, when: str, day: str) -> Session | None:
        """The session for a date and day, if there is one."""
        return next(
            (s for s in self.sessions if s.date == when and s.day == day),
            None,
        )

    def excluding(self, when: str, day: str) -> Log:
        """This log without one session, so suggestions don't chase the set just typed."""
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
        """Track `slot` if it isn't already, so prompts and insights see a hand-typed slot."""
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
        return replace(self, exercise_notes=_with_text(self.exercise_notes, exercise, note))

    def with_cable_height(self, exercise: str, height: str) -> Log:
        """Set `exercise`'s rope height; blank removes it."""
        return replace(self, cable_heights=_with_text(self.cable_heights, exercise, height))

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

        Retention is enforced at write time, so the document can't outgrow the
        window. A blank `birth_date` keeps the one on record.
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

        HRR zones, or with `of_max` % of max heart rate. Zone 1 is always 0: rest
        between sets and warm-ups would swamp it.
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
        """(total metres, run count) for runs on/after `cutoff`."""
        runs = [
            a
            for a in self.garmin_activities
            if a.date >= cutoff and a.activity_type in RUNNING_ACTIVITY_TYPES
        ]
        return sum(a.distance_meters for a in runs), len(runs)

    def garmin_running_distance_between(self, start: str, end: str) -> tuple[int, int]:
        """(total metres, run count) for runs in `[start, end]`, both inclusive."""
        runs = [
            a
            for a in self.garmin_activities
            if start <= a.date <= end and a.activity_type in RUNNING_ACTIVITY_TYPES
        ]
        return sum(a.distance_meters for a in runs), len(runs)

    def latest_garmin_zone_boundaries(self, of_max: bool = False) -> tuple[int, ...]:
        """The bpm each zone starts at, from the most recent activity that has them."""
        for activity in reversed(self.garmin_activities):
            low_bpm = activity.max_zone_low_bpm if of_max else activity.zone_low_bpm
            if len(low_bpm) == GARMIN_ZONE_COUNT:
                return low_bpm
        return ()

    @property
    def latest_garmin_fitness(self) -> GarminFitness | None:
        """The most recent VO2max/lactate threshold snapshot, or None before the first one."""
        return self.garmin_fitness[-1] if self.garmin_fitness else None

    @property
    def latest_garmin_day(self) -> GarminDay | None:
        """The most recently synced day, or None before the first sync."""
        return self.garmin_days[-1] if self.garmin_days else None

    def garmin_hrv_since(self, cutoff: str) -> tuple[GarminDay, ...]:
        """Days on/after `cutoff` with an overnight HRV reading, oldest first."""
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
                "cable_heights": dict(sorted(self.cable_heights.items())),
            },
            indent=2,
        )

    @classmethod
    def from_json(cls, raw: str) -> Log:
        """Parse a log document, tolerating anything but invalid JSON and a future schema."""
        try:
            payload: dict[str, Any] = json.loads(raw)
            version = int(payload.get("schema", SCHEMA_VERSION))
            if version <= SCHEMA_VERSION:
                return cls._from_payload(payload)
        except Exception as exc:
            # The parser's own message quotes the value, and callers log this one.
            raise ValueError(f"the log doesn't parse ({type(exc).__name__})") from exc
        raise ValueError(
            f"log document is schema {version}, this build understands "
            f"{SCHEMA_VERSION}. Refusing to read it rather than overwriting it."
        )

    @classmethod
    def _from_payload(cls, payload: dict[str, Any]) -> Log:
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
            exercise_notes=_texts(payload.get("exercise_notes")),
            cable_heights=_texts(payload.get("cable_heights")),
        )
