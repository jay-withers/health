"""Signing in with Microsoft on the Azure standby. appkit tests the flow itself."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from urllib.error import URLError
from urllib.parse import parse_qsl, urlsplit

import pytest
from appkit import microsoftsignin
from fastapi.testclient import TestClient

from health.api import deps
from health.api.main import create_app
from health.model import Log
from health.settings import settings

from . import fake_azure, fake_google, fake_microsoft
from .fake_microsoft import PERSON, PUBLIC_URL, STRANGER, set_up, start
from .test_api import login

BUTTON = f'href="{PUBLIC_URL}/login/microsoft"'


@pytest.fixture(autouse=True)
def network(monkeypatch: pytest.MonkeyPatch) -> fake_azure.Network:
    """The standby's container, holding a log."""
    monkeypatch.setenv("IDENTITY_ENDPOINT", fake_azure.IDENTITY_URL)
    monkeypatch.setenv("IDENTITY_HEADER", "identity-header")
    network = fake_azure.install(monkeypatch)
    network.container.put("gymlog.json", Log().to_json().encode())
    return network


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(), base_url=PUBLIC_URL, follow_redirects=False) as entered:
        yield entered


@pytest.fixture
def allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    set_up(monkeypatch)


def signed_in(client: TestClient) -> bool:
    return client.get("/").status_code == 200


# --- the sign-in page ---------------------------------------------------------


@pytest.mark.usefixtures("allowed")
def test_the_microsoft_button_comes_before_the_passcode(client):
    page = client.get("/login").text
    assert "Sign in with Microsoft" in page
    assert page.index(BUTTON) < page.index('name="passcode"')
    assert "autofocus" not in page


def test_startup_reads_a_missing_signing_key_so_the_first_page_does_not_wait(monkeypatch, network):
    set_up(monkeypatch, MICROSOFT_SIGN_IN_KEY="", KEY_VAULT_URI=fake_azure.VAULT_URL)
    with TestClient(create_app(), base_url=PUBLIC_URL) as client:
        asked = network.hosts.count(fake_azure.VAULT)
        assert asked
        assert BUTTON not in client.get("/login").text
        assert network.hosts.count(fake_azure.VAULT) == asked


# --- signing in ---------------------------------------------------------------


@pytest.mark.usefixtures("allowed")
def test_someone_on_the_list_lands_on_the_home_page_signed_in(client):
    response = client.get(start(client))
    assert (response.status_code, response.headers["location"]) == (303, "/")
    assert signed_in(client)


def test_someone_taken_off_the_list_is_signed_out(client, monkeypatch):
    set_up(monkeypatch)
    client.get(start(client))
    set_up(monkeypatch, MICROSOFT_ALLOWED_OBJECT_IDS=STRANGER)
    assert not signed_in(client)


