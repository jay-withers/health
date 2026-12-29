"""Faults and interleavings across the failover. A reported save is never silently lost."""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import pytest
import requests
import urllib3
from fastapi.testclient import TestClient
from google.api_core.exceptions import ServiceUnavailable

from health import failback, insights, store
from health.api.main import app
from health.cli import main
from health.model import Log

from . import fake_azure, fake_bucket
from .factories import block, session
from .test_failover import CHAT, LOG, STANDBY, Estate, _days, _run, _train


@pytest.fixture
def running(monkeypatch) -> Estate:
    """Google active, with a log and a chat already on both clouds."""
    estate = Estate(fake_bucket.install(monkeypatch), fake_azure.install(monkeypatch))
    _begin(estate)
    return estate


def _begin(estate: Estate) -> None:
    estate.bucket.objects.clear()
    estate.azure.blobs.clear()
    estate.worker.active, estate.worker.frozen = "google", False
    with estate.google():
        store.save(Log(blocks=(block(),)))
        store.save_chat('{"messages": []}')


def test_a_chat_copied_late_isnt_silently_lost_under_a_standby_reply(running, caplog, monkeypatch):
    """Google's copy lands while the standby waits for the model, after it read the chat."""
    running.azure.fail("PUT", CHAT, requests.ReadTimeout("down"))
    with running.google():
        store.save_chat(json.dumps({"messages": [{"role": "user", "content": "from google"}]}))
    running.fail_over()

    def reply(_messages: object) -> str:
        with running.google():
            assert failback.replicate() == 0
        return "an answer"

    monkeypatch.setattr(insights, "complete", reply)
    with running.on({**STANDBY, "REQUIRE_PASSCODE": "false"}):
        client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
        response = client.post("/chat", data={"message": "on azure"}, follow_redirects=False)
    code, _text = _run(running, caplog, "failback")
    refused_or_stopped = response.status_code >= 400 or code == 1
    assert refused_or_stopped or b"from google" in (running.on_google(CHAT) or b"")


def test_a_reply_from_azure_that_stalls_part_way_is_not_retried(running, monkeypatch):
    """The headers arrive and the body doesn't: each try costs the save 3 more seconds."""
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    running.set_writer("gcp")
    answer = running.azure.answer

    def stalls(*_args: object, **_options: object) -> bytes:
        raise urllib3.exceptions.ReadTimeoutError(None, None, "stalled")  # type: ignore[arg-type]

    def answer_then_stall(request: requests.PreparedRequest) -> requests.Response:
        response = answer(request)
        if request.method == "GET":
            response.raw.stream = response.raw.read = stalls
        return response

    monkeypatch.setattr(running.azure, "answer", answer_then_stall)
    running.azure.requests.clear()
    with running.google():
        _train("2026-09-15")
    assert _days(running.on_google()) == ["2026-09-15"]
    assert running.azure.requests.count(("GET", "writer.json")) == 1


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_an_error_answer_from_azure_is_asked_once_and_the_save_succeeds(
    running, monkeypatch, status
):
    asked = []

    def refuse(request: requests.PreparedRequest) -> requests.Response:
        asked.append(request.method)
        return fake_azure._response(request, status, b"", {"Retry-After": "30"})

    monkeypatch.setattr(running.azure, "answer", refuse)
    with running.google():
        _train("2026-09-15")
    assert _days(running.on_google()) == ["2026-09-15"]
    assert asked == ["GET"]


