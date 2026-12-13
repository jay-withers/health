"""The read-only MCP server behind /mcp.

Its answers leave for Claude, so every field sent is picked by name here: never
medication, conditions, diet, chat, saved insights or anything typed as a note.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import Field

from . import store
from .insights import format_sets, garmin_lines
from .model import Block, Entry, Exercise, Log, exercise_key, merged_spellings
from .progression import next_suggestion

Days = Annotated[int, Field(ge=1, le=365, description="How many days back to look.")]


def training_summary(days: Days = 7) -> str:
    """The current training block and prescription, recent sessions and active goals."""
    log = _log()
    today = _today()
    block = log.current_block
    lines = ["Current training block:"]
    if block is None:
        lines.append("- none")
    else:
        due = " (due for rotation)" if block.due(today) else ""
        lines.append(f"- {block.name}, week {block.week_of(today)} of {block.weeks}{due}")
        for day in block.days.values():
            lines.append(f"\n{day.label}:")
            lines.extend(f"- {_prescription(exercise)}" for exercise in day.exercises)

    cutoff = _first_day(today, days)
    lines.append(f"\nSessions in the last {days} days:")
    recent = sorted((s for s in log.sessions if s.date >= cutoff), key=lambda s: s.date)
    for session in recent:
        done = "; ".join(f"{e.exercise} {_done(e)}" for e in merged_spellings(session.entries))
        lines.append(f"- {session.date} ({log.day_label(session)}): {done}")
    if not recent:
        lines.append("- none")

    lines.append("\nActive goals:")
    goals = [g for g in log.goals if g.status == "active"]
    lines.extend(
        f"- {g.title} (by {g.target_date})" if g.target_date else f"- {g.title}" for g in goals
    )
    if not goals:
        lines.append("- none")
    return "\n".join(lines)


def exercise_history(
    exercise: Annotated[str, Field(description="A name from list_exercises.")],
) -> str:
    """Every set logged for one exercise, newest first, and the weight to try next."""
    log = _log()
    key = exercise_key(exercise)
    logged = [
        (session.date, entry)
        for session in sorted(log.sessions, key=lambda s: s.date, reverse=True)
        for entry in merged_spellings(session.entries)
        if exercise_key(entry.exercise) == key
    ]
    block = log.current_block
    prescribed = [(label, e) for label, e in _prescribed(block) if exercise_key(e.name) == key]
    if not logged and not prescribed:
        raise ToolError("No exercise by that name. Call list_exercises for the names.")

    name = logged[0][1].exercise if logged else prescribed[0][1].name
    lines = [f"{name.strip()}, newest first:"]
    lines.extend(f"- {when}: {_done(entry)}" for when, entry in logged)
    if not logged:
        lines.append("Nothing logged yet.")

    if block is None or not prescribed:
        lines.append("\nNot in the current block, so there is no suggested weight.")
        return "\n".join(lines)
    lines.append("\nNext time:")
    for label, movement in prescribed:
        spelled = _spelled_as(log, movement.name)
        suggestion, previous = next_suggestion(spelled, block.id, movement)
        if suggestion is None:
            lines.append(f"- {label}: no weight or rep target for this one")
            continue
        load = f"{suggestion.weight_label}kg for " if suggestion.weight else ""
        why = suggestion.reason
        # The rule's first-outing wording is about this block, which the history above isn't.
        if logged and previous is None and not suggestion.struggled:
            why = "not done yet in this block"
        lines.append(f"- {label}: {load}{suggestion.reps} reps ({why})")
    return "\n".join(lines)


def list_exercises() -> str:
    """The name of every exercise logged or in the current block."""
    log = _log()
    current = {exercise_key(e.name): e.name for _label, e in _prescribed(log.current_block)}
    names = dict(current)
    for session in sorted(log.sessions, key=lambda s: s.date):
        names.update({exercise_key(e.exercise): e.exercise for e in session.entries})
    lines = [
        f"- {name.strip()} (current block)" if key in current else f"- {name.strip()}"
        for key, name in sorted(names.items())
        if key
    ]
    return "\n".join(lines) or "No exercises yet."


def activity_and_recovery(days: Days = 7) -> str:
    """Garmin activities, with average steps, resting heart rate and sleep."""
    today = _today()
    lines = garmin_lines(_log(), _first_day(today, days), days, unfinished=today.isoformat())
    return "\n".join(lines).strip() or "No Garmin data has synced."


TOOLS = (training_summary, exercise_history, list_exercises, activity_and_recovery)


def session_manager() -> StreamableHTTPSessionManager:
    """A new server's request handler: its `run()` works only once, so one per app."""
    server = MCPServer(
        "health",
        instructions="Read-only access to one person's strength training log and Garmin data.",
        # A listen stream would hold the instance up, as a GET one would.
        subscriptions=False,
    )
    for tool in TOOLS:
        server.add_tool(
            tool, annotations=ToolAnnotations(read_only_hint=True), structured_output=False
        )
    server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        # Guards an unauthenticated server on localhost; here every request carries a token
        # no browser holds, and a list of allowed hosts would have to track the domains.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return server.session_manager


def _log() -> Log:
    log, _generation = store.load()
    return log


def _today() -> date:
    return datetime.now(UTC).date()


def _first_day(today: date, days: int) -> str:
    """The first of the `days` calendar days ending today."""
    return (today - timedelta(days=days - 1)).isoformat()


def _spelled_as(log: Log, name: str) -> Log:
    """`log` with every spelling of `name` recorded as it, so the rule sees what the history does.

    The rule matches names exactly, and reads one entry per session.
    """
    key = exercise_key(name)
    return replace(
        log,
        sessions=tuple(
            replace(
                session,
                entries=tuple(
                    replace(e, exercise=name) if exercise_key(e.exercise) == key else e
                    for e in merged_spellings(session.entries)
                ),
            )
            for session in log.sessions
        ),
    )


def _prescribed(block: Block | None) -> list[tuple[str, Exercise]]:
    """(day label, exercise) for everything `block` prescribes."""
    days = block.days.values() if block else ()
    return [(day.label, exercise) for day in days for exercise in day.exercises]


def _prescription(exercise: Exercise) -> str:
    line = f"{exercise.slot}: {exercise.name}"
    if exercise.tracked:
        line += f", {exercise.sets} sets of {exercise.rep_range_label} reps"
    return line


def _done(entry: Entry) -> str:
    """What was performed. Never `entry.note`."""
    parts = [format_sets(entry.sets) if entry.sets else "", entry.time_label]
    if entry.struggled:
        parts.append("struggled")
    # No sets and no time is a finisher ticked done.
    return ", ".join(p for p in parts if p) or "done"
