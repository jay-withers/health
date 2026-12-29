"""`health restore`: turn a backup downloaded from R2 into the local log.

For when Google Cloud is gone: it needs only the files and the owner's key. The
key is typed at a prompt, so it reaches no command line, file or log.
"""

from __future__ import annotations

import getpass
import json
import logging
import pathlib
from collections.abc import Callable

from appkit import integrity as kit

from . import chat, integrity, store
from .settings import settings

logger = logging.getLogger(__name__)


def run(log_file: str, chat_file: str | None = None, *, force: bool = False) -> int:
    """Decrypt and check every file, then write them all or none. 0 when restored."""
    remote = settings().remote_store
    if remote:
        logger.error("refusing to restore: %s is set, and this only writes local files", remote)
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

    try:
        store.replace_local(log, conversation)
    except OSError as exc:
        logger.error("restore: can't write the local log: %s", exc.strerror)
        return 1
    logger.info("restored %s", store.local_path())
    return 0


def _open(log_file: str, chat_file: str | None) -> tuple[bytes, bytes | None]:
    """The decrypted log and chat. Raises ValueError, without the key, if either is no good."""
    import pyrage
    from pyrage import x25519

    sealed = {}
    for path in filter(None, (log_file, chat_file)):
        try:
            # zsh leaves the ~ in `FILE=~/...` alone.
            sealed[path] = pathlib.Path(path).expanduser().read_bytes()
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
    _expect(log_file, log, "sessions", "a training log", integrity.parse)
    # Still restored: a flawed log beats none. "dropped" means the backup is from a
    # newer release, and the next save here would lose that field.
    for problem in kit.problems(log, integrity.parse, integrity.dump, integrity.check_parsed):
        logger.warning("restore: check the log: %s", problem)

    if chat_file is None:
        return log, None
    conversation = opened[chat_file]
    _expect(chat_file, conversation, "messages", "a chat", lambda raw: chat.parse(raw.decode()))
    return log, conversation


def _expect(path: str, raw: bytes, key: str, what: str, parse: Callable[[bytes], object]) -> None:
    """Raise ValueError unless `raw` is `what`.

    The parsers forgive missing keys, so without `key` the wrong file would
    restore as an empty one.
    """
    try:
        found = key in json.loads(raw)
        parse(raw)
    except Exception as exc:
        raise ValueError(f"{path} is not {what} ({type(exc).__name__})") from None
    if not found:
        raise ValueError(f"{path} is not {what}: it has no {key}")
