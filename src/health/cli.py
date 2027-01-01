"""One entrypoint for the app and its jobs; `health --help` lists the commands.

Terraform sets no `command`, only `args`: the Dockerfile's ENTRYPOINT is the
one place this script is named.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import signal
from datetime import date

from . import telemetry
from .settings import on_cloud_run, settings

# What Terraform's Cloud Run jobs run.
JOBS = ("insight", "garmin-sync", "backup", "replicate", "failback")


class _Terminated(SystemExit):
    pass


def _terminate(signum: int, _frame: object) -> None:
    """Turn SIGTERM into an exception, so `finally` blocks run."""
    raise _Terminated(f"terminated by signal {signum}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="health")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the web application")
    # S104: Cloud Run reaches the container from outside it.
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

    restore = sub.add_parser("restore", help="decrypt a downloaded backup into the local log")
    restore.add_argument("log", help="path to gymlog.json.age")
    restore.add_argument("--chat", help="path to chat.json.age, to bring the chat back too")
    restore.add_argument("--force", action="store_true", help="replace an existing local log")

    sub.add_parser("replicate", help="bring the Azure standby's copies up to date")

    move_back = sub.add_parser("failback", help="move the data back from the Azure standby")
    move_back.add_argument(
        "--keep",
        choices=("azure", "google"),
        help="whose version wins where both sides hold saves the other lacks",
    )

    sub.add_parser(
        "selfcheck",
        help="check settings, secrets and storage as a job would, doing nothing",
    )

    args = parser.parse_args(argv)

    telemetry.configure()
    signal.signal(signal.SIGTERM, _terminate)
    if args.command in JOBS:
        telemetry.send_errors(job=args.command)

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
    if args.command == "restore":
        from . import restore as restoring

        return restoring.run(args.log, args.chat, force=args.force)
    if args.command == "replicate":
        from . import failback

        return failback.replicate()
    if args.command == "failback":
        from . import failback

        return failback.run(args.keep)
    if args.command == "selfcheck":
        from . import selfcheck

        return selfcheck.run()
    return 1


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    # _Terminated is how Cloud Run stops an idle instance, so not a failure.
    with contextlib.suppress(_Terminated):
        uvicorn.run(
            "health.api.main:serving",
            factory=True,
            host=args.host,
            port=args.port,
            reload=args.reload,
            access_log=False,
            # Its loggers then reach the root handler `telemetry` set up.
            log_config=None,
            # Azure gives the standby 30 seconds to stop, so only Cloud Run needs a limit.
            timeout_graceful_shutdown=telemetry.REQUESTS_SECONDS if on_cloud_run() else None,
        )
    return 0


def _import(args: argparse.Namespace) -> int:
    from . import store
    from .importer import import_workbook

    started = date.fromisoformat(args.started) if args.started else date.today()
    block = import_workbook(args.path, started=started, name=args.name)

    log = store.update(lambda current: current.with_block(block))
    logging.getLogger("health").info("imported a block; %d now recorded", len(log.blocks))
    return 0


def _seed(args: argparse.Namespace) -> int:
    """Write a sample log to the *local* file; refuses when the log lives elsewhere."""
    from . import store
    from .seed import sample_log

    remote = settings().remote_store
    if remote:
        logging.getLogger("health").error(
            "refusing to seed: %s is set, and this would overwrite "
            "the real log with invented sessions. Run it without that variable.",
            remote,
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

    log, _generation = store.load()
    print(log.to_json())
    return 0


def _insight(email: bool = False) -> int:
    from . import store
    from .insights import generate_insight

    log, _generation = store.load()
    insight = generate_insight(log)
    store.update(lambda current: current.with_insight(insight))
    logging.getLogger("health").info("recorded an insight")

    # Saved first, so a failed send doesn't lose the insight but still fails the run.
    if email:
        from .mailer import send_insight

        send_insight(insight)
        logging.getLogger("health").info("emailed an insight")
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
