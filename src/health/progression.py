"""What to lift next, derived from what was actually lifted last. Pure: no I/O, no clock.

Double progression: hold the weight and climb the rep range, then add load
and drop back to the bottom of it.

    every set at or above the top of the range   -> add `increment`, back to rep_low
    any set below the bottom of the range        -> hold, and say so
    marked as a struggle                         -> hold, no extra rep
    otherwise                                    -> hold, one more rep

The weakest set decides (`min()`), so a strong first set can't hide two short ones.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from .model import Entry, Exercise, Log


@dataclass(frozen=True)
class Suggestion:
    """What to attempt, and the one-line reason the app will show for it."""

    weight: float
    reps: int
    reason: str
    # None on the first outing of a movement.
    last: Entry | None = None
    last_date: str = ""
    stalled: bool = False
    struggled: bool = False

    @property
    def weight_label(self) -> str:
        """`7.5` not `7.5000000001`, and `55` not `55.0`; to the gram, never in exponent form."""
        return f"{round(self.weight, 3):.12g}"


def suggest(
    exercise: Exercise,
    last: Entry | None = None,
    last_date: str = "",
) -> Suggestion | None:
    """The next prescription for `exercise`, or None for an untracked movement."""
    if not exercise.tracked:
        return None

    if last is None or not last.sets:
        return _first_outing(exercise)

    reps = [s.reps for s in last.sets]
    weight = max(s.weight for s in last.sets)
    weakest = min(reps)

    load = f"{weight:g}kg" if weight else "bodyweight"

    # Below the range it is a stall either way, handled further down.
    if last.struggled and weakest >= exercise.rep_low:
        return Suggestion(
            weight=weight,
            reps=min(weakest, exercise.rep_high),
            reason=f"You struggled last time \u2014 stay at {load}",
            last=last,
            last_date=last_date,
            struggled=True,
        )

    if weakest >= exercise.rep_high:
        # To the gram, or 7.6 + 0.1 comes out as 7.699999...
        heavier = round(weight + exercise.increment, 3)
        return Suggestion(
            weight=heavier,
            reps=exercise.rep_low,
            reason=(f"{exercise.rep_high}+ on every set at {weight:g}kg — up to {heavier:g}kg"),
            last=last,
            last_date=last_date,
        )

    if weakest < exercise.rep_low:
        short = f"dropped to {weakest}"
        why = f"You struggled last time and {short}" if last.struggled else f"{short} last time"
        return Suggestion(
            weight=weight,
            reps=exercise.rep_low,
            reason=f"{why}, below {exercise.rep_low} — stay at {load}",
            last=last,
            last_date=last_date,
            stalled=True,
            struggled=last.struggled,
        )

    target = min(weakest + 1, exercise.rep_high)
    return Suggestion(
        weight=weight,
        reps=target,
        reason=f"{weakest} last time — go for {target} at {weight:g}kg",
        last=last,
        last_date=last_date,
    )


def next_suggestion(
    log: Log, block_id: str, exercise: Exercise
) -> tuple[Suggestion | None, tuple[Entry, str] | None]:
    """What to attempt next in `block_id`, and the outing in that block it follows."""
    # Only this block, so a new one starts with empty boxes.
    previous = log.within_block(block_id).last_entry(exercise.name)
    suggestion = suggest(exercise, *(previous or ()))
    if previous is None:
        # A struggle carries into a new block; the placeholders don't.
        earlier = log.last_entry(exercise.name)
        if earlier and earlier[0].struggled:
            # No floor: this block's range isn't the one that was struggled with.
            suggestion = suggest(replace(exercise, rep_low=0), *earlier)
    return suggestion, previous


def _first_outing(exercise: Exercise) -> Suggestion:
    """The suggestion before there is any history: `seed_weight`, never shown as a session."""
    if exercise.seed_weight is not None:
        return Suggestion(
            weight=exercise.seed_weight,
            reps=exercise.rep_low,
            # The screen already prints the weight and reps ahead of this.
            reason="nothing logged yet",
        )
    return Suggestion(
        weight=0.0,
        reps=exercise.rep_low,
        reason="first time on this one — log what you do and it will track from there",
    )
