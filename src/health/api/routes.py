"""Every page. POST handlers redirect, so a reload can't log a session twice."""

from __future__ import annotations

import json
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
from urllib.parse import quote, unquote

from appkit import csrf, googlesignin, microsoftsignin
from appkit import manifest as app_manifest
from appkit.googlesignin import Refusal
from fastapi import APIRouter, Form, Query, Request, Response, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .. import store
from ..model import (
    DIET_KINDS,
    GARMIN_ZONE_COUNT,
    LOOSE_DAYS,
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
    exercise_key,
    merged_spellings,
)
from ..progression import next_suggestion, suggest
from ..settings import on_standby, settings
from . import deps

logger = logging.getLogger(__name__)


def _loggable(value: object) -> str:
    """A request-supplied value without line breaks, so it can't forge a log line."""
    return str(value).replace("\r", "").replace("\n", "")


PACKAGE_DIR = pathlib.Path(__file__).resolve().parent.parent
TEMPLATE_DIR = PACKAGE_DIR / "templates"
STATIC_DIR = PACKAGE_DIR / "static"

templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
templates.env.globals["csrf_token"] = csrf.token
templates.env.globals["app_version"] = lambda: os.environ.get("IMAGE_TAG", "").strip()


def _label(slot: str) -> str:
    """A slot as a heading names it: only the first letter is raised, so "ABs" stays."""
    return slot[:1].upper() + slot[1:]


templates.env.filters["muscle"] = _label

public = APIRouter()
router = APIRouter()

# Days with no block prescription, logged by hand at any time.
RECENT_SESSIONS = 8


class ConflictResponse(Exception):
    """Raised when a write lost its race twice. Handled in main.create_app."""


class InvalidInput(Exception):
    """A posted value that would record something wrong: a 422 with the message."""


class CardRefused(Exception):
    """A session-page form that can't be saved as filled in; `fields` are the boxes to fix."""

    def __init__(self, message: str, *fields: str) -> None:
        super().__init__(message)
        self.fields = fields


# The name of an exercise just removed, for the page the removal leads to. A cookie
# because a link can't set it, as it could a name in the address.
REMOVED_COOKIE = "health_removed"
# Before `removed=` in the address when there was nothing left to remove.
ALREADY = "already=1&"

# Ceilings that catch a typo, not judgements of what is realistic.
MAX_REPS = 100
MAX_LOAD_KG = 500.0

MAX_EXTRA_SETS = 20


def _set(reps: int, weight: float) -> SetLog:
    """A set from posted numbers, refusing nan and inf, which `_float` accepts."""
    if not 0 <= reps <= MAX_REPS:
        raise InvalidInput(f"Reps must be between 0 and {MAX_REPS}. Nothing was saved.")
    if not math.isfinite(weight) or not 0 <= weight <= MAX_LOAD_KG:
        raise InvalidInput(f"Load must be between 0 and {MAX_LOAD_KG:g} kg. Nothing was saved.")
    return SetLog(reps=reps, weight=weight)


def _height(value: Any) -> str | None:
    """A rope height of 0 or more as a number box can show it, or None.

    A box blanks what Python reads but HTML doesn't, such as `+3` or `1_000`.
    """
    number = _float(value)
    if number is None or not math.isfinite(number) or number < 0:
        return None
    return f"{number:.12g}"


def _height_box(stored: str) -> dict[str, str]:
    """The box's value, and any stored words it can't hold."""
    number = _height(stored)
    return {"height": number or "", "height_words": "" if number else stored}


def _session_date(value: Any) -> str:
    """The posted session date as YYYY-MM-DD; today when none was posted."""
    raw = str(value or "").strip()
    if not raw:
        return _today().isoformat()
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError as exc:
        raise InvalidInput("That date isn't a date (YYYY-MM-DD). Nothing was saved.") from exc


class GarminSyncFailed(Exception):
    """A manual Garmin sync failed: shown as a message, where the CLI job lets it raise."""


class ChatFailed(Exception):
    """The model call behind `/chat` failed: a 502 with a message, not a stack trace."""


class UnavailableOnStandby(Exception):
    """Something that needs Google or Garmin, asked of the standby: a 503 with the message."""


CHAT_UNAVAILABLE = "Chat isn't available while health is running on its backup site."
INSIGHT_UNAVAILABLE = "A new insight isn't available while health is running on its backup site."
GARMIN_UNAVAILABLE = (
    "Syncing from Garmin isn't available while health is running on its backup site."
)


def _if_standby(unavailable: str) -> str:
    """What a page says in place of a form that needs Google, or empty to show the form."""
    return unavailable if on_standby() else ""


def _refuse_on_standby(unavailable: str) -> None:
    if on_standby():
        raise UnavailableOnStandby(unavailable)


def _today() -> date:
    return datetime.now(UTC).date()


# --- login -------------------------------------------------------------------


def _csrf_refusal(request: Request) -> str:
    """Why the login form was refused. No cookie at all means the browser won't keep one."""
    if request.cookies.get(csrf.COOKIE_NAME):
        return "That form had expired. Try again."
    return "Signing in needs cookies, over https or on localhost."


REFUSALS = {
    Refusal.CANCELLED: "Signing in with {provider} was cancelled.",
    Refusal.EXPIRED: "That sign-in expired. Try again.",
    Refusal.NOT_ALLOWED: "That {provider} account isn't allowed here.",
    Refusal.FAILED: "Signing in with {provider} didn't work. Try again, or use the passcode.",
}


def _login_page(request: Request, error: str = "", code: int = 200) -> HTMLResponse:
    # Absolute: the cloud's own address answers too, but the callback comes back to this one
    # and needs the cookie the start sets.
    provider, sign_in = deps.offered()
    url = f"{settings().public_origin}/login/{provider.lower()}" if sign_in.available() else ""
    return templates.TemplateResponse(
        request,
        "login.html",
        {"error": error, "provider": provider, "provider_url": url},
        status_code=code,
    )


@public.get("/login", response_class=HTMLResponse, include_in_schema=False)
def login_form(request: Request) -> Any:
    return _login_page(request)


@public.post("/login", include_in_schema=False)
def login(
    request: Request, passcode: str = Form(default=""), csrf_token: str = Form(default="")
) -> Any:
    # Before the passcode, so a forged post can't even try one.
    if not csrf.valid(request, csrf_token):
        return _login_page(request, _csrf_refusal(request), status.HTTP_403_FORBIDDEN)
    if not deps.check_passcode(passcode):
        # Wrong and unconfigured passcodes get the same message.
        return _login_page(request, "That passcode isn't right.", status.HTTP_401_UNAUTHORIZED)

    response = RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        deps.COOKIE_NAME,
        deps.issue(),
        max_age=settings().cookie_max_age_seconds,
        httponly=True,
        samesite="lax",
        # Free behind TLS termination, and stops a leak if plain HTTP ever appears.
        secure=True,
    )
    return response


@public.get("/login/google", include_in_schema=False)
def google_start() -> Any:
    return deps.google.start()


