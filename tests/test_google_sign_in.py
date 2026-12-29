"""Signing in with Google, beside the passcode. appkit tests the flow itself."""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from collections.abc import Iterator
from urllib.error import URLError
from urllib.parse import parse_qsl, urlsplit

import pytest
from appkit import csrf, googlesignin
from fastapi.testclient import TestClient
from starlette.routing import Route

from health.api import deps, routes
from health.api.main import create_app

from . import fake_google
from .fake_google import PERSON, PUBLIC_URL, config, set_up, start
from .test_api import login, login_data

BUTTON = f'href="{PUBLIC_URL}/login/google"'
CALLBACK = "/login/google/callback"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(), base_url=PUBLIC_URL, follow_redirects=False) as entered:
        yield entered


@pytest.fixture
def allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    set_up(monkeypatch, config(PERSON))


def signed_in(client: TestClient) -> bool:
    return client.get("/").status_code == 200


# --- the sign-in page --------------------------------------------------------


@pytest.mark.usefixtures("allowed")
def test_the_google_button_comes_before_the_passcode(client):
    page = client.get("/login").text
    assert page.index(BUTTON) < page.index('name="passcode"')
    assert "autofocus" not in page


def test_a_trailing_slash_on_the_public_url_is_not_doubled(client, monkeypatch):
    set_up(monkeypatch, config(PERSON), f"{PUBLIC_URL}/")
    assert BUTTON in client.get("/login").text


@pytest.mark.usefixtures("allowed")
def test_the_button_starts_on_the_public_urls_host():
    """The run.app address answers too, but its cookies never reach the callback."""
    client = TestClient(create_app(), base_url="https://health-abc.a.run.app")
    assert BUTTON in client.get("/login").text


@pytest.mark.parametrize(
    ("raw", "public_url"),
    [
        ("", PUBLIC_URL),
        ("not json", PUBLIC_URL),
        ('{"client_id": "a", "client_secret": "b"}', PUBLIC_URL),
        (config(PERSON), ""),
        (config(PERSON), "health.example.com"),
        (config(PERSON), "ftp://host"),
        (config(PERSON), "https://host/path"),
        (config(PERSON), "https://host?x"),
        (config(PERSON), "https://a b"),
    ],
)
def test_without_google_the_page_is_only_the_passcode(client, monkeypatch, raw, public_url):
    set_up(monkeypatch, raw, public_url)
    page = client.get("/login")
    assert page.status_code == 200
    assert "google" not in page.text.lower()
    assert "autofocus" in page.text
    assert client.get("/login/google").headers["location"] == "/login"
    login(client)
    assert signed_in(client)


def test_a_secret_that_cannot_be_read_leaves_the_passcode(client, monkeypatch):
    set_up(monkeypatch, "")

    def refuse(name: str, *, project: str) -> str:
        raise RuntimeError("403")

    monkeypatch.setattr("health.settings.secretmanager.resolve_optional", refuse)
    page = client.get("/login")
    assert page.status_code == 200
    assert "google" not in page.text.lower()
    login(client)
    assert signed_in(client)


@pytest.mark.usefixtures("allowed")
def test_a_wrong_passcode_is_named_and_its_box_is_ready_again(client):
    page = client.post("/login", data=login_data(client, "nope"))
    assert page.status_code == 401
    assert '<p class="reason stalled" role="alert">That passcode isn&#39;t right.</p>' in page.text
    assert BUTTON in page.text and "autofocus" in page.text


# --- starting up --------------------------------------------------------------


def looked_up_at_startup(monkeypatch, answer) -> list[str]:
    """The names looked up from here on, each answered by `answer`."""
    names: list[str] = []

    def look_up(name: str, *, project: str) -> str:
        names.append(name)
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return answer()

    set_up(monkeypatch, "")
    monkeypatch.setattr("health.settings.secretmanager.resolve_optional", look_up)
    return names


def test_startup_reads_the_secret_so_the_first_page_does_not_wait(monkeypatch):
    names = looked_up_at_startup(monkeypatch, lambda: config(PERSON))
    with TestClient(create_app(), base_url=PUBLIC_URL) as client:
        assert names == ["GOOGLE-SIGN-IN"]
        assert BUTTON in client.get("/login").text
        assert names == ["GOOGLE-SIGN-IN"]


def test_a_secret_startup_cannot_read_leaves_the_passcode(monkeypatch):
    names = looked_up_at_startup(monkeypatch, lambda: 1 / 0)
    with TestClient(create_app(), base_url=PUBLIC_URL, follow_redirects=False) as client:
        assert names == ["GOOGLE-SIGN-IN"]
        assert "google" not in client.get("/login").text.lower()
        login(client)
        assert signed_in(client)


