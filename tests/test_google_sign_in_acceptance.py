"""Signing in with Google as someone using it would see it: written from the request alone."""

from __future__ import annotations

import base64
import contextlib
import http.client
import io
import json
import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, parse_qsl, urlsplit

import pytest
from appkit import googlesignin, passcode
from fastapi.testclient import TestClient

from health import settings as settings_module
from health.api import deps
from health.api.main import create_app

from .fake_google import PERSON, PUBLIC_URL, config, forget_settings, set_up, start
from .test_api import login, login_data

CALLBACK = "/login/google/callback"
DAY = 24 * 60 * 60
MCP_TOKEN = "an-mcp-token-long-enough-to-be-a-real-one"


@pytest.fixture
def client() -> Iterator[TestClient]:
    with app_client() as entered:
        yield entered


def app_client() -> TestClient:
    """A newly started app, and a browser with no cookies."""
    return TestClient(create_app(), base_url=PUBLIC_URL, follow_redirects=False)


def google_says(monkeypatch: pytest.MonkeyPatch, **changes: Any) -> list[dict[str, str]]:
    """Answer the token request with these claims (None drops one), recording what was sent."""
    sent: list[dict[str, str]] = []

    def answer(request: Any, timeout: float) -> io.BytesIO:
        form = dict(parse_qsl(request.data.decode()))
        sent.append(form)
        claims = {
            "iss": "https://accounts.google.com",
            "aud": form["client_id"],
            "exp": int(time.time()) + 3600,
            "nonce": form["code"],
            "email": PERSON,
            "email_verified": True,
            **changes,
        }
        kept = {name: value for name, value in claims.items() if value is not None}
        body = base64.urlsafe_b64encode(json.dumps(kept).encode()).decode()
        return io.BytesIO(json.dumps({"id_token": f"header.{body}.signature"}).encode())

    monkeypatch.setattr(googlesignin, "urlopen", answer)
    return sent


def signed_in(client: TestClient) -> bool:
    return client.get("/").status_code == 200