@public.get(googlesignin.CALLBACK_PATH, include_in_schema=False)
def google_callback(request: Request) -> Any:
    return deps.google.finish(request, to="/", refused=_refused(request, "Google"))


@public.get("/login/microsoft", include_in_schema=False)
def microsoft_start() -> Any:
    return deps.microsoft.start()


@public.get(microsoftsignin.CALLBACK_PATH, include_in_schema=False)
def microsoft_callback(request: Request) -> Any:
    return deps.microsoft.finish(request, to="/", refused=_refused(request, "Microsoft"))


def _refused(request: Request, provider: str) -> Callable[[Refusal], Response]:
    def page(why: Refusal) -> Response:
        said = REFUSALS[why].format(provider=provider)
        return _login_page(request, said, status.HTTP_403_FORBIDDEN)

    return page


# PNG: Android Chrome builds the installed app from a raster icon.
ICON_DIR = PACKAGE_DIR / "icons"
PNG_BYTES = {name: (ICON_DIR / name).read_bytes() for name, _, _ in app_manifest.PNG_ICONS}
ICON_HEADERS = {"Cache-Control": "public, max-age=604800"}


@public.get("/icons/{name}", include_in_schema=False)
def png_icon(name: str) -> Response:
    """A home-screen icon. Public, as the install starts on the login page."""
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
    """The manifest that lets the phone install this to the home screen."""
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
    log, _generation = store.load()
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
            "days": sorted(block.days.items(), key=lambda item: (item[0] != next_day, item[0])),
            "loose_days": LOOSE_DAYS,
        },
    )


@router.get("/sessions", response_class=HTMLResponse, include_in_schema=False)
def recent_sessions(request: Request) -> Any:
    log, _generation = store.load()
    if log.current_block is None and not log.sessions:
        return templates.TemplateResponse(request, "empty.html", {})
    recent = tuple(reversed(sorted(log.sessions, key=lambda s: s.date)))[:RECENT_SESSIONS]
    block = log.current_block
    more = block and any(s.block == block.id for s in log.sessions if s not in recent)
    return _removal_page(
        request,
        "sessions.html",
        {
            "rest": _session_back(block)[0] if block and more else "",
            # Oldest first then reversed, so same-date sessions keep log order.
            "recent": tuple(
                (
                    session,
                    log.day_label(session),
                    _in_slot_order(log, (e.slot for e in session.entries)),
                )
                for session in recent
            ),
        },
    )


def _sessions_before(log: Log, session: Session) -> tuple[Session, ...]:
    """Every session logged before `session`, newest first."""
    ordered = sorted(log.sessions, key=lambda s: s.date)
    # By identity: two sessions can be equal field for field.
    position = next(i for i, s in enumerate(ordered) if s is session)
    return tuple(reversed(ordered[:position]))


def _vs_last_time(before: Iterable[Session], entry: Entry) -> tuple[str, str] | None:
    """↑, = or ↓ and a label, for `entry`'s top set against the last time it was trained."""
    top = entry.top_set
    if top is None:
        return None
    key = exercise_key(entry.exercise)
    for earlier in before:
        found = next(
            (e for e in merged_spellings(earlier.entries) if exercise_key(e.exercise) == key),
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


@router.get("/sessions/view", response_class=HTMLResponse, include_in_schema=False)
def session_view(
    request: Request, when: str = Query("", alias="date"), day: str = "", block: str = ""
) -> Any:
    log, _generation = store.load()
    found = log.session_on(when, day)
    before = _sessions_before(log, found) if found else ()
    from_block = log.block(block) if block else None
    return _removal_page(
        request,
        "session_view.html",
        {
            "session": found,
            "date": when,
            "back": _session_back(from_block),
            "from_block": from_block.id if from_block else "",
            "day_label": log.day_label(found) if found else day,
            "entries": tuple(
                (entry, entry.top_set, _vs_last_time(before, entry))
                for entry in merged_spellings(found.entries)
            )
            if found
            else (),
        },
        status_code=status.HTTP_200_OK if found else status.HTTP_404_NOT_FOUND,
    )


@router.post("/sessions/remove", include_in_schema=False)
async def remove_from_session(request: Request) -> Any:
    """Take one line of `/sessions/view` out of the log, every spelling it merged."""
    form = await request.form()
    when, day, block_id = (str(form.get(field) or "") for field in ("date", "day", "block"))
    name = _posted_name(form)

    def spellings(log: Log) -> list[str]:
        shown = log.session_on(when, day)
        entries = shown.entries if shown else ()
        return [e.exercise for e in entries if exercise_key(e.exercise) == exercise_key(name)]

    log, _generation = store.load()
    updated = _update_removing(
        lambda current: current.without_entry(when, day, *spellings(current))
    )

    names = spellings(log)
    left = updated.session_on(when, day)
    from_block = updated.block(block_id)
    if left:
        target = f"/sessions/view?date={quote(left.date, safe='')}&day={quote(left.day, safe='')}"
        if from_block:
            target += f"&block={quote(from_block.id, safe='')}"
    else:
        target, _label = _session_back(from_block)
    response = RedirectResponse(
        f"{target}{'&' if '?' in target else '?'}{'' if names else ALREADY}removed=1",
        status_code=status.HTTP_303_SEE_OTHER,
    )
    # The last spelling is the one the merged line shows.
    _name_removed(response, names[-1] if names else "")
    return response


def _session_back(from_block: Block | None) -> tuple[str, str]:
    """Where a past session was opened from, and what to call it."""
    if from_block is None:
        return "/sessions", "Recent sessions"
    return f"/blocks/view?id={quote(from_block.id, safe='')}", from_block.name or from_block.id


def _posted_name(form: Any) -> str:
    # A browser posts a line break as CRLF, whatever the page held.
    return str(form.get("exercise") or "").replace("\r\n", "\n")


def _update_removing(change: Callable[[Log], Log]) -> Log:
    try:
        return store.update(change)
    except store.ConflictError as exc:
        raise ConflictResponse(
            "the log was changed elsewhere; the exercise was not removed"
        ) from exc


def _name_removed(response: Response, logged: str) -> None:
    """Tell the next page what went, as the log spelled it, never the posted text."""
    if logged:
        response.set_cookie(
            REMOVED_COOKIE,
            quote(logged, safe=""),
            max_age=60,
            httponly=True,
            samesite="lax",
            secure=True,
        )


def _removal_page(
    request: Request, name: str, context: dict[str, Any], status_code: int = status.HTTP_200_OK
) -> Any:
    """A page a removal can lead to, which says once what was removed."""
    removed = request.cookies.get(REMOVED_COOKIE, "")
    own = request.url.remove_query_params(["removed", "already"])
    said = "removed" in request.query_params
    response = templates.TemplateResponse(
        request,
        name,
        {
            "removed": unquote(removed),
            "already": "already" in request.query_params,
            # So that a reload doesn't say it again.
            "form_url": f"{own.path}{'?' if own.query else ''}{own.query}" if said else "",
            **context,
        },
        status_code=status_code,
        # Or Back after a save shows the stale page from the browser's cache.
        headers={"Cache-Control": "no-store"},
    )
    if removed:
        response.delete_cookie(REMOVED_COOKIE)
    return response


@router.get("/session/{day}", response_class=HTMLResponse, include_in_schema=False)
def session_form(request: Request, day: str) -> Any:
    log, _generation = store.load()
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
    """The session form, as of `today`; `refused` is a turned-down save to show again."""
    # Not today's own session, or a save would re-suggest against the set just typed.
    history = log.excluding(today, day)
    started = log.session_on(today, day)

    prescribed = block.days[day].exercises if day in block.days else ()
    cards: list[dict[str, Any]] = []
    for index, exercise in enumerate(prescribed):
        suggestion, previous = next_suggestion(history, block.id, exercise)
        last_entry, last_date = previous if previous else (None, "")
        cards.append(
            {
                "index": index,
                "exercise": exercise,
                "suggestion": suggestion,
                "last": last_entry,
                "last_date": last_date,
                # Shown as values, so re-saving is an edit, not a fresh guess.
                "recorded": _recorded(started, exercise.name),
                "note": log.exercise_notes.get(exercise.name, ""),
                **_height_box(log.cable_heights.get(exercise.name, "")),
                "refused": None,
                "typed": {},
            }
        )
    add: dict[str, Any] = {"refused": None, "typed": {}}
    if refused is not None:
        at, reason, form = refused
        typed = {name: str(value) for name, value in form.items()}
        (add if at is None else cards[at]).update(refused=reason, typed=typed)
    add["rows"] = 1 + max(
        (
            n
            for n in range(MAX_EXTRA_SETS)
            if add["typed"].get(f"reps_{n}") or add["typed"].get(f"weight_{n}")
        ),
        default=0,
    )

    prescribed_names = {exercise.name for exercise in prescribed}
    extras = [e for e in (started.entries if started else ()) if e.exercise not in prescribed_names]

    joined = request.query_params.get("joined")

    return _removal_page(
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
            # Reversed, so of two spellings the first counts, as `logged_at` finds it.
            "known": json.dumps({exercise_key(e.exercise): len(e.sets) for e in reversed(extras)}),
            # The page's own script tidies its address.
            "form_url": "",
            "joined": next(
                (e.exercise for n, e in enumerate(started.entries) if str(n) == joined), ""
            )
            if started
            else "",
            "today": today,
            "done": sum(1 for c in cards if c["recorded"]),
            "slots": log.slots,
            "known_exercises": _known_exercise_names(log),
            "max_extra_sets": MAX_EXTRA_SETS,
        },
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT if refused else status.HTTP_200_OK,
    )


