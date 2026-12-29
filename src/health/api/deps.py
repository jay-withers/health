"""The sign-in gate for pages, from appkit: on by default, and a missing passcode fails closed."""

from __future__ import annotations

from appkit.googlesignin import GOOGLE_SECRET, GoogleSignIn
from appkit.microsoftsignin import ASSERTION_SCOPE, MicrosoftSignIn
from appkit.passcode import PasscodeGate, People

from ..settings import Settings, azure_credential, on_standby, optional_secret, secret, settings

COOKIE_NAME = "health_session"


def _microsoft_settings() -> Settings:
    """None of them off the standby, or without a client ID: a deploy sets the rest regardless."""
    cfg = settings()
    if on_standby() and cfg.microsoft_client_id.strip():
        return cfg
    blank = ("microsoft_client_id", "microsoft_tenant_id", "microsoft_allowed_object_ids")
    return cfg.model_copy(update=dict.fromkeys(blank, ""))


gate = PasscodeGate(COOKIE_NAME, settings=settings, secret=secret)
google = GoogleSignIn(
    gate,
    config=lambda: None if on_standby() else optional_secret(GOOGLE_SECRET),
    base_url=lambda: settings().public_origin,
)
_google_people = gate.people
microsoft = MicrosoftSignIn(
    gate,
    settings=_microsoft_settings,
    signing_key=lambda: optional_secret("MICROSOFT-SIGN-IN-KEY"),
    base_url=lambda: settings().public_origin,
    assertion=lambda: azure_credential().get_token(ASSERTION_SCOPE).token,
)
_microsoft_people = gate.people


def _people() -> People | None:
    return _microsoft_people() if on_standby() else _google_people()


# The gate holds one list, which each provider above replaced with its own.
gate.people = _people


def offered() -> tuple[str, GoogleSignIn | MicrosoftSignIn]:
    """The one provider this home may show beside the passcode, and its name."""
    return ("Microsoft", microsoft) if on_standby() else ("Google", google)


issue = gate.issue
valid = gate.valid
check_passcode = gate.check_passcode
require_session = gate.require_session
