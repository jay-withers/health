"""The HTTP surface: the gate, the probes, and logging a session end to end."""

from __future__ import annotations

import html
import io
import re
import urllib.error
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from typing import Any
from urllib.parse import urlparse

import pytest
from appkit import csrf
from fastapi.testclient import TestClient
from hypothesis import example, given
from hypothesis import strategies as st

from health import chat, store
from health import settings as settings_module
from health.api.main import create_app
from health.api.routes import (
    MAX_EXTRA_SETS,
    RECENT_SESSIONS,
    _chosen_range,
    _fitness_chart,
    _hours_label,
    _hours_tick,
    _recovery,
    _run_card,
    _steps_label,
    _steps_tick,
    _ticks,
    _trends,
)
from health.model import Block, Day, Entry, Exercise, Log, SetLog

from .factories import (
    block,
    diet,
    entry,
    exercise,
    garmin_activity,
    garmin_day,
    garmin_fitness,
    insight,
    session,
)


def login_data(client: TestClient, passcode: str) -> dict[str, str]:
    """What the login form posts: the passcode and the page's CSRF token."""
    return {"passcode": passcode, "csrf_token": csrf.token_in(client.get("/login").text)}


@pytest.fixture
def client():
    # https: the session cookie is `Secure`, and httpx never sends it back over
    # http. Entered, so starlette runs the lifespan.
    with TestClient(create_app(), base_url="https://testserver", follow_redirects=False) as entered:
        yield entered


@pytest.fixture
def seeded():
    store.save(
        Log(
            blocks=(
                block(
                    "2026-09-01",
                    exercise(slot="chest", name="Cable Flyes", seed_weight=7.5),
                    exercise(slot="finisher", name="Sled Push", sets=0, rep_low=0, rep_high=0),
                ),
            )
        )
    )


def login(client: TestClient) -> None:
    response = client.post("/login", data=login_data(client, "test-passcode"))
    assert response.status_code == 303


def test_healthz_does_not_touch_storage(client, monkeypatch):
    """Liveness must not depend on the bucket."""
    monkeypatch.setattr(store, "load", lambda: (_ for _ in ()).throw(RuntimeError("bucket down")))
    assert client.get("/healthz").status_code == 200


def test_healthz_reports_the_deployed_image_tag(client, monkeypatch):
    """`make smoke` reads this to prove the new revision is the one serving."""
    monkeypatch.setenv("IMAGE_TAG", "v1.2.3")
    assert client.get("/healthz").json()["version"] == "v1.2.3"


# Cloud Run's front end may answer a public path ending in `z` itself.


def test_the_session_cookie_is_named_for_the_app(client):
    login(client)
    assert client.cookies.get("health_session")


def test_health_answers_as_healthz_does_without_signing_in_or_reading_storage(client, monkeypatch):
    monkeypatch.setenv("IMAGE_TAG", "v1.2.3")
    monkeypatch.setattr(store, "load", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == client.get("/healthz").json()
    assert response.json()["version"] == "v1.2.3"


def test_ready_reports_storage_without_signing_in(client, monkeypatch):
    assert client.get("/ready").json() == {"status": "ok", "storage": True}
    monkeypatch.setattr(store, "load", lambda: (_ for _ in ()).throw(RuntimeError("down")))
    assert client.get("/ready").status_code == 503


def test_a_signed_in_page_shows_the_release_beside_the_name(client, monkeypatch):
    monkeypatch.setenv("IMAGE_TAG", "v1.2.3")
    assert client.post("/login", data=login_data(client, "test-passcode")).status_code == 303
    page = client.get("/")
    assert page.status_code == 200
    assert '<span class="version">v1.2.3</span>' in page.text


def test_the_sign_in_page_never_shows_the_release(client, monkeypatch):
    """The release is for someone with the passcode, not for whoever asks."""
    monkeypatch.setenv("IMAGE_TAG", "v1.2.3")
    page = client.get("/login")
    assert page.status_code == 200
    assert "v1.2.3" not in page.text


@pytest.mark.parametrize("tag", [None, "", "  "])
def test_no_release_is_shown_when_none_is_deployed(client, monkeypatch, tag):
    """A local `make run` has no IMAGE_TAG; it shows nothing rather than a blank tag."""
    if tag is None:
        monkeypatch.delenv("IMAGE_TAG", raising=False)
    else:
        monkeypatch.setenv("IMAGE_TAG", tag)
    assert client.post("/login", data=login_data(client, "test-passcode")).status_code == 303
    page = client.get("/")
    assert page.status_code == 200  # the signed-in page, not a redirect to /login
    assert 'class="version"' not in page.text


def test_readyz_does_touch_storage(client, monkeypatch):
    monkeypatch.setattr(store, "load", lambda: (_ for _ in ()).throw(RuntimeError("bucket down")))
    assert client.get("/readyz").status_code == 503


def test_the_gate_is_closed_by_default(client):
    response = client.get("/")
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_a_wrong_passcode_is_refused(client):
    assert client.post("/login", data=login_data(client, "wrong")).status_code == 401


def test_a_login_without_the_csrf_token_is_refused_even_with_the_passcode(client):
    client.get("/login")
    response = client.post("/login", data={"passcode": "test-passcode"}, follow_redirects=False)
    assert response.status_code == 403
    assert "expired" in response.text
    # The re-render carries a token that works, so a retry signs in.
    retry = {"passcode": "test-passcode", "csrf_token": csrf.token_in(response.text)}
    assert client.post("/login", data=retry, follow_redirects=False).status_code == 303


def test_a_browser_that_keeps_no_cookie_is_told_cookies_are_needed(client):
    token = csrf.token_in(client.get("/login").text)
    client.cookies.clear()
    data = {"passcode": "test-passcode", "csrf_token": token}
    response = client.post("/login", data=data, follow_redirects=False)
    assert response.status_code == 403
    assert "needs cookies" in response.text


def test_a_cross_site_post_is_refused(client):
    response = client.post(
        "/login",
        data=login_data(client, "test-passcode"),
        headers={"Sec-Fetch-Site": "cross-site"},
        follow_redirects=False,
    )
    assert response.status_code == 403
    assert "content-security-policy" in response.headers


@pytest.mark.parametrize("passcode", ["bench-100\u00a3", "\u2696\ufe0f-day"])
def test_a_passcode_outside_ascii_is_compared_rather_than_crashing(monkeypatch, passcode):
    """A non-ASCII passcode is compared rather than 500ing every login."""
    monkeypatch.setenv("APP_PASSCODE", passcode)
    settings_module.secret.cache_clear()
    settings_module.settings.cache_clear()

    with TestClient(create_app(), base_url="https://testserver", follow_redirects=False) as client:
        assert client.post("/login", data=login_data(client, "wrong")).status_code == 401
        assert client.post("/login", data=login_data(client, passcode)).status_code == 303


def test_a_missing_passcode_fails_at_start_up_not_at_first_login(monkeypatch):
    """A replica that can't read its passcode fails to start, not at the first login."""
    monkeypatch.delenv("APP_PASSCODE", raising=False)
    settings_module.secret.cache_clear()
    settings_module.settings.cache_clear()

    with pytest.raises(RuntimeError, match="APP-PASSCODE"):  # noqa: SIM117
        with TestClient(create_app(), base_url="https://testserver"):
            pass


def test_the_right_passcode_opens_it(client, seeded):
    login(client)
    assert client.get("/").status_code == 200


def test_the_login_page_itself_is_not_gated(client):
    assert client.get("/login").status_code == 200


def test_the_manifest_is_not_gated(client):
    """The phone fetches it before any cookie exists, or the install is not offered."""
    response = client.get("/manifest.json")
    assert response.status_code == 200
    assert response.json()["display"] == "standalone"


def test_the_manifest_names_android_icons(client):
    """With no icon Android Chrome does not offer to install at all; it wants a
    raster one of at least 192px and a separate maskable one for the launcher."""
    icons = client.get("/manifest.json").json()["icons"]
    assert {(i["sizes"], i["purpose"]) for i in icons} == {
        ("192x192", "any"),
        ("512x512", "any"),
        ("512x512", "maskable"),
    }
    assert all(i["type"] == "image/png" for i in icons)


def test_the_icons_are_not_gated(client):
    for icon in client.get("/manifest.json").json()["icons"]:
        response = client.get(icon["src"])
        assert response.status_code == 200, icon["src"]
        assert response.headers["content-type"] == "image/png"
        assert response.content.startswith(b"\x89PNG")


def test_an_unknown_icon_is_a_404(client):
    assert client.get("/icons/nope.png").status_code == 404


def test_the_manifest_starts_at_the_home_page(client):
    """Opening the installed app lands on the home page, not one section of it.
    `id` stays `/` so the change updates the installed app rather than forking it."""
    manifest = client.get("/manifest.json").json()
    assert manifest["start_url"] == "/"
    assert manifest["id"] == "/"


def test_home_links_to_every_section(client, seeded):
    """Insights split into the sections they read: no Insights tile, and
    Running, Fitness & recovery and the weekly summary each get their own."""
    login(client)
    assert _tiles(client.get("/").text) == [
        ("/strength", "Strength Training"),
        ("/running", "Running"),
        ("/fitness", "Fitness &amp; recovery"),
        ("/insights/ai", "Weekly summary"),
        ("/achievements", "Achievements"),
        ("/goals", "Goals"),
        ("/conditions", "Injuries &amp; Conditions"),
        ("/diet", "Diet"),
        ("/medications", "Medication"),
        ("/garmin", "Garmin"),
        ("/chat", "Chat"),
    ]


def test_logging_a_session_records_only_what_was_filled_in(client, seeded):
    """Two saves, one session."""
    login(client)
    response = client.post(
        "/session/A/0",
        data={
            "date": "2026-09-15",
            "reps_0_0": "12",
            "weight_0_0": "7.5",
            "reps_0_1": "12",
            "weight_0_1": "7.5",
            # Third set left blank: stopping at two of three is ordinary, and it
            # must not be recorded as a set of zero.
            "reps_0_2": "",
            "weight_0_2": "",
        },
    )
    assert response.status_code == 303
    client.post("/session/A/1", data={"date": "2026-09-15", "done_1": "1"})

    log, _ = store.load()
    assert len(log.sessions) == 1
    entries = log.sessions[0].entries
    assert len(entries[0].sets) == 2
    assert entries[1].exercise == "Sled Push"
    assert entries[1].sets == ()


def test_an_exercise_with_nothing_in_it_is_not_recorded(client, seeded):
    """A blank exercise records nothing, and starts no session."""
    login(client)
    response = client.post("/session/A/0", data={"date": "2026-09-15"})
    assert response.status_code == 422
    card = _card(response.text, "Cable Flyes")
    assert "Nothing was saved: no set has any reps." in card
    assert store.load()[0].sessions == ()


@pytest.mark.parametrize("weight", ["", "  ", "heavy"])
def test_a_set_with_reps_but_no_weight_is_refused_with_everything_still_typed(
    client, seeded, weight
):
    """Regression: the set was dropped and the card said "saved"."""
    login(client)
    before = store.load_raw(store.BLOB_NAME)
    response = client.post(
        "/session/A/0",
        data={
            "date": "2026-09-15",
            "reps_0_0": "12",
            "weight_0_0": "7.25",
            "reps_0_1": "11",
            "weight_0_1": weight,
            "note_0": "seat on 4",
        },
    )
    assert response.status_code == 422
    assert store.load_raw(store.BLOB_NAME) == before

    card = _card(response.text, "Cable Flyes")
    assert "Nothing was saved: set 2 has reps but no weight. Enter 0 for bodyweight." in card
    assert _box(card, "reps_0_0")["value"] == "12"
    assert _box(card, "weight_0_0")["value"] == "7.25"
    assert _box(card, "reps_0_1")["value"] == "11"
    assert _box(card, "note_0")["value"] == "seat on 4"
    # The box to fill in is marked, and focused without the page's script.
    assert _box(card, "weight_0_1")["aria-invalid"] == "true"
    assert "autofocus" in _box(card, "weight_0_1")
    assert "aria-invalid" not in _box(card, "weight_0_0")
    # Only the card that was saved complains.
    assert "Nothing was saved" not in _card(response.text, "Sled Push")


@pytest.mark.parametrize(("second", "named"), [("7.5", "1 and 3"), ("", "1, 2 and 3")])
def test_every_set_missing_its_weight_is_named(client, seeded, second, named):
    login(client)
    response = client.post(
        "/session/A/0",
        data={"reps_0_0": "12", "reps_0_1": "11", "weight_0_1": second, "reps_0_2": "10"},
    )
    card = _card(response.text, "Cable Flyes")
    assert f"sets {named} have reps but no weight" in card
    assert card.count(" autofocus") == 1


def test_a_refused_edit_keeps_what_was_saved_and_shows_what_was_typed(client, seeded):
    login(client)
    when = date.today().isoformat()
    client.post("/session/A/0", data={"date": when, "reps_0_0": "11", "weight_0_0": "8"})
    response = client.post(
        "/session/A/0", data={"date": when, "reps_0_0": "12", "weight_0_0": "", "note_0": "x"}
    )
    assert response.status_code == 422
    log, _ = store.load()
    assert log.sessions[0].entries[0].sets == (SetLog(reps=11, weight=8.0),)
    assert log.exercise_notes == {}

    card = _card(response.text, "Cable Flyes")
    # What is saved goes along, so the page still knows this is an unsaved edit.
    assert _box(card, "reps_0_0")["value"] == "12"
    assert _box(card, "reps_0_0")["data-saved"] == "11"
    assert _box(card, "weight_0_0")["value"] == ""
    assert _box(card, "weight_0_0")["data-saved"] == "8"


def test_a_refused_save_from_a_page_without_the_note_box_keeps_the_note(client, seeded):
    """Shown blank, the next save would clear it."""
    login(client)
    client.post("/session/A/0", data={"note_0": "seat on 4"})
    response = client.post("/session/A/0", data={"reps_0_0": "12"})
    assert _box(_card(response.text, "Cable Flyes"), "note_0")["value"] == "seat on 4"


def test_a_refused_save_stays_on_the_date_it_was_for(client, seeded):
    """A page opened before midnight must not move its sets to the next day."""
    login(client)
    response = client.post("/session/A/0", data={"date": "2026-09-15", "reps_0_0": "12"})
    assert _box(_card(response.text, "Cable Flyes"), "date")["value"] == "2026-09-15"


@pytest.mark.parametrize("reps", ["", "0"])
def test_a_set_with_no_reps_needs_no_weight(client, seeded, reps):
    login(client)
    response = client.post(
        "/session/A/0",
        data={"reps_0_0": "12", "weight_0_0": "7.5", "reps_0_1": reps, "weight_0_1": ""},
    )
    assert response.status_code == 303
    assert len(store.load()[0].sessions[0].entries[0].sets) == 1


@pytest.mark.parametrize("reps", ["", "0"])
def test_a_set_with_a_weight_but_no_reps_is_refused(client, seeded, reps):
    """Regression: the set was dropped and the card said "saved"."""
    login(client)
    before = store.load_raw(store.BLOB_NAME)
    response = client.post(
        "/session/A/0",
        data={"reps_0_0": "12", "weight_0_0": "7.5", "reps_0_1": reps, "weight_0_1": "7.5"},
    )
    assert response.status_code == 422
    assert store.load_raw(store.BLOB_NAME) == before
    card = _card(response.text, "Cable Flyes")
    assert "Nothing was saved: set 2 has a weight but no reps." in card
    assert "autofocus" in _box(card, "reps_0_1")


def test_both_kinds_of_half_filled_set_are_named_together(client, seeded):
    login(client)
    response = client.post("/session/A/0", data={"reps_0_0": "12", "weight_0_1": "7.5"})
    assert (
        "set 2 has a weight but no reps; set 1 has reps but no weight. Enter 0 for bodyweight."
        in _card(response.text, "Cable Flyes")
    )


@pytest.mark.parametrize(("weight", "removed"), [("8", True), ("9", False)])
def test_clearing_only_the_reps_of_a_recorded_set_removes_it(client, seeded, weight, removed):
    login(client)
    when = date.today().isoformat()
    sets = {"reps_0_0": "12", "weight_0_0": "7.5", "reps_0_1": "11", "weight_0_1": "8"}
    client.post("/session/A/0", data={"date": when, **sets})
    response = client.post(
        "/session/A/0", data={"date": when, **sets, "reps_0_1": "", "weight_0_1": weight}
    )
    assert response.status_code == (303 if removed else 422)
    assert len(store.load()[0].sessions[0].entries[0].sets) == (1 if removed else 2)


def test_the_session_page_is_never_served_stale(client, seeded):
    """Regression: Back after a save showed the page from before it."""
    login(client)
    assert client.get("/session/A").headers["cache-control"] == "no-store"


def test_a_weight_of_zero_is_bodyweight(client, seeded):
    login(client)
    response = client.post("/session/A/0", data={"reps_0_0": "12", "weight_0_0": "0"})
    assert response.status_code == 303
    assert store.load()[0].sessions[0].entries[0].sets == (SetLog(reps=12, weight=0.0),)


def test_a_quarter_kilo_weight_is_taken_and_shown_unrounded(client, seeded):
    """Regression: the boxes stepped by 0.5kg, so a browser refused 24.25."""
    login(client)
    when = date.today().isoformat()
    page = client.get("/session/A").text
    assert _box(page, "weight_0_0")["step"] == "0.25"
    assert _box(page, "weight_0")["step"] == "0.25"

    client.post("/session/A/0", data={"date": when, "reps_0_0": "12", "weight_0_0": "124.25"})
    assert store.load()[0].sessions[0].entries[0].sets == (SetLog(reps=12, weight=124.25),)
    assert _box(client.get("/session/A").text, "weight_0_0")["value"] == "124.25"


def test_a_note_saved_with_the_sets_shows_on_the_card_next_time(client, seeded):
    login(client)
    client.post(
        "/session/A/0",
        data={"reps_0_0": "12", "weight_0_0": "7.5", "note_0": "seat on 4"},
    )

    assert store.load()[0].exercise_notes == {"Cable Flyes": "seat on 4"}
    card = _card(client.get("/session/A").text, "Cable Flyes")
    assert re.search(r'name="note_0"\s+value="seat on 4"', card)


def test_the_next_note_overwrites_the_last_and_blank_clears_it(client, seeded):
    login(client)
    client.post("/session/A/0", data={"reps_0_0": "12", "weight_0_0": "7.5", "note_0": "seat on 4"})
    client.post("/session/A/0", data={"reps_0_0": "12", "weight_0_0": "10", "note_0": "seat on 5"})
    assert store.load()[0].exercise_notes == {"Cable Flyes": "seat on 5"}

    client.post("/session/A/0", data={"reps_0_0": "12", "weight_0_0": "10", "note_0": ""})
    assert store.load()[0].exercise_notes == {}


def test_a_note_can_be_saved_before_any_sets(client, seeded):
    """A reminder written first must not start a session that has nothing in it."""
    login(client)
    response = client.post("/session/A/0", data={"note_0": "try the blue handle"})

    assert "noted=0" in response.headers["location"]
    log, _ = store.load()
    assert log.exercise_notes == {"Cable Flyes": "try the blue handle"}
    assert log.sessions == ()


def test_saving_from_a_page_without_the_note_box_keeps_the_note(client, seeded):
    """A page loaded before this feature, still open on the phone, posts no note field."""
    login(client)
    client.post("/session/A/0", data={"note_0": "seat on 4"})
    client.post("/session/A/0", data={"reps_0_0": "12", "weight_0_0": "7.5"})
    assert store.load()[0].exercise_notes == {"Cable Flyes": "seat on 4"}


def test_the_finisher_takes_a_note_too(client, seeded):
    login(client)
    client.post("/session/A/1", data={"done_1": "1", "note_1": "heavier sled"})
    assert store.load()[0].exercise_notes == {"Sled Push": "heavier sled"}


def test_the_card_shows_the_rest_between_sets(client):
    store.save(Log(blocks=(block("2026-09-01", exercise(rest_seconds=90)),)))
    login(client)
    assert "90s rest" in _card(client.get("/session/A").text, "Cable Flyes")


def test_no_rest_set_shows_no_rest(client):
    store.save(Log(blocks=(block("2026-09-01", exercise(rest_seconds=0)),)))
    login(client)
    assert " rest<" not in _card(client.get("/session/A").text, "Cable Flyes")


def test_the_suggestion_moves_after_a_session(client, seeded):
    login(client)
    client.post(
        "/session/A/0",
        data={
            "date": "2026-09-15",
            "reps_0_0": "12",
            "weight_0_0": "7.5",
            "reps_0_1": "12",
            "weight_0_1": "7.5",
            "reps_0_2": "12",
            "weight_0_2": "7.5",
        },
    )
    # At the top of 10-12, so the suggestion goes up, but the placeholders stay
    # last time's, per set.
    card = _card(client.get("/session/A").text, "Cable Flyes")
    assert 'placeholder="7.5"' in card
    # Neither the raised weight (10) nor the bottom of the range (10 reps).
    assert 'placeholder="10"' not in card
    assert 'placeholder="12"' in card


def test_rotating_keeps_the_slot_and_the_history(client, seeded):
    """The single thing the spreadsheet could not do."""
    login(client)
    client.post(
        "/session/A/0",
        data={"date": "2026-09-15", "reps_0_0": "12", "weight_0_0": "7.5"},
    )
    assert (
        client.post(
            "/block",
            data={"name": "Block 4", "started": "2026-10-27", "name_A_0": "Incline DB Press"},
        ).status_code
        == 303
    )

    log, _ = store.load()
    assert log.current_block is not None
    assert log.current_block.days["A"].exercises[0].name == "Incline DB Press"
    # The prescription carried over; the seed weight deliberately did not.
    assert log.current_block.days["A"].exercises[0].rep_high == 12
    assert log.current_block.days["A"].exercises[0].seed_weight is None
    # And the old session is still there, under the same slot.
    assert [r[1] for r in log.history("chest")] == ["Cable Flyes"]


def test_the_block_form_offers_the_rep_range_of_every_tracked_movement(client, seeded):
    """The prescription is edited here or nowhere — there is no other screen for it."""
    login(client)
    page = client.get("/block").text
    assert 'name="rep_low_A_0" value="10"' in page
    assert 'name="rep_high_A_0" value="12"' in page
    # The finisher takes no load, so it is offered no range to type into.
    assert "rep_low_A_1" not in page


def test_rotating_takes_the_rep_range_from_the_form(client):
    store.save(Log(blocks=(block("2026-09-01", exercise(rep_targets=(10, 12, 12))),)))
    login(client)
    assert (
        client.post(
            "/block",
            data={
                "name": "Block 4",
                "started": "2026-10-27",
                # Only the top of the range retyped, and the pair transposed, to
                # cover both things the form is forgiving about.
                "rep_high_A_0": "8",
            },
        ).status_code
        == 303
    )

    log, _ = store.load()
    assert log.current_block is not None
    chest = log.current_block.days["A"].exercises[0]
    assert (chest.rep_low, chest.rep_high) == (8, 10)
    # Per-set targets belonged to the old range and did not follow it.
    assert chest.rep_targets == ()


def test_the_edit_form_offers_every_field_of_the_current_block(client, seeded):
    login(client)
    page = client.get("/block/edit").text
    assert 'name="name" value="Test block"' in page
    assert 'name="weeks" value="8"' in page
    assert re.search(r'name="sets_A_0"\s+value="3"', page)
    assert re.search(r'name="seed_A_0"\s+value="7.5"', page)
    # The finisher is offered its name and nothing else.
    assert 'name="name_A_1" value="Sled Push"' in page
    assert "sets_A_1" not in page


def test_the_strength_page_links_to_the_edit_form_which_leads_back(client, seeded):
    """Regression: Back and Cancel went to the form for starting a new block."""
    login(client)
    assert 'href="/block/edit"' in client.get("/strength").text
    page = client.get("/block/edit").text
    assert 'class="back" href="/strength"' in page
    assert 'href="/strength">Cancel' in page
    assert 'href="/block"' not in page


def test_starting_a_new_block_asks_first(client, seeded):
    login(client)
    page = client.get("/block").text
    assert "<title>New block" in page
    assert re.search(r'action="/block"\s+data-confirm="[^"]*Test block', page)
    # Every exercise's name box says which one it is, as on the edit form.
    assert _box(page, "name_A_0")["aria-label"] == "chest exercise"


@pytest.mark.parametrize("moved", [False, True])
def test_a_new_block_cannot_replace_one_from_the_same_date(client, seeded, moved):
    """Regression: a block's id is the date it was started on, so a second one
    that day silently took the first one's place, and its sessions. Moving the
    first one's start date leaves its id, and so the clash, where it was."""
    login(client)
    if moved:
        client.post("/block/edit", data={"started": "2026-08-30"})
    before = store.load()[0]
    typed = {"started": "2026-09-01", "name": "Winter", "name_A_0": "Dips", "rep_low_A_0": "5"}
    response = client.post("/block", data=typed)
    assert response.status_code == 422
    assert "Nothing was saved" in response.text
    for name, value in typed.items():
        assert _box(response.text, name)["value"] == value
    assert _box(response.text, "started")["aria-invalid"] == "true"
    assert store.load()[0] == before

    assert client.post("/block", data={**typed, "started": "2026-09-02"}).status_code == 303
    assert [b.id for b in store.load()[0].blocks] == ["2026-09-01", "2026-09-02"]


def test_a_new_block_sent_twice_is_saved_once(client, seeded):
    """Regression: the second was told nothing was saved, when the first was."""
    login(client)
    typed = {"started": "2026-10-01", "name": "Winter", "rep_low_A_0": "5", "rep_high_A_0": "8"}
    for _ in range(2):
        assert client.post("/block", data=typed).status_code == 303
    assert [b.id for b in store.load()[0].blocks] == ["2026-09-01", "2026-10-01"]


def test_a_new_block_must_start_after_the_others(client, seeded):
    """Regression: an earlier one was saved and never became the current one."""
    login(client)
    response = client.post("/block", data={"started": "2026-08-31", "name": "Winter"})
    assert response.status_code == 422
    assert "has to start after Test block, which started on 2026-09-01" in response.text
    assert len(store.load()[0].blocks) == 1


def test_a_refused_date_no_block_seems_to_have_is_explained(client, seeded):
    login(client)
    client.post("/block/edit", data={"started": "2026-08-30"})
    page = client.post("/block", data={"started": "2026-09-01"}).text
    assert "Test block first had the date 2026-09-01" in page


def test_stalled_says_when_nothing_is_logged_this_block(client, seeded):
    login(client)
    page = client.get("/insights/strength/stalled").text
    assert "Nothing logged this block yet" in page
    assert "reached its range" not in page


def test_a_new_block_cannot_share_a_moved_start_date(client, seeded):
    """Two blocks started on one date leave the older one current."""
    login(client)
    client.post("/block/edit", data={"started": "2026-09-05"})
    assert client.post("/block", data={"started": "2026-09-05"}).status_code == 422
    assert len(store.load()[0].blocks) == 1


def test_editing_a_block_changes_it_in_place(client, seeded):
    login(client)
    client.post("/session/A/0", data={"reps_0_0": "12", "weight_0_0": "7.5"})

    response = client.post(
        "/block/edit",
        data={
            "name": "Block 3, fixed",
            "started": "2026-09-02",
            "weeks": "10",
            "name_A_0": "Incline Cable Flyes",
            "sets_A_0": "4",
            "rep_low_A_0": "8",
            "rep_high_A_0": "10",
            "rest_A_0": "90",
            "increment_A_0": "1.25",
            "seed_A_0": "10",
            "name_A_1": "Farmer Carry",
        },
    )

    assert response.status_code == 303
    log, _ = store.load()
    assert len(log.blocks) == 1
    edited = log.current_block
    assert edited is not None
    # Same id, so the session logged against it still points at it.
    assert edited.id == "2026-09-01"
    assert (edited.name, edited.started, edited.weeks) == ("Block 3, fixed", "2026-09-02", 10)
    chest, finisher = edited.days["A"].exercises
    assert chest.name == "Incline Cable Flyes"
    assert (chest.sets, chest.rep_low, chest.rep_high) == (4, 8, 10)
    assert (chest.rest_seconds, chest.increment, chest.seed_weight) == (90, 1.25, 10.0)
    assert finisher.name == "Farmer Carry"
    assert not finisher.tracked
    # What was lifted is untouched.
    assert [r[1] for r in log.history("chest")] == ["Cable Flyes"]
    assert log.sessions[0].block == "2026-09-01"


def test_blank_or_nonsense_edit_fields_keep_the_current_values(client, seeded):
    login(client)
    client.post(
        "/block/edit",
        data={
            "name": "",
            "started": "not a date",
            "weeks": "0",
            "name_A_0": " ",
            "sets_A_0": "lots",
            "rest_A_0": "-5",
            "increment_A_0": "0",
            "seed_A_0": "7.5",
        },
    )

    log, _ = store.load()
    edited = log.current_block
    assert edited is not None
    assert (edited.name, edited.started, edited.weeks) == ("Test block", "2026-09-01", 8)
    chest = edited.days["A"].exercises[0]
    assert (chest.name, chest.sets, chest.rest_seconds, chest.increment) == (
        "Cable Flyes",
        3,
        60,
        2.5,
    )


def test_emptying_the_starting_weight_clears_it(client, seeded):
    login(client)
    client.post("/block/edit", data={"seed_A_0": ""})
    log, _ = store.load()
    assert log.current_block is not None
    assert log.current_block.days["A"].exercises[0].seed_weight is None


def test_a_start_date_before_the_previous_block_is_not_taken(client):
    """Otherwise the edited block would stop being the current one."""
    store.save(
        Log(
            blocks=(
                block("2026-07-01", name="Old block"),
                block("2026-09-01", name="Current block"),
            )
        )
    )
    login(client)
    client.post("/block/edit", data={"started": "2026-06-01", "name": "Renamed"})

    log, _ = store.load()
    assert log.current_block is not None
    assert log.current_block.name == "Renamed"
    assert log.current_block.started == "2026-09-01"
    old = log.block("2026-07-01")
    assert old is not None
    assert old.name == "Old block"


def test_editing_with_no_block_shows_the_empty_page(client):
    login(client)
    assert client.get("/block/edit").status_code == 200
    assert client.post("/block/edit", data={"name": "x"}).status_code == 303


def test_a_write_that_loses_its_race_is_reported_not_swallowed(client, seeded, monkeypatch):
    """The person is the only one who can re-enter a session, so they must be told."""

    def conflict(_change):
        raise store.ConflictError("changed underneath")

    monkeypatch.setattr(store, "update", conflict)
    login(client)
    response = client.post(
        "/session/A/0", data={"date": "2026-09-15", "reps_0_0": "12", "weight_0_0": "7.5"}
    )
    assert response.status_code == 409


# --- the finisher ------------------------------------------------------------


def test_a_finisher_time_is_recorded(client, seeded):
    """Sled Push takes no load, but a time gets entered when it is remembered."""
    login(client)
    client.post("/session/A/1", data={"date": "2026-09-15", "seconds_1": "1:30"})

    log, _generation = store.load()
    finisher = log.sessions[-1].entries[-1]
    assert finisher.exercise == "Sled Push"
    assert finisher.sets == ()
    assert finisher.seconds == 90
    assert finisher.time_label == "1:30"


def test_a_finisher_time_alone_counts_as_having_done_it(client, seeded):
    """No tick box, just a time. Typing one is the stronger statement of the two."""
    login(client)
    response = client.post("/session/A/1", data={"date": "2026-09-15", "seconds_1": "45"})
    assert response.status_code == 303

    log, _generation = store.load()
    assert log.sessions[-1].entries[-1].seconds == 45


def test_a_ticked_finisher_with_no_time_is_still_recorded(client, seeded):
    """The time is optional. Ticking it off without one must keep working."""
    login(client)
    client.post("/session/A/1", data={"date": "2026-09-15", "done_1": "1"})

    log, _generation = store.load()
    finisher = log.sessions[-1].entries[-1]
    assert finisher.note == "done"
    assert finisher.seconds == 0
    assert finisher.time_label == ""


@pytest.mark.parametrize("also", [{}, {"done_1": "1"}, {"note_1": "heavier sled"}])
def test_a_finisher_time_that_cant_be_read_is_refused(client, seeded, also):
    """Regression: it was treated as blank, so saving it with a note lost it."""
    login(client)
    before = store.load_raw(store.BLOB_NAME)
    response = client.post("/session/A/1", data={"seconds_1": "2 min", **also})
    assert response.status_code == 422
    assert store.load_raw(store.BLOB_NAME) == before
    card = _card(response.text, "Sled Push")
    assert "Nothing was saved: enter the time as 1:30, or 90 for seconds." in card
    assert _box(card, "seconds_1")["value"] == "2 min"
    assert "autofocus" in _box(card, "seconds_1")
    # Refused for the time, so a tick beside it is still there.
    assert ("checked" in _box(card, "done_1")) == ("done_1" in also)


def test_unticking_a_recorded_finisher_is_refused_even_with_a_new_note(client, seeded):
    login(client)
    when = date.today().isoformat()
    client.post("/session/A/1", data={"date": when, "done_1": "1"})
    response = client.post("/session/A/1", data={"date": when, "note_1": "heavier sled"})
    assert response.status_code == 422
    card = html.unescape(_card(response.text, "Sled Push"))
    assert "Your changes weren't saved: use Remove to take this out." in card
    assert store.load()[0].exercise_notes == {}


def test_an_unticked_untimed_finisher_is_not_recorded(client, seeded):
    """Neither field filled in is the same as not having done it."""
    login(client)
    response = client.post("/session/A/1", data={"date": "2026-09-15"})
    assert response.status_code == 422
    card = _card(response.text, "Sled Push")
    assert "Nothing was saved: enter a time or tick Done." in card
    assert "autofocus" in _box(card, "seconds_1")

    log, _ = store.load()
    assert log.sessions == ()


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("90", 90),
        ("1:30", 90),
        ("2m", 120),
        ("1m30", 90),
        ("0:45", 45),
        ("", 0),
        # Unparseable is 0, which `_entry` refuses when something was typed.
        ("ages", 0),
        # Half-parseable too: `1:` reaches the int() and must not 500 there.
        ("1:ish", 0),
        ("m", 0),
    ],
)
def test_the_time_field_takes_what_a_phone_keyboard_makes_easy(typed, expected):
    from health.api.routes import _seconds

    assert _seconds(typed) == expected


# --- the session card --------------------------------------------------------


def _card(page: str, name: str) -> str:
    """The markup for one exercise's card, which is now its own form."""
    for card in page.split('<form method="post"')[1:]:
        if f">{name}<" in card:
            return card
    raise AssertionError(f"no card for {name}")


def _box(markup: str, name: str) -> dict[str, str]:
    """The attributes of the first input called `name`."""
    tag = re.search(rf'<input\b[^>]*\bname="{name}"[^>]*>', markup)
    assert tag, f"no box called {name}"
    attributes = re.findall(r'([\w-]+)(?:="([^"]*)")?', tag[0][len("<input") : -1])
    return dict(attributes)


def test_the_card_is_name_target_and_inputs_only(client, seeded):
    """No suggestion prose above the boxes."""
    login(client)
    card = _card(client.get("/session/A").text, "Cable Flyes")

    assert 'class="target' in card
    assert 'class="reason' not in card
    assert "nothing logged yet" not in card
    # Nor the previous session's line.
    assert 'class="last"' not in card


def test_a_first_session_says_which_box_is_reps_and_which_is_weight(client):
    """Regression: on a new block there is no last time, so no placeholders,
    and two bare number boxes gave no clue which took the reps."""
    store.save(Log(blocks=(block("2026-09-01", exercise()),)))
    login(client)
    card = _card(client.get("/session/A").text, "Cable Flyes")

    for position in range(3):
        assert f'name="reps_0_{position}"' in card
        assert f'aria-label="Set {position + 1} reps"' in card
        assert f'aria-label="Set {position + 1} weight in kg"' in card
    # Visible beside every box, not a placeholder that goes when typed over.
    assert card.count('<span class="unit" aria-hidden="true">reps</span>') == 3
    assert card.count('<span class="unit" aria-hidden="true">kg</span>') == 3


def test_the_add_exercise_form_labels_its_reps_and_weight(client, seeded):
    login(client)
    page = client.get("/session/manual").text
    form = page[page.index('action="/session/manual/extra"') :]
    assert '<span class="unit" aria-hidden="true">reps</span>' in form
    assert '<span class="unit" aria-hidden="true">kg</span>' in form
    # The manual day is nothing but this form, so these are its only boxes.
    assert _boxes(page) == {
        "reps_0": ("Set 1 reps", "reps"),
        "weight_0": ("Set 1 weight in kg", "kg"),
    }


def test_the_finishers_time_box_has_an_accessible_name(client, seeded):
    """Every box on the card says what it takes, the untracked one included."""
    login(client)
    card = _card(client.get("/session/A").text, "Sled Push")
    assert re.search(r'<input type="text" name="seconds_1"[^>]*aria-label="Time"', card)


def test_the_target_line_shows_the_range(client, seeded):
    login(client)
    card = _card(client.get("/session/A").text, "Cable Flyes")
    assert "Target" in card
    assert "10\u201312 reps" in card


def test_the_target_line_leaves_out_per_set_reps(client):
    """The range and the rest are the target; a `per set 10/12/12` beside them was noise."""
    store.save(Log(blocks=(block("2026-09-01", exercise(rep_targets=(10, 12, 12))),)))
    login(client)
    card = _card(client.get("/session/A").text, "Cable Flyes")
    assert "10\u201312 reps" in card
    assert "60s rest" in card
    assert "per set" not in card
    assert "10/12/12" not in card


def test_falling_short_still_shows_on_the_stripped_card(client, seeded):
    """Losing the reason line must not lose the one warning that mattered."""
    login(client)
    client.post(
        "/session/A/0",
        data={
            "date": "2026-09-15",
            "reps_0_0": "6",
            "weight_0_0": "7.5",
            "reps_0_1": "6",
            "weight_0_1": "7.5",
            "reps_0_2": "6",
            "weight_0_2": "7.5",
        },
    )
    card = _card(client.get("/session/A").text, "Cable Flyes")
    assert 'class="target stalled"' in card
    # In words, the same ones as Strength insights: a colour alone says nothing.
    reason = re.search(r'class="reason stalled">([^<]*)<', card)
    assert reason and "dropped to 6 last time, below 10" in reason[1]
    assert reason[1] in client.get("/insights/strength/stalled").text


