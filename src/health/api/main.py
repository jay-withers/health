"""The app. /health never touches storage, so a bucket blip can't restart it."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from appkit import csrf, headers, health
from appkit.integrity import IntegrityError
from appkit.mcp import BearerGate
from fastapi import Depends, FastAPI, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from starlette.routing import Route

from .. import mcp, telemetry
from ..failover import NotWriterError
from ..settings import optional_secret, secret, settings
from . import deps, routes

logger = logging.getLogger(__name__)

# Short of the startup probe's minute, which a failing lookup can use up.
GOOGLE_WAIT_SECONDS = 10


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Resolve the sign-in secrets at startup; a changed one needs a restart."""
    if settings().require_passcode:
        secret("APP-PASSCODE")
        # Now, not in a request, or the first sign-in page waits for it.
        google = asyncio.create_task(run_in_threadpool(deps.google.available))
        await asyncio.wait({google}, timeout=GOOGLE_WAIT_SECONDS)
    async with app.state.mcp.run():
        yield


def _ready() -> None:
    """Readiness: the cheapest read that proves storage is reachable."""
    from .. import store

    _log, version = store.load()
    if version is None and settings().log_container_url:
        # The Worker must not send anyone to a standby that would show an empty log.
        raise RuntimeError("Google has never copied the log here")


def _alias_probes(app: FastAPI) -> None:
    """Serve appkit's probes without the `z`: Cloud Run's front end reserves some such paths."""
    probes = {r.path: r.endpoint for r in app.routes if isinstance(r, APIRoute)}
    for name in ("health", "ready"):
        app.add_api_route(f"/{name}", probes[f"/{name}z"], include_in_schema=False)


def create_app() -> FastAPI:
    cfg = settings()
    app = FastAPI(
        title="health",
        description="Twice-weekly full-body training log.",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    # Before headers, so a cross-site refusal carries the security headers too.

    csrf.install(app)

    headers.install(app)

    health.install(app, environment=cfg.environment, ready=_ready)
    _alias_probes(app)

    # Outside the routers: its own token, never the session cookie.
    app.state.mcp = mcp.session_manager()
    gate = BearerGate(app.state.mcp.handle_request, lambda: optional_secret("MCP-TOKEN"))
    app.router.routes.append(Route("/mcp", gate))

    app.include_router(routes.public)
    app.include_router(routes.router, dependencies=[Depends(deps.require_session)])

    static = routes.STATIC_DIR
    if static.is_dir():
        app.mount("/static", StaticFiles(directory=static), name="static")

    @app.exception_handler(routes.ConflictResponse)
    async def _conflict(_request: Any, exc: routes.ConflictResponse) -> JSONResponse:
        """A write that lost a race: surfaced, as only the person can re-enter it."""
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc)},
        )

    @app.exception_handler(routes.InvalidInput)
    async def _invalid(_request: Any, exc: routes.InvalidInput) -> JSONResponse:
        """A posted value refused before anything was written."""
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, content={"detail": str(exc)}
        )

    @app.exception_handler(IntegrityError)
    async def _broken(_request: Any, exc: IntegrityError) -> JSONResponse:
        """A change `store.save` refused as breaking the log's rules; nothing was written."""
        logger.error("write refused: %s", exc)
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"detail": f"Not saved: {exc}"},
        )

    @app.exception_handler(NotWriterError)
    async def _paused(_request: Any, exc: NotWriterError) -> JSONResponse:
        """A save refused because the other cloud may be the one saving; nothing was written."""
        logger.warning("write refused: %s", exc)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": "Not saved: saving is paused while health moves between its two "
                "homes. Try again in a few minutes."
            },
        )

    @app.exception_handler(routes.GarminSyncFailed)
    async def _garmin_sync_failed(_request: Any, exc: routes.GarminSyncFailed) -> JSONResponse:
        """The upstream Garmin call failed — a 502, not a 500: this app is fine."""
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={"detail": str(exc)},
        )

    @app.exception_handler(routes.ChatFailed)
    async def _chat_failed(_request: Any, exc: routes.ChatFailed) -> JSONResponse:
        """The upstream model call failed — a 502, as for a failed Garmin sync."""
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={"detail": str(exc)},
        )

    return app


# Here as well as in `main()`: `--reload` serves from a child that only imports this.
telemetry.configure()
app = create_app()
