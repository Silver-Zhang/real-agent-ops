"""SQLite persistence.

Everything the service knows lives in one file. The important property is that
a webhook is only acknowledged *after* the assignment is committed here, so a
crash between "received" and "answered" cannot lose work.

Tasks enter as queued, are claimed for execution and enter sending before a
live reply. A confirmed receipt commits the intended terminal state (including
failure notices) and its reply ID together. An uncertain POST is parked for
discussion readback. Historical unmarked sends remain available for review.
"""

from __future__ import annotations

import json
import logging
from contextlib import closing
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from .progress_stream import activity_fields, public_context_usage, public_message, public_route

SCHEMA_VERSION = 9
HUB_NOTE_ID_BASE = 500_000_000_000_000

STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_PAUSED = "paused"
STATE_SENDING = "sending"
STATE_REPLIED = "replied"
STATE_SIMULATED = "simulated"
STATE_FAILED = "failed"
STATE_NEEDS_REVIEW = "needs_review"
STATE_CANCELED = "canceled"

ACTIVE_STATES = (STATE_QUEUED, STATE_RUNNING, STATE_SENDING, STATE_PAUSED)
MR_CLEANUP_COMPLETE = 2
PROGRESS_EVENT_LIMIT = 24
PROGRESS_MESSAGE_LIMIT = 24
PROGRESS_TASK_LIMIT = 20
PROGRESS_STAGES = frozenset({
    "checking_mr", "checking_issue", "selecting_route", "preparing_worker", "running_agent",
    "waiting_compute", "running_compute", "waiting_retry", "agent_update", "agent_message",
    "execution_route", "context_usage",
})
LOGGER = logging.getLogger(__name__)

PUBLIC_ADMISSION_FAILURES = {
    "baseline_unavailable": "baseline_unavailable",
    "baseline_unverified": "baseline_unavailable",
    "preflight_timeout": "preflight_timeout",
    "developer_access_required": "developer_access_required",
    "source_access": "source_access",
    "task_route_unavailable": "task_route_unavailable",
    "baseline_changed": "workspace_conflict",
    "workspace_changed": "workspace_conflict",
    "workspace_predecessor_mismatch": "workspace_conflict",
    "unknown_workspace_ancestry": "workspace_conflict",
}

RETRYABLE_TASK_SQL = f"""t.state='failed' AND t.mode='live' AND t.workspace_retired=0
    AND t.context_expired_at IS NULL AND t.materials_expired_at IS NULL
    AND t.send_target IS NULL AND t.send_rejected=0 AND t.attempts>0
    AND json_extract(t.result_json, '$.preflight_failure') IN ('baseline_unavailable','preflight_timeout')
    AND NOT EXISTS (SELECT 1 FROM task_retries r WHERE r.note_id=t.note_id AND r.previous_attempts=t.attempts)
    AND NOT EXISTS (SELECT 1 FROM workspace_cleanup c WHERE c.workspace_key=t.workspace_key AND c.retiring<>{MR_CLEANUP_COMPLETE})
    AND NOT EXISTS (SELECT 1 FROM tasks newer WHERE newer.session_key=t.session_key AND newer.note_id>t.note_id)"""

