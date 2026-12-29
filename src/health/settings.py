"""Configuration and secret resolution.

Secrets come from the environment, then `.env`, then Secret Manager, so
`make run` needs no Google Cloud. `secret("APP-PASSCODE")` reads `$APP_PASSCODE`
first.
"""

from __future__ import annotations

import os
import re
from functools import cache, lru_cache
from typing import Any

from appkit import secretmanager

# Re-exported: conftest clears its cache.
from appkit.keyvault import dotenv as dotenv
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Non-secret configuration. Anything in this class is safe in a log line."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "dev"

    gcp_project: str = ""

    # Empty means the log lives in a local file instead (see store.py).
    state_bucket: str = ""

    local_state_path: str = ".health.json"

    # Only on the Azure standby: the container that is its one store.
    log_container_url: str = ""
    azure_client_id: str = ""

    # Only on Google, and set together: where each save is copied, and as whom.
    replica_container_url: str = ""
    replica_tenant_id: str = ""
    replica_client_id: str = ""

    # The Worker that knows which side is active. The standby uses it too.
    failover_url: str = ""

    # On by default, so forgetting to configure it fails closed.
    require_passcode: bool = True

    # Absent means a key derived from the passcode: a per-process key would log
    # the phone out on every scale-from-zero.
    cookie_secret: str = ""

    # Thirty days: a login prompt between sets sends someone back to the spreadsheet.
    cookie_max_age_seconds: int = 60 * 60 * 24 * 30

    # FROM must be on a domain verified in Resend; the recipient is a secret.
    insight_email_from: str = ""
    # The email links to this as it is; Google sign-in uses `public_origin`.
    public_url: str = ""

    # The owner's age public key; its private half never leaves their password manager.
    backup_bucket: str = ""
    backup_r2_endpoint: str = ""
    backup_age_recipient: str = ""
    log_level: str = Field(default="INFO")

    @field_validator("failover_url")
    @classmethod
    def _https_only(cls, value: str) -> str:
        """The admin token is sent there."""
        if value and not value.startswith("https://"):
            raise ValueError("FAILOVER_URL must start with https://")
        return value

    @property
    def remote_store(self) -> str:
        """The variable that puts the log somewhere other than a local file, or empty."""
        if self.state_bucket:
            return "STATE_BUCKET"
        return "LOG_CONTAINER_URL" if self.log_container_url else ""

    @property
    def public_origin(self) -> str:
        """`public_url`, or empty when it isn't an origin: that hides Google, not the passcode."""
        found = re.fullmatch(r"(https?://[\w.-]+(?::\d+)?)/?", self.public_url.strip())
        return found.group(1) if found else ""


def on_cloud_run() -> bool:
    """Whether this process is a Cloud Run service or job."""
    return bool(os.environ.get("K_SERVICE") or os.environ.get("CLOUD_RUN_JOB"))


def on_container_app() -> bool:
    """Whether this process is an Azure container app, so the standby."""
    return bool(os.environ.get("CONTAINER_APP_NAME"))


@lru_cache(maxsize=1)
def settings() -> Settings:
    return Settings()


def replicating() -> bool:
    """Whether this process copies its saves to the standby. Raises if only half set up."""
    cfg = settings()
    if cfg.log_container_url:
        return False
    needed = ("replica_container_url", "replica_tenant_id", "replica_client_id", "failover_url")
    missing = [name.upper() for name in needed if not getattr(cfg, name)]
    if len(missing) == len(needed):
        return False
    if missing:
        raise RuntimeError(f"copying to the standby is half set up: {', '.join(missing)} not set")
    return True


@cache
def secret(name: str) -> str:
    """Resolve a secret by its hyphenated Secret Manager name, raising if it is absent."""
    return secretmanager.resolve(name, project=settings().gcp_project)


@cache
def optional_secret(name: str) -> str | None:
    """Resolve a secret that may not be set, or None. Auth and network errors still raise."""
    return secretmanager.resolve_optional(name, project=settings().gcp_project)


@lru_cache(maxsize=1)
def storage_client() -> Any:
    """The Cloud Storage client, on Application Default Credentials."""
    from google.cloud import storage

    return storage.Client(project=settings().gcp_project or None)


def google_auth_headers() -> dict[str, str]:
    """Request headers carrying a fresh token from Application Default Credentials."""
    import google.auth
    from google.auth.transport.requests import Request

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    credentials.refresh(Request())
    headers: dict[str, str] = {}
    # Also names the quota project, which Vertex AI requires of a user's credentials.
    credentials.apply(headers)
    return headers
