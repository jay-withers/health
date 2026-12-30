"""A whole gym visit on a phone: log, mistype, correct, remove, finish, come back.

The server's log is shared by every browser test, so each visit takes out what it logged.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from playwright.sync_api import Page, Route, expect

from .test_journeys import SAVES


@pytest.fixture
def phone(signed_in: Page) -> Iterator[Page]:
    signed_in.set_viewport_size({"width": 390, "height": 844})
    signed_in.on("dialog", lambda dialog: dialog.accept())
    yield signed_in
    signed_in.unroute_all()
    for day in ("B", "manual"):
        signed_in.goto(f"/session/{day}")
        while signed_in.locator("form[data-confirm]").count():
            form = signed_in.locator("form[data-confirm]").first
            with signed_in.expect_navigation():
                form.evaluate("form => form.submit()")


def _log(page: Page, index: int, reps: str, weight: str) -> None:
    page.fill(f'input[name="reps_{index}_0"]', reps)
    page.fill(f'input[name="weight_{index}_0"]', weight)
    page.locator(f"#e{index}").get_by_role("button", name=SAVES).click()
    page.wait_for_url(f"**/session/B#e{index}")
    expect(page.locator(f"#e{index} .state")).to_have_text("· saved")


def _add(page: Page, name: str, reps: str = "10") -> None:
    form = page.locator("form#add")
    form.locator('input[name="name"]').fill(name)
    form.locator('input[name="slot"]').fill("core")
    form.locator('input[name="reps_0"]').fill(reps)
    form.get_by_role("button", name="Add exercise").click()
    expect(page.get_by_role("button", name=f"Remove {name}")).to_be_visible()


def test_a_planned_visit_from_strength_to_recent_sessions(phone: Page) -> None:
    page, extra = phone, f"Plank {uuid.uuid4().hex[:6]}"
    page.goto("/strength")
    page.locator('a[href="/session/B"]').click()
    _log(page, 0, "12", "15")
    _log(page, 1, "10", "250")
    _log(page, 1, "10", "60")
    _log(page, 2, "9", "35")
    _add(page, extra)
    page.fill('input[name="reps_3_0"]', "7")
    page.fill("#extra-name", "Half typed")

    page.get_by_role("button", name=f"Remove {extra}").click()
    expect(page.locator("#removed")).to_be_in_viewport()
    page.locator("#e2").get_by_role("button", name="Remove").click()
    expect(page.locator("#e2")).to_contain_text("Removed Lying Leg Curls.")
    expect(page.locator("#progress")).to_have_text("2 of 7 recorded today")

    page.get_by_role("link", name="Finish").click()
    expect(page.locator("#unsaved-text")).to_contain_text("2 exercises aren't saved")
    page.get_by_role("link", name="Leave without saving").click()
    page.wait_for_url("**/strength")

    page.locator('a[href="/session/B"]').click()
    expect(page.locator('input[name="weight_1_0"]')).to_have_value("60")
    expect(page.locator('input[name="reps_2_0"]')).to_have_value("")
    expect(page.locator('input[name="reps_3_0"]')).to_have_value("7")
    expect(page.locator("#extra-name")).to_have_value("Half typed")

    page.goto("/sessions")
    page.locator('a[href*="day=B"]').first.click()
    expect(page.locator("body")).to_contain_text("60kg")
    for gone in (extra, "Lying Leg Curls", "250kg"):
        expect(page.locator("body")).not_to_contain_text(gone)


def test_a_manual_visit_finished_reopened_and_undone(phone: Page) -> None:
    page = phone
    first, second = (f"{name} {uuid.uuid4().hex[:6]}" for name in ("Dips", "Rows"))
    page.goto("/strength")
    page.locator('a[href="/session/manual"]').click()
    _add(page, first)
    page.get_by_role("link", name="Finish").click()
    page.wait_for_url("**/strength")

    page.locator('a[href="/session/manual"]').click()
    expect(page.locator("#extra-name")).to_have_value("")
    expect(page.get_by_text(first)).to_be_hidden()
    _add(page, second)
    expect(page.get_by_text(first)).to_be_visible()
    page.reload()
    expect(page.get_by_text(first)).to_be_hidden()

    page.fill("#extra-name", "Half typed")
    page.locator("summary").click()
    page.get_by_role("button", name=f"Remove {first}").click()
    expect(page.locator("#removed")).to_be_in_viewport()
    expect(page.get_by_text(second)).to_be_visible()
    expect(page.locator("#extra-name")).to_have_value("Half typed")
    page.get_by_role("button", name=f"Remove {second}").click()
    expect(page.locator("#removed")).to_be_visible()
    expect(page.locator("details")).to_have_count(0)
    page.goto("/sessions")
    expect(page.locator('a[href*="day=manual"]')).to_have_count(0)


def test_a_second_tab_removing_the_same_exercise_is_harmless(phone: Page) -> None:
    page = phone
    page.goto("/session/B")
    _log(page, 0, "12", "15")
    _log(page, 1, "10", "60")
    other = page.context.new_page()
    other.on("dialog", lambda dialog: dialog.accept())
    other.goto("/session/B")
    for tab, says in ((page, "Removed High-to-Low Cable Flyes."), (other, "Already removed.")):
        tab.locator("#e0").get_by_role("button", name="Remove").click()
        expect(tab.locator("#e0")).to_contain_text(says)
        expect(tab.locator('input[name="reps_0_0"]')).to_have_value("")
        expect(tab.locator('input[name="reps_1_0"]')).to_have_value("10")
    other.close()


def test_enter_in_a_recorded_card_updates_it_and_never_removes_it(phone: Page) -> None:
    page = phone
    page.goto("/session/B")
    _log(page, 0, "12", "15")
    page.fill('input[name="reps_0_0"]', "11")
    page.press('input[name="reps_0_0"]', "Enter")
    page.wait_for_load_state()
    expect(page.locator("#e0 .state")).to_have_text("· saved")
    expect(page.locator('input[name="reps_0_0"]')).to_have_value("11")


def test_a_recorded_card_can_be_removed_from_its_refused_update(
    phone: Page, console_errors: list[str]
) -> None:
    page = phone
    page.goto("/session/B")
    _log(page, 0, "12", "15")
    page.fill('input[name="reps_0_0"]', "")
    page.fill('input[name="weight_0_0"]', "")
    with page.expect_console_message(lambda message: "422" in message.text):
        page.locator("#e0").get_by_role("button", name=SAVES).click()
    console_errors.clear()
    expect(page.locator("#e0 .banner")).to_contain_text("use Remove")
    page.locator("#e0").get_by_role("button", name="Remove").click()
    expect(page.locator("#e0")).to_contain_text("Removed High-to-Low Cable Flyes.")
    expect(page.locator("#e0 .banner")).to_have_count(0)


def test_a_removal_that_fails_loses_nothing_typed(phone: Page, console_errors: list[str]) -> None:
    """Such as while saving is paused."""
    page = phone
    page.goto("/session/B")
    _log(page, 0, "12", "15")
    page.fill('input[name="reps_0_0"]', "8")
    page.fill('input[name="reps_3_0"]', "7")

    def paused(route: Route) -> None:
        route.fulfill(status=503, json={"detail": "Not saved: saving is paused"})

    page.route("**/session/B/remove", paused)
    with page.expect_console_message(lambda message: "503" in message.text):
        page.locator("#e0").get_by_role("button", name="Remove").click()
    console_errors.clear()
    expect(page.locator("body")).to_contain_text("saving is paused")
    page.go_back()
    expect(page.locator("#e0 .state")).to_have_text("· changes not saved")
    expect(page.locator('input[name="reps_0_0"]')).to_have_value("8")
    expect(page.locator('input[name="reps_3_0"]')).to_have_value("7")
    expect(page.locator("#e0").get_by_role("button", name="Remove")).to_be_enabled()


def _add_dips(page: Page, name: str) -> None:
    for box, value in {"name": name, "slot": "chest", "reps_0": "8", "weight_0": "20"}.items():
        page.fill(f'#add input[name="{box}"]', value)


def _tap_add(page: Page) -> None:
    with page.expect_navigation(url="**/session/B#add"):
        page.get_by_role("button", name="Add exercise").click()


def _tap_add_and_lose_the_reply(page: Page) -> None:
    def lose(route: Route) -> None:
        route.fetch(max_redirects=0)
        route.abort()

    page.route("**/session/B/extra", lose)
    with page.expect_event("requestfailed"):
        page.get_by_role("button", name="Add exercise").click()
    page.unroute_all()


def test_an_add_whose_reply_was_lost_is_recorded_once_when_sent_again(
    phone: Page, console_errors: list[str]
) -> None:
    page, name = phone, f"Dips {uuid.uuid4().hex[:6]}"
    logged = page.locator("div.card", has_text=name).locator(".last").first
    once = "8\u00d720kg"
    page.goto("/session/B")
    _add_dips(page, name)
    _tap_add(page)
    expect(logged).to_have_text(once)

    _add_dips(page, name)
    _tap_add_and_lose_the_reply(page)
    page.goto("/session/B")
    expect(page.locator("#extra-name")).to_have_value(name)
    expect(logged).to_have_text(f"{once}, {once}")
    _log(page, 0, "12", "15")
    _tap_add(page)
    expect(logged).to_have_text(f"{once}, {once}")
    expect(page.locator("#extra-name")).to_have_value("")
    console_errors.clear()

    # The same set done once more, typed before another card was saved.
    _add_dips(page, name)
    _log(page, 1, "10", "60")
    _tap_add(page)
    expect(logged).to_have_text(f"{once}, {once}, {once}")


def test_boxes_emptied_after_a_lost_reply_start_a_new_add(
    phone: Page, console_errors: list[str]
) -> None:
    page, name = phone, f"Dips {uuid.uuid4().hex[:6]}"
    page.goto("/session/B")
    _add_dips(page, name)

    _tap_add_and_lose_the_reply(page)
    page.goto("/session/B")
    console_errors.clear()
    for box in ("name", "slot", "reps_0", "weight_0"):
        page.fill(f'#add input[name="{box}"]', "")
    _add_dips(page, name)
    _tap_add(page)
    logged = page.locator("div.card", has_text=name).locator(".last").first
    expect(logged).to_have_text("8\u00d720kg, 8\u00d720kg")


def test_a_logged_session_is_undone_from_recent_sessions(signed_in: Page) -> None:
    page = signed_in
    page.set_viewport_size({"width": 390, "height": 844})
    first, second = (f"{name} {uuid.uuid4().hex[:6]}" for name in ("Dips", "Rows"))
    page.goto("/session/manual")
    for name in (first, second):
        _add(page, name)
    page.goto("/sessions")
    page.locator('a[href*="day=manual"]').first.click()
    remove = page.get_by_role("button", name=f"Remove {first}")

    page.once("dialog", lambda dialog: dialog.dismiss())
    remove.click()
    expect(remove).to_be_enabled()
    page.once("dialog", lambda dialog: dialog.accept())
    remove.click()
    expect(page.locator("#removed")).to_have_text(f"Removed {first}.")
    expect(page.locator("section.exercise")).to_have_count(1)
    page.reload()
    expect(page.locator("section.exercise")).to_have_count(1)
    expect(page.locator("#removed")).to_have_count(0)

    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name=f"Remove {second}").click()
    expect(page.locator("#removed")).to_have_text(f"Removed {second}.")
    expect(page.locator(".back")).to_have_text("← Strength Training")
    expect(page.locator('a[href*="day=manual"]')).to_have_count(0)