@router.post("/session/{day}/extra", include_in_schema=False)
async def log_extra_exercise(request: Request, day: str) -> Any:
    """Log an exercise the block does not prescribe for `day`.

    Registered before `/session/{day}/{index}`: a non-int index fails
    validation, not routing, so this route would otherwise 422.
    """
    log, _generation = store.load()
    block = log.current_block
    known = _known_day(block, day)
    if block is None or known is None:
        return RedirectResponse("/strength", status_code=status.HTTP_303_SEE_OTHER)
    day = known

    form = await request.form()
    name = str(form.get("name") or "").strip()
    slot = str(form.get("slot") or "").strip()
    when = _session_date(form.get("date"))
    if form.get(f"reps_{MAX_EXTRA_SETS}") is not None:
        # Refused, not cut short: the redirect clears the draft on the phone.
        raise InvalidInput(f"At most {MAX_EXTRA_SETS} sets at once. Nothing was saved.")
    sets = []
    no_reps = []
    for position in range(MAX_EXTRA_SETS):
        reps = _int(form.get(f"reps_{position}"))
        if not reps:
            if _float(form.get(f"weight_{position}")) is not None:
                no_reps.append(position)
            continue
        # Weight is optional here: a blank weight is bodyweight.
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
    key = exercise_key(name)
    prescribed = block.days[day].exercises if day in block.days else ()
    planned = next((e.name for e in prescribed if exercise_key(e.name) == key), None)
    if planned and not refusal:
        # Its card has no boxes for extra sets, so its next Update would drop them.
        refusal = CardRefused(
            f"{planned} is in today's plan, so log it on its own card above.", "name"
        )
    if refusal:
        return _session_page(request, log, block, day, when, (None, refusal, form))

    entry = Entry(
        slot=slot, exercise=name, sets=tuple(sets), note=str(form.get("note") or "").strip()
    )

    def logged_at(session: Session | None) -> int | None:
        entries = session.entries if session else ()
        return next((n for n, e in enumerate(entries) if exercise_key(e.exercise) == key), None)

    earlier = log.session_on(when, day)
    at = logged_at(earlier)
    seen = len(earlier.entries[at].sets) if earlier is not None and at is not None else 0
    # The form can be sent twice when the first reply was lost, so its own count is
    # older. Never the higher one: some may have been removed since.
    seen = min(seen, _sets_known(form.get("known"), key, seen))

    def apply(current: Log) -> Log:
        session = current.session_on(when, day)
        at = logged_at(session)
        added = entry
        if session is not None and at is not None:
            before = session.entries[at]
            landed = any(
                before.sets[n : n + len(sets)] == entry.sets for n in range(seen, len(before.sets))
            )
            if landed and entry.note in before.note:
                return current
            if not landed and len(before.sets) + len(sets) > MAX_EXTRA_SETS:
                raise CardRefused(
                    f"{before.exercise} already has {len(before.sets)} sets today, "
                    f"and {MAX_EXTRA_SETS} is the most.",
                    "reps_0",
                )
            added = replace(
                before,
                sets=before.sets if landed else (*before.sets, *sets),
                note="; ".join(note for note in (before.note, entry.note) if note),
            )
        return current.with_entry(when, block.id, day, added).ensuring_slot(added.slot)

    try:
        updated = store.update(apply)
    except CardRefused as exc:
        return _session_page(request, log, block, day, when, (None, exc, form))
    except store.ConflictError as exc:
        raise ConflictResponse(
            f"the log was changed elsewhere while {name} was being saved; it was not recorded"
        ) from exc

    logger.info(
        "recorded extra exercise %s on %s day %s", _loggable(name), _loggable(when), _loggable(day)
    )
    session = updated.session_on(when, day)
    at = logged_at(session)
    joined = session is not None and at is not None and len(session.entries[at].sets) > len(sets)
    return RedirectResponse(
        f"/session/{day}?added=1{f'&joined={at}' if joined else ''}#add",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/session/{day}/remove", include_in_schema=False)
async def remove_exercise(request: Request, day: str) -> Any:
    """Take one exercise out of the session shown; its note and rope height stay."""
    log, _generation = store.load()
    block = log.current_block
    known = _known_day(block, day)
    if block is None or known is None:
        return RedirectResponse("/strength", status_code=status.HTTP_303_SEE_OTHER)
    day = known

    form = await request.form()
    name = _posted_name(form)
    when = _session_date(form.get("date"))
    gone = _recorded(log.session_on(when, day), name)
    already = "" if gone else ALREADY
    _update_removing(lambda current: current.without_entry(when, day, name))

    prescribed = block.days[day].exercises if day in block.days else ()
    index = next((i for i, e in enumerate(prescribed) if e.name == name), None)
    if index is None:
        response = RedirectResponse(
            f"/session/{day}?{already}removed=extra#removed",
            status_code=status.HTTP_303_SEE_OTHER,
        )
        _name_removed(response, gone.exercise if gone else "")
        return response
    return _back(day, index, f"{already}removed")


@router.post("/session/{day}/{index}", include_in_schema=False)
async def log_exercise(request: Request, day: str, index: int) -> Any:
    """Bank one exercise into today's session, so a lost tab costs only that one."""
    log, _generation = store.load()
    block = log.current_block
    if block is None or day not in block.days:
        return RedirectResponse("/strength", status_code=status.HTTP_303_SEE_OTHER)

    exercises = block.days[day].exercises
    if not 0 <= index < len(exercises):
        return RedirectResponse(f"/session/{day}", status_code=status.HTTP_303_SEE_OTHER)

    exercise = exercises[index]
    form = await request.form()
    when = _session_date(form.get("date"))
    # These boxes are always posted, so blank clears; absent from a card without one.
    note = form.get(f"note_{index}")
    height = form.get(f"height_{index}")
    kept_height = log.cable_heights.get(exercise.name, "")
    # The number box can't show words, so its blank mustn't erase them.
    if not str(height or "").strip() and kept_height and _height(kept_height) is None:
        height = None
    try:
        if str(height or "").strip():
            height = _height(height)
            if height is None:
                raise CardRefused(
                    "the rope height has to be a number, 0 or more.", f"height_{index}"
                )
        changed = any(
            typed is not None and str(typed).strip() != kept
            for typed, kept in (
                (note, log.exercise_notes.get(exercise.name, "")),
                (height, _height(kept_height) or kept_height),
            )
        )
        recorded = _recorded(log.session_on(when, day), exercise.name)
        entry = _entry(exercise, index, form, recorded)
        # A tick with no sets has nowhere to be kept, so it isn't quietly dropped.
        if entry is None and (recorded or form.get(f"struggled_{index}") or not changed):
            # A zero-rep entry would drag every later suggestion down.
            first = f"reps_{index}_0" if exercise.tracked else f"seconds_{index}"
            if recorded:
                reason = "use Remove to take this out."
            elif exercise.tracked:
                reason = "no set has any reps."
            else:
                reason = "enter a time or tick Done."
            raise CardRefused(reason, first)
    except CardRefused as exc:
        # Re-rendered, not redirected, so what was typed comes back on its own date.
        return _session_page(request, log, block, day, when, (index, exc, form))

    def apply(current: Log) -> Log:
        if entry is not None:
            current = current.with_entry(when, block.id, day, entry)
        if note is not None:
            current = current.with_exercise_note(exercise.name, str(note))
        if height is not None:
            current = current.with_cable_height(exercise.name, str(height))
        return current

    try:
        store.update(apply)
    except store.ConflictError as exc:
        raise ConflictResponse(
            f"the log was changed elsewhere while {exercise.name} was being saved; "
            "it was not recorded"
        ) from exc

    if entry is None:
        return _back(day, index, "noted")
    logger.info("recorded %s on %s day %s", exercise.name, _loggable(when), _loggable(day))
    return _back(day, index, "saved")


def _sets_known(posted: Any, key: str, default: int) -> int:
    """How many sets of an exercise the add form's page showed, or `default` if unreadable."""
    try:
        counts = json.loads(str(posted))
    except (ValueError, RecursionError):
        return default
    count = counts.get(key, 0) if isinstance(counts, dict) else default
    return count if isinstance(count, int) and count >= 0 else default


def _known_day(block: Block | None, day: str) -> str | None:
    """The day as the block spells it, so no redirect carries a posted value."""
    return next((d for d in (*block.days, *LOOSE_DAYS) if d == day), None) if block else None


def _back(day: str, index: int, outcome: str) -> RedirectResponse:
    """Back to the session at the card just submitted, so the phone needn't scroll."""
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

    An empty set wasn't performed; a half-filled one is refused. The timed
    finisher counts on its time alone.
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
    return Entry(
        slot=exercise.slot,
        exercise=exercise.name,
        sets=tuple(sets),
        struggled=bool(form.get(f"struggled_{index}")),
    )


# Old history-by-slot links, which may be bookmarked.
@router.get("/history", include_in_schema=False)
@router.get("/history/{path_slot:path}", include_in_schema=False)
def history(path_slot: str = "", slot: str = "") -> RedirectResponse:
    chosen = (path_slot or slot).strip()
    target = f"/exercises?slot={quote(chosen, safe='')}" if chosen else "/exercises"
    return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)