def later(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    now = time.time()
    monkeypatch.setattr(passcode, "time", SimpleNamespace(time=lambda: now + seconds))


def session_cookie(response: Any) -> Any:
    jar: SimpleCookie = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        jar.load(header)
    return jar[deps.COOKIE_NAME]


# --- 1. someone on the list gets in, for as long as the passcode would ---------


def test_a_google_session_cookie_is_kept_and_guarded_like_the_passcodes(client, monkeypatch):
    set_up(monkeypatch, config(PERSON))
    google = session_cookie(client.get(start(client)))
    with app_client() as other:
        by_passcode = session_cookie(other.post("/login", data=login_data(other, "test-passcode")))
    for attribute in ("max-age", "path", "secure", "httponly", "samesite", "domain"):
        assert google[attribute] == by_passcode[attribute], attribute
    assert int(google["max-age"]) == 30 * DAY


@pytest.mark.parametrize("way_in", ["google", "passcode"])
def test_either_session_lasts_thirty_days_and_no_longer(client, monkeypatch, way_in):
    set_up(monkeypatch, config(PERSON))
    if way_in == "google":
        client.get(start(client))
    else:
        login(client)
    later(monkeypatch, 30 * DAY - 60)
    assert signed_in(client)
    later(monkeypatch, 30 * DAY + 60)
    assert not signed_in(client)


def test_a_session_survives_a_restart_with_the_same_list(client, monkeypatch):
    set_up(monkeypatch, config(PERSON))
    client.get(start(client))
    session = client.cookies[deps.COOKIE_NAME]
    forget_settings()
    with app_client() as restarted:
        restarted.cookies.set(deps.COOKIE_NAME, session)
        assert signed_in(restarted)


@pytest.mark.parametrize(
    ("listed", "from_google"),
    [
        ("Pat@Example.COM", "pat@example.com"),
        ("pat@example.com", "Pat@Example.com"),
        ("  pat@example.com ", "pat@example.com"),
        ("zoë@example.com", "zoë@example.com"),
    ],
)
def test_case_and_stray_spaces_in_the_list_do_not_matter(client, monkeypatch, listed, from_google):
    set_up(monkeypatch, config("sam@example.com", listed))
    google_says(monkeypatch, email=from_google)
    assert client.get(start(client)).headers["location"] == "/"
    assert signed_in(client)


def test_google_is_asked_for_no_more_than_who_it_is(client, monkeypatch):
    set_up(monkeypatch, config(PERSON))
    sent = google_says(monkeypatch)
    location = client.get("/login/google").headers["location"]
    address = urlsplit(location)
    asked = parse_qs(address.query)
    assert f"{address.scheme}://{address.netloc}" == "https://accounts.google.com"
    assert set(asked["scope"][0].split()) <= {"openid", "email"}
    assert asked["redirect_uri"] == [f"{PUBLIC_URL}{CALLBACK}"]
    assert "the-client-secret" not in location
    client.get(start(client))
    assert sent[0]["redirect_uri"] == f"{PUBLIC_URL}{CALLBACK}"


@pytest.mark.parametrize("extra", ["next=https://evil.example", "to=//evil.example"])
def test_the_callback_cannot_be_made_to_send_someone_elsewhere(client, monkeypatch, extra):
    set_up(monkeypatch, config(PERSON))
    assert client.get(f"{start(client)}&{extra}").headers["location"] == "/"


# --- 2. nobody else does -------------------------------------------------------


@pytest.mark.parametrize(
    "claims",
    [
        {"email": "sam@example.com"},
        {"email": "pat@example.com.evil.example"},
        {"email": "xpat@example.com"},
        {"email": "pat+x@example.com"},
        {"email": "p\u0430t@example.com"},  # a Cyrillic a
        {"email": ""},
        {"email": None},
        {"email": [PERSON]},
        {"email_verified": False},
        {"email_verified": None},
        {"email_verified": "false"},
    ],
    ids=str,
)
def test_an_account_not_listed_or_not_verified_is_refused_and_told(client, monkeypatch, claims):
    set_up(monkeypatch, config(PERSON))
    google_says(monkeypatch, **claims)
    page = client.get(start(client))
    assert page.status_code == 403
    assert "isn&#39;t allowed here" in page.text
    assert deps.COOKIE_NAME not in client.cookies
    assert not signed_in(client)


def test_an_empty_list_lets_nobody_in(client, monkeypatch):
    set_up(monkeypatch, config("", " "))
    for email in (PERSON, "", " "):
        google_says(monkeypatch, email=email)
        assert client.get(start(client)).status_code == 403
    assert not signed_in(client)


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "another-client"},
        {"iss": "https://evil.example"},
        {"exp": 1},
        {"exp": None},
        {"nonce": "another"},
        {"nonce": None},
    ],
    ids=str,
)
def test_a_token_meant_for_something_else_is_refused(client, monkeypatch, claims):
    set_up(monkeypatch, config(PERSON))
    google_says(monkeypatch, **claims)
    assert client.get(start(client)).status_code == 403
    assert not signed_in(client)


def test_a_sign_in_works_only_in_the_browser_that_started_it(client, monkeypatch):
    set_up(monkeypatch, config(PERSON))
    url = start(client)
    with app_client() as other:
        assert other.get(url).status_code == 403
        assert not signed_in(other)
        other.get("/login/google")
        assert other.get(url).status_code == 403
        assert not signed_in(other)


def test_going_back_to_a_used_callback_signs_nobody_in(client, monkeypatch):
    set_up(monkeypatch, config(PERSON))
    url = start(client)
    assert client.get(url).status_code == 303
    client.cookies.delete(deps.COOKIE_NAME)
    assert client.get(url).status_code == 403
    assert not signed_in(client)


