"""What a person does with health, in a real browser."""

from __future__ import annotations

import re
import uuid
from datetime import date, timedelta
from urllib.parse import urlparse

import pytest
from appkit import testing
from playwright.sync_api import Dialog, Locator, Page, expect

from .conftest import PASSCODE

# `health seed` starts its block, and logs its first day A, three weeks
# before the day it runs.
SEEDED = (date.today() - timedelta(days=21)).isoformat()

# Every screen reachable from the nav; the autouse console check catches CSP and script errors.
PAGES = [
    "/",
    "/strength",
    "/session/A",
    "/session/B",
    "/session/manual",
    "/sessions",
    f"/sessions/view?date={SEEDED}&day=A",
    "/exercises",
    "/exercises?slot=chest",
    "/exercises?all=1",
    "/exercise?name=DB%20Step%20Ups",
    "/block",
    "/block/edit",
    "/blocks",
    # The seed has only the current block, which opens here though it isn't listed.
    f"/blocks/view?id={SEEDED}",
    "/achievements",
    "/achievements/new",
    "/goals",
    "/goals/new",
    "/conditions",
    "/conditions/new",
    "/diet",
    "/diet/new",
    "/medications",
    "/medications/new",
    "/running",
    "/running/runs",
    "/fitness",
    "/fitness/days",
    "/insights/strength",
    "/insights/strength/e1rm",
    "/insights/strength/volume",
    "/insights/strength/stalled",
    "/insights/strength/records",
    "/insights/fitness",
    "/insights/running",
    "/insights/hr-zones",
    "/insights/ai",
    "/chat",
    "/garmin",
]


def test_a_page_without_a_session_goes_to_login(page: Page) -> None:
    page.goto("/strength")
    assert page.url.endswith("/login")


def test_the_wrong_passcode_is_refused_and_the_right_one_lets_you_in(
    page: Page, console_errors: list[str]
) -> None:
    page.goto("/login")
    page.fill('input[name="passcode"]', "not-it")
    # The 401 logs as a failed resource load, asynchronously, so it is waited for.
    with page.expect_console_message(lambda message: "401" in message.text):
        page.click('form[action="/login"] [type="submit"]')
    expect(page.locator(".reason")).to_have_text("That passcode isn't right.")
    assert page.url.endswith("/login")
    assert all(
        error.startswith("Failed to load resource") and "401" in error for error in console_errors
    ), console_errors
    console_errors.clear()

    testing.log_in(page, PASSCODE)
    assert not page.url.endswith("/login")


@pytest.mark.parametrize("width", [320, 1280])
def test_the_google_button_signs_someone_in(page: Page, google_url: str, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 700})
    page.goto(f"{google_url}/login")
    button = page.get_by_role("link", name="Sign in with Google")
    google, passcode = button.bounding_box(), page.get_by_label("Passcode").bounding_box()
    assert google and passcode
    assert google["y"] + google["height"] < passcode["y"]
    assert google["height"] >= 44 and google["width"] == passcode["width"]
    assert page.evaluate("document.documentElement.scrollWidth - window.innerWidth") <= 0
    button.click()
    expect(page.locator(".tiles")).to_be_visible()
    assert page.url == f"{google_url}/"


@pytest.mark.parametrize("path", PAGES)
def test_every_page_renders_cleanly(signed_in: Page, path: str) -> None:
    response = signed_in.goto(path)
    assert response is not None
    assert response.status == 200, path
    # goto follows redirects: a screen that bounced elsewhere would pass on
    # the page it landed on.
    landed = urlparse(signed_in.url)
    assert landed.path + (f"?{landed.query}" if landed.query else "") == path
    signed_in.wait_for_load_state("load")


SAVES = re.compile("^(Save|Update)$")


def test_a_logged_set_is_there_after_a_reload(signed_in: Page) -> None:
    page = signed_in
    page.goto("/session/A")
    card = page.locator('form[action="/session/A/0"]')
    card.locator('input[name="reps_0_0"]').fill("9")
    card.locator('input[name="weight_0_0"]').fill("41.5")
    card.get_by_role("button", name=SAVES).click()
    page.wait_for_url("**/session/A#e0")

    page.goto("/session/A")
    expect(page.locator('input[name="reps_0_0"]')).to_have_value("9")
    expect(page.locator('input[name="weight_0_0"]')).to_have_value("41.5")


def test_a_manual_exercise_takes_added_sets_and_the_form_clears_after(signed_in: Page) -> None:
    """Regression: the form's on-device draft outlived the save, so the
    exercise just added was typed back into the boxes for the next one."""
    page = signed_in
    name = f"Dips {uuid.uuid4().hex[:6]}"
    page.goto("/session/manual")
    form = page.locator("form#add")
    expect(form.locator(".set")).to_have_count(1)
    form.locator('input[name="name"]').fill(name)
    form.locator('input[name="slot"]').fill("chest")
    form.locator('input[name="reps_0"]').fill("10")
    form.locator('input[name="weight_0"]').fill("20")
    form.locator("#add-set").click()
    form.locator('input[name="reps_1"]').fill("8")
    form.locator('input[name="weight_1"]').fill("22.5")
    form.locator('[type="submit"]').click()
    page.wait_for_url("**/session/manual#add")

    logged = page.locator(".card", has_text=name)
    expect(logged).to_contain_text("10\u00d720kg, 8\u00d722.5kg")
    expect(form.locator('input[name="name"]')).to_have_value("")
    expect(form.locator('input[name="reps_0"]')).to_have_value("")
    expect(form.locator(".set")).to_have_count(1)

    # Still clear after a reload, and a fresh draft is kept as before.
    form.locator('input[name="name"]').fill("Half typed")
    page.reload()
    expect(form.locator('input[name="name"]')).to_have_value("Half typed")