# --- the draft held on the phone ---------------------------------------------


def test_the_draft_is_kept_under_the_apps_name(client, seeded):
    """`health:draft:<form action>`, one per form."""
    login(client)
    assert (
        "var key = 'health:draft:' + form.getAttribute('action');" in client.get("/session/A").text
    )


def test_the_form_reports_that_nothing_is_logged_yet(client, seeded):
    """The flag the draft script reads to decide whether its draft has landed."""
    login(client)
    assert 'data-logged="0"' in client.get("/session/A").text


def test_the_form_reports_a_session_already_logged_today(client, seeded):
    login(client)
    client.post(
        "/session/A/0",
        data={"date": date.today().isoformat(), "reps_0_0": "10", "weight_0_0": "7.5"},
    )
    assert 'data-logged="1"' in client.get("/session/A").text


def test_a_session_logged_on_another_date_does_not_clear_today_s_draft(client, seeded):
    """Only today's session for this day means the draft has landed."""
    login(client)
    client.post(
        "/session/A/0",
        data={"date": "2026-01-02", "reps_0_0": "10", "weight_0_0": "7.5"},
    )
    assert 'data-logged="0"' in client.get("/session/A").text


def test_a_conflict_leaves_the_form_reporting_nothing_logged(client, seeded, monkeypatch):
    """A save that lost its race must not look like a save that landed."""

    def _boom(_mutate):
        raise store.ConflictError("changed elsewhere")

    monkeypatch.setattr(store, "update", _boom)
    login(client)
    response = client.post(
        "/session/A/0",
        data={"date": date.today().isoformat(), "reps_0_0": "10", "weight_0_0": "7.5"},
    )
    assert response.status_code == 409

    monkeypatch.undo()
    assert 'data-logged="0"' in client.get("/session/A").text


# --- saving one exercise at a time -------------------------------------------


def test_six_saves_make_one_session(client, seeded):
    """The unit is the training day, not the submit."""
    login(client)
    when = date.today().isoformat()
    client.post("/session/A/0", data={"date": when, "reps_0_0": "10", "weight_0_0": "7.5"})
    client.post("/session/A/1", data={"date": when, "done_1": "1"})

    log, _ = store.load()
    assert len(log.sessions) == 1
    assert log.sessions[0].day == "A"
    assert [e.exercise for e in log.sessions[0].entries] == ["Cable Flyes", "Sled Push"]


def test_saving_the_same_exercise_again_replaces_it(client, seeded):
    """An 11 typed where a 1 was meant is noticed on the next set."""
    login(client)
    when = date.today().isoformat()
    client.post("/session/A/0", data={"date": when, "reps_0_0": "110", "weight_0_0": "7.5"})
    client.post("/session/A/0", data={"date": when, "reps_0_0": "11", "weight_0_0": "7.5"})

    log, _ = store.load()
    assert len(log.sessions) == 1
    entries = log.sessions[0].entries
    assert len(entries) == 1
    assert [s.reps for s in entries[0].sets] == [11]


def test_re_saving_keeps_the_order_exercises_were_performed_in(client, seeded):
    """A correction must not shuffle the log out of the order it happened."""
    login(client)
    when = date.today().isoformat()
    client.post("/session/A/0", data={"date": when, "reps_0_0": "10", "weight_0_0": "7.5"})
    client.post("/session/A/1", data={"date": when, "done_1": "1"})
    client.post("/session/A/0", data={"date": when, "reps_0_0": "12", "weight_0_0": "7.5"})

    log, _ = store.load()
    assert [e.exercise for e in log.sessions[0].entries] == ["Cable Flyes", "Sled Push"]


def test_a_saved_exercise_comes_back_as_values_not_placeholders(client, seeded):
    """So that re-saving it is an edit rather than a fresh guess."""
    login(client)
    when = date.today().isoformat()
    client.post("/session/A/0", data={"date": when, "reps_0_0": "11", "weight_0_0": "8"})

    card = _card(client.get("/session/A").text, "Cable Flyes")
    assert 'value="11"' in card
    assert 'value="8"' in card
    assert ">Update<" in card


def test_today_is_not_its_own_previous_week(client, seeded):
    """Today's own entries are excluded from what the placeholders show."""
    login(client)
    when = date.today().isoformat()
    for _ in range(3):
        client.post(
            "/session/A/0",
            data={
                "date": when,
                "reps_0_0": "12",
                "weight_0_0": "7.5",
                "reps_0_1": "12",
                "weight_0_1": "7.5",
                "reps_0_2": "12",
                "weight_0_2": "7.5",
            },
        )

    # Nothing before today to go on, so no hints - not even the seed weight.
    card = _card(client.get("/session/A").text, "Cable Flyes")
    assert 'placeholder=""' in card
    assert 'placeholder="7.5"' not in card
    assert 'placeholder="12"' not in card


def test_a_new_block_starts_with_empty_boxes(client):
    """Last week's numbers are this block's only, never a previous programme's."""
    store.save(
        Log(
            blocks=(
                block("2026-08-01", exercise(seed_weight=7.5)),
                block("2026-09-01", exercise(seed_weight=7.5)),
            ),
            sessions=(
                session("2026-08-20", "2026-08-01", "A", entry("Cable Flyes", "chest", (12, 20.0))),
            ),
        )
    )
    login(client)
    card = _card(client.get("/session/A").text, "Cable Flyes")
    assert 'placeholder="20"' not in card
    assert 'placeholder="12"' not in card
    assert 'placeholder="7.5"' not in card


def test_a_conflict_on_one_exercise_names_it(client, seeded, monkeypatch):
    def _boom(_mutate):
        raise store.ConflictError("changed elsewhere")

    monkeypatch.setattr(store, "update", _boom)
    login(client)
    response = client.post(
        "/session/A/0",
        data={"date": date.today().isoformat(), "reps_0_0": "10", "weight_0_0": "7.5"},
    )
    assert response.status_code == 409
    assert "Cable Flyes" in response.json()["detail"]


def test_an_index_outside_the_day_goes_back_rather_than_erroring(client, seeded):
    login(client)
    response = client.post("/session/A/99", data={"date": date.today().isoformat()})
    assert response.status_code == 303
    assert response.headers["location"] == "/session/A"


# --- the pages before there is anything to show ------------------------------


def test_every_page_says_how_to_get_started_before_the_first_import(client):
    """A fresh deployment has no block at all, and must not 500 on the way to saying so."""
    login(client)
    for path in ("/strength", "/block"):
        response = client.get(path)
        assert response.status_code == 200
        assert "health import" in response.text


def test_rotating_with_no_block_to_rotate_goes_home(client):
    """There is nothing to carry forward, so there is nothing to do."""
    login(client)
    assert client.post("/block", data={"name": "Block 1"}).status_code == 303


@pytest.mark.parametrize("path", ["/session/Z", "/session/Z/0"])
def test_a_day_that_is_not_in_the_block_goes_back_to_strength(client, seeded, path):
    """A stale bookmark from a previous block, which the phone keeps for months."""
    login(client)
    response = client.get(path) if path.count("/") == 2 else client.post(path, data={})
    assert response.status_code == 303
    assert response.headers["location"] == "/strength"


def test_an_exercise_index_past_the_end_goes_back_to_the_session(client, seeded):
    """Same stale bookmark, one level down: the block rotated and the day got shorter."""
    login(client)
    response = client.post("/session/A/99", data={"date": "2026-09-15"})
    assert response.status_code == 303
    assert response.headers["location"] == "/session/A"


def test_a_rotation_that_loses_its_race_is_reported(client, seeded, monkeypatch):
    """Silently dropping it would leave the phone showing a block that was never started."""

    def conflict(_change):
        raise store.ConflictError("changed underneath")

    monkeypatch.setattr(store, "update", conflict)
    login(client)
    assert client.post("/block", data={"name": "Block 4"}).status_code == 409


# --- loose days and manually-added exercises ----------------------------------


def test_a_loose_day_renders_with_no_prescribed_cards(client, seeded):
    """The manual day carries no block prescription at all."""
    login(client)
    response = client.get("/session/manual")
    assert response.status_code == 200
    page = response.text
    assert "Add an exercise" in page
    assert "Save</button>" not in page  # no prescribed-card "Save"/"Update" buttons


def test_the_strength_page_always_links_to_a_loose_day(client, seeded):
    login(client)
    assert 'href="/session/manual"' in client.get("/strength").text


def test_logging_a_manual_exercise_on_a_loose_day(client, seeded):
    login(client)
    response = client.post(
        "/session/manual/extra",
        data={
            "date": date.today().isoformat(),
            "name": "Ab Wheel Rollout",
            "slot": "core",
            "reps_0": "10",
            "weight_0": "0",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/session/manual?added=1#add"

    log, _ = store.load()
    assert len(log.sessions) == 1
    assert log.sessions[0].day == "manual"
    entry = log.sessions[0].entries[0]
    assert entry.exercise == "Ab Wheel Rollout"
    assert entry.slot == "core"
    assert entry.sets == (SetLog(reps=10, weight=0.0),)
    # A slot typed in by hand is tracked for History by slot too.
    assert "core" in log.slots

    page = client.get("/session/manual").text
    assert "Ab Wheel Rollout" in page


def test_logging_a_manual_exercise_alongside_prescribed_ones(client, seeded):
    """An improvised extra on a block day, not one of the prescribed cards."""
    login(client)
    client.post(
        "/session/A/extra",
        data={
            "date": date.today().isoformat(),
            "name": "Face Pulls",
            "slot": "shoulders",
            "reps_0": "15",
        },
    )
    # No weight filled in: a bodyweight/band exercise, reps alone still counts.
    page = client.get("/session/A").text
    assert "Face Pulls" in page


def test_a_manual_exercise_records_every_set_added_not_just_three(client, seeded):
    """The form starts with one set and adds rows, so a fifth set must land."""
    login(client)
    sets = {f"reps_{n}": str(10 - n) for n in range(5)} | {
        f"weight_{n}": str(20 + n) for n in range(5)
    }
    client.post(
        "/session/manual/extra",
        data={"date": date.today().isoformat(), "name": "Dips", "slot": "chest", **sets},
    )
    entry = store.load()[0].sessions[0].entries[0]
    assert [(s.reps, s.weight) for s in entry.sets] == [(10 - n, 20.0 + n) for n in range(5)]


def test_a_manual_exercise_with_sets_past_the_ceiling_is_refused_not_cut_short(client, seeded):
    """Cut short, the redirect would clear the draft and lose the rest."""
    login(client)
    sets = {f"reps_{n}": "5" for n in range(MAX_EXTRA_SETS + 1)}
    response = client.post(
        "/session/manual/extra",
        data={"date": date.today().isoformat(), "name": "Dips", "slot": "chest", **sets},
    )
    assert response.status_code == 422
    assert store.load()[0].sessions == ()


@pytest.mark.parametrize(
    ("posted", "missing", "first"),
    [
        ({}, "it needs an exercise, a slot and reps.", "name"),
        ({"name": "Plank", "reps_0": "10"}, "it needs a slot.", "slot"),
        ({"name": "Plank", "slot": "core", "note": "x"}, "it needs reps.", "reps_0"),
        (
            {"name": "Dips", "slot": "chest", "reps_0": "9", "weight_1": "20"},
            "set 2 has a weight but no reps.",
            "reps_1",
        ),
        (
            {"name": "Dips", "slot": "chest", "reps_0": "0", "weight_0": "20"},
            "set 1 has a weight but no reps.",
            "reps_0",
        ),
    ],
)
def test_a_manual_exercise_not_recorded_says_what_is_missing(
    client, seeded, posted, missing, first
):
    """Regression: the page reloaded without a word."""
    login(client)
    before = store.load_raw(store.BLOB_NAME)
    response = client.post("/session/manual/extra", data=posted)
    assert response.status_code == 422
    assert store.load_raw(store.BLOB_NAME) == before
    form = response.text[response.text.index('action="/session/manual/extra"') :]
    assert f"Nothing was saved: {missing}" in form
    assert "autofocus" in _box(form, first)
    for name, value in posted.items():
        assert _box(form, name)["value"] == value


def test_the_add_exercise_form_starts_with_one_set_and_can_add_more(client, seeded):
    login(client)
    page = client.get("/session/manual").text
    form = page[page.index('action="/session/manual/extra"') :]
    assert 'name="reps_0"' in form
    assert 'name="reps_1"' not in form
    assert 'id="add-set"' in form
    assert f'data-max="{MAX_EXTRA_SETS}"' in form


def test_the_add_exercise_form_is_marked_logged_only_after_a_save(client, seeded):
    """What lets its script drop the draft, so the boxes empty for the next one."""
    login(client)
    assert 'id="add"\n      data-logged="0"' in client.get("/session/manual").text
    assert 'id="add"\n      data-logged="1"' in client.get("/session/manual?added=1").text


def test_a_manual_exercise_with_no_name_or_slot_is_not_recorded(client, seeded):
    login(client)
    client.post("/session/manual/extra", data={"name": "", "slot": "core", "reps_0": "10"})
    client.post("/session/manual/extra", data={"name": "Plank", "slot": "", "reps_0": "10"})
    assert store.load()[0].sessions == ()


def test_a_manual_exercise_with_no_sets_is_not_recorded(client, seeded):
    login(client)
    client.post("/session/manual/extra", data={"name": "Plank", "slot": "core"})
    assert store.load()[0].sessions == ()


def test_the_add_exercise_form_suggests_known_names(client, seeded):
    """Catches "Bicep Curl" vs "Bicep Curls" before it becomes two histories."""
    login(client)
    client.post(
        "/session/manual/extra",
        data={
            "date": date.today().isoformat(),
            "name": "Ab Wheel Rollout",
            "slot": "core",
            "reps_0": "10",
        },
    )
    page = client.get("/session/manual").text
    # The block's prescribed exercises are offered too, not just past extras.
    assert '<option value="Ab Wheel Rollout">' in page
    assert '<option value="Cable Flyes">' in page


def test_extra_exercise_on_an_unknown_day_goes_back_to_strength(client, seeded):
    login(client)
    response = client.post(
        "/session/Z/extra", data={"name": "Plank", "slot": "core", "reps_0": "10"}
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/strength"


# --- strength: its tiles, recent sessions, and the old slot history links ----


def _tiles(page: str) -> list[tuple[str, str]]:
    """A page's tiles as (href, label), in page order."""
    return re.findall(r'<a class="tile[^"]*" href="([^"]*)">.*?<span>([^<]*)</span>', page, re.S)


def test_everything_on_strength_is_a_tile_training_days_first(client, seeded):
    login(client)
    page = client.get("/strength").text
    assert _tiles(page) == [
        ("/session/A", "Tues · next"),
        ("/session/manual", "Manual"),
        ("/sessions", "Recent sessions"),
        ("/exercises", "Exercise history"),
        ("/insights/strength", "Strength insights"),
        ("/blocks", "Previous blocks"),
        ("/block/edit", "Edit block"),
        ("/block", "New block"),
    ]
    # Nothing is left as a small button.
    assert 'class="btn' not in page


def test_strength_no_longer_shows_slots_sessions_or_recovery(client, seeded):
    """History by slot is gone, recent sessions moved to their own page, and
    the recovery card stays on the fitness page only."""
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                *_baseline_days(today),
                garmin_day(date=today.isoformat(), hrv_ms=45, resting_hr=58, sleep_score=80),
            ],
            keep_since="2020-01-01",
        ).with_session(
            session("2026-09-15", "2026-09-01", "A", entry("Cable Flyes", "chest", (12, 7.5)))
        )
    )
    login(client)
    page = client.get("/strength").text
    assert "/history" not in page
    assert "History by slot" not in page
    assert "2026-09-15" not in page
    assert "<table" not in page
    assert "recovery-verdict" not in page
    assert "recovery-verdict" in client.get("/fitness").text


# A recent session's date cell: a link to that session.
SESSION_DATE = r'<td><a href="/sessions/view\?[^"]*">(\d{4}-\d{2}-\d{2})</a></td>'


def test_recent_sessions_lists_the_last_eight_newest_first(client, seeded):
    sessions = tuple(
        session(f"2026-09-{day:02d}", "2026-09-01", "A", entry("Cable Flyes", "chest", (12, 7.5)))
        for day in range(1, 11)
    )
    store.update(lambda current: replace(current, sessions=sessions))
    login(client)
    response = client.get("/sessions")
    assert response.status_code == 200
    page = response.text
    assert "<title>Recent sessions · Health</title>" in page
    dates = re.findall(SESSION_DATE, page)
    assert dates == [f"2026-09-{day:02d}" for day in range(10, 2, -1)]
    # The day by its label, and how many exercises it had.
    assert re.search(r">2026-09-10</a></td>\s*<td>Tues</td>\s*<td>1</td>", page)
    assert '<a class="back" href="/strength">' in page


def test_recent_sessions_on_one_date_read_newest_logged_first(client, seeded):
    """Regression: a stable reverse sort kept same-date sessions oldest
    logged first, so at the cut the newer one was the one dropped."""
    flyes = entry("Cable Flyes", "chest", (12, 7.5))
    sessions = (
        session("2026-09-01", "2026-09-01", "A", flyes),
        session("2026-09-01", "2026-09-01", "manual", flyes),
        *(session(f"2026-09-{day:02d}", "2026-09-01", "A", flyes) for day in range(2, 9)),
    )
    store.update(lambda current: replace(current, sessions=sessions))
    login(client)
    rows = re.findall(SESSION_DATE + r"\s*<td>([^<]*)</td>", client.get("/sessions").text)
    assert len(rows) == RECENT_SESSIONS
    assert rows[-1] == ("2026-09-01", "Manual")

    # Both on the page: the later-logged of the two comes first.
    store.update(lambda current: replace(current, sessions=sessions[:2]))
    rows = re.findall(SESSION_DATE + r"\s*<td>([^<]*)</td>", client.get("/sessions").text)
    assert rows == [("2026-09-01", "Manual"), ("2026-09-01", "Tues")]


def test_recent_sessions_without_a_current_block_still_lists_them(client):
    """Regression: no current block showed the "No block yet" page even with
    sessions logged; they are listed by their day keys instead."""
    store.save(
        Log(
            sessions=(
                session("2026-09-15", "2026-09-01", "A", entry("Cable Flyes", "chest", (12, 7.5))),
            )
        )
    )
    login(client)
    page = client.get("/sessions").text
    assert "No block yet" not in page
    assert re.search(r">2026-09-15</a></td>\s*<td>A</td>\s*<td>1</td>", page)


def test_recent_sessions_names_the_manual_day_as_strength_does(client, seeded):
    login(client)
    client.post(
        "/session/manual/extra",
        data={"date": "2026-09-15", "name": "Plank", "slot": "core", "reps_0": "10"},
    )
    assert re.search(r">2026-09-15</a></td>\s*<td>Manual</td>", client.get("/sessions").text)


def test_recent_sessions_before_any_session_says_so(client, seeded):
    login(client)
    page = client.get("/sessions").text
    assert "Nothing logged yet" in page
    assert "<table" not in page


def test_recent_sessions_before_any_block_points_at_the_import(client):
    login(client)
    response = client.get("/sessions")
    assert response.status_code == 200
    assert "No block yet" in response.text


def test_recent_sessions_needs_signing_in(client, seeded):
    response = client.get("/sessions")
    assert response.status_code == 303
    assert response.headers["location"].endswith("/login")


# --- recent sessions, in more detail -------------------------------------------


def _detail_log() -> Log:
    return Log(
        blocks=(block("2026-09-01", exercise()),),
        sessions=(
            session(
                "2026-09-15",
                "2026-09-01",
                "A",
                entry("Squat", "legs", (5, 100.0), (5, 102.5), (4, 102.5)),
                entry("Cable Flyes", "chest", (12, 7.5), (12, 7.5)),
                entry("Pec Deck", "Chest", (10, 30.0)),
                entry("Pull Ups", "back", (8, 0.0), (10, 0.0)),
                Entry(slot="finisher", exercise="Sled Push", note="done", seconds=90),
                Entry(slot="finisher", exercise="Sandbag Lunges", note="done"),
                Entry(slot="core", exercise="Plank", sets=(SetLog(1, 0.0),), note="left side weak"),
                entry("Pallof", "anti rotation", (10, 5.0)),
            ),
        ),
    )


def test_recent_sessions_show_the_muscles_and_sets_each_trained(client, seeded):
    """Muscles in the log's slot order, once each however cased; every set counted."""
    store.save(_detail_log())
    login(client)
    page = client.get("/sessions").text
    assert "<th>Muscles</th><th>Sets</th>" in page
    assert re.search(
        r">2026-09-15</a></td>\s*<td>Tues</td>\s*<td>8</td>\s*"
        r"<td>Chest, Back, Legs, Core, Finisher, Anti rotation</td>\s*<td>10</td>",
        page,
    ), page


def test_each_recent_session_opens_its_own_detail(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session("2026-09-15", "2026-09-01", "A", entry("Squat", "legs", (5, 100.0))),
                session("2026-09-15", "2026-09-01", "manual", entry("Row", "back", (8, 50.0))),
            ),
        )
    )
    login(client)
    hrefs = re.findall(r'<td><a href="(/sessions/view\?[^"]*)">', client.get("/sessions").text)
    hrefs = [html.unescape(href) for href in hrefs]
    assert hrefs == [
        "/sessions/view?date=2026-09-15&day=manual",
        "/sessions/view?date=2026-09-15&day=A",
    ]
    manual, a_day = (client.get(href) for href in hrefs)
    assert manual.status_code == a_day.status_code == 200
    assert "Row" in manual.text and "Squat" not in manual.text
    assert "Squat" in a_day.text and "Row" not in a_day.text


def test_a_session_shows_every_entry_in_logged_order_with_its_sets(client, seeded):
    store.save(_detail_log())
    login(client)
    response = client.get("/sessions/view?date=2026-09-15&day=A")
    assert response.status_code == 200
    page = response.text
    assert "<title>2026-09-15 · Health</title>" in page
    assert "2026-09-15 · Tues" in page
    assert '<a class="back" href="/sessions">' in page
    names = re.findall(r'<a href="/exercise\?name=[^"]*">([^<]*)</a>', page)
    assert names == [
        "Squat",
        "Cable Flyes",
        "Pec Deck",
        "Pull Ups",
        "Sled Push",
        "Sandbag Lunges",
        "Plank",
        "Pallof",
    ]
    assert 'href="/exercise?name=Cable%20Flyes"' in page
    # Each with its muscle.
    assert re.findall(r'<h2 class="slot">([^<]*)</h2>', page)[:4] == [
        "Legs",
        "Chest",
        "Chest",
        "Back",
    ]
    # Every set, the top one marked: the first of two equal heaviest.
    assert (
        '5 \u00d7 100kg · <strong title="Top set">5 \u00d7 102.5kg</strong> · 4 \u00d7 102.5kg'
        in page
    )
    assert '<strong title="Top set">12 \u00d7 7.5kg</strong> · 12 \u00d7 7.5kg' in page
    # Bodyweight: reps break the tie at 0kg.
    assert '8 \u00d7 0kg · <strong title="Top set">10 \u00d7 0kg</strong>' in page
    # Set-less: the time, or that it was done; "done" isn't repeated as a note.
    assert "<p>1:30</p>" in page
    assert "<p>done</p>" in page
    assert page.count(">done<") == 1
    assert "left side weak" in page


def test_a_session_page_can_only_remove(client, seeded):
    store.save(_detail_log())
    login(client)
    page = client.get("/sessions/view?date=2026-09-15&day=A").text
    assert set(re.findall(r'<form method="post" action="([^"]*)"', page)) == {"/sessions/remove"}
    assert set(re.findall(r'<input type="([^"]*)"', page)) == {"hidden"}


@pytest.mark.parametrize(
    "query",
    [
        "date=2026-09-16&day=A",
        "date=2026-09-15&day=B",
        "date=2026-09-15",
        "day=A",
        "",
        "date=%3Cb%3Ex%3C%2Fb%3E&day=A",
    ],
)
def test_an_unknown_session_is_a_404_with_the_way_back(client, seeded, query):
    store.save(_detail_log())
    login(client)
    response = client.get(f"/sessions/view?{query}")
    assert response.status_code == 404
    assert '<a class="back" href="/sessions">' in response.text
    assert "No session logged" in response.text
    assert "<b>x" not in response.text


def test_a_session_with_an_odd_name_links_to_its_history(client, seeded):
    name = "Push / Pull & <b>"
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(session("2026-09-15", "2026-09-01", "A", entry(name, "chest", (8, 40.0))),),
        )
    )
    login(client)
    page = client.get("/sessions/view?date=2026-09-15&day=A").text
    [href] = re.findall(r'<a href="(/exercise\?name=[^"]*)">', page)
    history = client.get(html.unescape(href))
    assert history.status_code == 200
    assert "8 \u00d7 40kg" in history.text


def test_the_session_page_needs_signing_in_and_changes_nothing(client, seeded):
    store.save(_detail_log())
    response = client.get("/sessions/view?date=2026-09-15&day=A")
    assert response.status_code == 303
    assert response.headers["location"].endswith("/login")
    before = store.load_raw(store.BLOB_NAME)
    login(client)
    client.get("/sessions/view?date=2026-09-15&day=A")
    client.get("/sessions")
    assert store.load_raw(store.BLOB_NAME) == before


# --- previous blocks -----------------------------------------------------------


def _three_blocks() -> Log:
    first = Block(
        id="2026-07-01",
        name="Summer",
        started="2026-07-01",
        weeks=8,
        days={
            "A": Day(
                label="Mon",
                exercises=(
                    exercise(slot="chest", name="Bench Press", rest_seconds=150, increment=2.5),
                    Exercise(slot="finisher", name="Sled Push", sets=0, rep_low=0, rep_high=0),
                ),
            ),
            "B": Day(
                label="Thu", exercises=(exercise(slot="back", name="Row", rep_low=8, rep_high=8),)
            ),
        },
    )
    second = replace(
        first,
        id="2026-08-20",
        name="Late summer",
        started="2026-08-20",
        weeks=6,
        days={"A": Day(label="Tues", exercises=(exercise(slot="legs", name="Squat"),))},
    )
    current = replace(second, id="2026-10-01", name="Autumn", started="2026-10-01")
    return Log(
        # Stored out of order: the page sorts by start.
        blocks=(second, current, first),
        sessions=(
            session("2026-07-02", "2026-07-01", "A", entry("Bench Press", "chest", (8, 60.0))),
            session("2026-07-04", "2026-07-01", "B", entry("Row", "back", (8, 50.0))),
            session("2026-07-09", "2026-07-01", "A", entry("Bench Press", "chest", (8, 62.5))),
            session("2026-08-21", "2026-08-20", "A", entry("Squat", "legs", (5, 100.0))),
            session("2026-10-02", "2026-10-01", "A", entry("Squat", "legs", (5, 105.0))),
        ),
    )


def _block_rows(page: str) -> list[tuple[str, str, str, str, str]]:
    return re.findall(
        r'<td><a href="(/blocks/view\?id=[^"]*)">([^<]*)</a></td>\s*<td>([^<]*)</td>\s*'
        r"<td>(\d+)</td>\s*<td>(\d+)</td>",
        page,
    )


def test_previous_blocks_list_every_block_but_the_current_newest_first(client, seeded):
    store.save(_three_blocks())
    login(client)
    response = client.get("/blocks")
    assert response.status_code == 200
    page = response.text
    assert "<title>Previous blocks · Health</title>" in page
    assert '<a class="back" href="/strength">' in page
    # Each ran until the day before the next began, however long it planned.
    assert _block_rows(page) == [
        ("/blocks/view?id=2026-08-20", "Late summer", "2026-08-20 to 2026-09-30", "6", "1"),
        ("/blocks/view?id=2026-07-01", "Summer", "2026-07-01 to 2026-08-19", "8", "3"),
    ]
    assert "Autumn" not in page


def test_previous_blocks_with_only_the_current_one_says_so(client, seeded):
    login(client)
    page = client.get("/blocks").text
    assert _block_rows(page) == []
    assert "No previous blocks yet" in page


def test_a_block_with_nothing_after_it_ends_when_it_planned(client, seeded):
    """Two blocks with one start: neither follows the other."""
    log = _three_blocks()
    twin = replace(log.blocks[0], id="twin", name="Twin")
    store.save(replace(log, blocks=(*log.blocks, twin)))
    login(client)
    rows = {name: ran for _h, name, ran, _w, _n in _block_rows(client.get("/blocks").text)}
    assert rows["Twin"] == rows["Late summer"] == "2026-08-20 to 2026-09-30"
    current_twin = replace(log.blocks[1], id="later", name="Later")
    store.save(replace(log, blocks=(log.blocks[0], current_twin, log.blocks[1])))
    rows = {name: ran for _h, name, ran, _w, _n in _block_rows(client.get("/blocks").text)}
    # Same start as the current one: it planned 6 weeks from 2026-10-01.
    assert "2026-10-01 to 2026-11-11" in rows.values()


def test_a_block_with_a_start_that_doesnt_parse_shows_no_end(client, seeded):
    log = _three_blocks()
    # Sorts before the dates, so it isn't the current block.
    odd = replace(log.blocks[0], id="odd", name="Odd", started="1st week")
    store.save(replace(log, blocks=(*log.blocks, odd)))
    login(client)
    rows = {name: ran for _h, name, ran, _w, _n in _block_rows(client.get("/blocks").text)}
    assert rows["Odd"] == "1st week"
    assert client.get("/blocks/view?id=odd").status_code == 200


def test_a_block_ends_before_the_next_parseable_start(client, seeded):
    """Regression: later starts were compared as strings, so "2026-08" counted as
    the next start, failed to parse, and the planned end showed instead."""
    log = _three_blocks()
    odd = replace(log.blocks[0], id="odd", name="Odd", started="2026-08")
    store.save(replace(log, blocks=(*log.blocks, odd)))
    login(client)
    rows = {name: ran for _h, name, ran, _w, _n in _block_rows(client.get("/blocks").text)}
    assert rows["Summer"] == "2026-07-01 to 2026-08-19"


def test_a_block_shows_its_days_exercises_and_sessions(client, seeded):
    store.save(_three_blocks())
    login(client)
    response = client.get("/blocks/view?id=2026-07-01")
    assert response.status_code == 200
    page = response.text
    assert "<title>Summer · Health</title>" in page
    assert '<a class="back" href="/blocks">' in page
    assert "2026-07-01 to 2026-08-19 · 8 weeks planned" in page
    assert re.findall(r'<h2 class="slot">([^<]*)</h2>', page) == ["Mon", "Thu", "Sessions"]
    cells = [
        re.sub(r"<[^>]+>", "", row) for row in re.findall(r"<tr>\s*(<td>.*?)</tr>", page, re.S)
    ]
    cells = [re.sub(r"\s+", " ", row).strip() for row in cells]
    assert cells == [
        "Chest Bench Press 3 10\u201312 2:30 2.5kg",
        "Finisher Sled Push",
        "Back Row 3 8 60s 2.5kg",
        "2026-07-09 Mon 1",
        "2026-07-04 Thu 1",
        "2026-07-02 Mon 1",
    ]
    assert 'href="/exercise?name=Bench%20Press"' in page
    hrefs = [html.unescape(h) for h in re.findall(r'href="(/sessions/view\?[^"]*)"', page)]
    assert hrefs[0] == "/sessions/view?date=2026-07-09&day=A&block=2026-07-01"
    detail = client.get(hrefs[0])
    assert detail.status_code == 200
    # Back to the block it was opened from.
    assert '<a class="back" href="/blocks/view?id=2026-07-01">' in detail.text
    assert "&larr;</span> Summer</a>" in detail.text
    assert "8 \u00d7 62.5kg" in detail.text


def test_the_current_block_opens_too_though_it_isnt_listed(client, seeded):
    store.save(_three_blocks())
    login(client)
    page = client.get("/blocks/view?id=2026-10-01")
    assert page.status_code == 200
    assert "<title>Autumn · Health</title>" in page.text
    # Not listed on /blocks: Recent sessions is what links to it.
    assert '<a class="back" href="/sessions">' in page.text
    previous = client.get("/blocks/view?id=2026-08-20").text
    assert '<a class="back" href="/blocks">' in previous


@pytest.mark.parametrize("block_id", ["", "nope", "%3Cb%3E"])
def test_a_session_not_opened_from_a_known_block_leads_back_to_recent_sessions(
    client, seeded, block_id
):
    store.save(_three_blocks())
    login(client)
    page = client.get(f"/sessions/view?date=2026-07-09&day=A&block={block_id}").text
    assert (
        '<a class="back" href="/sessions"><span class="arrow">&larr;</span> Recent sessions</a>'
        in (page)
    )


def test_a_block_links_only_the_exercises_with_a_history(client, seeded):
    """Prescribed and never logged: plain text, not a link to a 404."""
    store.save(_three_blocks())
    login(client)
    page = client.get("/blocks/view?id=2026-07-01").text
    assert 'href="/exercise?name=Bench%20Press"' in page
    assert 'href="/exercise?name=Row"' in page
    assert "<td>Sled Push</td>" in page
    assert "/exercise?name=Sled%20Push" not in page


def test_a_block_with_no_sessions_says_so(client, seeded):
    log = _three_blocks()
    store.save(replace(log, sessions=log.sessions[:3]))
    login(client)
    page = client.get("/blocks/view?id=2026-08-20").text
    assert "Nothing was logged in this block." in page


@pytest.mark.parametrize("query", ["id=nope", "id=", "", "id=%3Cb%3E"])
def test_an_unknown_block_is_a_404_with_the_way_back(client, seeded, query):
    store.save(_three_blocks())
    login(client)
    response = client.get(f"/blocks/view?{query}")
    assert response.status_code == 404
    assert "No such block." in response.text
    assert '<a class="back" href="/blocks">' in response.text


def test_the_block_pages_need_signing_in_and_change_nothing(client, seeded):
    store.save(_three_blocks())
    for path in ("/blocks", "/blocks/view?id=2026-07-01"):
        response = client.get(path)
        assert response.status_code == 303
        assert response.headers["location"].endswith("/login")
    before = store.load_raw(store.BLOB_NAME)
    login(client)
    for path in ("/blocks", "/blocks/view?id=2026-07-01", "/blocks/view?id=nope"):
        client.get(path)
    assert store.load_raw(store.BLOB_NAME) == before
    assert "<form" not in client.get("/blocks/view?id=2026-07-01").text


def test_a_session_s_day_is_named_by_its_own_block(client, seeded):
    """Regression: day A was named by the current block's label on every
    session, so a summer Monday read as an autumn Tuesday."""
    store.save(_three_blocks())
    login(client)
    rows = re.findall(SESSION_DATE + r"\s*<td>([^<]*)</td>", client.get("/sessions").text)
    assert rows == [
        ("2026-10-02", "Tues"),
        ("2026-08-21", "Tues"),
        ("2026-07-09", "Mon"),
        ("2026-07-04", "Thu"),
        ("2026-07-02", "Mon"),
    ]
    assert "2026-07-09 · Mon" in client.get("/sessions/view?date=2026-07-09&day=A").text
    assert "2026-10-02 · Tues" in client.get("/sessions/view?date=2026-10-02&day=A").text


def test_a_session_whose_block_is_gone_or_lacks_its_day_is_named_by_its_key(client, seeded):
    log = _three_blocks()
    store.save(
        replace(
            log,
            sessions=(
                session("2026-07-05", "gone", "A", entry("Row", "back", (8, 50.0))),
                session("2026-08-22", "2026-08-20", "B", entry("Row", "back", (8, 50.0))),
            ),
        )
    )
    login(client)
    rows = re.findall(SESSION_DATE + r"\s*<td>([^<]*)</td>", client.get("/sessions").text)
    assert rows == [("2026-08-22", "B"), ("2026-07-05", "A")]
    assert "2026-07-05 · A" in client.get("/sessions/view?date=2026-07-05&day=A").text


@pytest.mark.parametrize(
    ("path", "location"),
    [
        ("/history", "/exercises"),
        ("/history?slot=", "/exercises"),
        ("/history?slot=%20", "/exercises"),
        ("/history/", "/exercises"),
        ("/history?slot=chest", "/exercises?slot=chest"),
        ("/history?slot=core+work", "/exercises?slot=core%20work"),
        ("/history/chest", "/exercises?slot=chest"),
        ("/history/core%20work", "/exercises?slot=core%20work"),
        ("/history/core/abs", "/exercises?slot=core%2Fabs"),
    ],
)
def test_an_old_slot_history_link_goes_to_that_muscle(client, seeded, path, location):
    """History by slot is gone, but its links may be bookmarked: every form
    of one lands on that slot's exercises, or without one on the tiles."""
    login(client)
    response = client.get(path)
    assert response.status_code == 303
    assert response.headers["location"] == location


def test_an_old_slot_history_link_still_needs_signing_in(client, seeded):
    response = client.get("/history/chest")
    assert response.status_code == 303
    assert response.headers["location"].endswith("/login")


# --- history by exercise -----------------------------------------------------


def _listed(page: str) -> list[tuple[str, str]]:
    """The exercise list's (href, name) links, in page order."""
    return [
        (html.unescape(href), name)
        for href, name in re.findall(
            r'<td><a href="(/exercise\?name=[^"]*)">([^<]*)</a></td>', page
        )
    ]


def test_every_exercise_is_listed_once_a_to_z(client, seeded):
    """Across slots, blocks and days, extras and finishers too; case aside."""
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise(slot="chest", name="Cable Flyes")),),
            sessions=(
                session(
                    "2026-09-15",
                    "2026-09-01",
                    "A",
                    entry("Cable Flyes", "chest", (12, 7.5)),
                    entry("dips ", "chest", (10, 20.0)),
                    Entry(slot="finisher", exercise="Sled Push", note="done", seconds=90),
                ),
                session("2026-09-17", "2026-09-01", "manual", entry("ab wheel", "core", (10, 0.0))),
                session(
                    "2026-10-28", "2026-10-27", "B", entry("Incline DB Press", "chest", (11, 20.0))
                ),
                session("2026-10-30", "2026-10-27", "B", entry("Dips", "triceps", (10, 22.5))),
            ),
        )
    )
    login(client)
    page = client.get("/exercises?all=1").text

    assert [name for _href, name in _listed(page)] == [
        "ab wheel",
        "Cable Flyes",
        "Dips",
        "Incline DB Press",
        "Sled Push",
    ]
    hrefs = dict((name, href) for href, name in _listed(page))
    assert hrefs["Incline DB Press"] == "/exercise?name=Incline%20DB%20Press&all=1"
    # Dips: both spellings, both slots, one row, last trained 10-30, twice.
    dips = page[page.index(">Dips<") :]
    assert re.match(
        r">Dips</a></td>\s*<td>Chest, Triceps</td>\s*<td>2026-10-30</td>\s*<td>2</td>", dips
    )


