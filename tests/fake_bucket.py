"""Cloud Storage, faked at `google.cloud.storage.Client`.

It enforces generation preconditions itself, as the service does.
"""

from __future__ import annotations

import types
from collections.abc import Callable

import google.cloud.storage
import pytest
from google.api_core.exceptions import NotFound, PreconditionFailed


class FakeBucket:
    def __init__(self) -> None:
        self.projects: list[str | None] = []
        self.bucket_name = ""
        self.bucket_exists = True
        self.objects: dict[str, tuple[bytes, int]] = {}
        self.versions: list[tuple[str, bytes]] = []
        self.uploads: list[dict] = []
        self.download_raises: Exception | None = None
        self.upload_raises: list[Exception] = []
        # Another writer, landing just before the next upload is judged.
        self.before_upload: list[Callable[[], object]] = []
        self.wrote: Callable[[], object] = lambda: None

    def put(self, name: str, content: bytes) -> int:
        generation = self.objects.get(name, (b"", 1000))[1] + 1
        self.objects[name] = (content, generation)
        self.versions.append((name, content))
        return generation

    def content(self, name: str = "gymlog.json") -> bytes:
        return self.objects[name][0]


class _Blob:
    def __init__(self, store_: FakeBucket, name: str) -> None:
        self._store = store_
        self.name = name
        self.generation: int | None = None

    def download_as_bytes(self) -> bytes:
        if self._store.download_raises is not None:
            raise self._store.download_raises
        if not self._store.bucket_exists or self.name not in self._store.objects:
            raise NotFound("not there")
        content, self.generation = self._store.objects[self.name]
        return content

    def upload_from_string(
        self, data: bytes | str, content_type: str, if_generation_match: int | None = None
    ) -> None:
        body = data.encode("utf-8") if isinstance(data, str) else data
        self._store.uploads.append({"name": self.name, "match": if_generation_match})
        if self._store.before_upload:
            self._store.before_upload.pop(0)()
        if self._store.upload_raises:
            raise self._store.upload_raises.pop(0)
        if not self._store.bucket_exists:
            raise NotFound("no such bucket")
        current = self._store.objects.get(self.name, (b"", 0))[1]
        if if_generation_match is not None and if_generation_match != current:
            raise PreconditionFailed("the generation moved")
        self.generation = self._store.put(self.name, body)
        self._store.wrote()


def install(monkeypatch: pytest.MonkeyPatch) -> FakeBucket:
    fake = FakeBucket()

    class _Client:
        def __init__(self, project: str | None = None) -> None:
            fake.projects.append(project)

        def bucket(self, name: str) -> object:
            fake.bucket_name = name
            return types.SimpleNamespace(blob=lambda blob_name: _Blob(fake, blob_name))

        def list_blobs(self, name: str, prefix: str, max_results: int) -> list[str]:
            if not fake.bucket_exists:
                raise NotFound("no such bucket")
            return [n for n in fake.objects if n.startswith(prefix)][:max_results]

    monkeypatch.setattr(google.cloud.storage, "Client", _Client)
    return fake
