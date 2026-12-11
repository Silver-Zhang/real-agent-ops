"""HTTP front end.

Webhook ingestion, health and the native MR task bridge.
"""

from __future__ import annotations

import json
import logging
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .config import Config
from .hub import Hub
from .ingress import Ingress
from .progress import MRProgress, ProgressError
from .store import Store

LOGGER = logging.getLogger(__name__)

WEBHOOK_PATH = "/webhook/gitlab"
HEALTH_PATH = "/healthz"
HUB_PATH = "/progress/hub"
MR_PROGRESS_PATH = "/progress/mr"
MR_STOP_PATH = "/progress/mr/stop"
MR_PAUSE_PATH = "/progress/mr/pause"
MR_RESUME_PATH = "/progress/mr/resume"
MR_RETRY_PATH = "/progress/mr/retry"
MR_ACTIONS = {MR_STOP_PATH: "stop", MR_PAUSE_PATH: "pause", MR_RESUME_PATH: "resume", MR_RETRY_PATH: "retry"}
PROGRESS_TARGETS = {MR_PROGRESS_PATH: "MergeRequest", "/progress/issue": "Issue"}


def _valid_id(value):
    return type(value) is int and 0 < value < 2**53


class AgentHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], ingress: Ingress, store: Store,
                 config: Config, *, request_stop=None, request_pause=None, request_resume=None, request_retry=None):
        super().__init__(address, AgentRequestHandler)
        self.ingress = ingress
        self.store = store
        self.config = config
        self.progress = MRProgress(store, config.progress_key, config.bot_username, request_stop=request_stop,
                                   request_pause=request_pause, request_resume=request_resume, request_retry=request_retry)
        self.hub = Hub(store, config, getattr(ingress, "gitlab", None), self.progress)


class AgentRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "real-agent/1.0"

    # -- routing ----------------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802 - http.server naming
        path = self.path.split("?", 1)[0]
        if path == HUB_PATH:
            self._hub()
            return
        base, _, action = path.rpartition("/")
        if base in PROGRESS_TARGETS and action in MR_ACTIONS.values():
            self._progress(PROGRESS_TARGETS[base], action=action)
            return
        if path != WEBHOOK_PATH:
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
        path = self.path.split("?", 1)[0]
        if path == HEALTH_PATH:
            stats = self.server.store.stats()  # type: ignore[attr-defined]
            self._send_json(200, {"status": "ok", "queue": stats})
            return
        if path in PROGRESS_TARGETS:
            self._progress(PROGRESS_TARGETS[path])
            return
        self._send_json(404, {"status": "not_found"})

    # -- helpers ----------------------------------------------------------

    def _hub(self):
        try:
            self.server.progress.authorize(self.headers.get_all("Authorization", []),
                                           self.server.config.source_allowed(self.client_address[0]))
            length = int(self.headers.get("Content-Length", "0"))
            if self.path != HUB_PATH or self.headers.get_content_type() != "application/json" or not 0 < length <= 32_768:
                raise ValueError("invalid hub request")
            request = json.loads(self.rfile.read(length))
            if not isinstance(request, dict) or request.keys() != {"operation", "actor_id", "username", "fields"}:
                raise ValueError("invalid hub request")
            operation, actor, username, fields = (request[k] for k in ("operation", "actor_id", "username", "fields"))
            if not _valid_id(actor) or not isinstance(username, str) or not re.fullmatch(r"[\w.-]{1,255}", username, re.ASCII):
                raise ValueError("invalid actor")
            if not isinstance(fields, dict):
                raise ValueError("invalid fields")
            hub = self.server.hub
            if operation == "list" and fields.keys() <= {"project_id", "before"} and all(map(_valid_id, fields.values())):
                result = hub.list(actor, fields.get("project_id"), before=fields.get("before"))
            elif operation == "read" and _valid_id(fields.get("conversation_id")):
                extra = fields.keys() - {"conversation_id"}
                if not extra or extra == {"before"} and _valid_id(fields["before"]):
                    result = hub.read(actor, fields["conversation_id"], before=fields.get("before"))
                elif (extra == {"tracked"} and isinstance(fields["tracked"], list) and 0 < len(fields["tracked"]) <= 20
                      and all(map(_valid_id, fields["tracked"]))):
                    result = hub.read(actor, fields["conversation_id"], tracked=fields["tracked"])
                else:
                    raise ValueError("invalid conversation read")
            elif operation == "send":
                result = hub.send(actor, username, fields)
            elif operation == "act":
                result = hub.act(actor, fields)
            elif operation == "related":
                result = hub.related(actor, fields)
            elif (operation == "comment" and fields.keys() == {"project_id", "project_path", "kind", "iid"}
                  and _valid_id(fields["project_id"]) and _valid_id(fields["iid"])
                  and fields["kind"] in ("Issue", "MergeRequest") and isinstance(fields["project_path"], str)):
                ingress = self.server.ingress
                pid, path, kind, iid = (fields[key] for key in ("project_id", "project_path", "kind", "iid"))
                config = self.server.config
                result = {"allowed": (username.lower() != config.bot_username.lower() and actor != config.bot_user_id
                                      and not ingress.assignment_denial(actor, path, pid, kind, iid)
                                      and ingress.assignment_membership(pid, actor))}
            else:
                raise ValueError("invalid operation")
        except ProgressError as exc:
            self.close_connection = True
            self._send_json(exc.status, {"status": str(exc)}, private=True)
        except (TypeError, ValueError):
            self.close_connection = True
            self._send_json(400, {"status": "invalid_request"}, private=True)
        except Exception:
            LOGGER.exception("Real Hub bridge request failed")
            self.close_connection = True
            self._send_json(503, {"status": "hub_unavailable"}, private=True)
        else:
            self._send_json(202 if operation in ("send", "act") else 200, result, private=True)

    def _progress(self, noteable_type, *, action=None):
        bridge = self.server.progress
        try:
            bridge.authorize(self.headers.get_all("Authorization", []),
                             self.server.config.source_allowed(self.client_address[0]))
            if action:
                fields = self._read_action_request(action)
                if noteable_type == "Issue":
                    fields["noteable_type"] = noteable_type
                result = bridge.act(action, **fields)
            else:
                params = parse_qs(urlsplit(self.path).query, strict_parsing=True, keep_blank_values=True, max_num_fields=4)
                project, = params["project_id"]
                iid, = params["iid"]
                if params.keys() - {"project_id", "iid", "discussion_id", "before_note_id", "tracked_note_ids"}:
                    raise ValueError("unexpected MR locator")
                discussion_id, = params.get("discussion_id", (None,))
                if discussion_id is not None and not re.fullmatch(r"[0-9a-f]{40}", discussion_id):
                    raise ValueError("invalid discussion locator")
                before, = params.get("before_note_id", (None,))
                tracked, = params.get("tracked_note_ids", (None,))
                if before is not None and discussion_id is None:
                    raise ValueError("cursor requires a discussion locator")
                if tracked is not None:
                    if before is not None or discussion_id is None or not re.fullmatch(
                        r"[1-9][0-9]{0,15}(?:,[1-9][0-9]{0,15}){0,19}", tracked
                    ):
                        raise ValueError("tracked note IDs require a discussion locator")
                    tracked = [int(value) for value in tracked.split(",")]
                    if not all(map(_valid_id, tracked)):
                        raise ValueError("invalid tracked note ID")
                raw_ids = (project, iid) if before is None else (project, iid, before)
                if any(len(value) > 16 or not value.isascii() or not value.isdecimal() for value in raw_ids):
                    raise ValueError("invalid MR locator")
                ids = tuple(map(int, raw_ids))
                if not all(map(_valid_id, ids)):
                    raise ValueError("invalid MR locator")
                project_id, iid = ids[:2]
                result = bridge.read(project_id, iid, discussion_id, ids[2] if before is not None else None,
                                     noteable_type=noteable_type, note_ids=tracked)
        except ProgressError as exc:
            if action:
                self.close_connection = True
            self._send_json(exc.status, {"status": str(exc)}, private=True)
        except (KeyError, ValueError):
            if action:
                self.close_connection = True
            self._send_json(400, {"status": "invalid_request"}, private=True)
        except Exception:
            LOGGER.exception("native MR bridge request failed")
            self._send_json(503, {"status": "bridge_unavailable"}, private=True)
        else:
            self._send_json(202 if action else 200, result, private=True)

    def _read_action_request(self, action):
        if "?" in self.path or self.headers.get_content_type() != "application/json":
            raise ValueError("invalid task action")
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 512:
            raise ValueError("invalid action request length")
        fields = json.loads(self.rfile.read(length))
        expected = {"project_id", "iid", "note_id", "actor_id"}
        if action == "retry":
            expected.add("expected_attempt")
        if (not isinstance(fields, dict) or fields.keys() != expected
                or not all(map(_valid_id, fields.values()))):
            raise ValueError("invalid task identity")
        return fields

    def _send_json(self, status: int, payload: dict[str, Any], *, private=False) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if private:
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        LOGGER.debug("%s - %s", self.address_string(), fmt % args)