def test_a_secret_that_is_slow_to_read_does_not_hold_up_startup(monkeypatch):
    """Cloud Run kills an instance that isn't up within a minute, passcode and all."""
    answered = threading.Event()
    finished = threading.Event()
    available = deps.google.available

    def look_up() -> bool:
        try:
            return available()
        finally:
            finished.set()

    names = looked_up_at_startup(monkeypatch, lambda: str(answered.wait(10)))
    monkeypatch.setattr(deps.google, "available", look_up)
    monkeypatch.setattr("health.api.main.SIGN_IN_WAIT_SECONDS", 0.01)
    with TestClient(create_app(), base_url=PUBLIC_URL) as client:
        try:
            assert client.get("/health").status_code == 200
            assert names == ["GOOGLE-SIGN-IN"]
            assert not answered.is_set()
        finally:
            answered.set()
            # Or its answer is cached during a later test.
            assert finished.wait(10)


# --- getting in --------------------------------------------------------------


@pytest.mark.usefixtures("allowed")
def test_someone_on_the_list_lands_on_the_home_page_signed_in(client):
    response = client.get(start(client))
    assert (response.status_code, response.headers["location"]) == (303, "/")
    assert signed_in(client)


@pytest.mark.usefixtures("allowed")
def test_the_passcode_still_works_beside_google(client):
    login(client)
    assert signed_in(client)


def test_taking_someone_off_the_list_ends_their_session(client, monkeypatch):
    set_up(monkeypatch, config(PERSON))
    client.get(start(client))
    assert signed_in(client)
    set_up(monkeypatch, config("sam@example.com"))
    assert not signed_in(client)


# --- not getting in ----------------------------------------------------------


def refused(client: TestClient, url: str, message: str) -> None:
    page = client.get(url)
    assert page.status_code == 403
    said = re.search(r'<p class="reason stalled" role="alert">(.*?)</p>', page.text)
    assert said and message in said.group(1)
    # The way in is still there, and what Google sent isn't.
    assert BUTTON in page.text and 'name="passcode"' in page.text
    assert "autofocus" not in page.text
    assert not [value for _, value in parse_qsl(urlsplit(url).query) if value in page.text]
    assert not signed_in(client)


def test_an_account_that_is_not_on_the_list_is_told_so(client, monkeypatch):
    set_up(monkeypatch, config("sam@example.com"))
    refused(client, start(client), "account isn")


@pytest.mark.usefixtures("allowed")
def test_a_cancelled_sign_in_says_so(client):
    refused(client, f"{start(client)}&error=access_denied", "cancelled")


@pytest.mark.usefixtures("allowed")
def test_an_expired_sign_in_says_so(client):
    refused(client, f"{CALLBACK}?state=old-state&code=old-code", "expired")


@pytest.mark.usefixtures("allowed")
def test_a_failed_sign_in_says_so_and_the_passcode_then_works(client, monkeypatch):
    def unreachable(request: object, timeout: float) -> None:
        raise URLError("no route")

    monkeypatch.setattr(googlesignin, "urlopen", unreachable)
    url = start(client)
    refused(client, url, "didn")
    data = {"passcode": "test-passcode", "csrf_token": csrf.token_in(client.get(url).text)}
    assert client.post("/login", data=data).status_code == 303
    assert signed_in(client)


# --- what stays shut, and unsaid ---------------------------------------------


def test_a_signed_out_visitor_is_sent_to_sign_in_from_every_other_route(client):
    """Whatever is added to the app is either listed here as public or gated."""
    direct = {r.path for r in client.app.routes if isinstance(r, Route)}
    assert direct <= {"/health", "/healthz", "/ready", "/readyz", "/takeover", "/mcp"}
    assert {r.path for r in routes.public.routes if isinstance(r, Route)} == {
        "/login",
        "/login/google",
        CALLBACK,
        "/login/microsoft",
        "/login/microsoft/callback",
        "/icons/{name}",
        "/favicon.ico",
        "/manifest.json",
    }
    gated = [r for r in routes.router.routes if isinstance(r, Route)]
    assert len(gated) == len(routes.router.routes) > 0
    for route in gated:
        for method in route.methods or ():
            response = client.request(method, re.sub(r"\{[^}]+\}", "1", route.path))
            sent_to = (response.status_code, response.headers.get("location"))
            assert sent_to == (303, "/login"), f"{method} {route.path}"


@pytest.mark.parametrize("answer", ["signs in", "is refused", "breaks"])
def test_the_apps_own_logs_never_hold_googles_code_or_state(client, monkeypatch, caplog, answer):
    """Cloud Run's request log is not the app's: it does hold the callback's address."""
    set_up(monkeypatch, config("sam@example.com" if answer == "is refused" else PERSON))
    if answer == "breaks":
        monkeypatch.setattr(routes.deps.google, "finish", lambda *_, **__: 1 / 0)
        client = TestClient(create_app(), base_url=PUBLIC_URL, raise_server_exceptions=False)
    url = start(client)
    with caplog.at_level(logging.DEBUG):
        status = client.get(url, follow_redirects=False).status_code
    assert status == {"signs in": 303, "is refused": 403, "breaks": 500}[answer]
    # The test client logs its own requests.
    ours = [r for r in caplog.records if not r.name.startswith("http")]
    said = "\n".join(caplog.handler.format(r) for r in ours)
    assert said or answer == "signs in"
    assert not [value for _, value in parse_qsl(urlsplit(url).query) if value in said]
    assert fake_google.PERSON not in said
