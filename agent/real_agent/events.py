"""Normalisation of GitLab ``note_events`` payloads.

The shape mirrored here was verified against GitLab 16.11.10 source and live
data (``docs/agent-readiness-audit.md`` §9.3.1). Anything absent from that
payload is treated as absent here as well — in particular there is no review id
and no batch identifier, which is exactly why the service works per comment.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping

SUPPORTED_NOTEABLE_TYPES = ("MergeRequest", "Issue")
PANEL_FOLLOWUP_MARKER = re.compile(
    r"\n\n<!-- (?:real-agent-followup:[1-9][0-9]*|real-agent-thread-reply:[0-9a-f]{40})"
    r":[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12} -->\Z"
)


class PayloadError(ValueError):
    """The payload is a note event but not one this service can use."""


@dataclass(frozen=True)
class NoteEvent:
    """One GitLab note, reduced to the fields the service actually needs."""

    project_id: int
    project_path: str
    note_id: int
    noteable_type: str
    noteable_iid: int
    discussion_id: str
    author_id: int
    author_username: str
    body: str
    note_type: str | None
    system: bool
    action: str
    event_type: str
    created_at: str
    delivery_uuid: str | None = None

    @property
    def session_key(self) -> str:
        """A discussion has its own turns on the shared issue/MR workspace."""
        return f"{self.workspace_key}:{self.discussion_id}"

    @property
    def workspace_key(self) -> str:
        return f"{self.project_id}:{self.noteable_type}:{self.noteable_iid}"

    @property
    def is_review_comment(self) -> bool:
        return self.note_type in ("DiffNote", "DiscussionNote", "LegacyDiffNote")


def _require_int(container: Mapping[str, Any], key: str, where: str) -> int:
    value = container.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise PayloadError(f"{where}.{key} must be an integer")
    return value


def _optional_str(container: Mapping[str, Any], key: str) -> str | None:
    value = container.get(key)
    return value if isinstance(value, str) and value else None


def parse_note_event(payload: Mapping[str, Any], delivery_uuid: str | None = None) -> NoteEvent:
    """Build a :class:`NoteEvent` from a GitLab note payload.

    Raises :class:`PayloadError` when the payload is a note we cannot act on.
    """
    if not isinstance(payload, Mapping):
        raise PayloadError("payload must be a JSON object")

    object_kind = payload.get("object_kind")
    if object_kind != "note":
        raise PayloadError(f"unsupported object_kind: {object_kind!r}")

    attributes = payload.get("object_attributes")
    if not isinstance(attributes, Mapping):
        raise PayloadError("object_attributes missing")

    noteable_type = attributes.get("noteable_type")
    if noteable_type not in SUPPORTED_NOTEABLE_TYPES:
        raise PayloadError(f"unsupported noteable_type: {noteable_type!r}")

    # noteable_id is the database id; the API needs the per-project iid, which
    # lives on the noteable sub-object.
    sub_key = "merge_request" if noteable_type == "MergeRequest" else "issue"
    sub_object = payload.get(sub_key)
    if not isinstance(sub_object, Mapping):
        raise PayloadError(f"{sub_key} object missing")
    iid = _require_int(sub_object, "iid", sub_key)

    discussion_id = attributes.get("discussion_id")
    if not isinstance(discussion_id, str) or not discussion_id:
        raise PayloadError("discussion_id missing")

    project = payload.get("project")
    if not isinstance(project, Mapping):
        raise PayloadError("project object missing")
    project_path = project.get("path_with_namespace")
    if not isinstance(project_path, str) or not project_path:
        raise PayloadError("project.path_with_namespace missing")

    user = payload.get("user")
    author_username = user.get("username") if isinstance(user, Mapping) else None
    if not isinstance(author_username, str):
        author_username = ""

    body = attributes.get("note")
    if not isinstance(body, str):
        body = ""

    note_type = attributes.get("type")
    note_type = note_type if isinstance(note_type, str) and note_type else None

    return NoteEvent(
        project_id=_require_int(payload, "project_id", "payload"),
        project_path=project_path,
        note_id=_require_int(attributes, "id", "object_attributes"),
        noteable_type=noteable_type,
        noteable_iid=iid,
        discussion_id=discussion_id,
        author_id=_require_int(attributes, "author_id", "object_attributes"),
        author_username=author_username,
        body=PANEL_FOLLOWUP_MARKER.sub("", body) if noteable_type == "MergeRequest" else body,
        note_type=note_type,
        system=bool(attributes.get("system", False)),
        action=str(attributes.get("action") or "create"),
        event_type=str(payload.get("event_type") or "note"),
        created_at=str(attributes.get("created_at") or ""),
        delivery_uuid=delivery_uuid,
    )


def quick_note_id(payload: Mapping[str, Any]) -> int | None:
    """Best-effort note id for logging a rejected payload."""
    attributes = payload.get("object_attributes") if isinstance(payload, Mapping) else None
    if isinstance(attributes, Mapping) and isinstance(attributes.get("id"), int):
        return attributes["id"]
    return None
