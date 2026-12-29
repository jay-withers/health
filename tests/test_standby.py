"""What the Azure standby does without: Gemini and Garmin are reached from Google alone."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from health import store
from health.api.main import create_app
from health.model import GarminActivity, Insight, Log
from health.settings import settings

from . import fake_azure

CHAT = "Chat isn't available while health is running on its backup site."
INSIGHT = "A new insight isn't available while health is running on its backup site."
GARMIN = "Syncing from Garmin isn't available while health is running on its backup site."

LOG = Log(
    insights=(Insight("i1", "2026-12-20", "A steady week.", "2026-12-20"),),
    garmin_activities=(GarminActivity("a1", "2026-12-20", "running", 1800),),
)
MESSAGES = {"messages": [{"role": "user", "content": "How was my week?", "at": ""}]}


@pytest.fixture
def client(monkeypatch) -> TestClient:
    monkeypatch.setenv("REQUIRE_PASSCODE", "false")
    settings.cache_clear()
    return TestClient(create_app(), base_url="https://testserver", follow_redirects=False)


@pytest.fixture
def standby(monkeypatch) -> fake_azure.Network:
    """This process as the active standby, holding a log and a chat."""
    monkeypatch.setenv("LOG_CONTAINER_URL", fake_azure.CONTAINER_URL)
    monkeypatch.setenv("FAILOVER_URL", fake_azure.WORKER_URL)
    monkeypatch.setenv("IDENTITY_ENDPOINT", fake_azure.IDENTITY_URL)
    monkeypatch.setenv("IDENTITY_HEADER", "identity-header")
    settings.cache_clear()
    network = fake_azure.install(monkeypatch)
    network.worker.active = "azure"
    network.container.put(store.BLOB_NAME, LOG.to_json().encode())
    network.container.put(store.CHAT_BLOB_NAME, json.dumps(MESSAGES).encode())
    return network


@pytest.mark.parametrize(
    ("path", "said", "post", "kept"),
    [
        ("/chat", CHAT, "/chat", "How was my week?"),
        ("/insights/ai", INSIGHT, "/insights/ai", "A steady week."),
        ("/garmin", GARMIN, "/garmin/sync", "running"),
    ],
)
def test_the_standby_says_what_it_cant_do_in_place_of_the_form(
    client, standby, path, said, post, kept
):
    text = client.get(path).text
    assert said.replace("'", "&#39;") in text
    assert f'action="{post}"' not in text
    assert "call to Gemini" not in text
    assert kept in text


@pytest.mark.parametrize(
    ("post", "said", "reached"),
    [
        ("/chat", CHAT, "health.chat.send"),
        ("/insights/ai", INSIGHT, "health.insights.generate_insight"),
        ("/garmin/sync", GARMIN, "health.garmin.sync_garmin"),
    ],
)
def test_the_standby_refuses_the_post_before_reaching_anything(
    client, standby, monkeypatch, post, said, reached
):
    tried: list[object] = []
    monkeypatch.setattr(reached, lambda *args, **_kwargs: tried.append(args))
    response = client.post(post, data={"message": "hello"})
    assert (response.status_code, response.json()) == (503, {"detail": said})
    assert tried == [] and standby.hosts == []


def test_the_chat_and_insights_can_still_be_deleted_on_the_standby(client, standby):
    assert client.post("/chat/clear").status_code == 303
    assert client.post("/insights/ai/i1/delete").status_code == 303
    assert "How was my week?" not in client.get("/chat").text
    assert "A steady week." not in client.get("/insights/ai").text


def test_an_empty_chat_on_the_standby_doesnt_invite_a_question(client, standby):
    client.post("/chat/clear")
    assert "Ask about your training" not in client.get("/chat").text


@pytest.mark.parametrize(
    ("path", "post"),
    [("/chat", "/chat"), ("/insights/ai", "/insights/ai"), ("/garmin", "/garmin/sync")],
)
def test_off_the_standby_the_form_is_there(client, path, post):
    text = client.get(path).text
    assert f'action="{post}"' in text
    assert "standby" not in text


def test_an_empty_summary_page_promises_no_insight_the_standby_cant_write(client, standby):
    standby.container.put(store.BLOB_NAME, Log().to_json().encode())
    page = client.get("/insights/ai").text
    assert "No insight yet" in page
    assert "insight job" not in page
