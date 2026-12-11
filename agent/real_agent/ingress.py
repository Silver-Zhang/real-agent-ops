"""Webhook ingress: authenticate, decide, persist, then answer.

The order matters. A 200 is only returned after the assignment is committed to
SQLite, because GitLab will not redeliver an event it considers delivered.

Rejections are deliberately *cheap*: anything that is not a new comment
containing an explicit mention is answered with 200 ``ignored`` and a reason,
so a misconfiguration cannot make GitLab back off or disable the hook. Only
authentication and malformed-request failures use 4xx.
"""

from __future__ import annotations

import hmac
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .config import Config
from .events import PayloadError, parse_note_event, quick_note_id
from .gitlab import GitLabClient, GitLabError
from .mentions import mentions
from .store import HUB_NOTE_ID_BASE, Store

LOGGER = logging.getLogger(__name__)

EVENT_HEADER = "X-Gitlab-Event"
TOKEN_HEADER = "X-Gitlab-Token"
UUID_HEADER = "X-Gitlab-Webhook-UUID"
NOTE_EVENT_NAME = "Note Hook"
CONFIDENTIAL_NOTE_EVENT_NAME = "Confidential Note Hook"
MR_EVENT_NAME = "Merge Request Hook"
ISSUE_EVENT_NAMES = ("Issue Hook", "Confidential Issue Hook")


def _header(headers: Mapping[str, str], name: str) -> str | None:
    """HTTP headers are case-insensitive; tests use a plain dict."""
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


