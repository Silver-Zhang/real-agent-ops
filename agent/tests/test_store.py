"""Tests for the SQLite store: dedupe, serial claim, recovery."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
import threading
import time
import unittest

from real_agent.store import (
    PROGRESS_EVENT_LIMIT,
    RETAINED_RESULT_SQL,
    STATE_FAILED,
    STATE_NEEDS_REVIEW,
    STATE_QUEUED,
    STATE_REPLIED,
    STATE_SENDING,
    STATE_SIMULATED,
    Store,
)
from tests.support import DISCUSSION_A, make_store, note_payload
from real_agent.events import parse_note_event
from tools.import_task_history import COLUMNS, import_history


def enqueue(store: Store, *, mode: str = "live", **overrides) -> bool:
    event = parse_note_event(note_payload(**overrides))
    return store.enqueue(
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
        mode=mode,
    )


def to_sending(store: Store, note_id: int, *, mode: str = "live") -> None:
    """Drive one task to the state the worker is in when it calls GitLab."""
    enqueue(store, note_id=note_id, note_type="DiffNote", mode=mode)
    store.claim_next(max_attempts=3)
    store.begin_send(note_id, "draft reply")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = make_store()

    def test_issue_publication_waits_for_receipt_without_consuming_another_worker_attempt(self):
        for note in (1, 2):
            enqueue(self.store, note_id=note, noteable_type="Issue", iid=7)
        first = self.store.claim_next(1)
        self.store.issue_publication_checkpoint(first.note_id, defer=True)
        self.assertIsNone(self.store.claim_next(1))
        args = (first.project_id, 7, 1, first.author_id)
        for method, expected in ((self.store.request_stop, "cannot_stop"), (self.store.request_pause, "cannot_pause")):
            self.assertEqual(method(*args, running_allowed=True, noteable_type="Issue"), expected)
        self.store.issue_publication_checkpoint(1)
        self.assertIsNone(self.store.claim_next(1, allow_prepared_delivery=False))
        resumed = self.store.claim_next(1)
        self.assertEqual((resumed.note_id, resumed.attempts, resumed.attempt_limit_reached), (1, 1, False))
        self.store.begin_send(1, "confirmed MR", target="replied", result_json="{}")
        self.store.complete_replied(1, 111, None)
        self.store.issue_publication_checkpoint(1, defer=True)
        self.assertEqual(self.store.get_task(1).state, "replied")
        self.assertEqual(self.store.claim_next(1).note_id, 2)

    def test_deployment_canary_preserves_other_projects_in_queue(self):
        enqueue(self.store, note_id=1, project_id=98)
        enqueue(self.store, note_id=2, project_id=496)
        self.assertEqual(self.store.claim_next(3, 496).note_id, 2)
        self.assertIsNone(self.store.claim_next(3, 496))
        self.assertEqual(self.store.get_task(1).state, "queued")
        self.assertEqual(self.store.claim_next(3).note_id, 1)

    def test_mr_progress_is_bounded_and_scoped_and_survives_restart(self):
        enqueue(self.store, note_id=1, body="@real-agent private fixture prompt")
        enqueue(self.store, note_id=2, iid=2)
        enqueue(self.store, note_id=3, project_id=496)
        enqueue(self.store, note_id=4, mode="dry_run")
        self.store.record_progress(1, "checking_mr")  # still queued
        self.assertEqual(self.store.mr_progress(98, 893)[0]["events"], [])
        self.assertEqual(self.store.claim_next(1).note_id, 1)
        self.assertEqual(self.store.claim_next(1).note_id, 2)
        self.assertEqual(self.store.claim_next(1).note_id, 3)
        for _ in range(PROGRESS_EVENT_LIMIT):
            self.store.record_progress(1, "checking_mr")
            self.store.record_progress(1, "selecting_route")
        self.store.record_progress(1, "waiting_retry", retry=1, retry_at=12345.0, reason="rate_limit")
        self.store.record_progress(1, "waiting_retry", retry=1, retry_at=12345.0, reason="rate_limit")
        self.store.record_progress(2, "running_compute")
        self.store.record_progress(3, "preparing_worker")
        self.store.begin_send(1, "private fixture reply")
        self.store.mark_replied(1, 501)
        self.store.record_progress(1, "running_agent")  # stale update after delivery
        reopened = Store(self.store.path)
        record, = reopened.mr_progress(98, 893)
        self.assertEqual((record["note_id"], record["discussion_id"], record["state"], record["reply_note_id"]),
                         (1, DISCUSSION_A, STATE_REPLIED, 501))
        events = record["events"]
        self.assertEqual(len(events), PROGRESS_EVENT_LIMIT)
        self.assertEqual(events[-2]["stage"], "selecting_route")
        self.assertEqual({k: v for k, v in events[-1].items() if k != "at"},
                         {"stage": "waiting_retry", "retry": 1, "retry_at": 12345.0, "reason": "rate_limit"})
        self.assertNotIn("private fixture", json.dumps(record))
        self.assertEqual(reopened.mr_progress(98, 2)[0]["events"][0]["stage"], "running_compute")
        self.assertEqual(reopened.mr_progress(496, 893)[0]["events"][0]["stage"], "preparing_worker")

    def test_route_survives_restart_and_receipt_retention_and_stays_in_one_live_mr_discussion(self):
        task = dict(project_id=98, noteable_type="MergeRequest", noteable_iid=893, discussion_id=DISCUSSION_A,
                    mode="live", note_id=20)
        route = {"backend": "opencode", "profile": "default", "model": "flash", "effort": "low", "executed": True}
        for n, mode, scope in ((8, "live", {}), (10, "live", {}), (11, "dry_run", {}),
                               (12, "live", {"discussion_id": "b" * 40}), (13, "live", {"iid": 2}),
                               (14, "live", {"project_id": 999}), (15, "live", {}), (21, "live", {})):
            enqueue(self.store, mode=mode, note_id=n, **scope)
            recorded = {**route, "effort": "low" if n == 10 else "high", "executed": n != 15}
            self.store.fail(n, "fixture", json.dumps({"task_route": recorded}))
        # An older delivery is finalized late. Preferences follow note order, not the time of the retry.
        self.store.fail(8, "late", json.dumps({"task_route": {**route, "effort": "high"}}))
        with sqlite3.connect(self.store.path) as db:
            db.execute(f"UPDATE tasks SET workspace_retired=1, result_json={RETAINED_RESULT_SQL} WHERE note_id=10")
        self.assertEqual(Store(self.store.path).discussion_route(task), route)
        self.assertIsNone(self.store.discussion_route({**task, "noteable_type": "Issue"}))
        self.assertIsNone(self.store.discussion_route({**task, "discussion_id": "c" * 40}))
        self.assertIsNone(self.store.discussion_route({**task, "note_id": 8}))

    def test_enqueue_is_idempotent_per_note(self):
        self.assertTrue(enqueue(self.store, note_id=1))
        self.assertFalse(enqueue(self.store, note_id=1))
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_duplicate_delivery_keeps_single_row(self):
        for _ in range(5):
            enqueue(self.store, note_id=2)
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_offline_mock_history_deduplicates_without_becoming_worker_lineage(self):
        source = Path(self.store.path).with_name("retired.sqlite3")
        seed = make_store(str(source.parent / "seed"))
        enqueue(seed, note_id=7)
        seed.claim_next(3)
        seed.begin_send(7, "historical reply")
        seed.complete_replied(7, 70)
        enqueue(seed, note_id=8, mode="dry_run")
        seed.claim_next(3)
        seed.begin_send(8, "historical rehearsal")
        seed.mark_simulated(8)
        with sqlite3.connect(source) as db:
            db.execute("ATTACH DATABASE ? AS fixture", (seed.path,))
            db.execute("CREATE TABLE tasks AS SELECT " + ",".join(COLUMNS) + " FROM fixture.tasks")
        summary = import_history(source, self.store.path)
        self.assertEqual((summary["would_import"], self.store.get_task(7)), (2, None))
        enqueue(self.store, note_id=8)
        with self.assertRaisesRegex(ValueError, "conflicting note"):
            import_history(source, self.store.path, apply=True)
        self.assertIsNone(self.store.get_task(7))
        destination = make_store(str(source.parent / "new"))
        self.assertEqual(import_history(source, destination.path, apply=True)["imported"], 2)
        self.assertEqual(import_history(source, destination.path, apply=True)["already_imported"], 2)
        self.assertFalse(enqueue(destination, note_id=7))
        self.assertEqual(destination.get_task(7).reply_note_id, 70)
        self.assertEqual(destination.get_task(8).state, STATE_SIMULATED)
        self.assertEqual(destination.prior_notes(destination.get_task(8)), ((), None))
        self.assertEqual(destination.pending_deliveries(), [])
        self.assertIsNone(destination.claim_next(3))

    def test_claim_is_exclusive(self):
        enqueue(self.store, note_id=10)
        enqueue(self.store, note_id=11)

        first = self.store.claim_next(max_attempts=3)
        self.assertIsNotNone(first)
        self.assertEqual(first.note_id, 10)
        self.assertEqual(first.state, "running")

        self.assertIsNone(self.store.claim_next(max_attempts=3))
        self.store.fail(first.note_id, "finished fixture")
        second = self.store.claim_next(max_attempts=3)
        self.assertIsNotNone(second)
        self.assertEqual(second.note_id, 11)
        self.assertNotEqual(second.note_id, first.note_id)

        self.assertIsNone(self.store.claim_next(max_attempts=3))

    def test_claim_returns_exhausted_task_for_failure_delivery_only(self):
        enqueue(self.store, note_id=20)
        task = self.store.claim_next(max_attempts=1)
        self.assertEqual(task.note_id, 20)
        self.store.requeue(20, "boom")

        exhausted = self.store.claim_next(max_attempts=1)
        self.assertTrue(exhausted.attempt_limit_reached)
        self.assertEqual((exhausted.state, exhausted.attempts), ("running", 1))
        self.assertIsNone(self.store.claim_next(max_attempts=1))

    def test_recovery_requeues_running(self):
        enqueue(self.store, note_id=30)
        self.store.claim_next(max_attempts=3)
        result = self.store.recover_inflight()
        self.assertEqual(result["requeued"], 1)
        self.assertEqual(self.store.get_task(30).state, STATE_QUEUED)

    def test_recovery_parks_sending(self):
        enqueue(self.store, note_id=31)
        self.store.claim_next(max_attempts=3)
        self.store.begin_send(31, "about to post")
        result = self.store.recover_inflight()
        self.assertEqual(result["needs_review"], 1)
        task = self.store.get_task(31)
        self.assertEqual(task.state, STATE_NEEDS_REVIEW)
        self.assertEqual(task.reply_body, "about to post")
        # parked tasks are never re-claimed automatically
        self.assertIsNone(self.store.claim_next(max_attempts=10))

    def test_reply_records_note_id(self):
        enqueue(self.store, note_id=40)
        self.store.claim_next(max_attempts=3)
        self.store.begin_send(40, "body")
        self.store.mark_replied(40, 999)
        task = self.store.get_task(40)
        self.assertEqual(task.state, STATE_REPLIED)
        self.assertEqual(task.reply_note_id, 999)

    def test_reply_allows_missing_note_id_for_dry_run(self):
        enqueue(self.store, note_id=41)
        self.store.claim_next(max_attempts=3)
        self.store.begin_send(41, "body")
        self.store.mark_replied(41, None)
        self.assertIsNone(self.store.get_task(41).reply_note_id)
        self.assertEqual(self.store.get_task(41).state, STATE_REPLIED)

    def test_begin_send_only_from_running(self):
        enqueue(self.store, note_id=50)
        self.store.begin_send(50, "should be ignored")
        task = self.store.get_task(50)
        self.assertEqual(task.state, STATE_QUEUED)
        self.assertIsNone(task.reply_body)

    def test_sessions_are_per_noteable_and_counted(self):
        session = self.store.touch_session(key="98:MergeRequest:893", project_id=98,
                                           noteable_type="MergeRequest", noteable_iid=893)
        self.assertEqual(session.turns, 1)
        session = self.store.touch_session(key="98:MergeRequest:893", project_id=98,
                                           noteable_type="MergeRequest", noteable_iid=893)
        self.assertEqual(session.turns, 2)
        other = self.store.get_session("98:MergeRequest:894")
        self.assertIsNone(other)

    def test_workspace_is_keyed_by_noteable(self):
        workspace = self.store.touch_workspace(key="98:MergeRequest:893", project_id=98,
                                               noteable_type="MergeRequest",
                                               noteable_iid=893, path="/srv/agent/ws")
        self.assertEqual(workspace.path, "/srv/agent/ws")
        same = self.store.touch_workspace(key="98:MergeRequest:893", project_id=98,
                                          noteable_type="MergeRequest",
                                          noteable_iid=893, path=None)
        self.assertEqual(same.path, "/srv/agent/ws")

    def test_stats_and_ignored_reasons(self):
        enqueue(self.store, note_id=60)
        self.store.record_ignored(delivery_uuid="u1", note_id=61,
                                  project_path="lab/sample", reason="no_mention")
        self.assertEqual(self.store.stats().get(STATE_QUEUED), 1)
        self.assertEqual(self.store.ignored_reasons().get("no_mention"), 1)

    def test_body_is_stored_verbatim(self):
        body = "@real-agent line1\n\n```\ncode\n```"
        enqueue(self.store, note_id=70, body=body)
        self.assertEqual(self.store.get_task(70).body, body)

    # -- dry-run semantics ------------------------------------------------

    def test_run_mode_is_persisted(self):
        event = parse_note_event(note_payload(note_id=80))
        self.store.enqueue(
            note_id=event.note_id, project_id=event.project_id,
            project_path=event.project_path, noteable_type=event.noteable_type,
            noteable_iid=event.noteable_iid, discussion_id=event.discussion_id,
            author_id=event.author_id, author_username=event.author_username,
            note_type=event.note_type, body=event.body,
            session_key=event.session_key, workspace_key=event.workspace_key,
            delivery_uuid=None, mode="dry_run",
        )
        self.assertEqual(self.store.get_task(80).mode, "dry_run")

    def test_simulated_is_not_a_reply(self):
        enqueue(self.store, note_id=81)
        self.store.claim_next(max_attempts=3)
        self.store.begin_send(81, "would have said this")
        self.store.mark_simulated(81)
        task = self.store.get_task(81)
        self.assertEqual(task.state, STATE_SIMULATED)
        self.assertIsNone(task.reply_note_id)
        self.assertEqual(task.reply_body, "would have said this")
        self.assertEqual(self.store.stats().get(STATE_REPLIED), None)

    def test_recovery_requeues_dry_run_sending(self):
        event = parse_note_event(note_payload(note_id=82))
        self.store.enqueue(
            note_id=82, project_id=event.project_id, project_path=event.project_path,
            noteable_type=event.noteable_type, noteable_iid=event.noteable_iid,
            discussion_id=event.discussion_id, author_id=event.author_id,
            author_username=event.author_username, note_type=event.note_type,
            body=event.body, session_key=event.session_key,
            workspace_key=event.workspace_key, delivery_uuid=None, mode="dry_run",
        )
        self.store.claim_next(max_attempts=3)
        self.store.begin_send(82, "draft")
        result = self.store.recover_inflight()
        self.assertEqual(result["requeued"], 1)
        self.assertEqual(result["needs_review"], 0)
        self.assertEqual(self.store.get_task(82).state, STATE_QUEUED)

    def test_recovery_parks_live_sending_even_next_to_dry_run(self):
        enqueue(self.store, note_id=83)  # live
        event = parse_note_event(note_payload(note_id=84, iid=894))
        self.store.enqueue(
            note_id=84, project_id=event.project_id, project_path=event.project_path,
            noteable_type=event.noteable_type, noteable_iid=event.noteable_iid,
            discussion_id=event.discussion_id, author_id=event.author_id,
            author_username=event.author_username, note_type=event.note_type,
            body=event.body, session_key=event.session_key,
            workspace_key=event.workspace_key, delivery_uuid=None, mode="dry_run",
        )
        self.store.claim_next(max_attempts=3)
        self.store.begin_send(83, "live draft")
        self.store.claim_next(max_attempts=3)
        self.store.begin_send(84, "dry draft")
        result = self.store.recover_inflight()
        self.assertEqual(result["needs_review"], 1)
        self.assertEqual(result["requeued"], 1)
        self.assertEqual(self.store.get_task(83).state, STATE_NEEDS_REVIEW)
        self.assertEqual(self.store.get_task(84).state, STATE_QUEUED)

    def test_schema_migration_adds_mode_column(self):
        import sqlite3
        path = self.store.path
        conn = sqlite3.connect(path)
        conn.execute("ALTER TABLE tasks DROP COLUMN mode")
        conn.commit()
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
        self.assertNotIn("mode", columns)
        conn.close()

        reopened = Store(path)
        enqueue(reopened, note_id=85)
        self.assertEqual(reopened.get_task(85).mode, "live")

    # -- atomic completion (the replied/turn race) -------------------------

    def test_complete_replied_counts_the_turn(self):
        to_sending(self.store, 90)
        self.assertTrue(self.store.complete_replied(90, 7001, "exec-session"))
        task = self.store.get_task(90)
        self.assertEqual(task.state, STATE_REPLIED)
        self.assertEqual(task.reply_note_id, 7001)
        session = self.store.get_session(f"98:MergeRequest:893:{DISCUSSION_A}")
        self.assertEqual(session.turns, 1)
        self.assertEqual(session.executor_session_id, "exec-session")

    def test_complete_replied_is_exactly_once(self):
        to_sending(self.store, 91)
        self.assertTrue(self.store.complete_replied(91, 7002))
        self.assertFalse(self.store.complete_replied(91, 7003))
        self.assertEqual(self.store.get_session(f"98:MergeRequest:893:{DISCUSSION_A}").turns, 1)
        self.assertEqual(self.store.get_task(91).reply_note_id, 7002)

    def test_complete_replied_requires_sending_state(self):
        enqueue(self.store, note_id=92)
        self.assertFalse(self.store.complete_replied(92, 7004))
        self.assertEqual(self.store.get_task(92).state, STATE_QUEUED)
        self.assertIsNone(self.store.get_session(f"98:MergeRequest:893:{DISCUSSION_A}"))

    def test_recovered_task_cannot_count_a_turn(self):
        to_sending(self.store, 93)
        self.store.recover_inflight()          # -> needs_review
        self.assertFalse(self.store.complete_replied(93, 7005))
        self.assertIsNone(self.store.get_session(f"98:MergeRequest:893:{DISCUSSION_A}"))
        self.assertEqual(self.store.get_task(93).state, STATE_NEEDS_REVIEW)

    def test_restart_after_reply_does_not_double_count(self):
        to_sending(self.store, 94)
        self.assertTrue(self.store.complete_replied(94, 7006))
        self.store.recover_inflight()
        self.assertFalse(self.store.complete_replied(94, 7007))
        self.assertEqual(self.store.get_session(f"98:MergeRequest:893:{DISCUSSION_A}").turns, 1)

    def test_reader_never_sees_replied_with_a_stale_turn(self):
        """A reply must not be visible before the turn was counted."""
        for index in range(20):
            note_id = 600 + index
            to_sending(self.store, note_id)

            violations: list[tuple[int, int]] = []
            observations: list[int] = []
            stop = threading.Event()

            def reader(nid=note_id, out=violations, seen=observations, flag=stop):
                while not flag.is_set():
                    # Read the task snapshot first, then the session: a later read
                    # must already include whatever the snapshot showed. Reading
                    # the other way round would report a false positive.
                    tasks = self.store.list_tasks()
                    task = next((t for t in tasks if t.note_id == nid), None)
                    replied = sum(1 for t in tasks if t.state == STATE_REPLIED)
                    session = self.store.get_session(f"98:MergeRequest:893:{DISCUSSION_A}")
                    turns = session.turns if session else 0
                    if replied > turns:
                        out.append((replied, turns))
                    if task is not None and task.state == STATE_REPLIED:
                        seen.append(turns)

            thread = threading.Thread(target=reader, daemon=True)
            thread.start()
            self.assertTrue(self.store.complete_replied(note_id, 8000 + index, "s"))

            deadline = time.time() + 2.0
            while not observations and time.time() < deadline:
                time.sleep(0.001)
            stop.set()
            thread.join(timeout=2)

            self.assertTrue(observations, "reader never observed the reply")
            self.assertEqual(violations, [], "replied was visible before the turn was counted")
            self.assertEqual(set(observations), {index + 1})



if __name__ == "__main__":
    unittest.main()
