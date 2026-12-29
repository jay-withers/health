"""The deployed standby as asked for, end to end: its vault, its sign-in, and what it refuses."""

from __future__ import annotations

import json
import socket
from collections.abc import Callable, Iterator

import pytest
import requests
from appkit import secretmanager
from fastapi.testclient import TestClient

from health import seed, store
from health import settings as settings_module
from health.api.main import create_app
from health.settings import optional_secret, secret

from . import fake_azure, fake_google, fake_microsoft
from .e2e.test_journeys import PAGES
from .fake_microsoft import CLIENT, PERSON, PUBLIC_URL, STRANGER, TENANT
from .test_api import login_data

ITS_OWN = {fake_azure.STORAGE, fake_azure.VAULT, "identity.test", "failover.test"}
PASSCODE = "from-the-vault"
FORMS = [("/chat", "/chat"), ("/insights/ai", "/insights/ai"), ("/garmin", "/garmin/sync")]


@pytest.fixture
def standby(monkeypatch: pytest.MonkeyPatch) -> fake_azure.Network:
    """This process as `make deploy-standby` leaves it, with every secret in the vault."""
    network = fake_azure.install(monkeypatch)
    monkeypatch.delenv("APP_PASSCODE")
    for name, value in {
        "CONTAINER_APP_NAME": "ca-health-dev",
        "IDENTITY_ENDPOINT": fake_azure.IDENTITY_URL,
        "IDENTITY_HEADER": "identity-header",
        "KEY_VAULT_URI": fake_azure.VAULT_URL,
        "FAILOVER_URL": fake_azure.WORKER_URL,
    }.items():
        monkeypatch.setenv(name, value)
    fake_microsoft.set_up(monkeypatch)
    secret.cache_clear()
    network.vault.secrets["APP-PASSCODE"] = PASSCODE
    network.worker.active = "azure"

    def no_network(*args: object, **_kwargs: object) -> None:
        raise AssertionError(f"reached for the network: {args}")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    return network


@pytest.fixture
def full(standby: fake_azure.Network) -> fake_azure.Network:
    standby.container.put(store.BLOB_NAME, seed.sample_log().to_json().encode())
    chat = {"messages": [{"role": "user", "content": "How was my week?", "at": ""}]}
    standby.container.put(store.CHAT_BLOB_NAME, json.dumps(chat).encode())
    return standby


@pytest.fixture
def opened() -> Iterator[Callable[[], TestClient]]:
    """Start the app now, so a test can arrange the clouds first."""
    entered: list[TestClient] = []

    def start() -> TestClient:
        client = TestClient(create_app(), base_url=PUBLIC_URL, follow_redirects=False)
        client.__enter__()
        entered.append(client)
        return client

    yield start
    for client in entered:
        client.__exit__(None, None, None)


def sign_in(client: TestClient) -> TestClient:
    assert client.post("/login", data=login_data(client, PASSCODE)).status_code == 303
    return client


# --- secrets ------------------------------------------------------------------


def test_the_vaults_passcode_opens_the_app_and_a_wrong_one_doesnt(full, opened):
    client = opened()
    page = client.post("/login", data=login_data(client, "wrong"))
    assert page.status_code == 401
    assert "Sign in with Microsoft" in page.text and "Google" not in page.text
    assert client.get("/").status_code == 303
    assert sign_in(client).get("/").status_code == 200


def test_with_a_vault_secret_manager_is_never_asked(standby, monkeypatch):
    def asked(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("asked Secret Manager")

    monkeypatch.setenv("GCP_PROJECT", "a-project")
    settings_module.settings.cache_clear()
    for name in ("resolve", "resolve_optional"):
        monkeypatch.setattr(secretmanager, name, asked)
    assert secret("APP-PASSCODE") == PASSCODE
    assert optional_secret("NOT-THERE") is None
    standby.vault.refuse = 403
    with pytest.raises(Exception, match="Refused"):
        optional_secret("ANOTHER")


def test_an_optional_secret_stored_empty_is_one_that_isnt_set(standby):
    standby.vault.secrets["MCP-TOKEN"] = ""
    assert optional_secret("MCP-TOKEN") is None


@pytest.mark.parametrize("broken", ["missing", "refused", "down"])
def test_the_standby_wont_start_without_its_passcode(standby, opened, broken):
    if broken == "missing":
        standby.vault.secrets.clear()
    elif broken == "refused":
        standby.vault.refuse = 403
    else:
        standby.vault.down = requests.ConnectTimeout("no route")
    with pytest.raises(Exception, match=r"SecretNotFound|Refused|no route"):
        opened()


def test_mcp_opens_with_the_vaults_token_only(full, opened):
    full.vault.secrets["MCP-TOKEN"] = "the-standbys-mcp-token"
    client = opened()
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

    def status(token: str) -> int:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        }
        return client.post("/mcp", json=call, headers=headers).status_code

    assert status(PASSCODE) == 401
    assert status("the-standbys-mcp-token") == 200


# --- signing in ---------------------------------------------------------------


