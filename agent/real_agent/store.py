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
from contextlib import closing
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

SCHEMA_VERSION = 6

STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_SENDING = "sending"
STATE_REPLIED = "replied"
STATE_SIMULATED = "simulated"
STATE_FAILED = "failed"
STATE_NEEDS_REVIEW = "needs_review"

ACTIVE_STATES = (STATE_QUEUED, STATE_RUNNING, STATE_SENDING)
MR_CLEANUP_COMPLETE = 2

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
                        WHERE session_key = workspace_key AND state IN ('queued','running','sending')""")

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
                            AND state IN ('replied','simulated','failed','needs_review')""", (key, note_id))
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
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO tasks (
                    note_id, project_id, project_path, noteable_type, noteable_iid,
                    discussion_id, author_id, author_username, note_type, body,
                    state, attempts, mode, session_key, workspace_key, delivery_uuid,
                    created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?)
                """,
                (
                    note_id, project_id, project_path, noteable_type, noteable_iid,
                    discussion_id, author_id, author_username, note_type, body,
                    STATE_QUEUED, mode, session_key, workspace_key, delivery_uuid,
                    now, now,
                ),
            )
            inserted = cursor.rowcount == 1
            conn.execute("COMMIT")
            return inserted
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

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

    def claim_next(self, max_attempts: int, project_id: int | None = None) -> Task | None:
        """Claim the oldest task for execution or, once exhausted, failure delivery."""
        conn = self._connect()
        try:
            while True:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM tasks t WHERE state = ? AND (? IS NULL OR t.project_id=?) AND NOT EXISTS (SELECT 1 FROM workspace_cleanup c "
                    "WHERE c.workspace_key=t.workspace_key AND c.retiring<>?) AND NOT EXISTS (SELECT 1 FROM tasks busy "
                    "WHERE busy.workspace_key = t.workspace_key AND busy.state IN ('running','sending')) "
                    "ORDER BY note_id LIMIT 1",
                    (STATE_QUEUED, project_id, project_id, MR_CLEANUP_COMPLETE),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                exhausted = row["attempts"] >= max_attempts
                now = utc_now()
                updated = conn.execute(
                    "UPDATE tasks SET state = ?, attempts = attempts + ?, "
                    "started_at = ?, updated_at = ? WHERE note_id = ? AND state = ?",
                    (STATE_RUNNING, int(not exhausted), row["started_at"] if exhausted else now,
                     now, row["note_id"], STATE_QUEUED),
                )
                if updated.rowcount != 1:  # pragma: no cover - single worker
                    conn.execute("ROLLBACK")
                    continue
                fresh = conn.execute(
                    "SELECT * FROM tasks WHERE note_id = ?", (row["note_id"],)
                ).fetchone()
                conn.execute("COMMIT")
                return _task_from_row(fresh, attempt_limit_reached=exhausted)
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

    def record_publication(self, note_id, receipt):
        """Reconcile a remote write without changing delivery state or reply ID."""
        conn = self._connect()
        try:
            conn.execute("UPDATE tasks SET result_json=json_set(coalesce(result_json,'{}'), "
                         "'$.publication',json(?)) WHERE note_id=?", (json.dumps(receipt), note_id))
        finally:
            conn.close()

    def begin_send(self, note_id: int, reply_body: str, *, target: str | None = None,
                   result_json: str | None = None, error: str | None = None) -> bool:
        """Persist the exact outgoing text and outcome before the first POST."""
        if target not in (None, STATE_REPLIED, STATE_FAILED, STATE_NEEDS_REVIEW):
            raise ValueError("invalid delivery outcome")
        conn = self._connect()
        try:
            return conn.execute(
                "UPDATE tasks SET state = ?, reply_body = ?, send_target = ?, result_json = ?, last_error = ?, updated_at = ? "
                "WHERE note_id = ? AND state = ?",
                (STATE_SENDING, reply_body, target, result_json, error, utc_now(), note_id, STATE_RUNNING),
            ).rowcount == 1
        finally:
            conn.close()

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
                                AND busy.state IN ('running','sending'))""",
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
                            result_json=CASE WHEN {RETIRED_REVIEW_SQL} THEN {RETAINED_RESULT_SQL} ELSE result_json END,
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

    def requeue(self, note_id: int, error: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE tasks SET state = ?, last_error = ?, updated_at = ? "
                "WHERE note_id = ?",
                (STATE_QUEUED, error[:2000], utc_now(), note_id),
            )
        finally:
            conn.close()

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
            return {"requeued": running + sending_dry, "needs_review": sending}
        finally:
            conn.close()

    # -- context ----------------------------------------------------------

    def discussion_route(self, task):
        """Use the last actually started route before this MR note, including after cleanup."""
        if task["noteable_type"] != "MergeRequest" or not task["discussion_id"]:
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
                       (state IN ('failed','sending','needs_review') AND json_extract(result_json, '$.workspace_verified')=1))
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


def _task_from_row(row: sqlite3.Row | None, *, attempt_limit_reached: bool = False) -> Task:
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