# Retire source, report text and conversation while keeping the receipts needed
# after cleanup. json_patch drops the absent fields instead of retaining nulls.
RETIRED_REVIEW_SQL = "workspace_retired=1 AND json_type(result_json,'$.review_delivery')='object'"
RETAINED_RESULT_SQL = """NULLIF(json_patch('{}',json_object(
    'kept_results',json_extract(result_json,'$.kept_results'),
    'publication',json_extract(result_json,'$.publication'),
    'task_route',CASE WHEN json_type(result_json,'$.task_route.executed')='true'
                      THEN json_extract(result_json,'$.task_route') END,
    'review_receipts',coalesce(json_extract(result_json,'$.review_delivery.receipts'),
                               json_extract(result_json,'$.review_receipts')))),'{}')"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class Task:
    note_id: int
    project_id: int
    project_path: str
    noteable_type: str
    noteable_iid: int
    discussion_id: str
    author_id: int
    author_username: str
    note_type: str | None
    body: str
    state: str
    attempts: int
    session_key: str
    workspace_key: str
    created_at: str
    updated_at: str
    reply_body: str | None = None
    reply_note_id: int | None = None
    last_error: str | None = None
    delivery_uuid: str | None = None
    mode: str = "live"
    result_json: str | None = None
    send_target: str | None = None
    send_rejected: bool = False
    # Set only on the claim returned to the worker. The persisted attempt count
    # is sufficient to derive this again after another restart.
    attempt_limit_reached: bool = False
    manual_retry_of: int | None = None

    @property
    def api_noteable(self) -> str:
        return "merge_requests" if self.noteable_type == "MergeRequest" else "issues"


@dataclass(frozen=True)
class SessionRecord:
    session_key: str
    project_id: int
    noteable_type: str
    noteable_iid: int
    executor_session_id: str | None
    turns: int


@dataclass(frozen=True)
class WorkspaceRecord:
    """One logical workspace: a checkout reused by every task of an MR (R12)."""

    workspace_key: str
    project_id: int
    noteable_type: str
    noteable_iid: int
    path: str | None
    commit_sha: str | None
    repo_path: str | None = None
    branch: str | None = None
    source_branch: str | None = None
    base_sha: str | None = None
    state: str = "unknown"
    dirty: bool | None = None
    last_synced_at: str | None = None
    last_error: str | None = None
    created_at: str = ""
    updated_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "workspace_key": self.workspace_key,
            "project_id": self.project_id,
            "noteable_type": self.noteable_type,
            "noteable_iid": self.noteable_iid,
            "path": self.path,
            "repo_path": self.repo_path,
            "branch": self.branch,
            "source_branch": self.source_branch,
            "base_sha": self.base_sha,
            "commit_sha": self.commit_sha,
            "state": self.state,
            "dirty": self.dirty,
            "last_synced_at": self.last_synced_at,
            "last_error": self.last_error,
            "updated_at": self.updated_at,
        }


#: Marker for "leave this column alone" in :meth:`Store.upsert_workspace`.
#: ``None`` is a real value there (it clears the column), so a sentinel is the
#: only way to distinguish the two without defaulting to magic strings.
_UNSET: Any = object()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    note_id          INTEGER PRIMARY KEY,
    project_id       INTEGER NOT NULL,
    project_path     TEXT    NOT NULL,
    noteable_type    TEXT    NOT NULL,
    noteable_iid     INTEGER NOT NULL,
    discussion_id    TEXT    NOT NULL,
    author_id        INTEGER NOT NULL,
    author_username  TEXT    NOT NULL,
    note_type        TEXT,
    body             TEXT    NOT NULL,
    state            TEXT    NOT NULL,
    attempts         INTEGER NOT NULL DEFAULT 0,
    mode             TEXT    NOT NULL DEFAULT 'live',
    session_key      TEXT    NOT NULL,
    workspace_key    TEXT    NOT NULL,
    reply_body       TEXT,
    reply_note_id    INTEGER,
    send_target      TEXT,
    send_rejected    INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    result_json      TEXT,
    delivery_uuid    TEXT,
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL,
    started_at       TEXT,
    finished_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks (state, note_id);
CREATE INDEX IF NOT EXISTS idx_tasks_workspace ON tasks (workspace_key, state);
CREATE INDEX IF NOT EXISTS idx_tasks_history ON tasks (project_id, noteable_type, noteable_iid, finished_at DESC);

CREATE TABLE IF NOT EXISTS hub_conversations (
    id INTEGER PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    project_id INTEGER NOT NULL,
    contact TEXT NOT NULL,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_hub_conversations_owner ON hub_conversations (owner_id, updated_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS hub_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id INTEGER NOT NULL,
    request_id TEXT NOT NULL,
    conversation_id INTEGER NOT NULL REFERENCES hub_conversations(id),
    request_sha256 TEXT NOT NULL,
    grants TEXT NOT NULL DEFAULT '[]',
    grants_explicit INTEGER NOT NULL DEFAULT 0,
    attachments TEXT NOT NULL DEFAULT '[]',
    issue_receipt TEXT,
    UNIQUE (owner_id, request_id)
);

CREATE TABLE IF NOT EXISTS task_progress (
    note_id INTEGER PRIMARY KEY REFERENCES tasks(note_id) ON DELETE CASCADE,
    events TEXT NOT NULL,
    messages TEXT,
    execution_route TEXT,
    context_usage TEXT
);

CREATE TABLE IF NOT EXISTS task_stops (
    note_id INTEGER PRIMARY KEY REFERENCES tasks(note_id) ON DELETE CASCADE,
    actor_id INTEGER NOT NULL,
    requested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_pauses (
    note_id INTEGER PRIMARY KEY REFERENCES tasks(note_id) ON DELETE CASCADE,
    actor_id INTEGER NOT NULL,
    requested_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_retries (
    note_id INTEGER NOT NULL REFERENCES tasks(note_id) ON DELETE CASCADE,
    actor_id INTEGER NOT NULL,
    requested_at TEXT NOT NULL,
    previous_attempts INTEGER NOT NULL,
    previous_reply_note_id INTEGER,
    failure TEXT NOT NULL,
    PRIMARY KEY (note_id, previous_attempts)
);

CREATE TABLE IF NOT EXISTS workspace_cleanup (
    workspace_key TEXT PRIMARY KEY,
    retiring INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS sessions (
    session_key         TEXT PRIMARY KEY,
    project_id          INTEGER NOT NULL,
    noteable_type       TEXT    NOT NULL,
    noteable_iid        INTEGER NOT NULL,
    executor_session_id TEXT,
    turns               INTEGER NOT NULL DEFAULT 0,
    created_at          TEXT    NOT NULL,
    updated_at          TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS workspaces (
    workspace_key TEXT PRIMARY KEY,
    project_id    INTEGER NOT NULL,
    noteable_type TEXT    NOT NULL,
    noteable_iid  INTEGER NOT NULL,
    path          TEXT,
    commit_sha    TEXT,
    repo_path     TEXT,
    branch        TEXT,
    source_branch TEXT,
    base_sha      TEXT,
    state         TEXT    NOT NULL DEFAULT 'unknown',
    dirty         INTEGER,
    last_synced_at TEXT,
    last_error    TEXT,
    created_at    TEXT    NOT NULL,
    updated_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS ignored_events (
    delivery_uuid TEXT PRIMARY KEY,
    note_id       INTEGER,
    project_path  TEXT,
    reason        TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    """Thin SQLite wrapper. One connection per call keeps it thread-safe."""

    def __init__(self, path: str):
        self.path = path
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._init_schema()

    # -- plumbing ---------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(_SCHEMA)
            self._migrate(conn)
            conn.execute(
                "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            conn.execute(
                "UPDATE meta SET value = ? WHERE key = 'schema_version'",
                (str(SCHEMA_VERSION),),
            )

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """Bring a database created by an older build up to the current schema."""
        hub_columns = {row["name"] for row in conn.execute("PRAGMA table_info(hub_requests)")}
        for name in ("grants", "attachments"):
            if name not in hub_columns:
                conn.execute(f"ALTER TABLE hub_requests ADD COLUMN {name} TEXT NOT NULL DEFAULT '[]'")
        if "issue_receipt" not in hub_columns:
            conn.execute("ALTER TABLE hub_requests ADD COLUMN issue_receipt TEXT")
        if "grants_explicit" not in hub_columns:
            conn.execute("ALTER TABLE hub_requests ADD COLUMN grants_explicit INTEGER NOT NULL DEFAULT 0")
        # Preview releases did not distinguish inferred grants from explicit consent.
        conn.execute("UPDATE hub_requests SET grants='[]' WHERE grants_explicit=0 AND grants<>'[]'")
        progress_columns = {row["name"] for row in conn.execute("PRAGMA table_info(task_progress)")}
        for name in ("execution_route", "context_usage"):
            if name not in progress_columns:
                conn.execute(f"ALTER TABLE task_progress ADD COLUMN {name} TEXT")
        if "messages" not in progress_columns:
            conn.executescript("""BEGIN IMMEDIATE;
                ALTER TABLE task_progress ADD COLUMN messages TEXT;
                UPDATE task_progress SET
                    messages=(SELECT json_group_array(json(value)) FROM json_each(events)
                              WHERE json_extract(value,'$.stage')='agent_message'),
                    events=(SELECT json_group_array(json(value)) FROM json_each(events)
                            WHERE json_extract(value,'$.stage') IS NOT 'agent_message');
                COMMIT;
            """)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
        if "mode" not in columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN mode TEXT NOT NULL DEFAULT 'live'")
        if "result_json" not in columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN result_json TEXT")

        if "send_target" not in columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN send_target TEXT")

        if "send_rejected" not in columns:
            conn.execute("ALTER TABLE tasks ADD COLUMN send_rejected INTEGER NOT NULL DEFAULT 0")

        for column, ddl in (("materials_expired_at", "TEXT"), ("context_expired_at", "TEXT"),
                            ("workspace_retired", "INTEGER NOT NULL DEFAULT 0")):
            if column not in columns:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} {ddl}")

        # Pending tasks from an older release must not resume an MR-wide session.
        conn.execute("""UPDATE tasks SET session_key = workspace_key || ':' || discussion_id
                        WHERE session_key = workspace_key AND state IN ('queued','running','sending','paused')""")

        # Schema 4 widened ``workspaces`` from "a path and a sha" to a record
        # that can survive a restart and be reasoned about by operators.
        ws_columns = {row["name"] for row in conn.execute("PRAGMA table_info(workspaces)")}
        for column, ddl in (
            ("repo_path", "TEXT"),
            ("branch", "TEXT"),
            ("source_branch", "TEXT"),
            ("base_sha", "TEXT"),
            ("state", "TEXT NOT NULL DEFAULT 'unknown'"),
            ("dirty", "INTEGER"),
            ("last_synced_at", "TEXT"),
            ("last_error", "TEXT"),
        ):
            if column not in ws_columns:
                conn.execute(f"ALTER TABLE workspaces ADD COLUMN {column} {ddl}")

    # -- ingestion --------------------------------------------------------

    def request_mr_cleanup(self, project_id: int, iid: int) -> bool:
        key = f"{project_id}:MergeRequest:{iid}"
        conn = self._connect()
        try:
            conn.execute("""INSERT OR IGNORE INTO workspace_cleanup (workspace_key, retiring)
                            SELECT ?, -1 WHERE EXISTS (SELECT 1 FROM tasks WHERE workspace_key=?)""", (key, key))
            return conn.execute("SELECT 1 FROM workspace_cleanup WHERE workspace_key=?", (key,)).fetchone() is not None
        finally:
            conn.close()

    def mr_cleanup_pending(self, key: str) -> bool:
        conn = self._connect()
        try:
            return conn.execute("SELECT 1 FROM workspace_cleanup WHERE workspace_key=? AND retiring<>?",
                                (key, MR_CLEANUP_COMPLETE)).fetchone() is not None
        finally:
            conn.close()

    def detach_missing_workspace(self, key: str, note_id: int) -> bool:
        """Reset lineage after confirmed local source loss."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if (not conn.execute("SELECT 1 FROM tasks WHERE note_id=? AND workspace_key=? AND state='running'",
                                 (note_id, key)).fetchone()
                    or conn.execute("SELECT 1 FROM workspace_cleanup WHERE workspace_key=?", (key,)).fetchone()
                    or conn.execute("""SELECT 1 FROM tasks WHERE workspace_key=? AND note_id<>?
                                      AND state IN ('running','sending')""",
                                    (key, note_id)).fetchone()):
                return False
            conn.execute("""UPDATE tasks SET workspace_retired=1 WHERE workspace_key=? AND note_id<>?
                            AND state IN ('replied','simulated','failed','needs_review','canceled')""", (key, note_id))
            conn.execute("DELETE FROM sessions WHERE session_key=? OR session_key IN "
                         "(SELECT session_key FROM tasks WHERE workspace_key=?)", (key, key))
            conn.commit()
            return True
        finally:
            conn.close()

    def enqueue(
        self,
        *,
        note_id: int,
        project_id: int,
        project_path: str,
        noteable_type: str,
        noteable_iid: int,
        discussion_id: str,
        author_id: int,
        author_username: str,
        note_type: str | None,
        body: str,
        session_key: str,
        workspace_key: str,
        delivery_uuid: str | None,
        mode: str = "live",
    ) -> bool:
        """Persist one assignment. Returns False when it was already known."""
        now = utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            inserted = self.insert_queued(conn, note_id, project_id, project_path, noteable_type, noteable_iid,
                                          discussion_id, author_id, author_username, note_type, body,
                                          mode, session_key, workspace_key, delivery_uuid, now)
            conn.execute("COMMIT")
            return inserted
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def insert_queued(conn, note_id, project_id, project_path, noteable_type, noteable_iid,
                      discussion_id, author_id, author_username, note_type, body,
                      mode, session_key, workspace_key, delivery_uuid, now):
        return conn.execute(
            """INSERT OR IGNORE INTO tasks (
                   note_id, project_id, project_path, noteable_type, noteable_iid,
                   discussion_id, author_id, author_username, note_type, body,
                   state, attempts, mode, session_key, workspace_key, delivery_uuid,
                   created_at, updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?)""",
            (note_id, project_id, project_path, noteable_type, noteable_iid, discussion_id,
             author_id, author_username, note_type, body, STATE_QUEUED, mode, session_key,
             workspace_key, delivery_uuid, now, now),
        ).rowcount == 1

    def record_ignored(self, *, delivery_uuid: str | None, note_id: int | None,
                       project_path: str | None, reason: str) -> None:
        """Observability only; never blocks the webhook response."""
        key = delivery_uuid or f"noid-{note_id or 'unknown'}-{utc_now()}"
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO ignored_events "
                "(delivery_uuid, note_id, project_path, reason, created_at) "
                "VALUES (?,?,?,?,?)",
                (key, note_id, project_path, reason, utc_now()),
            )
        finally:
            conn.close()

    # -- queue ------------------------------------------------------------

    def claim_next(self, max_attempts: int, project_id: int | None = None, *, allow_prepared_delivery=True) -> Task | None:
        """Claim the oldest task for execution or, once exhausted, failure delivery."""
        conn = self._connect()
        try:
            while True:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT t.*, (SELECT max(r.previous_attempts) FROM task_retries r WHERE r.note_id=t.note_id) "
                    "AS previous_attempts FROM tasks t "
                    "WHERE state = ? AND (? IS NULL OR t.project_id=?) "
                    "AND coalesce(json_extract(t.result_json,'$.issue_publication_retry_at'),0)<=unixepoch() "
                    "AND (? OR json_type(t.result_json,'$.issue_publication_retry_at') IS NULL) "
                    "AND (? OR t.mode<>'live' OR t.send_target IS NULL) AND NOT EXISTS (SELECT 1 FROM workspace_cleanup c "
                    "WHERE c.workspace_key=t.workspace_key AND c.retiring<>?) AND NOT EXISTS (SELECT 1 FROM tasks busy "
                    "WHERE busy.workspace_key = t.workspace_key AND "
                    "(busy.state IN ('running','sending') "
                    "OR (busy.state='paused' AND (busy.started_at IS NOT NULL "
                    "OR (t.send_target IS NULL AND busy.note_id<t.note_id))) "
                    "OR (busy.state='queued' AND busy.note_id < t.note_id AND "
                    "json_type(busy.result_json,'$.issue_publication_retry_at') IS NOT NULL) "
                    "OR (busy.state='queued' AND busy.send_target IS NOT NULL AND t.send_target IS NULL))) "
                    "ORDER BY note_id LIMIT 1",
                    (STATE_QUEUED, project_id, project_id, allow_prepared_delivery, allow_prepared_delivery, MR_CLEANUP_COMPLETE),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                prepared = row["mode"] == "live" and row["send_target"] is not None
                previous_attempts = row["previous_attempts"]
                attempt_limit = max_attempts if previous_attempts is None else previous_attempts + 1
                publishing = "issue_publication_retry_at" in json.loads(row["result_json"] or "{}")
                recovered_hub = row["noteable_type"] == "Hub" and row["last_error"] == "recovered after restart"
                resuming = prepared or publishing or recovered_hub
                exhausted = not resuming and row["attempts"] >= attempt_limit
                now = utc_now()
                updated = conn.execute(
                    "UPDATE tasks SET state = ?, attempts = attempts + ?, "
                    "started_at = ?, updated_at = ? WHERE note_id = ? AND state = ?",
                    (STATE_SENDING if prepared else STATE_RUNNING, int(not (exhausted or resuming)),
                     row["started_at"] if exhausted or resuming else now,
                     now, row["note_id"], STATE_QUEUED),
                )
                if updated.rowcount != 1:  # pragma: no cover - single worker
                    conn.execute("ROLLBACK")
                    continue
                fresh = conn.execute(
                    "SELECT * FROM tasks WHERE note_id = ?", (row["note_id"],)
                ).fetchone()
                conn.execute("COMMIT")
                return _task_from_row(fresh, attempt_limit_reached=exhausted, manual_retry_of=previous_attempts)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.OperationalError:  # pragma: no cover
                pass
            raise
        finally:
            conn.close()

    def record_kept_results(self, workspace, note_id, paths):
        conn = self._connect()
        try:
            conn.execute("UPDATE tasks SET result_json=json_set(coalesce(result_json,'{}'), "
                         "'$.kept_results',json(?)) WHERE note_id=? AND workspace_key=?",
                         (json.dumps(paths), note_id, workspace))
        finally:
            conn.close()

    def request_stop(self, project_id, iid, note_id, actor_id, *, running_allowed, noteable_type="MergeRequest"):
        """Serialize a user stop with queue claims and the first delivery write."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT state, s.requested_at, json_type(t.result_json,'$.issue_publication_retry_at') AS publishing FROM tasks t LEFT JOIN task_stops s USING (note_id)
                   WHERE note_id=? AND project_id=? AND noteable_iid=? AND noteable_type=? AND mode='live'""",
                (note_id, project_id, iid, noteable_type),
            ).fetchone()
            if row is None:
                return "not_found"
            state = row["state"]
            if row["publishing"]:
                return "cannot_stop"
            if state == STATE_CANCELED and row["requested_at"]:
                return "canceled"
            if state == STATE_RUNNING and row["requested_at"]:
                return "stopping"
            if state not in (STATE_QUEUED, STATE_PAUSED) and (state != STATE_RUNNING or not running_allowed):
                return "cannot_stop"
            now = utc_now()
            conn.execute("INSERT INTO task_stops VALUES (?, ?, ?)", (note_id, actor_id, now))
            conn.execute("DELETE FROM task_pauses WHERE note_id=?", (note_id,))
            if state != STATE_RUNNING:
                conn.execute("UPDATE tasks SET state=?, updated_at=?, finished_at=? WHERE note_id=?",
                             (STATE_CANCELED, now, now, note_id))
            conn.execute("COMMIT")
        return "stopping" if state == STATE_RUNNING else "canceled"

    def request_pause(self, project_id, iid, note_id, actor_id, *, running_allowed, noteable_type="MergeRequest"):
        """Record an intent; park queued work now and running work at a checkpoint."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT t.state, p.requested_at, s.note_id AS stopped,
                          json_type(t.result_json,'$.issue_publication_retry_at') AS publishing
                   FROM tasks t LEFT JOIN task_pauses p USING (note_id) LEFT JOIN task_stops s USING (note_id)
                   WHERE t.note_id=? AND t.project_id=? AND t.noteable_iid=?
                     AND t.noteable_type=? AND t.mode='live'""",
                (note_id, project_id, iid, noteable_type),
            ).fetchone()
            if row is None:
                return "not_found"
            state = row["state"]
            if row["publishing"]:
                return "cannot_pause"
            if state == STATE_PAUSED:
                return STATE_PAUSED
            if row["stopped"] or (state != STATE_QUEUED and (state != STATE_RUNNING or not running_allowed)):
                return "cannot_pause"
            if row["requested_at"]:
                return "pausing"
            now = utc_now()
            conn.execute("INSERT INTO task_pauses VALUES (?, ?, ?)", (note_id, actor_id, now))
            conn.execute("UPDATE tasks SET state=?, updated_at=? WHERE note_id=?",
                         (STATE_PAUSED if state == STATE_QUEUED else STATE_RUNNING, now, note_id))
            conn.execute("COMMIT")
        return STATE_PAUSED if state == STATE_QUEUED else "pausing"

    def resume_paused(self, project_id, iid, note_id, *, noteable_type="MergeRequest"):
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT state, workspace_key FROM tasks WHERE note_id=? AND project_id=?
                     AND noteable_iid=? AND noteable_type=? AND mode='live'""",
                (note_id, project_id, iid, noteable_type),
            ).fetchone()
            if row is None:
                return "not_found"
            if row["state"] != STATE_PAUSED or conn.execute(
                "SELECT 1 FROM workspace_cleanup WHERE workspace_key=? AND retiring<>?",
                (row["workspace_key"], MR_CLEANUP_COMPLETE),
            ).fetchone():
                return "cannot_resume"
            conn.execute("DELETE FROM task_pauses WHERE note_id=?", (note_id,))
            conn.execute("UPDATE tasks SET state=?, updated_at=? WHERE note_id=?",
                         (STATE_QUEUED, utc_now(), note_id))
            conn.execute("COMMIT")
        return STATE_QUEUED

    def retry_failed(self, project_id, iid, note_id, actor_id, expected_attempt, *, noteable_type="MergeRequest"):
        """Requeue a specific failure that occurred before Worker admission."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"""SELECT t.attempts, t.reply_note_id, json_extract(t.result_json,'$.preflight_failure') AS failure,
                           ({RETRYABLE_TASK_SQL}) AS eligible
                    FROM tasks t WHERE t.note_id=? AND t.project_id=? AND t.noteable_iid=?
                         AND t.noteable_type=? AND t.mode='live'""",
                (note_id, project_id, iid, noteable_type),
            ).fetchone()
            if row is None:
                return "not_found"
            if not row["eligible"] or row["attempts"] != expected_attempt:
                return "cannot_retry"
            now = utc_now()
            conn.execute("INSERT INTO task_retries VALUES (?, ?, ?, ?, ?, ?)",
                         (note_id, actor_id, now, row["attempts"], row["reply_note_id"], row["failure"]))
            conn.execute(
                """UPDATE tasks SET state=?, reply_body=NULL, reply_note_id=NULL, result_json=NULL,
                                     finished_at=NULL, last_error=NULL, updated_at=? WHERE note_id=?""",
                (STATE_QUEUED, now, note_id),
            )
            conn.commit()
        return STATE_QUEUED

    def pause_requested(self, note_id):
        with closing(self._connect()) as conn:
            return conn.execute("SELECT 1 FROM task_pauses WHERE note_id=?", (note_id,)).fetchone() is not None

    def finish_pause_before_execution(self, note_id):
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            stopped = conn.execute("SELECT 1 FROM task_stops WHERE note_id=?", (note_id,)).fetchone()
            now = utc_now()
            conn.execute(
                """UPDATE tasks SET state=?, started_at=NULL, attempts=attempts-1,
                                    updated_at=?, finished_at=?, last_error=?
                   WHERE note_id=? AND state=?""",
                (STATE_CANCELED if stopped else STATE_PAUSED, now, now if stopped else None,
                 "stopped by user" if stopped else None, note_id, STATE_RUNNING),
            )
            conn.execute("COMMIT")

    def hold_if_interrupted(self, note_id, error, result_json=None):
        """Park ambiguous execution if a pause or stop was accepted."""
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            parked = self._hold_interrupted(conn, note_id, error, result_json)
            conn.commit()
            return parked

    @staticmethod
    def _hold_interrupted(conn, note_id, error, result_json):
        now = utc_now()
        parked = conn.execute(
            """UPDATE tasks SET state=?, last_error=?, updated_at=?, finished_at=?,
                                reply_body=NULL, send_target=NULL, result_json=coalesce(?,result_json)
               WHERE note_id=? AND state=?
                 AND (EXISTS (SELECT 1 FROM task_pauses p WHERE p.note_id=tasks.note_id)
                      OR EXISTS (SELECT 1 FROM task_stops s WHERE s.note_id=tasks.note_id))""",
            (STATE_NEEDS_REVIEW, error[:2000], now, now, result_json, note_id, STATE_RUNNING),
        ).rowcount == 1
        if parked:
            conn.execute("DELETE FROM task_pauses WHERE note_id=?", (note_id,))
        return parked

    def finish_stopped(self, note_id, result_json=None, *, review=False):
        """Settle a stopped run after execution has returned and released its slot."""
        now = utc_now()
        with closing(self._connect()) as conn:
            return conn.execute(
                """UPDATE tasks SET state=?, last_error=?, updated_at=?, finished_at=?,
                   result_json=coalesce(?,result_json) WHERE note_id=? AND state=?
                   AND EXISTS (SELECT 1 FROM task_stops s WHERE s.note_id=tasks.note_id)""",
                (STATE_NEEDS_REVIEW if review else STATE_CANCELED,
                 "stop outcome requires review" if review else "stopped by user",
                 now, now, result_json, note_id, STATE_RUNNING),
            ).rowcount == 1

    def stop_requested(self, note_id):
        with closing(self._connect()) as conn:
            return conn.execute("SELECT 1 FROM task_stops WHERE note_id=?", (note_id,)).fetchone() is not None

    def issue_publication_checkpoint(self, note_id, *, defer=False):
        """Keep one live delivery claim for the frozen plan across broker and consumer restarts."""
        with closing(self._connect()) as db:
            db.execute("""UPDATE tasks SET result_json=json_set(coalesce(result_json,'{}'),
                          '$.issue_publication_retry_at',unixepoch()+?),state=CASE WHEN ? THEN 'queued' ELSE state END,
                          updated_at=? WHERE note_id=? AND noteable_type IN ('Issue','Hub') AND mode='live'
                          AND state IN ('queued','running') AND send_target IS NULL""",
                       (30 if defer else 0, defer, utc_now(), note_id))

    def hub_request(self, note_id, actor_id):
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT grants,attachments,issue_receipt FROM hub_requests WHERE id=? AND owner_id=?",
                               (note_id - HUB_NOTE_ID_BASE, actor_id)).fetchone()
        return {key: json.loads(row[key]) if row[key] is not None else None for key in row.keys()} if row else None

    def record_publication(self, note_id, receipt):
        """Reconcile a remote write without changing delivery state or reply ID."""
        conn = self._connect()
        try:
            conn.execute("UPDATE tasks SET result_json=json_set(coalesce(result_json,'{}'), "
                         "'$.publication',json(?)) WHERE note_id=?", (json.dumps(receipt), note_id))
        finally:
            conn.close()

    def record_hub_issue(self, note_id, receipt):
        with closing(self._connect()) as conn:
            conn.execute("UPDATE hub_requests SET issue_receipt=? WHERE id=? AND issue_receipt IS NULL",
                         (json.dumps(receipt), note_id - HUB_NOTE_ID_BASE))

    def project_issue_reply(self, task, body):
        """Record the exact audience-checked POST before delivery or a proven refusal retry."""
        with closing(self._connect()) as db:
            return db.execute("""UPDATE tasks SET reply_body=?,updated_at=?
                                 WHERE note_id=? AND noteable_type='Issue' AND state='sending'
                                 AND reply_body=?""", (body, utc_now(), task.note_id, task.reply_body)).rowcount == 1

    def begin_send(self, note_id: int, reply_body: str, *, target: str | None = None,
                   result_json: str | None = None, error: str | None = None, uncertain=False) -> bool:
        """Persist the exact outgoing text and outcome before the first POST."""
        if target not in (None, STATE_REPLIED, STATE_FAILED, STATE_NEEDS_REVIEW):
            raise ValueError("invalid delivery outcome")
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if (uncertain or target == STATE_NEEDS_REVIEW) and self._hold_interrupted(
                conn, note_id, error or "review required at task control checkpoint", result_json
            ):
                conn.commit()
                return False
            row = conn.execute(
                "UPDATE tasks SET state = CASE WHEN EXISTS (SELECT 1 FROM task_pauses p WHERE p.note_id=tasks.note_id) "
                "THEN ? ELSE ? END, reply_body = ?, send_target = ?, result_json = ?, last_error = ?, updated_at = ? "
                "WHERE note_id = ? AND state = ? AND NOT EXISTS (SELECT 1 FROM task_stops s WHERE s.note_id=tasks.note_id) "
                "RETURNING state",
                (STATE_PAUSED, STATE_SENDING, reply_body, target, result_json, error, utc_now(), note_id, STATE_RUNNING),
            ).fetchone()
            conn.commit()
            return row is not None and row["state"] == STATE_SENDING

    def save_review_delivery(self, note_id, progress, *, summary=None, incomplete=False):
        """Checkpoint inline receipts, atomically switching to the final reply when ready."""
        with closing(self._connect()) as db:
            updated = db.execute("""UPDATE tasks SET
                result_json=json_set(result_json, '$.review_delivery',json(?)),
                reply_body=coalesce(?,reply_body),
                send_target=CASE WHEN ? THEN 'needs_review' ELSE send_target END, updated_at=?
                WHERE note_id=? AND state='sending' AND json_extract(result_json,'$.review_delivery.stage')='inline'""",
                (json.dumps(progress), summary, incomplete, utc_now(), note_id))
            if updated.rowcount != 1:
                raise RuntimeError("review delivery is no longer owned by this sender")

    def claim_review_delivery(self, note_id):
        """Claim a parked inline journal for readback or continuation by one consumer."""
        with closing(self._connect()) as db:
            return db.execute("""UPDATE tasks SET state='sending', updated_at=?
                WHERE note_id=? AND state='needs_review' AND send_target IS NOT NULL AND reply_note_id IS NULL
                AND json_extract(result_json,'$.review_delivery.stage')='inline'
                AND NOT EXISTS (SELECT 1 FROM workspace_cleanup c WHERE c.workspace_key=tasks.workspace_key
                                AND c.retiring<>?)
                AND NOT EXISTS (SELECT 1 FROM tasks busy WHERE busy.workspace_key=tasks.workspace_key
                                AND busy.state IN ('running','sending','paused'))""",
                (utc_now(), note_id, MR_CLEANUP_COMPLETE)).rowcount == 1

    def mark_replied(self, note_id: int, reply_note_id: int | None) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE tasks SET state = ?, reply_note_id = ?, updated_at = ?, "
                "finished_at = ? WHERE note_id = ?",
                (STATE_REPLIED, reply_note_id, utc_now(), utc_now(), note_id),
            )
        finally:
            conn.close()

    def mark_needs_review(self, note_id: int, error: str,
                          result_json: str | None = None) -> None:
        """Park a task whose remote effect is unknown; never auto-retried."""
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE tasks SET state = ?, last_error = ?, updated_at = ?, "
                "result_json = COALESCE(?, result_json) WHERE note_id = ?",
                (STATE_NEEDS_REVIEW, error[:2000], utc_now(), result_json, note_id),
            )
        finally:
            conn.close()

    def park_delivery(self, note_id: int, *, rejected: bool) -> None:
        conn = self._connect()
        try:
            conn.execute("""UPDATE tasks SET state='needs_review', send_rejected=?, updated_at=?
                            WHERE note_id=? AND state='sending' AND send_target IS NOT NULL""",
                         (rejected, utc_now(), note_id))
        finally:
            conn.close()

    def finish_refused_delivery(self, note_id: int, error: str) -> None:
        """Record a permanent refusal with no remote write or pending send."""
        conn = self._connect()
        try:
            conn.execute(f"""UPDATE tasks SET state='needs_review', send_target=NULL,
                            reply_body=CASE WHEN {RETIRED_REVIEW_SQL} THEN NULL ELSE reply_body END,
                            result_json=json_set(coalesce(CASE WHEN {RETIRED_REVIEW_SQL} THEN {RETAINED_RESULT_SQL}
                                                         ELSE result_json END,'{{}}'),'$.reply_refused',1),
                            send_rejected=0, last_error=?, updated_at=?
                            WHERE note_id=? AND state='sending' AND send_target IS NOT NULL""",
                         (error, utc_now(), note_id))
        finally:
            conn.close()

    def claim_refused_delivery(self, note_id: int) -> bool:
        """Reopen only a known HTTP rejection, after the discussion has been read."""
        conn = self._connect()
        try:
            return conn.execute("""UPDATE tasks SET state='sending', send_rejected=0, updated_at=?
                                   WHERE note_id=? AND state='needs_review' AND send_rejected=1
                                   AND send_target IS NOT NULL AND reply_note_id IS NULL
                                   AND NOT EXISTS (SELECT 1 FROM workspace_cleanup c
                                                   WHERE c.workspace_key=tasks.workspace_key AND c.retiring<>?)""",
                                (utc_now(), note_id, MR_CLEANUP_COMPLETE)).rowcount == 1
        finally:
            conn.close()

    def pending_deliveries(self) -> list[Task]:
        conn = self._connect()
        try:
            return [_task_from_row(row) for row in conn.execute(
                "SELECT * FROM tasks WHERE state='needs_review' AND send_target IS NOT NULL "
                "AND reply_note_id IS NULL AND mode='live' ORDER BY note_id")]
        finally:
            conn.close()

    def complete_replied(self, note_id: int, reply_note_id: int | None,
                         executor_session_id: str | None = None,
                         result_json: str | None = None, *, reconciled: bool = False) -> bool:
        """Mark a task replied **and** count its session turn in one commit.

        These used to be two transactions, so a reader could observe
        ``state = replied`` while the session still had the old turn count.
        Both writes now commit together, and WAL gives readers a consistent
        snapshot: seeing ``replied`` implies the turn is already counted.

        The update is guarded by ``state = 'sending'``, which makes it
        exactly-once. A retry, a duplicate worker or a post-restart replay finds
        rowcount 0 and changes nothing, so a task can never add two turns.

        Returns True only when this call performed the transition.
        """
        now = utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT session_key, project_id, noteable_type, noteable_iid, send_target, started_at, workspace_retired "
                "FROM tasks WHERE note_id = ?",
                (note_id,),
            ).fetchone()
            if row is None or (reconciled and not row["send_target"]):
                conn.execute("ROLLBACK")
                return False
            target = row["send_target"] or STATE_REPLIED

            updated = conn.execute(
                "UPDATE tasks SET state = ?, reply_note_id = ?, send_target = NULL, send_rejected = 0, updated_at = ?, "
                f"finished_at = ?, result_json = CASE WHEN {RETIRED_REVIEW_SQL} "
                f"THEN {RETAINED_RESULT_SQL} ELSE COALESCE(?,result_json) END, "
                f"reply_body = CASE WHEN {RETIRED_REVIEW_SQL} THEN NULL ELSE reply_body END "
                "WHERE note_id = ? AND state = ?",
                (target, reply_note_id, now, now, result_json, note_id,
                 STATE_NEEDS_REVIEW if reconciled else STATE_SENDING),
            )
            if updated.rowcount != 1:
                conn.execute("ROLLBACK")
                return False

            if target != STATE_REPLIED or row["workspace_retired"]:
                conn.execute("COMMIT")
                return True

            if conn.execute("""SELECT 1 FROM tasks WHERE session_key=? AND state='replied'
                               AND workspace_retired=0 AND (started_at,note_id)>(?,?) LIMIT 1""",
                            (row["session_key"], row["started_at"], note_id)).fetchone():
                executor_session_id = None  # A late receipt must not replace a newer conversation.
            conn.execute(
                "INSERT OR IGNORE INTO sessions "
                "(session_key, project_id, noteable_type, noteable_iid, turns, "
                "created_at, updated_at) VALUES (?,?,?,?,0,?,?)",
                (row["session_key"], row["project_id"], row["noteable_type"],
                 row["noteable_iid"], now, now),
            )
            conn.execute(
                "UPDATE sessions SET executor_session_id = COALESCE(?, executor_session_id), "
                "turns = turns + 1, updated_at = ? WHERE session_key = ?",
                (executor_session_id, now, row["session_key"]),
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def mark_simulated(self, note_id: int, result_json: str | None = None) -> None:
        """Finished in dry-run: nothing was sent, so this is not a delivery."""
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE tasks SET state = ?, updated_at = ?, finished_at = ?, "
                "result_json = COALESCE(?, result_json) WHERE note_id = ?",
                (STATE_SIMULATED, utc_now(), utc_now(), result_json, note_id),
            )
        finally:
            conn.close()

    def requeue(self, note_id: int, error: str, *, uncertain=False, result_json=None) -> None:
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not uncertain or not self._hold_interrupted(conn, note_id, error, result_json):
                conn.execute(
                    "UPDATE tasks SET state = CASE WHEN EXISTS (SELECT 1 FROM task_pauses p WHERE p.note_id=tasks.note_id) "
                    "THEN ? ELSE ? END, last_error = ?, updated_at = ? "
                    "WHERE note_id = ? AND state=? AND NOT EXISTS (SELECT 1 FROM task_stops s WHERE s.note_id=tasks.note_id)",
                    (STATE_PAUSED, STATE_QUEUED, error[:2000], utc_now(), note_id, STATE_RUNNING),
                )
            conn.commit()

    def fail(self, note_id: int, error: str,
             result_json: str | None = None) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE tasks SET state = ?, last_error = ?, updated_at = ?, "
                "finished_at = ?, result_json = COALESCE(?, result_json) "
                "WHERE note_id = ?",
                (STATE_FAILED, error[:2000], utc_now(), utc_now(), result_json,
                 note_id),
            )
        finally:
            conn.close()

    def recover_inflight(self) -> dict[str, int]:
        """Called once at start-up, before the worker begins.

        ``sending`` means the process died around the GitLab call. In live mode
        we cannot know whether the comment was posted, so the task is parked. In
        dry-run mode nothing was ever sent, so it is safe to queue it again.
        """
        now = utc_now()
        conn = self._connect()
        try:
            interrupted_stops = conn.execute(
                "UPDATE tasks SET state=?, last_error=?, updated_at=? WHERE state=? "
                "AND EXISTS (SELECT 1 FROM task_stops s WHERE s.note_id=tasks.note_id)",
                (STATE_NEEDS_REVIEW, "interrupted while stopping; check Worker and write outcomes", now, STATE_RUNNING),
            ).rowcount
            interrupted_pauses = conn.execute(
                "UPDATE tasks SET state=?, last_error=?, updated_at=? WHERE state=? "
                "AND EXISTS (SELECT 1 FROM task_pauses p WHERE p.note_id=tasks.note_id)",
                (STATE_NEEDS_REVIEW, "interrupted before the pause checkpoint; review the task outcome", now,
                 STATE_RUNNING),
            ).rowcount
            interrupted_retries = conn.execute(
                """UPDATE tasks SET state=?, last_error=?, updated_at=? WHERE state=?
                   AND EXISTS (SELECT 1 FROM task_retries r WHERE r.note_id=tasks.note_id)""",
                (STATE_NEEDS_REVIEW, "manual retry interrupted; review the execution outcome", now, STATE_RUNNING),
            ).rowcount
            running = conn.execute(
                "UPDATE tasks SET state = ?, last_error = ?, updated_at = ? "
                "WHERE state = ?",
                (STATE_QUEUED, "recovered after restart", now, STATE_RUNNING),
            ).rowcount
            sending_dry = conn.execute(
                "UPDATE tasks SET state = ?, last_error = ?, updated_at = ? "
                "WHERE state = ? AND mode = ?",
                (STATE_QUEUED, "recovered after restart (dry-run: nothing was sent)",
                 now, STATE_SENDING, "dry_run"),
            ).rowcount
            sending = conn.execute(
                "UPDATE tasks SET state = ?, last_error = ?, updated_at = ? "
                "WHERE state = ?",
                (STATE_NEEDS_REVIEW,
                 "interrupted while sending; check the discussion before retrying",
                 now, STATE_SENDING),
            ).rowcount
            return {"requeued": running + sending_dry,
                    "needs_review": sending + interrupted_stops + interrupted_pauses + interrupted_retries}
        finally:
            conn.close()

    # -- context ----------------------------------------------------------

    def discussion_route(self, task):
        """Use the last actually started route in this discussion, including after cleanup."""
        if task["noteable_type"] not in ("MergeRequest", "Issue", "Hub") or not task["discussion_id"]:
            return None
        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT json_extract(result_json,'$.task_route') FROM tasks
                   WHERE project_id=? AND noteable_type=? AND noteable_iid=? AND discussion_id=?
                     AND mode=? AND note_id<? AND json_type(result_json,'$.task_route.executed')='true'
                   ORDER BY note_id DESC LIMIT 1""",
                (task["project_id"], task["noteable_type"], task["noteable_iid"],
                 task["discussion_id"], task["mode"], task["note_id"]),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def issue_publication(self, task):
        """Only a delivered, bot-created MR in this author's original discussion can be continued."""
        with closing(self._connect()) as db:
            row = db.execute("""SELECT json_extract(result_json,'$.publication') FROM tasks
                                WHERE project_id=? AND noteable_type='Issue' AND noteable_iid=? AND discussion_id=?
                                AND author_id=? AND note_id<? AND state='replied' AND reply_note_id IS NOT NULL
                                AND json_extract(result_json,'$.publication.status')='published'
                                AND json_type(result_json,'$.publication.issue')='integer'
                                ORDER BY note_id DESC LIMIT 1""",
                             (task["project_id"], task["noteable_iid"], task["discussion_id"],
                              task["author_id"], task["note_id"])).fetchone()
        return json.loads(row[0]) if row else None

    def latest_discussion_reply(self, task):
        """Only the latest delivered response can be the subject of an approval."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """SELECT * FROM tasks WHERE project_id=? AND noteable_type=? AND noteable_iid=?
                   AND discussion_id=? AND author_id=? AND reply_note_id < ?
                   ORDER BY reply_note_id DESC LIMIT 1""",
                (task["project_id"], task["noteable_type"], task["noteable_iid"],
                 task["discussion_id"], task["author_id"], task["note_id"]),
            ).fetchone()
        return _task_from_row(row) if row is not None else None

    def stopped_predecessor(self, task):
        """Provide context for a fresh user message after stopping an earlier turn."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                """WITH earlier AS (
                     SELECT note_id, body, started_at, state FROM tasks
                     WHERE project_id=? AND noteable_type=? AND noteable_iid=? AND discussion_id=?
                       AND mode=? AND note_id<? AND workspace_retired=0
                   )
                   SELECT note_id, body, started_at FROM earlier JOIN task_stops USING (note_id)
                   WHERE note_id>coalesce((SELECT max(note_id) FROM earlier WHERE state='replied'),0)
                   ORDER BY (started_at IS NOT NULL) DESC, note_id DESC LIMIT 1""",
                (task["project_id"], task["noteable_type"], task["noteable_iid"], task["discussion_id"],
                 task["mode"], task["note_id"]),
            ).fetchone()
        if not row:
            return None
        response = "This request was stopped by a user before execution."
        if row["started_at"]:
            response = ("This run was stopped by a user. Its GitLab writes might already have taken effect. "
                        "Use read-only verification before repeating any operation from this request.")
        return {"note_id": row["note_id"], "goal": row["body"].encode()[:4096].decode("utf-8", "ignore"),
                "response": response}

    def prior_notes(self, task: Task) -> tuple[tuple[int, ...], int | None]:
        """Confirmed discussion turns and the latest verified MR workspace."""
        conn = self._connect()
        scope = (task.project_id, task.noteable_type, task.noteable_iid)
        try:
            conn.execute("BEGIN")
            workspace = conn.execute(
                """SELECT note_id FROM tasks WHERE project_id=? AND noteable_type=? AND noteable_iid=?
                   AND json_extract(result_json, '$.history_source') IS NULL
                   AND workspace_retired=0 AND materials_expired_at IS NULL
                   AND (state IN ('replied','simulated') OR
                       (state IN ('failed','sending','needs_review','canceled') AND json_extract(result_json, '$.workspace_verified')=1))
                   ORDER BY COALESCE(started_at,finished_at,created_at) DESC, note_id DESC LIMIT 1""",
                scope).fetchone()
            turn_scope = """FROM tasks WHERE project_id=? AND noteable_type=? AND noteable_iid=?
                         AND COALESCE(json_extract(result_json, '$.history_source'), '') IN ('','gitlab-query','publication')
                         AND workspace_retired=0 AND context_expired_at IS NULL AND materials_expired_at IS NULL
                         AND discussion_id=? AND (state='replied' OR (state='simulated' AND ?='dry_run')
                             OR (state='failed' AND json_extract(result_json, '$.workspace_verified')=1))"""
            recent = " ORDER BY COALESCE(started_at,finished_at,created_at) DESC, note_id DESC"
            params = (*scope, task.discussion_id, task.mode)
            is_review = "coalesce(json_extract(result_json, '$.review_baseline_verified'), 0)=1"
            turns = conn.execute(f"SELECT note_id, {is_review} AS isolated_review {turn_scope}{recent} LIMIT 2",
                                 params).fetchall()
            notes = [row["note_id"] for row in reversed(turns)]
            if len(turns) == 2 and all(row["isolated_review"] for row in turns):
                # Carry the ordinary CLI predecessor through consecutive isolated reviews.
                # The broker still sends only the two latest discussion turns in the prompt.
                previous = conn.execute(f"SELECT note_id {turn_scope} AND NOT ({is_review}){recent} LIMIT 1",
                                        params).fetchone()
                if previous:
                    notes.insert(0, previous["note_id"])
            return tuple(notes), workspace["note_id"] if workspace else None
        finally:
            conn.close()

    def touch_session(self, *, key: str, project_id: int, noteable_type: str,
                      noteable_iid: int, executor_session_id: str | None = None,
                      turn_delta: int = 1) -> SessionRecord:
        now = utc_now()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR IGNORE INTO sessions "
                "(session_key, project_id, noteable_type, noteable_iid, turns, created_at, updated_at) "
                "VALUES (?,?,?,?,0,?,?)",
                (key, project_id, noteable_type, noteable_iid, now, now),
            )
            if executor_session_id is not None:
                conn.execute(
                    "UPDATE sessions SET executor_session_id = ?, turns = turns + ?, "
                    "updated_at = ? WHERE session_key = ?",
                    (executor_session_id, turn_delta, now, key),
                )
            else:
                conn.execute(
                    "UPDATE sessions SET turns = turns + ?, updated_at = ? "
                    "WHERE session_key = ?",
                    (turn_delta, now, key),
                )
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_key = ?", (key,)
            ).fetchone()
            conn.execute("COMMIT")
            return SessionRecord(
                session_key=row["session_key"],
                project_id=row["project_id"],
                noteable_type=row["noteable_type"],
                noteable_iid=row["noteable_iid"],
                executor_session_id=row["executor_session_id"],
                turns=row["turns"],
            )
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def get_session(self, key: str) -> SessionRecord | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_key = ?", (key,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return SessionRecord(
            session_key=row["session_key"],
            project_id=row["project_id"],
            noteable_type=row["noteable_type"],
            noteable_iid=row["noteable_iid"],
            executor_session_id=row["executor_session_id"],
            turns=row["turns"],
        )

    def touch_workspace(self, *, key: str, project_id: int, noteable_type: str,
                        noteable_iid: int, path: str | None,
                        commit_sha: str | None = None) -> WorkspaceRecord:
        """Record that a task used a workspace.

        Kept as the Stage 3 entry point: it only ever *adds* a path and a sha,
        never clears an existing one, so the worker can keep calling it with
        ``path=None`` before workspace management is enabled.
        """
        return self.upsert_workspace(
            key=key, project_id=project_id, noteable_type=noteable_type,
            noteable_iid=noteable_iid,
            # ``None`` here means "nothing new to record", which is the COALESCE
            # behaviour Stage 3 relied on: the worker calls this with path=None
            # on every task and must not wipe a path the manager wrote.
            path=_UNSET if path is None else path,
            commit_sha=_UNSET if commit_sha is None else commit_sha,
        )

    def upsert_workspace(self, *, key: str, project_id: int, noteable_type: str,
                         noteable_iid: int,
                         path: Any = _UNSET,
                         commit_sha: Any = _UNSET,
                         repo_path: Any = _UNSET,
                         branch: Any = _UNSET,
                         source_branch: Any = _UNSET,
                         base_sha: Any = _UNSET,
                         state: Any = _UNSET,
                         dirty: Any = _UNSET,
                         last_synced_at: Any = _UNSET,
                         last_error: Any = _UNSET) -> WorkspaceRecord:
        """Insert or update a workspace record.

        Columns left at the ``_UNSET`` sentinel are not written at all, which
        lets a caller clear a column by passing ``None`` explicitly (``archive``
        does that for ``path``) without making every other call site spell out
        every field.
        """
        now = utc_now()
        updates: dict[str, Any] = {
            name: value for name, value in (
                ("path", path), ("commit_sha", commit_sha), ("repo_path", repo_path),
                ("branch", branch), ("source_branch", source_branch),
                ("base_sha", base_sha), ("state", state), ("dirty", dirty),
                ("last_synced_at", last_synced_at), ("last_error", last_error),
            ) if value is not _UNSET
        }
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR IGNORE INTO workspaces "
                "(workspace_key, project_id, noteable_type, noteable_iid, "
                " path, commit_sha, repo_path, branch, source_branch, base_sha, "
                " state, dirty, last_synced_at, last_error, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key, project_id, noteable_type, noteable_iid,
                    _or_none(path), _or_none(commit_sha), _or_none(repo_path),
                    _or_none(branch), _or_none(source_branch), _or_none(base_sha),
                    state if state is not _UNSET else "unknown",
                    None if dirty is _UNSET else (None if dirty is None else int(bool(dirty))),
                    _or_none(last_synced_at), _or_none(last_error), now, now,
                ),
            )
            if updates:
                assignments = ", ".join(f"{column} = ?" for column in updates)
                values = [int(bool(v)) if column == "dirty" and v is not None else v
                          for column, v in updates.items()]
                conn.execute(
                    f"UPDATE workspaces SET {assignments}, updated_at = ? "
                    "WHERE workspace_key = ?",
                    (*values, now, key),
                )
            row = conn.execute(
                "SELECT * FROM workspaces WHERE workspace_key = ?", (key,)
            ).fetchone()
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        assert row is not None
        return _workspace_from_row(row)

    def get_workspace(self, key: str) -> WorkspaceRecord | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM workspaces WHERE workspace_key = ?", (key,)
            ).fetchone()
        finally:
            conn.close()
        return _workspace_from_row(row) if row else None

    def list_workspaces(self, state: str | None = None) -> list[WorkspaceRecord]:
        conn = self._connect()
        try:
            if state:
                rows = conn.execute(
                    "SELECT * FROM workspaces WHERE state = ? ORDER BY workspace_key",
                    (state,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM workspaces ORDER BY workspace_key"
                ).fetchall()
        finally:
            conn.close()
        return [_workspace_from_row(row) for row in rows]

    # -- inspection -------------------------------------------------------

    def record_progress(self, note_id: int, stage: str, *, retry: int | None = None,
                        retry_at: float | None = None, reason: str | None = None,
                        activity: str | None = None, passed: int | None = None, failed: int | None = None,
                        message: str | None = None, route=None, usage=None) -> None:
        if stage not in PROGRESS_STAGES:
            raise ValueError("unrecognized task progress stage")
        event = {"stage": stage, "at": utc_now()}
        if stage == "waiting_retry":
            if retry is None or retry < 1 or retry_at is None or reason not in ("stream", "rate_limit"):
                raise ValueError("invalid provider retry progress")
            event.update(retry=retry, retry_at=retry_at, reason=reason)
        if stage == "agent_update":
            event.update(activity_fields(activity, passed, failed))
        elif stage == "agent_message":
            if not (safe_message := public_message(message)):
                return
            event["message"] = safe_message
            if activity is not None:
                event.update(activity_fields(activity))
        elif stage in ("execution_route", "context_usage"):
            fields = public_route(route or {}) if stage == "execution_route" else public_context_usage(usage or {})
            if not fields:
                return
            event.update(fields)
        try:
            with closing(self._connect()) as conn:
                # Progress is optional telemetry. Bound writer contention
                # so it cannot stall a task or the Runtime channel.
                conn.execute("PRAGMA busy_timeout = 250")
                payload = json.dumps(event)
                if stage in ("execution_route", "context_usage"):
                    self._record_execution_telemetry(conn, note_id, stage, payload)
                    return
                if stage == "agent_message":
                    conn.execute(
                        """INSERT INTO task_progress(note_id, events, messages)
                           SELECT note_id, '[]', json_array(json(:event)) FROM tasks
                           WHERE note_id=:note_id AND state='running' AND mode='live'
                             AND noteable_type IN ('MergeRequest','Hub')
                           ON CONFLICT(note_id) DO UPDATE SET
                               messages=json_insert(coalesce(messages,'[]'),'$[#]',json(:event))
                           WHERE coalesce(json_array_length(messages),0)<:limit
                             AND json_extract(messages,'$[#-1].message') IS NOT :message
                             AND (:activity IS NULL OR NOT EXISTS (
                                 SELECT 1 FROM json_each(messages)
                                 WHERE json_extract(value,'$.activity')=:activity))""",
                        {"note_id": note_id, "event": payload, "message": safe_message, "activity": activity,
                         "limit": PROGRESS_MESSAGE_LIMIT},
                    )
                    return
                conn.execute(
                    """INSERT INTO task_progress(note_id, events)
                       SELECT note_id, json_array(json(:event)) FROM tasks
                       WHERE note_id=:note_id AND state='running' AND mode='live'
                         AND noteable_type IN ('MergeRequest','Issue','Hub')
                       ON CONFLICT(note_id) DO UPDATE SET events=json_insert(
                           CASE WHEN json_array_length(events)>=:limit THEN json_remove(events,'$[0]')
                                ELSE events END, '$[#]', json(:event))
                       WHERE json_remove(json_extract(events,'$[#-1]'),'$.at') IS NOT json_remove(json(:event),'$.at')""",
                    {"note_id": note_id, "event": payload, "limit": PROGRESS_EVENT_LIMIT},
                )
        except sqlite3.Error:
            LOGGER.warning("Could not record progress for note %d", note_id)

    @staticmethod
    def _record_execution_telemetry(conn, note_id, stage, payload):
        if stage == "execution_route":
            conn.execute(
                """INSERT INTO task_progress(note_id, events, execution_route)
                   SELECT note_id, '[]', ? FROM tasks
                   WHERE note_id=? AND state='running' AND mode='live' AND noteable_type IN ('MergeRequest','Issue','Hub')
                   ON CONFLICT(note_id) DO UPDATE SET execution_route=excluded.execution_route, context_usage=NULL""",
                (payload, note_id),
            )
        else:
            conn.execute(
                """UPDATE task_progress SET context_usage=?
                   WHERE note_id=? AND execution_route IS NOT NULL
                   AND EXISTS (SELECT 1 FROM tasks t WHERE t.note_id=task_progress.note_id
                               AND t.state='running' AND t.mode='live' AND t.noteable_type IN ('MergeRequest','Issue','Hub'))""",
                (payload, note_id),
            )

    def mr_progress(self, project_id: int, iid: int, discussion_id: str | None = None,
                    before_note_id: int | None = None, *, noteable_type: str = "MergeRequest",
                    note_ids: list[int] | None = None) -> list[dict[str, Any]]:
        """Return bounded progress for one Issue or MR; scoped pages include a one-row lookahead."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""SELECT t.note_id, t.discussion_id, t.state, t.attempts, t.created_at, t.updated_at,
                          t.started_at, t.finished_at, t.reply_note_id, p.events, p.messages,
                          p.execution_route, p.context_usage,
                          CASE WHEN :noteable_type='Issue' AND :discussion_id IS NOT NULL
                               THEN json_extract(t.result_json, '$.issue_report') END AS issue_report,
                          CASE WHEN :noteable_type IN ('Issue','Hub') AND :discussion_id IS NOT NULL
                               THEN json_extract(t.result_json, '$.publication.mr_iid') END AS delivery_mr,
                          s.requested_at,
                          pause.requested_at AS pause_requested_at, ({RETRYABLE_TASK_SQL}) AS can_retry,
                          (SELECT json_group_array(json_object('stage','manual_retry','at',requested_at,'reason',failure))
                             FROM (SELECT requested_at,failure FROM task_retries retry WHERE retry.note_id=t.note_id
                                   ORDER BY previous_attempts DESC LIMIT :event_limit)) AS retry_events,
                          json_type(t.result_json, '$.issue_publication_retry_at') AS publishing,
                          t.send_target, json_extract(t.result_json, '$.reply_refused') AS reply_refused,
                          json_extract(t.result_json, '$.provider_failure') AS provider_failure,
                          coalesce(json_extract(t.result_json, '$.preflight_failure'),
                                   json_extract(t.result_json, '$.admission_reason')) AS admission_failure,
                          json_extract(t.result_json, '$.status') AS execution_status
                   FROM tasks t LEFT JOIN task_progress p USING (note_id) LEFT JOIN task_stops s USING (note_id)
                                LEFT JOIN task_pauses pause USING (note_id)
                   WHERE t.project_id=:project_id AND t.noteable_iid=:iid
                     AND t.noteable_type=:noteable_type AND (t.mode='live' OR :noteable_type='Hub')
                     AND (:discussion_id IS NULL OR t.discussion_id=:discussion_id)
                     AND (:before_note_id IS NULL OR t.note_id<:before_note_id)
                     AND (:note_ids IS NULL OR t.note_id IN (SELECT value FROM json_each(:note_ids)))
                   ORDER BY CASE WHEN :discussion_id IS NOT NULL THEN 0
                                 WHEN t.state IN ('running','sending','paused') THEN 0
                                 WHEN t.state='queued' THEN 1 ELSE 2 END,
                            t.note_id DESC LIMIT :limit""",
                {"noteable_type": noteable_type, "project_id": project_id, "iid": iid, "discussion_id": discussion_id, "before_note_id": before_note_id,
                 "limit": PROGRESS_TASK_LIMIT + int(discussion_id is not None), "event_limit": PROGRESS_EVENT_LIMIT,
                 "note_ids": json.dumps(note_ids) if note_ids is not None else None},
            ).fetchall()
        tasks = []
        for row in rows:
            task = dict(row)
            if not task.get("delivery_mr"):
                task.pop("delivery_mr", None)
            if report := task.pop("issue_report"):
                task["issue_report"] = json.loads(report)
            events = []
            messages = json.loads(task.pop("messages") or "[]")
            for event in json.loads(task["events"] or "[]"):
                if event["stage"] == "agent_message":
                    messages.append(event)
                    continue
                if event["stage"] != "agent_update":
                    events.append(event)
                    continue
                try:
                    fields = activity_fields(event.get("activity"), event.get("passed"), event.get("failed"))
                except ValueError:
                    continue  # Older progress text has no public activity code.
                events.append({"stage": "agent_update", "at": event["at"], **fields})
            requested_at = task.pop("requested_at")
            pause_requested_at = task.pop("pause_requested_at")
            retry_events = json.loads(task.pop("retry_events"))
            if retry_events:
                events += retry_events
                events.sort(key=lambda event: event.get("at") or "")
                events = events[-PROGRESS_EVENT_LIMIT:]
            if requested_at:
                events = events[-(PROGRESS_EVENT_LIMIT - 1):]
                events.append({"stage": "stop_requested", "at": requested_at})
            elif pause_requested_at and task["state"] in (STATE_RUNNING, STATE_PAUSED):
                events = events[-(PROGRESS_EVENT_LIMIT - 1):]
                events.append({"stage": "pause_requested", "at": pause_requested_at})
            publishing = bool(task.pop("publishing"))
            if publishing:
                task["can_stop"] = False
            task["can_pause"] = not publishing and task["state"] in (STATE_QUEUED, STATE_RUNNING) and not (
                requested_at or pause_requested_at)
            task["can_resume"] = task["state"] == STATE_PAUSED
            task["can_retry"] = bool(task["can_retry"])
            supplemental_events = []
            for stage, validator in (("execution_route", public_route), ("context_usage", public_context_usage)):
                if encoded := task.pop(stage):
                    event = json.loads(encoded)
                    if fields := validator(event):
                        supplemental_events.append({"stage": stage, "at": event["at"], **fields})
            for event in messages if noteable_type in ("MergeRequest", "Hub") else ():
                if message := public_message(event.get("message")):
                    supplemental_events.append({"stage": "agent_message", "at": event["at"], "message": message})
            if supplemental_events:
                events.extend(supplemental_events)
                events.sort(key=lambda event: event.get("at") or "")
            task["events"] = events
            send_target = task.pop("send_target")
            reply_refused = task.pop("reply_refused")
            provider = task.pop("provider_failure")
            admission = task.pop("admission_failure")
            execution_status = task.pop("execution_status")
            if task["state"] == STATE_NEEDS_REVIEW:
                task["failure"] = ("reply_unconfirmed" if send_target else
                                   "reply_refused" if reply_refused else "outcome_unconfirmed")
            elif task["state"] == STATE_FAILED:
                task["failure"] = (provider if provider in ("stream", "rate_limit", "quota", "auth") else
                                   PUBLIC_ADMISSION_FAILURES.get(admission) or
                                   ("execution_timeout" if execution_status == "timed_out" else "execution_failed"))
            tasks.append(task)
        return tasks

    def get_task(self, note_id: int) -> Task | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM tasks WHERE note_id = ?", (note_id,)).fetchone()
        finally:
            conn.close()
        return _task_from_row(row) if row else None

    def list_tasks(self, state: str | None = None) -> list[Task]:
        conn = self._connect()
        try:
            if state:
                rows: Iterable[sqlite3.Row] = conn.execute(
                    "SELECT * FROM tasks WHERE state = ? ORDER BY note_id", (state,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM tasks ORDER BY note_id").fetchall()
        finally:
            conn.close()
        return [_task_from_row(row) for row in rows]

    def stats(self) -> dict[str, int]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT state, COUNT(*) AS n FROM tasks GROUP BY state"
            ).fetchall()
        finally:
            conn.close()
        return {row["state"]: row["n"] for row in rows}

    def ignored_reasons(self) -> dict[str, int]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT reason, COUNT(*) AS n FROM ignored_events GROUP BY reason"
            ).fetchall()
        finally:
            conn.close()
        return {row["reason"]: row["n"] for row in rows}

    def dump_json(self, note_id: int) -> str:
        """Debug helper: serialise one task without its raw body."""
        task = self.get_task(note_id)
        if task is None:
            raise KeyError(note_id)
        return json.dumps({k: v for k, v in task.__dict__.items() if k != "body"},
                          ensure_ascii=False, indent=2)


def _task_from_row(row: sqlite3.Row | None, *, attempt_limit_reached: bool = False,
                   manual_retry_of: int | None = None) -> Task:
    assert row is not None
    return Task(
        note_id=row["note_id"],
        project_id=row["project_id"],
        project_path=row["project_path"],
        noteable_type=row["noteable_type"],
        noteable_iid=row["noteable_iid"],
        discussion_id=row["discussion_id"],
        author_id=row["author_id"],
        author_username=row["author_username"],
        note_type=row["note_type"],
        body=row["body"],
        state=row["state"],
        attempts=row["attempts"],
        session_key=row["session_key"],
        workspace_key=row["workspace_key"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        reply_body=row["reply_body"],
        reply_note_id=row["reply_note_id"],
        last_error=row["last_error"],
        delivery_uuid=row["delivery_uuid"],
        mode=row["mode"],
        result_json=row["result_json"],
        send_target=row["send_target"],
        send_rejected=bool(row["send_rejected"]),
        attempt_limit_reached=attempt_limit_reached,
        manual_retry_of=manual_retry_of,
    )


def _or_none(value: Any) -> Any:
    """Translate the ``_UNSET`` sentinel into ``NULL`` for INSERT statements."""
    return None if value is _UNSET else value


def _workspace_from_row(row: sqlite3.Row | None) -> WorkspaceRecord:
    assert row is not None
    dirty = row["dirty"]
    return WorkspaceRecord(
        workspace_key=row["workspace_key"],
        project_id=row["project_id"],
        noteable_type=row["noteable_type"],
        noteable_iid=row["noteable_iid"],
        path=row["path"],
        commit_sha=row["commit_sha"],
        repo_path=row["repo_path"],
        branch=row["branch"],
        source_branch=row["source_branch"],
        base_sha=row["base_sha"],
        state=row["state"],
        dirty=None if dirty is None else bool(dirty),
        last_synced_at=row["last_synced_at"],
        last_error=row["last_error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