def test_the_exercise_list_sorts_accented_names_by_their_letters(client, seeded):
    """Regression: casefold alone put "Élévation" after "Zercher Squat"."""
    names = ("Zercher Squat", "Élévation latérale", "Dips", "émeu walk", "Écarté")
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=tuple(
                session(f"2026-09-{10 + n:02d}", "2026-09-01", "A", entry(name, "chest", (8, 1.0)))
                for n, name in enumerate(names)
            ),
        )
    )
    login(client)
    assert [name for _href, name in _listed(client.get("/exercises?all=1").text)] == [
        "Dips",
        "Écarté",
        "Élévation latérale",
        "émeu walk",
        "Zercher Squat",
    ]


def _sortable_list(client) -> None:
    """Last trained differs from A to Z, with one tie."""
    trained = (
        ("2026-09-10", "Squat", "legs"),
        ("2026-09-12", "Row", "back"),
        ("2026-09-15", "Dips", "chest"),
        ("2026-09-15", "Älg walk", "chest"),
        ("2026-09-20", "Row", "back"),
    )
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=tuple(
                session(day, "2026-09-01", f"m{n}", entry(name, slot, (8, 10.0)))
                for n, (day, name, slot) in enumerate(trained)
            ),
        )
    )
    login(client)


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ("", ["Älg walk", "Dips", "Row", "Squat"]),
        ("&sort=name&dir=desc", ["Squat", "Row", "Dips", "Älg walk"]),
        ("&sort=date", ["Row", "Älg walk", "Dips", "Squat"]),
        ("&sort=date&dir=desc", ["Row", "Älg walk", "Dips", "Squat"]),
        ("&sort=date&dir=asc", ["Squat", "Älg walk", "Dips", "Row"]),
        ("&sort=DATE&dir=ASC", ["Squat", "Älg walk", "Dips", "Row"]),
        ("&sort=muscle", ["Row", "Älg walk", "Dips", "Squat"]),
        ("&sort=muscle&dir=desc", ["Squat", "Älg walk", "Dips", "Row"]),
        ("&sort=nope&dir=up", ["Älg walk", "Dips", "Row", "Squat"]),
    ],
)
def test_the_exercise_list_sorts_by_its_headers(client, seeded, params, expected):
    _sortable_list(client)
    page = client.get(f"/exercises?all=1{params}").text
    assert [name for _href, name in _listed(page)] == expected


def test_a_muscles_exercises_sort_by_last_trained_too(client, seeded):
    _sortable_list(client)
    page = client.get("/exercises?slot=chest&sort=name&dir=desc").text
    assert [name for _href, name in _listed(page)] == ["Dips", "Älg walk"]
    assert 'href="/exercises?slot=chest&amp;sort=date&amp;dir=desc"' in page


def test_only_the_all_list_has_a_muscle_column(client, seeded):
    _sortable_list(client)
    page = client.get("/exercises?all=1").text
    assert 'href="/exercises?all=1&amp;sort=muscle&amp;dir=asc"' in page
    assert re.search(r">Row</a></td>\s*<td>Back</td>", page)
    chest = client.get("/exercises?slot=chest&sort=muscle&dir=desc").text
    assert "sort=muscle" not in chest
    assert "<td>Chest</td>" not in chest
    assert [name for _href, name in _listed(chest)] == ["Dips", "Älg walk"]


def test_an_exercise_logged_without_a_muscle_has_a_blank_one(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(session("2026-09-15", "2026-09-01", "A", entry("Dips", "", (8, 1.0))),),
        )
    )
    login(client)
    page = client.get("/exercises?all=1&sort=muscle").text
    assert re.search(r">Dips</a></td>\s*<td></td>\s*<td>2026-09-15</td>", page)


def test_the_exercise_list_headers_flip_the_active_sort(client, seeded):
    _sortable_list(client)
    page = client.get("/exercises?all=1").text
    assert page.count('aria-sort="') == 1
    assert 'aria-sort="ascending"' in page
    assert 'href="/exercises?all=1&amp;sort=name&amp;dir=desc"' in page
    assert 'href="/exercises?all=1&amp;sort=date&amp;dir=desc"' in page
    recent = client.get("/exercises?all=1&sort=date&dir=desc").text
    assert 'aria-sort="descending"' in recent
    assert 'href="/exercises?all=1&amp;sort=date&amp;dir=asc"' in recent
    assert 'href="/exercises?all=1&amp;sort=name&amp;dir=asc"' in recent


def test_the_exercise_list_without_any_sessions_says_so(client, seeded):
    login(client)
    page = client.get("/exercises").text
    assert _listed(page) == []
    assert "Nothing logged yet" in page


def test_an_exercise_history_spans_slots_and_blocks_newest_first(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise(slot="chest", name="Cable Flyes")),),
            sessions=(
                session("2026-09-15", "2026-09-01", "A", entry("dips ", "chest", (10, 20.0))),
                session("2026-09-18", "2026-09-01", "A", entry("Cable Flyes", "chest", (12, 7.5))),
                session("2026-09-22", "2026-09-01", "A", entry("Dips", "chest", (12, 22.5))),
                session("2026-10-30", "2026-10-27", "manual", entry("DIPS", "triceps", (8, 22.5))),
            ),
        )
    )
    login(client)
    response = client.get("/exercise?name=Dips")
    assert response.status_code == 200
    page = response.text

    # Named as most recently typed, whatever case the URL used.
    assert "<title>DIPS · Health</title>" in page
    assert re.findall(r"<td>(\d{4}-\d{2}-\d{2})</td>", page) == [
        "2026-10-30",
        "2026-09-22",
        "2026-09-15",
    ]
    assert "2026-09-18" not in page
    # Its best: 12 at 22.5 beats the later 8 at 22.5.
    assert page.count("▲") == 1
    assert "12 \u00d7 22.5kg ▲" in page
    lower = client.get("/exercise?name=dips").text
    assert (
        lower[lower.index("<table>") : lower.index("</table>")]
        == (page[page.index("<table>") : page.index("</table>")])
    )


def test_a_finisher_history_shows_the_time_or_that_it_was_done(client, seeded):
    login(client)
    client.post("/session/A/1", data={"date": "2026-09-15", "seconds_1": "1:30"})
    client.post("/session/A/1", data={"date": "2026-09-18", "done_1": "1"})
    page = client.get("/exercise?name=Sled%20Push").text

    assert "<th>Time</th>" in page
    assert "<th>Top set</th>" not in page
    assert page.index("2026-09-18") < page.index("<td>1:30</td>")
    assert "<td>done</td>" in page


def _sortable_history(client):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise(slot="chest", name="Cable Flyes")),),
            sessions=(
                session("2026-09-15", "2026-09-01", "A", entry("Dips", "chest", (10, 20.0))),
                session("2026-09-22", "2026-09-01", "A", entry("Dips", "chest", (12, 22.5))),
                session("2026-09-29", "2026-09-01", "A", entry("Dips", "chest", (8, 22.5))),
                session("2026-10-06", "2026-09-01", "A", entry("Dips", "chest", (6, 30.0))),
            ),
        )
    )
    login(client)


def _history_rows(page: str) -> list[tuple[str, str]]:
    return re.findall(r"<td>(\d{4}-\d{2}-\d{2})</td>\s*<td>(.*?)</td>", page, re.S)


def test_a_history_sorts_by_date_oldest_first_when_asked(client, seeded):
    _sortable_history(client)
    page = client.get("/exercise?name=Dips&sort=date&dir=asc").text
    assert _every_dated_row(page) == ["2026-09-15", "2026-09-22", "2026-09-29", "2026-10-06"]


def test_a_history_sorts_by_weight_then_reps_heaviest_first(client, seeded):
    _sortable_history(client)
    page = client.get("/exercise?name=Dips&sort=weight").text
    assert _every_dated_row(page) == ["2026-10-06", "2026-09-22", "2026-09-29", "2026-09-15"]
    page = client.get("/exercise?name=Dips&sort=weight&dir=asc").text
    assert _every_dated_row(page) == ["2026-09-15", "2026-09-29", "2026-09-22", "2026-10-06"]


def test_a_history_with_bad_sort_params_falls_back_to_newest_first(client, seeded):
    _sortable_history(client)
    default = _every_dated_row(client.get("/exercise?name=Dips").text)
    assert default == ["2026-10-06", "2026-09-29", "2026-09-22", "2026-09-15"]
    assert _every_dated_row(client.get("/exercise?name=Dips&sort=x&dir=up").text) == default


def test_sort_params_ignore_case_and_surrounding_space(client, seeded):
    _sortable_history(client)
    page = client.get("/exercise?name=Dips&sort=%20WEIGHT%20&dir=ASC").text
    assert _every_dated_row(page) == ["2026-09-15", "2026-09-29", "2026-09-22", "2026-10-06"]


def test_the_best_marker_and_struggled_flag_stay_with_their_rows_when_sorted(client, seeded):
    _sortable_history(client)
    log, _ = store.load()
    sessions = tuple(
        replace(s, entries=tuple(replace(e, struggled=True) for e in s.entries))
        if s.date == "2026-09-29"
        else s
        for s in log.sessions
    )
    store.save(replace(log, sessions=sessions))
    for query in ("", "&sort=date&dir=asc", "&sort=weight&dir=asc", "&sort=weight"):
        page = client.get("/exercise?name=Dips" + query).text
        marked = [day for day, cell in _history_rows(page) if "▲" in cell]
        flagged = [day for day, cell in _history_rows(page) if "struggled" in cell]
        assert marked == ["2026-10-06"], query
        assert flagged == ["2026-09-29"], query


def test_the_history_headers_are_links_that_flip_the_active_sort(client, seeded):
    _sortable_history(client)
    page = client.get("/exercise?name=Dips").text
    assert 'aria-sort="descending"' in page
    assert 'href="/exercise?name=Dips&amp;sort=date&amp;dir=asc"' in page
    assert 'href="/exercise?name=Dips&amp;sort=weight&amp;dir=desc"' in page
    asc = client.get("/exercise?name=Dips&sort=date&dir=asc").text
    assert 'aria-sort="ascending"' in asc
    assert 'href="/exercise?name=Dips&amp;sort=date&amp;dir=desc"' in asc
    heavy = client.get("/exercise?name=Dips&sort=weight&dir=desc").text
    assert 'href="/exercise?name=Dips&amp;sort=weight&amp;dir=asc"' in heavy


def test_the_sort_links_keep_the_name_slot_and_all_quoted(client, seeded):
    name = "Push / Pull ?#&"
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise(slot="chest", name="Cable Flyes")),),
            sessions=(session("2026-09-15", "2026-09-01", "A", entry(name, "chest", (8, 40.0))),),
        )
    )
    login(client)
    page = client.get("/exercise", params={"name": name, "slot": "chest", "all": "1"}).text
    quoted = "name=Push%20%2F%20Pull%20%3F%23%26&amp;slot=chest&amp;all=1"
    assert f'href="/exercise?{quoted}&amp;sort=date&amp;dir=asc"' in page
    assert f'href="/exercise?{quoted}&amp;sort=weight&amp;dir=desc"' in page


def test_the_time_table_sorts_by_date_through_the_same_header(client, seeded):
    login(client)
    client.post("/session/A/1", data={"date": "2026-09-15", "seconds_1": "1:30"})
    client.post("/session/A/1", data={"date": "2026-09-18", "done_1": "1"})
    page = client.get("/exercise?name=Sled%20Push&sort=date&dir=asc").text
    assert page.index("2026-09-15") < page.index("2026-09-18")
    assert 'href="/exercise?name=Sled%20Push&amp;sort=date&amp;dir=desc"' in page
    assert "sort=weight" not in page


def test_sorting_leaves_the_e1rm_chart_alone(client, seeded):
    _sortable_history(client)
    plain = client.get("/exercise?name=Dips").text
    sorted_ = client.get("/exercise?name=Dips&sort=weight&dir=asc").text
    chart = lambda page: page[page.index("<svg") : page.index("</svg>")]  # noqa: E731
    assert chart(plain) == chart(sorted_)


def test_a_name_with_a_slash_and_markup_round_trips_through_its_link(client, seeded):
    name = "Push / Pull <b>💪</b>?#"
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise(slot="chest", name="Cable Flyes")),),
            sessions=(session("2026-09-15", "2026-09-01", "A", entry(name, "chest", (8, 40.0))),),
        )
    )
    login(client)
    [(href, shown)] = _listed(client.get("/exercises?all=1").text)
    assert shown == "Push / Pull &lt;b&gt;💪&lt;/b&gt;?#"

    page = client.get(href)
    assert page.status_code == 200
    assert "<b>" not in page.text
    assert "8 \u00d7 40kg ▲" in page.text


def test_an_unknown_exercise_is_a_404_with_the_way_back(client, seeded):
    login(client)
    response = client.get("/exercise?name=No%20Such%20Thing")
    assert response.status_code == 404
    assert "Nothing logged for this exercise." in response.text
    assert 'href="/exercises"' in response.text


def test_the_exercise_pages_need_signing_in(client, seeded):
    for path in ("/exercises", "/exercise?name=Cable%20Flyes"):
        response = client.get(path)
        assert response.status_code == 303
        assert response.headers["location"].endswith("/login")


# --- exercise list and history, from the request alone ------------------------


def _every_dated_row(page: str) -> list[str]:
    return re.findall(r"<td>(\d{4}-\d{2}-\d{2})</td>", page)


def test_the_list_is_a_to_z_whatever_the_case_it_was_typed_in(client, seeded):
    names = ["zercher squat", "Bench Press", "arnold press", "Cable Flyes", "deadlift", "Ab Wheel"]
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=tuple(
                session(f"2026-09-{10 + n:02d}", "2026-09-01", "A", entry(name, "chest", (8, 10.0)))
                for n, name in enumerate(names)
            ),
        )
    )
    login(client)
    assert [name for _href, name in _listed(client.get("/exercises?all=1").text)] == [
        "Ab Wheel",
        "arnold press",
        "Bench Press",
        "Cable Flyes",
        "deadlift",
        "zercher squat",
    ]


def test_the_strength_link_reaches_the_list(client, seeded):
    login(client)
    strength = client.get("/strength").text
    href = re.search(r'href="(/exercises)"', strength)
    assert href is not None
    assert client.get(href.group(1)).status_code == 200


def test_every_listed_exercise_links_to_only_its_own_sessions(client, seeded):
    """Four movements interleaved across days, slots and blocks; the same
    date shared by several of them. Each link shows exactly its dates."""
    names = ("Squat", "bench press", "Row", "Overhead Press")
    expected: dict[str, list[str]] = {name: [] for name in names}
    sessions = []
    start = date(2026, 9, 1)
    for n in range(10):
        when = (start + timedelta(days=2 * n)).isoformat()
        picked = (names[n % 4], names[(n + 1) % 4])
        sessions.append(
            session(
                when,
                "2026-09-01" if n < 5 else "2026-10-01",
                "AB"[n % 2],
                *(
                    entry(name, ("legs", "chest")[i], (10, 20.0 + n))
                    for i, name in enumerate(picked)
                ),
            )
        )
        for name in picked:
            expected[name].append(when)
    store.save(Log(blocks=(block("2026-09-01", exercise()),), sessions=tuple(sessions)))
    login(client)

    listed = _listed(client.get("/exercises?all=1").text)
    assert sorted(name for _h, name in listed) == sorted(names)
    for href, name in listed:
        response = client.get(href)
        assert response.status_code == 200, name
        assert f"<title>{name} · Health</title>" in response.text
        assert _every_dated_row(response.text) == sorted(expected[name], reverse=True), name


def test_the_list_counts_and_dates_each_exercise(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session("2026-09-01", "2026-09-01", "A", entry("Squat", "legs", (5, 100.0))),
                session("2026-09-03", "2026-09-01", "B", entry("Row", "back", (8, 50.0))),
                session("2026-09-08", "2026-09-01", "A", entry("Squat", "legs", (5, 102.5))),
                session("2026-09-08", "2026-09-01", "manual", entry("Row", "back", (8, 52.5))),
            ),
        )
    )
    login(client)
    page = client.get("/exercises?all=1").text
    assert re.search(r">Row</a></td>\s*<td>Back</td>\s*<td>2026-09-08</td>\s*<td>2</td>", page)
    assert re.search(r">Squat</a></td>\s*<td>Legs</td>\s*<td>2026-09-08</td>\s*<td>2</td>", page)


def test_the_history_shows_what_was_lifted_each_session(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session(
                    "2026-09-01", "2026-09-01", "A", entry("Squat", "legs", (5, 100.0), (5, 102.5))
                ),
                session("2026-09-08", "2026-09-01", "A", entry("Squat", "legs", (3, 107.5))),
                session("2026-09-15", "2026-09-01", "A", entry("Squat", "legs", (12, 0.0))),
            ),
        )
    )
    login(client)
    page = client.get("/exercise?name=Squat").text
    assert _every_dated_row(page) == ["2026-09-15", "2026-09-08", "2026-09-01"]
    assert "5 \u00d7 102.5kg" in page
    assert "3 \u00d7 107.5kg" in page
    # Bodyweight: still a readable row, not dropped.
    assert "12 \u00d7 0kg" in page


def test_an_exercise_logged_through_the_session_form_is_listed_and_linked(client, seeded):
    """End to end through the public surface: log it, find it, open it."""
    login(client)
    today = date.today().isoformat()
    client.post(
        "/session/manual/extra",
        data={
            "date": today,
            "name": "Face Pulls",
            "slot": "shoulders",
            "reps_0": "15",
            "weight_0": "12.5",
        },
    )
    listed = _listed(client.get("/exercises?all=1").text)
    assert ("/exercise?name=Face%20Pulls&all=1", "Face Pulls") in listed
    page = client.get("/exercise?name=Face%20Pulls").text
    assert today in page
    assert "15 \u00d7 12.5kg" in page


@pytest.mark.parametrize(
    "name",
    [
        "Développé couché",
        "50% Squat",
        "Row #2",
        "Curl?",
        "Push/Pull",
        "a+b",
        "Back\\Ext",
        "Sit-up & twist",
    ],
)
def test_every_awkward_name_opens_its_own_history(client, seeded, name):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session("2026-09-01", "2026-09-01", "A", entry(name, "chest", (8, 40.0))),
                session("2026-09-03", "2026-09-01", "A", entry("Other", "chest", (8, 1.0))),
            ),
        )
    )
    login(client)
    hrefs = [href for href, _shown in _listed(client.get("/exercises?all=1").text)]
    [href] = [h for h in hrefs if h != "/exercise?name=Other&all=1"]
    response = client.get(href)
    assert response.status_code == 200
    assert _every_dated_row(response.text) == ["2026-09-01"]


@pytest.mark.parametrize("name", ["..", "."])
def test_a_dot_name_still_opens_its_own_history(client, seeded, name):
    """A browser resolves /exercises/.. to / before it asks, so the link must
    not be a bare dot segment."""
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(session("2026-09-01", "2026-09-01", "A", entry(name, "chest", (8, 40.0))),),
        )
    )
    login(client)
    [(href, _shown)] = _listed(client.get("/exercises?all=1").text)
    # In a query, not a path: no dot segment for the browser to resolve away.
    assert urlparse(href).path == "/exercise", href
    response = client.get(href)
    assert response.status_code == 200
    assert _every_dated_row(response.text) == ["2026-09-01"]


def test_a_nameless_entry_is_not_listed_and_breaks_nothing(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session(
                    "2026-09-01",
                    "2026-09-01",
                    "A",
                    entry("   ", "chest", (8, 40.0)),
                    entry("Row", "back", (8, 40.0)),
                ),
            ),
        )
    )
    login(client)
    assert [name for _h, name in _listed(client.get("/exercises?all=1").text)] == ["Row"]
    for path in ("/exercise", "/exercise?name=%20%20%20"):
        assert client.get(path).status_code in (404, 307, 308), path


def test_the_exercise_pages_change_nothing(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session("2026-09-01", "2026-09-01", "A", entry("dips ", "chest", (8, 40.0))),
            ),
        )
    )
    before = store.load_raw(store.BLOB_NAME)
    login(client)
    client.get("/exercises")
    client.get("/exercise?name=Dips")
    client.get("/exercise?name=nope")
    assert store.load_raw(store.BLOB_NAME) == before


# --- exercise history, round 2: the URL scheme and the edges ------------------


ODD_NAMES = ("..", ".", "a/b", "#", "?", "&", "a+b", "%", "%2e", "?name=x", "a b", "=")


def test_every_odd_name_in_one_log_links_to_only_its_own_dates(client, seeded):
    """The acceptance list's names side by side: no link may open another's page."""
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=tuple(
                session(f"2026-09-{n + 1:02d}", "2026-09-01", "A", entry(name, "chest", (8, 10.0)))
                for n, name in enumerate(ODD_NAMES)
            ),
        )
    )
    login(client)
    listed = _listed(client.get("/exercises?all=1").text)
    assert len(listed) == len(ODD_NAMES)
    for href, _shown in listed:
        assert urlparse(href).path == "/exercise", href
        assert "#" not in href, href
    by_name = {name: f"2026-09-{n + 1:02d}" for n, name in enumerate(ODD_NAMES)}
    for href, shown in listed:
        response = client.get(href)
        assert response.status_code == 200, href
        dates = _every_dated_row(response.text)
        assert len(dates) == 1, (href, dates)
        [name] = [n for n, d in by_name.items() if d == dates[0]]
        assert f"<title>{_html_escape(name)} · Health</title>" in response.text, (href, shown)


def _html_escape(text: str) -> str:
    return html.escape(text, quote=True)


def test_names_that_differ_only_by_accent_each_open_their_own(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session("2026-09-01", "2026-09-01", "A", entry("Ecarte", "chest", (8, 10.0))),
                session("2026-09-03", "2026-09-01", "A", entry("Écarté", "chest", (8, 12.0))),
            ),
        )
    )
    login(client)
    listed = _listed(client.get("/exercises?all=1").text)
    assert sorted(name for _h, name in listed) == ["Ecarte", "Écarté"]
    for href, name in listed:
        expected = "2026-09-01" if name == "Ecarte" else "2026-09-03"
        assert _every_dated_row(client.get(href).text) == [expected], name


def test_an_exercise_with_and_without_sets_shows_every_date(client, seeded):
    """Complete: a session logged as done, with no sets, still appears."""
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session("2026-09-01", "2026-09-01", "A", entry("Plank", "core", (1, 0.0))),
                session(
                    "2026-09-03",
                    "2026-09-01",
                    "A",
                    Entry(slot="core", exercise="Plank", note="done", seconds=60),
                ),
            ),
        )
    )
    login(client)
    page = client.get("/exercise?name=Plank")
    assert page.status_code == 200
    assert sorted(_every_dated_row(page.text)) == ["2026-09-01", "2026-09-03"]
    assert "1:00" in page.text


def test_a_typed_name_in_the_url_is_escaped_on_the_404(client, seeded):
    login(client)
    response = client.get("/exercise", params={"name": "<script>alert(1)</script>"})
    assert response.status_code == 404
    assert "<script>alert(1)" not in response.text
    assert "&lt;script&gt;" in response.text


def test_the_exercise_list_links_back_to_strength_and_the_history_to_the_list(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(session("2026-09-01", "2026-09-01", "A", entry("Row", "back", (8, 40.0))),),
        )
    )
    login(client)
    assert 'href="/strength"' in client.get("/exercises").text
    assert 'href="/exercises"' in client.get("/exercise?name=Row").text


# --- exercise history by muscle ----------------------------------------------


def _muscle_log() -> Log:
    return Log(
        blocks=(block("2026-09-01", exercise()),),
        sessions=(
            session(
                "2026-09-15",
                "2026-09-01",
                "A",
                entry("Cable Flyes", "chest", (12, 7.5)),
                entry("Squat", "legs", (5, 100.0)),
                entry("Dips", "chest", (10, 20.0)),
            ),
            session(
                "2026-09-17",
                "2026-09-01",
                "manual",
                entry("dips", "triceps", (8, 22.5)),
                entry("Hip Thrust", "Glutes", (10, 60.0)),
                entry("Row", "back", (8, 50.0)),
            ),
            session(
                "2026-09-19", "2026-09-01", "manual", entry("Pallof", "anti rotation", (10, 5.0))
            ),
        ),
    )


def test_exercise_history_opens_on_a_tile_per_muscle_in_slot_order(client, seeded):
    """The log's slot order (the order they're performed), then slots it doesn't
    track A to Z, then every exercise. Slots with nothing logged get no tile."""
    store.save(_muscle_log())
    login(client)
    response = client.get("/exercises")
    assert response.status_code == 200
    page = response.text
    assert "<title>Exercise history · Health</title>" in page
    assert _tiles(page) == [
        ("/exercises?slot=chest", "Chest"),
        ("/exercises?slot=back", "Back"),
        ("/exercises?slot=legs", "Legs"),
        ("/exercises?slot=triceps", "Triceps"),
        ("/exercises?slot=anti%20rotation", "Anti rotation"),
        ("/exercises?slot=Glutes", "Glutes"),
        ("/exercises?all=1", "All exercises"),
    ]
    # Tiles, not the table: the table is one tap in.
    assert "<table" not in page
    for tile in re.findall(r'<a class="tile".*?</a>', page, re.S):
        assert 'viewBox="0 0 24 24"' in tile


def test_a_muscle_lists_only_its_exercises_a_to_z_with_the_same_columns(client, seeded):
    store.save(_muscle_log())
    login(client)
    response = client.get("/exercises?slot=chest")
    assert response.status_code == 200
    page = response.text
    assert "<title>Chest · Health</title>" in page
    assert _listed(page) == [
        ("/exercise?name=Cable%20Flyes&slot=chest", "Cable Flyes"),
        ("/exercise?name=dips&slot=chest", "dips"),
    ]
    # The same row the full list shows: the exercise across every slot, so the
    # count agrees with the page it opens. Named as most recently typed.
    assert re.search(r">dips</a></td>\s*<td>2026-09-17</td>\s*<td>2</td>", page)


def test_an_exercise_trained_under_two_muscles_is_under_each(client, seeded):
    store.save(_muscle_log())
    login(client)
    for slot in ("chest", "triceps"):
        names = [name for _h, name in _listed(client.get(f"/exercises?slot={slot}").text)]
        assert "dips" in names, slot
    assert [n for _h, n in _listed(client.get("/exercises?slot=legs").text)] == ["Squat"]


def test_one_session_with_one_exercise_in_two_muscles_lists_it_under_both(client, seeded):
    """The table merges "ab wheel" and "AB WHEEL" in one session into one row;
    which muscle tiles find it under must not depend on that merge."""
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session(
                    "2026-09-15",
                    "2026-09-01",
                    "manual",
                    entry("ab wheel", "core", (10, 0.0)),
                    entry("AB WHEEL", "abs", (10, 0.0)),
                ),
            ),
        )
    )
    login(client)
    for slot in ("core", "abs"):
        # Named as most recently typed, as everywhere.
        assert [n for _h, n in _listed(client.get(f"/exercises?slot={slot}").text)] == [
            "AB WHEEL"
        ], slot


def test_a_muscle_is_found_however_its_slot_is_cased(client, seeded):
    """One slot typed two ways is one tile, named as the log tracks it."""
    store.save(
        replace(
            _muscle_log(),
            sessions=(
                *_muscle_log().sessions,
                session(
                    "2026-09-21", "2026-09-01", "manual", entry("Pec Deck", "Chest ", (12, 30.0))
                ),
            ),
        )
    )
    login(client)
    assert [label for _h, label in _tiles(client.get("/exercises").text)].count("Chest") == 1
    upper = client.get("/exercises?slot=CHEST")
    assert upper.status_code == 200
    assert "<title>Chest · Health</title>" in upper.text
    assert [n for _h, n in _listed(upper.text)] == ["Cable Flyes", "dips", "Pec Deck"]


def test_all_exercises_is_the_full_list(client, seeded):
    store.save(_muscle_log())
    login(client)
    page = client.get("/exercises?all=1").text
    assert "<title>All exercises · Health</title>" in page
    assert [n for _h, n in _listed(page)] == [
        "Cable Flyes",
        "dips",
        "Hip Thrust",
        "Pallof",
        "Row",
        "Squat",
    ]


@pytest.mark.parametrize("slot", ["shoulders", "nope", "<b>x</b>"])
def test_an_unknown_muscle_is_a_404_with_the_way_back(client, seeded, slot):
    """`shoulders` is a tracked slot with nothing logged in it: no tile, so no page."""
    store.save(_muscle_log())
    login(client)
    response = client.get("/exercises", params={"slot": slot})
    assert response.status_code == 404
    assert "Nothing logged as" in response.text
    assert 'href="/exercises"' in response.text
    assert "<b>x" not in response.text
    assert _listed(response.text) == []


def test_without_any_sessions_there_are_no_muscle_tiles(client, seeded):
    login(client)
    page = client.get("/exercises").text
    assert _tiles(page) == []
    assert "Nothing logged yet" in page


def test_a_blank_slot_or_name_gets_no_tile(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session(
                    "2026-09-15",
                    "2026-09-01",
                    "manual",
                    entry("Row", "  ", (8, 40.0)),
                    entry("  ", "calves", (8, 40.0)),
                    entry("Squat", "legs", (5, 100.0)),
                ),
            ),
        )
    )
    login(client)
    assert [label for _h, label in _tiles(client.get("/exercises").text)] == [
        "Legs",
        "All exercises",
    ]
    # Still in the full list: it just has no muscle to file it under.
    assert "Row" in [n for _h, n in _listed(client.get("/exercises?all=1").text)]


def test_exercises_with_only_blank_slots_still_reach_all_exercises(client, seeded):
    """Regression: with no muscle to tile, the page said "Nothing logged yet"
    and offered no way to the exercises it did have."""
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(session("2026-09-15", "2026-09-01", "manual", entry("Row", " ", (8, 40.0))),),
        )
    )
    login(client)
    page = client.get("/exercises").text
    assert _tiles(page) == [("/exercises?all=1", "All exercises")]
    assert "Nothing logged yet" not in page
    assert [n for _h, n in _listed(client.get("/exercises?all=1").text)] == ["Row"]


def test_each_page_leads_back_to_where_it_was_opened_from(client, seeded):
    store.save(_muscle_log())
    login(client)

    def back(path: str) -> tuple[str, str]:
        found = re.search(
            r'<a class="back" href="([^"]*)"><span class="arrow">&larr;</span> ([^<]*)</a>',
            client.get(path).text,
        )
        assert found is not None, path
        return html.unescape(found.group(1)), found.group(2)

    assert back("/exercises") == ("/strength", "Strength Training")
    assert back("/exercises?slot=chest") == ("/exercises", "Exercise history")
    assert back("/exercises?all=1") == ("/exercises", "Exercise history")
    assert back("/exercise?name=Dips&slot=triceps") == ("/exercises?slot=triceps", "Triceps")
    assert back("/exercise?name=Pallof&slot=ANTI%20ROTATION") == (
        "/exercises?slot=anti%20rotation",
        "Anti rotation",
    )
    assert back("/exercise?name=Dips&all=1") == ("/exercises?all=1", "All exercises")
    # Typed, or a muscle with nothing in it: the tiles.
    assert back("/exercise?name=Dips") == ("/exercises", "Exercise history")
    assert back("/exercise?name=Dips&slot=nope") == ("/exercises", "Exercise history")


def test_following_a_muscle_tile_and_back_round_trips(client, seeded):
    """Tile, muscle list, exercise, and back up the same way."""
    store.save(_muscle_log())
    login(client)
    tiles = dict((label, href) for href, label in _tiles(client.get("/exercises").text))
    muscle = client.get(tiles["Anti rotation"])
    assert muscle.status_code == 200
    [(href, name)] = _listed(muscle.text)
    assert name == "Pallof"
    page = client.get(href).text
    assert "10 \u00d7 5kg" in page
    assert f'href="{tiles["Anti rotation"]}"' in page


@pytest.mark.parametrize("value", ["1", "yes", "x", "0", "%3Cb%3E"])
def test_any_value_of_all_means_all_exercises(client, seeded, value):
    """Regression: `all` was a bool, so anything but 1/true/yes-style values
    returned FastAPI's 422 JSON instead of a page."""
    store.save(_muscle_log())
    login(client)
    response = client.get(f"/exercises?all={value}")
    assert response.status_code == 200
    assert "<title>All exercises · Health</title>" in response.text
    page = client.get(f"/exercise?name=Row&all={value}")
    assert page.status_code == 200
    assert '<a class="back" href="/exercises?all=1">' in page.text


def test_an_empty_all_is_the_tiles(client, seeded):
    store.save(_muscle_log())
    login(client)
    page = client.get("/exercises?all=").text
    assert "<title>Exercise history · Health</title>" in page
    assert '<a class="back" href="/exercises">' in client.get("/exercise?name=Row&all=").text


def test_the_muscle_pages_need_signing_in(client, seeded):
    for path in ("/exercises?slot=chest", "/exercises?all=1"):
        response = client.get(path)
        assert response.status_code == 303
        assert response.headers["location"].endswith("/login")


# --- an exercise's estimated 1RM, and each session against the last ------------


def _chart_points(page: str) -> list[str]:
    """The e1RM chart's points as its aria-label reads them, or [] for no chart."""
    found = re.search(r'<svg class="weekly"[^>]*aria-label="Estimated 1RM: ([^"]*)"', page)
    return found.group(1).split(", ") if found else []


def test_an_exercise_charts_its_estimated_1rm_across_blocks_and_spellings(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()), block("2026-10-01", exercise())),
            sessions=(
                session("2026-09-15", "2026-09-01", "A", entry("dips ", "chest", (10, 20.0))),
                session("2026-09-22", "2026-09-01", "A", entry("Dips", "chest", (12, 20.0))),
                session(
                    "2026-10-02",
                    "2026-10-01",
                    "manual",
                    entry("DIPS", "triceps", (8, 30.0)),
                    entry("dips", "triceps", (6, 20.0)),
                ),
                # Bodyweight, and timed: no estimate, so no point.
                session("2026-10-04", "2026-10-01", "A", entry("Dips", "chest", (15, 0.0))),
                session(
                    "2026-10-06",
                    "2026-10-01",
                    "A",
                    Entry(slot="chest", exercise="Dips", note="done", seconds=60),
                ),
            ),
        )
    )
    login(client)
    page = client.get("/exercise?name=Dips").text
    # Oldest first, one a session, the best of a session's merged spellings:
    # 20 x (1 + 10/30) = 26.7, 20 x 1.4 = 28, 30 x (1 + 8/30) = 38.
    assert _chart_points(page) == ["15 Sep 26.7", "22 Sep 28", "02 Oct 38"]
    assert "38 kg · latest · +43% since the first session" in page
    # Above the table.
    assert page.index('<svg class="weekly"') < page.index("<table>")


@pytest.mark.parametrize(
    "entries",
    [
        # One point: no line to draw.
        (entry("Row", "back", (8, 50.0)),),
        # Bodyweight only: nothing to estimate.
        (entry("Row", "back", (8, 0.0)), entry("Row", "back", (10, 0.0))),
        # Set-less.
        (
            Entry(slot="finisher", exercise="Row", note="done", seconds=90),
            Entry(slot="finisher", exercise="Row", note="done"),
        ),
    ],
)
def test_no_chart_without_two_estimates(client, seeded, entries):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=tuple(
                session(f"2026-09-{n + 1:02d}", "2026-09-01", "A", e) for n, e in enumerate(entries)
            ),
        )
    )
    login(client)
    response = client.get("/exercise?name=Row")
    assert response.status_code == 200
    assert '<svg class="weekly"' not in response.text


def test_the_strength_insight_chart_still_says_this_block(client):
    today = date.today()
    store.save(_strength_log(today))
    login(client)
    assert "latest, this block" in client.get("/insights/strength/e1rm").text


def _vs(page: str) -> list[tuple[str, str, str]]:
    """Each entry on a session page as (name, arrow, label); blanks for none."""
    return [
        (name, arrow, title)
        for name, _span, title, arrow in re.findall(
            r'<a href="/exercise\?name=[^"]*">([^<]*)</a>'
            r'( <span class="vs" role="img" title="([^"]*)" aria-label="[^"]*">([^<]*)</span>)?',
            page,
        )
    ]


def test_a_session_compares_each_top_set_with_the_last_time(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()), block("2026-10-01", exercise())),
            sessions=(
                session("2026-09-01", "2026-09-01", "A", entry("Dips", "chest", (10, 20.0))),
                # More reps at the same weight: up.
                session("2026-09-03", "2026-09-01", "A", entry("dips ", "chest", (12, 20.0))),
                # The same top set: same. Its other sets don't count.
                session(
                    "2026-09-05", "2026-09-01", "A", entry("DIPS", "chest", (12, 20.0), (8, 20.0))
                ),
                # Heavier for fewer reps, in the next block: up.
                session("2026-10-02", "2026-10-01", "A", entry("Dips", "triceps", (6, 25.0))),
                # Lighter: down.
                session("2026-10-04", "2026-10-01", "A", entry("Dips", "chest", (15, 22.5))),
            ),
        )
    )
    login(client)

    def vs(day: str) -> tuple[str, str]:
        [(_name, arrow, label)] = _vs(client.get(f"/sessions/view?date={day}&day=A").text)
        return arrow, label

    assert vs("2026-09-01") == ("", "")
    assert vs("2026-09-03") == ("↑", "up on last time: 10 \u00d7 20kg")
    assert vs("2026-09-05") == ("=", "same as last time: 12 \u00d7 20kg")
    assert vs("2026-10-02") == ("↑", "up on last time: 12 \u00d7 20kg")
    assert vs("2026-10-04") == ("↓", "down on last time: 6 \u00d7 25kg")