def test_a_new_goal_is_listed_after_a_reload(signed_in: Page) -> None:
    page = signed_in
    title = f"Deadlift {uuid.uuid4().hex[:6]}"
    page.goto("/goals/new")
    page.fill('input[name="title"]', title)
    page.click('form[action="/goals"] [type="submit"]')
    page.wait_for_url("**/goals")

    page.reload()
    expect(page.get_by_text(title)).to_be_visible()


def test_a_new_medication_is_listed_after_a_reload(signed_in: Page) -> None:
    page = signed_in
    name = f"Magnesium {uuid.uuid4().hex[:6]}"
    page.goto("/medications/new")
    page.fill('input[name="name"]', name)
    page.fill('input[name="dose"]', "200 mg")
    page.click('form[action="/medications"] [type="submit"]')
    page.wait_for_url("**/medications")

    page.reload()
    expect(page.get_by_text(name)).to_be_visible()


def test_a_new_drink_is_listed_after_a_reload(signed_in: Page) -> None:
    page = signed_in
    name = f"Green tea {uuid.uuid4().hex[:6]}"
    page.goto("/diet/new?kind=drink")
    page.fill('input[name="name"]', name)
    page.select_option('select[name="days_per_week"]', "3")
    page.click('form[action="/diet"] [type="submit"]')
    page.wait_for_url("**/diet")

    page.reload()
    card = page.locator(".card", has_text=name)
    expect(card).to_contain_text("3 days a week")


def test_back_leaves_a_page_rather_than_stepping_through_its_chips(signed_in: Page) -> None:
    """Switching a page's chips swaps it in place, so Back leaves the page."""
    page = signed_in
    page.goto("/insights/strength")
    page.goto("/insights/strength/e1rm")
    chips = page.locator("[data-replace] a.chip")
    assert chips.count() >= 3
    for i in (1, 2):
        href = chips.nth(i).get_attribute("href")
        assert href is not None
        chips.nth(i).click()
        page.wait_for_url(f"**{href}")
        chips = page.locator("[data-replace] a.chip")

    page.go_back()
    page.wait_for_url("**/insights/strength")
    assert urlparse(page.url).path == "/insights/strength"


def test_back_leaves_garmin_rather_than_stepping_through_its_type_chips(
    signed_in: Page,
) -> None:
    """The activity-type chips share the same in-place swap: the seed has
    cycling and running, so All plus two."""
    page = signed_in
    page.goto("/")
    page.goto("/garmin")
    chips = page.locator("[data-replace] a.chip")
    assert chips.count() >= 3
    for i in (1, 2):
        href = chips.nth(i).get_attribute("href")
        assert href is not None
        chips.nth(i).click()
        page.wait_for_url(f"**{href}")
        chips = page.locator("[data-replace] a.chip")

    page.go_back()
    page.wait_for_url(lambda url: urlparse(url).path == "/")


# --- tester: reps/kg on every box, and history by exercise -------------------


def _unit_inside(box: Locator, unit: str) -> None:
    shown = box.locator("xpath=..").locator(".unit")
    expect(shown).to_have_text(unit)
    expect(shown).to_be_visible()
    outer, inner = box.bounding_box(), shown.bounding_box()
    assert outer is not None and inner is not None
    assert outer["x"] < inner["x"]
    assert inner["x"] + inner["width"] <= outer["x"] + outer["width"]
    assert outer["y"] <= inner["y"]
    assert inner["y"] + inner["height"] <= outer["y"] + outer["height"]
    # The text area stops short of the unit, which the bounding boxes can't show.
    content_right = box.evaluate(
        "el => el.getBoundingClientRect().right"
        " - parseFloat(getComputedStyle(el).paddingRight)"
        " - parseFloat(getComputedStyle(el).borderRightWidth)"
    )
    assert content_right <= inner["x"], (unit, content_right, inner["x"])


@pytest.mark.parametrize("width", [320, 390])
def test_every_set_box_says_reps_or_kg_at_phone_width(signed_in: Page, width: int) -> None:
    """Regression: on a new block's first session the boxes have no
    placeholders, and nothing said which of the two took the reps."""
    page = signed_in
    page.set_viewport_size({"width": width, "height": 800})
    page.goto("/session/B")

    # A screen reader hears which set and which box; the visible unit is not
    # read a second time on top.
    card = page.locator('form[action="/session/B/0"]')
    expect(card.get_by_role("spinbutton", name="Set 1 reps", exact=True)).to_have_attribute(
        "name", "reps_0_0"
    )
    expect(card.get_by_role("spinbutton", name="Set 1 weight in kg", exact=True)).to_have_attribute(
        "name", "weight_0_0"
    )
    expect(card.locator(".unit").first).to_have_attribute("aria-hidden", "true")

    # Every set box on the day, before and after the longest values the form takes.
    boxes = page.locator('form[action^="/session/B/"] .set input[type="number"]')
    count = boxes.count()
    assert count >= 6
    for i in range(count):
        box = boxes.nth(i)
        reps = (box.get_attribute("name") or "").startswith("reps_")
        _unit_inside(box, "reps" if reps else "kg")
        box.fill("100" if reps else "142.5")
        _unit_inside(box, "reps" if reps else "kg")
    # Side by side, nothing pushed off a phone's screen.
    assert page.evaluate("document.documentElement.scrollWidth") <= width

    # A set the add-exercise form adds is named for its own position.
    form = page.locator("form#add")
    form.locator("#add-set").click()
    expect(form.get_by_label("Set 2 reps", exact=True)).to_have_attribute("name", "reps_1")
    expect(form.get_by_label("Set 2 weight in kg", exact=True)).to_have_attribute(
        "name", "weight_1"
    )


