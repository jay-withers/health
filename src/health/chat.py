"""AI chat: a running conversation about training and health, on `/chat`.

Every turn re-sends the insight's context, built fresh from the log, so a
session logged mid-conversation shows on the next reply. Unlike the insight it
always includes the current block's prescription and recent results per slot.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from . import insights, store
from .model import Log

# Bounded so a long conversation doesn't grow every request's token bill.
CONTEXT_MESSAGES = 20

SLOT_HISTORY = 3

STORED_MESSAGES = 200

SYSTEM_PROMPT = (
    "You are a knowledgeable, friendly training and health companion built into "
    "someone's personal training log. Talk with them about their training, "
    "recovery, sleep, nutrition, injuries and general wellbeing, using the "
    "training log context you are given wherever it is relevant, and refer to "
    "specifics from it rather than speaking in generalities. Keep replies "
    "conversational and reasonably short, in plain text without markdown "
    "headings. Never suggest anything that would aggravate a listed active "
    "injury or condition. You are not a doctor: for anything that sounds like "
    "a medical problem — chest pain, fainting, a sudden or worsening injury, "
    "symptoms that persist — say plainly that they should see a GP or "
    "physiotherapist, and do not diagnose. Never advise starting, stopping or "
    "changing a medication or its dose: refer that to a GP or pharmacist."
)


@dataclass(frozen=True)
class Message:
    role: str  # "user" or "assistant"
    content: str
    at: str

    def to_json(self) -> dict[str, Any]:
        return {"role": self.role, "content": self.content, "at": self.at}

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> Message:
        return cls(
            role=str(payload.get("role", "")),
            content=str(payload.get("content", "")),
            at=str(payload.get("at", "")),
        )


def load() -> tuple[Message, ...]:
    raw = store.load_chat()
    if raw is None:
        return ()
    return parse(raw)


def parse(raw: str) -> tuple[Message, ...]:
    """The stored conversation, as `load` reads it and the backup checks it."""
    try:
        return tuple(Message.from_json(m) for m in json.loads(raw).get("messages", []))
    except Exception as exc:
        # The backup logs this, and the parser's own message can quote the chat.
        raise ValueError(f"the chat doesn't parse ({type(exc).__name__})") from exc


def save(messages: tuple[Message, ...]) -> None:
    store.save_chat(_dump(messages))


def _dump(messages: tuple[Message, ...]) -> str:
    kept = messages[-STORED_MESSAGES:]
    return json.dumps({"messages": [m.to_json() for m in kept]}, indent=2)


def append(exchange: tuple[Message, ...]) -> None:
    """Add a turn to whatever the stored conversation holds by now."""

    def add(raw: str | None) -> str:
        current = parse(raw) if raw is not None else ()
        # Already there if an earlier try's answer was lost.
        new = tuple(m for m in exchange if m not in current)
        return _dump((*current, *new))

    store.update_chat(add)


def clear() -> None:
    save(())


def send(
    log: Log, history: tuple[Message, ...], text: str, today: date | None = None
) -> tuple[Message, ...]:
    """`text` and the model's reply to it after `history`. Raises if the call fails."""
    today = today or datetime.now(UTC).date()
    now = datetime.now(UTC).isoformat(timespec="seconds")
    asked = Message(role="user", content=text, at=now)
    reply = insights.complete(_messages(log, (*history, asked), today))
    answered = Message(role="assistant", content=reply, at=now)
    return (asked, answered)


def _messages(log: Log, conversation: tuple[Message, ...], today: date) -> list[dict[str, str]]:
    context = (
        f"Today is {today.isoformat()}. Their training log as it stands right now:\n\n"
        + insights._prompt(log, today)
        + _block_lines(log)
        + _history_lines(log)
    )
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "system", "content": context},
        *({"role": m.role, "content": m.content} for m in conversation[-CONTEXT_MESSAGES:]),
    ]


def _block_lines(log: Log) -> str:
    """The current block's prescription: every day's exercises, sets and reps."""
    block = log.current_block
    if block is None:
        return ""

    lines = [f"\n\nCurrent block's exercises ({block.name}, started {block.started}):"]
    for day in block.days.values():
        lines.append(f"{day.label}:")
        for e in day.exercises:
            if not e.tracked:
                lines.append(f"- {e.slot}: {e.name} (untracked finisher)")
                continue
            detail = f"{e.sets} sets of {e.rep_range_label}"
            if e.rest_seconds:
                detail += f", {e.rest_seconds}s rest"
            if e.seed_weight is not None:
                detail += f", starting at {e.seed_weight:g}kg"
            lines.append(f"- {e.slot}: {e.name} ({detail})")
    return "\n".join(lines)


def _history_lines(log: Log) -> str:
    """The last few heaviest sets per slot, across blocks — the before to compare with."""
    lines = []
    for slot in log.slots:
        recent = log.history(slot)[-SLOT_HISTORY:]
        if recent:
            progression = ", ".join(
                f"{when} {exercise} {set_.reps}x{set_.weight:g}kg"
                for when, exercise, set_ in recent
            )
            lines.append(f"- {slot}: {progression}")
    if not lines:
        return ""
    return "\n\nRecent results by slot (heaviest set per session):\n" + "\n".join(lines)