@pytest.mark.parametrize(
    "query",
    ["", "?", "?code=", "?state=", "?state=%FF%00&code=%F0%9F%98%80", "?error=<script>x</script>"],
)
def test_a_mangled_callback_is_a_page_not_a_crash(client, monkeypatch, query):
    set_up(monkeypatch, config(PERSON))
    for begin in (lambda: None, lambda: start(client)):
        begin()
        page = client.get(f"{CALLBACK}{query}")
        assert page.status_code == 403
        assert 'name="passcode"' in page.text
        assert "<script>x" not in page.text


# --- 3. coming off the list ----------------------------------------------------


def restarted_with(monkeypatch: pytest.MonkeyPatch, session: str, raw: str) -> bool:
    """Whether `session` still opens the app once it starts again with this secret."""
    set_up(monkeypatch, raw)
    with app_client() as client:
        client.cookies.set(deps.COOKIE_NAME, session)
        return signed_in(client)


def test_only_the_person_taken_off_the_list_is_signed_out(client, monkeypatch):
    both, left = config(PERSON, "sam@example.com"), config("sam@example.com")
    sessions = {}
    for email in (PERSON, "sam@example.com"):
        set_up(monkeypatch, both)
        google_says(monkeypatch, email=email)
        client.get(start(client))
        sessions[email] = client.cookies[deps.COOKIE_NAME]
    login(client)
    by_passcode = client.cookies[deps.COOKIE_NAME]

    assert restarted_with(monkeypatch, sessions[PERSON], both)
    assert not restarted_with(monkeypatch, sessions[PERSON], left)
    assert restarted_with(monkeypatch, sessions["sam@example.com"], left)
    assert restarted_with(monkeypatch, by_passcode, left)


@pytest.mark.parametrize("raw", ["", "not json", config()])
def test_turning_google_off_signs_its_users_out(client, monkeypatch, raw):
    set_up(monkeypatch, config(PERSON))
    client.get(start(client))
    assert not restarted_with(monkeypatch, client.cookies[deps.COOKIE_NAME], raw)


def test_a_new_passcode_signs_google_users_out_too(client, monkeypatch):
    set_up(monkeypatch, config(PERSON))
    client.get(start(client))
    monkeypatch.setenv("APP_PASSCODE", "another-passcode")
    settings_module.secret.cache_clear()
    assert not restarted_with(monkeypatch, client.cookies[deps.COOKIE_NAME], config(PERSON))


def test_a_google_session_cannot_be_edited_into_another(client, monkeypatch):
    set_up(monkeypatch, config(PERSON))
    client.get(start(client))
    session = client.cookies[deps.COOKIE_NAME]
    assert PERSON not in session
    kind, issued, signature = session.split(".")
    for forged in (
        f"{issued}.{signature}",
        f"{kind}.{int(issued) + 1}.{signature}",
        f"{kind}.{issued}.",
        f"{kind}.{issued}",
        f"{kind}..{signature}",
    ):
        client.cookies.clear()
        client.cookies.set(deps.COOKIE_NAME, forged)
        assert not signed_in(client), forged


# --- 5. Google broken, the passcode not ----------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        " ",
        "{}",
        "[]",
        "null",
        "\ufeff" + config(PERSON),
        config(PERSON).replace('"', "\u201c"),
        json.dumps({"client_id": "a", "client_secret": "b", "allowed_emails": PERSON}),
        json.dumps({"client_id": "a", "client_secret": "b", "allowed_emails": [1]}),
        json.dumps({"client_id": "a", "client_secret": "b", "allowed_emails": None}),
        json.dumps({"client_id": "", "client_secret": "", "allowed_emails": [PERSON]}),
        json.dumps({"client_id": 1, "client_secret": 2, "allowed_emails": [PERSON]}),
    ],
)
def test_the_app_starts_and_takes_the_passcode_whatever_the_secret_holds(monkeypatch, raw):
    set_up(monkeypatch, raw)
    with app_client() as client:
        assert "google" not in client.get("/login").text.lower()
        assert client.get(CALLBACK).status_code == 403
        login(client)
        assert signed_in(client)


def http_error(*_: Any, **__: Any) -> None:
    raise HTTPError("https://oauth2.example", 500, "no", http.client.HTTPMessage(), io.BytesIO())