def _best(rows: tuple[tuple[str, SetLog], ...]) -> int:
    """Where, in newest-first `rows`, an exercise's best top set was first reached."""
    tops = [(top.weight, top.reps) for _day, top in rows]
    best = max(tops)
    return len(tops) - 1 - tops[::-1].index(best)


def _by_exercise[T](rows: Iterable[tuple[str, T]]) -> tuple[tuple[str, tuple[T, ...]], ...]:
    """(exercise, row) pairs as each exercise's rows together, last trained first."""
    names: dict[str, str] = {}
    grouped: dict[str, list[T]] = {}
    for exercise, row in rows:
        key = exercise_key(exercise)
        names.setdefault(key, exercise.strip())
        grouped.setdefault(key, []).append(row)
    return tuple((names[key], tuple(found)) for key, found in grouped.items())


def _every_exercise(log: Log) -> tuple[tuple[str, tuple[tuple[str, Entry], ...]], ...]:
    """Every exercise ever logged, as (name, (date, entry) newest first)."""
    # Oldest first then reversed, keeping same-date log order for `_best`.
    rows = [
        (entry.exercise, (session.date, entry))
        for session in sorted(log.sessions, key=lambda s: s.date)
        for entry in merged_spellings(session.entries)
    ]
    return tuple((name, found) for name, found in _by_exercise(reversed(rows)) if name)


def _a_to_z(name: str) -> str:
    """Where `name` sorts A to Z, accents and case aside."""
    letters = unicodedata.normalize("NFKD", name)
    return "".join(c for c in letters if not unicodedata.combining(c)).casefold()


def _muscles(log: Log) -> tuple[tuple[str, frozenset[str]], ...]:
    """Every slot with a named exercise in it, as (slot, exercise keys), in slot order."""
    trained: dict[str, set[str]] = {}
    typed: list[str] = []
    for session in sorted(log.sessions, key=lambda s: s.date, reverse=True):
        for entry in session.entries:
            slot, name = exercise_key(entry.slot), exercise_key(entry.exercise)
            if slot and name:
                trained.setdefault(slot, set()).add(name)
                typed.append(entry.slot)
    return tuple(
        (slot, frozenset(trained[exercise_key(slot)])) for slot in _in_slot_order(log, typed)
    )