def test_a_restored_draft_keeps_its_units(signed_in: Page) -> None:
    page = signed_in
    page.goto("/session/B")
    card = page.locator('form[action="/session/B/1"]')
    card.locator('input[name="reps_1_0"]').fill("8")
    card.locator('input[name="weight_1_0"]').fill("60")
    page.reload()
    reps = card.locator('input[name="reps_1_0"]')
    weight = card.locator('input[name="weight_1_0"]')
    expect(reps).to_have_value("8")
    expect(weight).to_have_value("60")
    _unit_inside(reps, "reps")
    _unit_inside(weight, "kg")


def test_restored_extra_sets_are_labelled_too(signed_in: Page) -> None:
    page = signed_in
    page.set_viewport_size({"width": 360, "height": 740})
    page.goto("/session/manual")
    form = page.locator("form#add")
    form.locator("#add-set").click()
    form.locator("#add-set").click()
    form.locator('input[name="reps_2"]').fill("6")
    form.locator('input[name="weight_2"]').fill("30")
    page.reload()
    expect(form.locator(".set")).to_have_count(3)
    reps = form.get_by_role("spinbutton", name="Set 3 reps", exact=True)
    weight = form.get_by_role("spinbutton", name="Set 3 weight in kg", exact=True)
    expect(reps).to_have_value("6")
    expect(weight).to_have_value("30")
    _unit_inside(reps, "reps")
    _unit_inside(weight, "kg")


def test_an_added_exercise_gets_its_own_history(signed_in: Page) -> None:
    page = signed_in
    name = f"Press {uuid.uuid4().hex[:6]}"
    page.goto("/session/manual")
    form = page.locator("form#add")
    form.locator('input[name="name"]').fill(name)
    form.locator('input[name="slot"]').fill("chest")
    form.locator('input[name="reps_0"]').fill("8")
    form.locator('input[name="weight_0"]').fill("30")
    form.locator('[type="submit"]').click()
    page.wait_for_url("**/session/manual#add")

    page.goto("/strength")
    page.get_by_role("link", name="Exercise history").click()
    page.wait_for_url("**/exercises")
    page.get_by_role("link", name="Chest", exact=True).click()
    page.wait_for_url("**/exercises?slot=chest")
    page.get_by_role("link", name=name, exact=True).click()
    page.wait_for_url("**/exercise?name=*")
    expect(page.locator("section.exercise")).to_contain_text("8 \u00d7 30kg")
    # Back to the muscle it was opened from, then to the tiles.
    page.locator(".back").click()
    page.wait_for_url("**/exercises?slot=chest")
    page.locator(".back").click()
    page.wait_for_url("**/exercises")
    expect(page.locator(".tiles a.tile").last).to_have_text("All exercises")


def test_strength_tiles_open_their_pages_and_lead_back(signed_in: Page) -> None:
    page = signed_in
    page.goto("/strength")
    tiles = page.locator(".tiles a.tile")
    expect(tiles.first).to_contain_text("· next")
    # Laid out side by side by the shared tile grid, not stacked as links.
    first = page.get_by_role("link", name="Recent sessions").bounding_box()
    second = page.get_by_role("link", name="Exercise history").bounding_box()
    assert first is not None and second is not None
    assert first["y"] == second["y"] and first["x"] < second["x"]

    for label, path, heading in (
        ("Recent sessions", "/sessions", "Recent sessions"),
        ("Exercise history", "/exercises", "Exercise history"),
        ("Strength insights", "/insights/strength", "Strength Insights"),
        ("Previous blocks", "/blocks", "Previous blocks"),
        ("Edit block", "/block/edit", "Edit block"),
        ("New block", "/block", "New block"),
    ):
        page.get_by_role("link", name=label).click()
        page.wait_for_url(f"**{path}")
        expect(page.locator(".back")).to_have_attribute("href", "/strength")
        assert heading in page.title()
        page.locator(".back").click()
        page.wait_for_url("**/strength")


