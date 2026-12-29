"""The network health's failover crosses: a blob container, a vault, the sign-ins and the Worker.

Faked where `requests` sends, so Azure's own SDK runs, with its retries, timeouts and
error mapping. The container enforces `If-Match` itself, as the service does.
"""

from __future__ import annotations

import io
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
import urllib3
from azure.keyvault.secrets._shared import http_challenge_cache
from google.oauth2 import id_token

STORAGE = "sthealthtest.blob.core.windows.net"
CONTAINER_URL = f"https://{STORAGE}/log"
VAULT = "kv-health-test.vault.azure.net"
VAULT_URL = f"https://{VAULT}/"
WORKER_URL = "https://failover.test"
IDENTITY_URL = "http://identity.test/token"
ADMIN_TOKEN = "worker-admin-token"
AZURE_TOKEN = "azure-token"
GOOGLE_TOKEN = "google-id-token"


@dataclass
class Stored:
    data: bytes
    etag: str
    metadata: dict[str, str]


def _response(
    request: requests.PreparedRequest, status: int, body: bytes, headers: dict[str, str]
) -> requests.Response:
    response = requests.Response()
    response.request = request
    response.url = request.url or ""
    response.status_code = status
    headers = {"Content-Length": str(len(body)), **headers}
    response.headers.update(headers)
    response.raw = urllib3.HTTPResponse(
        body=io.BytesIO(b"" if request.method == "HEAD" else body),
        headers=headers,
        status=status,
        preload_content=False,
        request_method=request.method,
    )
    return response


def _json(request: requests.PreparedRequest, body: object, status: int = 200) -> requests.Response:
    return _response(
        request, status, json.dumps(body).encode(), {"Content-Type": "application/json"}
    )


class Container:
    """One blob container. `before` and `after` hold what happens either side of a request."""

    def __init__(self) -> None:
        self.exists = True
        self.blobs: dict[str, Stored] = {}
        self.versions: list[tuple[str, bytes]] = []
        self.requests: list[tuple[str, str]] = []
        self.before: list[tuple[str, str, Callable[[], object]]] = []
        self.after: list[tuple[str, str, Callable[[], object]]] = []
        self.wrote: Callable[[], object] = lambda: None
        self._writes = 0

    def put(self, name: str, data: bytes, **metadata: str) -> str:
        self._writes += 1
        self.blobs[name] = Stored(data, f'"0x{self._writes}"', metadata)
        self.versions.append((name, data))
        return self.blobs[name].etag

    def once_before(self, method: str, name: str, action: Callable[[], object]) -> None:
        self.before.append((method, name, action))

    def fail(self, method: str, name: str, error: Exception, times: int = 1) -> None:
        def raises() -> None:
            raise error

        for _ in range(times):
            self.once_before(method, name, raises)

    def answer(self, request: requests.PreparedRequest) -> requests.Response:
        method = request.method or ""
        name = urlsplit(request.url or "").path.removeprefix("/log/")
        self.requests.append((method, name))
        self._happen(self.before, method, name)
        response = self._judge(request, method, name)
        self._happen(self.after, method, name)
        return response

    def _happen(
        self, waiting: list[tuple[str, str, Callable[[], object]]], method: str, name: str
    ) -> None:
        for event in waiting:
            if event[:2] == (method, name):
                waiting.remove(event)
                event[2]()
                return

    def _judge(
        self, request: requests.PreparedRequest, method: str, name: str
    ) -> requests.Response:
        assert request.headers["Authorization"] == f"Bearer {AZURE_TOKEN}"
        if not self.exists:
            return self._error(request, 404, "ContainerNotFound")
        held = self.blobs.get(name)
        if method == "DELETE":
            if held is None or request.headers.get("If-Match") != held.etag:
                return self._error(request, 412, "ConditionNotMet")
            del self.blobs[name]
            return _response(request, 202, b"", {})
        if method == "PUT":
            return self._put(request, name, held)
        if held is None:
            return self._error(request, 404, "BlobNotFound")
        last = len(held.data) - 1
        return _response(
            request,
            206 if method == "GET" else 200,
            held.data,
            {"Content-Range": f"bytes 0-{last}/{len(held.data)}", **self._described(held)},
        )

    def _put(
        self, request: requests.PreparedRequest, name: str, held: Stored | None
    ) -> requests.Response:
        matches, creates = request.headers.get("If-Match"), request.headers.get("If-None-Match")
        if creates == "*" and held is not None:
            return self._error(request, 409, "BlobAlreadyExists")
        if creates != "*" and matches is None:
            return self._error(request, 400, "UnconditionalWriteInTest")
        if matches is not None and (held is None or matches != held.etag):
            return self._error(request, 412, "ConditionNotMet")
        metadata = {
            header.lower().removeprefix("x-ms-meta-"): str(value)
            for header, value in request.headers.items()
            if header.lower().startswith("x-ms-meta-")
        }
        if not all(re.fullmatch(r"[a-z_]\w*", key) for key in metadata):
            return self._error(request, 400, "InvalidMetadata")
        body: Any = request.body
        self.put(name, body.read() if hasattr(body, "read") else body, **metadata)
        self.wrote()
        return _response(request, 201, b"", self._described(self.blobs[name]))

    def _described(self, held: Stored) -> dict[str, str]:
        return {
            "ETag": held.etag,
            "Last-Modified": "Tue, 29 Dec 2026 12:00:00 GMT",
            "x-ms-blob-type": "BlockBlob",
            "x-ms-version-id": f"version-{held.etag}",
            **{f"x-ms-meta-{key}": value for key, value in held.metadata.items()},
        }

    def _error(self, request: requests.PreparedRequest, status: int, code: str):
        body = f"<?xml version='1.0'?><Error><Code>{code}</Code><Message>no</Message></Error>"
        headers = {"Content-Type": "application/xml", "x-ms-error-code": code}
        return _response(request, status, body.encode(), headers)


