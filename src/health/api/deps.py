"""The sign-in gate for pages, from appkit: on by default, and a missing passcode fails closed."""

from __future__ import annotations

from appkit.googlesignin import GOOGLE_SECRET, GoogleSignIn
from appkit.passcode import PasscodeGate

from ..settings import optional_secret, secret, settings

COOKIE_NAME = "health_session"

gate = PasscodeGate(COOKIE_NAME, settings=settings, secret=secret)
google = GoogleSignIn(
    gate,
    config=lambda: optional_secret(GOOGLE_SECRET),
    base_url=lambda: settings().public_origin,
)

issue = gate.issue
valid = gate.valid
check_passcode = gate.check_passcode
require_session = gate.require_session
