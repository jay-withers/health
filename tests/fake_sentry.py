"""A stand-in for Sentry, on localhost."""

from __future__ import annotations

import gzip
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

KEY = "zz-sentry-key"


class FakeSentry:
    def __init__(self, seconds: float = 0) -> None:
        """`seconds` is how long each answer takes."""
        self.bodies: list[bytes] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                time.sleep(seconds)
                fake.bodies.append(gzip.decompress(body))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.dsn = f"http://{KEY}@127.0.0.1:{self._server.server_port}/42"
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def raw(self) -> str:
        return b"\n".join(self.bodies).decode()

    def events(self) -> list[dict[str, Any]]:
        """The errors."""
        return self._items("event")

    def timings(self) -> list[dict[str, Any]]:
        return self._items("transaction")

    def _items(self, kind: str) -> list[dict[str, Any]]:
        """What of `kind` came. Each envelope has one item."""
        found = []
        for body in list(self.bodies):
            _, header, payload = (json.loads(line) for line in body.splitlines() if line)
            assert header["type"] in ("event", "transaction")
            if header["type"] == kind:
                found.append(payload)
        return found
