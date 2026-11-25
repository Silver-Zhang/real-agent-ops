"""HTTP front end.

Deliberately tiny: one POST route for the webhook and one GET route for health.
Threading is fine because every request only does an authenticated SQLite
insert; the actual work happens on the single worker thread.
"""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .config import Config
from .ingress import Ingress
from .store import Store

LOGGER = logging.getLogger(__name__)

WEBHOOK_PATH = "/webhook/gitlab"
HEALTH_PATH = "/healthz"


class AgentHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], ingress: Ingress, store: Store,
                 config: Config):
        super().__init__(address, AgentRequestHandler)
        self.ingress = ingress
        self.store = store
        self.config = config


class AgentRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "real-agent/1.0"

    # -- routing ----------------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        if self.path.split("?", 1)[0] != WEBHOOK_PATH:
            self._send_json(404, {"status": "not_found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"status": "rejected", "reason": "bad_content_length"})
            return
        if length < 0 or length > self.server.config.max_body_bytes:  # type: ignore[attr-defined]
            self._send_json(413, {"status": "rejected", "reason": "payload_too_large"})
            return

        body = self.rfile.read(length) if length else b""
        remote_addr = self.client_address[0] if self.client_address else None
        try:
            status, payload = self.server.ingress.handle(  # type: ignore[attr-defined]
                dict(self.headers.items()), body, remote_addr)
        except Exception:
            LOGGER.exception("unhandled error while processing webhook")
            self._send_json(500, {"status": "error"})
            return
        self._send_json(status, payload)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] == HEALTH_PATH:
            stats = self.server.store.stats()  # type: ignore[attr-defined]
            self._send_json(200, {"status": "ok", "queue": stats})
            return
        self._send_json(404, {"status": "not_found"})

    # -- helpers ----------------------------------------------------------

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        LOGGER.debug("%s - %s", self.address_string(), fmt % args)
