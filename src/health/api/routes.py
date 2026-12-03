"""Every page the application serves.

Server-rendered Jinja2. `POST` handlers redirect rather than render, so a reload
after logging a session does not offer to submit it twice — which on an
append-only log would mean a duplicate session rather than a harmless no-op.
The exception is a save that is refused: it renders the page again with what was
typed (`_session_page`, `_block_page`, `_item_form`), and submitting that twice records nothing.
"""

from __future__ import annotations

import logging
import math
import os
import pathlib
import re
import statistics
import unicodedata
import uuid
from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote

from appkit import csrf
from appkit import manifest as app_manifest
from fastapi import APIRouter, Form, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .. import store
from ..model import (
    DIET_KINDS,
    GARMIN_ZONE_COUNT,
    RUNNING_ACTIVITY_TYPES,
    Achievement,
    Block,
    Condition,
    Day,
    DietItem,
    Entry,
    Exercise,
    GarminActivity,
    Goal,
    Log,
    Medication,
    Session,
    SetLog,
)
from ..progression import suggest
from ..settings import settings
from . import deps

logger = logging.getLogger(__name__)


def _loggable(value: object) -> str:
    """A request-supplied value with line breaks removed, safe to log.

    Form fields and path segments are whatever the client sent: a line break in
    an exercise name would otherwise start a new, forged-looking log line.
    """
    return str(value).replace("\r", "").replace("\n", "")


PACKAGE_DIR = pathlib.Path(__file__).resolve().parent.parent
TEMPLATE_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"

templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
templates.env.globals["csrf_token"] = csrf.token
# The release this revision runs, beside the app's name on every signed-in
# page: IMAGE_TAG, trimmed, read per render rather than at import. Empty when
# unset or blank (a local run), which renders nothing where /healthz would
# say "unknown".
templates.env.globals["app_version"] = lambda: os.environ.get("IMAGE_TAG", "").strip()


def _label(slot: str) -> str:
    """A slot as a tile or heading names it: "chest" as "Chest".

    Only the first letter: the rest stays as typed, so "ABs" isn't "Abs".
    """
    return slot[:1].upper() + slot[1:]


templates.env.filters["muscle"] = _label

public = APIRouter()
router = APIRouter()

# Days that carry no block prescription at all — logged purely by hand, via
# `log_extra_exercise`. A dict rather than a set so each has a label the same
# way a block's own days do, and so a second one is as cheap to add as this
# first one was. "manual" is not tied to a day of the week: it exists so
# anything can be logged any time, not just Tuesday or Thursday.
LOOSE_DAYS: dict[str, str] = {"manual": "Manual"}

# How many sessions the Recent sessions page lists, newest first. Each
# exercise's whole history is on /exercise; this is "what did I do lately".
RECENT_SESSIONS = 8


class ConflictResponse(Exception):
    """Raised when a write lost its race twice. Handled in main.create_app."""


class InvalidInput(Exception):
    """A posted value that would record something wrong. Handled in
    main.create_app as a 422 with the message, so whoever typed it sees it was
    not recorded rather than a session that silently grew a bad set."""


class CardRefused(Exception):
    """A form on the session page that can't be saved as filled in. The page
    shows the message on it; `fields` are the boxes to fix, first one first."""

    def __init__(self, message: str, *fields: str) -> None:
        super().__init__(message)
        self.fields = fields


# What a set may hold before it is refused as a typo. Not judgements of what is
# realistic: wide enough that nothing real is ever turned away, narrow enough
# to catch an extra digit or a weight typed into the reps box.
MAX_REPS = 100
MAX_LOAD_KG = 500.0

# Set rows the "add an exercise" form offers. It starts with one and adds a row
# at a time; this is only a ceiling, well past any real session.
MAX_EXTRA_SETS = 20


def _set(reps: int, weight: float) -> SetLog:
    """A set from posted numbers, refusing the impossible and the absurd.

    `_float` accepts "nan" and "inf" (Python's float does), which would store a
    load that breaks every chart and suggestion built on it.
    """
    if not 0 <= reps <= MAX_REPS:
        raise InvalidInput(f"Reps must be between 0 and {MAX_REPS}. Nothing was saved.")
    if not math.isfinite(weight) or not 0 <= weight <= MAX_LOAD_KG:
        raise InvalidInput(f"Load must be between 0 and {MAX_LOAD_KG:g} kg. Nothing was saved.")
    return SetLog(reps=reps, weight=weight)


def _session_date(value: Any) -> str:
    """The posted session date, as YYYY-MM-DD; today when none was posted.

    Was stored as typed: free text would have sorted into the history wherever
    it landed and never matched a date-keyed lookup again.
    """
    raw = str(value or "").strip()
    if not raw:
        return _today().isoformat()
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError as exc:
        raise InvalidInput("That date isn't a date (YYYY-MM-DD). Nothing was saved.") from exc


class GarminSyncFailed(Exception):
    """Raised when a manual Garmin sync errors out. Handled in main.create_app.

    `garmin.sync_garmin` deliberately lets auth/API failures propagate
    uncaught, so the scheduled CLI job exits non-zero and pages whoever
    watches it. A person tapping "Sync Past 7 Days" in the browser needs the other
    behaviour — a readable message instead of a stack trace — so this route
    is the one place that catches it.
    """


class ChatFailed(Exception):
    """Raised when the model call behind `/chat` fails. Handled in main.create_app.

    A 502 with a readable message rather than a 500 with a stack trace, for
    the same reason as `GarminSyncFailed`: the failure is upstream, and the
    person on the other end needs to know to try again, not to file a bug.
    """


def _today() -> date:
    return datetime.now(UTC).date()


# --- login -------------------------------------------------------------------


def _csrf_refusal(request: Request) -> str:
    """Why the login form was refused. No cookie at all means the browser won't
    keep it (cookies blocked, or plain http on a host other than localhost,
    where a `Secure` cookie is dropped), and "try again" would fail the same way."""
    if request.cookies.get(csrf.COOKIE_NAME):
        return "That form had expired. Try again."
    return "Signing in needs cookies, over https or on localhost."


@public.get("/login", response_class=HTMLResponse, include_in_schema=False)
def login_form(request: Request) -> Any:
    return templates.TemplateResponse(request, "login.html", {"error": ""})


@public.post("/login", include_in_schema=False)
def login(
    request: Request, passcode: str = Form(default=""), csrf_token: str = Form(default="")
) -> Any:
    # Before the passcode, so a forged post can't even try one. The re-render
    # carries a fresh token, so a retry works (appkit.csrf: two tabs, one cookie).
    if not csrf.valid(request, csrf_token):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": _csrf_refusal(request)},
            status_code=status.HTTP_403_FORBIDDEN,
        )
    if not deps.check_passcode(passcode):
        # No detail about *why*. "Wrong passcode" and "no passcode configured"
        # are the same message to whoever is typing.
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "That is not it."},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    response = RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        deps.COOKIE_NAME,
        deps.issue(),
        max_age=settings().cookie_max_age_seconds,
        httponly=True,
        samesite="lax",
        # The platform terminates TLS and there is no plain-HTTP route in, so
        # this costs nothing and stops the cookie leaking if that ever changes.
        secure=True,
    )
    return response


# The Android home-screen icons, rendered by scripts/render-icons.py and
# committed. PNG because Android Chrome builds the installed app from a raster
# icon, and with none at all it would not offer to install. The maskable one is
# full-bleed with the glyph inside the middle 80%, because the launcher crops it
# to its own shape. Read once at import: three small files.
ICON_DIR = PACKAGE_DIR / "icons"
# appkit names the icons, which the manifest and this route share.
PNG_BYTES = {name: (ICON_DIR / name).read_bytes() for name, _, _ in app_manifest.PNG_ICONS}
# A week: the icon changes about never.
ICON_HEADERS = {"Cache-Control": "public, max-age=604800"}


@public.get("/icons/{name}", include_in_schema=False)
def png_icon(name: str) -> Response:
    """A home-screen icon. Public like the manifest: the install starts on the
    login page, before any cookie exists."""
    content = PNG_BYTES.get(name)
    if content is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return Response(content=content, media_type="image/png", headers=ICON_HEADERS)


@public.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    """Browsers ask for this by name; the small icon beats a 404 in the logs."""
    return png_icon("icon-192.png")


@public.get("/manifest.json", include_in_schema=False)
def manifest() -> JSONResponse:
    """What lets the phone install this to the home screen, built by appkit:
    opened on the home page, with `id` pinned to `/`.

    `display: standalone` is the point of it — opened from the home screen there
    is no browser chrome, which on a phone is the difference between seeing three
    exercises and seeing five.
    """
    return JSONResponse(
        app_manifest.build(
            name="Health",
            short_name="Health",
            colour="#101014",
            icons=app_manifest.png_icons("/icons"),
        )
    )


# --- home ----------------------------------------------------------------------


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def home(request: Request) -> Any:
    """A light landing page. Everything below it is one section among several."""
    return templates.TemplateResponse(request, "home.html", {})


# --- strength training -----------------------------------------------------


@router.get("/strength", response_class=HTMLResponse, include_in_schema=False)
def strength_index(request: Request) -> Any:
    log, _etag = store.load()
    block = log.current_block
    today = _today()

    if block is None:
        return templates.TemplateResponse(request, "empty.html", {})

    next_day = _next_day(log, block)
    return templates.TemplateResponse(
        request,
        "strength.html",
        {
            "block": block,
            "week": block.week_of(today),
            "due": block.due(today),
            "next_day": next_day,
            # Next session first.
            "days": sorted(block.days.items(), key=lambda item: (item[0] != next_day, item[0])),
            "loose_days": LOOSE_DAYS,
        },
    )


@router.get("/sessions", response_class=HTMLResponse, include_in_schema=False)
def recent_sessions(request: Request) -> Any:
    log, _etag = store.load()
    if log.current_block is None and not log.sessions:
        return templates.TemplateResponse(request, "empty.html", {})
    return templates.TemplateResponse(
        request,
        "sessions.html",
        {
            # Oldest first then reversed, not a reverse sort: that puts the
            # later-logged of two sessions on one date first, as
            # `_every_exercise` does, so the cut drops the older one.
            "recent": tuple(
                (
                    session,
                    _day_label(log, session),
                    _in_slot_order(log, (e.slot for e in session.entries)),
                )
                for session in tuple(reversed(sorted(log.sessions, key=lambda s: s.date)))[
                    :RECENT_SESSIONS
                ]
            ),
        },
    )


def _day_label(log: Log, session: Session) -> str:
    """A session's day as its own block named it, else as Strength names a
    loose day ("Manual"), else by its key.

    Its own block, not the current one: day A is a different session in every
    rotation, and the manual day is in none.
    """
    block = log.block(session.block)
    day = block.days.get(session.day) if block else None
    return (day.label if day else "") or LOOSE_DAYS.get(session.day, session.day)


def _sessions_before(log: Log, session: Session) -> tuple[Session, ...]:
    """Every session logged before `session`, newest first.

    "Before" in log order on a shared date, as everywhere.
    """
    ordered = sorted(log.sessions, key=lambda s: s.date)
    # By identity: two sessions can be equal field for field.
    position = next(i for i, s in enumerate(ordered) if s is session)
    return tuple(reversed(ordered[:position]))


def _vs_last_time(before: Iterable[Session], entry: Entry) -> tuple[str, str] | None:
    """↑, = or ↓, and a label saying so, for `entry`'s top set against the
    newest session in `before` that trained the same exercise with sets.

    The same exercise however typed, in any block. Heavier wins, then more
    reps, as `top_set` picks. None for a set-less entry or a first time.
    """
    top = entry.top_set
    if top is None:
        return None
    key = _exercise_key(entry.exercise)
    for earlier in before:
        found = next(
            (e for e in _merged_spellings(earlier.entries) if _exercise_key(e.exercise) == key),
            None,
        )
        last = found.top_set if found else None
        if last is not None:
            now, then = (top.weight, top.reps), (last.weight, last.reps)
            arrow, words = (
                ("↑", "up on")
                if now > then
                else ("↓", "down on")
                if now < then
                else ("=", "same as")
            )
            return arrow, f"{words} last time: {last.reps} \u00d7 {last.weight:g}kg"
    return None


# By query, like an exercise: `/session/{day}` is the logging form, and a
# session is a date and a day together.
@router.get("/sessions/view", response_class=HTMLResponse, include_in_schema=False)
def session_view(
    request: Request, when: str = Query("", alias="date"), day: str = "", block: str = ""
) -> Any:
    log, _etag = store.load()
    found = log.session_on(when, day)
    before = _sessions_before(log, found) if found else ()
    # Back to the block page it was opened from, else the recent sessions.
    from_block = log.block(block) if block else None
    back = (
        (f"/blocks/view?id={quote(from_block.id, safe='')}", from_block.name or from_block.id)
        if from_block
        else ("/sessions", "Recent sessions")
    )
    return templates.TemplateResponse(
        request,
        "session_view.html",
        {
            "session": found,
            "date": when,
            "back": back,
            "day_label": _day_label(log, found) if found else day,
            "entries": tuple(
                (entry, entry.top_set, _vs_last_time(before, entry))
                # One row per exercise however typed, as on every other page.
                for entry in _merged_spellings(found.entries)
            )
            if found
            else (),
        },
        # An old link, or a typed URL: the page says so, with the way back.
        status_code=status.HTTP_200_OK if found else status.HTTP_404_NOT_FOUND,
    )


@router.get("/session/{day}", response_class=HTMLResponse, include_in_schema=False)
def session_form(request: Request, day: str) -> Any:
    log, _etag = store.load()
    block = log.current_block
    if block is None or (day not in block.days and day not in LOOSE_DAYS):
        return RedirectResponse("/strength", status_code=status.HTTP_303_SEE_OTHER)

    return _session_page(request, log, block, day, _today().isoformat())


