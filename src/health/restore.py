"""`health restore`: turn a backup downloaded from R2 into the local log."""

from __future__ import annotations

from appkit.restore import LocalFile, Restore

from . import chat, integrity, store
from .settings import settings

RESTORE = Restore(
    [
        LocalFile(
            store.BLOB_NAME,
            "a training log",
            "sessions",
            store.local_path,
            integrity.parse,
            dump=integrity.dump,
            check=integrity.check_parsed,
        ),
        LocalFile(
            store.CHAT_BLOB_NAME,
            "a chat",
            "messages",
            lambda: store.local_side_path(store.CHAT_BLOB_NAME),
            lambda raw: chat.parse(raw.decode()),
            required=False,
        ),
    ],
    remote=lambda: settings().remote_store,
)


def run(log_file: str, chat_file: str | None = None, *, force: bool = False) -> int:
    return RESTORE.run({store.BLOB_NAME: log_file, store.CHAT_BLOB_NAME: chat_file}, force=force)
