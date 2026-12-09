"""One entrypoint: `health serve|import|show|seed|insight|garmin-sync|backup|selfcheck`.

Terraform sets no `command`, only `args`: the Dockerfile's ENTRYPOINT is the
one place this script is named.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
from datetime import date

from . import telemetry
from .settings import settings


def _configure_logging() -> None:
    """Plain logging to stdout, which reaches both Log Analytics and App Insights."""
    logging.basicConfig(
        level=getattr(logging, settings().log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s %(message)s",
        stream=sys.stdout,
    )
    # Chatty at INFO and say nothing useful about a session.
    for noisy in (
        "httpx",
        "httpcore",
        "azure.core.pipeline.policies.http_logging_policy",
        "azure.identity",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _terminate(signum: int, _frame: object) -> None:
    """Turn SIGTERM into an exception, so `finally` blocks (and the telemetry flush) run."""
    raise SystemExit(f"terminated by signal {signum}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="health")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the web application")
    # S104: Container Apps ingress reaches the container over the pod network.
    serve.add_argument("--host", default="0.0.0.0")  # noqa: S104
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--reload", action="store_true", help="reload on edit, for local work")

    load = sub.add_parser("import", help="import a block definition from an .xlsx")
    load.add_argument("path", help="path to the workbook, e.g. Gym_3.xlsx")
    load.add_argument("--name", default="", help="name for the block")
    load.add_argument(
        "--started",
        metavar="YYYY-MM-DD",
        help="the block's start date; defaults to today",
    )

    sub.add_parser("show", help="print the log as JSON")

    seed = sub.add_parser("seed", help="write a sample log for local work")
    seed.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing local log",
    )

    insight = sub.add_parser("insight", help="generate an AI training insight")
    insight.add_argument(
        "--email",
        action="store_true",
        help="also email it to INSIGHT_EMAIL_TO, after it is saved",
    )

    garmin_sync = sub.add_parser(
        "garmin-sync", help="sync recent activities and daily summaries from Garmin"
    )
    garmin_sync.add_argument(
        "--days",
        type=int,
        default=None,
        help=(
            "override the trailing window (default: GARMIN_SYNC_DAYS). For a "
            "one-off backfill after a schema change to GarminActivity — a wider "
            "window re-fetches and overwrites older records that were stored "
            "under the old shape, which the daily job's narrow window never "
            "revisits."
        ),
    )

    sub.add_parser("backup", help="copy the log to R2, encrypted, and verify the copy restores")

    sub.add_parser(
        "selfcheck",
        help="check settings, secrets and storage as a job would, doing nothing",
    )

    args = parser.parse_args(argv)

    _configure_logging()
    # Before the app is imported: the instrumentation patches FastAPI.__init__.
    telemetry.configure(args.command)
    signal.signal(signal.SIGTERM, _terminate)

    try:
        if args.command == "serve":
            return _serve(args)
        if args.command == "import":
            return _import(args)
        if args.command == "show":
            return _show()
        if args.command == "seed":
            return _seed(args)
        if args.command == "insight":
            return _insight(email=args.email)
        if args.command == "garmin-sync":
            return _garmin_sync(args.days)
        if args.command == "backup":
            from . import backup

            return backup.run()
        if args.command == "selfcheck":
            from . import selfcheck

            return selfcheck.run()
    finally:
        telemetry.flush()

    return 1


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run(
        "health.api.main:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        # Access logs are noise against a tight shared ingestion cap.
        access_log=False,
    )
    return 0


def _import(args: argparse.Namespace) -> int:
    from . import store
    from .importer import import_workbook

    started = date.fromisoformat(args.started) if args.started else date.today()
    block = import_workbook(args.path, started=started, name=args.name)

    log = store.update(lambda current: current.with_block(block))
    counts = ", ".join(f"{k}: {len(d.exercises)}" for k, d in sorted(block.days.items()))
    logging.getLogger("health").info(
        "imported block %s (%s) — %s; %d block(s) now recorded",
        block.id,
        block.name,
        counts,
        len(log.blocks),
    )
    return 0


def _seed(args: argparse.Namespace) -> int:
    """Write a sample log to the *local* file; refuses when STATE_CONTAINER_URL is set."""
    from . import store
    from .seed import sample_log

    if settings().state_container_url:
        logging.getLogger("health").error(
            "refusing to seed: STATE_CONTAINER_URL is set, and this would overwrite "
            "the real log with invented sessions. Run it without that variable."
        )
        return 1

    path = store.local_path()
    if path.exists() and not args.force:
        logging.getLogger("health").error(
            "refusing to seed: %s already exists. Pass --force to replace it.", path
        )
        return 1

    log = sample_log()
    store.save(log)
    logging.getLogger("health").info(
        "seeded %s — %d block(s), %d session(s)", path, len(log.blocks), len(log.sessions)
    )
    return 0


def _show() -> int:
    from . import store

    log, _etag = store.load()
    print(log.to_json())
    return 0


def _insight(email: bool = False) -> int:
    from . import store
    from .insights import generate_insight

    log, _etag = store.load()
    insight = generate_insight(log)
    store.update(lambda current: current.with_insight(insight))
    logging.getLogger("health").info("recorded insight for week of %s", insight.week_of)

    # Saved first, so a failed send doesn't lose the insight but still fails the run.
    if email:
        from .mailer import send_insight

        send_insight(insight)
        logging.getLogger("health").info("emailed insight for week of %s", insight.week_of)
    return 0


def _garmin_sync(days: int | None = None) -> int:
    from datetime import UTC, datetime, timedelta

    from . import store
    from .garmin import GARMIN_RETENTION_DAYS, sync_garmin

    activities, days_synced, fitness, birth_date = sync_garmin(days=days)
    keep_since = (date.today() - timedelta(days=GARMIN_RETENTION_DAYS)).isoformat()
    synced_at = datetime.now(UTC).isoformat(timespec="seconds")

    store.update(
        lambda current: current.with_garmin_sync(
            activities, days_synced, keep_since, synced_at, fitness, birth_date
        )
    )
    logging.getLogger("health").info(
        "synced %d activities, %d days from garmin", len(activities), len(days_synced)
    )
    return 0