class Vault:
    """A Key Vault. Once set, `refuse` is the status it answers with and `down` is raised."""

    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}
        self.refuse: int | None = None
        self.down: Exception | None = None

    def answer(self, request: requests.PreparedRequest) -> requests.Response:
        if self.down:
            raise self.down
        if "Authorization" not in request.headers:
            challenge = (
                'Bearer authorization="https://login.microsoftonline.com/a-tenant", '
                'resource="https://vault.azure.net"'
            )
            return _response(request, 401, b"", {"WWW-Authenticate": challenge})
        assert request.headers["Authorization"] == f"Bearer {AZURE_TOKEN}"
        name = urlsplit(request.url or "").path.split("/")[2]
        if self.refuse:
            return _json(request, {"error": {"code": "Refused", "message": "no"}}, self.refuse)
        if name not in self.secrets:
            missing = {"error": {"code": "SecretNotFound", "message": "no"}}
            return _json(request, missing, 404)
        found = {"value": self.secrets[name], "id": f"{VAULT_URL}secrets/{name}/1"}
        return _json(request, {**found, "attributes": {"enabled": True}})


class Worker:
    """The router: which side is active, and whether saves are frozen."""

    def __init__(self) -> None:
        self.active = "google"
        self.frozen = False
        self.silent = False
        self.posts: list[str] = []
        self.refuse: set[str] = set()
        self.wrote: Callable[[], object] = lambda: None

    def answer(self, request: requests.PreparedRequest) -> requests.Response:
        if self.silent:
            raise requests.ConnectTimeout("the Worker doesn't answer")
        path = urlsplit(request.url or "").path
        if request.method == "GET" and path == "/status":
            return self._status(request)
        if request.headers.get("Authorization") != f"Bearer {ADMIN_TOKEN}":
            return _json(request, {"error": "no"}, 401)
        action = path.removeprefix("/")
        if action in self.refuse:
            return _json(request, {"error": "broken"}, 500)
        self.posts.append(action)
        if action == "freeze":
            self.frozen = True
        else:
            body: Any = request.body
            self.active = json.loads(body)["side"]
            self.frozen = False
        self.wrote()
        return self._status(request)

    def _status(self, request: requests.PreparedRequest) -> requests.Response:
        return _json(request, {"active": self.active, "frozen": self.frozen})


class Network:
    def __init__(self) -> None:
        self.container = Container()
        self.worker = Worker()
        self.vault = Vault()
        self.identities: list[str] = []
        self.identity_down: Exception | None = None
        self.azure_down: Exception | None = None
        self.hosts: list[str] = []
        self.timeouts: set[object] = set()
        self.assertions: list[str] = []

    def send(
        self, _adapter: object, request: requests.PreparedRequest, **options: object
    ) -> requests.Response:
        host = urlsplit(request.url or "").hostname or ""
        self.hosts.append(host)
        self.timeouts.add(options.get("timeout"))
        if host == "failover.test":
            return self.worker.answer(request)
        if self.azure_down is not None:
            raise self.azure_down
        if host == STORAGE:
            return self.container.answer(request)
        if host == VAULT:
            return self.vault.answer(request)
        if host == "identity.test":
            if self.identity_down:
                raise self.identity_down
            self.identities += parse_qs(urlsplit(request.url or "").query).get("client_id", [])
        if host in ("login.microsoftonline.com", "identity.test"):
            form = parse_qs(str(request.body or ""))
            self.assertions += form.get("client_assertion", [])
            return _json(
                request,
                {
                    "access_token": AZURE_TOKEN,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "expires_on": "4102444800",
                    "resource": "https://storage.azure.com",
                },
            )
        raise AssertionError(f"a test reached for {host}")


def install(monkeypatch: pytest.MonkeyPatch) -> Network:
    network = Network()
    http_challenge_cache.clear()
    monkeypatch.setattr(
        requests.adapters.HTTPAdapter,
        "send",
        lambda adapter, request, **options: network.send(adapter, request, **options),
    )
    # So a retry doesn't wait.
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    monkeypatch.setattr(id_token, "fetch_id_token", lambda _request, _audience: GOOGLE_TOKEN)
    return network
