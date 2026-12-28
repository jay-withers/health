"""Secret resolution: what health relies on appkit.secretmanager to do."""

from __future__ import annotations

import types
from pathlib import Path
from typing import ClassVar

import google.auth
import google.auth.transport.requests
import google.cloud.storage
import google.oauth2.credentials
import pytest
from google.api_core.exceptions import NotFound, PermissionDenied
from google.cloud import secretmanager

from health import settings as settings_module
from health.settings import optional_secret, secret, settings


def test_the_suite_runs_where_there_is_no_dotenv(pytestconfig):
    """The app reads `.env` from the working directory: a developer's holds real secrets."""
    assert Path.cwd() != pytestconfig.rootpath
    assert not Path(".env").exists()


def test_a_secret_comes_from_the_environment_first(monkeypatch):
    monkeypatch.setenv("APP_PASSCODE", "from-env")
    secret.cache_clear()
    assert secret("APP-PASSCODE") == "from-env"


def test_hyphens_map_to_underscores(monkeypatch):
    """Secret ids take hyphens, env vars conventionally forbid hyphens."""
    monkeypatch.setenv("SOME_OTHER_VALUE", "x")
    secret.cache_clear()
    assert secret("SOME-OTHER-VALUE") == "x"


def test_a_missing_secret_with_no_project_says_what_to_do(monkeypatch):
    monkeypatch.delenv("APP_PASSCODE", raising=False)
    secret.cache_clear()
    with pytest.raises(RuntimeError, match="gcloud secrets"):
        secret("APP-PASSCODE")


def test_an_optional_secret_is_allowed_to_be_absent(monkeypatch):
    monkeypatch.delenv("NOT_SET_ANYWHERE", raising=False)
    optional_secret.cache_clear()
    assert optional_secret("NOT-SET-ANYWHERE") is None


def test_the_passcode_gate_defaults_on():
    """It fails closed: this is reachable from the internet the moment ingress is."""
    assert settings().require_passcode is True


# --- Secret Manager -----------------------------------------------------------


class _FakeSecretManager:
    """The `SecretManagerServiceClient` surface appkit uses."""

    requested: ClassVar[list[str]] = []
    secrets: ClassVar[dict[str, bytes]] = {}
    raises: ClassVar[Exception | None] = None

    def __enter__(self) -> _FakeSecretManager:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def access_secret_version(self, name: str) -> object:
        self.requested.append(name)
        if self.raises is not None:
            raise self.raises
        secret_id = name.split("/")[3]
        if secret_id not in self.secrets:
            raise NotFound(f"{name} has no version")
        return types.SimpleNamespace(payload=types.SimpleNamespace(data=self.secrets[secret_id]))


@pytest.fixture
def manager(monkeypatch):
    """Configure a project and hand back the secret versions asked for."""
    monkeypatch.setenv("GCP_PROJECT", "test-project")
    monkeypatch.delenv("APP_PASSCODE", raising=False)
    settings.cache_clear()
    secret.cache_clear()
    optional_secret.cache_clear()
    monkeypatch.setattr(secretmanager, "SecretManagerServiceClient", _FakeSecretManager)
    monkeypatch.setattr(_FakeSecretManager, "requested", [])
    monkeypatch.setattr(_FakeSecretManager, "secrets", {"APP-PASSCODE": b"from-the-manager"})
    monkeypatch.setattr(_FakeSecretManager, "raises", None)
    return _FakeSecretManager.requested


def test_a_secret_falls_through_to_secret_manager(manager):
    assert secret("APP-PASSCODE") == "from-the-manager"
    assert manager == ["projects/test-project/secrets/APP-PASSCODE/versions/latest"]


def test_the_environment_still_wins_over_secret_manager(manager, monkeypatch):
    monkeypatch.setenv("APP_PASSCODE", "from-env")
    secret.cache_clear()
    assert secret("APP-PASSCODE") == "from-env"
    assert manager == []


def test_a_secret_is_resolved_once_and_cached(manager):
    """`lifespan` leans on this: the passcode is fetched at start-up, not per request."""
    assert secret("APP-PASSCODE") == secret("APP-PASSCODE")
    assert len(manager) == 1


def test_an_optional_secret_with_no_version_is_none(manager):
    assert optional_secret("NOT-SET-YET") is None


def test_a_denied_read_is_not_reported_as_an_absent_secret(manager, monkeypatch):
    monkeypatch.setattr(_FakeSecretManager, "raises", PermissionDenied("not an accessor"))
    with pytest.raises(PermissionDenied):
        optional_secret("APP-PASSCODE")


def test_the_storage_client_is_for_the_configured_project(monkeypatch):
    projects: list[str | None] = []
    monkeypatch.setattr(
        google.cloud.storage, "Client", lambda project=None: projects.append(project)
    )
    monkeypatch.setenv("GCP_PROJECT", "test-project")
    settings.cache_clear()
    settings_module.storage_client.cache_clear()

    settings_module.storage_client()
    assert projects == ["test-project"]


@pytest.mark.parametrize(
    ("quota_project", "extra"),
    [(None, {}), ("my-project", {"x-goog-user-project": "my-project"})],
)
def test_google_auth_headers_carry_a_fresh_token(monkeypatch, quota_project, extra):
    class _Credentials(google.oauth2.credentials.Credentials):
        def refresh(self, request):
            assert isinstance(request, google.auth.transport.requests.Request)
            self.token = "fresh"

    asked: list[list[str]] = []

    def _default(scopes):
        asked.append(scopes)
        return _Credentials(token=None, quota_project_id=quota_project), "some-project"

    monkeypatch.setattr(google.auth, "default", _default)

    assert settings_module.google_auth_headers() == {"authorization": "Bearer fresh", **extra}
    assert asked == [["https://www.googleapis.com/auth/cloud-platform"]]


# --- .env --------------------------------------------------------------------


def test_a_secret_comes_from_dotenv_when_the_environment_is_silent(monkeypatch, tmp_path):
    """`.env` belongs to whoever runs the command, so it is read from the cwd."""
    (tmp_path / ".env").write_text("APP_PASSCODE=from-dotenv\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("APP_PASSCODE", raising=False)
    settings_module.dotenv.cache_clear()
    secret.cache_clear()

    assert secret("APP-PASSCODE") == "from-dotenv"


def test_the_real_environment_overrides_a_checked_out_dotenv(monkeypatch, tmp_path):
    """`APP_PASSCODE=x make run` must not be silently ignored by a `.env` on disk."""
    (tmp_path / ".env").write_text("APP_PASSCODE=from-dotenv\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_PASSCODE", "from-env")
    settings_module.dotenv.cache_clear()
    secret.cache_clear()

    assert secret("APP-PASSCODE") == "from-env"


def test_no_dotenv_is_not_an_error(monkeypatch, tmp_path):
    """There is none in the image, and that is the ordinary case rather than a fault."""
    monkeypatch.chdir(tmp_path)
    settings_module.dotenv.cache_clear()
    assert settings_module.dotenv() == {}


def test_an_optional_secret_present_in_the_environment_needs_no_project():
    """The local loop: nothing optional should force a project to be configured."""
    optional_secret.cache_clear()
    assert optional_secret("APP-PASSCODE") == "test-passcode"
