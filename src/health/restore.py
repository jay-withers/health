"""`health restore`: turn a backup downloaded from R2 into the local log.

For when Google Cloud is gone: it needs only the files and the owner's key. The
key is typed at a prompt, so it reaches no command line, file or log.
"""

from __future__ import annotations

import getpass
import logging
import pathlib

from . import chat, integrity, store
from .settings import settings

logger = logging.getLogger(__name__)


def run(log_file: str, chat_file: str | None = None, *, force: bool = False) -> int:
    """Decrypt and check every file, then write them all or none. 0 when restored."""
    if settings().state_bucket:
        logger.error("refusing to restore: STATE_BUCKET is set, and this only writes local files")
        return 1

    existing = [n for n in (store.BLOB_NAME, store.CHAT_BLOB_NAME) if store.load_raw(n) is not None]
    if existing and not force:
        logger.error(
            "refusing to restore: a local %s already exists. Pass --force to replace it.",
            " and ".join(existing),
        )
        return 1

    try:
        log, conversation = _open(log_file, chat_file)
    except ValueError as exc:
        logger.error("restore: %s", exc)
        return 1

    store.replace_local(log, conversation)
    logger.info("restored %s", store.local_path())
    return 0


def _open(log_file: str, chat_file: str | None) -> tuple[bytes, bytes | None]:
    """The decrypted log and chat. Raises ValueError, without the key, if either is no good."""
    import pyrage
    from pyrage import x25519

    sealed = {}
    for path in filter(None, (log_file, chat_file)):
        try:
            sealed[path] = pathlib.Path(path).read_bytes()
        except OSError as exc:
            raise ValueError(f"can't read {path}: {exc.strerror}") from None

    try:
        key = x25519.Identity.from_str(getpass.getpass("age secret key (not shown): ").strip())
    except Exception:
        raise ValueError("that is not an age secret key (AGE-SECRET-KEY-1...)") from None

    opened = {}
    for path, body in sealed.items():
        try:
            opened[path] = pyrage.decrypt(body, [key])
        except Exception:
            raise ValueError(f"this key doesn't open {path}, or the file is damaged") from None

    log = opened[log_file]
    try:
        parsed = integrity.parse(log)
    except Exception as exc:
        raise ValueError(f"{log_file} is not a training log ({type(exc).__name__})") from None
    # Still restored: a flawed log beats none.
    for problem in integrity.check_parsed(parsed):
        logger.warning("restore: the log breaks a rule: %s", problem)

    if chat_file is None:
        return log, None
    try:
        chat.parse(opened[chat_file].decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"{chat_file} is not a chat ({type(exc).__name__})") from None
    return log, opened[chat_file]
