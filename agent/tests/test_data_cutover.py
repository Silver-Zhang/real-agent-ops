import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from real_agent.store import Store
from tests.gitsupport import Origin, git
from tests.test_store import enqueue
from tools.import_task_history import COLUMNS
from tools.migrate_control import move_state, worktrees


class DataCutoverTests(unittest.TestCase):
    def test_linked_git_and_sqlite_history_survive_cutover_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, new = root / "r3", root / "state"
            tasks = old / "tasks"
            bare = tasks / "repos/496.git"
            checkout = tasks / "workspaces/496/1/src"
            origin = Origin(root / "upstream")
            bare.parent.mkdir(parents=True)
            checkout.parent.mkdir(parents=True)
            git("clone", "--bare", origin.url, str(bare), cwd=root)
            git("worktree", "add", "--detach", str(checkout), "main", cwd=bare)
            (checkout / "retained").write_text("private old bytes")
            (tasks / "owner.lock").touch()
            (tasks / "jobs").mkdir()
            business = Store(str(old / "database/agent.sqlite3"))
            enqueue(business, note_id=51339)
            business.mark_needs_review(51339, "known prior fence")
            historical = Store(str(root / "seed.sqlite3"))
            enqueue(historical, note_id=101)
            historical.claim_next(3)
            historical.begin_send(101, "old reply")
            historical.complete_replied(101, 102)
            mock_db = root / "mock.sqlite3"
            with sqlite3.connect(mock_db) as conn:
                conn.execute("ATTACH DATABASE ? AS fixture", (historical.path,))
                conn.execute("CREATE TABLE tasks AS SELECT " + ",".join(COLUMNS) + " FROM fixture.tasks")
                conn.execute("CREATE TABLE ignored(id INTEGER)")
                conn.execute("INSERT INTO ignored VALUES (91)")
            before = worktrees(old)
            move_state("check", "control", old, new, mock_db, allowed_notes=[51339])
            self.assertTrue(old.exists())
            move_state("apply", "control", old, new, mock_db, allowed_notes=[51339])
            move_state("apply", "control", old, new, mock_db, allowed_notes=[51339])
            self.assertEqual(worktrees(new), before)
            self.assertFalse(old.exists())
            migrated = Store(str(new / "database/agent.sqlite3"))
            self.assertEqual(migrated.get_task(101).reply_note_id, 102)
            self.assertEqual(migrated.get_task(51339).state, "needs_review")
            enqueue(migrated, note_id=150)
            with self.assertRaisesRegex(ValueError, "unfinished"):
                move_state("rollback", "control", old, new, mock_db, allowed_notes=[51339])
            migrated.fail(150, "later new work")
            move_state("rollback", "control", old, new, mock_db, allowed_notes=[51339])
            self.assertEqual(worktrees(old), before)
            self.assertEqual(business.get_task(150).last_error, "later new work")
            self.assertEqual((checkout / "retained").read_text(), "private old bytes")
            with sqlite3.connect((old / "history/retired-mock.sqlite3").as_uri() + "?mode=ro", uri=True) as conn:
                self.assertEqual(conn.execute("SELECT id FROM ignored").fetchall(), [(91,)])

    def test_runtime_move_refuses_live_lease_and_keeps_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, new = Path(tmp) / "old", Path(tmp) / "new"
            (old / "tasks").mkdir(parents=True)
            (old / "environments/k").mkdir(parents=True)
            (old / "owner.lock").touch()
            state = old / "environments/k/environment.json"
            state.write_text(json.dumps({"status": "running", "lease": "note-1", "id": "container"}))
            with self.assertRaisesRegex(ValueError, "not released"):
                move_state("apply", "runtime", old, new)
            state.write_text(json.dumps({"status": "destroyed", "lease": None, "id": None}))
            move_state("apply", "runtime", old, new)
            (new / "service.log").write_bytes(b"new activity")
            move_state("rollback", "runtime", old, new)
            self.assertEqual((old / "service.log").read_bytes(), b"new activity")