@pytest.mark.parametrize(
    ("home_tile", "parent", "tiles"),
    [
        (
            "Running",
            "/running",
            [
                ("Running insights", "/insights/running", "Running Insights"),
                ("HR zones", "/insights/hr-zones", "HR Zone Insights"),
                ("Runs", "/running/runs", "Runs"),
            ],
        ),
        (
            "Fitness & recovery",
            "/fitness",
            [
                ("Fitness insights", "/insights/fitness", "Fitness Insights"),
                ("Days", "/fitness/days", "Days"),
            ],
        ),
    ],
)
def test_running_and_fitness_tiles_open_their_pages_and_lead_back(
    signed_in: Page, home_tile: str, parent: str, tiles: list[tuple[str, str, str]]
) -> None:
    page = signed_in
    page.goto("/")
    page.get_by_role("link", name=home_tile, exact=True).click()
    page.wait_for_url(f"**{parent}")
    expect(page.locator(".tiles a.tile")).to_have_text([label for label, _, _ in tiles])

    for label, path, heading in tiles:
        page.get_by_role("link", name=label, exact=True).click()
        page.wait_for_url(f"**{path}")
        expect(page.locator(".back")).to_have_attribute("href", parent)
        assert heading in page.title()
        page.locator(".back").click()
        page.wait_for_url(f"**{parent}")

    page.locator(".back").click()
    page.wait_for_url(lambda url: urlparse(url).path == "/")


def test_weekly_summary_opens_from_home_and_leads_back(signed_in: Page) -> None:
    page = signed_in
    page.goto("/")
    page.get_by_role("link", name="Weekly summary", exact=True).click()
    page.wait_for_url("**/insights/ai")
    assert "Weekly summary" in page.title()
    expect(page.get_by_role("button", name="Generate insight now")).to_be_visible()
    page.locator(".back").click()
    page.wait_for_url(lambda url: urlparse(url).path == "/")


def test_recent_sessions_shows_a_logged_session(signed_in: Page) -> None:
    page = signed_in
    page.goto("/sessions")
    rows = page.locator("table tr")
    # The seeded log has sessions: a header and at least one row.
    expect(rows.nth(1)).to_be_visible()


def test_a_recent_session_opens_and_leads_back(signed_in: Page) -> None:
    page = signed_in
    page.goto("/sessions")
    page.locator("table tr").nth(1).locator("td a").click()
    page.wait_for_url("**/sessions/view?date=*")
    expect(page.locator("section.exercise").first).to_be_visible()
    expect(page.locator("strong[title='Top set']").first).to_be_visible()
    page.locator(".back").click()
    page.wait_for_url("**/sessions")


def test_a_bookmarked_slot_history_opens_that_muscle(signed_in: Page) -> None:
    page = signed_in
    for old in ("/history/chest", "/history?slot=chest"):
        page.goto(old)
        landed = urlparse(page.url)
        assert (landed.path, landed.query) == ("/exercises", "slot=chest"), old
        expect(page.get_by_role("table")).to_be_visible()


# --- saving a card, and finishing with one unsaved ---------------------------


def _save(page: Page, index: int, day: str = "A") -> None:
    page.locator(f"#e{index}").get_by_role("button", name=SAVES).click()
    page.wait_for_url(f"**/session/{day}#e{index}")


def _fill(page: Page, index: int, reps: str, weight: str) -> None:
    page.locator(f'input[name="reps_{index}_0"]').fill(reps)
    page.locator(f'input[name="weight_{index}_0"]').fill(weight)


def test_a_blank_weight_is_an_error_on_the_card_and_survives_a_reload(
    signed_in: Page, console_errors: list[str]
) -> None:
    page = signed_in
    page.goto("/session/A")
    _fill(page, 2, "9", "")
    page.fill('input[name="note_2"]', "seat on 4")
    # A 422, which Chromium logs as a failed resource load, like the login's 401.
    with page.expect_console_message(lambda message: "422" in message.text):
        page.locator("#e2").get_by_role("button", name=SAVES).click()
    console_errors.clear()

    error = page.locator("#e2 .banner")
    expect(error).to_contain_text("set 1 has reps but no weight")
    expect(error).to_be_in_viewport()
    expect(page.locator('input[name="weight_2_0"]')).to_be_focused()

    # The page is at an address that can be reloaded, as a phone does to a
    # discarded tab, and what was typed is still there.
    assert urlparse(page.url).path == "/session/A"
    page.reload()
    expect(page.locator('input[name="reps_2_0"]')).to_have_value("9")
    expect(page.locator('input[name="note_2"]')).to_have_value("seat on 4")
    expect(page.locator("#e2 .banner")).to_have_count(0)

    _fill(page, 2, "9", "24.25")
    _save(page, 2)
    expect(page.locator('input[name="weight_2_0"]')).to_have_value("24.25")


def test_finish_leaves_when_everything_shown_is_saved(signed_in: Page) -> None:
    page = signed_in
    page.goto("/session/A")
    _fill(page, 0, "9", "41.5")
    _save(page, 0)
    page.get_by_role("link", name="Finish").click()
    page.wait_for_url("**/strength")


def test_finish_warns_about_what_is_not_saved(signed_in: Page) -> None:
    """Regression: Finish left without a word, and the typed sets were never
    recorded."""
    page = signed_in
    page.goto("/session/B")
    warning = page.locator("#unsaved")
    expect(warning).to_be_hidden()
    name = page.locator("#e0 .name").inner_text()
    _fill(page, 0, "9", "40")
    page.fill("#extra-name", "Dips")

    page.get_by_role("link", name="Finish").click()
    expect(warning).to_contain_text("2 exercises aren't saved")
    expect(warning).to_contain_text(name)
    expect(warning).to_contain_text("Dips")
    expect(warning).to_contain_text("stays on this phone for today")
    assert urlparse(page.url).path == "/session/B"

    warning.get_by_role("link", name="Keep editing").click()
    expect(page.locator("#e0")).to_be_in_viewport()
    expect(page.locator('input[name="reps_0_0"]')).to_have_value("9")

    page.get_by_role("link", name="Finish").click()
    warning.get_by_role("link", name="Leave without saving").click()
    page.wait_for_url("**/strength")