def _session_page(
    request: Request,
    log: Log,
    block: Block,
    day: str,
    today: str,
    refused: tuple[int | None, CardRefused, Any] | None = None,
) -> Any:
    """The session form, as of `today`.

    `refused` is a save that was turned down: the card's index (None for "Add
    an exercise"), why, and the posted form, which is shown again in place of
    what is saved.
    """
    # Suggestions come from everything *except* today's own session. With it
    # included, saving an exercise would immediately re-suggest against the set
    # just typed in, and the card would chase itself up the rep range.
    # And only from this block: its first week starts with empty boxes rather
    # than numbers carried over from a different programme.
    history = log.excluding(today, day).within_block(block.id)
    started = log.session_on(today, day)

    prescribed = block.days[day].exercises if day in block.days else ()
    cards: list[dict[str, Any]] = []
    for index, exercise in enumerate(prescribed):
        previous = history.last_entry(exercise.name)
        last_entry, last_date = previous if previous else (None, "")
        cards.append(
            {
                "index": index,
                "exercise": exercise,
                "suggestion": suggest(exercise, last_entry, last_date),
                "last": last_entry,
                "last_date": last_date,
                # What is already in the log for this exercise today, which the
                # card shows back as values rather than placeholders so that
                # re-saving it is an edit rather than a fresh guess.
                "recorded": _recorded(started, exercise.name),
                "note": log.exercise_notes.get(exercise.name, ""),
                "refused": None,
                "typed": {},
            }
        )
    add: dict[str, Any] = {"refused": None, "typed": {}}
    if refused is not None:
        at, reason, form = refused
        typed = {name: str(value) for name, value in form.items()}
        (add if at is None else cards[at]).update(refused=reason, typed=typed)
    # As many set rows as were posted, and one to start with.
    add["rows"] = 1 + max(
        (
            n
            for n in range(MAX_EXTRA_SETS)
            if add["typed"].get(f"reps_{n}") or add["typed"].get(f"weight_{n}")
        ),
        default=0,
    )

    # Anything logged today that is not one of the prescribed cards above —
    # every entry, for a loose day; an improvised extra, for a block day.
    prescribed_names = {exercise.name for exercise in prescribed}
    extras = [e for e in (started.entries if started else ()) if e.exercise not in prescribed_names]

    return templates.TemplateResponse(
        request,
        "session.html",
        {
            "block": block,
            "day": day,
            "label": block.days[day].label if day in block.days else LOOSE_DAYS[day],
            "week": block.week_of(_today()),
            "cards": cards,
            "add": add,
            "extras": extras,
            "today": today,
            "done": sum(1 for c in cards if c["recorded"]),
            "slots": log.slots,
            # Offered as suggestions on the "add an exercise" field, so typing
            # "Bicep" surfaces the "Bicep Curls" already on record instead of
            # inviting a slightly different name for the same movement.
            "known_exercises": _known_exercise_names(log),
            "max_extra_sets": MAX_EXTRA_SETS,
        },
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT if refused else status.HTTP_200_OK,
        # Or Back after a save shows the page from before it, from the browser's
        # cache, with the saved exercise as unsaved.
        headers={"Cache-Control": "no-store"},
    )


