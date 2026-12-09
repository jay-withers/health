"""Application Insights, configured at start-up and flushed before exit.

Off without `APPLICATIONINSIGHTS_CONNECTION_STRING`. Narrower than the distro's
defaults for the shared ingestion quota: only the `health` logger, no
performance counters or live metrics, and the probes aren't traced.
"""

from __future__ import annotations

import logging
import os

from .settings import settings

logger = logging.getLogger(__name__)

_configured = False


def configure(role: str) -> bool:
    """Set up tracing, metrics and log export. Returns whether it was enabled.

    Must run before FastAPI is imported, or the app is silently never traced.
    """
    global _configured

    if _configured:
        return True

    connection_string = settings().applicationinsights_connection_string
    if not connection_string:
        return False

    os.environ.setdefault("OTEL_PYTHON_FASTAPI_EXCLUDED_URLS", "healthz,readyz")

    # Lazy, so the tests need neither the SDK nor a connection string.
    from azure.monitor.opentelemetry import configure_azure_monitor
    from opentelemetry.sdk.resources import Resource

    configure_azure_monitor(
        connection_string=connection_string,
        logger_name="health",
        enable_live_metrics=False,
        enable_performance_counters=False,
        resource=Resource.create(
            {
                "service.name": f"health-{role}",
                "service.version": os.environ.get("IMAGE_TAG", "unknown"),
                "deployment.environment": settings().environment,
            }
        ),
    )

    _configured = True
    logger.info("application insights enabled for %s", role)
    return True


def flush(timeout_millis: int = 10_000) -> None:
    """Push buffered telemetry before exit, as a scaled-to-zero replica is stopped. Never raises."""
    if not _configured:
        return

    from opentelemetry import _logs, metrics, trace

    for provider in (
        trace.get_tracer_provider(),
        _logs.get_logger_provider(),
        metrics.get_meter_provider(),
    ):
        force_flush = getattr(provider, "force_flush", None)
        if force_flush is None:
            continue
        try:
            force_flush(timeout_millis)
        except Exception as exc:
            logger.warning("flushing telemetry failed: %s", exc)