def test_an_edit_to_a_saved_card_is_unsaved_until_it_is_saved(signed_in: Page) -> None:
    """Saving another card reloads the page, which used to drop the edit."""
    page = signed_in
    page.goto("/session/A")
    _fill(page, 0, "9", "41.5")
    _save(page, 0)

    _fill(page, 0, "8", "")
    _fill(page, 1, "10", "20")
    _save(page, 1)
    expect(page.locator('input[name="reps_0_0"]')).to_have_value("8")
    expect(page.locator('input[name="weight_0_0"]')).to_have_value("")
    # Shown, so it must not sit under "saved".
    expect(page.locator("#e0 .state")).to_have_text("\u00b7 changes not saved")
    expect(page.locator("#e0")).not_to_have_class("card recorded")
    expect(page.locator("#e1 .state")).to_have_text("\u00b7 saved")
    page.get_by_role("link", name="Finish").click()
    expect(page.locator("#unsaved")).to_contain_text("1 exercise isn't saved")

    # Saved, it no longer counts, and neither does an edit put back as it was.
    _fill(page, 0, "8", "41.5")
    _save(page, 0)
    _fill(page, 0, "7", "41.5")
    _fill(page, 0, "8", "41.5")
    page.get_by_role("link", name="Finish").click()
    page.wait_for_url("**/strength")


@pytest.mark.parametrize(
    ("path", "box", "typed", "named"),
    [
        ("/session/B", 'input[name^="seconds_"]', "2:30", "Sandbag Lunges"),
        ("/session/B", "#extra-name", "Dips", "Dips"),
        ("/session/manual", "#add input[name=reps_0]", "9", "the one being added"),
    ],
)
def test_finish_warns_about_the_finisher_and_an_exercise_being_added(
    signed_in: Page, path: str, box: str, typed: str, named: str
) -> None:
    page = signed_in
    page.goto(path)
    page.locator(box).fill(typed)
    page.get_by_role("link", name="Finish").click()
    expect(page.locator("#unsaved")).to_contain_text(named)
    assert urlparse(page.url).path == path


def test_finish_says_nothing_about_boxes_emptied_again(signed_in: Page) -> None:
    page = signed_in
    page.goto("/session/manual")
    page.locator("#extra-name").fill("Dips")
    page.locator("#extra-name").fill("")
    page.get_by_role("link", name="Finish").click()
    page.wait_for_url("**/strength")


def test_finish_still_warns_after_leaving_and_coming_back(signed_in: Page) -> None:
    """Leaving anyway records nothing, and the typed exercise is still unsaved."""
    page = signed_in
    name = f"Dips {uuid.uuid4().hex[:6]}"
    page.goto("/session/manual")
    page.locator("#extra-name").fill(name)
    page.locator("#extra-slot").fill("chest")
    page.locator("#add input[name=reps_0]").fill("9")
    page.get_by_role("link", name="Finish").click()
    page.get_by_role("link", name="Leave without saving").click()
    page.wait_for_url("**/strength")

    page.goto("/session/manual")
    expect(page.locator(".card", has_text=name).filter(has_text="9\u00d7")).to_have_count(0)
    expect(page.locator("#extra-name")).to_have_value(name)
    page.get_by_role("link", name="Finish").click()
    expect(page.locator("#unsaved")).to_contain_text(name)


def test_a_number_typed_another_way_is_not_a_change(signed_in: Page) -> None:
    page = signed_in
    page.goto("/session/A")
    _fill(page, 3, "12", "5")
    _save(page, 3)
    page.fill('input[name="weight_3_0"]', "5.0")
    expect(page.locator("#e3 .state")).to_have_text("\u00b7 saved")
    page.fill('input[name="weight_3_0"]', "5.25")
    expect(page.locator("#e3 .state")).to_have_text("\u00b7 changes not saved")


def test_the_title_warns_and_leaving_goes_where_it_was_headed(signed_in: Page) -> None:
    page = signed_in
    page.set_viewport_size({"width": 375, "height": 700})
    page.goto("/session/manual")
    page.fill("#extra-name", "Dips")
    leave = page.get_by_role("link", name="Leave without saving")
    page.get_by_role("link", name="Health", exact=True).click()
    expect(page.locator("#unsaved")).to_be_in_viewport(ratio=1)
    # Under the header, not inside its heading.
    expect(page.locator("header #unsaved")).to_have_count(0)
    leave.click()
    page.wait_for_url(lambda url: urlparse(url).path == "/")

    # And the next link tapped, not the last one.
    page.goto("/session/manual")
    page.get_by_role("link", name="Health", exact=True).click()
    page.get_by_role("link", name="Finish").click()
    leave.click()
    page.wait_for_url("**/strength")


def test_the_link_back_to_strength_warns_too(signed_in: Page) -> None:
    page = signed_in
    page.set_viewport_size({"width": 375, "height": 700})
    page.goto("/session/manual")
    back = page.get_by_role("link", name="Strength Training")
    page.fill("#extra-name", "Dips")
    back.click()
    expect(page.locator("#unsaved")).to_contain_text("Dips")
    expect(page.locator("#unsaved")).to_be_in_viewport(ratio=1)
    assert urlparse(page.url).path == "/session/manual"

    page.fill("#extra-name", "")
    back.click()
    page.wait_for_url("**/strength")