@pytest.fixture
def move(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Make this process one of the homes, each with both providers' settings present."""

    def to(home: str) -> None:
        fake_google.set_up(monkeypatch, fake_google.config(fake_google.PERSON))
        fake_microsoft.configure(monkeypatch)
        monkeypatch.setenv("LOG_CONTAINER_URL", fake_azure.CONTAINER_URL * (home == "standby"))
        fake_google.forget_settings()

    return to


@pytest.mark.parametrize(
    ("home", "provider", "other"),
    [("google", fake_google, "standby"), ("standby", fake_microsoft, "google")],
)
def test_a_providers_session_opens_its_own_home_and_never_the_other(
    client, move, home, provider, other
):
    move(home)
    client.get(provider.start(client))
    assert signed_in(client)
    move(other)
    assert not signed_in(client)
    move(home)
    assert signed_in(client)


@pytest.mark.parametrize(("home", "other"), [("google", "standby"), ("standby", "google")])
def test_a_passcode_session_opens_both_homes(client, move, home, other):
    move(home)
    login(client)
    move(other)
    assert signed_in(client)


# --- which home offers what ---------------------------------------------------


def test_each_home_offers_only_its_own_provider(client, move):
    move("google")
    assert "Google" in (page := client.get("/login").text) and "Microsoft" not in page
    move("standby")
    assert "Microsoft" in (page := client.get("/login").text) and "Google" not in page


@pytest.mark.parametrize(
    ("home", "path"), [("google", "/login/microsoft"), ("standby", "/login/google")]
)
def test_the_other_homes_provider_answers_as_one_not_set_up(client, move, home, path):
    move(home)
    assert client.get(path).headers["location"] == "/login"
    page = client.get(f"{path}/callback?state=a&code=b")
    assert page.status_code == 403
    assert 'name="passcode"' in page.text
    assert not signed_in(client)


# --- the passcode, whatever happens to Microsoft --------------------------------


def only_the_passcode(client: TestClient) -> None:
    page = client.get("/login").text
    assert "Microsoft" not in page and "autofocus" in page
    login(client)
    assert signed_in(client)


def test_no_client_id_is_off_and_not_a_mistake(client, monkeypatch, caplog):
    """A deploy sets the rest whether or not there is a client ID yet."""
    set_up(monkeypatch, MICROSOFT_CLIENT_ID="")
    only_the_passcode(client)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize(
    "broken",
    [
        {"MICROSOFT_CLIENT_ID": "not-a-guid"},
        {"MICROSOFT_TENANT_ID": ""},
        {"MICROSOFT_ALLOWED_OBJECT_IDS": "pat@example.com"},
        {"MICROSOFT_ALLOWED_OBJECT_IDS": ""},
        {"MICROSOFT_SIGN_IN_KEY": "short"},
        {"MICROSOFT_SIGN_IN_KEY": ""},
        {"PUBLIC_URL": ""},
        {"PUBLIC_URL": "https://health.example.com/a/path"},
    ],
    ids=str,
)
def test_a_broken_set_up_leaves_the_passcode_and_warns(client, monkeypatch, caplog, broken):
    set_up(monkeypatch, **broken)
    only_the_passcode(client)
    assert "microsoft sign-in is off" in caplog.text


@pytest.mark.usefixtures("allowed")
def test_the_passcode_still_works_beside_microsoft(client):
    login(client)
    assert signed_in(client)


# --- not getting in -----------------------------------------------------------


def refused(client: TestClient, url: str, message: str) -> None:
    page = client.get(url)
    assert page.status_code == 403
    assert f'role="alert">{message}</p>' in page.text
    assert BUTTON in page.text and 'name="passcode"' in page.text
    assert not signed_in(client)


def test_an_account_not_on_the_list_is_told_so(client, monkeypatch):
    set_up(monkeypatch, MICROSOFT_ALLOWED_OBJECT_IDS=STRANGER)
    refused(client, start(client), "That Microsoft account isn&#39;t allowed here.")


@pytest.mark.usefixtures("allowed")
def test_a_cancelled_sign_in_says_so(client):
    url = f"{start(client)}&error=access_denied"
    refused(client, url, "Signing in with Microsoft was cancelled.")


@pytest.mark.usefixtures("allowed")
@pytest.mark.parametrize("broken", ["Microsoft", "the managed identity"])
def test_a_failed_sign_in_points_to_the_passcode(client, monkeypatch, broken):
    def unreachable(*_args: object, **_kwargs: object) -> None:
        raise URLError("no route")

    if broken == "Microsoft":
        monkeypatch.setattr(microsoftsignin, "urlopen", unreachable)
    else:
        monkeypatch.setattr(fake_microsoft.Identity, "get_token", unreachable)
    failed = "Signing in with Microsoft didn&#39;t work. Try again, or use the passcode."
    refused(client, start(client), failed)


# --- what is never logged -----------------------------------------------------


@pytest.mark.parametrize("answer", ["signs in", "is refused", "breaks"])
def test_the_apps_logs_never_hold_microsofts_code_or_the_person(
    client, monkeypatch, caplog, answer
):
    set_up(monkeypatch, MICROSOFT_ALLOWED_OBJECT_IDS=STRANGER if answer == "is refused" else PERSON)
    if answer == "breaks":
        monkeypatch.setattr(deps.microsoft, "finish", lambda *_, **__: 1 / 0)
        client = TestClient(create_app(), base_url=PUBLIC_URL, raise_server_exceptions=False)
    url = start(client)
    with caplog.at_level(logging.DEBUG):
        status = client.get(url, follow_redirects=False).status_code
    assert status == {"signs in": 303, "is refused": 403, "breaks": 500}[answer]
    # The test client logs its own requests.
    ours = [r for r in caplog.records if not r.name.startswith("http")]
    said = "\n".join(caplog.handler.format(r) for r in ours)
    assert not [value for _, value in parse_qsl(urlsplit(url).query) if value in said]
    assert PERSON not in said


def test_the_settings_object_never_prints_who_may_sign_in(monkeypatch):
    set_up(monkeypatch)
    assert PERSON in settings().microsoft_allowed_object_ids
    assert PERSON not in repr(settings())
