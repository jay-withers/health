"""A stand-in for Microsoft's sign-in and the managed identity: no test reaches either."""

from __future__ import annotations

import base64
import io
import json
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
from appkit import microsoftsignin
from fastapi.testclient import TestClient

from health.api import deps

from . import fake_azure
from .fake_google import forget_settings

TENANT = "11111111-aaaa-4aaa-8aaa-111111111111"
CLIENT = "22222222-bbbb-4bbb-8bbb-222222222222"
PERSON = "33333333-cccc-4ccc-8ccc-333333333333"
STRANGER = "44444444-dddd-4ddd-8ddd-444444444444"
PUBLIC_URL = "https://testserver"
MICROSOFT = {
    "PUBLIC_URL": PUBLIC_URL,
    "MICROSOFT_TENANT_ID": TENANT,
    "MICROSOFT_CLIENT_ID": CLIENT,
    "MICROSOFT_ALLOWED_OBJECT_IDS": PERSON,
    "MICROSOFT_SIGN_IN_KEY": "a-signing-key-for-tests-only-0123456789",
}


def set_up(monkeypatch: pytest.MonkeyPatch, **changes: str) -> None:
    """The standby, with Microsoft sign-in configured."""
    monkeypatch.setenv("LOG_CONTAINER_URL", fake_azure.CONTAINER_URL)
    configure(monkeypatch, **changes)


def configure(monkeypatch: pytest.MonkeyPatch, **changes: str) -> None:
    """Microsoft sign-in's settings alone, whichever home this is."""
    for name, value in (MICROSOFT | changes).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(microsoftsignin, "urlopen", urlopen)
    monkeypatch.setattr(deps, "azure_credential", Identity)
    forget_settings()


class Identity:
    """The managed identity, which only vouches for the app to Entra."""

    def get_token(self, scope: str) -> SimpleNamespace:
        assert scope == "api://AzureADTokenExchange/.default"
        return SimpleNamespace(token="the-assertion")


def start(client: TestClient) -> str:
    """Follow the button to Microsoft, returning where it sends the browser back to."""
    response = client.get("/login/microsoft", follow_redirects=False)
    assert response.status_code == 303
    return approve(response.headers["location"])


def approve(location: str) -> str:
    """Where Microsoft sends the browser back to. The code carries the nonce to `urlopen`."""
    asked = dict(parse_qsl(urlsplit(location).query))
    return f"{asked['redirect_uri']}?{urlencode({'state': asked['state'], 'code': asked['nonce']})}"


def urlopen(request: Any, timeout: float) -> io.BytesIO:
    """The token endpoint's answer: an ID token for PERSON."""
    form = dict(parse_qsl(request.data.decode()))
    assert form["client_assertion"] == "the-assertion"
    claims = {
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "tid": TENANT,
        "aud": form["client_id"],
        "exp": int(time.time()) + 3600,
        "nonce": form["code"],
        "oid": PERSON,
    }
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    return io.BytesIO(json.dumps({"id_token": f"header.{body}.signature"}).encode())