def test_back_after_a_save_shows_the_saved_card(signed_in: Page) -> None:
    """Regression: the page from before the save came back, and Finish warned
    about an exercise already recorded."""
    page = signed_in
    page.goto("/session/A")
    _fill(page, 4, "11", "17.5")
    _save(page, 4)
    page.go_back()
    expect(page.locator("#e4 .state")).to_have_text("\u00b7 saved")
    expect(page.locator('input[name="reps_4_0"]')).to_have_value("11")
    page.get_by_role("link", name="Finish").click()
    page.wait_for_url("**/strength")


def test_a_page_kept_whole_by_the_browser_reloads_when_shown_again(signed_in: Page) -> None:
    """A phone's back/forward cache, which headless Chromium doesn't use."""
    page = signed_in
    page.goto("/session/A")
    with page.expect_navigation():
        page.evaluate("dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")


def test_add_an_exercise_says_what_is_missing_and_keeps_every_set(
    signed_in: Page, console_errors: list[str]
) -> None:
    page = signed_in
    name = f"Dips {uuid.uuid4().hex[:6]}"
    page.goto("/session/manual")
    form = page.locator("form#add")
    expect(form).to_contain_text("Leave kg blank for bodyweight")
    page.fill("#extra-name", name)
    form.locator('input[name="reps_0"]').fill("10")
    form.locator("#add-set").click()
    form.locator('input[name="reps_1"]').fill("8")
    with page.expect_console_message(lambda message: "422" in message.text):
        form.locator('[type="submit"]').click()
    console_errors.clear()
    expect(form.locator(".banner")).to_contain_text("it needs a slot")
    expect(form.locator(".banner")).to_be_in_viewport()

    # A reload keeps it all, and it can be completed from there.
    page.reload()
    expect(form.locator(".set")).to_have_count(2)
    expect(form.locator('input[name="reps_1"]')).to_have_value("8")
    page.fill("#extra-slot", "chest")
    form.locator('[type="submit"]').click()
    expect(page.locator(".card", has_text=name)).to_contain_text("10\u00d70kg, 8\u00d70kg")
    expect(page.locator("#extra-name")).to_have_value("")


def test_add_set_goes_at_the_last_row(signed_in: Page) -> None:
    """Regression: a button's own display won over `hidden`."""
    page = signed_in
    page.goto("/session/manual")
    add = page.locator("#add-set")
    rows = int(page.locator("#extra-sets").get_attribute("data-max") or 0)
    for _ in range(rows - 1):
        add.click()
    expect(page.locator("#extra-sets .set")).to_have_count(rows)
    expect(add).to_be_hidden()


def test_a_card_says_saved_again_once_its_boxes_match_again(signed_in: Page) -> None:
    page = signed_in
    page.goto("/session/B")
    _fill(page, 3, "9", "24.25")
    page.locator("#e3 [type=submit]").click()
    state = page.locator("#e3 .state")
    expect(state).to_have_text("· saved")
    page.locator("input[name=reps_3_0]").fill("10")
    expect(state).to_have_text("· changes not saved")
    page.locator("input[name=reps_3_0]").fill("9")
    expect(state).to_have_text("· saved")


def test_back_after_adding_an_exercise_gives_no_false_warning(signed_in: Page) -> None:
    page = signed_in
    name = f"Dips {uuid.uuid4().hex[:6]}"
    page.goto("/session/manual")
    page.locator("#extra-name").fill(name)
    page.locator("#extra-slot").fill("chest")
    page.locator("#add input[name=reps_0]").fill("9")
    page.locator("#add [type=submit]").click()
    page.wait_for_url("**/session/manual#add")
    page.go_back()
    expect(page.locator("#extra-name")).to_have_value("")
    page.get_by_role("link", name="Finish").click()
    page.wait_for_url("**/strength")


def test_back_after_one_save_still_warns_about_another_card(signed_in: Page) -> None:
    """The other side of the false warning: what really is unsaved still counts."""
    page = signed_in
    page.goto("/session/B")
    _fill(page, 4, "9", "24.25")
    page.locator("#note_5").fill("typed, not saved")
    page.locator("#e4 [type=submit]").click()
    page.wait_for_url("**/session/B#e4")
    page.go_back()
    expect(page.locator("#note_5")).to_have_value("typed, not saved")
    page.get_by_role("link", name="Finish").click()
    expect(page.locator("#unsaved")).to_contain_text("1 exercise isn't saved")


def test_a_new_block_is_not_started_until_confirmed(signed_in: Page) -> None:
    page = signed_in
    page.goto("/block")
    asked: list[str] = []

    def decline(dialog: Dialog) -> None:
        asked.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", decline)
    page.get_by_role("button", name="Start new block").click()
    assert len(asked) == 1 and "new block" in asked[0]
    assert urlparse(page.url).path == "/block"
    expect(page.get_by_role("button", name="Start new block")).to_be_enabled()