def timed_out(*_: Any, **__: Any) -> None:
    raise TimeoutError


def answers(body: bytes) -> Callable[..., io.BytesIO]:
    return lambda *_, **__: io.BytesIO(body)


@pytest.mark.parametrize(
    "broken",
    [
        http_error,
        timed_out,
        answers(b""),
        answers(b"<html>"),
        answers(b"[]"),
        answers(b'{"id_token": null}'),
        answers(b'{"id_token": "a.b"}'),
        answers(b'{"id_token": "a.W10.c"}'),
    ],
)
def test_google_failing_is_told_and_the_passcode_then_works(client, monkeypatch, broken):
    set_up(monkeypatch, config(PERSON))
    monkeypatch.setattr(googlesignin, "urlopen", broken)
    page = client.get(start(client))
    assert page.status_code == 403
    assert "or use the passcode" in page.text
    assert not signed_in(client)
    login(client)
    assert signed_in(client)


# --- 6. /mcp -------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["", "not json", config(PERSON)])
def test_the_mcp_token_works_whatever_state_google_is_in(monkeypatch, raw):
    monkeypatch.setenv("MCP_TOKEN", MCP_TOKEN)
    set_up(monkeypatch, raw)
    ask = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    accept = {"Accept": "application/json, text/event-stream"}
    with app_client() as client:
        bearer = {**accept, "Authorization": f"Bearer {MCP_TOKEN}"}
        assert client.post("/mcp", json=ask, headers=bearer).status_code == 200
        assert client.post("/mcp", json=ask, headers=accept).status_code == 401


# --- 7. the logs of the real process -------------------------------------------


SERVER = """
import sys
from appkit import googlesignin
from tests import fake_google
googlesignin.urlopen = fake_google.urlopen
from health.cli import main
sys.exit(main(["serve", "--host", "127.0.0.1", "--port", sys.argv[1]]))
"""


@pytest.mark.parametrize("on_cloud_run", ["", "health"])
@pytest.mark.parametrize("allowed", [PERSON, "sam@example.com"])
def test_a_running_server_logs_none_of_it_even_at_debug(tmp_path, on_cloud_run, allowed):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "PYTHONUNBUFFERED": "1",
        "LOG_LEVEL": "DEBUG",
        "K_SERVICE": on_cloud_run,
        "GOOGLE_SIGN_IN": config(allowed),
        "PUBLIC_URL": f"http://127.0.0.1:{port}",
    }
    said = tmp_path / "server.log"

    def get(path: str, cookie: str = "") -> tuple[int, http.client.HTTPMessage]:
        with contextlib.closing(
            http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        ) as connection:
            connection.request("GET", path, headers={"Cookie": cookie} if cookie else {})
            with connection.getresponse() as response:
                return response.status, response.headers

    with said.open("w") as out:
        server = subprocess.Popen(
            [sys.executable, "-c", SERVER, str(port)],
            env=env,
            cwd=tmp_path,
            stdout=out,
            stderr=subprocess.STDOUT,
        )
        try:
            for _ in range(300):
                try:
                    assert get("/health")[0] == 200
                    break
                except ConnectionRefusedError:
                    assert server.poll() is None, said.read_text()
                    time.sleep(0.1)
            _, begun = get("/login/google")
            asked = dict(parse_qsl(urlsplit(begun["Location"]).query))
            flow = begun["Set-Cookie"].split(";")[0]
            query = f"?state={asked['state']}&code={asked['nonce']}"
            assert get(f"{CALLBACK}{query}", flow)[0] == (303 if allowed == PERSON else 403)
            assert get(f"{CALLBACK}{query}")[0] == 403
        finally:
            server.terminate()
            server.wait(20)

    logged = said.read_text()
    assert logged, "nothing was logged, so this proves nothing"
    private = [
        asked["state"],
        asked["nonce"],
        *re.split(r"[=.]", flow)[1:],
        "the-client-secret",
        PERSON,
        allowed,
        "test-passcode",
    ]
    assert not [each for each in private if len(each) > 3 and each in logged]