@dataclass
class Ingress:
    config: Config
    store: Store
    mr_recheck: Callable[[int, int], None] | None = None
    gitlab: GitLabClient | None = None
    issue_recheck: Callable[[int, int], None] | None = None

    def handle(self, headers: Mapping[str, str], body: bytes,
               remote_addr: str | None) -> tuple[int, dict[str, Any]]:
        if not self.config.source_allowed(remote_addr):
            LOGGER.warning("rejected webhook from disallowed source %s", remote_addr)
            return 403, {"status": "rejected", "reason": "source_not_allowed"}

        if len(body) > self.config.max_body_bytes:
            return 413, {"status": "rejected", "reason": "payload_too_large"}

        token = _header(headers, TOKEN_HEADER)
        if not token or not hmac.compare_digest(token, self.config.webhook_secret):
            LOGGER.warning("rejected webhook with invalid token from %s", remote_addr)
            return 401, {"status": "rejected", "reason": "invalid_token"}

        # Routing, not authentication: a hook subscribed to the wrong events
        # should be visible in the response but must not cause retries.
        event_name = _header(headers, EVENT_HEADER) or ""
        if (event_name not in ("", NOTE_EVENT_NAME, CONFIDENTIAL_NOTE_EVENT_NAME)
                and not (event_name == MR_EVENT_NAME and self.mr_recheck)
                and not (event_name in ISSUE_EVENT_NAMES and self.issue_recheck)):
            return 200, {"status": "ignored", "reason": "unsupported_event"}

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return 400, {"status": "rejected", "reason": "invalid_json"}
        if not isinstance(payload, dict):
            return 400, {"status": "rejected", "reason": "invalid_json"}

        if event_name == MR_EVENT_NAME:
            return self.handle_mr(payload)
        if event_name in ISSUE_EVENT_NAMES:
            return self.handle_issue(payload)
        if event_name == CONFIDENTIAL_NOTE_EVENT_NAME and (
            not isinstance(payload.get("object_attributes"), dict)
            or payload["object_attributes"].get("noteable_type") != "Issue"
        ):
            return 200, {"status": "ignored", "reason": "unsupported_event"}
        delivery_uuid = _header(headers, UUID_HEADER)
        return self.handle_payload(payload, delivery_uuid)

    def handle_payload(self, payload: Mapping[str, Any],
                       delivery_uuid: str | None = None) -> tuple[int, dict[str, Any]]:
        """Decision logic without HTTP concerns; used directly by tests."""
        note_id = quick_note_id(payload)
        project_path = None
        project = payload.get("project")
        if isinstance(project, Mapping):
            candidate = project.get("path_with_namespace")
            project_path = candidate if isinstance(candidate, str) else None

        try:
            event = parse_note_event(payload, delivery_uuid=delivery_uuid)
        except PayloadError as exc:
            return self._ignore(delivery_uuid, note_id, project_path,
                                f"unusable_payload:{exc}"[:120])

        if event.note_id >= HUB_NOTE_ID_BASE:
            return self._ignore(delivery_uuid, event.note_id, event.project_path, "invalid_note_id")

        if event.system:
            return self._ignore(delivery_uuid, event.note_id, event.project_path,
                                "system_note")
        attrs = payload["object_attributes"]
        if event.noteable_type == "Issue" and (attrs.get("internal") is True or attrs.get("confidential") is True):
            return self._ignore(delivery_uuid, event.note_id, event.project_path, "internal_issue_note")
        if event.action != "create":
            return self._ignore(delivery_uuid, event.note_id, event.project_path,
                                f"action_{event.action}")
        if self._is_self(event):
            return self._ignore(delivery_uuid, event.note_id, event.project_path,
                                "self_authored")
        if denied := self.assignment_denial(event.author_id, event.project_path, event.project_id,
                                            event.noteable_type, event.noteable_iid):
            return self._ignore(delivery_uuid, event.note_id, event.project_path, denied)
        if not mentions(event.body, self.config.bot_username):
            return self._ignore(delivery_uuid, event.note_id, event.project_path,
                                "no_mention")
        try:
            allowed = self.assignment_membership(event.project_id, event.author_id)
        except (OSError, GitLabError):
            LOGGER.warning("GitLab membership check unavailable for project %s", event.project_id)
            return 503, {"status": "unavailable", "reason": "membership_check_unavailable"}
        if not allowed:
            return self._ignore(delivery_uuid, event.note_id, event.project_path, "author_not_allowed")

        inserted = self.store.enqueue(
            note_id=event.note_id,
            project_id=event.project_id,
            project_path=event.project_path,
            noteable_type=event.noteable_type,
            noteable_iid=event.noteable_iid,
            discussion_id=event.discussion_id,
            author_id=event.author_id,
            author_username=event.author_username,
            note_type=event.note_type,
            body=event.body,
            session_key=event.session_key,
            workspace_key=event.workspace_key,
            delivery_uuid=event.delivery_uuid,
            mode="dry_run" if self.config.dry_run else "live",
        )
        if inserted:
            recheck = self.issue_recheck if event.noteable_type == "Issue" else self.mr_recheck
            if recheck and self.store.mr_cleanup_pending(event.workspace_key):
                recheck(event.project_id, event.noteable_iid)
            LOGGER.info("queued note %s from %s on %s %s!%s (%s)",
                        event.note_id, event.author_username, event.project_path,
                        "MR" if event.noteable_type == "MergeRequest" else "issue",
                        event.noteable_iid, event.note_type or "note")
            return 200, {"status": "queued", "note_id": event.note_id}

        LOGGER.info("duplicate delivery for note %s", event.note_id)
        return 200, {"status": "duplicate", "note_id": event.note_id}

    # -- helpers ----------------------------------------------------------

    def assignment_denial(self, actor, project_path, project, kind, iid):
        if not self.config.developer_members(project) and not self.config.author_allowed(actor):
            return "author_not_allowed"
        if not self.config.project_allowed(project_path, project):
            return "project_not_allowed"
        if not self.config.assignment_allowed(project, kind, iid):
            return "assignment_not_allowed"
        return None

    def assignment_membership(self, project, actor):
        if not self.config.developer_members(project):
            return True
        if self.gitlab is None:
            raise GitLabError("GitLab membership client is unavailable")
        return self.gitlab.project_member_has_role(project, actor, deadline=time.monotonic() + 3)

    def handle_mr(self, payload):
        attrs, project = payload.get("object_attributes"), payload.get("project")
        if payload.get("object_kind") != "merge_request" or not isinstance(attrs, dict) or not isinstance(project, dict):
            return 400, {"status": "rejected", "reason": "invalid_mr_payload"}
        if attrs.get("action") not in ("close", "merge", "reopen"):
            return 200, {"status": "ignored", "reason": "unsupported_mr_action"}
        pid, iid = attrs.get("target_project_id"), attrs.get("iid")
        if (type(pid) is not int or pid < 1 or type(iid) is not int or iid < 1 or project.get("id") != pid):
            return 400, {"status": "rejected", "reason": "invalid_mr_scope"}
        path = project.get("path_with_namespace")
        if (not isinstance(path, str) or not self.config.project_allowed(path, pid)
                or not self.config.assignment_allowed(pid, "MergeRequest", iid)):
            return 200, {"status": "ignored", "reason": "project_not_allowed"}
        if not self.store.request_mr_cleanup(pid, iid):
            return 200, {"status": "ignored", "reason": "mr_not_managed"}
        self.mr_recheck(pid, iid)
        return 200, {"status": "queued", "project_id": pid, "mr_iid": iid}

    def handle_issue(self, payload):
        attrs, project = payload.get("object_attributes"), payload.get("project")
        if payload.get("object_kind") != "issue" or not isinstance(attrs, dict) or not isinstance(project, dict):
            return 400, {"status": "rejected", "reason": "invalid_issue_payload"}
        if attrs.get("action") not in ("close", "reopen"):
            return 200, {"status": "ignored", "reason": "unsupported_issue_action"}
        pid, iid = attrs.get("project_id"), attrs.get("iid")
        if (type(pid) is not int or pid < 1 or type(iid) is not int or iid < 1 or project.get("id") != pid):
            return 400, {"status": "rejected", "reason": "invalid_issue_scope"}
        path = project.get("path_with_namespace")
        if (not isinstance(path, str) or not self.config.project_allowed(path, pid)
                or not self.config.assignment_allowed(pid, "Issue", iid)):
            return 200, {"status": "ignored", "reason": "project_not_allowed"}
        self.issue_recheck(pid, iid)
        return 200, {"status": "queued", "project_id": pid, "issue_iid": iid}

    def _is_self(self, event) -> bool:
        if self.config.bot_user_id is not None and event.author_id == self.config.bot_user_id:
            return True
        return bool(event.author_username) and \
            event.author_username.lower() == self.config.bot_username.lower()

    def _ignore(self, delivery_uuid: str | None, note_id: int | None,
                project_path: str | None, reason: str) -> tuple[int, dict[str, Any]]:
        LOGGER.debug("ignored note %s: %s", note_id, reason)
        try:
            self.store.record_ignored(delivery_uuid=delivery_uuid, note_id=note_id,
                                      project_path=project_path, reason=reason)
        except Exception:  # pragma: no cover - observability must not fail a request
            LOGGER.exception("failed to record ignored event")
        body: dict[str, Any] = {"status": "ignored", "reason": reason}
        if note_id is not None:
            body["note_id"] = note_id
        return 200, body
