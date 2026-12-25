"""The passcode gate for pages, from appkit: on by default, and a missing passcode fails closed."""

from __future__ import annotations

from appkit.passcode import PasscodeGate

from ..settings import secret, settings

COOKIE_NAME = "health_session"

gate = PasscodeGate(COOKIE_NAME, settings=settings, secret=secret)

issue = gate.issue
valid = gate.valid
check_passcode = gate.check_passcode
require_session = gate.require_session
