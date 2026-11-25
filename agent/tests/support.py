"""Shared helpers for the agent test-suite.

All payloads here are synthetic. No real project, note, user or token is
involved, and no request ever leaves the process.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from real_agent.config import Config
from real_agent.store import Store

DISCUSSION_A = "a" * 40
DISCUSSION_B = "b" * 40


def make_config(**overrides: Any) -> Config:
    values: dict[str, Any] = {
        "webhook_secret": "test-secret",
        "gitlab_base_url": "https://gitlab.example.invalid",
        "gitlab_token": "test-token",
        "bot_username": "real-agent",
        "bot_user_id": 4242,
        "allowed_projects": ("thu-real/RMC",),
        "allowed_author_ids": frozenset({7}),  # alice, the default author below
        "allowed_sources": ("192.168.9.74/32", "127.0.0.1/32"),
        "max_attempts": 3,
        "poll_interval": 0.05,
    }
    values.update(overrides)
    return Config(**values).compile_networks()


def make_store(tmpdir: str | None = None) -> Store:
    directory = tmpdir or tempfile.mkdtemp(prefix="real-agent-test-")
    return Store(str(Path(directory) / "agent.sqlite3"))


def note_payload(
    *,
    note_id: int = 1001,
    project_id: int = 98,
    project_path: str = "thu-real/RMC",
    noteable_type: str = "MergeRequest",
    iid: int = 893,
    discussion_id: str = DISCUSSION_A,
    author_id: int = 7,
    author_username: str = "alice",
    body: str = "@real-agent please review this",
    note_type: str | None = None,
    system: bool = False,
    action: str = "create",
    event_type: str = "note",
) -> dict[str, Any]:
    """A note payload shaped exactly like GitLab 16.11.10 note_events."""
    noteable_id = 5000 if noteable_type == "MergeRequest" else 6000
    payload: dict[str, Any] = {
        "object_kind": "note",
        "event_type": event_type,
        "user": {"id": author_id, "username": author_username, "name": "Test User"},
        "project_id": project_id,
        "project": {
            "id": project_id,
            "path_with_namespace": project_path,
            "web_url": f"https://gitlab.example.invalid/{project_path}",
            "name": project_path.rsplit("/", 1)[-1],
            "default_branch": "develop",
        },
        "object_attributes": {
            "id": note_id,
            "note": body,
            "noteable_type": noteable_type,
            "noteable_id": noteable_id,
            "author_id": author_id,
            "project_id": project_id,
            "discussion_id": discussion_id,
            "type": note_type,
            "system": system,
            "action": action,
            "created_at": "2026-11-13 10:00:00 UTC",
            "updated_at": "2026-11-13 10:00:00 UTC",
            "url": f"https://gitlab.example.invalid/{project_path}/-/notes/{note_id}",
        },
        "repository": {"name": "RMC", "url": "git@example:rmc.git"},
    }
    if noteable_type == "MergeRequest":
        payload["merge_request"] = {
            "id": noteable_id,
            "iid": iid,
            "title": "Synthetic MR",
            "state": "opened",
            "source_branch": "feature",
            "target_branch": "develop",
            "author_id": author_id,
        }
    else:
        payload["issue"] = {
            "id": noteable_id,
            "iid": iid,
            "title": "Synthetic issue",
            "state": "opened",
            "author_id": author_id,
        }
    return payload


def headers(token: str = "test-secret", event: str = "Note Hook",
            delivery: str = "11111111-2222-3333-4444-555555555555") -> dict[str, str]:
    return {
        "X-Gitlab-Event": event,
        "X-Gitlab-Token": token,
        "X-Gitlab-Webhook-UUID": delivery,
        "Content-Type": "application/json",
    }


def encoded(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload).encode("utf-8")