def test_text_fits_at_phone_width(signed_in: Page) -> None:
    """Regressions at 390px: the version dropped below the app's name, the
    time asleep ran over its dial, and dates broke over two lines."""
    page = signed_in
    page.set_viewport_size({"width": 390, "height": 844})

    page.goto("/strength")
    name = page.locator("h1 a").bounding_box()
    version = page.locator("h1 .version").bounding_box()
    assert name is not None and version is not None
    assert version["y"] < name["y"] + name["height"]

    page.goto("/sessions")
    lines = page.locator("td a").evaluate_all("links => links.map(a => a.getClientRects().length)")
    assert lines and set(lines) == {1}
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    page.goto("/insights/fitness")
    # The longest values there are, whatever the seed's happen to be.
    page.locator(".gauge-val").evaluate_all("""([steps, sleep]) => {
        steps.textContent = '12,345';
        sleep.innerHTML = sleep.innerHTML.replace(/\\d+/, '10').replace(/\\d+(?=\\D*$)/, '50');
    }""")
    assert page.locator(".gauge-val").nth(1).inner_text() == "10h 50m"
    # How far the text's top corners, where the arc is nearest, are inside it.
    gaps = page.locator(".gauge").evaluate_all("""gauges => gauges.map(gauge => {
        const value = gauge.querySelector('.gauge-val');
        const range = document.createRange();
        range.selectNodeContents(value);
        const text = range.getBoundingClientRect();
        const dial = gauge.querySelector('svg').getBoundingClientRect();
        const unit = dial.width / 100;
        const digits = parseFloat(getComputedStyle(value).fontSize) * 0.73;
        const top = (text.top + text.bottom - digits) / 2;
        const up = dial.top + 52 * unit - top;
        return (42 - 4.5) * unit - Math.hypot(text.width / 2, up);
    })""")
    assert len(gaps) == 3 and min(gaps) >= 4, gaps


@pytest.mark.parametrize(
    "path", ["/goals", "/achievements", "/conditions", "/diet", "/medications"]
)
def test_delete_stands_apart_from_save(signed_in: Page, path: str) -> None:
    page = signed_in
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(path)
    page.locator('a[href$="/edit"]').first.click()
    save = page.get_by_role("button", name="Save").bounding_box()
    delete = page.get_by_role("button", name="Delete").bounding_box()
    assert save is not None and delete is not None
    assert delete["y"] - (save["y"] + save["height"]) >= 24


@pytest.mark.parametrize("path", PAGES)
def test_no_page_scrolls_sideways_on_a_phone(signed_in: Page, path: str) -> None:
    page = signed_in
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(path)
    assert page.evaluate("document.documentElement.scrollWidth") <= 390


