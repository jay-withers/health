"""AI training insight, weekly from a Cloud Run job or on request."""

from __future__ import annotations

import json
import logging
import urllib.request
import uuid
from datetime import UTC, date, datetime, timedelta
from itertools import dropwhile
from typing import Any

from .model import (
    GARMIN_ZONE_COUNT,
    DietItem,
    Entry,
    Insight,
    Log,
    SetLog,
    exercise_key,
    merged_spellings,
)
from .settings import google_auth_headers, settings

logger = logging.getLogger(__name__)

MODEL = "gemini-3.5-flash-lite"

# 1 gives exactly one insight with next-block suggestions before the "due" banner.
BLOCK_ENDING_SOON_WEEKS = 1

# Covers most washouts and the build-back after an injury.
RECENTLY_ENDED_WEEKS = 6

# Two weeks allows for a missed Sunday.
PREVIOUS_INSIGHT_MAX_DAYS = 14

SYSTEM_PROMPT = (
    "You write a short, encouraging weekly summary of someone's strength "
    "training for them to read in their training log. Two or three short "
    "paragraphs, plain text, no headings or bullet points. Note real "
    "progress, flag anything that looks stalled, and never suggest anything "
    "that would aggravate a listed active injury or condition. When the "
    "prompt says the current block is ending soon and gives recent "
    "progression by slot, add a short closing paragraph suggesting specific "
    "exercises or progressions for one or two slots that look ready for a "
    "change in the next block, weighing active goals and avoiding anything "
    "that would aggravate a listed condition. When Garmin cardio activity or "
    "recovery data is given, weave in a brief, specific mention of it (a run "
    "or ride alongside the lifting, time spent in the higher heart rate "
    "zones, a sleep or resting-heart-rate trend worth flagging) rather than "
    "listing it separately — it is context for the same week, not a second "
    "report. A typical week's food and drink and current (and recently "
    "stopped) medication or supplements may be given: mention the diet only where it bears on the "
    "week (protein against the training, alcohol or caffeine against sleep "
    "and recovery), bear in mind "
    "that some medications affect heart rate, recovery or performance when "
    "reading the Garmin data, and never advise starting, stopping or changing "
    "a medication. Start dates are given, and anything stopped or resolved "
    "in the last few weeks is listed: a medication, food or drink started, "
    "changed or stopped recently is a likely reason for a change in heart "
    "rate, sleep or performance, and an injury or condition resolved recently means "
    "building back gradually rather than training as if it never happened. "
    "When their age is given, let it inform what counts as good "
    "progress and how much recovery to expect, without dwelling on it. "
    "When the previous summary is given, don't repeat what it said about the "
    "diet, medication, goals or age, which rarely change from week to week: "
    "mention one again only when this week gives a new reason to. A lift "
    "still stalled or an active condition still needing care is always worth "
    "flagging again, saying it is still the case."
)


def generate_insight(log: Log, today: date | None = None) -> Insight:
    """A new training insight, built from the log as it stands right now."""
    today = today or datetime.now(UTC).date()
    summary = _complete(_prompt(log, today) + _previous_lines(log, today))
    return Insight(
        id=uuid.uuid4().hex[:12],
        week_of=today.isoformat(),
        summary=summary,
        generated_at=today.isoformat(),
    )


def _prompt(log: Log, today: date) -> str:
    cutoff = (today - timedelta(days=7)).isoformat()
    recent = [s for s in log.sessions if s.date >= cutoff]
    achieved = [a for a in log.achievements if a.date >= cutoff]
    active_goals = [g for g in log.goals if g.status == "active"]

    lines = []
    # Left out, not "unknown", before a Garmin sync has read it.
    age = log.age_on(today)
    if age is not None:
        lines.append(f"Their age: {age}.\n")
    lines.append(f"Training sessions in the last 7 days (since {cutoff}):")
    if recent:
        for session in recent:
            performed = ", ".join(_performed(entry) for entry in session.entries)
            lines.append(f"- {session.date} ({session.day}): {performed or 'nothing logged'}")
    else:
        lines.append("- none")
    lines.extend(_struggle_lines(log))

    lines.append("\nAchievements logged this week:")
    if achieved:
        lines.extend(f"- {a.title}" for a in achieved)
    else:
        lines.append("- none")

    ended_since = _ended_since(today)
    lines.extend(_condition_lines(log, ended_since))
    lines.extend(_diet_lines(log, ended_since))
    lines.extend(_medication_lines(log, ended_since))

    lines.append("\nActive goals:")
    if active_goals:
        lines.extend(f"- {g.title}" for g in active_goals)
    else:
        lines.append("- none")

    lines.extend(garmin_lines(log, cutoff))

    block = log.current_block
    lines.append("\nCurrent training block:")
    if block is None:
        lines.append("- none")
    else:
        week = block.week_of(today)
        remaining = block.weeks - week
        status = " (due for rotation)" if block.due(today) else ""
        lines.append(f"- {block.name}, week {week} of {block.weeks}{status}")

        if remaining <= BLOCK_ENDING_SOON_WEEKS:
            lines.append(
                "\nThis block is ending soon. Recent progression by slot, for "
                "suggesting exercises for the next block:"
            )
            for slot in log.slots:
                history = log.history(slot)
                if not history:
                    continue
                progression = ", ".join(
                    f"{when} {exercise} ({set_.reps}x{set_.weight}kg)"
                    for when, exercise, set_ in history[-3:]
                )
                lines.append(f"- {slot}: {progression}")

    return "\n".join(lines)