def test_a_vault_refusing_the_signing_key_leaves_the_passcode(full, opened, monkeypatch):
    client = opened()
    login_data(client, PASSCODE)
    monkeypatch.delenv("MICROSOFT_SIGN_IN_KEY")
    optional_secret.cache_clear()
    full.vault.refuse = 403
    assert "Microsoft" not in client.get("/login").text
    assert sign_in(client).get("/").status_code == 200


@pytest.mark.parametrize(
    "listed",
    [PERSON.upper(), f"{STRANGER},{PERSON}", f" {STRANGER} , {PERSON} ", f"{STRANGER}\n{PERSON}"],
)
def test_the_list_may_hold_several_people_however_it_is_written(full, opened, monkeypatch, listed):
    fake_microsoft.configure(monkeypatch, MICROSOFT_ALLOWED_OBJECT_IDS=listed)
    client = opened()
    assert client.get(fake_microsoft.start(client)).headers["location"] == "/"
    assert client.get("/").status_code == 200


def test_one_bad_id_in_the_list_hides_the_button_rather_than_guessing(full, opened, monkeypatch):
    fake_microsoft.configure(monkeypatch, MICROSOFT_ALLOWED_OBJECT_IDS=f"{PERSON},pat@example.com")
    client = opened()
    assert "Microsoft" not in client.get("/login").text
    assert client.get("/login/microsoft").headers["location"] == "/login"
    assert sign_in(client).get("/").status_code == 200


def test_the_sign_in_page_never_says_who_may_or_which_tenant(full, opened):
    page = opened().get("/login").text
    assert not [each for each in (PERSON, TENANT, CLIENT) if each in page]


def test_a_flow_started_with_one_provider_cant_finish_with_the_other(full, opened, monkeypatch):
    """Even with both set up: the standby answers Google's callback as one not set up."""
    fake_google.set_up(monkeypatch, fake_google.config(fake_google.PERSON))
    client = opened()
    back = fake_microsoft.start(client).replace("/login/microsoft/", "/login/google/")
    assert client.get(back).status_code == 403
    assert client.get("/").status_code == 303


# --- what the standby does without --------------------------------------------


@pytest.mark.parametrize("path", PAGES)
def test_every_page_opens_on_the_standby_without_reaching_past_azure(full, opened, path):
    client = sign_in(opened())
    page = client.get(path)
    assert page.status_code == 200
    assert set(full.hosts) <= ITS_OWN


@pytest.mark.parametrize(("_page", "post"), FORMS)
def test_a_refused_post_calls_nothing_and_changes_nothing(full, opened, _page, post):
    client = sign_in(opened())
    held = {name: blob.data for name, blob in full.container.blobs.items()}
    full.hosts.clear()
    for data in ({"message": "hello"}, {"message": ""}, {}):
        response = client.post(post, data=data)
        assert response.status_code == 503
        assert (
            "isn't available while health is running on its backup site"
            in response.json()["detail"]
        )
    assert full.hosts == []
    assert {name: blob.data for name, blob in full.container.blobs.items()} == held


@pytest.mark.parametrize(("_page", "post"), FORMS)
def test_signed_out_a_post_asks_for_a_sign_in_and_says_nothing_else(full, opened, _page, post):
    client = opened()
    response = client.post(post, data={"message": "hello"})
    assert (response.status_code, response.headers["location"]) == (303, "/login")


@pytest.mark.parametrize(("page", "post"), FORMS)
def test_the_sentence_shows_while_google_is_still_the_writer_too(full, opened, page, post):
    full.worker.active = "google"
    client = sign_in(opened())
    text = client.get(page).text
    assert "available while health is running on its backup site" in text
    assert f'action="{post}"' not in text
    assert client.post(post).status_code == 503


# --- the probes ---------------------------------------------------------------


@pytest.mark.parametrize("path", ["/ready", "/readyz"])
def test_readiness_follows_the_container_and_liveness_doesnt(standby, opened, path):
    client = opened()
    assert client.get(path).status_code == 200  # readable, and empty
    standby.container.exists = False
    assert client.get(path).status_code == 503
    standby.container.exists = True
    standby.azure_down = requests.ConnectTimeout("no route")
    assert client.get(path).status_code == 503
    assert client.get("/healthz").status_code == 200


def test_takeover_changes_its_mind_as_the_log_comes_and_goes(standby, opened):
    client = opened()

    def answer() -> tuple[int, bytes]:
        response = client.get("/takeover")
        return response.status_code, response.content

    assert answer() == (503, b'{"ready":false}')
    # The chat alone isn't the log.
    standby.container.put(store.CHAT_BLOB_NAME, b'{"messages": []}')
    assert answer() == (503, b'{"ready":false}')
    standby.container.put(store.BLOB_NAME, seed.sample_log().to_json().encode())
    assert answer() == (200, b'{"ready":true}')
    standby.container.exists = False
    assert answer() == (503, b'{"ready":false}')


def test_takeover_says_no_on_a_laptop_with_a_log(opened):
    store.save(seed.sample_log())
    response = opened().get("/takeover")
    assert (response.status_code, response.json()) == (503, {"ready": False})