def test_one_exercise_typed_two_ways_in_a_session_is_one_row(client, seeded):
    """Regression: "ab wheel" and "AB WHEEL" in one session were two rows,
    each with its own arrow, where every other page shows one."""
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session("2026-09-01", "2026-09-01", "manual", entry("Ab Wheel", "core", (11, 0.0))),
                session(
                    "2026-09-03",
                    "2026-09-01",
                    "manual",
                    entry("ab wheel", "core", (10, 0.0)),
                    entry("AB WHEEL", "core", (12, 0.0)),
                ),
            ),
        )
    )
    login(client)
    page = client.get("/sessions/view?date=2026-09-03&day=manual").text
    assert _vs(page) == [("AB WHEEL", "↑", "up on last time: 11 \u00d7 0kg")]
    assert '10 \u00d7 0kg · <strong title="Top set">12 \u00d7 0kg</strong>' in page


def test_last_time_on_a_shared_date_is_the_one_logged_before(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session("2026-09-15", "2026-09-01", "A", entry("Row", "back", (8, 50.0))),
                session("2026-09-15", "2026-09-01", "manual", entry("Row", "back", (8, 45.0))),
                session("2026-09-10", "2026-09-01", "A", entry("Row", "back", (8, 40.0))),
            ),
        )
    )
    login(client)
    [(_n, arrow, label)] = _vs(client.get("/sessions/view?date=2026-09-15&day=A").text)
    assert (arrow, label) == ("↑", "up on last time: 8 \u00d7 40kg")
    [(_n, arrow, label)] = _vs(client.get("/sessions/view?date=2026-09-15&day=manual").text)
    assert (arrow, label) == ("↓", "down on last time: 8 \u00d7 50kg")


def test_last_time_skips_a_session_without_sets_and_set_less_entries_show_nothing(client, seeded):
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session("2026-09-01", "2026-09-01", "A", entry("Plank", "core", (1, 10.0))),
                session(
                    "2026-09-03",
                    "2026-09-01",
                    "A",
                    Entry(slot="core", exercise="Plank", note="done", seconds=60),
                ),
                session(
                    "2026-09-05",
                    "2026-09-01",
                    "A",
                    entry("plank", "core", (1, 10.0)),
                    entry("Squat", "legs", (5, 100.0)),
                ),
            ),
        )
    )
    login(client)
    assert _vs(client.get("/sessions/view?date=2026-09-03&day=A").text) == [("Plank", "", "")]
    assert _vs(client.get("/sessions/view?date=2026-09-05&day=A").text) == [
        ("plank", "=", "same as last time: 1 \u00d7 10kg"),
        ("Squat", "", ""),
    ]


def _top_set_cells(page: str) -> list[str]:
    return re.findall(r"<td>(\d+ \u00d7 [\d.]+kg(?: ▲)?)</td>", page)


def test_same_date_sessions_read_in_log_order_newest_first(client, seeded):
    """Regression: a reverse sort kept same-date sessions oldest first, so
    `_best` could mark the wrong row."""
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session("2026-09-15", "2026-09-01", "A", entry("Dips", "chest", (10, 20.0))),
                session("2026-09-15", "2026-09-01", "manual", entry("Dips", "chest", (12, 20.0))),
                session("2026-09-15", "2026-09-01", "B", entry("Dips", "chest", (8, 20.0))),
            ),
        )
    )
    login(client)
    assert _top_set_cells(client.get("/exercise?name=Dips").text) == [
        "8 \u00d7 20kg",
        "12 \u00d7 20kg ▲",
        "10 \u00d7 20kg",
    ]


def test_an_exercise_marks_its_best_set_not_every_one_at_its_weight(client, seeded):
    """A weight-only peak would mark every row at one weight; only the first
    session to reach a best is marked."""
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session("2026-09-15", "2026-09-01", "A", entry("Cable Flyes", "chest", (10, 7.5))),
                session("2026-09-22", "2026-09-01", "A", entry("Cable Flyes", "chest", (12, 7.5))),
                session("2026-09-29", "2026-09-01", "A", entry("Cable Flyes", "chest", (12, 7.5))),
                session("2026-10-06", "2026-09-01", "A", entry("Cable Flyes", "chest", (11, 7.5))),
            ),
        )
    )
    login(client)
    assert _top_set_cells(client.get("/exercise?name=Cable%20Flyes").text) == [
        "11 \u00d7 7.5kg",
        "12 \u00d7 7.5kg",
        "12 \u00d7 7.5kg ▲",
        "10 \u00d7 7.5kg",
    ]


def test_one_session_counts_once_however_the_name_was_cased(client, seeded):
    """ "ab wheel" and "AB WHEEL" on one day are one session in the Sessions count."""
    login(client)
    for name in ("ab wheel", "AB WHEEL"):
        client.post(
            "/session/manual/extra",
            data={"date": "2026-09-15", "name": name, "slot": "core", "reps_0": "10"},
        )
    page = client.get("/exercises?all=1").text
    assert len(_listed(page)) == 1
    assert re.search(r"</a></td>\s*<td>Core</td>\s*<td>2026-09-15</td>\s*<td>1</td>", page), page


def test_one_session_is_one_row_with_its_best_and_two_on_one_date_are_two(client, seeded):
    """Spellings merged within a session: its best top set, or one timed row.
    Sessions are (date, day): an A day and a manual day on one date are two."""
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session(
                    "2026-09-15",
                    "2026-09-01",
                    "A",
                    entry("Dips", "chest", (10, 20.0)),
                    entry("dips", "chest", (8, 22.5)),
                ),
                session("2026-09-15", "2026-09-01", "manual", entry("DIPS", "chest", (6, 20.0))),
                session(
                    "2026-09-17",
                    "2026-09-01",
                    "A",
                    Entry(slot="core", exercise="Plank", note="done"),
                    Entry(slot="core", exercise="plank", note="done", seconds=60),
                ),
            ),
        )
    )
    login(client)
    listed = client.get("/exercises?all=1").text
    assert re.search(r">DIPS</a></td>\s*<td>[^<]+</td>\s*<td>2026-09-15</td>\s*<td>2</td>", listed)
    assert re.search(r">plank</a></td>\s*<td>[^<]+</td>\s*<td>2026-09-17</td>\s*<td>1</td>", listed)

    dips = client.get("/exercise?name=dips").text
    assert _top_set_cells(dips) == ["6 \u00d7 20kg", "8 \u00d7 22.5kg ▲"]
    plank = client.get("/exercise?name=plank").text
    assert _every_dated_row(plank) == ["2026-09-17"]
    assert "<td>1:00</td>" in plank


def test_the_set_less_table_is_labelled_only_beside_the_top_sets(client, seeded):
    """Regression: with both, two unlabelled tables sat one under the other."""
    store.save(
        Log(
            blocks=(block("2026-09-01", exercise()),),
            sessions=(
                session("2026-09-01", "2026-09-01", "A", entry("Plank", "core", (1, 0.0))),
                session(
                    "2026-09-03",
                    "2026-09-01",
                    "A",
                    Entry(slot="core", exercise="Plank", note="done", seconds=60),
                    Entry(slot="finisher", exercise="Sled Push", note="done"),
                ),
            ),
        )
    )
    login(client)
    both = client.get("/exercise?name=Plank").text
    label = "Without sets: done, or timed"
    assert both.index(">Top set</a>") < both.index(label) < both.index("<th>Time</th>")
    assert label not in client.get("/exercise?name=Sled%20Push").text


# --- which day is next -------------------------------------------------------


def test_the_next_day_alternates(client, seeded):
    """Twice a week means the day not done last, which is the whole rule."""
    store.save(
        Log(
            blocks=(
                Block(
                    id="2026-09-01",
                    name="Test block",
                    started="2026-09-01",
                    days={
                        "A": Day(label="Tues", exercises=(exercise(),)),
                        "B": Day(label="Thur", exercises=(exercise(),)),
                    },
                ),
            ),
            sessions=(session("2026-09-15", "2026-09-01", "A", entry()),),
        )
    )
    login(client)
    page = client.get("/strength").text
    # First as well as named, so the session to do is the first thing there.
    assert _tiles(page)[:2] == [("/session/B", "Thur · next"), ("/session/A", "Tues")]
    assert re.findall(r'class="tile next" href="([^"]*)"', page) == ["/session/B"]


def test_the_first_session_of_a_block_starts_at_the_first_day(client, seeded):
    login(client)
    assert "Tues · next" in client.get("/strength").text


def test_a_block_with_no_days_still_renders(client):
    """A hand-edited document in the portal can produce one, and a 500 would hide why."""
    store.save(Log(blocks=(Block(id="2026-09-01", name="Empty", started="2026-09-01", days={}),)))
    login(client)
    assert client.get("/strength").status_code == 200


# --- the gate ----------------------------------------------------------------


def test_readiness_passes_when_the_log_can_be_read(client):
    """What the smoke test checks before a release is kept."""
    response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "storage": True}


def test_rotating_the_passcode_logs_the_phone_out(client, seeded, monkeypatch):
    """The useful property of deriving the cookie key from the passcode."""
    login(client)
    assert client.get("/").status_code == 200

    monkeypatch.setenv("APP_PASSCODE", "a-new-passcode")
    settings_module.secret.cache_clear()

    assert client.get("/").status_code == 303


def test_a_cookie_secret_decouples_the_two(client, seeded, monkeypatch):
    """Which is why it exists: rotating the passcode then leaves sessions alone."""
    monkeypatch.setenv("COOKIE_SECRET", "a-signing-key")
    settings_module.settings.cache_clear()
    login(client)

    monkeypatch.setenv("APP_PASSCODE", "a-new-passcode")
    settings_module.secret.cache_clear()

    assert client.get("/").status_code == 200


@pytest.mark.parametrize(
    "cookie",
    [
        # Signed with something else, or edited by hand.
        "1758240000.0000000000000000000000000000000000000000000000000000000000000000",
        # Not a timestamp at all, which must be refused before it is compared.
        "yesterday.abc",
        # Not the shape at all.
        "nonsense",
    ],
)
def test_a_cookie_this_process_did_not_issue_is_refused(client, seeded, cookie):
    login(client)
    # Cleared, not added beside: with two cookies of one name the valid one can
    # win, and an attacker only has the forged one.
    client.cookies.clear()
    client.cookies.set("health_session", cookie)
    assert client.get("/").status_code == 303


def test_a_session_older_than_the_cookie_lifetime_is_refused(client, seeded, monkeypatch):
    """Thirty days by default; this is the check that eventually ends one."""
    login(client)
    monkeypatch.setenv("COOKIE_MAX_AGE_SECONDS", "0")
    settings_module.settings.cache_clear()

    assert client.get("/").status_code == 303


def test_the_gate_can_be_turned_off(monkeypatch, tmp_path):
    """For a local `make run`, and only for that: it defaults on and fails closed."""
    monkeypatch.setenv("REQUIRE_PASSCODE", "false")
    monkeypatch.delenv("APP_PASSCODE", raising=False)
    settings_module.settings.cache_clear()
    settings_module.secret.cache_clear()

    # No passcode configured at all, so a start-up that still resolved one would
    # raise here rather than serve.
    with TestClient(create_app(), base_url="https://testserver", follow_redirects=False) as open_:
        assert open_.get("/").status_code == 200


# --- achievements --------------------------------------------------------------


def test_logging_an_achievement(client, seeded):
    login(client)
    response = client.post(
        "/achievements", data={"date": "2026-09-15", "title": "Ran a 5k", "note": "PB"}
    )
    assert response.status_code == 303

    log, _ = store.load()
    assert len(log.achievements) == 1
    assert log.achievements[0].title == "Ran a 5k"
    assert log.achievements[0].note == "PB"
    assert "Ran a 5k" in client.get("/achievements").text


def test_an_achievement_with_no_title_is_not_recorded(client, seeded):
    login(client)
    client.post("/achievements", data={"date": "2026-09-15", "title": ""})
    assert store.load()[0].achievements == ()


def test_editing_and_deleting_an_achievement(client, seeded):
    login(client)
    client.post("/achievements", data={"date": "2026-09-15", "title": "Ran a 5k"})
    achievement_id = store.load()[0].achievements[0].id

    response = client.post(
        f"/achievements/{achievement_id}",
        data={"date": "2026-09-16", "title": "Ran a 10k", "note": "further than planned"},
    )
    assert response.status_code == 303
    edited = store.load()[0].achievements[0]
    assert edited.title == "Ran a 10k"
    assert edited.date == "2026-09-16"
    assert edited.note == "further than planned"

    response = client.post(f"/achievements/{achievement_id}/delete")
    assert response.status_code == 303
    assert store.load()[0].achievements == ()


def test_editing_an_achievement_with_no_title_does_nothing(client, seeded):
    login(client)
    client.post("/achievements", data={"date": "2026-09-15", "title": "Ran a 5k"})
    achievement_id = store.load()[0].achievements[0].id

    client.post(f"/achievements/{achievement_id}", data={"title": ""})
    assert store.load()[0].achievements[0].title == "Ran a 5k"


def test_deleting_an_unknown_achievement_is_a_no_op(client, seeded):
    login(client)
    assert client.post("/achievements/does-not-exist/delete").status_code == 303


def test_the_achievements_list_is_read_only(client, seeded):
    """No inline editable fields — editing lives on its own page."""
    login(client)
    client.post("/achievements", data={"date": "2026-09-15", "title": "Ran a 5k"})
    page = client.get("/achievements").text
    assert "<input" not in page
    assert 'href="/achievements/new"' in page
    assert "/edit" in page


def test_the_new_achievement_form_renders(client, seeded):
    login(client)
    assert client.get("/achievements/new").status_code == 200


def test_the_edit_achievement_form_is_prefilled(client, seeded):
    login(client)
    client.post("/achievements", data={"date": "2026-09-15", "title": "Ran a 5k", "note": "PB"})
    achievement_id = store.load()[0].achievements[0].id

    page = client.get(f"/achievements/{achievement_id}/edit").text
    assert 'value="Ran a 5k"' in page
    assert 'value="PB"' in page


def test_the_edit_form_for_an_unknown_achievement_goes_back_to_the_list(client, seeded):
    login(client)
    response = client.get("/achievements/does-not-exist/edit")
    assert response.status_code == 303
    assert response.headers["location"] == "/achievements"


def test_achievements_are_listed_newest_first(client, seeded):
    login(client)
    client.post("/achievements", data={"date": "2026-09-01", "title": "Older"})
    client.post("/achievements", data={"date": "2026-09-20", "title": "Newer"})
    page = client.get("/achievements").text
    assert page.index("Newer") < page.index("Older")


# --- goals -----------------------------------------------------------------


def test_adding_and_achieving_a_goal(client, seeded):
    login(client)
    client.post("/goals", data={"title": "Bench press 100kg"})

    log, _ = store.load()
    assert len(log.goals) == 1
    assert log.goals[0].status == "active"
    goal_id = log.goals[0].id

    page = client.get("/goals").text
    assert "Bench press 100kg" in page

    response = client.post(f"/goals/{goal_id}/achieve")
    assert response.status_code == 303
    assert store.load()[0].goals[0].status == "achieved"


def test_achieving_an_unknown_goal_is_a_no_op(client, seeded):
    login(client)
    assert client.post("/goals/does-not-exist/achieve").status_code == 303
    assert store.load()[0].goals == ()


def test_editing_and_deleting_a_goal(client, seeded):
    login(client)
    client.post("/goals", data={"title": "Bench press 100kg"})
    goal_id = store.load()[0].goals[0].id

    response = client.post(
        f"/goals/{goal_id}",
        data={"title": "Bench press 110kg", "target_date": "2027-01-01", "note": "raised it"},
    )
    assert response.status_code == 303
    edited = store.load()[0].goals[0]
    assert edited.title == "Bench press 110kg"
    assert edited.target_date == "2027-01-01"
    assert edited.note == "raised it"
    # Editing must not disturb the status an achieve/resolve action set.
    assert edited.status == "active"

    response = client.post(f"/goals/{goal_id}/delete")
    assert response.status_code == 303
    assert store.load()[0].goals == ()


def test_editing_a_goal_with_no_title_does_nothing(client, seeded):
    login(client)
    client.post("/goals", data={"title": "Bench press 100kg"})
    goal_id = store.load()[0].goals[0].id

    client.post(f"/goals/{goal_id}", data={"title": ""})
    assert store.load()[0].goals[0].title == "Bench press 100kg"


def test_deleting_an_unknown_goal_is_a_no_op(client, seeded):
    login(client)
    assert client.post("/goals/does-not-exist/delete").status_code == 303


def test_the_goals_list_is_read_only(client, seeded):
    login(client)
    client.post("/goals", data={"title": "Bench press 100kg"})
    page = client.get("/goals").text
    assert "<input" not in page
    assert 'href="/goals/new"' in page
    assert "/edit" in page


def test_the_new_goal_form_renders(client, seeded):
    login(client)
    assert client.get("/goals/new").status_code == 200


def test_the_edit_goal_form_is_prefilled(client, seeded):
    login(client)
    client.post("/goals", data={"title": "Bench press 100kg", "note": "3x8"})
    goal_id = store.load()[0].goals[0].id

    page = client.get(f"/goals/{goal_id}/edit").text
    assert 'value="Bench press 100kg"' in page
    assert 'value="3x8"' in page


def test_the_edit_form_for_an_unknown_goal_goes_back_to_the_list(client, seeded):
    login(client)
    response = client.get("/goals/does-not-exist/edit")
    assert response.status_code == 303
    assert response.headers["location"] == "/goals"


def test_goals_are_listed_by_soonest_target_date_first(client, seeded):
    login(client)
    client.post("/goals", data={"title": "No date"})
    client.post("/goals", data={"title": "Later", "target_date": "2027-06-01"})
    client.post("/goals", data={"title": "Sooner", "target_date": "2027-01-01"})
    page = client.get("/goals").text
    assert page.index("Sooner") < page.index("Later") < page.index("No date")


# --- injuries & conditions -----------------------------------------------------


def test_adding_and_resolving_a_condition(client, seeded):
    login(client)
    client.post(
        "/conditions",
        data={"body_part": "lower back", "started": "2026-09-01", "note": "deadlifts"},
    )

    log, _ = store.load()
    assert len(log.conditions) == 1
    assert log.conditions[0].status == "active"
    condition_id = log.conditions[0].id

    page = client.get("/conditions").text
    assert "lower back" in page

    response = client.post(f"/conditions/{condition_id}/resolve")
    assert response.status_code == 303
    resolved = store.load()[0].conditions[0]
    assert resolved.status == "resolved"
    assert resolved.resolved


def test_a_condition_with_no_body_part_is_not_recorded(client, seeded):
    login(client)
    client.post("/conditions", data={"body_part": ""})
    assert store.load()[0].conditions == ()


def test_editing_and_deleting_a_condition(client, seeded):
    login(client)
    client.post(
        "/conditions", data={"body_part": "lower back", "started": "2026-09-01", "note": "gym"}
    )
    condition_id = store.load()[0].conditions[0].id

    response = client.post(
        f"/conditions/{condition_id}",
        data={"body_part": "upper back", "started": "2026-09-02", "note": "deadlifts"},
    )
    assert response.status_code == 303
    edited = store.load()[0].conditions[0]
    assert edited.body_part == "upper back"
    assert edited.started == "2026-09-02"
    assert edited.note == "deadlifts"
    # Editing must not disturb the status a resolve action set.
    assert edited.status == "active"

    response = client.post(f"/conditions/{condition_id}/delete")
    assert response.status_code == 303
    assert store.load()[0].conditions == ()


def test_editing_a_condition_with_no_body_part_does_nothing(client, seeded):
    login(client)
    client.post("/conditions", data={"body_part": "lower back"})
    condition_id = store.load()[0].conditions[0].id

    client.post(f"/conditions/{condition_id}", data={"body_part": ""})
    assert store.load()[0].conditions[0].body_part == "lower back"


def test_deleting_an_unknown_condition_is_a_no_op(client, seeded):
    login(client)
    assert client.post("/conditions/does-not-exist/delete").status_code == 303


def test_the_conditions_list_is_read_only(client, seeded):
    login(client)
    client.post("/conditions", data={"body_part": "lower back"})
    page = client.get("/conditions").text
    assert "<input" not in page
    assert 'href="/conditions/new"' in page
    assert "/edit" in page


def test_the_new_condition_form_renders(client, seeded):
    login(client)
    assert client.get("/conditions/new").status_code == 200


def test_the_edit_condition_form_is_prefilled(client, seeded):
    login(client)
    client.post("/conditions", data={"body_part": "lower back", "note": "deadlifts"})
    condition_id = store.load()[0].conditions[0].id

    page = client.get(f"/conditions/{condition_id}/edit").text
    assert 'value="lower back"' in page
    assert 'value="deadlifts"' in page


def test_the_edit_form_for_an_unknown_condition_goes_back_to_the_list(client, seeded):
    login(client)
    response = client.get("/conditions/does-not-exist/edit")
    assert response.status_code == 303
    assert response.headers["location"] == "/conditions"


def test_conditions_are_listed_most_recently_started_first(client, seeded):
    login(client)
    client.post("/conditions", data={"body_part": "Older", "started": "2026-08-01"})
    client.post("/conditions", data={"body_part": "Newer", "started": "2026-09-15"})
    page = client.get("/conditions").text
    assert page.index("Newer") < page.index("Older")


# --- diet ----------------------------------------------------------------------


def test_the_diet_page_before_anything_is_listed(client, seeded):
    login(client)
    page = client.get("/diet").text
    assert page.count("Nothing listed.") == 2
    assert 'href="/diet/new?kind=food"' in page
    assert 'href="/diet/new?kind=drink"' in page
    assert "earlier description" not in page


@pytest.mark.parametrize("kind, noun", [("food", "Add Food"), ("drink", "Add Drink")])
def test_the_add_form_starts_on_the_kind_asked_for(client, seeded, kind, noun):
    login(client)
    page = client.get(f"/diet/new?kind={kind}").text
    assert noun in page
    assert f'<option value="{kind}" selected>' in page
    assert '<option value="7" selected>' in page
    assert "/delete" not in page


def test_an_unknown_kind_in_the_link_falls_back_to_food(client, seeded):
    login(client)
    assert '<option value="food" selected>' in client.get("/diet/new?kind=snack").text


def test_adding_food_and_drink_lists_each_under_its_own_heading(client, seeded):
    login(client)
    response = client.post(
        "/diet",
        data={"name": "Porridge", "kind": "food", "days_per_week": "7", "amount": "one bowl"},
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/diet"
    client.post("/diet", data={"name": "Toast", "kind": "food", "days_per_week": "2"})
    client.post(
        "/diet", data={"name": "Beer", "kind": "drink", "days_per_week": "0", "note": "weekends"}
    )

    items = {i.name: i for i in store.load()[0].diet_items}
    assert (items["Porridge"].kind, items["Porridge"].days_per_week) == ("food", 7)
    assert items["Porridge"].amount == "one bowl"
    assert (items["Beer"].kind, items["Beer"].days_per_week, items["Beer"].note) == (
        "drink",
        0,
        "weekends",
    )

    page = client.get("/diet").text
    assert (
        page.index(">Food<")
        < page.index("Porridge")
        < page.index("Toast")
        < page.index(">Drinks<")
        < page.index("Beer")
    )
    assert "every day" in page
    assert "2 days a week" in page
    assert "less than weekly" in page


def test_editing_a_diet_item(client, seeded):
    login(client)
    client.post("/diet", data={"name": "Coffee", "kind": "drink", "days_per_week": "7"})
    item_id = store.load()[0].diet_items[0].id

    page = client.get(f"/diet/{item_id}/edit").text
    assert 'value="Coffee"' in page
    assert '<option value="drink" selected>' in page
    assert f'action="/diet/{item_id}/delete"' in page

    client.post(
        f"/diet/{item_id}",
        data={"name": "Coffee", "kind": "drink", "days_per_week": "3", "amount": "1 cup"},
    )
    edited = store.load()[0].diet_items
    assert [(i.id, i.days_per_week, i.amount) for i in edited] == [(item_id, 3, "1 cup")]


def test_a_new_diet_item_s_since_defaults_to_today_and_takes_a_date(client, seeded, monkeypatch):
    monkeypatch.setattr("health.api.routes._today", lambda: date(2026, 9, 15))
    login(client)
    assert 'name="since" value="2026-09-15"' in client.get("/diet/new").text

    client.post("/diet", data={"name": "Coffee", "kind": "drink", "since": "2026-09-01"})
    client.post("/diet", data={"name": "Tea", "kind": "drink", "since": ""})
    items = {i.name: i for i in store.load()[0].diet_items}
    assert (items["Coffee"].since, items["Tea"].since) == ("2026-09-01", "")
    assert "every day &middot; since 2026-09-01" in client.get("/diet").text


def test_a_diet_item_s_since_must_be_a_date(client, seeded):
    login(client)
    response = client.post("/diet", data={"name": "Coffee", "since": "last week"})
    assert response.status_code == 422
    assert store.load()[0].diet_items == ()


def test_changing_how_often_or_how_much_moves_since_to_today(client, seeded, monkeypatch):
    monkeypatch.setattr("health.api.routes._today", lambda: date(2026, 9, 15))
    login(client)
    form = {"name": "Beer", "kind": "drink", "days_per_week": "3", "since": "2026-01-01"}
    client.post("/diet", data=form)
    item_id = store.load()[0].diet_items[0].id

    client.post(f"/diet/{item_id}", data={**form, "note": "with friends"})
    assert store.load()[0].diet_items[0].since == "2026-01-01"

    client.post(f"/diet/{item_id}", data={**form, "days_per_week": "1"})
    assert store.load()[0].diet_items[0].since == "2026-09-15"

    client.post(f"/diet/{item_id}", data={**form, "amount": "2 pints", "since": "2026-09-08"})
    assert store.load()[0].diet_items[0].since == "2026-09-08"


def test_an_edit_without_a_since_field_keeps_the_date(client, seeded):
    login(client)
    client.post("/diet", data={"name": "Coffee", "since": "2026-01-01"})
    item_id = store.load()[0].diet_items[0].id
    client.post(f"/diet/{item_id}", data={"name": "Coffee", "note": "black"})
    assert store.load()[0].diet_items[0].since == "2026-01-01"


def test_stopping_a_diet_item_moves_it_to_the_stopped_list(client, seeded, monkeypatch):
    monkeypatch.setattr("health.api.routes._today", lambda: date(2026, 9, 15))
    login(client)
    client.post("/diet", data={"name": "Beer", "kind": "drink", "since": "2026-01-01"})
    item_id = store.load()[0].diet_items[0].id
    assert f'action="/diet/{item_id}/stop"' in client.get(f"/diet/{item_id}/edit").text

    assert client.post(f"/diet/{item_id}/stop").status_code == 303
    assert store.load()[0].diet_items[0].stopped == "2026-09-15"
    page = client.get("/diet").text
    assert page.index(">Drinks<") < page.index("Nothing listed.", page.index(">Drinks<"))
    assert page.index(">Stopped<") < page.index("Beer")
    assert "2026-01-01 &ndash; 2026-09-15" in page
    assert f'action="/diet/{item_id}/stop"' not in client.get(f"/diet/{item_id}/edit").text

    # Resubmitted: the day it stopped doesn't move.
    monkeypatch.setattr("health.api.routes._today", lambda: date(2026, 9, 20))
    client.post(f"/diet/{item_id}/stop")
    assert store.load()[0].diet_items[0].stopped == "2026-09-15"


def test_a_since_in_the_future_or_after_the_stop_is_refused(client, seeded, monkeypatch):
    monkeypatch.setattr("health.api.routes._today", lambda: date(2026, 9, 15))
    login(client)
    assert client.post("/diet", data={"name": "Tea", "since": "2026-09-16"}).status_code == 422
    client.post("/diet", data={"name": "Beer", "since": "2026-01-01"})
    item_id = store.load()[0].diet_items[0].id
    store.update(lambda log: log.with_diet_item(replace(log.diet_items[0], stopped="2026-06-01")))
    response = client.post(f"/diet/{item_id}", data={"name": "Beer", "since": "2026-07-01"})
    assert response.status_code == 422
    assert store.load()[0].diet_items[0].since == "2026-01-01"


def test_editing_a_stopped_item_corrects_it_without_moving_since(client, seeded, monkeypatch):
    monkeypatch.setattr("health.api.routes._today", lambda: date(2026, 9, 15))
    login(client)
    form = {"name": "Beer", "kind": "drink", "days_per_week": "3", "since": "2026-01-01"}
    client.post("/diet", data=form)
    item_id = store.load()[0].diet_items[0].id
    client.post(f"/diet/{item_id}/stop")
    page = client.get(f"/diet/{item_id}/edit").text
    assert "Stopped 2026-09-15." in page
    assert "moves to today" not in page

    client.post(f"/diet/{item_id}", data={**form, "amount": "2 pints"})
    item = store.load()[0].diet_items[0]
    assert (item.since, item.amount, item.stopped) == ("2026-01-01", "2 pints", "2026-09-15")


def test_still_having_a_stopped_item_puts_it_back(client, seeded, monkeypatch):
    monkeypatch.setattr("health.api.routes._today", lambda: date(2026, 9, 15))
    login(client)
    client.post("/diet", data={"name": "Coffee", "kind": "drink", "since": "2026-01-01"})
    item_id = store.load()[0].diet_items[0].id
    client.post(f"/diet/{item_id}/stop")
    assert f'action="/diet/{item_id}/resume"' in client.get(f"/diet/{item_id}/edit").text

    assert client.post(f"/diet/{item_id}/resume").status_code == 303
    item = store.load()[0].diet_items[0]
    assert (item.since, item.stopped) == ("2026-01-01", "")
    assert ">Stopped<" not in client.get("/diet").text
    # Resubmitted on a current item: nothing to undo.
    assert client.post(f"/diet/{item_id}/resume").status_code == 303
    assert store.load()[0].diet_items[0] == item


def test_deleting_a_diet_item(client, seeded):
    login(client)
    client.post("/diet", data={"name": "Coffee", "kind": "drink"})
    item_id = store.load()[0].diet_items[0].id
    assert client.post(f"/diet/{item_id}/delete").status_code == 303
    assert store.load()[0].diet_items == ()


def test_a_diet_item_with_no_name_is_not_recorded_or_saved(client, seeded):
    login(client)
    client.post("/diet", data={"name": " ", "kind": "food"})
    assert store.load()[0].diet_items == ()
    client.post("/diet", data={"name": "Kept"})
    item_id = store.load()[0].diet_items[0].id
    client.post(f"/diet/{item_id}", data={"name": ""})
    assert store.load()[0].diet_items[0].name == "Kept"


def test_a_diet_item_defaults_to_food_every_day(client, seeded):
    login(client)
    client.post("/diet", data={"name": "Water"})
    item = store.load()[0].diet_items[0]
    assert (item.kind, item.days_per_week) == ("food", 7)


@pytest.mark.parametrize(
    "field, value",
    [("days_per_week", "8"), ("days_per_week", "-1"), ("days_per_week", "often"), ("kind", "x")],
)
def test_a_diet_item_value_no_form_offers_is_refused(client, seeded, field, value):
    login(client)
    response = client.post("/diet", data={"name": "x", field: value})
    assert response.status_code == 422
    assert "Nothing was saved" in response.text
    assert store.load()[0].diet_items == ()


def test_an_unknown_diet_item_is_a_no_op(client, seeded):
    login(client)
    response = client.get("/diet/nope/edit")
    assert response.status_code == 303
    assert response.headers["location"] == "/diet"
    assert client.post("/diet/nope", data={"name": "x"}).status_code == 303
    assert store.load()[0].diet_items == ()


def test_a_description_from_before_the_list_is_shown_until_deleted(client):
    """v0.52.0 saved the diet as a description: it stays visible, to copy into
    the list, rather than vanishing from the page while still in the log."""
    store.save(Log(diet=(diet(id="d1", since="2026-11-22", description="oats", calories=2400),)))
    login(client)
    page = client.get("/diet").text
    assert "Your earlier description" in page
    assert "oats" in page
    assert "~2400 kcal" in page

    assert client.post("/diet/description/d1/delete").status_code == 303
    assert store.load()[0].diet == ()
    assert "earlier description" not in client.get("/diet").text


@pytest.mark.parametrize(
    "path, data",
    [
        ("/diet", {"name": "x"}),
        ("/diet/any", {"name": "x"}),
        ("/diet/any/delete", {}),
        ("/diet/description/any/delete", {}),
        ("/medications", {"name": "x"}),
        ("/medications/any", {"name": "x"}),
        ("/medications/any/stop", {}),
        ("/medications/any/delete", {}),
    ],
)
def test_a_diet_or_medication_write_that_loses_its_race_is_reported(
    client, seeded, monkeypatch, path, data
):
    def conflict(_change):
        raise store.ConflictError("changed underneath")

    login(client)
    monkeypatch.setattr(store, "update", conflict)
    assert client.post(path, data=data).status_code == 409


# --- a form sent without what it needs ------------------------------------------

# Where each form posts, the box it can't do without, and something else typed.
NEEDS = [
    ("achievements", "title", {"date": "2026-09-14", "note": "kept this"}),
    ("goals", "title", {"target_date": "2027-01-01", "note": "kept this"}),
    ("conditions", "body_part", {"started": "2026-09-14", "note": "kept this"}),
    ("diet", "name", {"kind": "drink", "days_per_week": "3", "note": "kept this"}),
    ("medications", "name", {"dose": "5 g", "started": "2026-09-14", "note": "kept this"}),
]


def _refused_form(response, box: str, typed: dict[str, str]) -> None:
    assert response.status_code == 422
    assert "Nothing was saved" in response.text
    attributes = _box(response.text, box)
    assert "required" in attributes
    assert attributes["aria-invalid"] == "true"
    assert f'id="{attributes["aria-describedby"]}"' in response.text
    for name, value in typed.items():
        if name in ("kind", "days_per_week"):
            assert f'<option value="{value}" selected>' in response.text
        else:
            assert _box(response.text, name)["value"] == value


@pytest.mark.parametrize("path, box, typed", NEEDS)
def test_adding_without_what_is_needed_says_so_and_keeps_the_rest(client, seeded, path, box, typed):
    """Regression: it went back to the list as if it had worked."""
    login(client)
    assert "required" in _box(client.get(f"/{path}/new").text, box)
    before = store.load()[0]
    response = client.post(f"/{path}", data={box: "  ", **typed})
    _refused_form(response, box, typed)
    assert f'action="/{path}"' in response.text
    assert store.load()[0] == before


@pytest.mark.parametrize("path, box, typed", NEEDS)
def test_editing_away_what_is_needed_says_so_and_keeps_the_rest(client, seeded, path, box, typed):
    login(client)
    client.post(f"/{path}", data={box: "Before"})
    before = store.load()[0]
    edit = re.search(rf"/{path}/(\w+)/edit", client.get(f"/{path}").text)
    assert edit
    response = client.post(f"/{path}/{edit[1]}", data={box: "", **typed})
    _refused_form(response, box, typed)
    # Still the edit form: sending it again must not add a second one.
    assert f'action="/{path}/{edit[1]}"' in response.text
    assert store.load()[0] == before

    # Deleted elsewhere meanwhile: nothing to edit, so back to the list.
    gone = client.post(f"/{path}/gone", data={box: ""})
    assert (gone.status_code, gone.headers["location"]) == (303, f"/{path}")


# --- medication ----------------------------------------------------------------


def test_adding_and_stopping_a_medication(client, seeded):
    login(client)
    response = client.post(
        "/medications",
        data={
            "name": "Creatine",
            "dose": "5 g",
            "frequency": "daily",
            "started": "2026-09-01",
            "note": "with breakfast",
        },
    )
    assert response.status_code == 303
    log = store.load()[0]
    assert len(log.medications) == 1
    added = log.medications[0]
    assert (added.name, added.dose, added.frequency, added.started, added.status) == (
        "Creatine",
        "5 g",
        "daily",
        "2026-09-01",
        "active",
    )

    page = client.get("/medications").text
    assert "Creatine" in page
    assert "5 g &middot; daily" in page
    assert "with breakfast" in page

    response = client.post(f"/medications/{added.id}/stop")
    assert response.status_code == 303
    stopped = store.load()[0].medications[0]
    assert stopped.status == "stopped"
    assert stopped.stopped
    page = client.get("/medications").text
    assert page.index("Stopped") < page.index("Creatine")


def test_stopping_a_stopped_medication_keeps_the_day_it_stopped(client, seeded):
    """A resubmitted form must not move the stop date."""
    login(client)
    client.post("/medications", data={"name": "Ibuprofen"})
    medication_id = store.load()[0].medications[0].id
    store.update(
        lambda log: log.with_medication(
            replace(log.medications[0], status="stopped", stopped="2026-01-01")
        )
    )
    client.post(f"/medications/{medication_id}/stop")
    assert store.load()[0].medications[0].stopped == "2026-01-01"


def test_medications_are_newest_first_then_a_to_z(client, seeded):
    login(client)
    for name, started in (
        ("Vitamin D", "2026-09-01"),
        ("Creatine", "2026-09-01"),
        ("Magnesium", "2026-10-01"),
    ):
        client.post("/medications", data={"name": name, "started": started})
    page = client.get("/medications").text
    assert page.index("Magnesium") < page.index("Creatine") < page.index("Vitamin D")


def test_a_medication_with_no_name_is_not_recorded(client, seeded):
    login(client)
    client.post("/medications", data={"name": " ", "dose": "5 g"})
    assert store.load()[0].medications == ()


def test_a_medication_may_have_no_start_date(client, seeded):
    login(client)
    client.post("/medications", data={"name": "Vitamin D", "started": ""})
    assert store.load()[0].medications[0].started == ""
    assert "Vitamin D" in client.get("/medications").text


def test_a_medication_start_that_is_not_a_date_is_refused(client, seeded):
    login(client)
    response = client.post("/medications", data={"name": "x", "started": "ages ago"})
    assert response.status_code == 422
    assert store.load()[0].medications == ()


def test_editing_and_deleting_a_medication(client, seeded):
    login(client)
    client.post("/medications", data={"name": "Creatine", "dose": "5 g"})
    medication_id = store.load()[0].medications[0].id

    page = client.get(f"/medications/{medication_id}/edit").text
    assert 'value="Creatine"' in page
    assert f'action="/medications/{medication_id}/delete"' in page

    client.post(
        f"/medications/{medication_id}",
        data={"name": "Creatine monohydrate", "dose": "3 g", "frequency": "daily"},
    )
    edited = store.load()[0].medications[0]
    assert (edited.id, edited.name, edited.dose, edited.frequency) == (
        medication_id,
        "Creatine monohydrate",
        "3 g",
        "daily",
    )

    assert client.post(f"/medications/{medication_id}/delete").status_code == 303
    assert store.load()[0].medications == ()


def test_editing_a_medication_with_no_name_does_nothing(client, seeded):
    login(client)
    client.post("/medications", data={"name": "Creatine"})
    medication_id = store.load()[0].medications[0].id
    client.post(f"/medications/{medication_id}", data={"name": ""})
    assert store.load()[0].medications[0].name == "Creatine"


def test_an_unknown_medication_is_a_no_op(client, seeded):
    login(client)
    response = client.get("/medications/does-not-exist/edit")
    assert response.status_code == 303
    assert response.headers["location"] == "/medications"
    assert client.post("/medications/does-not-exist/stop").status_code == 303
    assert client.post("/medications/does-not-exist", data={"name": "x"}).status_code == 303
    assert store.load()[0].medications == ()


def test_the_new_medication_form_renders(client, seeded):
    login(client)
    page = client.get("/medications/new").text
    assert 'action="/medications"' in page
    assert "Nothing listed." in client.get("/medications").text


# --- Insights: an index, an AI summary, and a heart-rate-zone breakdown -----


def test_the_insights_index_is_gone_and_redirects_home(client, seeded):
    """Its tiles moved under Running, Fitness & recovery and Home; an old
    bookmark lands on Home rather than a 404."""
    login(client)
    response = client.get("/insights", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/"


def _back(page: str) -> tuple[str, str]:
    """A page's back link as (href, label)."""
    found = re.search(
        r'<a class="back" href="([^"]*)"><span class="arrow">&larr;</span> ([^<]*)</a>', page
    )
    assert found is not None
    return found.group(1), found.group(2)


def test_running_opens_its_insights_hr_zones_and_runs_as_tiles(client, seeded):
    login(client)
    page = client.get("/running").text
    assert _tiles(page) == [
        ("/insights/running", "Running insights"),
        ("/insights/hr-zones", "HR zones"),
        ("/running/runs", "Runs"),
    ]
    assert _back(page) == ("/", "Home")
    assert "<title>Running · Health</title>" in page


def test_fitness_opens_its_insights_and_days_as_tiles(client, seeded):
    login(client)
    page = client.get("/fitness").text
    assert _tiles(page) == [
        ("/insights/fitness", "Fitness insights"),
        ("/fitness/days", "Days"),
    ]
    assert _back(page) == ("/", "Home")
    assert "<title>Fitness &amp; recovery · Health</title>" in page


@pytest.mark.parametrize(
    ("path", "back"),
    [
        ("/insights/running", ("/running", "Running")),
        ("/insights/hr-zones", ("/running", "Running")),
        ("/running/runs", ("/running", "Running")),
        ("/insights/fitness", ("/fitness", "Fitness &amp; recovery")),
        ("/fitness/days", ("/fitness", "Fitness &amp; recovery")),
        ("/insights/ai", ("/", "Home")),
    ],
)
def test_each_moved_page_goes_back_to_its_new_parent(client, seeded, path, back):
    login(client)
    response = client.get(path)
    assert response.status_code == 200
    assert _back(response.text) == back


def test_the_ai_insights_page_is_the_weekly_summary(client, seeded):
    login(client)
    page = client.get("/insights/ai").text
    assert "<title>Weekly summary · Health</title>" in page
    assert '<span class="sub">Weekly summary</span>' in page
    assert "AI Insights" not in page
    # Still generates on demand.
    assert '<form method="post" action="/insights/ai"' in page


def test_runs_lists_only_running_activities_newest_first(client, seeded):
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[
                garmin_activity(
                    id="r1", date="2026-09-10", distance_meters=5000, duration_seconds=1500
                ),
                garmin_activity(id="c1", date="2026-09-12", activity_type="cycling"),
                garmin_activity(
                    id="r2",
                    date="2026-09-14",
                    activity_type="treadmill_running",
                    distance_meters=0,
                    avg_hr=0,
                ),
            ],
            days=[],
            keep_since="2020-01-01",
            synced_at="2026-09-15T07:30:00+00:00",
        )
    )
    login(client)
    page = client.get("/running/runs").text
    assert "cycling" not in page
    assert page.index("2026-09-14") < page.index("2026-09-10")
    assert "5.0 km" in page
    assert "25 min" in page
    assert "5:00 /km" in page
    assert "avg 140 bpm" in page
    # A run without a distance has no pace to show, and no heart rate without one.
    treadmill = page[page.index("2026-09-14") : page.index("2026-09-10")]
    assert "/km" not in treadmill
    assert "bpm" not in treadmill
    assert "treadmill running" in treadmill
    assert "Garmin last synced 15 Sep 2026, 07:30 UTC" in page