def test_a_pasted_link_does_not_make_the_page_scroll_sideways(signed_in: Page) -> None:
    page = signed_in
    page.set_viewport_size({"width": 390, "height": 844})
    title = f"Race {uuid.uuid4().hex[:6]}"
    page.goto("/goals/new")
    page.fill('input[name="title"]', title)
    page.fill(
        'input[name="note"]', "https://example.com/activities/12345678901/overview-and-splits"
    )
    page.get_by_role("button", name="Add goal").click()
    page.wait_for_url("**/goals")
    expect(page.get_by_text(title)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth") <= 390


@pytest.mark.parametrize(
    ("path", "box"),
    [
        ("/goals", "title"),
        ("/achievements", "title"),
        ("/conditions", "body_part"),
        ("/diet", "name"),
        ("/medications", "name"),
    ],
)
def test_one_long_word_does_not_make_a_list_scroll_sideways(
    signed_in: Page, path: str, box: str
) -> None:
    page = signed_in
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{path}/new")
    word = uuid.uuid4().hex * 3
    page.fill(f'input[name="{box}"]', word)
    page.fill('input[name="note"]', word)
    page.locator('form [type="submit"]').click()
    page.wait_for_url(f"**{path}")
    assert page.evaluate("document.documentElement.scrollWidth") <= 390


def test_a_refused_form_can_be_reloaded(signed_in: Page, console_errors: list[str]) -> None:
    """Regression: the refusal was left at the address it was posted to, which
    a reload opened as a 405 or as the list."""
    page = signed_in
    page.goto("/goals")
    page.locator('a[href$="/edit"]').first.click()
    edit = urlparse(page.url).path
    forms = (
        ("/goals/new", "title", " "),
        (edit, "title", " "),
        ("/diet/new?kind=drink", "name", " "),
        ("/block", "started", SEEDED),
    )
    page.on("dialog", lambda dialog: dialog.accept())
    for path, box, value in forms:
        page.goto(path)
        page.fill(f'input[name="{box}"]', value)
        with page.expect_console_message(lambda message: "422" in message.text):
            page.locator('form [type="submit"]').first.click()
        expect(page.get_by_role("alert")).to_contain_text("Nothing was saved")
        console_errors.clear()
        landed = urlparse(page.url)
        assert landed.path + (f"?{landed.query}" if landed.query else "") == path
        response = page.reload()
        assert response is not None and response.status == 200
        expect(page.locator(f'input[name="{box}"]')).to_be_visible()


def test_the_height_box_and_struggled_tick_are_drafted_warned_about_and_saved(
    signed_in: Page,
) -> None:
    page = signed_in
    page.goto("/session/B")
    # Slot 0 is the seed's cable flyes.
    height = page.locator('input[name="height_0"]')
    tick = page.locator('input[name="struggled_0"]')
    before = height.input_value()
    height.fill(f"{before}.5")
    tick.check()
    page.get_by_role("link", name="Finish").click()
    expect(page.locator("#unsaved")).to_contain_text("1 exercise isn't saved")

    page.reload()
    expect(height).to_have_value(f"{before}.5")
    expect(tick).to_be_checked()

    _fill(page, 0, "11", "12.5")
    page.locator("#e0").get_by_role("button", name=SAVES).click()
    page.wait_for_url("**/session/B#e0")
    expect(height).to_have_value(f"{before}.5")
    expect(tick).to_be_checked()
    expect(page.locator("#e0 .state")).to_have_text("· saved")

    tick.uncheck()
    expect(page.locator("#e0 .state")).to_have_text("· changes not saved")
    page.locator("#e0").get_by_role("button", name=SAVES).click()
    page.wait_for_url("**/session/B#e0")
    expect(tick).not_to_be_checked()


def test_the_finishers_time_label_stays_on_one_line(signed_in: Page) -> None:
    """Regression: the narrow set-number column broke it into "tim" and "e"."""
    page = signed_in
    page.set_viewport_size({"width": 320, "height": 700})
    page.goto("/session/A")
    label = page.locator(".set span", has_text="time")
    assert label.evaluate("el => el.getClientRects().length && el.offsetHeight") < 30


# --- removing a recorded exercise ---------------------------------------------


def test_a_removal_asks_first_and_keeps_only_the_other_cards_typing(signed_in: Page) -> None:
    page = signed_in
    page.goto("/session/A")
    _fill(page, 0, "9", "41.5")
    _save(page, 0)
    _fill(page, 0, "8", "77")
    _fill(page, 3, "6", "33")
    remove = page.locator("#e0").get_by_role("button", name="Remove")
    asked: list[str] = []

    def refuse(dialog: Dialog) -> None:
        asked.append(dialog.message)
        dialog.dismiss()

    page.fill('input[name="note_0"]', "seat on 4")
    page.once("dialog", refuse)
    remove.click()
    assert asked[-1].endswith("from this session? Its unsaved note goes too.")
    page.fill('input[name="note_0"]', "")
    page.once("dialog", refuse)
    remove.click()
    assert asked[-1].endswith("from this session?")
    expect(page.locator("#e0 .state")).to_have_text("\u00b7 changes not saved")
    expect(remove).to_be_enabled()

    page.once("dialog", lambda dialog: dialog.accept())
    remove.click()
    expect(page.locator("#e0")).to_contain_text("Removed Low-to-High Cable Flyes.")
    expect(page.locator("#e0")).to_be_in_viewport()
    for _ in range(2):
        expect(page.locator('input[name="reps_0_0"]')).to_have_value("")
        expect(page.locator('input[name="weight_0_0"]')).to_have_value("")
        expect(page.locator("#e0 .state")).to_have_count(0)
        expect(page.locator('input[name="reps_3_0"]')).to_have_value("6")
        expect(page.locator('input[name="weight_3_0"]')).to_have_value("33")
        page.reload()


def test_remove_can_only_be_tapped_once(signed_in: Page) -> None:
    page = signed_in
    page.goto("/session/A")
    _fill(page, 0, "9", "41.5")
    _save(page, 0)
    page.evaluate("window.addEventListener('submit', (event) => event.preventDefault())")
    page.once("dialog", lambda dialog: dialog.accept())
    remove = page.locator("#e0").get_by_role("button", name="Remove")
    remove.click()
    expect(remove).to_be_disabled()


def test_remove_stands_apart_from_update(signed_in: Page) -> None:
    page = signed_in
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/session/A")
    _fill(page, 0, "9", "41.5")
    _save(page, 0)
    update = page.locator("#e0").get_by_role("button", name="Update").bounding_box()
    remove = page.locator("#e0").get_by_role("button", name="Remove").bounding_box()
    assert update is not None and remove is not None
    assert remove["y"] - (update["y"] + update["height"]) >= 24


def test_manual_reopened_after_finish_folds_what_was_logged(signed_in: Page) -> None:
    page = signed_in
    page.set_viewport_size({"width": 390, "height": 844})
    name = f"Dips {uuid.uuid4().hex[:6]}"
    page.goto("/session/manual")
    form = page.locator("form#add")
    form.locator('input[name="name"]').fill(name)
    form.locator('input[name="slot"]').fill("chest")
    form.locator('input[name="reps_0"]').fill("10")
    form.locator('[type="submit"]').click()
    logged = page.locator(".card", has_text=name)
    expect(logged).to_be_visible()

    page.get_by_role("link", name="Finish").click()
    page.locator('a[href="/session/manual"]').click()
    expect(form.locator('input[name="name"]')).to_have_value("")
    expect(logged).to_be_hidden()

    page.get_by_text("Logged today").click()
    expect(logged).to_be_visible()
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name=f"Remove {name}").click()
    expect(page.locator("#removed")).to_be_in_viewport()
    expect(page.locator(".card", has_text=name)).to_have_count(0)


def test_remove_on_a_past_session_sits_with_its_own_sets(signed_in: Page) -> None:
    page = signed_in
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"/sessions/view?date={SEEDED}&day=A")
    first = page.locator("section.exercise").first
    sets = first.locator("p").last.bounding_box()
    remove = first.get_by_role("button", name="Remove").bounding_box()
    following = page.locator("section.exercise h2").nth(1).bounding_box()
    assert sets and remove and following
    above = remove["y"] - (sets["y"] + sets["height"])
    below = following["y"] - (remove["y"] + remove["height"])
    assert below >= 2 * above
