"""Fixtures shared by the suite; `fake_secrets` keeps every test off real Google Cloud."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from hypothesis import HealthCheck, settings

from health import azure_blobs
from health import settings as settings_module
from health.api import deps

# CI runs 1000 examples, locally 100. No deadline: shared runners pause. The
# fixture health check is off because `fake_secrets` is autouse, which is only
# safe while a property test takes no fixtures.
settings.register_profile(
    "dev", deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
# Built on Hypothesis' `ci` profile, which is derandomized.
_builtin_ci = settings.get_profile("ci")
settings.register_profile(
    "ci",
    parent=_builtin_ci,
    max_examples=1000,
    suppress_health_check=[
        *_builtin_ci.suppress_health_check,
        HealthCheck.function_scoped_fixture,
    ],
)
settings.load_profile("ci" if os.environ.get("CI", "").lower() in {"true", "1"} else "dev")


@pytest.fixture(scope="session", autouse=True)
def no_dotenv(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Run from an empty directory: the app reads `.env` from the working one, even
    for a variable set to nothing, and a developer's holds real secrets."""
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path_factory.mktemp("cwd"))
        yield


@pytest.fixture(autouse=True)
def fake_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Iterator[None]:
    """Resolve every secret from the environment, never from Secret Manager."""
    monkeypatch.setenv("APP_PASSCODE", "test-passcode")
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    monkeypatch.delenv("STATE_BUCKET", raising=False)
    # Or a shell that looks like Cloud Run would switch the logs to JSON.
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("CLOUD_RUN_JOB", raising=False)
    for name in (
        "CONTAINER_APP_NAME",
        "LOG_CONTAINER_URL",
        "AZURE_CLIENT_ID",
        "KEY_VAULT_URI",
        "MICROSOFT_CLIENT_ID",
        "MICROSOFT_TENANT_ID",
        "MICROSOFT_ALLOWED_OBJECT_IDS",
        "MICROSOFT_SIGN_IN_KEY",
        "REPLICA_CONTAINER_URL",
        "REPLICA_TENANT_ID",
        "REPLICA_CLIENT_ID",
        "FAILOVER_URL",
        "FAILOVER_ADMIN_TOKEN",
        "SENTRY_DSN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOCAL_STATE_PATH", str(tmp_path / "log.json"))
    monkeypatch.delenv("PUBLIC_URL", raising=False)
    monkeypatch.delenv("GOOGLE_SIGN_IN", raising=False)
    # A failed read of a provider's secret is remembered for a minute, across tests.
    for provider in (deps.google, deps.microsoft):
        monkeypatch.setattr(provider, "_retry_at", 0.0)

    _clear()
    yield
    _clear()


def _clear() -> None:
    settings_module.settings.cache_clear()
    settings_module.secret.cache_clear()
    settings_module.optional_secret.cache_clear()
    settings_module.dotenv.cache_clear()
    settings_module.storage_client.cache_clear()
    settings_module.azure_credential.cache_clear()
    azure_blobs._container.cache_clear()