def _in_slot_order(log: Log, typed: Iterable[str]) -> tuple[str, ...]:
    """`typed` slots, once each, in the log's slot order, then the rest A to Z."""
    tracked = {exercise_key(slot): slot.strip() for slot in reversed(log.slots)}
    order = {key: index for index, key in reversed(list(enumerate(map(exercise_key, log.slots))))}
    named: dict[str, str] = {}
    for slot in typed:
        if key := exercise_key(slot):
            named.setdefault(key, tracked.get(key, slot.strip()))
    return tuple(
        named[key]
        for key in sorted(named, key=lambda key: (order.get(key, len(order)), _a_to_z(named[key])))
    )


def _muscle(log: Log, slot: str) -> tuple[str, frozenset[str]] | None:
    """`slot`'s (name, exercise keys), however it was typed, or None."""
    key = exercise_key(slot)
    return next((found for found in _muscles(log) if exercise_key(found[0]) == key), None)


def _sort_head(
    base: str, column: str, *, active: bool, descending: bool, first: str
) -> dict[str, str]:
    """A sortable header for `_sort_th.html`: the first tap sorts `first`, the next flips it."""
    flipped = "asc" if descending else "desc"
    return {
        "href": f"{base}&sort={column}&dir={flipped if active else first}",
        "aria": ("descending" if descending else "ascending") if active else "",
        "arrow": ("↓" if descending else "↑") if active else "",
    }


# `?all=` rather than a reserved slot name, which a typed slot could collide with.
@router.get("/exercises", response_class=HTMLResponse, include_in_schema=False)
def exercises(
    request: Request,
    slot: str = "",
    every: str = Query("", alias="all"),
    sort: str = "",
    direction: str = Query("", alias="dir"),
) -> Any:
    log, _generation = store.load()
    slot = slot.strip()
    if not slot and not every:
        return templates.TemplateResponse(
            request,
            "exercises.html",
            {
                "muscles": tuple(name for name, _ in _muscles(log)),
                # Not `muscles`: a blank-slot exercise has no tile, but All lists it.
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
                status_code=status.HTTP_404_NOT_FOUND,
            )
        muscle_name, keys = muscle
        listed = [found for found in listed if exercise_key(found[0]) in keys]
        query = f"&slot={quote(muscle_name, safe='')}"
    else:
        muscle_name, query = None, "&all=1"
    muscles = _muscles(log)
    table = [
        (
            name,
            ", ".join(_label(found) for found, keys in muscles if exercise_key(name) in keys),
            rows[0][0],
            len(rows),
        )
        for name, rows in listed
    ]
    sort_keys: dict[str, Callable[[tuple[str, str, str, int]], Any]] = {
        "name": lambda row: _a_to_z(row[0]),
        "date": lambda row: row[2],
    }
    if muscle_name is None:
        sort_keys["muscle"] = lambda row: _a_to_z(row[1])
    sort = sort.strip().lower()
    sort = sort if sort in sort_keys else "name"
    direction = direction.strip().lower()
    descending = direction != "asc" if sort == "date" else direction == "desc"
    # Already A to Z, and a stable sort keeps it so among ties.
    table.sort(key=sort_keys[sort], reverse=descending)
    base = f"/exercises?{query.removeprefix('&')}"
    return templates.TemplateResponse(
        request,
        "exercise_list.html",
        {
            "muscle": muscle_name,
            "exercises": tuple(table),
            "heads": {
                column: _sort_head(
                    base,
                    column,
                    active=column == sort,
                    descending=descending,
                    first="desc" if column == "date" else "asc",
                )
                for column in sort_keys
            },
            "query": query,
        },
    )


# A query parameter: in a path `/` splits a name and `..` resolves away.
_HISTORY_SORTS = ("date", "weight")


@router.get("/exercise", response_class=HTMLResponse, include_in_schema=False)
def exercise_history(
    request: Request,
    name: str = "",
    slot: str = "",
    every: str = Query("", alias="all"),
    sort: str = "",
    direction: str = Query("", alias="dir"),
) -> Any:
    log, _generation = store.load()
    muscle = _muscle(log, slot) if slot.strip() else None
    if muscle is not None:
        back = (f"/exercises?slot={quote(muscle[0], safe='')}", _label(muscle[0]))
    elif every:
        back = ("/exercises?all=1", "All exercises")
    else:
        back = ("/exercises", "Exercise history")
    key = exercise_key(name)
    name, found = next(
        ((shown, rows) for shown, rows in _every_exercise(log) if exercise_key(shown) == key),
        (name, ()),
    )
    with_sets = tuple((day, entry, top) for day, entry in found if (top := entry.top_set))
    loaded = tuple((day, top) for day, _entry, top in with_sets)
    untracked = tuple((day, entry) for day, entry in found if entry.top_set is None)
    sort = sort.strip().lower()
    sort = sort if sort in _HISTORY_SORTS else "date"
    descending = direction.strip().lower() != "asc"
    best = _best(loaded) if loaded else None
    order = sorted(
        range(len(loaded)),
        key=(lambda i: (loaded[i][1].weight, loaded[i][1].reps, -i))
        if sort == "weight"
        else (lambda i: -i),
        reverse=descending,
    )
    if sort == "date":
        untracked = untracked[:: 1 if descending else -1]
    base = f"/exercise?name={quote(name, safe='')}"
    if slot.strip():
        base += f"&slot={quote(slot, safe='')}"
    if every:
        base += f"&all={quote(every, safe='')}"

    def head(column: str) -> dict[str, str]:
        return _sort_head(base, column, active=sort == column, descending=descending, first="desc")

    return templates.TemplateResponse(
        request,
        "exercise.html",
        {
            "name": name,
            "rows": tuple(loaded[i] for i in order),
            "struggled": tuple(with_sets[i][1].struggled for i in order),
            "best": order.index(best) if best is not None else None,
            "untracked": untracked,
            "heads": {"date": head("date"), "weight": head("weight")},
            "back": back,
            "chart": _e1rm_chart(
                [
                    {"date": day, "slot": entry.slot, "e1rm": e1rm}
                    for day, entry in reversed(found)
                    if (e1rm := _best_e1rm(entry))
                ],
                period="latest",
            ),
        },
        status_code=status.HTTP_200_OK if found else status.HTTP_404_NOT_FOUND,
    )


# --- blocks ------------------------------------------------------------------


@router.get("/blocks", response_class=HTMLResponse, include_in_schema=False)
def previous_blocks(request: Request) -> Any:
    log, _generation = store.load()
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
    """The last day `block` ran: the day before the next one started."""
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


@router.get("/blocks/view", response_class=HTMLResponse, include_in_schema=False)
def block_view(request: Request, block_id: str = Query("", alias="id")) -> Any:
    log, _generation = store.load()
    found = log.block(block_id)
    trained = {exercise_key(name) for name, _rows in _every_exercise(log)}
    sessions = (
        tuple(reversed(sorted(log.within_block(found.id).sessions, key=lambda s: s.date)))
        if found
        else ()
    )
    return _removal_page(
        request,
        "block_view.html",
        {
            "block": found,
            "ended": _block_ended(log, found) if found else "",
            "back": ("/sessions", "Recent sessions")
            if found and found == log.current_block
            else ("/blocks", "Previous blocks"),
            "logged": {
                exercise.name
                for day in found.days.values()
                for exercise in day.exercises
                if exercise_key(exercise.name) in trained
            }
            if found
            else set(),
            "sessions": tuple((session, log.day_label(session)) for session in sessions),
        },
        status_code=status.HTTP_200_OK if found else status.HTTP_404_NOT_FOUND,
    )


@router.get("/block", response_class=HTMLResponse, include_in_schema=False)
def block_form(request: Request) -> Any:
    log, _generation = store.load()
    block = log.current_block
    if block is None:
        return templates.TemplateResponse(request, "empty.html", {})
    return _block_page(request, block)


def _block_page(request: Request, block: Block, refused: str = "", form: Any = None) -> Any:
    """The new block form from `block`, with a refused save's reason and form."""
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
    """Start a new block, carrying the slot structure and prescriptions forward."""
    log, _generation = store.load()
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
                    # Per-set targets were written for one range, so not carried over.
                    rep_targets=(
                        exercise.rep_targets
                        if (rep_low, rep_high) == (exercise.rep_low, exercise.rep_high)
                        else ()
                    ),
                    rest_seconds=exercise.rest_seconds,
                    increment=exercise.increment,
                    # A changed movement starts from what gets logged; an unchanged
                    # one has real history to progress from.
                    seed_weight=None,
                    cable=_cable_choice(previous, exercise, chosen or exercise.name),
                )
            )
        days[key] = Day(label=day.label, exercises=tuple(exercises))

    block = Block(id=started, name=name, started=started, weeks=previous.weeks, days=days)

    def add(current: Log) -> Log:
        same_id = current.block(block.id)
        if same_id == block:
            return current
        latest = current.current_block
        if latest is not None and started <= latest.started:
            # It would never become the current one.
            raise BlockDateRefused(
                f"a new block has to start after {latest.name or 'the current one'}, "
                f"which started on {latest.started}."
            )
        if same_id is not None:
            # `with_block` would put it in that one's place.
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
    log, _generation = store.load()
    block = log.current_block
    if block is None:
        return templates.TemplateResponse(request, "empty.html", {})
    return templates.TemplateResponse(request, "block_edit.html", {"block": block})