@router.post("/session/{day}/extra", include_in_schema=False)
async def log_extra_exercise(request: Request, day: str) -> Any:
    """Log an exercise the block does not prescribe for `day`.

    Registered before `/session/{day}/{index}` — that route's `index` is an
    int, but a mismatched type only fails *validation*, not routing, so with
    the order reversed this "extra" would 422 rather than ever being reached.

    Uses `Log.with_entry`, the same mechanism a prescribed card saves through,
    so a loose day and an improvised extra on a block day both end up as one
    more entry in today's session rather than a different kind of record.
    """
    log, _etag = store.load()
    block = log.current_block
    # The day as the block (or LOOSE_DAYS) spells it, not as the request did:
    # every redirect below is built from it, so none carries a posted value.
    known = next((d for d in (*block.days, *LOOSE_DAYS) if d == day), None) if block else None
    if block is None or known is None:
        return RedirectResponse("/strength", status_code=status.HTTP_303_SEE_OTHER)
    day = known

    form = await request.form()
    name = str(form.get("name") or "").strip()
    slot = str(form.get("slot") or "").strip()
    when = _session_date(form.get("date"))
    if form.get(f"reps_{MAX_EXTRA_SETS}") is not None:
        # Refused rather than cut short: the redirect after a save clears the
        # draft, so a dropped set would be gone from the phone as well.
        raise InvalidInput(f"At most {MAX_EXTRA_SETS} sets at once. Nothing was saved.")
    sets = []
    no_reps = []
    for position in range(MAX_EXTRA_SETS):
        reps = _int(form.get(f"reps_{position}"))
        if not reps:
            if _float(form.get(f"weight_{position}")) is not None:
                no_reps.append(position)
            continue
        # Unlike a prescribed exercise, weight is optional here: a manually
        # added set is as likely to be pull-ups or a plank as a loaded lift,
        # and a blank weight is bodyweight, not a set that was not performed.
        sets.append(_set(reps, _float(form.get(f"weight_{position}")) or 0.0))

    missing = {
        field: label
        for field, label, given in (
            ("name", "an exercise", name),
            ("slot", "a slot", slot),
            ("reps_0", "reps", sets or no_reps),
        )
        if not given
    }
    refusal = None
    if missing:
        refusal = CardRefused(f"it needs {_listed(missing.values())}.", *missing)
    elif no_reps:
        refusal = CardRefused(
            f"{_sets_have(no_reps)} a weight but no reps.", *(f"reps_{n}" for n in no_reps)
        )
    if refusal:
        return _session_page(request, log, block, day, when, (None, refusal, form))

    entry = Entry(
        slot=slot, exercise=name, sets=tuple(sets), note=str(form.get("note") or "").strip()
    )
    try:
        store.update(
            lambda current: current.with_entry(when, block.id, day, entry).ensuring_slot(slot)
        )
    except store.ConflictError as exc:
        raise ConflictResponse(
            f"the log was changed elsewhere while {name} was being saved; it was not recorded"
        ) from exc

    logger.info(
        "recorded extra exercise %s on %s day %s", _loggable(name), _loggable(when), _loggable(day)
    )
    # `added` tells the page this form's draft has landed, so it clears for
    # the next exercise; `#add` keeps the phone on the form rather than the top.
    return RedirectResponse(f"/session/{day}?added=1#add", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/session/{day}/{index}", include_in_schema=False)
async def log_exercise(request: Request, day: str, index: int) -> Any:
    """Record one exercise into today's session, starting the session if needed.

    **One submit per exercise, not one per session.** A session is an hour of a
    phone in a pocket, and a single Save at the end means an hour of typing
    riding on the tab surviving that long. Each exercise is banked as it is
    finished instead, so the worst case is the one in progress.

    They still make one session in the log, because one training session is what
    happened — see `Log.with_entry`.
    """
    log, _etag = store.load()
    block = log.current_block
    if block is None or day not in block.days:
        return RedirectResponse("/strength", status_code=status.HTTP_303_SEE_OTHER)

    exercises = block.days[day].exercises
    if not 0 <= index < len(exercises):
        return RedirectResponse(f"/session/{day}", status_code=status.HTTP_303_SEE_OTHER)

    exercise = exercises[index]
    form = await request.form()
    when = _session_date(form.get("date"))
    # The card always posts its note box, prefilled with the current note, so
    # whatever arrives is the new note — including blank, which clears it.
    # Absent only from an older page still open on the phone; leave it alone.
    note = form.get(f"note_{index}")
    note_changed = note is not None and str(note).strip() != log.exercise_notes.get(
        exercise.name, ""
    )

    try:
        recorded = _recorded(log.session_on(when, day), exercise.name)
        entry = _entry(exercise, index, form, recorded)
        if entry is None and (recorded or not note_changed):
            # Nothing filled in. Recording it would put a zero-rep entry into
            # the history and drag every later suggestion down. A new note can
            # be saved on its own, but not while emptying what is recorded.
            first = f"reps_{index}_0" if exercise.tracked else f"seconds_{index}"
            if recorded and exercise.tracked:
                reason = "an exercise's last set can't be removed here."
            elif recorded:
                reason = "a recorded exercise can't be removed here."
            elif exercise.tracked:
                reason = "no set has any reps."
            else:
                reason = "enter a time or tick Done."
            raise CardRefused(reason, first)
    except CardRefused as exc:
        # The page itself rather than a redirect to it, so what was typed comes
        # back without the script's draft, and never in a URL. On the date it
        # was for: a page opened before midnight must not move to the next day.
        return _session_page(request, log, block, day, when, (index, exc, form))

    def apply(current: Log) -> Log:
        if entry is not None:
            current = current.with_entry(when, block.id, day, entry)
        if note is not None:
            current = current.with_exercise_note(exercise.name, str(note))
        return current

    try:
        store.update(apply)
    except store.ConflictError as exc:
        raise ConflictResponse(
            f"the log was changed elsewhere while {exercise.name} was being saved; "
            "it was not recorded"
        ) from exc

    if entry is None:
        # Only the note changed: a reminder written before the sets, say.
        return _back(day, index, "noted")
    logger.info("recorded %s on %s day %s", exercise.name, _loggable(when), _loggable(day))
    return _back(day, index, "saved")


def _back(day: str, index: int, outcome: str) -> RedirectResponse:
    """Back to the session, at the card just submitted.

    The fragment matters on a phone: without it every save scrolls back to the
    top and the next exercise has to be found again, six times a session.
    """
    return RedirectResponse(
        f"/session/{day}?{outcome}={index}#e{index}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


def _recorded(session: Session | None, name: str) -> Entry | None:
    """What is already in today's session for `name`, if anything."""
    if session is None:
        return None
    return next((e for e in session.entries if e.exercise == name), None)


def _listed(items: Iterable[str]) -> str:
    """`a`, `a and b`, `a, b and c`."""
    *others, last = items
    return f"{', '.join(others)} and {last}" if others else last


def _sets_have(positions: list[int]) -> str:
    """`set 2 has`, `sets 1 and 3 have`."""
    numbers = _listed(str(position + 1) for position in positions)
    return f"sets {numbers} have" if len(positions) > 1 else f"set {numbers} has"


def _entry(exercise: Exercise, index: int, form: Any, recorded: Entry | None) -> Entry | None:
    """One exercise's posted fields, or None when nothing was filled in.

    A set with no reps is a set that was not performed — the card always renders
    the full prescription, and stopping at two sets of three is ordinary. Only
    what was filled in is recorded. A half-filled set, reps without a weight or
    the reverse, is refused rather than dropped, or guessed at.

    Clearing only the reps is how a set already `recorded` is removed, so its own
    weight left behind is not half a set.

    The finisher is the exception to the shape rather than to the rule: it is
    timed rather than loaded, so a time on its own counts as having done it and
    the tick box is not also required.
    """
    if not exercise.tracked:
        typed = form.get(f"seconds_{index}")
        seconds = _seconds(typed)
        if not seconds and str(typed or "").strip():
            raise CardRefused("enter the time as 1:30, or 90 for seconds.", f"seconds_{index}")
        if form.get(f"done_{index}") or seconds:
            return Entry(slot=exercise.slot, exercise=exercise.name, note="done", seconds=seconds)
        return None

    sets: list[SetLog] = []
    no_reps: list[int] = []
    no_weight: list[int] = []
    was = recorded.sets if recorded else ()
    for position in range(exercise.sets):
        reps = _int(form.get(f"reps_{index}_{position}"))
        weight = _float(form.get(f"weight_{index}_{position}"))
        if not reps:
            # Compared as the box shows it.
            kept = f"{was[position].weight:g}" if position < len(was) else None
            if weight is not None and f"{weight:g}" != kept:
                no_reps.append(position)
        elif weight is not None:
            sets.append(_set(reps, weight))
        else:
            no_weight.append(position)

    problems = []
    if no_reps:
        problems.append(f"{_sets_have(no_reps)} a weight but no reps")
    if no_weight:
        problems.append(f"{_sets_have(no_weight)} reps but no weight. Enter 0 for bodyweight")
    if problems:
        raise CardRefused(
            "; ".join(problems) + ".",
            *(f"reps_{index}_{position}" for position in no_reps),
            *(f"weight_{index}_{position}" for position in no_weight),
        )
    if not sets:
        return None
    return Entry(slot=exercise.slot, exercise=exercise.name, sets=tuple(sets))


# History by slot was removed for history by exercise. Its links, in either
# form, may be bookmarked, so they land on that slot's exercises (or, without
# one, the muscle tiles) rather than a 404: `:path`, so an old path-form link
# to a slot with a `/` in it does too. A slot with nothing logged lands on the
# muscle page's own 404, which has the way back.
@router.get("/history", include_in_schema=False)
@router.get("/history/{path_slot:path}", include_in_schema=False)
def history(path_slot: str = "", slot: str = "") -> RedirectResponse:
    chosen = (path_slot or slot).strip()
    target = f"/exercises?slot={quote(chosen, safe='')}" if chosen else "/exercises"
    return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)


def _best(rows: tuple[tuple[str, SetLog], ...]) -> int:
    """Where, in newest-first `rows`, an exercise's best top set was first reached.

    Reps break a weight tie, or a block at one weight marks every row; the
    earliest of equal bests is the one that set it, so only that row is
    marked.
    """
    tops = [(top.weight, top.reps) for _day, top in rows]
    best = max(tops)
    return len(tops) - 1 - tops[::-1].index(best)


def _by_exercise[T](rows: Iterable[tuple[str, T]]) -> tuple[tuple[str, tuple[T, ...]], ...]:
    """(exercise, row) pairs, newest first, as each exercise's rows together.

    Exercises come in the order they were last trained, newest first, and
    each one's rows keep the order they came in. Names that differ only in
    case or surrounding space are one exercise, shown as most recently typed.
    """
    names: dict[str, str] = {}
    grouped: dict[str, list[T]] = {}
    for exercise, row in rows:
        key = _exercise_key(exercise)
        names.setdefault(key, exercise.strip())
        grouped.setdefault(key, []).append(row)
    return tuple((names[key], tuple(found)) for key, found in grouped.items())


def _exercise_key(name: str) -> str:
    """One exercise however it was typed: case and surrounding space aside."""
    return name.strip().casefold()


def _every_exercise(log: Log) -> tuple[tuple[str, tuple[tuple[str, Entry], ...]], ...]:
    """Every exercise ever logged, as (name, (date, entry) newest first).

    Across every slot, block and day, extras and the finisher included: what
    this movement has done, whichever slot it was trained in. A nameless
    entry has nothing to list or link, so it is left out.
    """
    # Oldest first then reversed, not a reverse sort: that keeps same-date
    # sessions in log order, which `_best` counts back from.
    rows = [
        (entry.exercise, (session.date, entry))
        for session in sorted(log.sessions, key=lambda s: s.date)
        for entry in _merged_spellings(session.entries)
    ]
    return tuple((name, found) for name, found in _by_exercise(reversed(rows)) if name)


def _merged_spellings(entries: Iterable[Entry]) -> tuple[Entry, ...]:
    """One entry per exercise in one session, however it was typed.

    A session keeps "ab wheel" and "AB WHEEL" apart (`Session.with_entry`
    matches names exactly), but they are one exercise trained once: one
    row, with every set (so its top set is the best of them) and the time if
    either had one. For display only; the log keeps both as stored.
    """
    merged: dict[str, Entry] = {}
    for entry in entries:
        key = _exercise_key(entry.exercise)
        before = merged.get(key)
        merged[key] = (
            entry
            if before is None
            else replace(
                entry, sets=(*before.sets, *entry.sets), seconds=entry.seconds or before.seconds
            )
        )
    return tuple(merged.values())


def _a_to_z(name: str) -> str:
    """Where `name` sorts A to Z: by its letters, accents and case aside.

    The sort only: "Écarté" and "Ecarte" stay two exercises, as typed.
    """
    letters = unicodedata.normalize("NFKD", name)
    return "".join(c for c in letters if not unicodedata.combining(c)).casefold()


def _muscles(log: Log) -> tuple[tuple[str, frozenset[str]], ...]:
    """Every slot with a named exercise logged in it, as (slot, exercise keys).

    The user's "muscle" is the log's slot. In the log's slot order (the order
    they are performed), then any slot the log doesn't track, A to Z. Slots
    that differ only in case or surrounding space are one, named as the log
    tracks it, else as most recently typed. An exercise logged under several
    slots is under each.
    """
    trained: dict[str, set[str]] = {}
    typed: list[str] = []
    for session in sorted(log.sessions, key=lambda s: s.date, reverse=True):
        for entry in session.entries:
            slot, name = _exercise_key(entry.slot), _exercise_key(entry.exercise)
            if slot and name:
                trained.setdefault(slot, set()).add(name)
                typed.append(entry.slot)
    return tuple(
        (slot, frozenset(trained[_exercise_key(slot)])) for slot in _in_slot_order(log, typed)
    )


def _in_slot_order(log: Log, typed: Iterable[str]) -> tuple[str, ...]:
    """`typed` slots, once each, in the log's slot order, then the rest A to Z.

    One slot however it was typed (the same rule as a name), named as the log
    tracks it, else as first typed. A blank slot is left out.
    """
    tracked = {_exercise_key(slot): slot.strip() for slot in reversed(log.slots)}
    order = {key: index for index, key in reversed(list(enumerate(map(_exercise_key, log.slots))))}
    named: dict[str, str] = {}
    for slot in typed:
        if key := _exercise_key(slot):
            named.setdefault(key, tracked.get(key, slot.strip()))
    return tuple(
        named[key]
        for key in sorted(named, key=lambda key: (order.get(key, len(order)), _a_to_z(named[key])))
    )


def _muscle(log: Log, slot: str) -> tuple[str, frozenset[str]] | None:
    """`slot`'s (name, exercise keys), however it was typed, or None."""
    key = _exercise_key(slot)
    return next((found for found in _muscles(log) if _exercise_key(found[0]) == key), None)


# A muscle by query parameter, like an exercise: a slot is free text too.
# "All exercises" is `?all=1` rather than a reserved slot name, which a
# hand-typed slot could collide with. Any value but none means all: a str,
# not a bool, so a hand-edited `?all=yes` is the list, not a 422.
@router.get("/exercises", response_class=HTMLResponse, include_in_schema=False)
def exercises(request: Request, slot: str = "", every: str = Query("", alias="all")) -> Any:
    log, _etag = store.load()
    slot = slot.strip()
    if not slot and not every:
        return templates.TemplateResponse(
            request,
            "exercises.html",
            {
                "muscles": tuple(name for name, _ in _muscles(log)),
                # Not `muscles`: an exercise with a blank slot has no muscle
                # tile, but All still lists it.
                "logged": bool(_every_exercise(log)),
            },
        )
    listed = sorted(_every_exercise(log), key=lambda found: _a_to_z(found[0]))
    if slot:
        muscle = _muscle(log, slot)
        if muscle is None:
            return templates.TemplateResponse(
                request,
                "exercise_list.html",
                {"muscle": slot, "exercises": (), "query": ""},
                # An old link, or a typed URL: the page says so, with the way back.
                status_code=status.HTTP_404_NOT_FOUND,
            )
        muscle_name, keys = muscle
        listed = [found for found in listed if _exercise_key(found[0]) in keys]
        query = f"&slot={quote(muscle_name, safe='')}"
    else:
        muscle_name, query = None, "&all=1"
    return templates.TemplateResponse(
        request,
        "exercise_list.html",
        {
            "muscle": muscle_name,
            "exercises": tuple((name, rows[0][0], len(rows)) for name, rows in listed),
            # Carried onto each exercise's link, so its page leads back here.
            "query": query,
        },
    )


# By query parameter, not path segment: a name is free text, and in a path `/`
# splits it and a browser resolves a name of `..` or `.` away before asking
# (quoting can't help: %2e is a dot too).
@router.get("/exercise", response_class=HTMLResponse, include_in_schema=False)
def exercise_history(
    request: Request, name: str = "", slot: str = "", every: str = Query("", alias="all")
) -> Any:
    log, _etag = store.load()
    # Back to the list it was opened from: a muscle's, all of them, or the tiles.
    muscle = _muscle(log, slot) if slot.strip() else None
    if muscle is not None:
        back = (f"/exercises?slot={quote(muscle[0], safe='')}", _label(muscle[0]))
    elif every:
        back = ("/exercises?all=1", "All exercises")
    else:
        back = ("/exercises", "Exercise history")
    key = _exercise_key(name)
    # Shown as most recently typed, not as the URL spelled it.
    name, found = next(
        ((shown, rows) for shown, rows in _every_exercise(log) if _exercise_key(shown) == key),
        (name, ()),
    )
    loaded = tuple((day, top) for day, entry in found if (top := entry.top_set) is not None)
    untracked = tuple((day, entry) for day, entry in found if entry.top_set is None)
    return templates.TemplateResponse(
        request,
        "exercise.html",
        {
            "name": name,
            "rows": loaded,
            "best": _best(loaded) if loaded else None,
            "untracked": untracked,
            "back": back,
            # The insight's chart, but through the page's rows: every block,
            # and spellings merged, where the insight keys by exact name
            # within the current block.
            "chart": _e1rm_chart(
                [
                    {"date": day, "slot": entry.slot, "e1rm": best}
                    for day, entry in reversed(found)
                    if (best := _best_e1rm(entry))
                ],
                period="latest",
            ),
        },
        # An old link, or a typed URL: the page says so, with the way back.
        status_code=status.HTTP_200_OK if found else status.HTTP_404_NOT_FOUND,
    )


# --- blocks ------------------------------------------------------------------


@router.get("/blocks", response_class=HTMLResponse, include_in_schema=False)
def previous_blocks(request: Request) -> Any:
    log, _etag = store.load()
    current = log.current_block
    return templates.TemplateResponse(
        request,
        "blocks.html",
        {
            "blocks": tuple(
                (block, _block_ended(log, block), len(log.within_block(block.id).sessions))
                for block in sorted(log.blocks, key=lambda b: b.started, reverse=True)
                if current is None or block.id != current.id
            ),
        },
    )


def _block_ended(log: Log, block: Block) -> str:
    """The last day `block` ran: the day before the next one started.

    Truer than `started + weeks`, since a block runs until it is rotated, late
    or early. The planned end for a block nothing followed, and for a start
    date that doesn't parse, nothing.
    """
    started = _parsed_date(block.started)
    if started is None:
        return ""
    # As dates, not strings: a start that doesn't parse is no block's next.
    later = [d for b in log.blocks if (d := _parsed_date(b.started)) and d > started]
    if later:
        return (min(later) - timedelta(days=1)).isoformat()
    return (started + timedelta(weeks=block.weeks, days=-1)).isoformat()


def _parsed_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


# By query, like an exercise and a session. Any block opens, the current one
# included, but only previous ones are listed: the current one has /block/edit.
@router.get("/blocks/view", response_class=HTMLResponse, include_in_schema=False)
def block_view(request: Request, block_id: str = Query("", alias="id")) -> Any:
    log, _etag = store.load()
    found = log.block(block_id)
    trained = {_exercise_key(name) for name, _rows in _every_exercise(log)}
    sessions = (
        tuple(reversed(sorted(log.within_block(found.id).sessions, key=lambda s: s.date)))
        if found
        else ()
    )
    return templates.TemplateResponse(
        request,
        "block_view.html",
        {
            "block": found,
            "ended": _block_ended(log, found) if found else "",
            # The current block isn't listed on /blocks.
            "back": ("/strength", "Strength Training")
            if found and found == log.current_block
            else ("/blocks", "Previous blocks"),
            # Prescribed and never logged has no history to open, so no link.
            "logged": {
                exercise.name
                for day in found.days.values()
                for exercise in day.exercises
                if _exercise_key(exercise.name) in trained
            }
            if found
            else set(),
            "sessions": tuple((session, _day_label(log, session)) for session in sessions),
        },
        # An old link, or a typed URL: the page says so, with the way back.
        status_code=status.HTTP_200_OK if found else status.HTTP_404_NOT_FOUND,
    )


@router.get("/block", response_class=HTMLResponse, include_in_schema=False)
def block_form(request: Request) -> Any:
    log, _etag = store.load()
    block = log.current_block
    if block is None:
        return templates.TemplateResponse(request, "empty.html", {})
    return _block_page(request, block)


def _block_page(request: Request, block: Block, refused: str = "", form: Any = None) -> Any:
    """The new block form, starting from `block`. `refused` is why a save was
    turned down, and `form` what was posted, which is shown again."""
    return templates.TemplateResponse(
        request,
        "block.html",
        {
            "block": block,
            "due": block.due(_today()),
            "today": _today().isoformat(),
            "refused": refused,
            "typed": dict(form) if form else {},
            "form_url": "/block" if refused else "",
        },
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT if refused else status.HTTP_200_OK,
    )


class BlockDateRefused(Exception):
    """A date a new block can't start on, and why. Handled in `rotate`."""


@router.post("/block", include_in_schema=False)
async def rotate(request: Request) -> Any:
    """Start a new block, carrying the slot structure and prescriptions forward.

    The exercise *names* and *rep ranges* are whatever was typed into the form;
    everything else about each slot defaults to the outgoing block's
    prescription, because changing the movement rarely means changing the sets
    or the rest.

    History is untouched. Sessions reference the block they were performed in and
    carry their own slot, so a rotation adds to the record rather than resetting
    it — which is the single thing the spreadsheet could not do.
    """
    log, _etag = store.load()
    previous = log.current_block
    if previous is None:
        return RedirectResponse("/strength", status_code=status.HTTP_303_SEE_OTHER)

    form = await request.form()
    started = str(form.get("started") or _today().isoformat())
    name = str(form.get("name") or f"Block from {started}")

    days: dict[str, Day] = {}
    for key, day in previous.days.items():
        exercises: list[Exercise] = []
        for index, exercise in enumerate(day.exercises):
            chosen = str(form.get(f"name_{key}_{index}") or exercise.name).strip()
            rep_low, rep_high = _chosen_range(form, key, index, exercise)
            exercises.append(
                Exercise(
                    slot=exercise.slot,
                    name=chosen or exercise.name,
                    sets=exercise.sets,
                    rep_low=rep_low,
                    rep_high=rep_high,
                    # Per-set targets describe the range they were written for —
                    # `10/12/12` inside 10-12. Carrying them into a range that
                    # has moved would leave numbers the new range contradicts.
                    rep_targets=(
                        exercise.rep_targets
                        if (rep_low, rep_high) == (exercise.rep_low, exercise.rep_high)
                        else ()
                    ),
                    rest_seconds=exercise.rest_seconds,
                    increment=exercise.increment,
                    # No seed weight: a changed movement starts from what gets
                    # logged, and an unchanged one already has real history to
                    # progress from. Carrying the old sheet's number forward
                    # would override both.
                    seed_weight=None,
                )
            )
        days[key] = Day(label=day.label, exercises=tuple(exercises))

    block = Block(id=started, name=name, started=started, weeks=previous.weeks, days=days)

    def add(current: Log) -> Log:
        same_id = current.block(block.id)
        if same_id == block:
            # Already written: a retried write, or the form sent twice.
            return current
        latest = current.current_block
        if latest is not None and started <= latest.started:
            # It would never become the current one.
            raise BlockDateRefused(
                f"a new block has to start after {latest.name or 'the current one'}, "
                f"which started on {latest.started}."
            )
        if same_id is not None:
            # `with_block` would put it in that one's place. Its start date has
            # been edited since, but its id is still the first one.
            raise BlockDateRefused(
                f"{same_id.name or 'another block'} first had the date {started}, "
                "so a new one can't. Pick a different date."
            )
        return current.with_block(block)

    try:
        store.update(add)
    except BlockDateRefused as exc:
        return _block_page(request, previous, str(exc), form)
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the new block was not saved"
        ) from exc

    logger.info("rotated to block %s (%s)", block.id, block.name)
    return RedirectResponse("/strength", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/block/edit", response_class=HTMLResponse, include_in_schema=False)
def edit_block_form(request: Request) -> Any:
    log, _etag = store.load()
    block = log.current_block
    if block is None:
        return templates.TemplateResponse(request, "empty.html", {})
    return templates.TemplateResponse(request, "block_edit.html", {"block": block})


@router.post("/block/edit", include_in_schema=False)
async def edit_block(request: Request) -> Any:
    """Change the current block in place: same id, same days, same exercises in order.

    The id is the original start date and stays put even when `started` moves,
    because every session logged against this block references it by that id.

    Nothing here has an error path: a blank or nonsensical field keeps the
    block's current value, per field. A start date on or before another block's
    would make this block stop being the current one, so that is kept as it was
    too, where the new block form refuses it.

    History is untouched. Sessions carry their own exercise names, so renaming
    a movement here relabels the prescription, not what was lifted — though its
    weight suggestions restart, since those follow the name.
    """
    form = await request.form()

    def apply_edit(current: Log) -> Log:
        block = current.current_block
        if block is None:
            return current

        started = block.started
        typed_start = str(form.get("started") or "").strip()
        try:
            date.fromisoformat(typed_start)
        except ValueError:
            typed_start = ""
        if typed_start and all(
            typed_start > other.started for other in current.blocks if other.id != block.id
        ):
            started = typed_start

        weeks = _int(form.get("weeks"))
        days = {
            key: Day(
                label=day.label,
                exercises=tuple(
                    _edited_exercise(form, key, index, exercise)
                    for index, exercise in enumerate(day.exercises)
                ),
            )
            for key, day in block.days.items()
        }
        return current.with_block(
            replace(
                block,
                name=str(form.get("name") or "").strip() or block.name,
                started=started,
                weeks=weeks if weeks is not None and 0 < weeks <= 52 else block.weeks,
                days=days,
            )
        )

    try:
        store.update(apply_edit)
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the block was not saved") from exc
    return RedirectResponse("/strength", status_code=status.HTTP_303_SEE_OTHER)


def _edited_exercise(form: Any, key: str, index: int, exercise: Exercise) -> Exercise:
    """One exercise as typed into the edit form, falling back per field."""
    name = str(form.get(f"name_{key}_{index}") or "").strip() or exercise.name
    if not exercise.tracked:
        # The finisher is offered nothing but its name: it takes no load.
        return replace(exercise, name=name)

    rep_low, rep_high = _chosen_range(form, key, index, exercise)
    sets = _int(form.get(f"sets_{key}_{index}"))
    rest = _int(form.get(f"rest_{key}_{index}"))
    increment = _float(form.get(f"increment_{key}_{index}"))
    # Blank clears the starting weight rather than keeping it: the box is
    # rendered holding the current value, so emptying it is deliberate.
    typed_seed = str(form.get(f"seed_{key}_{index}") or "").strip()
    seed = _float(typed_seed) if typed_seed else None
    return replace(
        exercise,
        name=name,
        sets=sets if sets is not None and 0 < sets <= 20 else exercise.sets,
        rep_low=rep_low,
        rep_high=rep_high,
        # Same rule as rotating: per-set targets were written for one range.
        rep_targets=(
            exercise.rep_targets
            if (rep_low, rep_high) == (exercise.rep_low, exercise.rep_high)
            else ()
        ),
        rest_seconds=rest if rest is not None and rest >= 0 else exercise.rest_seconds,
        increment=increment if increment is not None and increment > 0 else exercise.increment,
        seed_weight=seed if seed is None or seed >= 0 else exercise.seed_weight,
    )


# --- the add and edit forms of everything listed by hand -----------------------


def _typed(form: Any, *names: str) -> dict[str, str]:
    """Posted text boxes, trimmed. Blank for one that wasn't posted."""
    return {name: str(form.get(name) or "").strip() for name in names}


def _by_id(items: Iterable[Any], item_id: str) -> Any:
    return next((item for item in items if item.id == item_id), None)


def _item_form(
    request: Request, section: str, item: Any, typed: dict[str, Any] | None = None
) -> Any:
    """`item`'s add form (it has no id yet) or edit form.

    `typed` is a save turned down because the box it can't do without was
    blank: the form comes back saying so, with the rest as typed. No item at
    all is one deleted since the page was opened, so back to the list.
    """
    if item is None:
        return RedirectResponse(f"/{section}", status_code=status.HTTP_303_SEE_OTHER)
    missing = typed is not None
    if typed:
        item = replace(item, **typed)
    form_url = f"/{section}/{quote(item.id, safe='')}/edit" if item.id else f"/{section}/new"
    if section == "diet" and not item.id:
        form_url += f"?kind={item.kind}"
    return templates.TemplateResponse(
        request,
        ITEM_FORMS[section],
        {"item": item, "missing": missing, "form_url": form_url if missing else ""},
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT if missing else status.HTTP_200_OK,
    )


ITEM_FORMS = {
    "achievements": "achievement_form.html",
    "goals": "goal_form.html",
    "conditions": "condition_form.html",
    "diet": "diet_form.html",
    "medications": "medication_form.html",
}


# --- achievements --------------------------------------------------------------


@router.get("/achievements", response_class=HTMLResponse, include_in_schema=False)
def achievements_list(request: Request) -> Any:
    """Read-only, newest first. Adding or editing happens on its own page."""
    log, _etag = store.load()
    return templates.TemplateResponse(
        request,
        "achievements.html",
        {"achievements": sorted(log.achievements, key=lambda a: a.date, reverse=True)},
    )


@router.get("/achievements/new", response_class=HTMLResponse, include_in_schema=False)
def new_achievement_form(request: Request, title: str = "", when: str = "") -> Any:
    """`title` and `when` prefill the form, for the strength page's "log as an
    achievement" link beside a PR. Nothing is saved until the form is sent."""
    prefilled = Achievement(id="", date=when or _today().isoformat(), title=title)
    return _item_form(request, "achievements", prefilled)


@router.get(
    "/achievements/{achievement_id}/edit", response_class=HTMLResponse, include_in_schema=False
)
def edit_achievement_form(request: Request, achievement_id: str) -> Any:
    log, _etag = store.load()
    return _item_form(request, "achievements", _by_id(log.achievements, achievement_id))


@router.post("/achievements", include_in_schema=False)
async def add_achievement(request: Request) -> Any:
    fields = _typed(await request.form(), "date", "title", "note")
    if not fields["title"]:
        return _item_form(request, "achievements", Achievement(id="", date="", title=""), fields)

    achievement = Achievement(
        id=uuid.uuid4().hex[:12],
        date=fields["date"] or _today().isoformat(),
        title=fields["title"],
        note=fields["note"],
    )
    try:
        store.update(lambda current: current.with_achievement(achievement))
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the achievement was not saved"
        ) from exc
    return RedirectResponse("/achievements", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/achievements/{achievement_id}", include_in_schema=False)
async def edit_achievement(request: Request, achievement_id: str) -> Any:
    fields = _typed(await request.form(), "date", "title", "note")
    if not fields["title"]:
        log, _etag = store.load()
        return _item_form(request, "achievements", _by_id(log.achievements, achievement_id), fields)

    def apply_edit(current: Log) -> Log:
        existing = next((a for a in current.achievements if a.id == achievement_id), None)
        if existing is None:
            return current
        edited = replace(existing, **{**fields, "date": fields["date"] or existing.date})
        return current.with_achievement(edited)

    try:
        store.update(apply_edit)
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the achievement was not saved"
        ) from exc
    return RedirectResponse("/achievements", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/achievements/{achievement_id}/delete", include_in_schema=False)
def delete_achievement(achievement_id: str) -> Any:
    try:
        store.update(lambda current: current.without_achievement(achievement_id))
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the achievement was not deleted"
        ) from exc
    return RedirectResponse("/achievements", status_code=status.HTTP_303_SEE_OTHER)


