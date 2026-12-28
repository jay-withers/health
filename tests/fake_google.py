"""A stand-in for Google's sign-in: no test reaches the real one."""

from __future__ import annotations

import base64
import io
import json
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import pytest
from appkit import googlesignin
from fastapi.testclient import TestClient

from health import settings as settings_module

PERSON = "pat@example.com"
PUBLIC_URL = "https://testserver"


def config(*allowed: str) -> str:
    return json.dumps(
        {
            "client_id": "the-client-id",
            "client_secret": "the-client-secret",
            "allowed_emails": list(allowed),
        }
    )


def set_up(monkeypatch: pytest.MonkeyPatch, config: str, public_url: str = PUBLIC_URL) -> None:
    monkeypatch.setenv("GOOGLE_SIGN_IN", config)
    monkeypatch.setenv("PUBLIC_URL", public_url)
    monkeypatch.setattr(googlesignin, "urlopen", urlopen)
    forget_settings()


def forget_settings() -> None:
    settings_module.settings.cache_clear()
    settings_module.optional_secret.cache_clear()


def start(client: TestClient) -> str:
    """Follow the button to Google, returning where it sends the browser back to."""
    response = client.get("/login/google", follow_redirects=False)
    assert response.status_code == 303
    return approve(response.headers["location"])


def approve(location: str) -> str:
    """Where Google sends the browser back to. The code carries the nonce to `urlopen`."""
    asked = dict(parse_qsl(urlsplit(location).query))
    return f"{asked['redirect_uri']}?{urlencode({'state': asked['state'], 'code': asked['nonce']})}"


def urlopen(request: Any, timeout: float) -> io.BytesIO:
    """The token endpoint's answer: an ID token for PERSON."""
    form = dict(parse_qsl(request.data.decode()))
    claims = {
        "iss": "https://accounts.google.com",
        "aud": form["client_id"],
        "exp": int(time.time()) + 3600,
        "nonce": form["code"],
        "email": PERSON,
        "email_verified": True,
    }
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    return io.BytesIO(json.dumps({"id_token": f"header.{body}.signature"}).encode())
