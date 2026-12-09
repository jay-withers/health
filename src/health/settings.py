"""Configuration and secret resolution.

Secrets come from the environment, then `.env`, then Key Vault, so `make run`
needs no Azure. `secret("APP-PASSCODE")` reads `$APP_PASSCODE` first.
"""

from __future__ import annotations

from functools import cache, lru_cache
from typing import Any

from appkit import keyvault

# Re-exported: the tests (and conftest's cache clearing) reach them here.
from appkit.keyvault import KEY_VAULT_SCOPE as KEY_VAULT_SCOPE
from appkit.keyvault import StaticTokenCredential as StaticTokenCredential
from appkit.keyvault import dotenv as dotenv
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Non-secret configuration. Anything in this class is safe in a log line."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: str = "dev"

    key_vault_uri: str = ""
    # Empty locally, which falls back to DefaultAzureCredential.
    azure_client_id: str = ""
    azure_keyvault_token: str = ""

    applicationinsights_connection_string: str = ""

    # Empty means the log lives in a local file instead (see store.py).
    state_container_url: str = ""

    local_state_path: str = ".health.json"

    # On by default, so forgetting to configure it fails closed.
    require_passcode: bool = True

    # Absent means a key derived from the passcode: a per-process key would log
    # the phone out on every scale-from-zero.
    cookie_secret: str = ""

    # Thirty days: a login prompt between sets sends someone back to the spreadsheet.
    cookie_max_age_seconds: int = 60 * 60 * 24 * 30

    # FROM must be on a domain verified in Resend; the recipient is a secret.
    insight_email_from: str = ""
    public_url: str = ""

    # The owner's age public key; its private half never leaves their password manager.
    backup_bucket: str = ""
    backup_r2_endpoint: str = ""
    backup_age_recipient: str = ""
    log_level: str = Field(default="INFO")


@lru_cache(maxsize=1)
def settings() -> Settings:
    return Settings()


@cache
def secret(name: str) -> str:
    """Resolve a secret by its hyphenated Key Vault name, raising if it is absent."""
    return keyvault.resolve(name, key_vault_uri=settings().key_vault_uri, credential=credential)


@cache
def optional_secret(name: str) -> str | None:
    """Resolve a secret that may not exist, or None. Auth and network errors still raise."""
    return keyvault.resolve_optional(
        name, key_vault_uri=settings().key_vault_uri, credential=credential
    )


@lru_cache(maxsize=1)
def credential() -> Any:
    """The credential for Key Vault and Blob Storage (`appkit.keyvault.make_credential`)."""
    cfg = settings()
    return keyvault.make_credential(
        keyvault_token=cfg.azure_keyvault_token, client_id=cfg.azure_client_id
    )