@pytest.mark.parametrize("meters", [1, 50, 99])
def test_a_run_with_a_gps_dropout_distance_shows_no_distance_or_pace(meters):
    """Regression: 1-99 m showed "0.0 km" and a pace like "500:00 /km"."""
    card = _run_card(garmin_activity(distance_meters=meters, duration_seconds=1800))
    assert card["km"] == ""
    assert card["pace"] == ""


def test_a_run_of_100_m_or_more_shows_distance_and_pace():
    card = _run_card(garmin_activity(distance_meters=100, duration_seconds=30))
    assert card["km"] == "0.1"
    assert card["pace"] == "5:00 /km"


@pytest.mark.parametrize(
    ("seconds", "minutes"), [(0, 0), (1, 1), (45, 1), (89, 1), (90, 2), (1500, 25), (3599, 60)]
)
def test_a_runs_minutes_round_to_the_nearest_and_never_to_zero(seconds, minutes):
    """Regression: `// 60` floored, so 45 s read "0 min" and 3599 s "59 min"."""
    assert _run_card(garmin_activity(duration_seconds=seconds))["minutes"] == minutes


def test_runs_without_any_says_to_sync(client, seeded):
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[garmin_activity(id="c1", activity_type="cycling")],
            days=[],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/running/runs").text
    assert "No runs synced yet" in page
    assert 'href="/garmin"' in page


def test_days_lists_garmin_days_newest_first(client, seeded):
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[garmin_activity(id="c1", activity_type="cycling")],
            days=[
                garmin_day(date="2026-09-14", steps=9000),
                garmin_day(date="2026-09-15", steps=7000),
            ],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/fitness/days").text
    assert page.index("7000 steps") < page.index("9000 steps")
    assert "cycling" not in page
    assert "Never synced yet" in page


def test_days_without_any_says_to_sync(client, seeded):
    login(client)
    page = client.get("/fitness/days").text
    assert "No daily summaries synced yet" in page
    assert 'href="/garmin"' in page


def test_strength_insights_live_under_strength_not_insights(client, seeded):
    """Strength insights live under Strength, at their old URLs."""
    login(client)
    assert ("/insights/strength", "Strength insights") in _tiles(client.get("/strength").text)
    index = client.get("/insights/strength")
    assert index.status_code == 200
    assert (
        '<a class="back" href="/strength"><span class="arrow">&larr;</span> Strength Training</a>'
        in (index.text)
    )
    # Its sections still lead back to it.
    for section in ("e1rm", "volume", "stalled", "records"):
        page = client.get(f"/insights/strength/{section}")
        assert page.status_code == 200, section
        assert '<a class="back" href="/insights/strength">' in page.text, section


def test_ai_insights_page_lists_stored_insights(client, seeded):
    store.update(
        lambda current: current.with_insight(
            insight(summary="Good week overall.", generated_at="2026-09-20")
        )
    )
    login(client)
    page = client.get("/insights/ai").text
    assert "Good week overall." in page
    assert "2026-09-20" in page


def test_ai_insights_page_when_empty(client, seeded):
    login(client)
    assert client.get("/insights/ai").status_code == 200


def test_generate_insight_now_calls_the_model_and_redirects_back(client, seeded, monkeypatch):
    """The button's route, not the scheduled job — mocked the same way test_cli.py mocks it."""
    monkeypatch.setattr(
        "health.insights.generate_insight",
        lambda log: insight(summary="Fresh from the button."),
    )
    login(client)

    response = client.post("/insights/ai", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/insights/ai"
    page = client.get("/insights/ai").text
    assert "Fresh from the button." in page


def test_delete_insight_removes_it_and_redirects_back(client, seeded):
    store.update(lambda current: current.with_insight(insight(id="ins1", summary="Old one.")))
    login(client)

    response = client.post("/insights/ai/ins1/delete", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/insights/ai"
    log, _generation = store.load()
    assert log.insights == ()


def test_chat_page_when_empty(client, seeded):
    login(client)
    page = client.get("/chat").text
    assert 'action="/chat"' in page
    assert "Clear conversation" not in page


@pytest.mark.parametrize("path", ["/chat", "/insights/ai"])
def test_the_ai_pages_name_gemini_as_the_model(client, seeded, path):
    login(client)
    page = client.get(path).text
    assert "live call to Gemini" in page
    assert "DeepSeek" not in page


def test_chat_is_behind_the_gate(client):
    assert client.get("/chat").status_code == 303
    assert client.post("/chat", data={"message": "hi"}).status_code == 303


def test_sending_a_chat_message_saves_both_sides_and_redirects_back(client, seeded, monkeypatch):
    login(client)
    monkeypatch.setattr("health.insights.complete", lambda messages: "Rest up tonight.")

    response = client.post("/chat", data={"message": "Legs are sore"})

    assert response.status_code == 303
    assert response.headers["location"] == "/chat#latest"
    page = client.get("/chat").text
    assert "Legs are sore" in page
    assert "Rest up tonight." in page


def test_a_blank_chat_message_is_not_sent(client, seeded, monkeypatch):
    login(client)
    monkeypatch.setattr(
        "health.insights.complete", lambda messages: pytest.fail("should not be called")
    )

    response = client.post("/chat", data={"message": "   "})

    assert response.status_code == 303
    assert chat.load() == ()


def test_a_failed_chat_reply_is_a_502_and_saves_nothing(client, seeded, monkeypatch):
    login(client)

    def boom(_messages):
        raise OSError("gemini down")

    monkeypatch.setattr("health.insights.complete", boom)

    response = client.post("/chat", data={"message": "hello"})

    assert response.status_code == 502
    assert "Gemini" in response.json()["detail"]
    assert "not saved" in response.json()["detail"]
    assert chat.load() == ()


def test_a_refused_model_call_logs_neither_the_message_nor_googles_answer(
    client, seeded, monkeypatch, caplog
):
    login(client)

    refusal = urllib.error.HTTPError(
        "https://example.com", 400, "Bad Request", Message(), io.BytesIO(b"echo: private words")
    )

    def refused(_request, timeout):
        raise refusal

    monkeypatch.setenv("GCP_PROJECT", "test-project")
    settings_module.settings.cache_clear()
    monkeypatch.setattr("health.insights.google_auth_headers", lambda: {})
    monkeypatch.setattr("urllib.request.urlopen", refused)

    with caplog.at_level("DEBUG"):
        response = client.post("/chat", data={"message": "private words"})
    refusal.close()

    assert response.status_code == 502
    assert "HTTP Error 400" in caplog.text
    assert "private words" not in caplog.text


def test_clearing_the_chat_empties_it(client, seeded):
    login(client)
    chat.save((chat.Message(role="user", content="old", at=""),))

    response = client.post("/chat/clear")

    assert response.status_code == 303
    assert chat.load() == ()


def test_hr_zone_insights_page_shows_minutes_and_percentages(client, seeded):
    store.update(
        lambda current: current.with_garmin_sync(
            # zone 1's 999s is excluded from the totals entirely, so it must
            # not appear in the page and must not water down the percentages.
            activities=[
                garmin_activity(date=date.today().isoformat(), zone_seconds=(999, 120, 60, 0, 0))
            ],
            days=[],
            keep_since="2020-01-01",
            synced_at="2026-09-24T06:00:00+00:00",
        )
    )
    login(client)
    page = client.get("/insights/hr-zones").text
    assert "zone-swatch" in page  # zones 2-5 still render as legend rows
    assert "background: var(--zone-1)" not in page  # zone 1 has no row at all
    assert "2m · 67%" in page  # zone 2: 120s of 180s tracked
    assert "1m · 33%" in page  # zone 3: 60s of 180s tracked
    assert "--pct: 67" in page  # the bar segment's proportional width
    assert "--pct: 33" in page
    assert "114-131 bpm" in page  # zone 2's range, from the activity's own thresholds
    assert "161+ bpm" in page  # zone 5 is open-ended
    assert "Garmin last synced 24 Sep 2026, 06:00 UTC" in page


def test_hr_zone_insights_page_shows_each_zone_as_hr_then_hrr(client, seeded):
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[
                garmin_activity(
                    date=date.today().isoformat(),
                    zone_seconds=(0, 120, 60, 0, 0),
                    zone_low_bpm=(122, 138, 154, 171, 187),
                    max_zone_seconds=(0, 60, 180, 0, 0),
                    max_zone_low_bpm=(102, 122, 142, 162, 183),
                )
            ],
            days=[],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/insights/hr-zones").text

    order = [f"Zone {z} {m}<br>" for z in (2, 3, 4, 5) for m in ("HR", "HRR")]
    positions = [page.index(label) for label in order]
    assert positions == sorted(positions)
    assert "122-141 bpm" in page  # zone 2 HR
    assert "138-153 bpm" in page  # zone 2 HRR
    assert "This week · HR" in page and "This week · HRR" in page
    assert "Last 30 days · HR" in page and "Last 30 days · HRR" in page
    assert "1m · 25%" in page  # zone 2 HR: 60s of 240s
    assert "2m · 67%" in page  # zone 2 HRR: 120s of 180s


def test_a_zone_set_with_nothing_counted_says_so_rather_than_drawing_an_empty_bar(client, seeded):
    """An activity synced before the HR set existed has only the HRR one."""
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[garmin_activity(date=date.today().isoformat())],
            days=[],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/insights/hr-zones").text
    assert page.count("Nothing counted for this period yet") == 2  # HR, this week and 30 days
    assert page.count('class="zonebar"') == 2  # HRR's two bars


def test_hr_zone_insights_page_is_empty_before_any_sync(client, seeded):
    login(client)
    page = client.get("/insights/hr-zones").text
    assert "No heart rate zone data yet" in page


def test_running_insights_page_shows_distance_and_run_counts(client, seeded):
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[
                garmin_activity(id="run1", date=date.today().isoformat(), distance_meters=5230),
                garmin_activity(
                    id="ride1",
                    date=date.today().isoformat(),
                    activity_type="cycling",
                    distance_meters=20000,
                ),
            ],
            days=[],
            keep_since="2020-01-01",
            synced_at="2026-09-24T06:00:00+00:00",
        )
    )
    login(client)
    page = client.get("/insights/running").text
    assert "5.2 km" in page  # the run only — the ride's distance is excluded
    assert "20.0 km" not in page
    assert "1 run" in page
    assert "Garmin last synced 24 Sep 2026, 06:00 UTC" in page
    assert page.count('class="runweek-bar"') == 4  # this week plus the 3 before it
    assert "This week" in page
    assert 'height: 100%"' in page  # this week is the only one with a run, so it's the peak
    assert 'km · 1 run"' in page
    assert 'km · 0 runs"' in page  # the three empty weeks before it


def test_running_insights_page_counts_treadmill_runs_alongside_outdoor_ones(client, seeded):
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[
                garmin_activity(id="run1", date=date.today().isoformat(), distance_meters=5000),
                garmin_activity(
                    id="run2",
                    date=date.today().isoformat(),
                    activity_type="treadmill_running",
                    distance_meters=8000,
                ),
            ],
            days=[],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/insights/running").text
    assert "13.0 km" in page
    assert "2 runs" in page


def test_running_insights_this_week_matches_stat_card_and_chart_bar(client, seeded):
    """This week's stat card and its chart bar must agree on what "this week" means."""
    from datetime import timedelta

    today = date.today()
    monday = today - timedelta(days=today.weekday())
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[garmin_activity(id="run1", date=monday.isoformat(), distance_meters=10000)],
            days=[],
            keep_since="2020-01-01",
            synced_at="2026-09-24T06:00:00+00:00",
        )
    )
    login(client)
    page = client.get("/insights/running").text
    assert "10.0 km" in page  # the stat card's "this week" figure
    assert 'height: 100%"' in page  # the same run is this week's chart bar, and the peak
    assert 'km · 1 run"' in page


def test_running_insights_page_is_empty_before_any_sync(client, seeded):
    login(client)
    page = client.get("/insights/running").text
    assert "No running data yet" in page


def test_fitness_insights_page_shows_current_vo2max_and_lactate_threshold(client, seeded):
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[],
            keep_since="2020-01-01",
            synced_at="2026-09-24T06:00:00+00:00",
            fitness=[
                garmin_fitness(
                    date="2026-09-24",
                    vo2max=52.3,
                    lactate_threshold_bpm=165,
                    lactate_threshold_pace_seconds_per_km=258,
                )
            ],
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    assert "52.3" in page
    assert ">4:18<" in page  # 258s/km formatted
    assert "/km · 165 bpm" in page
    # A figure in the at-a-glance card, not a card of its own.
    assert page.count("Lactate threshold") == 1
    assert page.index("At a glance") < page.index("Lactate threshold")
    assert "as of 24 Sep" in page
    assert "Garmin last synced 24 Sep 2026, 06:00 UTC" in page


def _weeks_of_days(today: date, weeks: int, steps: int, sleep_seconds: int) -> list:
    return [
        garmin_day(
            date=(today - timedelta(days=offset)).isoformat(),
            steps=steps,
            sleep_seconds=sleep_seconds,
        )
        for offset in range(weeks * 7, 0, -1)
    ]


def test_fitness_insights_page_shows_weekly_steps_and_sleep(client, seeded):
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=_weeks_of_days(today, 8, steps=8240, sleep_seconds=7 * 3600 + 12 * 60),
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    # Steps, sleep, and resting HR (the factory's default 55 bpm on every day).
    assert page.count('class="weekly"') == 3
    assert "8,240 a day · past 7 days" in page
    assert "7h 12m a night" in page
    month = client.get("/insights/fitness?span=month").text
    assert "8,240 a day · week of" in month
    assert 'class="chip on" href="/insights/fitness?span=month"' in month
    # An unknown span falls back to the default rather than erroring.
    assert "past 7 days" in client.get("/insights/fitness?span=year").text


def test_fitness_chart_month_averages_finished_weeks_and_skips_missing_days():

    today = date(2026, 10, 23)  # a Friday
    days = [
        garmin_day(date="2026-09-27", sleep_seconds=9 * 3600),  # 4 weeks back: off the chart
        garmin_day(date="2026-09-28", sleep_seconds=6 * 3600),  # 3 weeks back
        garmin_day(date="2026-10-19", sleep_seconds=7 * 3600),  # this week
        garmin_day(date="2026-10-20", sleep_seconds=0),  # unworn: not a zero
        garmin_day(date="2026-10-21", sleep_seconds=8 * 3600),
        garmin_day(date="2026-10-23", sleep_seconds=3600),  # today: unfinished
    ]
    log = Log(garmin_days=tuple(days))
    chart = _fitness_chart(
        log, today, "month", lambda d: d.sleep_seconds / 3600, _hours_label, _hours_tick
    )
    assert [p["label"] for p in chart["points"]] == ["6h 0m", "7h 30m"]
    assert [t["label"] for t in chart["ticks"]] == ["28 Sep", "05 Oct", "12 Oct", "19 Oct"]
    # Two empty weeks between are a gap, not points at zero.
    assert chart["path"].count("M") == 2
    assert chart["headline"] == "7h 30m"
    assert chart["period"] == "week of 19 Oct"
    assert chart["grid"][0]["label"] == "6h"


def test_fitness_chart_week_is_a_point_a_day_for_the_past_seven():

    today = date(2026, 10, 23)  # a Friday
    days = [
        garmin_day(date="2026-10-15", steps=9000),  # eight days back: off the chart
        garmin_day(date="2026-10-16", steps=4000),
        garmin_day(date="2026-10-22", steps=6000),
        garmin_day(date="2026-10-23", steps=100),  # today: unfinished
    ]
    log = Log(garmin_days=tuple(days))
    chart = _fitness_chart(log, today, "week", lambda d: d.steps, _steps_label, _steps_tick)
    assert [t["label"] for t in chart["ticks"]] == ["Fri", "Sat", "Sun", "Mon", "Tue", "Wed", "Thu"]
    assert [p["label"] for p in chart["points"]] == ["4,000", "6,000"]
    assert chart["headline"] == "5,000"
    assert chart["period"] == "past 7 days"
    # The end labels sit on the first and last slots, not off to one side.
    assert chart["ticks"][0]["x"] == chart["points"][0]["x"]
    assert chart["ticks"][-1]["x"] == chart["points"][-1]["x"]


def test_weekly_chart_ticks_round_numbers():
    assert _ticks(0, 8700) == (0, 10000, 5000)
    # Without a floor on the step, a week of sleep within the hour ticks 7.25h.
    assert _ticks(7.1, 7.8, min_step=1) == (7, 8, 1)


def test_fitness_insights_page_charts_resting_hr_stress_vo2max_and_lt(client, seeded):
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                garmin_day(
                    date=(today - timedelta(days=offset)).isoformat(),
                    resting_hr=52,
                    stress_avg=31,
                )
                for offset in range(14, 0, -1)
            ],
            keep_since="2020-01-01",
            fitness=[
                garmin_fitness(
                    date=(today - timedelta(days=offset)).isoformat(),
                    vo2max=52.3,
                    lactate_threshold_bpm=165,
                    lactate_threshold_pace_seconds_per_km=258,
                )
                # Today's reading counts: it is the latest, stamped at sync.
                # 10 days back puts a second calendar week on the month view.
                for offset in (10, 3, 0)
            ],
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    assert "52 bpm · past 7 days" in page
    assert "31 avg · past 7 days" in page
    assert "VO2 max</div>" in page
    assert "52.3  · past 7 days" in page
    assert "165 bpm · past 7 days" in page
    assert "4:18 /km · past 7 days · lower is faster" in page
    month = client.get("/insights/fitness?span=month").text
    assert "4:18 /km · week of" in month


def test_fitness_chart_reads_the_records_it_is_given():
    today = date(2026, 10, 23)
    log = Log(
        garmin_fitness=(
            garmin_fitness(date="2026-10-17", vo2max=50.0),
            garmin_fitness(date="2026-10-23", vo2max=51.0),
        )
    )
    chart = _fitness_chart(
        log,
        today,
        "week",
        lambda f: f.vo2max,
        str,
        str,
        overnight=True,
        records=log.garmin_fitness,
    )
    assert [p["value"] for p in chart["points"]] == [50.0, 51.0]
    # Without `records` it reads `garmin_days`, which is empty here.
    assert _fitness_chart(log, today, "week", lambda d: d.steps, str, str) == {}


def test_fitness_chart_needs_two_points_to_draw_a_line():

    log = Log(garmin_days=(garmin_day(date="2026-10-21", steps=5000),))
    for span in ("week", "month"):
        chart = _fitness_chart(
            log, date(2026, 10, 23), span, lambda d: d.steps, _steps_label, _steps_tick
        )
        assert chart == {}


def test_fitness_insights_page_shows_weekly_overnight_hrv(client, seeded):
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                garmin_day(date=(today - timedelta(days=offset)).isoformat(), hrv_ms=60)
                for offset in range(14, 0, -1)
            ]
            # Last night's reading, dated today: complete, so counted.
            + [garmin_day(date=today.isoformat(), hrv_ms=60, hrv_status="UNBALANCED")],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    assert "Overnight HRV" in page
    assert "60ms a night" in page
    assert "last night Unbalanced" in page
    assert 'class="fitbar"' not in page


def test_fitness_chart_counts_today_for_overnight_values_only():
    today = date(2026, 10, 23)
    days = (
        garmin_day(date="2026-10-14", steps=5000, sleep_seconds=6 * 3600),
        garmin_day(date="2026-10-22", steps=5000, sleep_seconds=6 * 3600),
        garmin_day(date="2026-10-23", steps=1000, sleep_seconds=8 * 3600),
    )
    log = Log(garmin_days=days)
    steps = _fitness_chart(log, today, "month", lambda d: d.steps, _steps_label, _steps_tick)
    sleep = _fitness_chart(
        log,
        today,
        "month",
        lambda d: d.sleep_seconds / 3600,
        _hours_label,
        _hours_tick,
        overnight=True,
    )
    assert steps["headline"] == "5,000"
    assert sleep["headline"] == "7h 0m"
    # Today's sleep is last night's, so the week view ends on today.
    sleep_week = _fitness_chart(
        log,
        today,
        "week",
        lambda d: d.sleep_seconds / 3600,
        _hours_label,
        _hours_tick,
        overnight=True,
    )
    assert sleep_week["points"][-1]["when"] == "Fri 23 Oct"


def test_fitness_insights_page_shows_at_a_glance_from_the_latest_day(client, seeded):
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                garmin_day(
                    date="2026-09-24",
                    steps=9500,
                    resting_hr=48,
                    sleep_seconds=27300,  # 7h 35m
                    sleep_score=85,
                    stress_avg=31,
                )
            ],
            keep_since="2020-01-01",
            fitness=[garmin_fitness(date="2026-09-24", vo2max=52.3)],
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    assert "9,500" in page
    assert "48" in page and "bpm" in page
    assert "31" in page
    assert "52.3" in page
    assert "as of 24 Sep" in page


def test_fitness_insights_page_shows_at_a_glance_from_day_data_alone(client, seeded):
    """VO2max and the day's own stats can come from different syncs — a
    missing fitness reading must not hide steps/HR/sleep/stress."""
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[garmin_day(date="2026-09-24", steps=4000, resting_hr=50)],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    assert "4,000" in page
    assert "No fitness data yet" not in page


def test_fitness_insights_at_a_glance_is_yesterday_not_today(client, seeded):
    """Today is unfinished - a morning sync has a resting HR and little else."""
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                garmin_day(date=(today - timedelta(days=1)).isoformat(), steps=9500),
                garmin_day(date=today.isoformat(), steps=0, resting_hr=40),
            ],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    assert "9,500" in page
    assert f"as of {(today - timedelta(days=1)):%d %b}" in page


def test_fitness_insights_at_a_glance_sleep_is_last_night(client, seeded):
    """Garmin dates a night by the morning it ends: today's record is last
    night, and yesterday's is the night before, which must not be shown."""
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                garmin_day(
                    date=(today - timedelta(days=1)).isoformat(),
                    sleep_seconds=31980,  # 8h 53m
                    sleep_score=82,
                ),
                garmin_day(date=today.isoformat(), sleep_seconds=29340, sleep_score=85),  # 8h 9m
            ],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    assert "8h 9m" in page
    assert "score 85" in page
    assert "score 82" not in page


def test_fitness_insights_at_a_glance_sleep_is_blank_before_last_night_syncs(client, seeded):
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                garmin_day(
                    date=(today - timedelta(days=1)).isoformat(),
                    steps=9500,
                    sleep_seconds=31980,
                    sleep_score=82,
                )
            ],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    assert "9,500" in page
    assert "score 82" not in page


def test_fitness_insights_page_is_empty_before_any_sync(client, seeded):
    login(client)
    page = client.get("/insights/fitness").text
    assert "No fitness data yet" in page


# --- Garmin sync: a cut-down browser for the last 30 days of synced data -----


def test_garmin_page_lists_synced_activities_and_days(client, seeded):
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[garmin_activity(id="a1", activity_type="cycling")],
            days=[garmin_day(date="2026-09-15", steps=9000)],
            keep_since="2020-01-01",
            synced_at="2026-09-15T07:30:00+00:00",
        )
    )
    login(client)
    activities_page = client.get("/garmin").text
    assert "cycling" in activities_page
    assert "9000 steps" not in activities_page  # days is a separate view
    assert "Last synced 15 Sep 2026, 07:30 UTC" in activities_page

    # Days moved to Fitness & recovery; Garmin keeps sync and the activity list.
    assert 'href="/garmin?view=days"' not in activities_page
    days_page = client.get("/fitness/days").text
    assert "9000 steps" in days_page
    assert "cycling" not in days_page


def test_garmin_days_view_redirects_to_fitness_days(client, seeded):
    login(client)
    response = client.get("/garmin?view=days", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/fitness/days"
    # Any other view is the activity list, as before.
    assert client.get("/garmin?view=nonsense").status_code == 200


def test_garmin_page_filters_activities_by_type(client, seeded):
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[
                garmin_activity(id="a1", activity_type="cycling"),
                garmin_activity(id="a2", activity_type="running"),
            ],
            days=[],
            keep_since="2020-01-01",
        )
    )
    login(client)

    all_page = client.get("/garmin").text
    assert "cycling" in all_page
    assert "running" in all_page

    running_page = client.get("/garmin?activity_type=running").text
    assert '<div class="name">running</div>' in running_page
    assert '<div class="name">cycling</div>' not in running_page

    empty_page = client.get("/garmin?activity_type=swimming").text
    assert "No swimming activities synced yet." in empty_page


def test_garmin_type_chips_encode_the_type_in_their_link(client, seeded):
    """A type that isn't URL-safe still filters to itself, not a mangled query."""
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[garmin_activity(id="a1", activity_type="open water&swim")],
            days=[],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/garmin").text
    assert 'href="/garmin?activity_type=open%20water%26swim"' in page
    filtered = client.get("/garmin?activity_type=open%20water%26swim").text
    assert "No open water&amp;swim activities" not in filtered
    assert '<div class="name">open water&amp;swim</div>' in filtered


def test_garmin_page_when_empty(client, seeded):
    login(client)
    page = client.get("/garmin").text
    assert "Never synced yet" in page


def test_the_garmin_page_shows_the_age_from_the_garmin_profile(client, seeded):
    store.save(Log(birth_date="1986-03-14"))
    login(client)
    page = client.get("/garmin").text
    assert (
        f"age {Log(birth_date='1986-03-14').age_on(date.today())}, from your Garmin profile" in page
    )


def test_the_garmin_page_shows_no_age_before_a_sync_has_read_it(client, seeded):
    login(client)
    assert "from your Garmin profile" not in client.get("/garmin").text


def test_sync_garmin_now_calls_garmin_and_redirects_back(client, seeded, monkeypatch):
    # Today: the sync drops anything past the retention window.
    synced_activity = garmin_activity(
        id="a1", date=date.today().isoformat(), activity_type="swimming"
    )
    monkeypatch.setattr("health.garmin.sync_garmin", lambda: ([synced_activity], [], [], ""))
    login(client)

    response = client.post("/garmin/sync", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/garmin"
    page = client.get("/garmin").text
    assert "swimming" in page
    assert "Last synced" in page


def test_sync_garmin_now_reports_a_friendly_error_when_garmin_is_unreachable(
    client, seeded, monkeypatch
):
    def _boom() -> tuple[list, list, list]:
        raise RuntimeError("Garmin said no")

    monkeypatch.setattr("health.garmin.sync_garmin", _boom)
    login(client)

    response = client.post("/garmin/sync")

    assert response.status_code == 502
    assert "could not reach Garmin" in response.json()["detail"]
    # Nothing was recorded, so an unrelated read is unaffected.
    log, _generation = store.load()
    assert log.garmin_synced_at == ""


def test_request_values_cannot_forge_log_lines():
    """A line break in a form field must not start a new log line.

    Without it an exercise named "Squat\\nINFO recorded Deadlift" would write a
    second, forged-looking entry into the logs.
    """
    from health.api.routes import _loggable

    assert _loggable("Squat\r\nINFO forged") == "SquatINFO forged"
    assert _loggable("2026-10-14") == "2026-10-14"


def _baseline_days(today: date, days: int = 14, **fields) -> list:
    """`days` nights before today alternating around a mean, so the band is real."""
    hrv, resting_hr, sleep_score = (
        fields.get("hrv_ms", 60),
        fields.get("resting_hr", 50),
        fields.get("sleep_score", 80),
    )
    return [
        garmin_day(
            date=(today - timedelta(days=offset)).isoformat(),
            hrv_ms=hrv + (3 if offset % 2 else -3),
            resting_hr=resting_hr + (2 if offset % 2 else -2),
            sleep_score=sleep_score + (5 if offset % 2 else -5),
        )
        for offset in range(days, 0, -1)
    ]


def test_recovery_reads_last_night_against_the_previous_month():
    today = date(2026, 10, 23)
    log = Log(
        garmin_days=tuple(
            [
                *_baseline_days(today),
                garmin_day(date="2026-10-23", hrv_ms=70, resting_hr=51, sleep_score=60),
            ]
        )
    )
    card = _recovery(log, today)
    by_label = {s["label"]: s for s in card["signals"]}
    assert by_label["HRV"]["state"] == "better"
    assert by_label["HRV"]["normal"] == "57-63"
    assert by_label["Resting HR"]["state"] == "normal"
    assert by_label["Sleep score"]["state"] == "worse"
    assert card["verdict"] == "Normal"
    assert card["as_of"] == "23 Oct"


def test_recovery_high_resting_hr_and_low_hrv_say_take_it_easy():
    today = date(2026, 10, 23)
    log = Log(
        garmin_days=tuple(
            [
                *_baseline_days(today),
                garmin_day(date="2026-10-23", hrv_ms=45, resting_hr=58, sleep_score=80),
            ]
        )
    )
    card = _recovery(log, today)
    assert [s["state"] for s in card["signals"]] == ["worse", "worse", "normal"]
    assert card["verdict"] == "Take it easy"


def test_recovery_better_and_nothing_worse_is_recovered():
    today = date(2026, 10, 23)
    log = Log(
        garmin_days=tuple(
            [
                *_baseline_days(today),
                garmin_day(date="2026-10-23", hrv_ms=60, resting_hr=45, sleep_score=80),
            ]
        )
    )
    assert _recovery(log, today)["verdict"] == "Recovered"


def test_recovery_needs_last_night_and_a_week_of_baseline():
    today = date(2026, 10, 23)
    # No reading dated today: nothing to judge.
    assert _recovery(Log(garmin_days=tuple(_baseline_days(today))), today) == {}
    # Six nights is not enough of a baseline for any signal.
    short = [*_baseline_days(today, days=6), garmin_day(date="2026-10-23", hrv_ms=60)]
    assert _recovery(Log(garmin_days=tuple(short)), today) == {}


def test_recovery_ignores_unworn_nights_and_older_than_a_month():
    today = date(2026, 10, 23)
    days = [
        # 31 days back: outside the baseline, would otherwise drag the mean.
        garmin_day(date="2026-09-22", hrv_ms=200),
        *_baseline_days(today, hrv_ms=60),
        # An unworn night reads 0 and is not a reading.
        garmin_day(date="2026-10-22", hrv_ms=0, resting_hr=0, sleep_score=0),
        garmin_day(date="2026-10-23", hrv_ms=60, resting_hr=50, sleep_score=80),
    ]
    card = _recovery(Log(garmin_days=tuple(days)), today)
    assert {s["label"]: s["normal"] for s in card["signals"]}["HRV"] == "57-63"
    assert card["verdict"] == "Normal"


def test_recovery_band_is_at_least_one_either_side():
    today = date(2026, 10, 23)
    days = [
        garmin_day(date=(today - timedelta(days=offset)).isoformat(), resting_hr=50)
        for offset in range(10, 0, -1)
    ] + [garmin_day(date=today.isoformat(), resting_hr=51)]
    card = _recovery(Log(garmin_days=tuple(days)), today)
    assert card["signals"] == [
        {"label": "Resting HR", "value": 51, "unit": "bpm", "state": "normal", "normal": "49-51"}
    ]


def test_recovery_card_tops_fitness_and_recovery(client, seeded):
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                *_baseline_days(today),
                garmin_day(date=today.isoformat(), hrv_ms=45, resting_hr=58, sleep_score=80),
            ],
            keep_since="2020-01-01",
        )
    )
    login(client)
    fitness = client.get("/fitness").text
    assert 'class="recovery-verdict take-it-easy">Take it easy<' in fitness
    assert fitness.index("recovery-verdict") < fitness.index('class="tiles"')
    assert "normal 57-63" in fitness
    # One place for it: the fitness insights page below no longer repeats it.
    insights = client.get("/insights/fitness").text
    assert "recovery-verdict" not in insights
    assert "At a glance" in insights


def test_recovery_card_is_hidden_without_last_night(client, seeded):
    login(client)
    page = client.get("/fitness").text
    assert "recovery-verdict" not in page
    assert _tiles(page)  # the tiles still show


def test_fitness_insights_page_charts_max_hr_and_shows_it_beside_resting(client, seeded):
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                garmin_day(
                    date=(today - timedelta(days=offset)).isoformat(),
                    resting_hr=52,
                    max_hr=168,
                )
                for offset in range(14, -1, -1)
            ],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    assert "Max HR" in page
    assert "168 bpm · past 7 days" in page
    assert "bpm · max 168" in page
    days = client.get("/fitness/days").text
    assert "max HR 168" in days


def test_fitness_insights_glance_shows_body_battery_readiness_and_load(client, seeded):
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                garmin_day(
                    date=(today - timedelta(days=1)).isoformat(),
                    body_battery_high=88,
                    body_battery_low=21,
                ),
                garmin_day(
                    date=today.isoformat(),
                    training_readiness=77,
                    training_readiness_level="HIGH",
                ),
            ],
            keep_since="2020-01-01",
            fitness=[garmin_fitness(date=today.isoformat(), acute_load=600, chronic_load=380)],
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    assert ">88<" in page
    assert "high · low 21" in page
    assert ">77<" in page
    assert ">High<" in page
    # 600 / 380 = 1.58: above 1.5, a jump in load.
    assert ">1.6<" in page


def test_load_balance_bands():
    from health.api.routes import _load_balance

    def level(acute, chronic):
        return _load_balance(garmin_fitness(acute_load=acute, chronic_load=chronic))

    assert level(300, 400) == {"load_ratio": "0.8", "load_level": "Low"}
    assert level(400, 400)["load_level"] == "Optimal"
    assert level(610, 400)["load_level"] == "High"
    assert level(0, 400) == {"load_ratio": "", "load_level": ""}
    assert _load_balance(None) == {"load_ratio": "", "load_level": ""}


