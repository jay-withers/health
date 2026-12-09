"""Fixtures shared by the suite; `fake_secrets` keeps every test off real Azure."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from hypothesis import HealthCheck, settings

from health import settings as settings_module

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


@pytest.fixture(autouse=True)
def fake_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Iterator[None]:
    """Resolve every secret from the environment, never from Azure."""
    monkeypatch.setenv("APP_PASSCODE", "test-passcode")
    monkeypatch.delenv("KEY_VAULT_URI", raising=False)
    monkeypatch.delenv("STATE_CONTAINER_URL", raising=False)
    monkeypatch.delenv("AZURE_CLIENT_ID", raising=False)
    # Or a developer's own setting would ship spans from the suite.
    monkeypatch.delenv("APPLICATIONINSIGHTS_CONNECTION_STRING", raising=False)
    monkeypatch.setenv("LOCAL_STATE_PATH", str(tmp_path / "log.json"))

    _clear()
    yield
    _clear()


def _clear() -> None:
    settings_module.settings.cache_clear()
    settings_module.secret.cache_clear()
    settings_module.optional_secret.cache_clear()
    settings_module.dotenv.cache_clear()
    settings_module.credential.cache_clear()
