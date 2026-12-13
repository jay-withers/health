"""The two gates: the passcode for pages (appkit), and a bearer token for /mcp.

The passcode is on by default and a missing one fails closed. Neither credential opens
the other's door.
"""

from __future__ import annotations

import hmac
import logging

from appkit.passcode import PasscodeGate
from fastapi import Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from ..settings import optional_secret, secret, settings

logger = logging.getLogger(__name__)

COOKIE_NAME = "health_session"

gate = PasscodeGate(COOKIE_NAME, settings=settings, secret=secret)

issue = gate.issue
valid = gate.valid
check_passcode = gate.check_passcode
require_session = gate.require_session


class BearerGate:
    """`app` behind `MCP-TOKEN`; with no token set up there is no such page."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        refusal = await _refusal(Request(scope))
        await (refusal or self.app)(scope, receive, send)


async def _refusal(request: Request) -> Response | None:
    # Resolved here, not at startup: an unreadable secret must not stop the app.
    try:
        token = await run_in_threadpool(optional_secret, "MCP-TOKEN")
    except Exception as exc:
        logger.warning("MCP-TOKEN unreadable: %s", exc)
        return _refuse(status.HTTP_503_SERVICE_UNAVAILABLE, "Unavailable")
    token = (token or "").strip()
    if not token:
        return _refuse(status.HTTP_404_NOT_FOUND, "Not Found")
    scheme, _, presented = request.headers.get("authorization", "").partition(" ")
    # As bytes: compare_digest raises on non-ASCII str.
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        presented.strip().encode("utf-8"), token.encode("utf-8")
    ):
        return _refuse(status.HTTP_401_UNAUTHORIZED, "Unauthorized", {"WWW-Authenticate": "Bearer"})
    # No GET: a standing event stream would keep the instance from scaling to zero.
    if request.method != "POST":
        return _refuse(status.HTTP_405_METHOD_NOT_ALLOWED, "Method Not Allowed", {"Allow": "POST"})
    return None


def _refuse(code: int, detail: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=code, headers=headers)