class Chaos:
    """Random steps on both sides, each able to start in the middle of another's request.

    Only the log is tracked: a chat save may overwrite another by design.
    """

    def __init__(self, estate: Estate, seed: int, faults: bool) -> None:
        self.estate = estate
        self.random = random.Random(seed)  # noqa: S311
        self.faults = faults
        self.on = True
        self.depth = 0
        self.days = 0
        self.reported: set[str] = set()
        self.failing_back = False
        self.trace: list[str] = []

    def say(self, what: str) -> None:
        self.trace.append("  " * self.depth + what)

    def around(self, what: str, error: Exception) -> None:
        """Called before and after each request: fail it, crash, or let another step in."""
        if not self.on:
            return
        roll = self.random.random()
        if self.faults and roll < 0.05:
            self.say(f"fault: {what}")
            raise error
        if self.failing_back and roll < 0.08:
            self.say(f"crash: {what}")
            raise KeyboardInterrupt
        if self.depth < 3 and roll > 0.85:
            self.depth += 1
            self.say(f"during {what}")
            try:
                self.step()
            finally:
                self.depth -= 1

    def step(self) -> None:
        choice = self.random.choice(["save"] * 4 + ["chat", "fail over", "replicate", "fail back"])
        if choice == "save":
            self.save(self.random.choice(["google", "standby"]))
        elif choice == "chat":
            self.save(self.random.choice(["google", "standby"]), CHAT)
        elif choice == "fail over" and not self.estate.worker.frozen:
            self.say(choice)
            self.estate.fail_over()
        elif choice == "replicate":
            self.say(choice)
            with self.estate.google():
                main(["replicate"])
        elif choice == "fail back":
            self.fail_back()
        self.check()

    def save(self, side: str, name: str = LOG) -> bool:
        self.days += 1
        day = (date(2024, 1, 1) + timedelta(days=self.days)).isoformat()
        try:
            with getattr(self.estate, side)():
                if name == LOG:
                    store.update(lambda log: log.with_session(session(day, "2024-01-01", "A")))
                else:
                    store.save_chat(json.dumps({"messages": [day]}))
        except Exception as exc:
            self.say(f"{side} {name} {day}: {type(exc).__name__}")
            return False
        self.say(f"{side} {name} {day}: saved")
        if name == LOG:
            self.reported.add(day)
        return True

    def fail_back(self, *keep: str) -> int | None:
        if self.failing_back:
            return None
        self.failing_back = True
        code = None
        try:
            with self.estate.google():
                code = main(["failback", *keep])
        except KeyboardInterrupt:
            pass
        finally:
            self.failing_back = False
        self.say(f"failback {keep}: {code}")
        return code

    def check(self) -> None:
        held = {*_days(self.estate.on_google()), *_days(self.estate.on_azure())}
        self.expect(self.reported <= held, f"lost {self.reported - held}")

    def expect(self, true: bool, otherwise: str) -> None:
        assert true, "\n".join([otherwise, *self.trace])

    def finish(self) -> None:
        """The faults stop. A failback brings everything home, or says that it can't."""
        self.on = False
        code = self.fail_back()
        self.check()
        if code == 1:
            self.expect(self.save("standby"), "the standby was left unusable")
            self.expect(self.fail_back("--keep", "azure") == 0, "--keep didn't settle it")
        else:
            self.expect(code == 0, "the failback didn't finish")
            lost = self.reported - set(_days(self.estate.on_google()))
            self.expect(not lost, f"silently lost {lost}")
        self.expect(self.save("google"), "Google was left unusable")
        self.expect(self.estate.on_google() == self.estate.on_azure(), "the copy is behind")


@pytest.mark.parametrize("faults", [False, True])
@pytest.mark.parametrize("batch", range(4))
def test_no_interleaving_silently_loses_a_reported_save(running, monkeypatch, faults, batch):
    chaos: Chaos | None = None

    def between(call: Callable[..., Any], label: Callable[..., str], error: Exception):
        def wrapped(*args: Any, **options: Any) -> Any:
            what = label(*args)
            if chaos and what:
                chaos.around(f"before {what}", error)
            result = call(*args, **options)
            if chaos and what:
                chaos.around(f"after {what}", error)
            return result

        return wrapped

    def web(_adapter: object, request: requests.PreparedRequest) -> str:
        url = request.url or ""
        ours = url.startswith((fake_azure.CONTAINER_URL, fake_azure.WORKER_URL))
        return f"{request.method} {url}" if ours else ""

    monkeypatch.setattr(
        running.network, "send", between(running.network.send, web, requests.ReadTimeout("t"))
    )
    for method in ("download_as_bytes", "upload_from_string"):
        call = getattr(fake_bucket._Blob, method)
        monkeypatch.setattr(
            fake_bucket._Blob,
            method,
            between(call, lambda blob, *_: f"Google {blob.name}", ServiceUnavailable("t")),
        )

    for seed in range(batch * 5, batch * 5 + 5):
        chaos = None
        _begin(running)
        chaos = Chaos(running, seed, faults)
        for _ in range(10):
            chaos.step()
        chaos.finish()