@router.post("/block/edit", include_in_schema=False)
async def edit_block(request: Request) -> Any:
    """Change the current block in place: same id, same days, same exercises in order.

    The id stays the original start date, which every session references. A
    blank or nonsensical field keeps its current value.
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
                days=_with_changed_ticks(form, block, days),
            )
        )

    try:
        store.update(apply_edit)
    except store.ConflictError as exc:
        raise ConflictResponse("the log was changed elsewhere; the block was not saved") from exc
    return RedirectResponse("/strength", status_code=status.HTTP_303_SEE_OTHER)


def _with_changed_ticks(form: Any, block: Block, days: dict[str, Day]) -> dict[str, Day]:
    """`days` with a changed Cable tick copied to that exercise's unchanged ones."""
    changed: dict[str, bool] = {}
    touched: set[tuple[str, int]] = set()
    for key, day in block.days.items():
        for index, shown in enumerate(day.exercises):
            ticked = form.get(f"cable_{key}_{index}")
            if ticked is not None and (ticked == "1") != shown.is_cable:
                changed[exercise_key(days[key].exercises[index].name)] = ticked == "1"
                touched.add((key, index))

    def with_tick(key: str, index: int, exercise: Exercise) -> Exercise:
        name = exercise_key(exercise.name)
        if exercise.tracked and name in changed and (key, index) not in touched:
            return replace(exercise, cable=changed[name])
        return exercise

    return {
        key: replace(
            day, exercises=tuple(with_tick(key, i, e) for i, e in enumerate(day.exercises))
        )
        for key, day in days.items()
    }


def _cable_choice(block: Block, exercise: Exercise, name: str) -> bool | None:
    """The Cable tick for `name`, now where `exercise` was in `block`.

    It follows the movement by name, never the position it is typed into.
    """
    wanted = exercise_key(name)
    if exercise_key(exercise.name) == wanted:
        return exercise.cable
    return next(
        (
            e.cable
            for day in block.days.values()
            for e in day.exercises
            if e.cable is not None and exercise_key(e.name) == wanted
        ),
        None,
    )