def test_intensity_minutes_count_this_calendar_week_including_today():
    from health.api.routes import _intensity_week

    today = date(2026, 10, 23)  # a Friday
    log = Log(
        garmin_days=(
            garmin_day(date="2026-10-18", intensity_minutes=500),  # last Sunday: off
            garmin_day(date="2026-10-19", intensity_minutes=40),
            garmin_day(date="2026-10-21", intensity_minutes=60),
            garmin_day(date="2026-10-23", intensity_minutes=20),  # today: counts
        )
    )
    assert _intensity_week(log, today) == {"minutes": 120, "goal": 150, "pct": 80}
    assert _intensity_week(Log(), today) == {}


def test_fitness_insights_page_shows_intensity_and_new_trend_charts(client, seeded):
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                garmin_day(
                    date=(today - timedelta(days=offset)).isoformat(),
                    body_battery_high=80,
                    training_readiness=70,
                    weight_grams=80500,
                    intensity_minutes=200,
                )
                for offset in range(14, -1, -1)
            ],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    assert "of 150 this week · goal met" in page
    assert "80 peak · past 7 days" in page
    assert "Training readiness" in page
    assert "80.5 kg · past 7 days" in page


# --- strength insights --------------------------------------------------------


def _strength_log(today: date) -> Log:
    """A block started three weeks back: squats climbing, flyes stalled."""
    started = (today - timedelta(weeks=2, days=today.weekday())).isoformat()
    squat = exercise(slot="legs", name="Back Squat", rep_low=6, rep_high=8, increment=5)
    flyes = exercise(slot="chest", name="Cable Flyes", rep_low=10, rep_high=12)

    def day(offset: int) -> str:
        return (today - timedelta(days=offset)).isoformat()

    return Log(
        slots=("chest", "legs"),
        blocks=(block(started, squat, flyes, started=started),),
        sessions=(
            # An older block's squat: a heavier best, so the first squat in
            # this block is not a record.
            session("2026-01-05", "old", "A", entry("Back Squat", "legs", (5, 120.0))),
            session(
                day(14),
                started,
                "A",
                entry("Back Squat", "legs", (8, 100.0), (6, 100.0)),
                entry("Cable Flyes", "chest", (12, 10.0)),
            ),
            session(
                day(7),
                started,
                "A",
                entry("Back Squat", "legs", (8, 105.0)),
                entry("Cable Flyes", "chest", (10, 12.5)),
            ),
            session(
                day(0),
                started,
                "A",
                entry("Back Squat", "legs", (8, 120.0)),
                # Below the bottom of the range: the session screen's stall.
                entry("Cable Flyes", "chest", (8, 12.5)),
            ),
        ),
    )


def test_e1rm_is_epley_and_zero_for_an_unloaded_set():
    from health.api.routes import _e1rm

    assert _e1rm(SetLog(reps=8, weight=105.0)) == pytest.approx(133.0)
    assert _e1rm(SetLog(reps=10, weight=0.0)) == 0.0


def test_e1rm_by_exercise_is_the_current_block_only_in_slot_order():
    from health.api.routes import _e1rm_by_exercise

    log = _strength_log(date(2026, 10, 23))
    by_exercise = _e1rm_by_exercise(log, log.current_block)
    assert list(by_exercise) == ["Cable Flyes", "Back Squat"]
    # The old block's 120kg x 5 is not on this block's line.
    assert [round(p["e1rm"], 1) for p in by_exercise["Back Squat"]] == [126.7, 133.0, 152.0]


def test_e1rm_never_joins_two_movements_sharing_a_slot():
    from health.api.routes import _e1rm_by_exercise

    started = "2026-10-05"
    log = Log(
        blocks=(block(started),),
        sessions=(
            session("2026-10-06", started, "A", entry("Squat", "legs", (5, 100.0))),
            session("2026-10-08", started, "B", entry("Step Ups", "legs", (8, 20.0))),
        ),
    )
    assert set(_e1rm_by_exercise(log, log.current_block)) == {"Squat", "Step Ups"}


def test_volume_is_reps_times_weight_per_calendar_week():
    from health.api.routes import _volume_chart

    today = date(2026, 10, 23)
    chart = _volume_chart(_strength_log(today), today)
    # This week: 8 x 120 + 8 x 12.5.
    assert chart["headline"] == "1,060"
    assert chart["period"] == "this week"
    assert _volume_chart(Log(), today) == {}


def test_adherence_counts_this_blocks_sessions_against_its_days():
    from health.api.routes import _adherence

    today = date(2026, 10, 23)
    log = _strength_log(today)
    # Week 3 of the block, one day a week: 3 expected, 3 done.
    assert _adherence(log, log.current_block, today) == {
        "done": 3,
        "expected": 3,
        "pct": 100,
        "this_week": 1,
        "per_week": 1,
    }
    assert _adherence(Log(), None, today) == {}


def test_stalled_uses_the_session_screens_rule():
    from health.api.routes import _stalled

    log = _strength_log(date(2026, 10, 23))
    stalled = _stalled(log, log.current_block)
    assert [s["exercise"] for s in stalled] == ["Cable Flyes"]
    assert len(stalled[0]["reasons"]) == 1 and "below 10" in stalled[0]["reasons"][0]


def test_a_movement_on_both_days_stalls_once():
    """One movement has one last outing: listed once, not once per day."""
    from dataclasses import replace

    from health.api.routes import _stalled

    log = _strength_log(date(2026, 10, 23))
    current = log.current_block
    assert current is not None
    day = current.days["A"]
    both_days = replace(current, days={"A": day, "B": replace(day, label="Thur")})
    stalled = _stalled(log, both_days)
    assert [s["exercise"] for s in stalled] == ["Cable Flyes"]


def test_recent_prs_beat_every_earlier_session_across_blocks():
    from health.api.routes import _recent_prs

    today = date(2026, 10, 23)
    prs = _recent_prs(_strength_log(today), today)
    # Squat: 126.7 (below the old block's 140) then 133 (still below), then 152.
    # Flyes: 14 then 16.7 (a record), then 15.8 (not).
    assert [(p["exercise"], p["e1rm"]) for p in prs] == [
        ("Back Squat", "152"),
        ("Cable Flyes", "16.7"),
    ]
    assert prs[0]["previous"] == "140"
    assert prs[0]["set"] == "8 x 120kg"


def test_strength_insights_page_is_a_tile_per_section(client):
    today = date.today()
    store.save(_strength_log(today))
    login(client)
    page = client.get("/insights/strength").text
    assert "3 <span" in page and "of 3 so far" in page
    for section in ("e1rm", "volume", "stalled", "records"):
        assert f'class="tile" href="/insights/strength/{section}"' in page
    # Each tile leads with its number: two movements, one stall, two records.
    for stat, label in (("2", "Estimated 1RM"), ("1", "Stalled"), ("2", "Records")):
        assert re.search(rf'<span class="stat">{stat}</span>\s*<span>{label}</span>', page)
    # The detail lives behind the tiles, not on the index.
    assert "Epley" not in page and "/achievements/new" not in page


def test_strength_e1rm_page_switches_movement_in_place(client):
    today = date.today()
    store.save(_strength_log(today))
    login(client)
    page = client.get("/insights/strength/e1rm").text
    assert 'href="/insights/strength"' in page  # back to the tiles
    # Switching movement replaces the history entry (base.html's handler).
    assert '<div class="chips" data-replace>' in page
    assert 'class="chip on" href="/insights/strength/e1rm?exercise=Cable%20Flyes"' in page
    squat = client.get("/insights/strength/e1rm?exercise=Back%20Squat").text
    assert "+20% since the first session" in squat
    # An unknown movement falls back to the first one rather than erroring.
    assert (
        'class="chip on" href="/insights/strength/e1rm?exercise=Cable%20Flyes"'
        in client.get("/insights/strength/e1rm?exercise=nope").text
    )


def test_strength_section_pages_show_their_detail(client):
    today = date.today()
    store.save(_strength_log(today))
    login(client)
    assert '<svg class="weekly"' in client.get("/insights/strength/volume").text
    stalled = client.get("/insights/strength/stalled").text
    assert 'class="reason stalled"' in stalled
    records = client.get("/insights/strength/records").text
    assert "/achievements/new?title=PR%3A%20Back%20Squat%208%20x%20120kg" in records


def test_an_unknown_strength_section_is_a_404(client):
    store.save(_strength_log(date.today()))
    login(client)
    assert client.get("/insights/strength/nope").status_code == 404


def test_strength_insights_page_before_any_session_shows_adherence_only(client, seeded):
    login(client)
    page = client.get("/insights/strength").text
    # The seeded block is long past its 8 weeks: expected stops at 8 sessions.
    assert "0 <span" in page and "of 8 so far" in page
    assert "nothing loaded yet" in page and "nothing stalled" in page
    assert "No new bests in the last 30 days" in client.get("/insights/strength/records").text
    assert "No loaded sets this block yet" in client.get("/insights/strength/e1rm").text
    assert "Nothing logged this block" in client.get("/insights/strength/stalled").text


def test_strength_insights_page_is_empty_before_any_block(client):
    store.save(Log())
    login(client)
    assert "Nothing logged yet" in client.get("/insights/strength").text
    assert "No sets in the last 4 weeks" in client.get("/insights/strength/volume").text


def test_new_achievement_form_takes_a_prefill(client, seeded):
    login(client)
    page = client.get("/achievements/new?title=PR%3A%20Squat&when=2026-10-20").text
    assert 'value="PR: Squat"' in page
    assert 'value="2026-10-20"' in page


def _trend_row(log: Log, today: date, label: str) -> dict:
    return next(t for t in _trends(log, today) if t["label"] == label)


def test_trends_show_yesterday_and_both_averages_against_the_period_before():
    today = date(2026, 10, 23)
    # 8000 steps a day for the 4 weeks before last, then 10000 a day since.
    log = Log(
        garmin_days=tuple(
            garmin_day(
                date=(today - timedelta(days=offset)).isoformat(),
                steps=10000 if offset <= 28 else 8000,
            )
            for offset in range(56, -1, -1)
        )
    )
    steps = _trend_row(log, today, "Steps")
    assert steps["yesterday"] == "10,000"
    # The week before was 10000 too: flat. The 4 weeks before were 8000.
    assert steps["week"] == {"value": "10,000", "change": "flat", "arrow": "", "pct": ""}
    assert steps["month"] == {"value": "10,000", "change": "better", "arrow": "▲", "pct": "25%"}


def test_trends_count_today_only_for_overnight_values():
    today = date(2026, 10, 23)
    log = Log(
        garmin_days=(
            garmin_day(date="2026-10-22", steps=9000, sleep_seconds=25200),
            # This morning's sync: last night's sleep is done, today's steps are not.
            garmin_day(date="2026-10-23", steps=300, sleep_seconds=28800),
        )
    )
    assert _trend_row(log, today, "Steps")["yesterday"] == "9,000"
    assert _trend_row(log, today, "Sleep")["yesterday"] == "8h 0m"


def test_trends_a_rise_in_resting_hr_is_worse_and_in_weight_just_up():
    today = date(2026, 10, 23)
    log = Log(
        garmin_days=tuple(
            garmin_day(
                date=(today - timedelta(days=offset)).isoformat(),
                resting_hr=60 if offset <= 7 else 50,
                weight_grams=82000 if offset <= 7 else 80000,
            )
            for offset in range(14, 0, -1)
        )
    )
    assert _trend_row(log, today, "Resting HR")["week"]["change"] == "worse"
    weight = _trend_row(log, today, "Weight")
    assert (weight["week"]["change"], weight["week"]["arrow"]) == ("up", "▲")
    assert weight["yesterday"] == "82"


def test_trends_leave_out_metrics_without_readings_and_gaps_are_not_zero():
    today = date(2026, 10, 23)
    log = Log(garmin_days=(garmin_day(date="2026-10-20", hrv_ms=0, steps=7000),))
    labels = [t["label"] for t in _trends(log, today)]
    assert "HRV" not in labels
    steps = _trend_row(log, today, "Steps")
    # No reading yesterday, and no earlier period to compare with.
    assert steps["yesterday"] == ""
    assert steps["week"] == {"value": "7,000", "change": "", "arrow": "", "pct": ""}
    assert _trends(Log(), today) == []


def test_fitness_insights_page_shows_the_trends_card(client, seeded):
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                garmin_day(date=(today - timedelta(days=offset)).isoformat(), max_hr=170)
                for offset in range(14, 0, -1)
            ],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/insights/fitness").text
    assert '<div class="slot">Trends</div>' in page
    assert ">Yesterday<" in page
    assert '<div class="name">Max HR <span class="fit-sub">bpm</span></div>' in page


# Anything can be posted: the inputs' `min` is advice. Whatever arrives, the
# range that reaches `progression.suggest` must be one it can climb.
FIELD = st.none() | st.text(max_size=6) | st.integers(min_value=-50, max_value=60).map(str)


# "²" is a digit to str.isdigit but not to int(), and "--5" to neither: the oracle
# below once raised on both.
@example(low=None, high="\u00b2", outgoing_low=1, span=0)
@example(low="--5", high=None, outgoing_low=1, span=0)
@given(low=FIELD, high=FIELD, outgoing_low=st.integers(1, 30), span=st.integers(0, 10))
def test_any_posted_rep_range_is_one_progression_can_climb(
    low: str | None, high: str | None, outgoing_low: int, span: int
):
    outgoing = exercise(rep_low=outgoing_low, rep_high=outgoing_low + span)
    form = {"rep_low_A_0": low, "rep_high_A_0": high}
    got_low, got_high = _chosen_range(form, "A", 0, outgoing)
    assert 1 <= got_low <= got_high
    # A usable typed number is never dropped for the outgoing one: it is in
    # the range, either where it was typed or transposed.
    for typed in (low, high):
        if typed is None:
            continue
        digits = typed.strip().removeprefix("-")
        if digits.isascii() and digits.isdigit() and int(typed) > 0:
            assert int(typed) in (got_low, got_high)


# --- refused input ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("reps", "weight", "detail"),
    [
        ("-1", "7.5", "Reps must be between 0 and 100"),
        ("101", "7.5", "Reps must be between 0 and 100"),
        ("12", "-2.5", "Load must be between 0 and 500 kg"),
        ("12", "501", "Load must be between 0 and 500 kg"),
        ("12", "nan", "Load must be between 0 and 500 kg"),
        ("12", "inf", "Load must be between 0 and 500 kg"),
    ],
)
def test_an_impossible_or_absurd_set_is_refused_and_nothing_written(
    client, seeded, reps, weight, detail
):
    login(client)
    before = store.load_raw(store.BLOB_NAME)
    response = client.post(
        "/session/A/0", data={"date": "2026-09-15", "reps_0_0": reps, "weight_0_0": weight}
    )
    assert response.status_code == 422
    assert response.json()["detail"].startswith(detail)
    assert store.load_raw(store.BLOB_NAME) == before


def test_the_limits_themselves_are_accepted(client, seeded):
    login(client)
    response = client.post(
        "/session/A/0", data={"date": "2026-09-15", "reps_0_0": "100", "weight_0_0": "500"}
    )
    assert response.status_code == 303


def test_an_extra_exercise_with_an_absurd_set_is_refused(client, seeded):
    login(client)
    before = store.load_raw(store.BLOB_NAME)
    response = client.post(
        "/session/manual/extra",
        data={"name": "Plank", "slot": "core", "reps_0": "1000", "date": "2026-09-15"},
    )
    assert response.status_code == 422
    assert store.load_raw(store.BLOB_NAME) == before


@pytest.mark.parametrize("path", ["/session/A/0", "/session/manual/extra"])
def test_a_date_that_isnt_a_date_is_refused(client, seeded, path):
    """Was stored as typed, sorting free text into the history."""
    login(client)
    before = store.load_raw(store.BLOB_NAME)
    response = client.post(
        path,
        data={
            "date": "next tuesday",
            "name": "Plank",
            "slot": "core",
            "reps_0": "10",
            "reps_0_0": "12",
            "weight_0_0": "7.5",
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"].startswith("That date isn't a date")
    assert store.load_raw(store.BLOB_NAME) == before


def test_a_write_the_store_refuses_is_a_422(client, seeded, monkeypatch):
    """The backstop: a route bug the form checks missed is refused at save."""
    login(client)
    monkeypatch.setattr(
        "health.integrity.check",
        lambda log: ["sessions (date 2026-09-15, day A): recorded 2 times"] if log.sessions else [],
    )
    response = client.post(
        "/session/A/0", data={"date": "2026-09-15", "reps_0_0": "12", "weight_0_0": "7.5"}
    )
    assert response.status_code == 422
    assert response.json()["detail"].startswith("Not saved: 1 problem(s): sessions (date")


def test_the_form_stops_the_same_typos_before_they_are_sent(client, seeded):
    """The browser's limits match the server's, so a typo rarely reaches a 422."""
    from health.api.routes import MAX_LOAD_KG, MAX_REPS

    login(client)
    page = client.get("/session/A").text
    assert f'min="0" max="{MAX_REPS}"' in page
    assert f'min="0" max="{MAX_LOAD_KG:g}"' in page


# --- tester: reps/kg on every box -------------------------------------------


_BOX = re.compile(
    r'<input type="number" name="(?P<name>(?:reps|weight)_[\d_]+)"(?P<attrs>[^>]*)>\s*'
    r'<span class="unit"[^>]*>(?P<unit>[^<]*)</span>'
)


def _boxes(page: str) -> dict[str, tuple[str, str]]:
    """Every reps/weight box: name -> (its aria-label, the unit drawn beside it)."""
    out = {}
    for match in _BOX.finditer(page):
        label = re.search(r'aria-label="([^"]*)"', match["attrs"])
        out[match["name"]] = (label[1] if label else "", match["unit"])
    return out


def _all_set_inputs(page: str) -> list[str]:
    return re.findall(r'name="((?:reps|weight)_[\d_]+)"', page)


def _assert_every_box_says_what_it_is(page: str) -> None:
    boxes = _boxes(page)
    inputs = _all_set_inputs(page)
    assert inputs, "no set boxes at all"
    # Every set box on the page, not just the first card's, carries a unit.
    assert sorted(boxes) == sorted(inputs)
    for name, (label, unit) in boxes.items():
        if name.startswith("reps_"):
            assert unit == "reps" and label.endswith(" reps"), (name, label, unit)
        else:
            assert unit == "kg" and "weight" in label and "kg" in label, (name, label, unit)


def test_every_box_on_a_new_blocks_two_days_says_reps_or_kg(client):
    """A new block of several exercises on two days, nothing logged in it yet."""
    store.save(
        Log(
            blocks=(
                Block(
                    id="2026-12-01",
                    name="New block",
                    started="2026-12-01",
                    weeks=8,
                    days={
                        "A": Day(
                            label="Tues",
                            exercises=(
                                exercise(slot="chest", name="Pec Deck", sets=4),
                                exercise(slot="back", name="Row", sets=2, seed_weight=50.0),
                                exercise(
                                    slot="finisher", name="Sled", sets=0, rep_low=0, rep_high=0
                                ),
                            ),
                        ),
                        "B": Day(label="Fri", exercises=(exercise(slot="legs", name="Squat"),)),
                    },
                ),
            ),
            # A previous block's numbers must not leak into the new one's boxes.
            sessions=(
                session("2026-11-20", "2026-09-01", "A", entry("Pec Deck", "chest", (12, 40.0))),
            ),
        )
    )
    login(client)
    a = client.get("/session/A").text
    _assert_every_box_says_what_it_is(a)
    card = _card(a, "Pec Deck")
    assert len(_all_set_inputs(card)) == 8
    assert 'placeholder="40"' not in card
    _assert_every_box_says_what_it_is(client.get("/session/B").text)


def test_every_box_says_reps_or_kg_with_placeholders_and_once_saved(client, seeded):
    """Week two (last time's numbers as placeholders) and a card already saved
    (values in the boxes): the units are there in both, and so are the hints."""
    login(client)
    now = datetime.now(UTC).date()  # the app's own "today"
    today = now.isoformat()
    last_week = (now - timedelta(days=7)).isoformat()
    client.post(
        "/session/A/0",
        data={
            "date": last_week,
            "reps_0_0": "11",
            "weight_0_0": "7.5",
            "reps_0_1": "10",
            "weight_0_1": "7.5",
        },
    )
    page = client.get("/session/A").text
    _assert_every_box_says_what_it_is(page)
    card = _card(page, "Cable Flyes")
    assert 'placeholder="11"' in card and 'placeholder="7.5"' in card
    assert "Target" in card

    client.post("/session/A/0", data={"date": today, "reps_0_0": "12", "weight_0_0": "10"})
    page = client.get("/session/A").text
    _assert_every_box_says_what_it_is(page)
    card = _card(page, "Cable Flyes")
    assert 'value="12"' in card and 'value="10"' in card


# --- strength sub-menu tiles (tester) ----------------------------------------


def _tile_markup(page: str) -> list[str]:
    """Each tile's opening tag through its label, with the href and label blanked."""
    found = re.findall(
        r'(<a class="tile" href="[^"]*">\s*<svg [^>]*>.*?</svg>\s*<span>)', page, re.S
    )
    return [re.sub(r'href="[^"]*"', 'href=""', tile) for tile in found]


def test_strength_tiles_are_built_like_the_home_page_s(client, seeded):
    """Same element, class and icon-then-label shape, inside the same grid."""
    login(client)
    home = client.get("/").text
    strength = client.get("/strength").text
    # Seven, beside the one for the next session, which is styled to stand out.
    assert _tile_markup(home) and len(_tile_markup(strength)) == 7
    for tile in _tile_markup(strength):
        assert tile.startswith('<a class="tile" href="">')
        assert 'viewBox="0 0 24 24"' in tile
    # Both pages wrap their tiles in the one `.tiles` grid the stylesheet styles.
    assert '<div class="tiles"' in home and '<div class="tiles"' in strength
    # No chips left over from the old History by exercise / by slot rows.
    assert 'class="chip' not in strength


def test_strength_keeps_its_banner_days_loose_day_and_block_links(client, seeded):
    """Nothing but the slot history, recovery and the inline table went."""
    store.update(
        lambda current: current.with_session(
            session("2026-09-15", "2026-09-01", "A", entry("Cable Flyes", "chest", (12, 7.5)))
        )
    )
    login(client)
    page = client.get("/strength").text
    # The block started 2026-09-01 with 8 weeks: well past due by now.
    assert 'class="banner"' in page and 'href="/block">Pick new exercises' in page
    assert 'href="/session/A"' in page
    assert "Tues" in page
    assert 'href="/session/manual"' in page
    assert 'href="/block/edit"' in page
    assert 'href="/block"' in page
    assert "Strength Training · Test block · week" in page


def test_from_strength_each_tile_opens_and_history_reaches_an_exercise(client, seeded):
    """Click through as a person would: tile, list, one exercise's history."""
    store.update(
        lambda current: current.with_session(
            session("2026-09-15", "2026-09-01", "A", entry("Cable Flyes", "chest", (12, 7.5)))
        )
    )
    login(client)
    hrefs = dict((label, href) for href, label in _tiles(client.get("/strength").text))
    recent = client.get(hrefs["Recent sessions"])
    assert recent.status_code == 200
    assert "2026-09-15" in recent.text
    muscles = client.get(hrefs["Exercise history"])
    assert muscles.status_code == 200
    every = dict((label, href) for href, label in _tiles(muscles.text))["All exercises"]
    listing = client.get(every)
    assert listing.status_code == 200
    links = _listed(listing.text)
    assert [name for _href, name in links] == ["Cable Flyes"]
    history = client.get(html.unescape(links[0][0]))
    assert history.status_code == 200
    assert "12 \u00d7 7.5kg" in history.text


@pytest.mark.parametrize(
    ("path", "location"),
    [
        ("/history/%2e%2e", "/exercises?slot=.."),
        ("/history?slot=../etc", "/exercises?slot=..%2Fetc"),
        ("/history?slot=%F0%9F%92%AA", "/exercises?slot=%F0%9F%92%AA"),
        ("/history/caf%C3%A9", "/exercises?slot=caf%C3%A9"),
    ],
)
def test_odd_old_slot_history_links_land_on_a_page_with_the_way_back(
    client, seeded, path, location
):
    """Each lands on its slot's page, in a query where no dot segment can be
    resolved away; none of these slots has anything logged, so that page is
    the muscle 404, which links back to the tiles."""
    login(client)
    response = client.get(path)
    assert response.status_code == 303
    assert response.headers["location"] == location
    landed = client.get(location)
    assert landed.status_code == 404
    assert 'href="/exercises"' in landed.text


def test_the_new_pages_change_nothing(client, seeded):
    store.update(
        lambda current: current.with_session(
            session("2026-09-15", "2026-09-01", "A", entry("Cable Flyes", "chest", (12, 7.5)))
        )
    )
    login(client)
    before = store.load()[0]
    for path in ("/strength", "/sessions", "/exercises", "/history?slot=chest"):
        client.get(path)
    assert store.load()[0] == before


# --- strength navigation, tested from the request ---------------------------


def _two_blocks() -> Log:
    """An old block ("Mon"/"Fri") and the current one ("Tues"/"Thur"), both
    keyed A and B, so a day label can only be right if it is the session's own
    block's."""
    old = Block(
        id="2026-06-01",
        name="Summer block",
        started="2026-06-01",
        weeks=6,
        days={
            "A": Day(
                label="Mon",
                exercises=(
                    exercise(slot="chest", name="Bench Press", rep_low=5, rep_high=8),
                    exercise(slot="finisher", name="Sled Push", sets=0, rep_low=0, rep_high=0),
                ),
            ),
            "B": Day(label="Fri", exercises=(exercise(slot="back", name="Deadlift"),)),
        },
    )
    current = Block(
        id="2026-09-01",
        name="Autumn block",
        started="2026-09-01",
        days={
            "A": Day(
                label="Tues",
                exercises=(
                    exercise(slot="chest", name="Cable Flyes"),
                    exercise(slot="back", name="Seated Row"),
                ),
            ),
            "B": Day(label="Thur", exercises=(exercise(slot="legs", name="Step Ups"),)),
        },
    )
    finisher = Entry(slot="finisher", exercise="Sled Push", seconds=95)
    return Log(
        blocks=(old, current),
        sessions=(
            session(
                "2026-06-02",
                "2026-06-01",
                "A",
                entry("Bench Press", "chest", (8, 60.0), (6, 62.5)),
                finisher,
            ),
            session("2026-06-05", "2026-06-01", "B", entry("Deadlift", "back", (5, 100.0))),
            session(
                "2026-09-02",
                "2026-09-01",
                "A",
                entry("Cable Flyes", "chest", (12, 7.5), (11, 7.5), (10, 7.5)),
                entry("Seated Row", "back", (10, 50.0), (10, 50.0)),
            ),
            session("2026-09-04", "2026-09-01", "B", entry("Step Ups", "legs", (10, 20.0))),
        ),
    )


def _hrefs(page: str) -> list[str]:
    return [html.unescape(h) for h in re.findall(r'href="([^"]*)"', page)]


def test_strength_has_the_exercise_history_previous_blocks_and_insights_tiles(client):
    store.save(_two_blocks())
    login(client)
    page = client.get("/strength").text
    assert "Exercise history" in page
    assert "History by exercise" not in page
    assert "Previous blocks" in page
    assert "Strength insights" in page.replace("Strength Insights", "Strength insights")
    hrefs = _hrefs(page)
    for path in ("/exercises", "/sessions", "/blocks", "/insights/strength"):
        assert path in hrefs


def test_exercise_history_opens_on_a_tile_per_logged_muscle_and_all_exercises(client):
    store.save(_two_blocks())
    login(client)
    page = client.get("/exercises").text
    hrefs = _hrefs(page)
    muscles = [h for h in hrefs if h.startswith("/exercises?slot=")]
    # In the log's slot order, each once.
    assert muscles == [
        "/exercises?slot=chest",
        "/exercises?slot=back",
        "/exercises?slot=legs",
        "/exercises?slot=finisher",
    ]
    assert "/exercises?all=1" in hrefs
    assert "All exercises" in page
    # Tiles, not the A-to-Z list: no exercise is linked from the landing page.
    assert not [h for h in hrefs if h.startswith("/exercise?")]


def test_a_muscle_tile_lists_only_that_muscles_exercises_a_to_z(client):
    log = _two_blocks()
    store.save(
        log.with_session(
            session(
                "2026-09-09",
                "2026-09-01",
                "A",
                entry("arnold press", "chest", (10, 10.0)),
                entry("Zottman Curl", "chest", (10, 10.0)),
            )
        )
    )
    login(client)
    response = client.get("/exercises?slot=chest")
    assert response.status_code == 200
    names = [
        html.unescape(n)
        for n in re.findall(r'<a href="/exercise\?name=[^"]*">([^<]*)</a>', response.text)
    ]
    assert names == ["arnold press", "Bench Press", "Cable Flyes", "Zottman Curl"]
    assert "Deadlift" not in response.text
    assert "Seated Row" not in response.text


def test_each_exercise_in_a_muscle_list_opens_its_history(client):
    store.save(_two_blocks())
    login(client)
    page = client.get("/exercises?slot=back").text
    links = [h for h in _hrefs(page) if h.startswith("/exercise?")]
    assert len(links) == 2
    for link in links:
        history = client.get(link)
        assert history.status_code == 200
        assert "Top set" in history.text or "top set" in history.text.lower()


def test_all_exercises_lists_every_muscle_a_to_z(client):
    store.save(_two_blocks())
    login(client)
    page = client.get("/exercises?all=1").text
    names = re.findall(r'<a href="/exercise\?name=[^"]*">([^<]*)</a>', page)
    assert names == [
        "Bench Press",
        "Cable Flyes",
        "Deadlift",
        "Seated Row",
        "Sled Push",
        "Step Ups",
    ]


def test_an_exercise_done_under_two_muscles_is_under_both_tiles(client):
    log = _two_blocks().with_session(
        session("2026-09-09", "2026-09-01", "A", entry("Landmine Press", "chest", (10, 20.0)))
    )
    log = log.with_session(
        session("2026-09-11", "2026-09-01", "B", entry("Landmine Press", "shoulders", (10, 20.0)))
    )
    store.save(log)
    login(client)
    assert "Landmine Press" in client.get("/exercises?slot=chest").text
    assert "Landmine Press" in client.get("/exercises?slot=shoulders").text
    assert "/exercises?slot=shoulders" in _hrefs(client.get("/exercises").text)


def test_a_muscle_with_nothing_logged_is_not_a_page_that_errors(client):
    store.save(_two_blocks())
    login(client)
    for slot in ("triceps", "nonsense", "%3Cscript%3E"):
        response = client.get(f"/exercises?slot={slot}")
        assert response.status_code == 404
        assert "<script>" not in response.text


def test_exercise_history_with_an_empty_log_shows_only_all_exercises(client):
    store.save(Log())
    login(client)
    response = client.get("/exercises")
    assert response.status_code == 200
    assert not [h for h in _hrefs(response.text) if h.startswith("/exercises?slot=")]


def test_unicode_and_markup_exercise_names_survive_the_muscle_list(client):
    store.save(
        _two_blocks().with_session(
            session(
                "2026-09-09",
                "2026-09-01",
                "A",
                entry("Café <b>Press</b>", "chest", (10, 10.0)),
            )
        )
    )
    login(client)
    page = client.get("/exercises?slot=chest").text
    assert "<b>Press</b>" not in page
    link = next(h for h in _hrefs(page) if "Caf" in h)
    history = client.get(link)
    assert history.status_code == 200
    assert "Café &lt;b&gt;Press&lt;/b&gt;" in history.text


@pytest.mark.parametrize(
    "path",
    [
        "/exercises",
        "/exercises?slot=chest",
        "/exercises?all=1",
        "/exercise?name=Bench%20Press",
        "/sessions",
        "/sessions/view?date=2026-09-02&day=A",
        "/blocks",
        "/blocks/view?id=2026-06-01",
        "/insights/strength",
    ],
)
def test_the_strength_pages_need_signing_in(client, path):
    store.save(_two_blocks())
    response = client.get(path)
    assert response.status_code == 303
    assert response.headers["location"].endswith("/login")


def test_recent_sessions_show_muscles_trained_and_total_sets(client):
    store.save(_two_blocks())
    login(client)
    page = client.get("/sessions").text
    row = re.search(r"(?s)2026-06-02</a>.*?</tr>", page)
    assert row is not None
    cells = [c.strip() for c in re.findall(r"<td>(.*?)</td>", row.group(0), re.S)]
    # Day, exercises, muscles, sets: two loaded sets, the timed finisher none.
    assert "Mon" in cells
    assert "Chest, Finisher" in cells
    assert "2" in cells
    row = re.search(r"(?s)2026-09-02</a>.*?</tr>", page)
    assert row is not None
    cells = [c.strip() for c in re.findall(r"<td>(.*?)</td>", row.group(0), re.S)]
    assert "Chest, Back" in cells
    assert "5" in cells


def test_recent_sessions_are_newest_first_and_each_opens(client):
    store.save(_two_blocks())
    login(client)
    page = client.get("/sessions").text
    links = [h for h in _hrefs(page) if h.startswith("/sessions/view")]
    assert links == [
        "/sessions/view?date=2026-09-04&day=B",
        "/sessions/view?date=2026-09-02&day=A",
        "/sessions/view?date=2026-06-05&day=B",
        "/sessions/view?date=2026-06-02&day=A",
    ]
    for link in links:
        assert client.get(link).status_code == 200


def test_recent_sessions_still_stops_at_eight(client):
    log = _two_blocks()
    for day in range(10, 25):
        log = log.with_session(
            session(f"2026-10-{day}", "2026-09-01", "A", entry("Cable Flyes", "chest", (10, 7.5)))
        )
    store.save(log)
    login(client)
    page = client.get("/sessions").text
    assert len([h for h in _hrefs(page) if h.startswith("/sessions/view")]) == RECENT_SESSIONS


def test_the_session_page_shows_every_exercise_in_order_with_muscle_sets_and_time(client):
    store.save(_two_blocks())
    login(client)
    response = client.get("/sessions/view?date=2026-06-02&day=A")
    assert response.status_code == 200
    page = response.text
    # Order as logged: chest's bench before the finisher.
    assert page.index("Bench Press") < page.index("Sled Push")
    assert "Chest" in page and "Finisher" in page
    # Every set, not just the top one.
    assert "8 \u00d7 60kg" in page
    assert "6 \u00d7 62.5kg" in page
    # The finisher's time.
    assert "1:35" in page
    # Its own block's day name.
    assert "Mon" in page
    assert "Tues" not in page


def test_the_session_page_keeps_the_order_the_exercises_were_logged_in(client):
    store.save(
        _two_blocks().with_session(
            session(
                "2026-09-09",
                "2026-09-01",
                "A",
                entry("Seated Row", "back", (10, 50.0)),
                entry("Cable Flyes", "chest", (10, 7.5)),
            )
        )
    )
    login(client)
    page = client.get("/sessions/view?date=2026-09-09&day=A").text
    assert page.index("Seated Row") < page.index("Cable Flyes")


@pytest.mark.parametrize(
    "query",
    [
        "",
        "?date=2026-06-02",
        "?day=A",
        "?date=2026-06-03&day=A",
        "?date=2026-06-02&day=Z",
        "?date=not-a-date&day=A",
        "?date=2026-06-02&day=%3Cscript%3E",
    ],
)
def test_a_session_that_does_not_exist_is_a_404(client, query):
    store.save(_two_blocks())
    login(client)
    response = client.get(f"/sessions/view{query}")
    assert response.status_code == 404
    assert "<script>" not in response.text


def test_a_session_in_a_block_that_no_longer_exists_still_opens(client):
    """An orphaned session (its block id unknown) has no day names to borrow;
    it should still open, not 500."""
    store.save(
        _two_blocks().with_session(
            session("2026-05-01", "1999-01-01", "A", entry("Bench Press", "chest", (5, 50.0)))
        )
    )
    login(client)
    assert client.get("/sessions").status_code == 200
    assert client.get("/sessions/view?date=2026-05-01&day=A").status_code == 200


def test_previous_blocks_lists_past_blocks_not_the_current_one(client):
    store.save(_two_blocks())
    login(client)
    response = client.get("/blocks")
    assert response.status_code == 200
    page = response.text
    assert "Summer block" in page
    assert "Autumn block" not in page
    assert "/blocks/view?id=2026-06-01" in _hrefs(page)
    # Dates: it started 2026-06-01 and ran until the next block began.
    assert "2026-06-01" in page
    # Its length, and the sessions logged in it.
    row = re.search(r"(?s)Summer block</a>.*?</tr>", page)
    assert row is not None
    cells = [c.strip() for c in re.findall(r"<td>(.*?)</td>", row.group(0), re.S)]
    assert "2" in cells  # sessions logged


def test_previous_blocks_are_newest_first(client):
    log = _two_blocks()
    oldest = block("2026-03-01", exercise(), name="Spring block")
    log = replace(log, blocks=(oldest, *log.blocks))
    store.save(log)
    login(client)
    page = client.get("/blocks").text
    assert page.index("Summer block") < page.index("Spring block")


def test_previous_blocks_with_only_the_current_block_is_an_empty_page(client):
    store.save(Log(blocks=(block("2026-09-01", exercise()),)))
    login(client)
    response = client.get("/blocks")
    assert response.status_code == 200
    assert not [h for h in _hrefs(response.text) if h.startswith("/blocks/view")]


def test_previous_blocks_with_no_blocks_at_all_does_not_error(client):
    store.save(Log())
    login(client)
    assert client.get("/blocks").status_code in (200, 303)


def test_a_previous_block_shows_its_days_exercises_and_sessions(client):
    store.save(_two_blocks())
    login(client)
    response = client.get("/blocks/view?id=2026-06-01")
    assert response.status_code == 200
    page = response.text
    for text in ("Summer block", "Mon", "Fri", "Bench Press", "Sled Push", "Deadlift", "5\u20138"):
        assert text in page
    # Not the current block's exercises.
    assert "Cable Flyes" not in page
    sessions = [h for h in _hrefs(page) if h.startswith("/sessions/view")]
    assert sorted(sessions) == [
        "/sessions/view?date=2026-06-02&day=A&block=2026-06-01",
        "/sessions/view?date=2026-06-05&day=B&block=2026-06-01",
    ]
    for link in sessions:
        assert client.get(link).status_code == 200


@pytest.mark.parametrize("query", ["", "?id=", "?id=nope", "?id=%3Cscript%3E"])
def test_an_unknown_block_is_a_404(client, query):
    store.save(_two_blocks())
    login(client)
    response = client.get(f"/blocks/view{query}")
    assert response.status_code == 404
    assert "<script>" not in response.text


def test_strength_insights_go_back_to_strength(client):
    store.save(_two_blocks())
    login(client)
    page = client.get("/insights/strength").text
    back = re.search(r'<a class="back" href="([^"]*)"', page)
    assert back is not None and back.group(1) == "/strength"
    assert "Strength Training" in page


def test_an_exercise_history_has_an_estimated_1rm_chart(client):
    log = _two_blocks().with_session(
        session("2026-06-09", "2026-06-01", "A", entry("Bench Press", "chest", (8, 62.5)))
    )
    store.save(log)
    login(client)
    page = client.get("/exercise?name=Bench%20Press").text
    assert "1RM" in page
    assert "<svg" in page


def test_a_timed_finisher_history_has_no_1rm_chart_and_does_not_error(client):
    log = _two_blocks().with_session(
        session(
            "2026-06-09",
            "2026-06-01",
            "A",
            Entry(slot="finisher", exercise="Sled Push", seconds=80),
        )
    )
    store.save(log)
    login(client)
    response = client.get("/exercise?name=Sled%20Push")
    assert response.status_code == 200
    assert "1RM" not in response.text


def test_a_bodyweight_only_history_does_not_error(client):
    log = _two_blocks()
    for when in ("2026-09-09", "2026-09-11"):
        log = log.with_session(
            session(when, "2026-09-01", "A", entry("Pull Ups", "back", (8, 0.0), (6, 0.0)))
        )
    store.save(log)
    login(client)
    assert client.get("/exercise?name=Pull%20Ups").status_code == 200


def _vs_mark(page: str, name: str) -> str:
    """The arrow beside `name` on a session page, or "" when there is none."""
    match = re.search(rf"(?s)>{re.escape(name)}</a>(.*?)</p>", page)
    assert match is not None, name
    shown = html.unescape(re.sub(r"<[^>]*>", "", match.group(1))).strip()
    return shown if shown in ("↑", "=", "↓") else ""


@pytest.mark.parametrize(
    ("before", "now", "mark"),
    [
        ((10, 50.0), (10, 52.5), "↑"),
        ((10, 50.0), (12, 50.0), "↑"),
        ((10, 50.0), (10, 50.0), "="),
        ((10, 50.0), (8, 50.0), "↓"),
        ((10, 50.0), (10, 47.5), "↓"),
    ],
)
def test_the_session_page_compares_each_top_set_with_the_previous_time(client, before, now, mark):
    store.save(
        _two_blocks()
        .with_session(session("2026-09-09", "2026-09-01", "A", entry("Seated Row", "back", before)))
        .with_session(session("2026-09-16", "2026-09-01", "A", entry("Seated Row", "back", now)))
    )
    login(client)
    page = client.get("/sessions/view?date=2026-09-16&day=A").text
    assert _vs_mark(page, "Seated Row") == mark


def test_the_first_time_an_exercise_is_done_has_no_comparison(client):
    store.save(_two_blocks())
    login(client)
    page = client.get("/sessions/view?date=2026-06-05&day=B").text
    assert _vs_mark(page, "Deadlift") == ""


def test_the_comparison_is_with_the_time_before_not_the_latest(client):
    """Viewing an old session compares it with what came before it; a later
    session must not leak in."""
    store.save(
        _two_blocks()
        .with_session(
            session("2026-09-09", "2026-09-01", "A", entry("Seated Row", "back", (10, 60.0)))
        )
        .with_session(
            session("2026-09-16", "2026-09-01", "A", entry("Seated Row", "back", (10, 40.0)))
        )
    )
    login(client)
    # 2026-09-09 (60) after 2026-09-02 (50): up, whatever 2026-09-16 did.
    page = client.get("/sessions/view?date=2026-09-09&day=A").text
    assert _vs_mark(page, "Seated Row") == "↑"


def test_the_comparison_follows_dates_not_the_order_sessions_were_stored(client):
    log = _two_blocks()
    # Stored out of date order: the later date first.
    log = replace(
        log,
        sessions=(
            *log.sessions,
            session("2026-09-16", "2026-09-01", "A", entry("Seated Row", "back", (10, 55.0))),
            session("2026-09-09", "2026-09-01", "A", entry("Seated Row", "back", (10, 60.0))),
        ),
    )
    store.save(log)
    login(client)
    page = client.get("/sessions/view?date=2026-09-16&day=A").text
    assert _vs_mark(page, "Seated Row") == "↓"


def test_the_comparison_reaches_back_into_a_previous_block(client):
    store.save(
        _two_blocks().with_session(
            session("2026-09-09", "2026-09-01", "A", entry("Bench Press", "chest", (6, 65.0)))
        )
    )
    login(client)
    page = client.get("/sessions/view?date=2026-09-09&day=A").text
    assert _vs_mark(page, "Bench Press") == "↑"


def test_the_comparison_treats_a_differently_spelt_name_as_the_same_exercise(client):
    store.save(
        _two_blocks().with_session(
            session("2026-09-09", "2026-09-01", "A", entry("bench press ", "chest", (6, 62.5)))
        )
    )
    login(client)
    page = client.get("/sessions/view?date=2026-09-09&day=A").text
    assert _vs_mark(page, "bench press ") == "="


def test_the_comparison_ignores_a_same_day_session_on_another_day_key(client):
    """Two sessions on one date (a block day and the manual day): neither is
    "the previous time" of the other unless one really came first, and the
    page must not crash deciding."""
    store.save(
        _two_blocks()
        .with_session(
            session("2026-09-09", "2026-09-01", "A", entry("Seated Row", "back", (10, 50.0)))
        )
        .with_session(
            session("2026-09-09", "2026-09-01", "manual", entry("Seated Row", "back", (10, 70.0)))
        )
    )
    login(client)
    assert client.get("/sessions/view?date=2026-09-09&day=A").status_code == 200
    assert client.get("/sessions/view?date=2026-09-09&day=manual").status_code == 200


def test_browsing_the_new_pages_writes_nothing(client):
    store.save(_two_blocks())
    login(client)
    before = store.load()[0]
    for path in (
        "/exercises",
        "/exercises?slot=chest",
        "/exercises?all=1",
        "/exercise?name=Bench%20Press",
        "/sessions",
        "/sessions/view?date=2026-06-02&day=A",
        "/blocks",
        "/blocks/view?id=2026-06-01",
    ):
        assert client.get(path).status_code == 200
    assert store.load()[0] == before


# --- strength navigation: edges found reading the change ---------------------


def test_every_exercise_a_previous_block_prescribed_opens_its_history(client):
    """DEFECT: the block page links every prescribed exercise to its history,
    but one the block prescribed and nobody ever logged has none, so the link
    is a 404. Found on the seed: five of the current block's exercises."""
    log = _two_blocks()
    old = log.blocks[0]
    days = dict(old.days)
    days["B"] = Day(
        label="Fri",
        exercises=(*days["B"].exercises, exercise(slot="biceps", name="Never Done Curl")),
    )
    store.save(replace(log, blocks=(replace(old, days=days), log.blocks[1])))
    login(client)
    page = client.get("/blocks/view?id=2026-06-01").text
    assert "Never Done Curl" in page
    for link in (h for h in _hrefs(page) if h.startswith("/exercise?")):
        assert client.get(link).status_code == 200, link


def test_a_manual_session_is_called_manual_as_strength_names_it(client):
    """DEFECT (minor): /strength names the loose day "Manual"; the recent
    sessions list and the session page call it by its key, "manual"."""
    store.save(
        _two_blocks().with_session(
            session("2026-09-09", "2026-09-01", "manual", entry("Pull Ups", "back", (8, 0.0)))
        )
    )
    login(client)
    row = re.search(r"(?s)2026-09-09</a>.*?</tr>", client.get("/sessions").text)
    assert row is not None
    assert "<td>Manual</td>" in row.group(0)
    page = client.get("/sessions/view?date=2026-09-09&day=manual").text
    assert "2026-09-09 · Manual" in page


@pytest.mark.parametrize("slot", ["CHEST", "%20chest%20", "Chest"])
def test_a_muscle_opens_however_its_name_is_cased_or_spaced(client, slot):
    store.save(_two_blocks())
    login(client)
    response = client.get(f"/exercises?slot={slot}")
    assert response.status_code == 200
    assert "Bench Press" in response.text


@pytest.mark.parametrize(
    ("query", "back"),
    [
        ("&slot=chest", "/exercises?slot=chest"),
        ("&all=1", "/exercises?all=1"),
        ("", "/exercises"),
        ("&slot=nonsense", "/exercises"),
    ],
)
def test_an_exercise_page_leads_back_to_the_list_it_came_from(client, query, back):
    store.save(_two_blocks())
    login(client)
    page = client.get(f"/exercise?name=Bench%20Press{query}").text
    found = re.search(r'<a class="back" href="([^"]*)"', page)
    assert found is not None
    assert html.unescape(found.group(1)) == back


def test_the_muscle_lists_links_carry_the_way_back(client):
    store.save(_two_blocks())
    login(client)
    links = [
        h for h in _hrefs(client.get("/exercises?slot=back").text) if h.startswith("/exercise?")
    ]
    for link in links:
        page = client.get(link).text
        assert 'href="/exercises?slot=back"' in page


def test_the_1rm_chart_spans_blocks_and_spellings(client):
    """Bench in the old block as "Bench Press", then "bench press" in the
    current one: one line, best e1RM per session (8 x 60 = 76 beats 6 x 62.5 =
    75 on the first)."""
    store.save(
        _two_blocks().with_session(
            session("2026-09-09", "2026-09-01", "A", entry("bench press", "chest", (8, 62.5)))
        )
    )
    login(client)
    page = client.get("/exercise?name=Bench%20Press").text
    assert "79.2" in page
    assert "+4%" in page


def test_a_previous_block_with_an_unparseable_start_still_lists(client):
    log = _two_blocks()
    odd = replace(block("legacy", exercise()), started="sometime")
    store.save(replace(log, blocks=(odd, *log.blocks)))
    login(client)
    response = client.get("/blocks")
    assert response.status_code == 200
    assert client.get("/blocks/view?id=legacy").status_code == 200


def test_the_current_block_opens_though_it_is_not_listed(client):
    store.save(_two_blocks())
    login(client)
    response = client.get("/blocks/view?id=2026-09-01")
    assert response.status_code == 200
    assert "Autumn block" in response.text


def test_a_block_name_with_markup_is_escaped(client):
    log = _two_blocks()
    store.save(replace(log, blocks=(replace(log.blocks[0], name="<i>x</i>"), log.blocks[1])))
    login(client)
    assert "<i>x</i>" not in client.get("/blocks").text
    assert "<i>x</i>" not in client.get("/blocks/view?id=2026-06-01").text


# --- tester: home insight tiles (Running, Fitness & recovery, Weekly summary)


def _garmin_seeded() -> None:
    """A log with a run, a treadmill run, a ride, a day and fitness: every
    section the new pages read has something in it."""
    today = date.today()
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[
                garmin_activity(id="r1", date="2026-09-15", activity_type="running"),
                garmin_activity(id="t1", date="2026-09-16", activity_type="treadmill_running"),
                garmin_activity(id="c1", date="2026-09-17", activity_type="cycling"),
            ],
            days=[
                *_baseline_days(today),
                garmin_day(date=today.isoformat(), hrv_ms=45, resting_hr=58, sleep_score=80),
            ],
            keep_since="2020-01-01",
            synced_at="2026-09-20T07:30:00+00:00",
        )
    )


