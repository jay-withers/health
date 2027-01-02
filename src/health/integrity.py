"""The rules a training log must keep, checked wherever it is read or written.

`Log.from_json` forgives missing fields, so a parse alone proves little. Only
the impossible is a rule (implausible values are refused at the form), and a
problem names a position, never an exercise or weight. Only `summary` may be logged.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Iterable
from datetime import date
from typing import Any

from .model import DIET_KINDS, Log

__all__ = ["Parsed", "added", "check", "check_parsed", "dump", "parse", "summary"]

Parsed = tuple[Log, Any]


def parse(raw: bytes) -> Parsed:
    """The log, and the stored `schema` stamp for `dump` to put back.

    The stamp is kept so a deliberate schema bump isn't reported as lost data.
    """
    stamp = json.loads(raw).get("schema")
    return Log.from_json(raw.decode("utf-8")), stamp


def dump(parsed: Parsed) -> str:
    log, stamp = parsed
    payload = json.loads(log.to_json())
    if stamp is not None:
        payload["schema"] = stamp
    return json.dumps(payload)


def check_parsed(parsed: Parsed) -> list[str]:
    return check(parsed[0])


def check(log: Log) -> list[str]:
    """One line per broken rule; empty when the log is consistent."""
    problems: list[str] = []

    for name, ids in (
        ("blocks", (b.id for b in log.blocks)),
        ("achievements", (a.id for a in log.achievements)),
        ("conditions", (c.id for c in log.conditions)),
        ("diet_items", (i.id for i in log.diet_items)),
        ("diet", (d.id for d in log.diet)),
        ("medications", (m.id for m in log.medications)),
        ("goals", (g.id for g in log.goals)),
        ("insights", (i.id for i in log.insights)),
        ("garmin_activities", (a.id for a in log.garmin_activities)),
    ):
        problems += _duplicates(name, "id", ids)
    problems += _duplicates("garmin_days", "date", (d.date for d in log.garmin_days))
    problems += _duplicates("garmin_fitness", "date", (f.date for f in log.garmin_fitness))
    for position, item in enumerate(log.diet_items):
        if not 0 <= item.days_per_week <= 7:
            problems.append(f"diet_items[{position}]: days a week is not 0-7")
        if item.kind not in DIET_KINDS:
            problems.append(f"diet_items[{position}]: kind is not food or drink")
        # Blank means unknown. A non-date would compare wrongly against date windows.
        for field in ("since", "stopped"):
            value = getattr(item, field)
            if value and not _is_date(value):
                problems.append(f"diet_items[{position}]: {field} is not YYYY-MM-DD")
        if _is_date(item.since) and _is_date(item.stopped) and item.since > item.stopped:
            problems.append(f"diet_items[{position}]: since is after stopped")

    keys: Counter[tuple[str, str]] = Counter()
    for position, session in enumerate(log.sessions):
        if _is_date(session.date):
            keys[(session.date, session.day)] += 1
            where = f"sessions (date {session.date}, day {session.day})"
        else:
            # Its sets are still checked, or fixing the date would surface "new" problems.
            where = f"sessions[{position}]"
            problems.append(f"{where}: date is not YYYY-MM-DD")

        exercises = Counter(e.exercise for e in session.entries)
        repeated = sum(1 for n in exercises.values() if n > 1)
        if repeated:
            problems.append(f"{where}: {repeated} exercise(s) recorded twice")

        for e, entry in enumerate(session.entries):
            if entry.seconds < 0:
                problems.append(f"{where} entry {e}: negative time")
            for s, logged in enumerate(entry.sets):
                if logged.reps < 0:
                    problems.append(f"{where} entry {e} set {s}: negative reps")
                if not math.isfinite(logged.weight):
                    problems.append(f"{where} entry {e} set {s}: load is not a number")
                elif logged.weight < 0:
                    problems.append(f"{where} entry {e} set {s}: negative load")

    for (when, day), count in sorted(keys.items()):
        if count > 1:
            problems.append(f"sessions (date {when}, day {day}): recorded {count} times")

    return problems


_LIST = re.compile(r"(?:\$\.)?([a-z_]+)")


def summary(problems: list[str]) -> str:
    """`problems` for a log line: how many, and in which lists.

    In full, one names a date, an id, or the exercise a note is about.
    """
    lists = sorted({m[1] if (m := _LIST.match(p)) else "the document" for p in problems})
    return f"{len(problems)} problem(s) in {', '.join(lists)}"


# What a removal earlier in the log changes in an old problem's text.
_POSITION = re.compile(r"\[\d+\](?=:| entry)| entry \d+( set \d+)?(?=:)")
_COUNT = re.compile(r"\d+(?= times$| exercise\(s\) recorded twice$)")


def added(before: Iterable[str], after: Iterable[str]) -> list[str]:
    """The problems in `after` of any kind there is now more of than in `before`."""

    def kind(problem: str) -> str:
        return _COUNT.sub("", _POSITION.sub("", problem))

    def tally(problems: Iterable[str]) -> Counter[str]:
        kinds: Counter[str] = Counter()
        for problem in problems:
            count = _COUNT.search(problem)
            kinds[kind(problem)] += int(count[0]) if count else 1
        return kinds

    after = list(after)
    more = tally(after) - tally(before)
    return [problem for problem in after if kind(problem) in more]


_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _is_date(text: str) -> bool:
    """`YYYY-MM-DD` and a real day; `fromisoformat` alone also takes ISO week dates."""
    if not _DATE.fullmatch(text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _duplicates(name: str, key: str, values: Iterable[str]) -> list[str]:
    counts = Counter(values)
    return [f"{name}: {key} {v} is used {n} times" for v, n in sorted(counts.items()) if n > 1]