# --- goals -----------------------------------------------------------------


@router.get("/goals", response_class=HTMLResponse, include_in_schema=False)
def goals_list(request: Request) -> Any:
    """Read-only, soonest target date first. Adding or editing has its own page."""
    log, _etag = store.load()
    return templates.TemplateResponse(
        request,
        "goals.html",
        {
            "active": sorted((g for g in log.goals if g.status == "active"), key=_goal_sort_key),
            "achieved": sorted((g for g in log.goals if g.status != "active"), key=_goal_sort_key),
        },
    )


def _goal_sort_key(goal: Goal) -> str:
    """A goal with no target date sorts after every one that has it, rather
    than first — an undated goal is not more urgent than a dated one."""
    return goal.target_date or "9999-12-31"


@router.get("/goals/new", response_class=HTMLResponse, include_in_schema=False)
def new_goal_form(request: Request) -> Any:
    return _item_form(request, "goals", Goal(id="", title=""))


@router.get("/goals/{goal_id}/edit", response_class=HTMLResponse, include_in_schema=False)
def edit_goal_form(request: Request, goal_id: str) -> Any:
    log, _etag = store.load()
    return _item_form(request, "goals", _by_id(log.goals, goal_id))


@router.post("/goals", include_in_schema=False)
async def add_goal(request: Request) -> Any:
    fields = _typed(await request.form(), "title", "target_date", "note")
    if not fields["title"]:
        return _item_form(request, "goals", Goal(id="", title=""), fields)

    goal = Goal(id=uuid.uuid4().hex[:12], **fields)
    try:
        store.update(lambda current: current.with_goal(goal))
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the goal was not saved") from exc
    return RedirectResponse("/goals", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/goals/{goal_id}/achieve", include_in_schema=False)
def achieve_goal(goal_id: str) -> Any:
    # Looked up and mutated inside the retry-safe closure, not before it, so a
    # conflict retries against whatever the goal actually looks like on the
    # newer document rather than clobbering it with a stale copy.
    def mark_achieved(current: Log) -> Log:
        goal = next((g for g in current.goals if g.id == goal_id), None)
        if goal is None:
            return current
        return current.with_goal(replace(goal, status="achieved"))

    try:
        store.update(mark_achieved)
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the goal was not updated") from exc
    return RedirectResponse("/goals", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/goals/{goal_id}", include_in_schema=False)
async def edit_goal(request: Request, goal_id: str) -> Any:
    fields = _typed(await request.form(), "title", "target_date", "note")
    if not fields["title"]:
        log, _etag = store.load()
        return _item_form(request, "goals", _by_id(log.goals, goal_id), fields)

    def apply_edit(current: Log) -> Log:
        existing = next((g for g in current.goals if g.id == goal_id), None)
        if existing is None:
            return current
        return current.with_goal(replace(existing, **fields))

    try:
        store.update(apply_edit)
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the goal was not saved") from exc
    return RedirectResponse("/goals", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/goals/{goal_id}/delete", include_in_schema=False)
def delete_goal(goal_id: str) -> Any:
    try:
        store.update(lambda current: current.without_goal(goal_id))
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the goal was not deleted") from exc
    return RedirectResponse("/goals", status_code=status.HTTP_303_SEE_OTHER)


# --- injuries & conditions -----------------------------------------------------


@router.get("/conditions", response_class=HTMLResponse, include_in_schema=False)
def conditions_list(request: Request) -> Any:
    """Read-only, most recently started first. Adding or editing has its own page."""
    log, _etag = store.load()
    return templates.TemplateResponse(
        request,
        "conditions.html",
        {
            "active": sorted(
                (c for c in log.conditions if c.status == "active"),
                key=lambda c: c.started,
                reverse=True,
            ),
            "resolved": sorted(
                (c for c in log.conditions if c.status != "active"),
                key=lambda c: c.started,
                reverse=True,
            ),
        },
    )


@router.get("/conditions/new", response_class=HTMLResponse, include_in_schema=False)
def new_condition_form(request: Request) -> Any:
    today = _today().isoformat()
    return _item_form(request, "conditions", Condition(id="", body_part="", started=today))


@router.get("/conditions/{condition_id}/edit", response_class=HTMLResponse, include_in_schema=False)
def edit_condition_form(request: Request, condition_id: str) -> Any:
    log, _etag = store.load()
    return _item_form(request, "conditions", _by_id(log.conditions, condition_id))


@router.post("/conditions", include_in_schema=False)
async def add_condition(request: Request) -> Any:
    fields = _typed(await request.form(), "body_part", "started", "note")
    if not fields["body_part"]:
        return _item_form(request, "conditions", Condition(id="", body_part="", started=""), fields)

    condition = Condition(
        id=uuid.uuid4().hex[:12],
        body_part=fields["body_part"],
        started=fields["started"] or _today().isoformat(),
        note=fields["note"],
    )
    try:
        store.update(lambda current: current.with_condition(condition))
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the condition was not saved"
        ) from exc
    return RedirectResponse("/conditions", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/conditions/{condition_id}/resolve", include_in_schema=False)
def resolve_condition(condition_id: str) -> Any:
    today = _today().isoformat()

    def mark_resolved(current: Log) -> Log:
        condition = next((c for c in current.conditions if c.id == condition_id), None)
        if condition is None:
            return current
        return current.with_condition(replace(condition, status="resolved", resolved=today))

    try:
        store.update(mark_resolved)
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the condition was not updated"
        ) from exc
    return RedirectResponse("/conditions", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/conditions/{condition_id}", include_in_schema=False)
async def edit_condition(request: Request, condition_id: str) -> Any:
    fields = _typed(await request.form(), "body_part", "started", "note")
    if not fields["body_part"]:
        log, _etag = store.load()
        return _item_form(request, "conditions", _by_id(log.conditions, condition_id), fields)

    def apply_edit(current: Log) -> Log:
        existing = next((c for c in current.conditions if c.id == condition_id), None)
        if existing is None:
            return current
        edited = replace(existing, **{**fields, "started": fields["started"] or existing.started})
        return current.with_condition(edited)

    try:
        store.update(apply_edit)
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the condition was not saved"
        ) from exc
    return RedirectResponse("/conditions", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/conditions/{condition_id}/delete", include_in_schema=False)
def delete_condition(condition_id: str) -> Any:
    try:
        store.update(lambda current: current.without_condition(condition_id))
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the condition was not deleted"
        ) from exc
    return RedirectResponse("/conditions", status_code=status.HTTP_303_SEE_OTHER)


# --- diet: what is eaten and drunk in a typical week ------------------------------


def _diet_item_fields(form: Any) -> dict[str, Any]:
    """What the add and edit forms share. Days and kind come from a select, so
    anything else was not typed by a person and is refused, not guessed at."""
    kind = str(form.get("kind") or "food")
    if kind not in DIET_KINDS:
        raise InvalidInput("That isn't food or a drink. Nothing was saved.")
    try:
        days = int(str(form.get("days_per_week") or "7"))
    except ValueError as exc:
        raise InvalidInput("Days a week must be a number. Nothing was saved.") from exc
    if not 0 <= days <= 7:
        raise InvalidInput("Days a week must be between 0 and 7. Nothing was saved.")
    fields: dict[str, Any] = {
        "name": str(form.get("name") or "").strip(),
        "kind": kind,
        "days_per_week": days,
        "amount": str(form.get("amount") or "").strip(),
        "note": str(form.get("note") or "").strip(),
    }
    # Absent (not blank) leaves an edit's `since` as it was. Blank is allowed:
    # a habit of years has no start date worth guessing at.
    if "since" in form:
        since = str(form.get("since") or "").strip()
        fields["since"] = _session_date(since) if since else ""
        if fields["since"] > _today().isoformat():
            raise InvalidInput("Since can't be in the future. Nothing was saved.")
    return fields


@router.get("/diet", response_class=HTMLResponse, include_in_schema=False)
def diet_page(request: Request) -> Any:
    """Food, then drinks, each most often first. Adding or editing has its own page."""
    log, _etag = store.load()
    return templates.TemplateResponse(
        request,
        "diet.html",
        {
            "food": log.diet_items_of("food"),
            "drinks": log.diet_items_of("drink"),
            "stopped": log.stopped_diet_items,
            "legacy": sorted(log.diet, key=lambda d: d.since, reverse=True),
        },
    )


@router.get("/diet/new", response_class=HTMLResponse, include_in_schema=False)
def new_diet_item_form(request: Request, kind: str = "food") -> Any:
    kind = kind if kind in DIET_KINDS else "food"
    return _item_form(
        request, "diet", DietItem(id="", name="", kind=kind, since=_today().isoformat())
    )


@router.get("/diet/{item_id}/edit", response_class=HTMLResponse, include_in_schema=False)
def edit_diet_item_form(request: Request, item_id: str) -> Any:
    log, _etag = store.load()
    return _item_form(request, "diet", _by_id(log.diet_items, item_id))


@router.post("/diet", include_in_schema=False)
async def add_diet_item(request: Request) -> Any:
    fields = _diet_item_fields(await request.form())
    if not fields["name"]:
        return _item_form(request, "diet", DietItem(id="", name=""), fields)

    item = DietItem(id=uuid.uuid4().hex[:12], **fields)
    try:
        store.update(lambda current: current.with_diet_item(item))
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the item was not saved") from exc
    return RedirectResponse("/diet", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/diet/{item_id}", include_in_schema=False)
async def edit_diet_item(request: Request, item_id: str) -> Any:
    fields = _diet_item_fields(await request.form())
    if not fields["name"]:
        log, _etag = store.load()
        return _item_form(request, "diet", _by_id(log.diet_items, item_id), fields)

    def apply_edit(current: Log) -> Log:
        existing = next((i for i in current.diet_items if i.id == item_id), None)
        if existing is None:
            return current
        edited = replace(existing, **fields)
        # How often or how much changed but the date was left alone: the new
        # way of having it starts today, or the insight would read a change
        # as a habit of however long the old date says. Not for a stopped
        # item: an edit there corrects the record, it isn't a new habit.
        changed = (edited.days_per_week, edited.amount) != (existing.days_per_week, existing.amount)
        if changed and edited.since == existing.since and not existing.stopped:
            edited = replace(edited, since=_today().isoformat())
        if edited.stopped and edited.since > edited.stopped:
            raise InvalidInput("Since can't be after the day it stopped. Nothing was saved.")
        return current.with_diet_item(edited)

    try:
        store.update(apply_edit)
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the item was not saved") from exc
    return RedirectResponse("/diet", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/diet/{item_id}/stop", include_in_schema=False)
def stop_diet_item(item_id: str) -> Any:
    today = _today().isoformat()

    def mark_stopped(current: Log) -> Log:
        item = next((i for i in current.diet_items if i.id == item_id), None)
        # Already stopped: a resubmitted form must not move the day it stopped.
        if item is None or item.stopped:
            return current
        return current.with_diet_item(replace(item, stopped=today))

    try:
        store.update(mark_stopped)
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the item was not updated") from exc
    return RedirectResponse("/diet", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/diet/{item_id}/resume", include_in_schema=False)
def resume_diet_item(item_id: str) -> Any:
    """Undo a stop: back in the typical week, with its old dates."""

    def clear_stopped(current: Log) -> Log:
        item = next((i for i in current.diet_items if i.id == item_id), None)
        if item is None or not item.stopped:
            return current
        return current.with_diet_item(replace(item, stopped=""))

    try:
        store.update(clear_stopped)
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the item was not updated") from exc
    return RedirectResponse("/diet", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/diet/{item_id}/delete", include_in_schema=False)
def delete_diet_item(item_id: str) -> Any:
    try:
        store.update(lambda current: current.without_diet_item(item_id))
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the item was not deleted") from exc
    return RedirectResponse("/diet", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/diet/description/{diet_id}/delete", include_in_schema=False)
def delete_diet_description(diet_id: str) -> Any:
    """Delete a typical-day description from before the diet was a list."""
    try:
        store.update(lambda current: current.without_diet(diet_id))
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the description was not deleted"
        ) from exc
    return RedirectResponse("/diet", status_code=status.HTTP_303_SEE_OTHER)


# --- medication & supplements ----------------------------------------------------


@router.get("/medications", response_class=HTMLResponse, include_in_schema=False)
def medications_list(request: Request) -> Any:
    """Read-only: what is being taken, then what was stopped, most recent first."""
    log, _etag = store.load()
    return templates.TemplateResponse(
        request,
        "medications.html",
        {
            "active": _newest_first(
                (m for m in log.medications if m.status == "active"), lambda m: m.started
            ),
            "stopped": _newest_first(
                (m for m in log.medications if m.status != "active"), lambda m: m.stopped
            ),
        },
    )


def _newest_first(
    medications: Iterable[Medication], when: Callable[[Medication], str]
) -> list[Medication]:
    """Latest date first, A to Z within a date. Two sorts, because one
    `reverse=True` over (date, name) would also run the names Z to A."""
    return sorted(sorted(medications, key=lambda m: m.name.lower()), key=when, reverse=True)


@router.get("/medications/new", response_class=HTMLResponse, include_in_schema=False)
def new_medication_form(request: Request) -> Any:
    today = _today().isoformat()
    return _item_form(request, "medications", Medication(id="", name="", started=today))


@router.get(
    "/medications/{medication_id}/edit", response_class=HTMLResponse, include_in_schema=False
)
def edit_medication_form(request: Request, medication_id: str) -> Any:
    log, _etag = store.load()
    return _item_form(request, "medications", _by_id(log.medications, medication_id))


def _medication_fields(form: Any) -> dict[str, str]:
    """What the add and edit forms share. `started` may be left blank: a
    supplement taken for years has no start date worth guessing at."""
    started = str(form.get("started") or "").strip()
    return {
        "name": str(form.get("name") or "").strip(),
        "dose": str(form.get("dose") or "").strip(),
        "frequency": str(form.get("frequency") or "").strip(),
        "started": _session_date(started) if started else "",
        "note": str(form.get("note") or "").strip(),
    }


@router.post("/medications", include_in_schema=False)
async def add_medication(request: Request) -> Any:
    fields = _medication_fields(await request.form())
    if not fields["name"]:
        return _item_form(request, "medications", Medication(id="", name=""), fields)

    medication = Medication(id=uuid.uuid4().hex[:12], **fields)
    try:
        store.update(lambda current: current.with_medication(medication))
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the medication was not saved"
        ) from exc
    return RedirectResponse("/medications", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/medications/{medication_id}/stop", include_in_schema=False)
def stop_medication(medication_id: str) -> Any:
    today = _today().isoformat()

    def mark_stopped(current: Log) -> Log:
        medication = next((m for m in current.medications if m.id == medication_id), None)
        # Already stopped: a resubmitted form must not move the day it stopped.
        if medication is None or medication.status != "active":
            return current
        return current.with_medication(replace(medication, status="stopped", stopped=today))

    try:
        store.update(mark_stopped)
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the medication was not updated"
        ) from exc
    return RedirectResponse("/medications", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/medications/{medication_id}", include_in_schema=False)
async def edit_medication(request: Request, medication_id: str) -> Any:
    fields = _medication_fields(await request.form())
    if not fields["name"]:
        log, _etag = store.load()
        return _item_form(request, "medications", _by_id(log.medications, medication_id), fields)

    def apply_edit(current: Log) -> Log:
        existing = next((m for m in current.medications if m.id == medication_id), None)
        if existing is None:
            return current
        return current.with_medication(replace(existing, **fields))

    try:
        store.update(apply_edit)
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the medication was not saved"
        ) from exc
    return RedirectResponse("/medications", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/medications/{medication_id}/delete", include_in_schema=False)
def delete_medication(medication_id: str) -> Any:
    try:
        store.update(lambda current: current.without_medication(medication_id))
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the medication was not deleted"
        ) from exc
    return RedirectResponse("/medications", status_code=status.HTTP_303_SEE_OTHER)


# --- Running and Fitness & recovery: pages of tiles over their insights -----
#
# Insights live with what they read, under these two, Strength Training and
# (the AI's weekly summary, /insights/ai) Home itself. Their /insights/...
# URLs stay put; only the index that used to list them went.


@router.get("/insights", include_in_schema=False)
def insights_index() -> Any:
    """Gone: its tiles moved to Home, Running and Fitness & recovery. An old
    bookmark lands on Home rather than a 404."""
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/running", response_class=HTMLResponse, include_in_schema=False)
def running_index(request: Request) -> Any:
    return templates.TemplateResponse(request, "running.html", {})


@router.get("/running/runs", response_class=HTMLResponse, include_in_schema=False)
def runs_list(request: Request) -> Any:
    """Every synced run, newest first: the same `RUNNING_ACTIVITY_TYPES` the
    running insights count, so a treadmill run is here too."""
    log, _etag = store.load()
    runs = sorted(
        (a for a in log.garmin_activities if a.activity_type in RUNNING_ACTIVITY_TYPES),
        key=lambda a: a.date,
        reverse=True,
    )
    return templates.TemplateResponse(
        request,
        "runs.html",
        {
            "runs": [_run_card(a) for a in runs],
            "synced_at": _format_synced_at(log.garmin_synced_at),
        },
    )


# Under this a run's distance is a GPS dropout, not a distance: it would
# show as "0.0 km" at a pace of hundreds of minutes a km.
RUN_MIN_DISTANCE_METERS = 100


def _run_card(run: GarminActivity) -> dict[str, Any]:
    """What a run's card shows. Distance and pace only when Garmin recorded a
    real distance; `kind` names the type only when it isn't a plain run."""
    measured = run.distance_meters >= RUN_MIN_DISTANCE_METERS
    km = run.distance_meters / 1000
    return {
        "date": run.date,
        "kind": "" if run.activity_type == "running" else run.activity_type.replace("_", " "),
        "km": f"{km:.1f}" if measured else "",
        # To the nearest minute, half up (not round()'s half-to-even), and a
        # short run is still 1 min rather than 0.
        "minutes": max(1, (run.duration_seconds + 30) // 60) if run.duration_seconds else 0,
        "pace": _pace_label(round(run.duration_seconds / km)) if measured else "",
        "avg_hr": run.avg_hr,
    }


@router.get("/fitness", response_class=HTMLResponse, include_in_schema=False)
def fitness_index(request: Request) -> Any:
    """Tiles, under last night's recovery card (hidden without a reading)."""
    log, _etag = store.load()
    return templates.TemplateResponse(
        request, "fitness.html", {"recovery": _recovery(log, _today())}
    )


@router.get("/fitness/days", response_class=HTMLResponse, include_in_schema=False)
def fitness_days(request: Request) -> Any:
    """Garmin's day-by-day summaries, read-only; /garmin?view=days redirects here."""
    log, _etag = store.load()
    return templates.TemplateResponse(
        request,
        "days.html",
        {
            "days": sorted(log.garmin_days, key=lambda d: d.date, reverse=True),
            "synced_at": _format_synced_at(log.garmin_synced_at),
        },
    )


# --- Weekly summary (the AI insight) ---------------------------------------


@router.get("/insights/ai", response_class=HTMLResponse, include_in_schema=False)
def ai_insights_list(request: Request) -> Any:
    log, _etag = store.load()
    return templates.TemplateResponse(
        request,
        "insights_ai.html",
        {"insights": sorted(log.insights, key=lambda i: i.generated_at, reverse=True)},
    )


@router.post("/insights/ai", include_in_schema=False)
def generate_insight_now() -> Any:
    """The same generation the scheduled job runs, done here instead of waiting for it.

    Blocks on the DeepSeek call rather than handing off to a background job:
    this is a person clicking a button once, not a timer, so the few seconds
    it takes is the acceptable trade-off for seeing the result immediately.
    """
    from ..insights import generate_insight

    log, _etag = store.load()
    new_insight = generate_insight(log)
    try:
        store.update(lambda current: current.with_insight(new_insight))
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the insight was not saved") from exc
    return RedirectResponse("/insights/ai", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/insights/ai/{insight_id}/delete", include_in_schema=False)
def delete_insight(insight_id: str) -> Any:
    try:
        store.update(lambda current: current.without_insight(insight_id))
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the insight was not deleted"
        ) from exc
    return RedirectResponse("/insights/ai", status_code=status.HTTP_303_SEE_OTHER)


# --- Chat: a conversation with the model, grounded in the log --------------


@router.get("/chat", response_class=HTMLResponse, include_in_schema=False)
def chat_page(request: Request) -> Any:
    from .. import chat

    return templates.TemplateResponse(request, "chat.html", {"messages": chat.load()})


@router.post("/chat", include_in_schema=False)
def chat_send(message: str = Form(default="")) -> Any:
    """Send one message and wait for the reply — a blocking call, like
    "Generate insight now", and greyed out by base.html's script meanwhile."""
    from .. import chat

    text = message.strip()
    if not text:
        return RedirectResponse("/chat", status_code=status.HTTP_303_SEE_OTHER)

    log, _etag = store.load()
    try:
        conversation = chat.send(log, chat.load(), text)
    except Exception as exc:
        logger.exception("chat reply failed")
        raise ChatFailed(
            "could not get a reply from DeepSeek — your message was not saved. Try again shortly."
        ) from exc
    chat.save(conversation)
    return RedirectResponse("/chat#latest", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/chat/clear", include_in_schema=False)
def chat_clear() -> Any:
    from .. import chat

    chat.clear()
    return RedirectResponse("/chat", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/insights/hr-zones", response_class=HTMLResponse, include_in_schema=False)
def hr_zone_insights(request: Request) -> Any:
    log, _etag = store.load()
    return templates.TemplateResponse(
        request,
        "insights_hr_zones.html",
        {
            "zones": _zone_summary(log),
            "synced_at": _format_synced_at(log.garmin_synced_at),
        },
    )


def _zone_summary(log: Any) -> list[dict[str, Any]]:
    """Time in each heart rate zone, in minutes and as a share of the period.

    Two rows per zone, HR (% of max heart rate) then HRR (% of heart rate
    reserve), so the same zone under each method sits side by side. Both are
    counted from the same samples at sync; see `garmin._zones`.

    Zone 1 is left out of the result entirely, not just zeroed: `Log.
    garmin_zone_seconds_since` never accumulates it, so a "Zone 1" row would
    only ever read 0m/0% and add nothing but noise.

    The percentage is of time *tracked in zones 2-5* by that method, not of
    the whole period — there is no untracked/rest bucket to make it sum
    against, since this only ever covers workout time. `or 1` on each total
    sidesteps a division by zero when nothing has synced yet; the numerators
    are then all 0 too, so the result is a correct 0% rather than a crash.

    `bpm_label` comes from the most recent activity's boundaries (`Log.
    latest_garmin_zone_boundaries`), not this period's — they move by a beat
    or two at most, not enough for "this week's zone 3" to mean anything
    distinct from "the current one". Empty when no activity has yielded
    boundaries yet. Built here rather than in the template so the "top zone
    is open-ended" rule lives in one place.
    """
    today = _today()
    week = (today - timedelta(days=7)).isoformat()
    month = (today - timedelta(days=30)).isoformat()
    methods = []
    for method, of_max in (("HR", True), ("HRR", False)):
        week_seconds = log.garmin_zone_seconds_since(week, of_max=of_max)
        month_seconds = log.garmin_zone_seconds_since(month, of_max=of_max)
        methods.append(
            (
                method,
                week_seconds,
                sum(week_seconds) or 1,
                month_seconds,
                sum(month_seconds) or 1,
                log.latest_garmin_zone_boundaries(of_max=of_max),
            )
        )
    return [
        {
            "zone": zone + 1,
            "method": method,
            "week_minutes": week_seconds[zone] // 60,
            "week_pct": round(100 * week_seconds[zone] / week_total),
            "month_minutes": month_seconds[zone] // 60,
            "month_pct": round(100 * month_seconds[zone] / month_total),
            "bpm_label": _bpm_label(boundaries, zone),
        }
        for zone in range(1, GARMIN_ZONE_COUNT)
        for method, week_seconds, week_total, month_seconds, month_total, boundaries in methods
    ]


def _bpm_label(boundaries: tuple[int, ...], zone: int) -> str:
    """ "142-155 bpm" for a bounded zone, "161+ bpm" for the top one, "" if unknown."""
    if not boundaries:
        return ""
    low = boundaries[zone]
    if zone + 1 < len(boundaries):
        return f"{low}-{boundaries[zone + 1] - 1} bpm"
    return f"{low}+ bpm"


@router.get("/insights/running", response_class=HTMLResponse, include_in_schema=False)
def running_insights(request: Request) -> Any:
    log, _etag = store.load()
    return templates.TemplateResponse(
        request,
        "insights_running.html",
        {
            "totals": _running_totals(log),
            "weeks": _weekly_running_series(log),
            "synced_at": _format_synced_at(log.garmin_synced_at),
        },
    )


def _week_start(day: date) -> date:
    """The Monday on or before `day` — calendar weeks here always run Mon-Sun."""
    return day - timedelta(days=day.weekday())


def _running_totals(log: Any) -> dict[str, float | int]:
    """Distance run and run count, this calendar week and over the last 30 days.

    Scoped to `RUNNING_ACTIVITY_TYPES` (see `Log.garmin_running_distance_
    since`). "This week" is deliberately the same Mon-Sun bucket as
    `_weekly_running_series`'s last bar — not an independent "last 7 days"
    cutoff — so the stat card and the chart never disagree about what "this
    week" contains.
    """
    today = _today()
    monday = _week_start(today)
    week_meters, week_runs = log.garmin_running_distance_between(
        monday.isoformat(), today.isoformat()
    )
    month_meters, month_runs = log.garmin_running_distance_since(
        (today - timedelta(days=30)).isoformat()
    )
    return {
        "week_km": round(week_meters / 1000, 1),
        "week_runs": week_runs,
        "month_km": round(month_meters / 1000, 1),
        "month_runs": month_runs,
    }


def _weekly_running_series(log: Any) -> list[dict[str, Any]]:
    """Distance and run count per calendar week (Mon-Sun), oldest first, 4 weeks back.

    Bucketed on the Monday that starts the current week, not a rolling
    trailing-7-days window, so "this week" always means the same thing a
    calendar does and lines up with `_running_totals`'s figure regardless of
    which day of the week it's viewed on. 4 weeks is a compact-card choice,
    not a data limit — Garmin history goes back much further
    (`GARMIN_RETENTION_DAYS`); a longer chart is a matter of widening this
    range, not fetching more.

    `pct` is each week's share of the 4 weeks' single biggest one, not of a
    fixed scale, so the bars stay legible whether the peak week was a 5k or
    marathon-training volume; `or 1` guards the division when nothing has
    been run at all.
    """
    this_monday = _week_start(_today())
    weeks = []
    for weeks_ago in range(3, -1, -1):
        start = this_monday - timedelta(days=weeks_ago * 7)
        end = start + timedelta(days=6)
        meters, runs = log.garmin_running_distance_between(start.isoformat(), end.isoformat())
        weeks.append(
            {
                "meters": meters,
                "km": round(meters / 1000, 1),
                "runs": runs,
                "label": _week_label(weeks_ago),
                "range": f"{start.strftime('%d %b')}-{end.strftime('%d %b')}",
            }
        )
    peak_meters = max((w["meters"] for w in weeks), default=0) or 1
    for w in weeks:
        w["pct"] = round(100 * w["meters"] / peak_meters)
        del w["meters"]
    return weeks


def _week_label(weeks_ago: int) -> str:
    if weeks_ago == 0:
        return "This week"
    if weeks_ago == 1:
        return "Last week"
    return f"{weeks_ago} wks ago"


# Each strength insight's own page under /insights/strength/<section>, with its
# heading. The index is a tile per section rather than one long scroll, so the
# one you want is a tap away and Back returns to the tiles.
STRENGTH_SECTIONS = {
    "e1rm": "Estimated 1RM",
    "volume": "Weekly volume",
    "stalled": "Stalled",
    "records": "Records",
}


def _strength_context(log: Any, today: date) -> dict[str, Any]:
    block = log.current_block
    return {
        "block": block,
        "adherence": _adherence(log, block, today),
        "e1rm": _e1rm_by_exercise(log, block),
        "volume_chart": _volume_chart(log, today),
        "stalled": _stalled(log, block),
        "logged_this_block": bool(block and log.within_block(block.id).sessions),
        "prs": _recent_prs(log, today),
    }


@router.get("/insights/strength", response_class=HTMLResponse, include_in_schema=False)
def strength_insights(request: Request) -> Any:
    log, _etag = store.load()
    return templates.TemplateResponse(
        request,
        "insights_strength.html",
        {**_strength_context(log, _today()), "sections": STRENGTH_SECTIONS},
    )


@router.get("/insights/strength/{section}", response_class=HTMLResponse, include_in_schema=False)
def strength_insight(request: Request, section: str, exercise: str = "") -> Any:
    if section not in STRENGTH_SECTIONS:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    log, _etag = store.load()
    context = _strength_context(log, _today())
    e1rm = context["e1rm"]
    # An unknown movement falls back to the first one rather than erroring.
    if exercise not in e1rm:
        exercise = next(iter(e1rm), "")
    return templates.TemplateResponse(
        request,
        "insights_strength_section.html",
        {
            **context,
            "section": section,
            "heading": STRENGTH_SECTIONS[section],
            "exercise": exercise,
            "e1rm_chart": _e1rm_chart(e1rm.get(exercise, [])),
        },
    )


def _e1rm(set_log: Any) -> float:
    """Estimated one-rep max by Epley: weight x (1 + reps/30). 0 for an unloaded set.

    An estimate that drifts high past 10-12 reps, which is fine here: it is
    compared only with itself, on the same movement in the same rep range.
    """
    if set_log.weight <= 0 or set_log.reps <= 0:
        return 0.0
    return set_log.weight * (1 + set_log.reps / 30)


def _best_e1rm(entry: Any) -> float:
    return max((_e1rm(s) for s in entry.sets), default=0.0)


def _e1rm_by_exercise(log: Any, block: Any) -> dict[str, list[dict[str, Any]]]:
    """Each movement's best estimated 1RM per session in the current block, oldest first.

    Keyed by movement, not slot: a block's two days can put different
    movements in one slot, and a line through both would chart the gap
    between them as progress. The current block only, for the same reason
    across a rotation. Ordered by `log.slots`, then by first appearance;
    a movement with nothing loaded is left out.
    """
    if block is None:
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for session in sorted(log.sessions, key=lambda s: s.date):
        if session.block != block.id:
            continue
        for entry in session.entries:
            best = _best_e1rm(entry)
            if best:
                out.setdefault(entry.exercise, []).append(
                    {"date": session.date, "slot": entry.slot, "e1rm": best}
                )
    order = {slot: i for i, slot in enumerate(log.slots)}
    return dict(sorted(out.items(), key=lambda item: order.get(item[1][0]["slot"], len(order))))


def _e1rm_chart(points: list[dict[str, Any]], period: str = "latest, this block") -> dict[str, Any]:
    """One movement's e1RM line, a point a session. Ticks only at the ends: a block
    is 16 sessions, too many dates for a phone's width."""
    if len(points) < 2:
        return {}
    last = len(points) - 1
    chart = _line_chart(
        [
            {
                "tick": _short_date(p["date"]) if i in (0, last) else "",
                "when": _short_date(p["date"]),
                "value": p["e1rm"],
            }
            for i, p in enumerate(points)
        ],
        _kg_label,
        _kg_label,
        from_zero=False,
        min_step=2.5,
    )
    first, latest = points[0]["e1rm"], points[-1]["e1rm"]
    chart["headline"] = _kg_label(latest)
    chart["period"] = period
    chart["change_pct"] = round(100 * (latest - first) / first)
    return chart


def _volume_chart(log: Any, today: date) -> dict[str, Any]:
    """Weekly volume (reps x weight, every set) for the last 4 calendar weeks.

    Every session counts, in or out of the block, since this is about how much
    work was done rather than progress on one movement. An empty week is 0,
    not a gap: no lifting is a real zero here, unlike an unworn watch.
    """
    this_monday = _week_start(today)
    points = []
    for weeks_ago in range(3, -1, -1):
        start = this_monday - timedelta(weeks=weeks_ago)
        end = start + timedelta(days=6)
        kg = sum(
            s.reps * s.weight
            for session in log.sessions
            if start.isoformat() <= session.date <= end.isoformat()
            for entry in session.entries
            for s in entry.sets
        )
        points.append(
            {
                "tick": start.strftime("%d %b"),
                "when": f"Week of {start.strftime('%d %b')}",
                "value": kg,
            }
        )
    if not any(p["value"] for p in points):
        return {}
    chart = _line_chart(points, _volume_label, _volume_tick, from_zero=True, min_step=0)
    chart["headline"] = chart["points"][-1]["label"]
    chart["period"] = "this week"
    return chart


def _volume_label(kg: float) -> str:
    return f"{round(kg):,}"


def _volume_tick(kg: float) -> str:
    return f"{kg / 1000:g}K" if kg else "0"


def _adherence(log: Any, block: Any, today: date) -> dict[str, Any]:
    """Sessions logged this block against what its days ask for.

    "Expected" counts whole weeks behind you plus the current week in full,
    capped at the block's length: the current week is a target to hit, and
    the number to beat is shown as "this week", not as a shortfall.
    """
    if block is None or not block.days:
        return {}
    per_week = len(block.days)
    week = min(block.week_of(today), block.weeks)
    started = date.fromisoformat(block.started) if block.started else today
    this_week_start = started + timedelta(weeks=week - 1)
    done = [s for s in log.sessions if s.block == block.id and s.day in block.days]
    this_week = [s for s in done if s.date >= this_week_start.isoformat()]
    expected = per_week * week
    return {
        "done": len(done),
        "expected": expected,
        "pct": _gauge_pct(len(done), expected),
        "this_week": len(this_week),
        "per_week": per_week,
    }


def _stalled(log: Any, block: Any) -> list[dict[str, Any]]:
    """Movements in the current block whose last outing fell short of the range.

    The same rule as the session cards (`_session_page`): this block's sessions
    only, against each day's own range, in the same words. Unlike a card, which
    leaves out the session it is filling in, today's counts: it is the last
    outing once logged.
    """
    if block is None:
        return []
    history = log.within_block(block.id)
    # A movement on both of a block's days is one movement, with one last
    # outing: listed once, or the count on the strength tile doubles. Days with
    # different ranges can each have their own reason.
    stalled: dict[str, dict[str, Any]] = {}
    for day in block.days.values():
        for exercise in day.exercises:
            previous = history.last_entry(exercise.name)
            if previous is None:
                continue
            suggestion = suggest(exercise, *previous)
            if suggestion is None or not suggestion.stalled:
                continue
            found = stalled.setdefault(
                exercise.name,
                {
                    "exercise": exercise.name,
                    "slot": exercise.slot,
                    "reasons": [],
                    "date": _short_date(previous[1]),
                },
            )
            if suggestion.reason not in found["reasons"]:
                found["reasons"].append(suggestion.reason)
    return list(stalled.values())


# How far back the strength page looks for personal records.
PR_WINDOW_DAYS = 30


def _recent_prs(log: Any, today: date) -> list[dict[str, Any]]:
    """Sessions in the last `PR_WINDOW_DAYS` that beat a movement's best e1RM, newest first.

    Against every earlier session of that movement, across blocks, since a
    record is a record whichever rotation it fell in. A first outing sets the
    bar rather than counting as a record.
    """
    cutoff = (today - timedelta(days=PR_WINDOW_DAYS)).isoformat()
    best: dict[str, float] = {}
    prs = []
    for session in sorted(log.sessions, key=lambda s: s.date):
        for entry in session.entries:
            e1rm = _best_e1rm(entry)
            if not e1rm:
                continue
            previous = best.get(entry.exercise)
            if previous is not None and e1rm > previous and session.date >= cutoff:
                top = max(entry.sets, key=_e1rm)
                prs.append(
                    {
                        "exercise": entry.exercise,
                        "date": session.date,
                        "when": _short_date(session.date),
                        "e1rm": _kg_label(e1rm),
                        "previous": _kg_label(previous),
                        "set": f"{top.reps} x {top.weight:g}kg",
                    }
                )
            best[entry.exercise] = max(e1rm, previous or 0)
    return list(reversed(prs))


@router.get("/insights/fitness", response_class=HTMLResponse, include_in_schema=False)
def fitness_insights(request: Request, span: str = "week") -> Any:
    log, _etag = store.load()
    if span not in FITNESS_SPANS:
        span = "week"
    today = _today()
    return templates.TemplateResponse(
        request,
        "insights_fitness.html",
        {
            "glance": _at_a_glance(log, today),
            "trends": _trends(log, today),
            "span": span,
            "steps_chart": _fitness_chart(
                log, today, span, lambda d: d.steps, _steps_label, _steps_tick, from_zero=True
            ),
            "sleep_chart": _fitness_chart(
                log,
                today,
                span,
                lambda d: d.sleep_seconds / 3600,
                _hours_label,
                _hours_tick,
                min_step=1,
                overnight=True,
            ),
            "hrv_chart": _fitness_chart(
                log,
                today,
                span,
                lambda d: d.hrv_ms,
                _ms_label,
                _ms_label,
                min_step=5,
                overnight=True,
            ),
            "hrv_status": _hrv_status(log),
            "resting_hr_chart": _fitness_chart(
                log,
                today,
                span,
                lambda d: d.resting_hr,
                _round_label,
                _round_label,
                min_step=1,
            ),
            "max_hr_chart": _fitness_chart(
                log,
                today,
                span,
                lambda d: d.max_hr,
                _round_label,
                _round_label,
                min_step=1,
            ),
            "stress_chart": _fitness_chart(
                log,
                today,
                span,
                lambda d: d.stress_avg,
                _round_label,
                _round_label,
                from_zero=True,
            ),
            # Garmin's latest reading, stamped with the day the sync ran (see
            # `GarminFitness`), so today's is as complete as it gets: overnight.
            "vo2max_chart": _fitness_chart(
                log,
                today,
                span,
                lambda f: f.vo2max,
                _vo2max_label,
                _vo2max_label,
                min_step=1,
                overnight=True,
                records=log.garmin_fitness,
            ),
            "lt_bpm_chart": _fitness_chart(
                log,
                today,
                span,
                lambda f: f.lactate_threshold_bpm,
                _round_label,
                _round_label,
                min_step=1,
                overnight=True,
                records=log.garmin_fitness,
            ),
            "lt_pace_chart": _fitness_chart(
                log,
                today,
                span,
                lambda f: f.lactate_threshold_pace_seconds_per_km,
                _pace_value_label,
                _pace_value_label,
                min_step=5,
                overnight=True,
                records=log.garmin_fitness,
            ),
            "intensity": _intensity_week(log, today),
            "body_battery_chart": _fitness_chart(
                log,
                today,
                span,
                lambda d: d.body_battery_high,
                _round_label,
                _round_label,
                min_step=5,
            ),
            "readiness_chart": _fitness_chart(
                log,
                today,
                span,
                lambda d: d.training_readiness,
                _round_label,
                _round_label,
                min_step=5,
                overnight=True,
            ),
            # A weigh-in today is as complete as it gets, so it counts.
            "weight_chart": _fitness_chart(
                log,
                today,
                span,
                lambda d: d.weight_grams / 1000,
                _kg_label,
                _kg_label,
                min_step=0.5,
                overnight=True,
            ),
            "synced_at": _format_synced_at(log.garmin_synced_at),
        },
    )


def _at_a_glance(log: Any, today: date) -> dict[str, Any]:
    """The last finished day's steps/resting-HR/stress, last night's sleep, VO2max and LT.

    Not today: a sync mid-morning has today's resting HR and little else, so
    the latest synced day was a snapshot of mostly dashes. The last finished
    day is yesterday, or the most recent before it if yesterday never synced.

    Sleep is the exception, as `overnight` is in `_fitness_chart`: Garmin dates
    a night by the morning it ends, so today's record is last night's and
    yesterday's is the night before. It is today's or nothing - falling back
    to an older night would show that one as if it were last night.

    The lactate threshold rides along with VO2max: both come from the latest
    `GarminFitness`, so they share its staleness. Built from whichever of
    `garmin_days`/`garmin_fitness` exists, and each independently — not
    "both or neither" — since VO2max only ever gets a value on the day the
    sync ran (see `GarminFitness`), so it can legitimately be a day or more
    stale relative to the latest `GarminDay`, or vice versa if one sub-fetch
    failed on the more recent sync.
    """
    finished = [d for d in log.garmin_days if d.date < today.isoformat()]
    day = finished[-1] if finished else None
    night = next((d for d in log.garmin_days if d.date == today.isoformat()), None)
    fitness = log.latest_garmin_fitness
    if day is None and night is None and fitness is None:
        return {}
    steps_goal = (day.steps_goal if day else 0) or DEFAULT_STEPS_GOAL
    return {
        "steps": day.steps if day else 0,
        "steps_goal": steps_goal,
        "steps_pct": _gauge_pct(day.steps if day else 0, steps_goal),
        "resting_hr": day.resting_hr if day else 0,
        "max_hr": day.max_hr if day else 0,
        "sleep_hours": (night.sleep_seconds // 3600) if night else 0,
        "sleep_minutes": ((night.sleep_seconds % 3600) // 60) if night else 0,
        "sleep_score": night.sleep_score if night else 0,
        "sleep_quality": _band(night.sleep_score if night else 0, SLEEP_SCORE_BANDS),
        "stress_avg": day.stress_avg if day else 0,
        "stress_level": _band(day.stress_avg if day else 0, STRESS_BANDS),
        "vo2max": fitness.vo2max if fitness else 0,
        "lactate_threshold_bpm": fitness.lactate_threshold_bpm if fitness else 0,
        "lactate_threshold_pace": (
            _pace_label(fitness.lactate_threshold_pace_seconds_per_km) if fitness else ""
        ),
        "as_of": _short_date(day.date if day else fitness.date) if day or fitness else "",
        "body_battery_high": day.body_battery_high if day else 0,
        "body_battery_low": day.body_battery_low if day else 0,
        # This morning's, like sleep: Garmin scores readiness on waking.
        "readiness": night.training_readiness if night else 0,
        "readiness_level": _title(night.training_readiness_level) if night else "",
        **_load_balance(fitness),
    }


def _title(garmin_word: str) -> str:
    """ "Moderate" from Garmin's "MODERATE", "Very High" from "VERY_HIGH"."""
    return garmin_word.replace("_", " ").title()


def _load_balance(fitness: Any) -> dict[str, Any]:
    """Acute over chronic training load, and a word for where it sits.

    The bands are the usual acute:chronic workload ones: under 0.8 is
    detraining, over 1.5 is a jump in load worth easing off from.
    """
    if fitness is None or not fitness.acute_load or not fitness.chronic_load:
        return {"load_ratio": "", "load_level": ""}
    ratio = fitness.acute_load / fitness.chronic_load
    level = "Low" if ratio < 0.8 else "High" if ratio > 1.5 else "Optimal"
    return {"load_ratio": f"{ratio:.1f}", "load_level": level}


# Garmin's default weekly goal, and the WHO's guideline for adults.
INTENSITY_MINUTES_GOAL = 150


def _intensity_week(log: Any, today: date) -> dict[str, Any]:
    """Intensity minutes this calendar week (Mon-today) against the weekly goal.

    Today counts even though it's unfinished: the total only ever goes up,
    and "how far to go this week" is the question it answers. Empty until any
    day this week has synced.
    """
    monday = _week_start(today).isoformat()
    week = [d for d in log.garmin_days if monday <= d.date <= today.isoformat()]
    if not week:
        return {}
    minutes = sum(d.intensity_minutes for d in week)
    return {
        "minutes": minutes,
        "goal": INTENSITY_MINUTES_GOAL,
        "pct": _gauge_pct(minutes, INTENSITY_MINUTES_GOAL),
    }


# Garmin's own wording for both scales, lower bound first, so a gauge reads the
# way the watch does. A zero is "no reading" on both and gets no word at all.
SLEEP_SCORE_BANDS = ((1, "Poor"), (60, "Fair"), (80, "Good"), (90, "Excellent"))
STRESS_BANDS = ((1, "Rest"), (26, "Low"), (51, "Medium"), (76, "High"))
# Garmin's starting goal, for days synced before `steps_goal` was kept.
DEFAULT_STEPS_GOAL = 10000


def _band(value: int, bands: tuple[tuple[int, str], ...]) -> str:
    return next((name for low, name in reversed(bands) if value >= low), "")


def _gauge_pct(value: float, full: float) -> int:
    """How much of a gauge's arc to fill: 0-100, a goal beaten still a full arc."""
    return max(0, min(100, round(100 * value / full))) if full else 0


# The weekly line charts' drawing area, in SVG user units. The left margin
# holds the y-axis tick labels, the bottom one the first and last week's.
CHART_WIDTH, CHART_HEIGHT = 320, 132
CHART_LEFT, CHART_RIGHT, CHART_TOP, CHART_BOTTOM = 36, 300, 12, 108

# The fitness page's toggle: the past 7 days a point a day, or the last 4
# calendar weeks a point a week.
FITNESS_SPANS = ("week", "month")


def _fitness_chart(
    log: Any,
    today: date,
    span: str,
    value: Callable[[Any], float],
    label: Callable[[float], str],
    tick: Callable[[float], str],
    from_zero: bool = False,
    min_step: float = 0,
    overnight: bool = False,
    records: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """A daily Garmin value as a line chart: a point a day for the past week,
    or a weekly average for the last 4 calendar weeks (`span` "month").

    Finished days only, as `_at_a_glance`: today's half-counted steps would
    drag the line down every morning. `overnight` values are the exception:
    Garmin dates sleep and HRV by the morning they end, so today's is last
    night's and already complete. A day with no reading (zero) is left out
    rather than counted as nothing, and a day or week with no readings is a
    break in the line rather than a drop to zero.

    The headline is the average over everything plotted for the week view
    (one day alone says little), and the latest week's for the month view.

    `records` is anything dated by an ISO `date`, `log.garmin_days` unless
    given: VO2max and the lactate threshold live in `log.garmin_fitness`.
    """
    last_day = today if overnight else today - timedelta(days=1)
    rows = log.garmin_days if records is None else records
    by_date = {d.date: value(d) for d in rows if d.date <= last_day.isoformat()}

    def mean(start: date, end: date) -> float | None:
        values = [
            v
            for when, v in by_date.items()
            if start.isoformat() <= when <= end.isoformat() and v > 0
        ]
        return sum(values) / len(values) if values else None

    points: list[dict[str, Any]] = []
    if span == "month":
        this_monday = _week_start(today)
        for weeks_ago in range(3, -1, -1):
            start = this_monday - timedelta(weeks=weeks_ago)
            points.append(
                {
                    "tick": start.strftime("%d %b"),
                    "when": f"Week of {start.strftime('%d %b')}",
                    "value": mean(start, min(start + timedelta(days=6), last_day)),
                }
            )
    else:
        for days_ago in range(6, -1, -1):
            day = last_day - timedelta(days=days_ago)
            points.append(
                {
                    "tick": day.strftime("%a"),
                    "when": day.strftime("%a %d %b"),
                    "value": mean(day, day),
                }
            )
    known = [p["value"] for p in points if p["value"] is not None]
    if len(known) < 2:
        return {}
    chart = _line_chart(points, label, tick, from_zero, min_step)
    if span == "month":
        chart["headline"] = chart["points"][-1]["label"]
        chart["period"] = f"week of {chart['points'][-1]['tick']}"
    else:
        chart["headline"] = label(sum(known) / len(known))
        chart["period"] = "past 7 days"
    return chart


def _line_chart(
    points: list[dict[str, Any]],
    label: Callable[[float], str],
    tick: Callable[[float], str],
    from_zero: bool,
    min_step: float,
) -> dict[str, Any]:
    """Lay `points` (oldest first, `value` None for a gap) out on the chart's grid.

    The geometry is worked out here rather than in the template so a wrong
    scale shows up in a test. Steps sit on a zero baseline; sleep doesn't,
    because its average moves within an hour or so and a zero-based axis
    would flatten that to a straight line.
    """
    known = [p["value"] for p in points if p["value"] is not None]
    low, high, step = _ticks(0 if from_zero else min(known), max(known), min_step)

    def y(v: float) -> float:
        return round(CHART_BOTTOM - (v - low) / (high - low) * (CHART_BOTTOM - CHART_TOP), 1)

    gap = (CHART_RIGHT - CHART_LEFT) / (len(points) - 1)
    path, pen_down = [], False
    for index, point in enumerate(points):
        point["x"] = round(CHART_LEFT + index * gap, 1)
        if point["value"] is None:
            pen_down = False
            continue
        point["y"] = y(point["value"])
        point["label"] = label(point["value"])
        path.append(f"{'L' if pen_down else 'M'}{point['x']},{point['y']}")
        pen_down = True

    grid = []
    at = low
    while at <= high + step / 2:
        grid.append({"y": y(at), "label": tick(at)})
        at += step
    return {
        "width": CHART_WIDTH,
        "height": CHART_HEIGHT,
        "left": CHART_LEFT,
        "right": CHART_RIGHT,
        "path": " ".join(path),
        "points": [p for p in points if p["value"] is not None],
        # Every slot gets an x-axis label, gaps included, so a missing day
        # or week reads as an empty slot rather than a squeezed axis.
        "ticks": [{"x": p["x"], "label": p["tick"]} for p in points],
        "grid": grid,
    }


def _ticks(low: float, high: float, min_step: float = 0) -> tuple[float, float, float]:
    """A clean axis around `low`..`high`: (bottom, top, step), about three steps.

    The step is 1, 2, 2.5 or 5 times a power of ten, and the ends are rounded
    out to it, so the gridlines land on numbers worth reading (0/5K/10K).
    `min_step` stops a narrow range splitting into steps that read badly in its
    unit: a week's sleep moving within an hour would otherwise tick 7.25h.
    """
    span = (high - low) or abs(high) or 1
    magnitude = 10 ** math.floor(math.log10(span / 3))
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10) if span / (m * magnitude) <= 3)
    step = max(step, min_step)
    bottom = math.floor(low / step) * step
    top = math.ceil(high / step) * step
    if top == bottom:
        top += step
    return bottom, top, step


def _steps_label(steps: float) -> str:
    return f"{round(steps):,}"


def _steps_tick(steps: float) -> str:
    return f"{steps / 1000:g}K" if steps else "0"


def _hours_label(hours: float) -> str:
    minutes = round(hours * 60)
    return f"{minutes // 60}h {minutes % 60}m"


def _hours_tick(hours: float) -> str:
    return f"{hours:g}h"


def _ms_label(ms: float) -> str:
    return f"{round(ms)}ms"


def _round_label(value: float) -> str:
    return f"{round(value)}"


def _kg_label(kg: float) -> str:
    return f"{kg:.1f}".removesuffix(".0")


def _vo2max_label(vo2max: float) -> str:
    return f"{vo2max:.1f}".removesuffix(".0")


def _pace_value_label(seconds_per_km: float) -> str:
    """ "4:18" from a pace in seconds per km; `_pace_label` without the unit."""
    return _pace_label(round(seconds_per_km)).removesuffix(" /km")


def _hrv_status(log: Any) -> str:
    """Garmin's verdict on the latest night with an HRV reading, e.g. "Balanced"."""
    nights = [d for d in log.garmin_days if d.hrv_ms]
    return nights[-1].hrv_status.replace("_", " ").title() if nights else ""


# How far back the recovery card's "normal" reaches, and how many readings in
# that window it needs before a band means anything.
RECOVERY_BASELINE_DAYS = 30
RECOVERY_MIN_READINGS = 7

# (label, GarminDay field, unit, whether higher is better)
RECOVERY_SIGNALS = (
    ("HRV", "hrv_ms", "ms", True),
    ("Resting HR", "resting_hr", "bpm", False),
    ("Sleep score", "sleep_score", "", True),
    ("Readiness", "training_readiness", "", True),
    ("Body Battery", "body_battery_high", "", True),
)


def _recovery(log: Any, today: date) -> dict[str, Any]:
    """Last night's HRV, resting HR, sleep score, readiness and Body Battery
    peak against your own normal.

    "Normal" is the mean plus or minus one standard deviation of the previous
    `RECOVERY_BASELINE_DAYS` days, not counting today and ignoring zeros
    (unworn nights). Today's `GarminDay` is the one to judge: Garmin dates
    sleep and HRV by the morning they end, and a morning sync already has
    today's resting HR. A signal without a reading today, or with fewer than
    `RECOVERY_MIN_READINGS` behind it, is left out; with none left the card
    is hidden.

    The band is at least 1 wide either side, so a month of identical whole
    numbers doesn't call a one-beat change abnormal.

    Each signal is "better", "worse" or "normal" rather than above/below,
    since a high resting HR is the bad direction. The verdict: two or more
    worse is "Take it easy", one is "Normal", none with at least one better
    is "Recovered".
    """
    night = next((d for d in log.garmin_days if d.date == today.isoformat()), None)
    if night is None:
        return {}
    since = (today - timedelta(days=RECOVERY_BASELINE_DAYS)).isoformat()
    history = [d for d in log.garmin_days if since <= d.date < today.isoformat()]

    signals = []
    for label, field, unit, higher_is_better in RECOVERY_SIGNALS:
        value = getattr(night, field)
        past = [getattr(d, field) for d in history if getattr(d, field)]
        if not value or len(past) < RECOVERY_MIN_READINGS:
            continue
        mean = statistics.fmean(past)
        band = max(statistics.pstdev(past), 1)
        low, high = mean - band, mean + band
        if low <= value <= high:
            state = "normal"
        elif (value > high) == higher_is_better:
            state = "better"
        else:
            state = "worse"
        signals.append(
            {
                "label": label,
                "value": value,
                "unit": unit,
                "state": state,
                "normal": f"{round(low)}-{round(high)}",
            }
        )
    if not signals:
        return {}

    worse = sum(s["state"] == "worse" for s in signals)
    better = sum(s["state"] == "better" for s in signals)
    if worse >= 2:
        verdict = "Take it easy"
    elif worse == 0 and better:
        verdict = "Recovered"
    else:
        verdict = "Normal"
    return {"verdict": verdict, "signals": signals, "as_of": _short_date(night.date)}


# (label, unit, value, label format, higher is better (None: neither),
#  overnight, read from log.garmin_fitness rather than log.garmin_days)
TREND_METRICS: tuple[
    tuple[str, str, Callable[[Any], float], Callable[[float], str], bool | None, bool, bool], ...
] = (
    ("Steps", "", lambda d: d.steps, _steps_label, True, False, False),
    ("Sleep", "", lambda d: d.sleep_seconds / 3600, _hours_label, True, True, False),
    ("Sleep score", "", lambda d: d.sleep_score, _round_label, True, True, False),
    ("HRV", "ms", lambda d: d.hrv_ms, _round_label, True, True, False),
    ("Resting HR", "bpm", lambda d: d.resting_hr, _round_label, False, False, False),
    ("Max HR", "bpm", lambda d: d.max_hr, _round_label, None, False, False),
    ("Stress", "", lambda d: d.stress_avg, _round_label, False, False, False),
    ("Body Battery", "", lambda d: d.body_battery_high, _round_label, True, False, False),
    ("Readiness", "", lambda d: d.training_readiness, _round_label, True, True, False),
    ("Intensity", "min", lambda d: d.intensity_minutes, _round_label, True, False, False),
    ("VO2 max", "", lambda d: d.vo2max, _vo2max_label, True, True, True),
    ("Weight", "kg", lambda d: d.weight_grams / 1000, _kg_label, None, False, False),
)

# A change smaller than this, as a fraction of the earlier average, reads as flat.
TREND_FLAT = 0.01


def _trends(log: Any, today: date) -> list[dict[str, Any]]:
    """Each Garmin metric's latest finished day, and its 7-day and 4-week
    averages against the 7 days and 4 weeks before them.

    "Yesterday" is yesterday for daily totals, as `_fitness_chart`: today's
    are half counted. Overnight values (sleep, HRV, readiness) are dated by
    the morning they end, so last night's is today's record. Zeros are days
    without a reading and count nowhere. A metric with nothing in the last 4
    weeks is left out.

    Each change is "better", "worse" or "flat" (under `TREND_FLAT`), or
    "up"/"down" for a metric with no better direction (max HR, weight).
    """
    out = []
    for label, unit, value, fmt, higher_is_better, overnight, fitness in TREND_METRICS:
        last_day = today if overnight else today - timedelta(days=1)
        rows = log.garmin_fitness if fitness else log.garmin_days
        by_date = {r.date: value(r) for r in rows if r.date <= last_day.isoformat()}
        month = _trend_period(by_date, last_day, 28, fmt, higher_is_better)
        if month is None:
            continue
        latest = by_date.get(last_day.isoformat()) or 0
        out.append(
            {
                "label": label,
                "unit": unit,
                "yesterday": fmt(latest) if latest else "",
                "week": _trend_period(by_date, last_day, 7, fmt, higher_is_better),
                "month": month,
            }
        )
    return out


def _trend_mean(by_date: dict[str, float], end: date, length: int) -> float | None:
    """The mean of the non-zero readings in the `length` days ending `end`."""
    start = (end - timedelta(days=length - 1)).isoformat()
    values = [v for when, v in by_date.items() if start <= when <= end.isoformat() and v > 0]
    return statistics.fmean(values) if values else None


def _trend_period(
    by_date: dict[str, float],
    last_day: date,
    length: int,
    fmt: Callable[[float], str],
    higher_is_better: bool | None,
) -> dict[str, Any] | None:
    """The `length` days ending `last_day` against the `length` days before."""
    current = _trend_mean(by_date, last_day, length)
    if current is None:
        return None
    previous = _trend_mean(by_date, last_day - timedelta(days=length), length)
    trend = {"value": fmt(current), "change": "", "arrow": "", "pct": ""}
    if not previous:
        return trend
    ratio = (current - previous) / previous
    if abs(ratio) < TREND_FLAT:
        trend["change"] = "flat"
        return trend
    if higher_is_better is None:
        trend["change"] = "up" if ratio > 0 else "down"
    else:
        trend["change"] = "better" if (ratio > 0) == higher_is_better else "worse"
    trend["arrow"] = "▲" if ratio > 0 else "▼"
    trend["pct"] = f"{abs(ratio):.0%}"
    return trend


def _short_date(iso_date: str) -> str:
    """ "26 Sep" from an ISO date, or "" if it doesn't parse."""
    try:
        return datetime.strptime(iso_date, "%Y-%m-%d").strftime("%d %b")
    except ValueError:
        return ""


def _pace_label(seconds_per_km: int) -> str:
    """ "4:32 /km" from a per-km pace in seconds, or "" if there isn't one."""
    if seconds_per_km <= 0:
        return ""
    return f"{seconds_per_km // 60}:{seconds_per_km % 60:02d} /km"


# --- Garmin sync: a cut-down browser for the last 90 days of synced data -----


@router.get("/garmin", response_class=HTMLResponse, include_in_schema=False)
def garmin_list(request: Request, view: str = "", activity_type: str = "") -> Any:
    """The sync button and the raw activity list.

    The day-by-day view moved to Fitness & recovery (/fitness/days); an old
    `?view=days` link lands there. Any other `view` is ignored.

    `activity_type` narrows the activities list to one Garmin activity type
    (`running`, `cycling`, ...); the options offered come from the *full*
    list, not the filtered one, so picking "running" does not make every
    other type disappear from the chip row too.
    """
    if view == "days":
        return RedirectResponse("/fitness/days", status_code=status.HTTP_303_SEE_OTHER)
    log, _etag = store.load()
    activities = sorted(log.garmin_activities, key=lambda a: a.date, reverse=True)
    activity_types = sorted({a.activity_type for a in activities if a.activity_type})
    if activity_type:
        activities = [a for a in activities if a.activity_type == activity_type]
    return templates.TemplateResponse(
        request,
        "garmin.html",
        {
            "activities": activities,
            "activity_types": activity_types,
            "selected_type": activity_type,
            "synced_at": _format_synced_at(log.garmin_synced_at),
            "age": log.age_on(_today()),
        },
    )


def _format_synced_at(raw: str) -> str:
    """ "24 Sep 2026, 14:32 UTC" from the stored ISO timestamp, or "" before any sync.

    Formatted here rather than in the template so a change of format is one
    line, not a `.replace()` chain wherever it's shown.
    """
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return ""
    return parsed.strftime("%-d %b %Y, %H:%M UTC")


@router.post("/garmin/sync", include_in_schema=False)
def sync_garmin_now() -> Any:
    """Same generation the scheduled job runs, triggered from the page instead.

    Blocks on the Garmin API calls rather than handing off to a background
    job — same trade-off as the insight button: a person clicking once, not a
    timer, so the wait is worth seeing the result immediately.
    """
    from ..garmin import GARMIN_RETENTION_DAYS, sync_garmin

    try:
        activities, days, fitness, birth_date = sync_garmin()
    except Exception as exc:
        logger.warning("manual garmin sync failed", exc_info=True)
        raise GarminSyncFailed(
            "could not reach Garmin — the credentials may need refreshing, or Garmin's "
            "own service may be down. Try again shortly."
        ) from exc

    keep_since = (_today() - timedelta(days=GARMIN_RETENTION_DAYS)).isoformat()
    synced_at = datetime.now(UTC).isoformat(timespec="seconds")
    try:
        store.update(
            lambda current: current.with_garmin_sync(
                activities, days, keep_since, synced_at, fitness, birth_date
            )
        )
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the sync was not saved") from exc
    return RedirectResponse("/garmin", status_code=status.HTTP_303_SEE_OTHER)


# --- helpers -----------------------------------------------------------------


def _next_day(log: Any, block: Block) -> str:
    """Whichever day was not done last. Alternates, which is what twice a week means."""
    keys = sorted(block.days)
    if not keys:
        return ""
    for session in sorted(log.sessions, key=lambda s: s.date, reverse=True):
        if session.day in keys:
            return keys[(keys.index(session.day) + 1) % len(keys)]
    return keys[0]


def _known_exercise_names(log: Any) -> list[str]:
    """Every exercise name on record: prescribed by any block, or ever logged.

    Spans every block rather than just the current one, so a name retired by
    a rotation is still offered — the point is catching a near-duplicate of
    something performed months ago, which is exactly when it is easiest to
    forget the exact wording used last time.
    """
    names = {ex.name for b in log.blocks for d in b.days.values() for ex in d.exercises}
    names.update(e.exercise for s in log.sessions for e in s.entries)
    return sorted(names)


def _seconds(value: Any) -> int:
    """A finisher's time, as seconds. 0 means nothing was entered.

    Accepts what a phone keyboard makes easy mid-session: `90`, `1:30`, `2m`,
    `1m30`. A bare number is seconds, because the sheet's Rest column already
    trained the habit of writing seconds. Anything unparseable is 0 as well, and
    `_entry` refuses that when something was typed.
    """
    raw = str(value or "").strip().lower()
    if not raw:
        return 0
    if ":" in raw:
        minutes, _, rest = raw.partition(":")
        parts = [minutes, rest]
    elif "m" in raw:
        minutes, _, rest = raw.partition("m")
        parts = [minutes, rest.rstrip("s")]
    else:
        return max(0, int(m.group()) if (m := re.search(r"\d+", raw)) else 0)
    try:
        return max(0, int(parts[0] or 0) * 60 + int(parts[1] or 0))
    except ValueError:
        return 0


def _chosen_range(form: Any, key: str, index: int, exercise: Exercise) -> tuple[int, int]:
    """The rep range typed into the block form, or the outgoing one.

    A blank, a zero or a word falls back per field rather than for the pair, so
    raising only the top of 8-10 to 8-12 does not need both boxes retyped. A
    range entered backwards is read as a transposition rather than rejected:
    refusing the whole rotation over `12-10` would be worse than reading it the
    only way it can be meant.
    """

    def typed(field: str, fallback: int) -> int:
        value = _int(form.get(f"{field}_{key}_{index}"))
        # `min` on the input is advice, not a guarantee: anything can be posted.
        return value if value is not None and value > 0 else fallback

    low = typed("rep_low", exercise.rep_low)
    high = typed("rep_high", exercise.rep_high)
    if high < low:
        low, high = high, low
    return low, high


def _int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> float | None:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None