def _links(page: str) -> list[str]:
    return re.findall(r'<a [^>]*href="(/[^"]*)"', page)


def test_tester_home_leads_with_strength_running_fitness_then_weekly_summary(client, seeded):
    login(client)
    page = client.get("/").text
    assert [label for _, label in _tiles(page)][:4] == [
        "Strength Training",
        "Running",
        "Fitness &amp; recovery",
        "Weekly summary",
    ]
    hrefs = [href for href, _ in _tiles(page)]
    assert "/insights" not in hrefs
    assert ">Insights<" not in page
    # The rest are still there, Garmin included.
    for kept in ("/achievements", "/goals", "/conditions", "/diet", "/medications"):
        assert kept in hrefs
    assert "/garmin" in hrefs
    assert "/chat" in hrefs
    assert len(hrefs) == len(set(hrefs))


def test_tester_weekly_summary_is_one_tap_from_home_and_renders(client, seeded):
    login(client)
    href = dict((label, h) for h, label in _tiles(client.get("/").text))["Weekly summary"]
    response = client.get(href)
    assert response.status_code == 200
    assert 'action="/insights/ai"' in response.text  # the generate-now button


def test_tester_weekly_summary_generate_now_still_works(client, seeded, monkeypatch):
    monkeypatch.setattr(
        "health.insights.generate_insight", lambda log: insight(summary="Tester summary.")
    )
    login(client)
    response = client.post("/insights/ai")
    assert response.status_code == 303
    assert response.headers["location"] == "/insights/ai"
    assert "Tester summary." in client.get("/insights/ai").text


@pytest.mark.parametrize(
    "path",
    [
        "/running",
        "/fitness",
        "/running/runs",
        "/fitness/days",
        "/insights/ai",
        "/insights/running",
        "/insights/hr-zones",
        "/insights/fitness",
        "/insights",
    ],
)
def test_tester_new_and_moved_pages_are_behind_the_gate(client, seeded, path):
    response = client.get(path)
    assert response.status_code == 303
    assert urlparse(response.headers["location"]).path == "/login"


def test_tester_running_tiles_open_insights_hr_zones_and_runs(client, seeded):
    _garmin_seeded()
    login(client)
    tiles = _tiles(client.get("/running").text)
    labels = [label for _, label in tiles]
    assert len(tiles) == 3
    assert any("Running" in label for label in labels)
    assert any("HR" in label for label in labels)
    assert any("Runs" in label for label in labels)
    for href, _ in tiles:
        assert client.get(href).status_code == 200, href


def test_tester_runs_are_the_users_runs_not_every_activity(client, seeded):
    _garmin_seeded()
    login(client)
    runs_href = next(h for h, label in _tiles(client.get("/running").text) if "Runs" in label)
    page = client.get(runs_href).text
    assert "15 Sep" in page or "2026-09-15" in page
    assert "16 Sep" in page or "2026-09-16" in page  # treadmill counts as a run
    assert "17 Sep" not in page and "2026-09-17" not in page  # the ride doesn't
    assert "cycling" not in page.lower()


def test_tester_runs_and_days_before_any_sync_still_render(client, seeded):
    login(client)
    for path in ("/running", "/fitness", "/running/runs", "/fitness/days"):
        assert client.get(path).status_code == 200, path


def test_tester_fitness_has_insights_recovery_and_days(client, seeded):
    _garmin_seeded()
    login(client)
    page = client.get("/fitness").text
    assert "recovery-verdict" in page
    tiles = _tiles(page)
    assert any("Fitness insights" in label for _, label in tiles)
    assert any("Day" in label for _, label in tiles)
    for href, _ in tiles:
        assert client.get(href).status_code == 200, href
    days = next(h for h, label in tiles if "Day" in label)
    assert "steps" in client.get(days).text.lower()


@pytest.mark.parametrize(
    ("path", "parent"),
    [
        ("/running", "/"),
        ("/fitness", "/"),
        ("/insights/ai", "/"),
        ("/insights/running", "/running"),
        ("/insights/hr-zones", "/running"),
        ("/running/runs", "/running"),
        ("/insights/fitness", "/fitness"),
        ("/fitness/days", "/fitness"),
        ("/garmin", "/"),
        ("/insights/strength", "/strength"),
    ],
)
def test_tester_each_page_goes_back_to_its_parent(client, seeded, path, parent):
    _garmin_seeded()
    login(client)
    assert _back(client.get(path).text)[0] == parent


@pytest.mark.parametrize("old", ["/insights", "/insights/", "/insights?x=1"])
def test_tester_the_old_insights_link_redirects_somewhere_that_renders(client, seeded, old):
    login(client)
    response = client.get(old)
    assert response.status_code in (301, 302, 303, 307, 308), old
    landed = client.get(response.headers["location"], follow_redirects=True)
    assert landed.status_code == 200
    assert urlparse(str(landed.url)).path != "/insights"


def test_tester_garmin_keeps_sync_and_the_raw_activity_list(client, seeded):
    _garmin_seeded()
    login(client)
    page = client.get("/garmin").text
    assert 'action="/garmin/sync"' in page
    assert "cycling" in page  # every activity, not only runs
    assert "running" in page