def _previous_lines(log: Log, today: date) -> str:
    """The last insight's text, so this one says something new; the last saved, not emailed."""
    since = (today - timedelta(days=PREVIOUS_INSIGHT_MAX_DAYS)).isoformat()
    recent = sorted((i for i in log.insights if i.week_of >= since), key=lambda i: i.week_of)
    summary = recent[-1].summary.strip() if recent else ""
    if not summary:
        return ""
    return f"\n\nThe previous summary ({recent[-1].week_of}), not to repeat:\n{summary}"


def _performed(entry: Entry) -> str:
    if not entry.sets:
        return entry.exercise
    struggled = ", struggled" if entry.struggled else ""
    return f"{entry.exercise} ({format_sets(entry.sets)}{struggled})"


def _struggle_lines(log: Log) -> list[str]:
    """Exercises whose last outing, however long ago, was a struggle."""
    last: dict[str, tuple[str, Entry]] = {}
    for session in sorted(log.sessions, key=lambda s: s.date):
        for entry in merged_spellings(session.entries):
            if entry.sets:
                last[exercise_key(entry.exercise)] = (session.date, entry)
    lines = [
        f"- {entry.exercise}: {format_sets(entry.sets)} on {when}"
        for when, entry in last.values()
        if entry.struggled
    ]
    if not lines:
        return []
    return ["\nStruggled with last time (don't suggest going heavier on these):", *lines]


def _diet_lines(log: Log, ended_since: str) -> list[str]:
    """A typical week's food and drink, most often first, then anything given up recently."""
    lines = ["\nTypical diet (food and drink in a usual week):"]
    current = {kind: log.diet_items_of(kind) for kind in ("food", "drink")}
    stopped = [i for i in log.stopped_diet_items if i.stopped >= ended_since]
    if not any(current.values()) and not log.diet:
        lines.append("- none recorded")
    for kind, heading in (("food", "Food"), ("drink", "Drinks")):
        items = current[kind]
        if not items:
            continue
        lines.append(f"{heading}:")
        for i in items:
            line = f"- {_diet_what(i)}: {i.days_label}{_since(i.since)}"
            lines.append(f"{line}; {i.note}" if i.note else line)
    # A pre-list free-text diet still counts until deleted; only the latest.
    if log.diet:
        latest = max(log.diet, key=lambda d: d.since)
        described = "\n  ".join(
            line.strip() for line in latest.description.splitlines() if line.strip()
        )
        lines += [f"Described in words before the list (from {latest.since}):", f"- {described}"]
        figures = [
            f"~{latest.calories} kcal" if latest.calories else "",
            f"~{latest.protein_g} g protein" if latest.protein_g else "",
        ]
        if any(figures):
            lines.append(f"- a typical day: {', '.join(f for f in figures if f)}")
    if stopped:
        lines.append(f"Stopped in the last {RECENTLY_ENDED_WEEKS} weeks:")
        lines.extend(f"- {_diet_what(i)}, {i.days_label}: stopped {i.stopped}" for i in stopped)
    return lines


def _diet_what(item: DietItem) -> str:
    return f"{item.name} ({item.amount})" if item.amount else item.name


def _ended_since(today: date) -> str:
    """The earliest stop or resolve date still listed as a recent change."""
    return (today - timedelta(weeks=RECENTLY_ENDED_WEEKS)).isoformat()


def _since(started: str) -> str:
    return f" (since {started})" if started else ""


def _condition_lines(log: Log, ended_since: str) -> list[str]:
    """Active conditions, then any resolved recently; that section is left out when empty."""
    lines = ["\nActive injuries/conditions to avoid aggravating:"]
    active = [c for c in log.conditions if c.status == "active"]
    if not active:
        lines.append("- none")
    for c in active:
        line = f"- {c.body_part}{_since(c.started)}"
        lines.append(f"{line}: {c.note}" if c.note else line)
    resolved = sorted(
        (c for c in log.conditions if c.status != "active" and c.resolved >= ended_since),
        key=lambda c: c.resolved,
        reverse=True,
    )
    if resolved:
        lines.append(f"Resolved in the last {RECENTLY_ENDED_WEEKS} weeks (build back gradually):")
        for c in resolved:
            line = f"- {c.body_part}{_since(c.started)}, resolved {c.resolved}"
            lines.append(f"{line}: {c.note}" if c.note else line)
    return lines