def _edited_exercise(form: Any, key: str, index: int, exercise: Exercise) -> Exercise:
    """One exercise as typed into the edit form, falling back per field."""
    name = str(form.get(f"name_{key}_{index}") or "").strip() or exercise.name
    if not exercise.tracked:
        return replace(exercise, name=name)

    rep_low, rep_high = _chosen_range(form, key, index, exercise)
    sets = _int(form.get(f"sets_{key}_{index}"))
    rest = _int(form.get(f"rest_{key}_{index}"))
    increment = _float(form.get(f"increment_{key}_{index}"))
    # Blank clears the starting weight: the box is prefilled, so emptying it is deliberate.
    typed_seed = str(form.get(f"seed_{key}_{index}") or "").strip()
    seed = _float(typed_seed) if typed_seed else None
    # What the box shows is what is stored, a renamed exercise's included.
    ticked = form.get(f"cable_{key}_{index}")
    return replace(
        exercise,
        name=name,
        sets=sets if sets is not None and 0 < sets <= 20 else exercise.sets,
        rep_low=rep_low,
        rep_high=rep_high,
        rep_targets=(
            exercise.rep_targets
            if (rep_low, rep_high) == (exercise.rep_low, exercise.rep_high)
            else ()
        ),
        rest_seconds=rest if rest is not None and rest >= 0 else exercise.rest_seconds,
        increment=increment if increment is not None and increment > 0 else exercise.increment,
        seed_weight=seed if seed is None or seed >= 0 else exercise.seed_weight,
        cable=exercise.cable if ticked is None else ticked == "1",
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
    """`item`'s add or edit form; `typed` is a save refused for a blank required box."""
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
    log, _generation = store.load()
    return templates.TemplateResponse(
        request,
        "achievements.html",
        {"achievements": sorted(log.achievements, key=lambda a: a.date, reverse=True)},
    )


@router.get("/achievements/new", response_class=HTMLResponse, include_in_schema=False)
def new_achievement_form(request: Request, title: str = "", when: str = "") -> Any:
    """`title` and `when` prefill the form, for the "log as an achievement" link."""
    prefilled = Achievement(id="", date=when or _today().isoformat(), title=title)
    return _item_form(request, "achievements", prefilled)


@router.get(
    "/achievements/{achievement_id}/edit", response_class=HTMLResponse, include_in_schema=False
)
def edit_achievement_form(request: Request, achievement_id: str) -> Any:
    log, _generation = store.load()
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
        log, _generation = store.load()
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
    log, _generation = store.load()
    return templates.TemplateResponse(
        request,
        "goals.html",
        {
            "active": sorted((g for g in log.goals if g.status == "active"), key=_goal_sort_key),
            "achieved": sorted((g for g in log.goals if g.status != "active"), key=_goal_sort_key),
        },
    )


def _goal_sort_key(goal: Goal) -> str:
    """Undated goals sort after every dated one."""
    return goal.target_date or "9999-12-31"


@router.get("/goals/new", response_class=HTMLResponse, include_in_schema=False)
def new_goal_form(request: Request) -> Any:
    return _item_form(request, "goals", Goal(id="", title=""))


@router.get("/goals/{goal_id}/edit", response_class=HTMLResponse, include_in_schema=False)
def edit_goal_form(request: Request, goal_id: str) -> Any:
    log, _generation = store.load()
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
    # Inside the retry-safe closure, so a conflict retries against the newer document.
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
        log, _generation = store.load()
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
    log, _generation = store.load()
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
    log, _generation = store.load()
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
        log, _generation = store.load()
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
    anything else is refused, not guessed at."""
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
    # Absent (not blank) leaves an edit's `since` as it was.
    if "since" in form:
        since = str(form.get("since") or "").strip()
        fields["since"] = _session_date(since) if since else ""
        if fields["since"] > _today().isoformat():
            raise InvalidInput("Since can't be in the future. Nothing was saved.")
    return fields


@router.get("/diet", response_class=HTMLResponse, include_in_schema=False)
def diet_page(request: Request) -> Any:
    """Food, then drinks, each most often first. Adding or editing has its own page."""
    log, _generation = store.load()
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
    log, _generation = store.load()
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
        log, _generation = store.load()
        return _item_form(request, "diet", _by_id(log.diet_items, item_id), fields)

    def apply_edit(current: Log) -> Log:
        existing = next((i for i in current.diet_items if i.id == item_id), None)
        if existing is None:
            return current
        edited = replace(existing, **fields)
        # A changed amount with the date left alone starts today, or the insight
        # would read it as a long habit. Not for a stopped item: that's a correction.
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
    log, _generation = store.load()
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
    """Latest date first, A to Z within a date: two sorts, as one reverse sort
    would run the names Z to A."""
    return sorted(sorted(medications, key=lambda m: m.name.lower()), key=when, reverse=True)


@router.get("/medications/new", response_class=HTMLResponse, include_in_schema=False)
def new_medication_form(request: Request) -> Any:
    today = _today().isoformat()
    return _item_form(request, "medications", Medication(id="", name="", started=today))


@router.get(
    "/medications/{medication_id}/edit", response_class=HTMLResponse, include_in_schema=False
)
def edit_medication_form(request: Request, medication_id: str) -> Any:
    log, _generation = store.load()
    return _item_form(request, "medications", _by_id(log.medications, medication_id))


def _medication_fields(form: Any) -> dict[str, str]:
    """What the add and edit forms share. `started` may be left blank."""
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
        log, _generation = store.load()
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


@router.get("/insights", include_in_schema=False)
def insights_index() -> Any:
    """Gone: an old bookmark lands on Home rather than a 404."""
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/running", response_class=HTMLResponse, include_in_schema=False)
def running_index(request: Request) -> Any:
    return templates.TemplateResponse(request, "running.html", {})


@router.get("/running/runs", response_class=HTMLResponse, include_in_schema=False)
def runs_list(request: Request) -> Any:
    """Every synced run, newest first, treadmill runs included."""
    log, _generation = store.load()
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


# Below this a run's distance is a GPS dropout.
RUN_MIN_DISTANCE_METERS = 100


def _run_card(run: GarminActivity) -> dict[str, Any]:
    """What a run's card shows; distance and pace only when Garmin recorded one."""
    measured = run.distance_meters >= RUN_MIN_DISTANCE_METERS
    km = run.distance_meters / 1000
    return {
        "date": run.date,
        "kind": "" if run.activity_type == "running" else run.activity_type.replace("_", " "),
        "km": f"{km:.1f}" if measured else "",
        # Half up, not round()'s half-to-even, and never 0 for a short run.
        "minutes": max(1, (run.duration_seconds + 30) // 60) if run.duration_seconds else 0,
        "pace": _pace_label(round(run.duration_seconds / km)) if measured else "",
        "avg_hr": run.avg_hr,
    }


@router.get("/fitness", response_class=HTMLResponse, include_in_schema=False)
def fitness_index(request: Request) -> Any:
    """Tiles, under last night's recovery card (hidden without a reading)."""
    log, _generation = store.load()
    return templates.TemplateResponse(
        request, "fitness.html", {"recovery": _recovery(log, _today())}
    )


@router.get("/fitness/days", response_class=HTMLResponse, include_in_schema=False)
def fitness_days(request: Request) -> Any:
    """Garmin's day-by-day summaries, read-only; /garmin?view=days redirects here."""
    log, _generation = store.load()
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
    log, _generation = store.load()
    return templates.TemplateResponse(
        request,
        "insights_ai.html",
        {
            "insights": sorted(log.insights, key=lambda i: i.generated_at, reverse=True),
            "unavailable": _if_standby(INSIGHT_UNAVAILABLE),
        },
    )


@router.post("/insights/ai", include_in_schema=False)
def generate_insight_now() -> Any:
    """The same generation the scheduled job runs, blocking on the Gemini call."""
    from ..insights import generate_insight

    _refuse_on_standby(INSIGHT_UNAVAILABLE)
    log, _generation = store.load()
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

    return templates.TemplateResponse(
        request,
        "chat.html",
        {"messages": chat.load(), "unavailable": _if_standby(CHAT_UNAVAILABLE)},
    )


@router.post("/chat", include_in_schema=False)
def chat_send(message: str = Form(default="")) -> Any:
    """Send one message and wait for the reply."""
    from .. import chat

    _refuse_on_standby(CHAT_UNAVAILABLE)
    text = message.strip()
    if not text:
        return RedirectResponse("/chat", status_code=status.HTTP_303_SEE_OTHER)

    log, _generation = store.load()
    try:
        exchange = chat.send(log, chat.load(), text)
    except Exception as exc:
        logger.exception("chat reply failed")
        raise ChatFailed(
            "could not get a reply from Gemini — your message was not saved. Try again shortly."
        ) from exc
    try:
        chat.append(exchange)
    except store.ConflictError as exc:
        raise ConflictResponse("the chat changed elsewhere; your message was not saved") from exc
    return RedirectResponse("/chat#latest", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/chat/clear", include_in_schema=False)
def chat_clear() -> Any:
    from .. import chat

    try:
        chat.clear()
    except store.ConflictError as exc:
        raise ConflictResponse("the chat changed elsewhere; it was not cleared") from exc
    return RedirectResponse("/chat", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/insights/hr-zones", response_class=HTMLResponse, include_in_schema=False)
def hr_zone_insights(request: Request) -> Any:
    log, _generation = store.load()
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

    Two rows per zone, HR then HRR. Zone 1 is left out: it is never
    accumulated, so it would only ever read 0.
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
    log, _generation = store.load()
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

    "This week" is the same Mon-Sun bucket as the chart's last bar, so they agree.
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
    """Distance and run count per calendar week (Mon-Sun), oldest first, 4 weeks back."""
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


# Each strength insight's own page under /insights/strength/<section>.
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
    log, _generation = store.load()
    return templates.TemplateResponse(
        request,
        "insights_strength.html",
        {**_strength_context(log, _today()), "sections": STRENGTH_SECTIONS},
    )


@router.get("/insights/strength/{section}", response_class=HTMLResponse, include_in_schema=False)
def strength_insight(request: Request, section: str, exercise: str = "") -> Any:
    if section not in STRENGTH_SECTIONS:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    log, _generation = store.load()
    context = _strength_context(log, _today())
    e1rm = context["e1rm"]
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
    """Estimated one-rep max by Epley: weight x (1 + reps/30). 0 for an unloaded set."""
    if set_log.weight <= 0 or set_log.reps <= 0:
        return 0.0
    return set_log.weight * (1 + set_log.reps / 30)


def _best_e1rm(entry: Any) -> float:
    return max((_e1rm(s) for s in entry.sets), default=0.0)


def _e1rm_by_exercise(log: Any, block: Any) -> dict[str, list[dict[str, Any]]]:
    """Each movement's best estimated 1RM per session in the current block, oldest first.

    By movement, not slot: one slot can hold different movements on different
    days, and a line through both would chart the gap as progress.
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
    """One movement's e1RM line. Ticks only at the ends, to fit a phone."""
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
    """Weekly volume (reps x weight, every set) for the last 4 calendar weeks."""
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
    """Sessions logged this block against what its days ask for, this week in full."""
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
    """Movements in the current block whose last outing fell short of the range."""
    if block is None:
        return []
    history = log.within_block(block.id)
    # One movement on both days is listed once, or the strength tile's count doubles.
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


PR_WINDOW_DAYS = 30


def _recent_prs(log: Any, today: date) -> list[dict[str, Any]]:
    """Sessions in the last `PR_WINDOW_DAYS` that beat a movement's best e1RM, newest first."""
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
    log, _generation = store.load()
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
            # Stamped with the sync day, so today's is complete.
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

    Not today, which a mid-morning sync has barely filled. Sleep is today's or
    nothing: Garmin dates a night by the morning it ends.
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
    """Acute over chronic training load, and the usual workload band for it."""
    if fitness is None or not fitness.acute_load or not fitness.chronic_load:
        return {"load_ratio": "", "load_level": ""}
    ratio = fitness.acute_load / fitness.chronic_load
    level = "Low" if ratio < 0.8 else "High" if ratio > 1.5 else "Optimal"
    return {"load_ratio": f"{ratio:.1f}", "load_level": level}


# Garmin's default weekly goal, and the WHO's guideline for adults.
INTENSITY_MINUTES_GOAL = 150


def _intensity_week(log: Any, today: date) -> dict[str, Any]:
    """Intensity minutes this calendar week (Mon-today) against the weekly goal."""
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


# Garmin's own wording, lower bound first. A zero is "no reading".
SLEEP_SCORE_BANDS = ((1, "Poor"), (60, "Fair"), (80, "Good"), (90, "Excellent"))
STRESS_BANDS = ((1, "Rest"), (26, "Low"), (51, "Medium"), (76, "High"))
# Garmin's starting goal, for days synced before `steps_goal` was kept.
DEFAULT_STEPS_GOAL = 10000


def _band(value: int, bands: tuple[tuple[int, str], ...]) -> str:
    return next((name for low, name in reversed(bands) if value >= low), "")


def _gauge_pct(value: float, full: float) -> int:
    """How much of a gauge's arc to fill: 0-100, a goal beaten still a full arc."""
    return max(0, min(100, round(100 * value / full))) if full else 0


CHART_WIDTH, CHART_HEIGHT = 320, 132
CHART_LEFT, CHART_RIGHT, CHART_TOP, CHART_BOTTOM = 36, 300, 12, 108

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

    Finished days only, so today's half-counted steps don't drag the line
    down; `overnight` values are dated by the morning they end, so today's
    counts. A zero is no reading: a gap, not a drop.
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

    Steps sit on a zero baseline; sleep doesn't, or its small moves would
    flatten to a straight line.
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
        # Every slot gets a label, gaps included, so a missing day reads as one.
        "ticks": [{"x": p["x"], "label": p["tick"]} for p in points],
        "grid": grid,
    }


def _ticks(low: float, high: float, min_step: float = 0) -> tuple[float, float, float]:
    """A clean axis around `low`..`high`: (bottom, top, step), about three steps.

    `min_step` stops a narrow range ticking at odd values, such as 7.25h of sleep.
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


# The recovery card's baseline window, and the readings it needs to mean anything.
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
    peak against your own normal: the mean plus or minus one standard
    deviation (at least 1) of the previous `RECOVERY_BASELINE_DAYS` days.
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
    averages against the 7 days and 4 weeks before them."""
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
    """The sync button and the raw activity list; `?view=days` moved to /fitness/days.

    The type filter's options come from the full list, so picking one doesn't hide the rest.
    """
    if view == "days":
        return RedirectResponse("/fitness/days", status_code=status.HTTP_303_SEE_OTHER)
    log, _generation = store.load()
    activities = sorted(log.garmin_activities, key=lambda a: a.date, reverse=True)
    activity_types = sorted({a.activity_type for a in activities if a.activity_type})
    if activity_type:
        activities = [a for a in activities if a.activity_type == activity_type]
    return templates.TemplateResponse(
        request,
        "garmin.html",
        {
            "unavailable": _if_standby(GARMIN_UNAVAILABLE),
            "activities": activities,
            "activity_types": activity_types,
            "selected_type": activity_type,
            "synced_at": _format_synced_at(log.garmin_synced_at),
            "age": log.age_on(_today()),
        },
    )


def _format_synced_at(raw: str) -> str:
    """ "24 Sep 2026, 14:32 UTC" from the stored ISO timestamp, or "" before any sync."""
    if not raw:
        return ""
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return ""
    return parsed.strftime("%-d %b %Y, %H:%M UTC")


@router.post("/garmin/sync", include_in_schema=False)
def sync_garmin_now() -> Any:
    """The same sync the scheduled job runs, blocking on the Garmin API calls."""
    from ..garmin import GARMIN_RETENTION_DAYS, sync_garmin

    _refuse_on_standby(GARMIN_UNAVAILABLE)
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
    """Every exercise name on record, any block, so a retired name is still offered."""
    names = {ex.name for b in log.blocks for d in b.days.values() for ex in d.exercises}
    names.update(e.exercise for s in log.sessions for e in s.entries)
    return sorted(names)


def _seconds(value: Any) -> int:
    """A finisher's time as seconds: `90`, `1:30`, `2m` or `1m30`. 0 means none or unparseable."""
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
    """The rep range typed into the block form, or the outgoing one, per field.

    A range entered backwards is read as a transposition rather than refused.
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