def test_tester_the_garmin_days_view_still_lands_on_a_day_by_day_page(client, seeded):
    """An old bookmark of Garmin's day view must still show the days: it
    redirects to Fitness & recovery's Days page."""
    _garmin_seeded()
    login(client)
    response = client.get("/garmin?view=days", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/fitness/days"
    landed = client.get("/garmin?view=days", follow_redirects=True)
    assert landed.status_code == 200
    assert "steps" in landed.text.lower()


def test_tester_the_insight_email_link_lands_on_the_weekly_summary(client, seeded, monkeypatch):
    import json

    from health.mailer import send_insight

    sent = []

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    monkeypatch.setenv("PUBLIC_URL", "https://testserver")
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("INSIGHT_EMAIL_TO", "me@example.com")
    monkeypatch.setenv("INSIGHT_EMAIL_FROM", "Health <insights@example.com>")
    settings_module.settings.cache_clear()

    def _urlopen(request, timeout):
        sent.append(request)
        return _Response()

    monkeypatch.setattr("urllib.request.urlopen", _urlopen)
    store.update(lambda current: current.with_insight(insight(summary="Emailed week.")))
    send_insight(insight(summary="Emailed week."))
    link = json.loads(sent[0].data)["text"].rsplit("\n", 1)[-1]
    login(client)
    landed = client.get(urlparse(link).path, follow_redirects=True)
    assert landed.status_code == 200
    assert "Emailed week." in landed.text
    assert urlparse(str(landed.url)).path == urlparse(link).path


def test_tester_no_page_reachable_from_home_links_to_the_old_insights_index_or_a_dead_end(
    client, seeded
):
    """Crawl every GET link from home, two levels deep: none is /insights,
    and each one renders."""
    _garmin_seeded()
    login(client)
    seen: set[str] = set()
    frontier = ["/"]
    for _depth in range(3):
        nxt: list[str] = []
        for path in frontier:
            if path in seen:
                continue
            seen.add(path)
            response = client.get(path, follow_redirects=True)
            assert response.status_code == 200, path
            for link in _links(response.text):
                assert urlparse(link).path.rstrip("/") != "/insights", f"{path} -> {link}"
                if link.startswith(("/icons", "/manifest", "/logout")):
                    continue
                nxt.append(link)
        frontier = nxt


def test_tester_a_run_without_distance_or_duration_still_lists(client, seeded):
    """Garmin can record a run with no GPS distance, or a zero-length one:
    the card shows what there is, and never divides by nothing."""
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[
                garmin_activity(id="n1", date="2026-09-10", distance_meters=0, avg_hr=0),
                garmin_activity(id="z1", date="2026-09-11", duration_seconds=0),
                garmin_activity(id="s1", date="2026-09-12", distance_meters=5000),
            ],
            days=[],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/running/runs").text
    for when in ("2026-09-10", "2026-09-11", "2026-09-12"):
        assert when in page
    assert page.index("2026-09-12") < page.index("2026-09-11") < page.index("2026-09-10")
    assert "6:00 /km" in page  # 30 min over 5 km
    assert "0 km" not in page.replace("5.0 km", "")


def test_tester_days_are_newest_first_and_every_day_is_there(client, seeded):
    store.update(
        lambda current: current.with_garmin_sync(
            activities=[],
            days=[
                garmin_day(date="2026-09-01", steps=1111),
                garmin_day(date="2026-09-03", steps=3333),
                garmin_day(date="2026-09-02", steps=2222),
            ],
            keep_since="2020-01-01",
        )
    )
    login(client)
    page = client.get("/fitness/days").text
    assert page.index("3333 steps") < page.index("2222 steps") < page.index("1111 steps")


# --- logging a session: half-filled sets and 0.25 kg steps (black-box) ---------


def _typed_value(page: str, name: str) -> str:
    """What the number box called `name` holds."""
    tag = re.search(rf'<input[^>]*\bname="{name}"[^>]*>', page)
    assert tag, f"no box called {name}"
    value = re.search(r'\bvalue="([^"]*)"', tag[0])
    return html.unescape(value[1]) if value else ""


def _two_lifts() -> None:
    store.save(
        Log(
            blocks=(
                block(
                    "2026-09-01",
                    exercise(slot="chest", name="Cable Flyes"),
                    exercise(slot="back", name="Lat Pulldown"),
                ),
            )
        )
    )


@pytest.mark.parametrize("weight", ["", "   ", None], ids=["blank", "spaces", "absent"])
@pytest.mark.parametrize("position", [0, 1, 2])
def test_any_set_with_reps_and_no_weight_saves_nothing_at_all(client, weight, position):
    _two_lifts()
    login(client)
    before = store.load_raw(store.BLOB_NAME)
    form = {"date": date.today().isoformat(), "note_0": "seat on 4"}
    for n in range(3):
        form |= {f"reps_0_{n}": str(12 - n), f"weight_0_{n}": "24.25"}
    if weight is None:
        del form[f"weight_0_{position}"]
    else:
        form[f"weight_0_{position}"] = weight

    response = client.post("/session/A/0", data=form)

    assert store.load_raw(store.BLOB_NAME) == before
    page = response.text
    for n in range(3):
        assert _typed_value(page, f"reps_0_{n}") == str(12 - n)
        assert _typed_value(page, f"weight_0_{n}").strip() == ("" if n == position else "24.25")
    assert _typed_value(page, "note_0") == "seat on 4"


def test_the_missing_weight_error_is_on_its_own_card_only(client):
    _two_lifts()
    login(client)
    clean = client.get("/session/A").text
    page = client.post(
        "/session/A/1", data={"date": date.today().isoformat(), "reps_1_0": "8"}
    ).text
    assert "no weight" in _card(page, "Lat Pulldown")
    assert "no weight" not in _card(page, "Cable Flyes")
    assert "no weight" not in clean
    assert "· saved" not in _card(page, "Lat Pulldown")


def test_a_half_filled_update_leaves_what_was_already_saved_alone(client):
    _two_lifts()
    login(client)
    when = date.today().isoformat()
    client.post("/session/A/0", data={"date": when, "reps_0_0": "12", "weight_0_0": "20"})
    before = store.load_raw(store.BLOB_NAME)
    page = client.post(
        "/session/A/0",
        data={
            "date": when,
            "reps_0_0": "11",
            "weight_0_0": "24.25",
            "reps_0_1": "10",
            "weight_0_1": "",
        },
    ).text
    assert store.load_raw(store.BLOB_NAME) == before
    # What was typed, not what was saved before it.
    assert _typed_value(page, "reps_0_0") == "11"
    assert _typed_value(page, "weight_0_0") == "24.25"
    assert _typed_value(page, "reps_0_1") == "10"


def test_typed_text_comes_back_escaped_after_a_refused_save(client):
    _two_lifts()
    login(client)
    typed = '"><script>alert(1)</script> siège é'
    page = client.post("/session/A/0", data={"reps_0_0": "8", "note_0": typed}).text
    assert "<script>alert(1)" not in page
    assert _typed_value(page, "note_0") == typed


def test_a_refused_save_still_needs_signing_in(client):
    _two_lifts()
    response = client.post("/session/A/0", data={"reps_0_0": "8"})
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_zero_is_a_weight_and_a_set_without_reps_was_not_performed(client):
    _two_lifts()
    login(client)
    response = client.post(
        "/session/A/0",
        data={
            "date": date.today().isoformat(),
            "reps_0_0": "12",
            "weight_0_0": "0",
            "reps_0_1": "",
            "weight_0_1": "",
            "reps_0_2": "0",
            "weight_0_2": "",
        },
    )
    assert response.status_code == 303
    assert store.load()[0].sessions[0].entries[0].sets == (SetLog(reps=12, weight=0.0),)


@pytest.mark.parametrize("typed", ["24.25", "0.25", "102.75", "499.75"])
def test_a_quarter_kilo_weight_is_kept_exactly_everywhere(client, typed):
    _two_lifts()
    login(client)
    when = date.today().isoformat()
    client.post("/session/A/0", data={"date": when, "reps_0_0": "9", "weight_0_0": typed})
    client.post(
        "/session/A/extra",
        data={"date": when, "name": "Face Pulls", "slot": "back", "reps_0": "9", "weight_0": typed},
    )
    entries = store.load()[0].sessions[0].entries
    assert [e.sets[0].weight for e in entries] == [float(typed)] * 2

    page = client.get("/session/A").text
    assert _typed_value(page, "weight_0_0") == typed
    assert f"9&times;{typed}kg" in page
    detail = client.get(f"/sessions/view?date={when}&day=A").text
    assert detail.count(f"{typed}kg") >= 2
    assert f"{typed}kg" in client.get("/exercise?name=Cable%20Flyes").text


def test_every_weight_box_takes_quarter_kilo_steps(client):
    _two_lifts()
    login(client)
    for path in ("/session/A", "/session/manual"):
        boxes = re.findall(r'<input[^>]*name="weight_[^>]*>', client.get(path).text)
        assert boxes
        assert all('step="0.25"' in box for box in boxes)


def test_add_an_exercise_still_takes_a_blank_weight_as_bodyweight(client):
    _two_lifts()
    login(client)
    response = client.post(
        "/session/A/extra",
        data={"name": "Dips", "slot": "chest", "reps_0": "10", "weight_0": "", "reps_1": "8"},
    )
    assert response.status_code == 303
    assert store.load()[0].sessions[0].entries[0].sets == (SetLog(10, 0.0), SetLog(8, 0.0))


def test_a_refused_update_does_not_call_the_card_saved(client):
    """The card said "saved" while a set was dropped. The same card re-saved
    half-filled must not say it beside the refusal."""
    _two_lifts()
    login(client)
    when = date.today().isoformat()
    client.post("/session/A/0", data={"date": when, "reps_0_0": "12", "weight_0_0": "20"})
    page = client.post("/session/A/0", data={"date": when, "reps_0_0": "12"}).text
    card = _card(page, "Cable Flyes")
    # "Your changes", because what was saved before is still there.
    assert "Your changes weren't saved: set 1 has reps but no weight" in html.unescape(card)
    assert "· saved" not in card
    assert "· changes not saved" in card


# --- logging a session, round 2: removing a set, notes, adding (black-box) -----


def _log_sets(client: TestClient, *sets: tuple[str, str], when: str | None = None) -> None:
    form = {"date": when or date.today().isoformat()}
    for n, (reps, weight) in enumerate(sets):
        form |= {f"reps_0_{n}": reps, f"weight_0_{n}": weight}
    assert client.post("/session/A/0", data=form).status_code == 303


@pytest.mark.parametrize("gone", [0, 1, 2])
def test_clearing_only_the_reps_removes_just_that_set(client, gone):
    _two_lifts()
    login(client)
    sets = [("12", "0"), ("11", "24.25"), ("10", "102.75")]
    _log_sets(client, *sets)
    left = [s for n, s in enumerate(sets) if n != gone]
    sets[gone] = ("", sets[gone][1])
    _log_sets(client, *sets)

    entry = store.load()[0].sessions[0].entries[0]
    assert entry.sets == tuple(SetLog(int(reps), float(weight)) for reps, weight in left)


@pytest.mark.parametrize("weight", ["22.5", "0"])
def test_clearing_the_reps_and_changing_the_weight_is_refused(client, weight):
    _two_lifts()
    login(client)
    _log_sets(client, ("12", "20"), ("11", "20"))
    before = store.load_raw(store.BLOB_NAME)
    response = client.post(
        "/session/A/0",
        data={"reps_0_0": "12", "weight_0_0": "20", "reps_0_1": "", "weight_0_1": weight},
    )
    assert response.status_code == 422
    assert store.load_raw(store.BLOB_NAME) == before
    assert _typed_value(response.text, "weight_0_1") == weight


def test_an_earlier_sessions_weight_is_not_a_set_being_removed_today(client):
    """Only a set recorded today can be removed by clearing its reps."""
    _two_lifts()
    login(client)
    _log_sets(client, ("12", "20"), when=(date.today() - timedelta(days=7)).isoformat())
    before = store.load_raw(store.BLOB_NAME)
    response = client.post("/session/A/0", data={"reps_0_0": "", "weight_0_0": "20"})
    assert response.status_code == 422
    assert store.load_raw(store.BLOB_NAME) == before


def test_emptying_a_recorded_card_is_refused_even_with_a_new_note(client):
    """The note was saved, the sets came back, and the card said "saved"."""
    _two_lifts()
    login(client)
    _log_sets(client, ("12", "20"), ("11", "24.25"))
    before = store.load_raw(store.BLOB_NAME)
    response = client.post(
        "/session/A/0", data={"reps_0_0": "", "weight_0_0": "", "note_0": "seat on 4"}
    )
    assert response.status_code == 422
    assert store.load_raw(store.BLOB_NAME) == before
    card = html.unescape(_card(response.text, "Cable Flyes"))
    assert "Your changes weren't saved: use Remove to take this out." in card
    assert _typed_value(card, "note_0") == "seat on 4"


@pytest.mark.parametrize("path", ["/session/A/extra", "/session/manual/extra"])
@pytest.mark.parametrize(
    ("blank", "says"),
    [("name", "an exercise"), ("slot", "a slot"), ("reps_0", "a weight but no reps")],
)
def test_add_an_exercise_names_what_is_missing_and_keeps_the_rest(client, path, blank, says):
    _two_lifts()
    login(client)
    before = store.load_raw(store.BLOB_NAME)
    typed = {
        "name": 'Dips "wide" <b>é',
        "slot": "chest",
        "reps_0": "9",
        "weight_0": "24.25",
        "note": "slow",
    }
    typed[blank] = ""
    response = client.post(path, data=typed)
    assert store.load_raw(store.BLOB_NAME) == before
    assert says in response.text
    assert "<b>é" not in response.text
    form = response.text[response.text.index('id="add"') :]
    assert {field: _typed_value(form, field) for field in typed} == typed


def test_clearing_the_only_sets_reps_is_never_dropped_behind_a_saved_note(client):
    """Removed or refused, either will do: not "saved" with the set still there."""
    _two_lifts()
    login(client)
    _log_sets(client, ("12", "20"))
    response = client.post(
        "/session/A/0", data={"reps_0_0": "", "weight_0_0": "20", "note_0": "seat on 4"}
    )
    still_there = any(
        s.reps for day in store.load()[0].sessions for e in day.entries for s in e.sets
    )
    assert response.status_code == 422 or not still_there


# --- a stalled lift: the session card and Strength insights agree ----------------


def _stalled_words(page: str) -> list[str]:
    return [html.unescape(r) for r in re.findall(r'class="reason stalled">([^<]*)<', page)]


def _short_flyes(when: str, block_id: str, reps: int):
    return session(when, block_id, "A", entry("Cable Flyes", "chest", (reps, 20), (reps, 20)))


def test_a_stall_in_the_last_block_reads_the_same_on_both_pages(client):
    """Starting a new block must not leave insights calling a lift stalled when
    its session card says nothing of it."""
    store.save(
        Log(
            blocks=(
                block("2026-07-01", exercise(slot="chest", name="Cable Flyes")),
                block("2026-09-01", exercise(slot="chest", name="Cable Flyes")),
            ),
            sessions=(_short_flyes("2026-07-08", "2026-07-01", 6),),
        )
    )
    login(client)
    card = _stalled_words(client.get("/session/A").text)
    assert card == _stalled_words(client.get("/insights/strength/stalled").text)


def test_a_lift_on_both_days_with_two_ranges_reads_the_same_on_both_pages(client):
    """9 reps reaches day A's 8-10 and falls short of day B's 10-12."""
    flyes = exercise(slot="chest", name="Cable Flyes")
    days = {
        "A": Day("Tues", (replace(flyes, rep_low=8, rep_high=10, rep_targets=()),)),
        "B": Day("Thur", (replace(flyes, rep_low=10, rep_high=12, rep_targets=()),)),
    }
    two_ranges = replace(block("2026-09-01", flyes), days=days)
    store.save(Log(blocks=(two_ranges,), sessions=(_short_flyes("2026-09-08", "2026-09-01", 9),)))
    login(client)
    card = _stalled_words(client.get("/session/B").text)
    assert len(card) == 1
    assert card == _stalled_words(client.get("/insights/strength/stalled").text)


def test_a_lift_short_of_both_days_ranges_is_one_stall_with_both_reasons(client):
    flyes = exercise(slot="chest", name="Cable Flyes")
    days = {
        "A": Day("Tues", (replace(flyes, rep_low=8, rep_high=10, rep_targets=()),)),
        "B": Day("Thur", (replace(flyes, rep_low=10, rep_high=12, rep_targets=()),)),
    }
    two_ranges = replace(block("2026-09-01", flyes), days=days)
    store.save(Log(blocks=(two_ranges,), sessions=(_short_flyes("2026-09-08", "2026-09-01", 6),)))
    login(client)
    cards = [_stalled_words(client.get(f"/session/{day}").text)[0] for day in "AB"]
    page = client.get("/insights/strength/stalled").text
    assert _stalled_words(page) == cards
    assert page.count("<div>Cable Flyes</div>") == 1


# --- cable rope height and the struggled tick ----------------------------------


@pytest.fixture
def cabled():
    """A cable movement by name, one that isn't, and a finisher."""
    flyes = exercise(slot="chest", name="Cable Flyes")
    press = exercise(slot="legs", name="Leg Press")
    sled = exercise(slot="finisher", name="Sled Push", sets=0, rep_low=0, rep_high=0)
    store.save(
        Log(
            blocks=(
                Block(
                    id="2026-09-01",
                    name="Test block",
                    started="2026-09-01",
                    days={
                        "A": Day(label="Tues", exercises=(flyes, press, sled)),
                        "B": Day(label="Thur", exercises=(flyes,)),
                    },
                ),
            )
        )
    )


def _done(index: int = 0, reps: str = "11", weight: str = "40", **extra: str) -> dict[str, str]:
    sets = {f"reps_{index}_{n}": reps for n in range(3)}
    return {**sets, **{f"weight_{index}_{n}": weight for n in range(3)}, **extra}


def test_only_a_cable_card_has_a_rope_height_box(client, cabled):
    login(client)
    page = client.get("/session/A").text
    card = _card(page, "Cable Flyes")
    assert _box(card, "height_0")["value"] == ""
    assert _box(card, "note_0")["value"] == ""
    assert "Rope height" in card
    assert "Rope height" not in _card(page, "Leg Press")
    assert 'name="height_' not in _card(page, "Sled Push")


def test_a_rope_height_follows_the_exercise_until_changed_or_cleared(client, cabled):
    login(client)
    client.post("/session/A/0", data={**_done(), "date": "2026-09-08", "height_0": " 12 "})
    for day in ("A", "B"):
        card = _card(client.get(f"/session/{day}").text, "Cable Flyes")
        assert _box(card, "height_0")["value"] == "12"
    assert store.load()[0].exercise_notes == {}

    client.post("/session/B/0", data={**_done(), "height_0": "14"})
    assert store.load()[0].cable_heights == {"Cable Flyes": "14"}
    client.post("/session/B/0", data={**_done(), "height_0": ""})
    assert store.load()[0].cable_heights == {}


def test_a_rope_height_can_be_saved_before_any_sets(client, cabled):
    login(client)
    response = client.post("/session/A/0", data={"height_0": "9", "note_0": ""})
    assert "noted=0" in response.headers["location"]
    log, _ = store.load()
    assert log.cable_heights == {"Cable Flyes": "9"}
    assert log.sessions == ()


def test_a_page_without_the_height_box_keeps_the_height(client, cabled):
    login(client)
    client.post("/session/A/0", data={"height_0": "9"})
    client.post("/session/A/0", data=_done())
    assert store.load()[0].cable_heights == {"Cable Flyes": "9"}


def test_a_refused_save_keeps_the_typed_height_and_struggled_tick(client, cabled):
    login(client)
    client.post("/session/A/0", data={"height_0": "9"})
    response = client.post(
        "/session/A/0", data={"reps_0_0": "12", "height_0": "11", "struggled_0": "1"}
    )
    assert response.status_code == 422
    card = _card(response.text, "Cable Flyes")
    assert _box(card, "height_0")["value"] == "11"
    assert _box(card, "height_0")["data-saved"] == "9"
    assert "checked" in _box(card, "struggled_0")
    assert _box(card, "struggled_0")["data-saved"] == ""
    assert store.load()[0].cable_heights == {"Cable Flyes": "9"}


def test_struggled_is_recorded_on_that_session_shown_ticked_and_removable(client, cabled):
    login(client)
    when = date.today().isoformat()
    card = _card(client.get("/session/A").text, "Cable Flyes")
    assert "checked" not in _box(card, "struggled_0")

    client.post("/session/A/0", data={**_done(), "date": when, "struggled_0": "1"})
    assert store.load()[0].sessions[0].entries[0].struggled
    card = _card(client.get("/session/A").text, "Cable Flyes")
    assert "checked" in _box(card, "struggled_0")
    # Said about next time, not about the session being logged.
    assert "struggled last time" not in card

    client.post("/session/A/0", data={**_done(), "date": when})
    assert not store.load()[0].sessions[0].entries[0].struggled
    assert b"struggled" not in (store.load_raw(store.BLOB_NAME) or b"")


def test_a_struggled_tick_with_no_sets_is_refused_rather_than_dropped(client, cabled):
    login(client)
    response = client.post("/session/A/0", data={"struggled_0": "1", "height_0": "9"})
    assert response.status_code == 422
    assert store.load()[0].cable_heights == {}
    assert "checked" in _box(_card(response.text, "Cable Flyes"), "struggled_0")


def test_after_a_struggle_the_next_card_says_to_stay_at_that_weight(client, cabled):
    login(client)
    client.post(
        "/session/A/0",
        data={**_done(reps="12"), "date": "2026-09-08", "struggled_0": "1"},
    )
    page = client.get("/session/A").text
    card = _card(page, "Cable Flyes")
    assert "You struggled last time — stay at 40kg" in card
    assert "checked" not in _box(card, "struggled_0")
    assert "struggled last time" not in _card(page, "Leg Press")

    # Done again without the tick, the warning goes.
    client.post("/session/A/0", data={**_done(), "date": "2026-09-09"})
    assert "struggled last time" not in _card(client.get("/session/A").text, "Cable Flyes")


def test_a_struggle_is_still_said_in_the_next_block(client, cabled):
    login(client)
    client.post("/session/A/0", data={**_done(), "date": "2026-09-08", "struggled_0": "1"})
    client.post("/block", data={"started": "2026-09-09", "name": "Next"})
    card = _card(client.get("/session/A").text, "Cable Flyes")
    assert "You struggled last time — stay at 40kg" in card
    # A new block's boxes still start without last block's numbers.
    assert _box(card, "weight_0_0")["placeholder"] == ""


def test_a_struggled_lift_is_not_listed_as_stalled(client, cabled):
    login(client)
    client.post("/session/A/0", data={**_done(), "date": "2026-09-08", "struggled_0": "1"})
    assert "Nothing stalled" in client.get("/insights/strength/stalled").text


def _cable_tick(page: str, key: str, index: int) -> bool:
    tag = re.search(rf'<input type="checkbox" name="cable_{key}_{index}"[^>]*>', page)
    assert tag, f"no cable tick for {key} {index}"
    return "checked" in tag[0]


def _edit(client: TestClient, **fields: str) -> None:
    assert client.post("/block/edit", data=fields).status_code == 303


def _cables(day: str = "A") -> list[bool]:
    block_ = store.load()[0].current_block
    assert block_ is not None
    return [e.is_cable for e in block_.days[day].exercises]


def test_edit_block_pre_ticks_cable_by_name_for_tracked_exercises(client, cabled):
    login(client)
    page = client.get("/block/edit").text
    assert _cable_tick(page, "A", 0)
    assert not _cable_tick(page, "A", 1)
    assert 'name="cable_A_2"' not in page


def test_edit_block_keeps_the_cable_choice_both_ways(client, cabled):
    login(client)
    # What the browser sends: the hidden "0", then "1" only when ticked.
    response = client.post(
        "/block/edit",
        content="cable_A_0=0&cable_A_1=0&cable_A_1=1",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 303
    assert _cables() == [False, True, False]
    page = client.get("/block/edit").text
    assert not _cable_tick(page, "A", 0)
    assert _cable_tick(page, "A", 1)
    page = client.get("/session/A").text
    assert "Rope height" not in _card(page, "Cable Flyes")
    assert "Rope height" in _card(page, "Leg Press")


def test_renaming_keeps_the_cable_tick_as_the_box_shows_it(client, cabled):
    login(client)
    _edit(client, name_A_0="DB Flyes", cable_A_0="1", name_A_1="Rope Pushdowns", cable_A_1="0")
    assert _cables() == [True, False, False]
    page = client.get("/block/edit").text
    assert _cable_tick(page, "A", 0)
    assert not _cable_tick(page, "A", 1)


def test_a_new_block_keeps_the_cable_choice_of_an_unchanged_exercise(client, cabled):
    login(client)
    _edit(client, cable_A_0="0", cable_A_1="1")
    client.post("/block", data={"started": "2026-09-09"})
    assert _cables() == [False, True, False]


def test_a_new_block_decides_a_swapped_exercise_by_its_name(client, cabled):
    login(client)
    _edit(client, cable_A_0="0", cable_A_1="1")
    client.post(
        "/block",
        data={"started": "2026-09-09", "name_A_0": "Rope Curls", "name_A_1": "Hack Squat"},
    )
    assert _cables() == [True, False, False]


def test_a_struggle_carried_over_is_not_judged_against_the_new_rep_range(client, cabled):
    """Regression: "dropped to 11, below 15" for a range that was never attempted."""
    login(client)
    client.post("/session/A/0", data={**_done(), "date": "2026-09-08", "struggled_0": "1"})
    client.post("/block", data={"started": "2026-09-09", "rep_low_A_0": "15", "rep_high_A_0": "20"})
    card = _card(client.get("/session/A").text, "Cable Flyes")
    assert "You struggled last time — stay at 40kg" in card
    assert "dropped" not in card


@pytest.mark.parametrize("recorded", [True, False])
def test_adding_one_of_the_days_planned_exercises_is_refused(client, cabled, recorded):
    """Its card would lose the sets it has no boxes for on the next Update."""
    login(client)
    if recorded:
        client.post("/session/A/0", data={**_done(), "struggled_0": "1"})
    before = store.load_raw(store.BLOB_NAME)
    typed = {"name": " cable flyes", "slot": "chest", "reps_0": "8", "weight_0": "40"}
    response = client.post("/session/A/extra", data=typed)
    assert response.status_code == 422
    assert store.load_raw(store.BLOB_NAME) == before
    says = "Nothing was saved: Cable Flyes is in today's plan, so log it on its own card above."
    assert says in html.unescape(response.text)
    form = response.text[response.text.index('id="add"') :]
    assert {field: _typed_value(form, field) for field in typed} == typed


@pytest.mark.parametrize("day", ["A", "manual"])
def test_adding_an_exercise_again_adds_its_sets_to_todays_entry(client, cabled, day):
    login(client)
    path = f"/session/{day}/extra"
    first = {"reps_0": "12", "weight_0": "10", "reps_1": "10", "weight_1": "10", "note": "slow"}
    client.post(path, data={"name": "Dips & <b>", "slot": "chest", **first})
    again = {
        "name": "dips & <b> ",
        "slot": "chset",
        "reps_0": "6",
        "weight_0": "20",
        "note": "deep",
    }
    response = client.post(path, data=again)
    assert response.status_code == 303

    log = store.load()[0]
    (joined,) = log.sessions[0].entries
    assert joined == Entry(
        slot="chest",
        exercise="Dips & <b>",
        sets=(SetLog(12, 10.0), SetLog(10, 10.0), SetLog(6, 20.0)),
        note="slow; deep",
    )
    assert "chset" not in log.slots
    assert "Added to today's Dips &amp; &lt;b&gt;." in client.get(response.headers["location"]).text


def test_adding_more_sets_than_one_exercise_can_have_is_refused(client, cabled):
    login(client)
    path = "/session/manual/extra"
    sets = {f"reps_{n}": "5" for n in range(15)}
    client.post(path, data={"name": "Dips", "slot": "chest", **sets})
    before = store.load_raw(store.BLOB_NAME)
    six = {"name": "dips", "slot": "chest", **{f"reps_{n}": "5" for n in range(6)}}
    response = client.post(path, data=six)
    assert response.status_code == 422
    assert "Dips already has 15 sets today, and 20 is the most." in response.text
    assert _typed_value(response.text, "reps_5") == "5"
    assert store.load_raw(store.BLOB_NAME) == before
    del six["reps_5"]
    assert client.post(path, data=six).status_code == 303
    assert len(store.load()[0].sessions[0].entries[0].sets) == 20


def _known(client: TestClient, day: str = "manual") -> str:
    page = client.get(f"/session/{day}").text
    return html.unescape(_box(page[page.index('id="add"') :], "known")["value"])


def _dips(**more: str) -> dict[str, str]:
    return {"name": "Dips", "slot": "chest", "reps_0": "8", "weight_0": "20", **more}


def _logged_dips() -> tuple[list[tuple[int, float]], str]:
    (found,) = (e for e in store.load()[0].sessions[0].entries if e.exercise == "Dips")
    return [(s.reps, s.weight) for s in found.sets], found.note


@pytest.mark.parametrize("earlier", [0, 1])
def test_sending_an_added_exercise_again_adds_its_sets_once(client, cabled, earlier):
    login(client)
    path = "/session/A/extra"
    for _ in range(earlier):
        client.post(path, data=_dips(known=_known(client, "A"), note="slow"))
    form = _dips(name=" dips" if earlier else "Dips", known=_known(client, "A"), note="deep")
    client.post(path, data=form)
    # Another card, and another set of the same, saved before it is sent again.
    client.post("/session/A/0", data=_done())
    client.post(path, data=_dips(reps_0="5", known=_known(client, "A")))
    once = _logged_dips()
    assert once == ([(8, 20.0)] * (earlier + 1) + [(5, 20.0)], "slow; deep" if earlier else "deep")
    assert client.post(path, data=form).status_code == 303
    assert _logged_dips() == once


def test_sending_again_with_a_new_note_keeps_the_note(client, cabled):
    login(client)
    form = _dips(known=_known(client))
    client.post("/session/manual/extra", data=form)
    client.post("/session/manual/extra", data={**form, "note": "deep"})
    assert _logged_dips() == ([(8, 20.0)], "deep")


def test_the_same_set_done_again_is_added_even_when_another_card_was_saved_meanwhile(
    client, cabled
):
    login(client)
    path = "/session/A/extra"
    client.post(path, data=_dips(known=_known(client, "A")))
    form = _dips(known=_known(client, "A"))
    client.post("/session/A/0", data=_done())
    client.post(path, data=form)
    assert _logged_dips()[0] == [(8, 20.0)] * 2


@pytest.mark.parametrize(
    "known", [None, "", "x", "7", "[]", '{"dips": -1}', '{"dips": "a"}', '{"dips": 9}', "[" * 99999]
)
def test_a_missing_or_junk_count_still_adds_the_sets(client, cabled, known):
    login(client)
    client.post("/session/manual/extra", data=_dips())
    form = _dips() if known is None else _dips(known=known)
    assert client.post("/session/manual/extra", data=form).status_code == 303
    assert _logged_dips()[0] == [(8, 20.0)] * 2


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("earlier", [0, 1])
def test_a_save_that_landed_but_reported_a_conflict_adds_its_sets_once(
    client, cabled, monkeypatch, earlier, known
):
    """The store wrote it, the reply was lost, and its own retry was refused."""
    login(client)
    for _ in range(earlier):
        client.post("/session/manual/extra", data=_dips(note="slow"))
    form = _dips(note="deep", **({"known": _known(client)} if known else {}))
    save, tries = store.save, []

    def land_then_conflict(log, version=None, **kwargs):
        tries.append(True)
        landed = save(log, version, **kwargs)
        if len(tries) == 1:
            raise store.ConflictError("changed underneath")
        return landed

    monkeypatch.setattr(store, "save", land_then_conflict)
    assert client.post("/session/manual/extra", data=form).status_code == 303
    assert len(tries) == 2
    assert _logged_dips() == ([(8, 20.0)] * (earlier + 1), "slow; deep" if earlier else "deep")


def test_a_refused_add_keeps_the_count_it_was_typed_against(client, cabled):
    login(client)
    typed = _known(client)
    client.post("/session/manual/extra", data=_dips(known=typed))
    page = client.post("/session/manual/extra", data=_dips(known=typed, slot="")).text
    box = _box(page[page.index('id="add"') :], "known")
    assert html.unescape(box["value"]) == typed
    assert html.unescape(box["data-fresh"]) == _known(client) != typed


def test_added_sets_are_not_doubled_by_a_retried_save(client, cabled, monkeypatch):
    login(client)
    dips = {"name": "Dips", "slot": "chest", "reps_0": "8"}
    client.post("/session/manual/extra", data=dips)
    save, tries = store.save, []

    def conflict_once(log, version=None, **kwargs):
        tries.append(True)
        if len(tries) == 1:
            raise store.ConflictError("changed underneath")
        return save(log, version, **kwargs)

    monkeypatch.setattr(store, "save", conflict_once)
    assert client.post("/session/manual/extra", data=dips).status_code == 303
    assert len(tries) == 2
    assert len(store.load()[0].sessions[0].entries[0].sets) == 2


def test_a_new_block_keeps_the_cable_choice_of_an_exercise_that_moves(client, cabled):
    """Regression: the choice was matched by position, so reordering lost it."""
    login(client)
    _edit(client, cable_A_0="0", cable_A_1="1")
    client.post(
        "/block",
        data={"started": "2026-09-09", "name_A_0": "Leg Press", "name_A_1": "cable flyes"},
    )
    assert _cables() == [True, False, False]


def test_a_tick_changed_along_with_a_rename_is_the_new_choice(client, cabled):
    login(client)
    _edit(client, name_A_0="Rope Curls", cable_A_0="0", name_A_1="Hack Squat", cable_A_1="1")
    assert _cables() == [False, True, False]


def test_swapping_two_names_in_edit_block_leaves_the_ticks_where_they_show(client, cabled):
    login(client)
    _edit(client, cable_A_0="0", cable_A_1="1")
    _edit(client, name_A_0="Leg Press", cable_A_0="0", name_A_1="Cable Flyes", cable_A_1="1")
    assert _cables() == [False, True, False]


def test_a_save_without_the_cable_boxes_leaves_the_choices(client, cabled):
    login(client)
    _edit(client, cable_A_0="0", cable_A_1="1")
    _edit(client, name="Renamed block")
    assert _cables() == [False, True, False]


def test_the_edit_block_tick_says_what_it_adds(client, cabled):
    login(client)
    assert "Cable (adds a rope height box)" in client.get("/block/edit").text


def test_a_timed_finisher_named_for_a_rope_has_no_height_box_or_ticks(client):
    skipping = exercise(slot="finisher", name="Rope Skipping", sets=0, rep_low=0, rep_high=0)
    store.save(Log(blocks=(block("2026-09-01", skipping),)))
    login(client)
    card = _card(client.get("/session/A").text, "Rope Skipping")
    assert 'name="height_' not in card
    assert 'name="struggled_' not in card
    assert 'name="cable_' not in client.get("/block/edit").text


def test_a_rope_height_carries_into_a_later_block_by_name(client, cabled):
    login(client)
    client.post("/session/A/0", data={"height_0": "7"})
    client.post("/block", data={"started": "2026-09-09", "name_A_1": "Cable Row"})
    page = client.get("/session/A").text
    assert _box(_card(page, "Cable Flyes"), "height_0")["value"] == "7"
    assert _box(_card(page, "Cable Row"), "height_1")["value"] == ""


def test_changing_only_the_height_leaves_the_recorded_sets(client, cabled):
    login(client)
    client.post("/session/A/0", data={**_done(), "height_0": "7"})
    before = store.load()[0].sessions
    client.post("/session/A/0", data={**_done(), "height_0": "8"})
    log, _ = store.load()
    assert log.sessions == before
    assert log.cable_heights == {"Cable Flyes": "8"}


def test_the_rope_height_is_a_number_box_that_takes_decimals(client, cabled):
    login(client)
    box = _box(_card(client.get("/session/A").text, "Cable Flyes"), "height_0")
    assert (box["type"], box["inputmode"], box["step"], box["min"]) == (
        "number",
        "decimal",
        "any",
        "0",
    )


@pytest.mark.parametrize(
    ("typed", "stored"), [("0", "0"), (" 3.5 ", "3.5"), ("07", "7"), ("1_000", "1000")]
)
def test_a_rope_height_is_stored_as_a_number_the_box_can_show(client, cabled, typed, stored):
    login(client)
    assert client.post("/session/A/0", data={"height_0": typed}).status_code == 303
    assert store.load()[0].cable_heights == {"Cable Flyes": stored}


@pytest.mark.parametrize("typed", ["3rd hole", "-1", "nan", "inf"])
def test_a_rope_height_that_is_not_a_number_of_0_or_more_is_refused(client, cabled, typed):
    login(client)
    client.post("/session/A/0", data={"height_0": "9"})
    response = client.post("/session/A/0", data={**_done(), "height_0": typed})
    assert response.status_code == 422
    log, _ = store.load()
    assert (log.cable_heights, log.sessions) == ({"Cable Flyes": "9"}, ())
    card = _card(response.text, "Cable Flyes")
    assert "the rope height has to be a number, 0 or more." in card
    assert _box(card, "height_0")["aria-invalid"] == "true"
    assert _box(card, "reps_0_0")["value"] == "11"


def _store_height(height: str) -> None:
    store.save(store.load()[0].with_cable_height("Cable Flyes", height))


def test_a_height_stored_as_words_is_shown_and_survives_a_save(client, cabled):
    login(client)
    _store_height('3rd "notch" <b>')
    page = client.get("/session/A").text
    card = _card(page, "Cable Flyes")
    assert "Saved as \u201c3rd &#34;notch&#34; &lt;b&gt;\u201d. Enter a number" in card
    box = _box(card, "height_0")
    assert box["value"] == ""
    assert f'id="{box["aria-describedby"]}">Saved as' in card

    # The number box can't hold it, so it posts blank.
    response = client.post("/session/A/0", data={**_done(), "height_0": ""})
    assert response.status_code == 303
    assert store.load()[0].cable_heights == {"Cable Flyes": '3rd "notch" <b>'}

    client.post("/session/A/0", data={**_done(), "height_0": "3"})
    assert store.load()[0].cable_heights == {"Cable Flyes": "3"}
    assert "Saved as" not in client.get("/session/A").text


def test_a_blank_box_over_stored_words_is_not_a_change(client, cabled):
    login(client)
    _store_height("top")
    response = client.post("/session/A/0", data={"height_0": "", "note_0": ""})
    assert response.status_code == 422
    assert "no set has any reps" in response.text


def _struggled_log() -> None:
    """Two outings of one exercise, the first a struggle."""
    sets = (SetLog(11, 40.0),)
    hard = Entry(slot="chest", exercise="Cable Flyes", sets=sets, struggled=True)
    easy = Entry(slot="chest", exercise="Cable Flyes", sets=sets)
    store.save(
        Log(
            sessions=(
                session("2026-09-08", "2026-09-01", "A", hard),
                session("2026-09-15", "2026-09-01", "A", easy),
            )
        )
    )


def test_a_struggled_session_is_marked_in_the_past_session_view(client):
    _struggled_log()
    login(client)
    assert "Struggled" in client.get("/sessions/view?date=2026-09-08&day=A").text
    assert "Struggled" not in client.get("/sessions/view?date=2026-09-15&day=A").text


def test_a_struggled_session_is_marked_in_the_exercise_history(client):
    _struggled_log()
    login(client)
    rows = re.findall(r"<tr>(.*?)</tr>", client.get("/exercise?name=Cable Flyes").text, re.S)
    marked = {
        date_
        for date_ in ("2026-09-08", "2026-09-15")
        for row in rows
        if date_ in row and "struggled" in row
    }
    assert marked == {"2026-09-08"}


def test_a_struggle_under_another_spelling_of_the_same_session_is_still_marked(client):
    entries = (
        Entry(slot="chest", exercise="Dips", sets=(SetLog(8, 0.0),), struggled=True),
        Entry(slot="chest", exercise="dips", sets=(SetLog(8, 0.0),)),
    )
    store.save(Log(sessions=(session("2026-09-08", "b", "A", *entries),)))
    login(client)
    assert "Struggled" in client.get("/sessions/view?date=2026-09-08&day=A").text
    assert "struggled" in client.get("/exercise?name=Dips").text


def test_the_struggled_tick_belongs_to_its_session_only(client, cabled):
    login(client)
    client.post("/session/A/0", data={**_done(), "date": "2026-09-08"})
    client.post("/session/A/0", data={**_done(), "date": "2026-09-15", "struggled_0": "1"})
    log, _ = store.load()
    assert {s.date: s.entries[0].struggled for s in log.sessions} == {
        "2026-09-08": False,
        "2026-09-15": True,
    }
    assert "checked" not in _box(_card(client.get("/session/A").text, "Cable Flyes"), "struggled_0")


def test_unticking_a_past_struggle_takes_the_warning_away(client, cabled):
    login(client)
    client.post("/session/A/0", data={**_done(), "date": "2026-09-08", "struggled_0": "1"})
    client.post("/session/A/0", data={**_done(), "date": "2026-09-08"})
    assert "struggled last time" not in _card(client.get("/session/A").text, "Cable Flyes")


@pytest.mark.parametrize("day", ["A", "B"])
def test_a_changed_cable_tick_applies_to_that_exercise_on_every_day(client, cabled, day):
    """Regression: the other day kept the old value."""
    login(client)
    # The other day's box is posted as it was drawn.
    other = "B" if day == "A" else "A"
    _edit(client, **{f"cable_{day}_0": "0", f"cable_{other}_0": "1"})
    assert (_cables("A")[0], _cables("B")[0]) == (False, False)


# What a browser keeps in a number box (HTML's "valid floating-point number");
# any other value attribute is shown, and posted, as blank.
_NUMBER_BOX_VALUE = re.compile(r"-?(\d+|\d*\.\d+)([eE][+-]?\d+)?")


@pytest.mark.parametrize("stored", ["+3", "3.", "1_000"])
def test_a_height_the_old_text_box_took_survives_saving_the_card_untouched(client, cabled, stored):
    """The number box blanks these, so a save posts nothing and must not erase them."""
    login(client)
    _store_height(stored)
    card = _card(client.get("/session/A").text, "Cable Flyes")
    value = _box(card, "height_0")["value"]
    posted = value if _NUMBER_BOX_VALUE.fullmatch(value) else ""

    response = client.post("/session/A/0", data={**_done(), "height_0": posted})

    assert response.status_code == 303
    kept = store.load()[0].cable_heights.get("Cable Flyes")
    assert kept is not None, f"the stored height {stored!r} was erased"
    assert float(kept) == float(stored)


def test_a_refused_height_over_stored_words_is_described_by_both(client, cabled):
    login(client)
    _store_height("top")
    response = client.post("/session/A/0", data={"height_0": "-1"})
    card = _card(response.text, "Cable Flyes")
    assert _box(card, "height_0")["aria-describedby"] == "refused words_0"


@pytest.mark.parametrize("stored", ["3.50", "07"])
def test_an_older_height_left_as_shown_is_not_a_change(client, cabled, stored):
    login(client)
    _store_height(stored)
    shown = _box(_card(client.get("/session/A").text, "Cable Flyes"), "height_0")["value"]
    response = client.post("/session/A/0", data={"height_0": shown, "note_0": ""})
    assert response.status_code == 422
    assert "no set has any reps" in response.text


# --- removing a recorded exercise ---------------------------------------------


def _remove(client: TestClient, name: str, day: str = "A", when: str | None = None) -> Any:
    form = {"date": when or date.today().isoformat(), "exercise": name}
    return client.post(f"/session/{day}/remove", data=form)


def test_only_a_recorded_card_has_a_remove_button(client):
    _two_lifts()
    login(client)
    assert "Remove" not in client.get("/session/A").text
    _log_sets(client, ("12", "20"))
    page = client.get("/session/A").text
    assert 'aria-label="Remove Cable Flyes"' in _card(page, "Cable Flyes")
    assert "Remove" not in _card(page, "Lat Pulldown")
    assert 'data-confirm="Remove Cable Flyes from this session?"' in page


def test_removing_an_exercise_leaves_everything_else(client):
    _two_lifts()
    login(client)
    today, before = date.today().isoformat(), "2026-09-15"
    lifts = (entry("Cable Flyes", "chest", (12, 20)), entry("Lat Pulldown", "back", (10, 30)))
    others = (
        session(before, "2026-09-01", "A", *lifts),
        session(today, "2026-09-01", "manual", *lifts),
    )
    log, version = store.load()
    store.save(
        replace(
            log,
            sessions=(*others, session(today, "2026-09-01", "A", *lifts)),
            exercise_notes={"Cable Flyes": "seat on 4"},
            cable_heights={"Cable Flyes": "12"},
        ),
        version,
    )

    response = _remove(client, "Cable Flyes")
    assert response.headers["location"] == "/session/A?removed=0#e0"
    left = store.load()[0]
    assert left.sessions == (*others, session(today, "2026-09-01", "A", lifts[1]))
    assert left.exercise_notes == {"Cable Flyes": "seat on 4"}
    assert left.cable_heights == {"Cable Flyes": "12"}

    card = _card(client.get(response.headers["location"]).text, "Cable Flyes")
    assert "Removed Cable Flyes." in card
    assert 'data-logged="0"' in card


def _all_reads(client: TestClient) -> list[str]:
    paths = ("/", "/strength", "/session/A", "/sessions", "/exercises", "/insights/strength")
    return [re.sub(r'nonce="[^"]*"', "", client.get(path).text) for path in paths]


def test_removing_the_last_exercise_is_as_if_the_session_never_happened(client):
    _two_lifts()
    login(client)
    _log_sets(client, ("12", "20"), when=(date.today() - timedelta(days=7)).isoformat())
    before, pages = store.load_raw(store.BLOB_NAME), _all_reads(client)
    _log_sets(client, ("12", "40"))
    assert _all_reads(client) != pages
    _remove(client, "Cable Flyes")
    assert store.load_raw(store.BLOB_NAME) == before
    assert _all_reads(client) == pages


@pytest.mark.parametrize("day", ["A", "manual"])
def test_an_exercise_outside_the_plan_can_be_removed_too(client, day):
    _two_lifts()
    login(client)
    extra = {"slot": "core", "reps_0": "10", "date": date.today().isoformat()}
    for name in ("Plank", 'Dips & "Rows"'):
        client.post(f"/session/{day}/extra", data={"name": name, **extra})
    page = client.get(f"/session/{day}").text
    assert 'aria-label="Remove Plank"' in page

    response = _remove(client, 'Dips & "Rows"', day)
    assert response.headers["location"] == f"/session/{day}?removed=extra#removed"
    assert [e.exercise for e in store.load()[0].sessions[0].entries] == ["Plank"]
    _remove(client, "Plank", day)
    assert store.load()[0].sessions == ()
    page = client.get(f"/session/{day}?removed=extra").text
    assert re.search(r'id="removed"[^>]*>Removed Plank\.<', page)


def test_the_name_of_what_was_removed_is_escaped_and_never_read_from_the_address(client):
    _two_lifts()
    login(client)
    name = 'Dé <b>& "Rows"; x'
    client.post("/session/manual/extra", data={"name": name, "slot": "back", "reps_0": "9"})
    location = _remove(client, name, "manual").headers["location"]
    page = client.get(location).text
    assert "Removed Dé &lt;b&gt;&amp; &#34;Rows&#34;; x." in page
    # Said once: a link to the same address has no name to show.
    assert re.search(r'id="removed"[^>]*>Removed\.<', client.get(location).text)


@pytest.mark.parametrize(
    ("name", "lands"),
    [("Cable Flyes", "e0"), ("Plank", "removed"), ("", "removed")],
)
def test_removing_what_is_not_there_changes_nothing_and_says_so(client, name, lands):
    _two_lifts()
    login(client)
    before = store.load_raw(store.BLOB_NAME)
    response = _remove(client, name)
    assert response.status_code == 303
    page = client.get(response.headers["location"])
    assert page.status_code == 200
    assert response.headers["location"].endswith(f"#{lands}")
    assert re.search(r'role="status">Already removed\.<', page.text)
    assert "Removed" not in page.text
    assert store.load_raw(store.BLOB_NAME) == before


@pytest.mark.parametrize("path", ["/session/A/remove", "/sessions/remove"])
def test_a_name_with_a_line_break_is_removed(client, path):
    """A browser posts every line break as CRLF."""
    today = date.today().isoformat()
    _two_lifts()
    login(client)
    store.update(lambda log: log.with_entry(today, "2026-09-01", "A", entry("Dips\nslow", "chest")))
    form = {"date": today, "day": "A", "exercise": "Dips\r\nslow"}
    assert "already" not in client.post(path, data=form).headers["location"]
    assert store.load()[0].sessions == ()


def test_a_removal_names_only_what_the_log_held(client):
    _two_lifts()
    login(client)
    response = _remove(client, "Never logged")
    assert "health_removed" not in response.headers.get("set-cookie", "")
    assert "Never logged" not in client.get(response.headers["location"]).text


def test_removing_from_an_unknown_day_goes_back_to_strength(client):
    _two_lifts()
    login(client)
    assert _remove(client, "Cable Flyes", "Z").headers["location"] == "/strength"


def test_a_removal_keeps_a_save_that_landed_first(client, monkeypatch):
    _two_lifts()
    login(client)
    _log_sets(client, ("12", "20"))
    today, save = date.today().isoformat(), store.save
    raced: list[bool] = []

    def save_after_another(log, version=None, **kwargs):
        if not raced:
            raced.append(True)
            newer, held = store.load()
            rows = entry("Lat Pulldown", "back", (10, 30))
            save(newer.with_entry(today, "2026-09-01", "A", rows), held)
            raise store.ConflictError("changed underneath")
        return save(log, version, **kwargs)

    monkeypatch.setattr(store, "save", save_after_another)
    assert _remove(client, "Cable Flyes").status_code == 303
    (left,) = store.load()[0].sessions
    assert [e.exercise for e in left.entries] == ["Lat Pulldown"]


def test_a_removal_that_keeps_losing_its_race_is_reported(client, monkeypatch):
    _two_lifts()
    login(client)

    def conflict(_change):
        raise store.ConflictError("changed underneath")

    monkeypatch.setattr(store, "update", conflict)
    response = _remove(client, "Cable Flyes")
    assert response.status_code == 409
    assert "not removed" in response.json()["detail"]


# --- today's manual session, folded away -----------------------------------------


def _log_extra(client: TestClient, name: str, day: str = "manual") -> str:
    """Add an exercise and return the page the save leads to."""
    form = {"date": date.today().isoformat(), "name": name, "slot": "core", "reps_0": "10"}
    response = client.post(f"/session/{day}/extra", data=form)
    return client.get(response.headers["location"]).text


def _folded(page: str) -> re.Match[str]:
    found = re.search(
        r"<details([^>]*)>\s*<summary[^>]*>([^<]*)</summary>(.*?)</details>", page, re.S
    )
    assert found, "nothing folded"
    return found


def test_manual_opened_afresh_folds_away_what_was_logged_earlier(client, seeded):
    login(client)
    for name in ("Plank", "Dips", "Face Pulls"):
        _log_extra(client, name)
    page = client.get("/session/manual").text
    attributes, label, inside = _folded(page).groups()
    assert "open" not in attributes
    assert label == "Logged today (3)"
    for name in ("Plank", "Dips", "Face Pulls"):
        assert f'aria-label="Remove {name}"' in inside
    assert inside.index("Face Pulls") < inside.index("Dips") < inside.index("Plank")
    assert page.index('id="add"') < page.index("<details")
    assert len(store.load()[0].sessions) == 1


def test_the_list_is_open_straight_after_saving_or_removing(client, seeded):
    login(client)
    _log_extra(client, "Plank")
    assert "open" in _folded(_log_extra(client, "Dips"))[1]
    page = client.get(_remove(client, "Dips", "manual").headers["location"]).text
    assert "open" in _folded(page)[1]


def test_manual_with_nothing_logged_has_nothing_to_unfold(client, seeded):
    login(client)
    assert "<details" not in client.get("/session/manual").text


def test_a_planned_days_extras_stay_in_view(client, seeded):
    login(client)
    _log_extra(client, "Plank", "A")
    page = client.get("/session/A").text
    assert "<details" not in page
    assert (
        page.index("Logged today")
        < page.index('aria-label="Remove Plank"')
        < page.index('id="add"')
    )


# --- removing an exercise from a past session ------------------------------------


@pytest.fixture
def past(client):
    """An old block's day the current one lacks, and two sessions in the current block."""
    dips = entry("Dips", "chest", (10, 20.0))
    old = block("2026-07-01", exercise(slot="chest", name="Dips"), name="Summer")
    store.save(
        Log(
            blocks=(
                replace(old, days={"C": replace(old.days["A"], label="Thurs")}),
                block("2026-09-01", exercise(slot="chest", name="Dips")),
            ),
            sessions=(
                session("2026-07-09", "2026-07-01", "C", dips, entry("Rows", "back", (8, 30.0))),
                session("2026-09-08", "2026-09-01", "A", dips),
                session(
                    "2026-09-15",
                    "2026-09-01",
                    "A",
                    entry("dips", "chest", (12, 40.0)),
                    entry("Sled Push", "grip"),
                    entry("Dips", "chest", (11, 60.0)),
                ),
            ),
            exercise_notes={"Dips": "belt"},
        )
    )
    login(client)


def _press_remove(client: TestClient, view: str, name: str) -> Any:
    """Post the form whose button removes `name`, as the page holds it."""
    page = client.get(view).text
    button = re.search(rf'form="([^"]*)"[^>]*aria-label="Remove {re.escape(name)}"', page)
    assert button, f"no Remove button for {name}"
    form = page[page.index(f'id="{button[1]}"') :]
    form = form[: form.index("</form>")]
    assert f'data-confirm="Remove {name} from this session?"' in form
    fields = dict(re.findall(r'name="([^"]*)" value="([^"]*)"', form))
    return client.post("/sessions/remove", data={k: html.unescape(v) for k, v in fields.items()})


def _lifted(when: str) -> list[str]:
    return [e.exercise for s in store.load()[0].sessions if s.date == when for e in s.entries]


@pytest.mark.parametrize("from_block", ["", "&block=2026-07-01"])
def test_an_exercise_is_removed_from_a_session_no_longer_in_the_plan(client, past, from_block):
    view = f"/sessions/view?date=2026-07-09&day=C{from_block}"
    before = store.load()[0]
    back = re.search(r'class="back" href="[^"]*"', client.get(view).text)
    response = _press_remove(client, view, "Dips")
    assert response.headers["location"] == f"{view}&removed=1"
    page = client.get(response.headers["location"]).text
    assert "Removed Dips." in page
    assert back and back[0] in page
    assert _lifted("2026-07-09") == ["Rows"]
    after = store.load()[0]
    assert (after.sessions[1:], after.exercise_notes) == (before.sessions[1:], {"Dips": "belt"})
    # Said once.
    assert "Removed Dips" not in client.get(response.headers["location"]).text


def test_removing_a_merged_line_takes_every_spelling_it_shows(client, past):
    _press_remove(client, "/sessions/view?date=2026-09-15&day=A", "Dips")
    assert _lifted("2026-09-15") == ["Sled Push"]
    assert _lifted("2026-09-08") == ["Dips"]


@pytest.mark.parametrize(
    ("from_block", "lands"),
    [("", "/sessions?removed=1"), ("&block=2026-09-01", "/blocks/view?id=2026-09-01&removed=1")],
)
def test_removing_a_past_sessions_last_exercise_lands_where_it_was_opened(
    client, past, from_block, lands
):
    response = _press_remove(client, f"/sessions/view?date=2026-09-08&day=A{from_block}", "Dips")
    assert response.headers["location"] == lands
    page = client.get(lands)
    assert page.status_code == 200
    assert "Removed Dips." in page.text
    assert "date=2026-09-08" not in page.text


def test_a_past_session_removed_is_as_if_it_never_happened(client, past):
    paths = (
        "/session/A",
        "/strength",
        "/sessions",
        "/exercises",
        "/exercise?name=Dips",
        "/insights/strength/records",
        "/insights/strength/e1rm",
        "/blocks/view?id=2026-09-01",
    )

    def reads() -> list[str]:
        return [re.sub(r'nonce="[^"]*"', "", client.get(path).text) for path in paths]

    log, version = store.load()
    recent = (date.today() - timedelta(days=3)).isoformat()
    log = replace(log, sessions=(*log.sessions[:2], replace(log.sessions[2], date=recent)))
    without = replace(log, sessions=log.sessions[:2])
    version = store.save(without, version)
    expected, raw = reads(), store.load_raw(store.BLOB_NAME)
    store.save(replace(log, slots=(*log.slots, "grip")), version)
    unchanged = [p for p, now, then in zip(paths, reads(), expected, strict=True) if now == then]
    assert unchanged == ["/strength"]
    for name in ("Dips", "Sled Push"):
        _press_remove(client, f"/sessions/view?date={recent}&day=A", name)
    client.get("/sessions")
    assert reads() == expected
    assert store.load_raw(store.BLOB_NAME) == raw


@pytest.mark.parametrize(
    "posted",
    [
        {"date": "2026-09-08", "day": "A", "exercise": "Never logged"},
        {"date": "2026-01-01", "day": "A", "exercise": "Dips"},
        {"date": "//evil", "day": "//evil", "exercise": "Dips", "block": "//evil"},
        {},
    ],
)
def test_removing_what_no_past_session_holds_is_harmless(client, past, posted):
    before = store.load_raw(store.BLOB_NAME)
    response = client.post("/sessions/remove", data=posted)
    assert response.status_code == 303
    assert "evil" not in response.headers["location"]
    assert "health_removed" not in response.headers.get("set-cookie", "")
    page = client.get(response.headers["location"])
    assert page.status_code == 200
    assert re.search(r'id="removed"[^>]*>Already removed\.<', page.text)
    assert store.load_raw(store.BLOB_NAME) == before


def test_a_past_removal_that_keeps_losing_its_race_is_reported(client, past, monkeypatch):
    def conflict(_change):
        raise store.ConflictError("changed underneath")

    monkeypatch.setattr(store, "update", conflict)
    response = _press_remove(client, "/sessions/view?date=2026-09-08&day=A", "Dips")
    assert response.status_code == 409
    assert "not removed" in response.json()["detail"]


def test_a_past_sessions_names_are_escaped_in_its_remove_form(client, past):
    name = 'Dé <b>& "Rows"'
    client.post(
        "/session/manual/extra",
        data={"date": "2026-09-10", "name": name, "slot": "chest", "reps_0": "8"},
    )
    view = "/sessions/view?date=2026-09-10&day=manual"
    assert "<b>&" not in client.get(view).text
    escaped = "Dé &lt;b&gt;&amp; &#34;Rows&#34;"
    response = _press_remove(client, view, escaped)
    assert f"Removed {escaped}." in client.get(response.headers["location"]).text
    assert _lifted("2026-09-10") == []


@pytest.mark.parametrize(("more", "linked"), [(0, False), (1, True)])
def test_recent_sessions_links_to_the_rest_of_the_block_only_when_there_is_more(
    client, past, more, linked
):
    log, version = store.load()
    first = date(2026, 9, 16)
    added = tuple(
        session((first + timedelta(days=n)).isoformat(), "2026-09-01", "A", entry("Dips"))
        for n in range(RECENT_SESSIONS - 2 + more)
    )
    store.save(replace(log, sessions=(*log.sessions, *added)), version)
    page = client.get("/sessions").text
    link = '<a href="/blocks/view?id=2026-09-01">All sessions in this block</a>'
    assert (link in page) == linked
    block_page = client.get("/blocks/view?id=2026-09-01").text
    assert 'class="back" href="/sessions"' in block_page