def _medication_lines(log: Log, ended_since: str) -> list[str]:
    """What is being taken, with when it started, then anything stopped recently."""
    lines = ["\nCurrent medication and supplements:"]
    taking = sorted((m for m in log.medications if m.status == "active"), key=lambda m: m.name)
    if not taking:
        lines.append("- none")
    for m in taking:
        line = " ".join(part for part in (m.name, m.dose, m.frequency) if part) + _since(m.started)
        lines.append(f"- {line}: {m.note}" if m.note else f"- {line}")
    # A stop then a restart of the same thing would read as a washout.
    current = {m.name.casefold() for m in taking}
    stopped = sorted(
        (
            m
            for m in log.medications
            if m.status != "active"
            and m.stopped >= ended_since
            and m.name.casefold() not in current
        ),
        key=lambda m: m.stopped,
        reverse=True,
    )
    if stopped:
        lines.append(f"Stopped in the last {RECENTLY_ENDED_WEEKS} weeks:")
        lines.extend(
            f"- {' '.join(part for part in (m.name, m.dose) if part)}: stopped {m.stopped}"
            for m in stopped
        )
    return lines


def format_sets(sets: tuple[SetLog, ...]) -> str:
    """Every set as reps and load (`10/10/6 x 24kg`), so the model can see a stall."""
    reps = "/".join(str(s.reps) for s in sets)
    weights = {s.weight for s in sets}
    if weights == {0}:
        return f"{reps} reps"
    if len(weights) == 1:
        return f"{reps} x {sets[0].weight:g}kg"
    return ", ".join(f"{s.reps} x {s.weight:g}kg" for s in sets)


def garmin_lines(log: Log, cutoff: str, days_covered: int = 7, unfinished: str = "") -> list[str]:
    """Cardio activity and recovery since `cutoff`; absent if nothing has synced.

    `unfinished` is a day still under way, whose step count stays out of the average.
    """
    activities = [a for a in log.garmin_activities if a.date >= cutoff]
    days = [d for d in log.garmin_days if d.date >= cutoff]
    if not log.garmin_activities and not log.garmin_days:
        return []

    # Said so the model doesn't read "Z4" as a share of max heart rate.
    lines = [
        f"\nGarmin activity in the last {days_covered} days "
        "(heart rate zones are % of heart rate reserve):"
    ]
    if activities:
        for a in activities:
            detail = f"{a.duration_seconds // 60} min"
            if a.avg_hr:
                detail += f", avg {a.avg_hr} bpm"
            if a.max_hr:
                detail += f", max {a.max_hr} bpm"
            if len(a.zone_seconds) == GARMIN_ZONE_COUNT:
                zones = ", ".join(
                    f"Z{zone + 1} {seconds // 60}m"
                    for zone, seconds in enumerate(a.zone_seconds)
                    if seconds
                )
                if zones:
                    detail += f" ({zones})"
            lines.append(f"- {a.date} {a.activity_type}: {detail}")
    else:
        lines.append("- no activities logged")

    if days:
        steps = [d.steps for d in days if d.date != unfinished]
        resting_hrs = [d.resting_hr for d in days if d.resting_hr]
        sleeps = [d.sleep_seconds for d in days if d.sleep_seconds]
        recovery = []
        if steps:
            recovery.append(f"average {sum(steps) // len(steps)} steps/day")
        if resting_hrs:
            recovery.append(
                f"average resting heart rate {sum(resting_hrs) // len(resting_hrs)} bpm"
            )
        if sleeps:
            recovery.append(f"average sleep {sum(sleeps) // len(sleeps) // 60}m/night")
        if recovery:
            lines.append(f"\nRecovery, last {days_covered} days: {', '.join(recovery)}.")

    return lines


def _complete(prompt: str) -> str:
    return complete(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ]
    )


def complete(messages: list[dict[str, str]]) -> str:
    """Gemini's reply to `messages`. Errors never quote the prompt or the reply."""
    project = settings().gcp_project
    if not project:
        raise RuntimeError("GCP_PROJECT is not set, so there is no project to call Gemini in")

    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    turns = [m for m in messages if m["role"] != "system"]
    # Gemini wants the user to speak first; a trimmed chat can start mid-exchange.
    turns = list(dropwhile(lambda m: m["role"] == "assistant", turns))
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [
            {
                "role": "model" if m["role"] == "assistant" else "user",
                "parts": [{"text": m["content"]}],
            }
            for m in turns
        ],
        "generationConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}},
    }
    request = urllib.request.Request(
        # The EU endpoint, so health data is processed there; `global` would not promise that.
        f"https://aiplatform.eu.rep.googleapis.com/v1/projects/{project}/locations/eu"
        f"/publishers/google/models/{MODEL}:generateContent",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", **google_auth_headers()},
    )
    # S310: a fixed https:// host, not caller-supplied.
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
        return _reply_text(json.loads(response.read().decode("utf-8")))


def _reply_text(payload: dict[str, Any]) -> str:
    candidates = payload.get("candidates")
    if not candidates:
        reason = payload.get("promptFeedback", {}).get("blockReason", "no candidates")
        raise RuntimeError(f"Gemini gave no reply: {reason}")

    finish = candidates[0].get("finishReason", "no finish reason")
    if finish != "STOP":
        raise RuntimeError(f"Gemini did not finish its reply: {finish}")

    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if not text:
        raise RuntimeError("Gemini's reply was empty")
    return text
