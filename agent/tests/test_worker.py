"""Tests for the serial worker."""

from __future__ import annotations

import json
import threading
import unittest
from unittest import mock

from real_agent.executor import ExecutionContext, ExecutionResult, ExecutionStatus, ExecutorError, ExecutorNeedsReview, MockExecutor
from real_agent.gitlab import GitLabClient, GitLabReplyRefused, RecordingTransport
from real_agent.ingress import Ingress
from real_agent.store import (
    STATE_FAILED,
    STATE_NEEDS_REVIEW,
    STATE_QUEUED,
    STATE_REPLIED,
    STATE_SIMULATED,
    Store,
)
from real_agent.worker import Worker
from tests.support import DISCUSSION_A, encoded, headers, make_config, make_store, note_payload

SOURCE = "192.0.2.42"


class FailingExecutor:
    name = "failing"

    def __init__(self):
        self.calls = 0

    def execute(self, context: ExecutionContext) -> ExecutionResult:
        self.calls += 1
        raise RuntimeError("executor exploded")


class RecordingExecutor(MockExecutor):
    name = "recording"

    def __init__(self):
        self.contexts: list[ExecutionContext] = []

    def execute(self, context: ExecutionContext) -> ExecutionResult:
        self.contexts.append(context)
        return ExecutionResult(body=f"reply for {context.task.note_id}",
                               executor_session_id="session-xyz")


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.config = make_config()
        self.store = make_store()
        self.ingress = Ingress(self.config, self.store)
        self.transport = RecordingTransport()

    def enqueue(self, note_id: int, **overrides) -> None:
        status, _ = self.ingress.handle(headers(), encoded(note_payload(note_id=note_id, **overrides)), SOURCE)
        self.assertEqual(status, 200)

    def make_worker(self, executor=None, *, dry_run=False, gitlab=None):
        client = gitlab
        if client is None and not dry_run:
            client = GitLabClient(base_url="https://gitlab.example.invalid",
                                  token="t", transport=self.transport)
        return Worker(store=self.store, executor=executor or MockExecutor(),
                      gitlab=client, max_attempts=3, dry_run=dry_run,
                      poll_interval=0.01)

    def test_processes_one_task_and_replies_into_its_discussion(self):
        self.enqueue(2001, note_type="DiffNote", discussion_id=DISCUSSION_A)
        worker = self.make_worker()

        self.assertTrue(worker.process_one())
        self.assertFalse(worker.process_one())

        task = self.store.get_task(2001)
        self.assertEqual(task.state, STATE_REPLIED)
        self.assertEqual(task.reply_note_id, 1001)

        self.assertEqual(len(self.transport.requests), 1)
        request = self.transport.requests[0]
        self.assertIn("/projects/98/merge_requests/893/discussions/", request["url"])
        self.assertIn(DISCUSSION_A, request["url"])
        self.assertTrue(request["url"].endswith("/notes"))
        self.assertEqual(request["headers"]["PRIVATE-TOKEN"], "t")
        self.assertIn("2001", request["body"].decode())

    def test_running_pause_resumes_frozen_reply_without_another_execution(self):
        self.enqueue(2001, discussion_id=DISCUSSION_A)
        self.enqueue(2002)
        entered, release = threading.Event(), threading.Event()

        class HoldingExecutor(RecordingExecutor):
            def execute(self, context):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError
                return super().execute(context)

        executor = HoldingExecutor()
        worker = self.make_worker(executor)
        consumer = threading.Thread(target=worker.process_one)
        consumer.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assertEqual(self.store.request_pause(98, 893, 2001, 7, running_allowed=True), "pausing")
            self.assertEqual(self.store.get_task(2001).state, "running")
        finally:
            release.set()
            consumer.join(5)
        paused = self.store.get_task(2001)
        self.assertEqual(paused.state, "paused")
        self.assertEqual(len(executor.contexts), 1)
        self.assertEqual(self.transport.requests, [])
        self.assertIn("reply for 2001", paused.reply_body)
        self.assertEqual(json.loads(paused.result_json)["executor_session_id"], "session-xyz")
        # A delayed Webhook can arrive after the active task was parked.
        self.enqueue(2000)
        self.store = Store(self.store.path)
        self.assertEqual(self.store.recover_inflight(), {"requeued": 0, "needs_review": 0})
        self.assertIsNone(self.store.claim_next(3))
        self.assertEqual(self.store.resume_paused(98, 893, 2001), "queued")
        self.assertFalse(self.make_worker(dry_run=True).process_one())
        self.assertTrue(self.make_worker(executor).process_one())
        self.assertEqual(self.store.get_task(2000).state, STATE_QUEUED)
        self.assertEqual(self.store.get_task(2002).state, STATE_QUEUED)
        sent = self.store.get_task(2001)
        self.assertEqual((sent.state, sent.reply_note_id, sent.attempts), (STATE_REPLIED, 1001, 1))
        self.assertEqual(self.store.get_session(sent.session_key).executor_session_id, "session-xyz")
        self.assertEqual(len(executor.contexts), 1)
        request, = self.transport.requests
        self.assertEqual(json.loads(request["body"])["body"], paused.reply_body)

    def test_interrupted_uncertain_executor_never_retries_or_emits_a_notice(self):
        failures = [
            RuntimeError("worker disconnected"),
            ExecutorError("retryable failure"),
            ExecutorError("permanent failure", retryable=False),
            ExecutorNeedsReview("artifact uncertain"),
            ExecutionResult(status=ExecutionStatus.FAILED, retryable=True),
            ExecutionResult(status=ExecutionStatus.FAILED, retryable=False),
        ]
        for index, action in enumerate(("pause", "stop")):
            for offset, failure in enumerate(failures):
                with self.subTest(action=action, failure=failure):
                    note_id = index * len(failures) + offset + 2100
                    self.enqueue(note_id)
                    request = getattr(self.store, f"request_{action}")

                    class InterruptedExecutor(RecordingExecutor):
                        def execute(executor, context):
                            expected = "pausing" if action == "pause" else "stopping"
                            self.assertEqual(request(98, 893, note_id, 7, running_allowed=True), expected)
                            if isinstance(failure, Exception):
                                raise failure
                            return failure

                    worker = self.make_worker(InterruptedExecutor())
                    self.assertTrue(worker.process_one())
                    self.assertFalse(worker.process_one())
                    task = self.store.get_task(note_id)
                    self.assertEqual((task.state, task.attempts, task.send_target), (STATE_NEEDS_REVIEW, 1, None))
                    self.assertEqual(self.store.resume_paused(98, 893, note_id), "cannot_resume")
                    self.assertFalse(self.store.pause_requested(note_id))
        self.assertEqual(self.transport.requests, [])

    def test_five_consumers_keep_sixth_mr_and_same_mr_waiting(self):
        arrived, release = threading.Barrier(6), threading.Event()

        class HoldingExecutor(MockExecutor):
            def execute(self, context):
                arrived.wait(timeout=5)
                if not release.wait(5):
                    raise TimeoutError
                return ExecutionResult(body="done")

        self.enqueue(2001, iid=1)
        self.enqueue(2002, iid=1, discussion_id="other-discussion")
        for offset in range(5):
            self.enqueue(2003 + offset, iid=2 + offset)
        workers = [self.make_worker(HoldingExecutor(), dry_run=True) for _ in range(5)]
        threads = [threading.Thread(target=worker.process_one) for worker in workers]
        for thread in threads:
            thread.start()
        try:
            arrived.wait(timeout=5)
            self.assertEqual({task.note_id for task in self.store.list_tasks() if task.state == "running"},
                             {2001, 2003, 2004, 2005, 2006})
            self.assertEqual({task.note_id for task in self.store.list_tasks() if task.state == STATE_QUEUED},
                             {2002, 2007})
        finally:
            release.set()
            for thread in threads:
                thread.join(6)
        self.assertTrue(self.make_worker(dry_run=True).process_one())
        self.assertEqual(self.store.get_task(2002).state, STATE_SIMULATED)

    def test_issue_reply_uses_issue_endpoint(self):
        self.ingress.config = make_config(executor_name="worker", allowed_projects=("98",), worker_settings={"projects": {
            "98": {"path": "lab/sample", "allow_issue_tasks": True},
        }})
        self.enqueue(2002, noteable_type="Issue", iid=512)
        worker = self.make_worker()
        self.assertTrue(worker.process_one())
        self.assertIn("/projects/98/issues/512/discussions/", self.transport.requests[0]["url"])

    def test_dry_run_does_not_call_gitlab(self):
        self.enqueue(2003)
        worker = self.make_worker(dry_run=True)
        worker.process_one()
        self.assertEqual(len(self.transport.requests), 0)
        task = self.store.get_task(2003)
        self.assertEqual(task.state, STATE_SIMULATED)
        self.assertIsNone(task.reply_note_id)
        self.assertEqual(self.store.stats().get(STATE_REPLIED), None)

    def test_task_recorded_as_dry_run_is_simulated_even_if_worker_is_live(self):
        dry_config = make_config(dry_run=True)
        dry_ingress = Ingress(dry_config, self.store)
        dry_ingress.handle(headers(), encoded(note_payload(note_id=2020)), SOURCE)
        self.assertEqual(self.store.get_task(2020).mode, "dry_run")

        worker = self.make_worker()  # worker itself is not in dry-run
        worker.process_one()

        task = self.store.get_task(2020)
        self.assertEqual(task.state, STATE_SIMULATED)
        self.assertEqual(len(self.transport.requests), 0)

    def test_simulated_task_is_not_claimed_again(self):
        self.enqueue(2021)
        worker = self.make_worker(dry_run=True)
        worker.process_one()
        self.assertEqual(self.store.get_task(2021).state, STATE_SIMULATED)
        self.assertFalse(worker.process_one())
        self.assertEqual(len(self.transport.requests), 0)

    def test_executor_error_requeues_then_fails(self):
        self.enqueue(2004)
        executor = FailingExecutor()
        worker = self.make_worker(executor=executor)

        worker.process_one()
        task = self.store.get_task(2004)
        self.assertEqual(task.state, STATE_QUEUED)
        self.assertEqual(task.attempts, 1)
        self.assertIn("executor exploded", task.last_error)

        worker.process_one()
        worker.process_one()
        task = self.store.get_task(2004)
        self.assertEqual(task.state, STATE_FAILED)
        self.assertEqual(task.attempts, 3)
        self.assertEqual(len(self.transport.requests), 1)
        self.assertNotIn("executor exploded", task.reply_body)
        self.assertIsNotNone(task.reply_note_id)

    def test_reply_failure_parks_task_for_review(self):
        self.enqueue(2005)
        transport = RecordingTransport(responses=[(500, b'{"message":"boom"}')])
        client = GitLabClient(base_url="https://gitlab.example.invalid", token="t",
                              transport=transport)
        worker = self.make_worker(gitlab=client)

        worker.process_one()
        task = self.store.get_task(2005)
        self.assertEqual(task.state, STATE_NEEDS_REVIEW)
        self.assertTrue(task.reply_body)
        # never retried automatically
        self.assertFalse(worker.process_one())
        self.assertEqual(len(transport.requests), 1)

    def test_lost_post_receipt_is_reconciled_in_discussion_without_duplicate(self):
        self.enqueue(2100)
        records = []
        methods = []

        def transport(method, url, headers, body, timeout):
            methods.append(method)
            if method == "POST":
                posted = json.loads(body)["body"]
                records.extend([{"id": 2110, "author": {"id": 7}, "body": posted},
                                {"id": 2111, "author": {"id": 42}, "body": posted}])
                raise TimeoutError("lost reply receipt")
            if url.endswith("/user"):
                return 200, b'{"id":42}'
            self.assertTrue(url.endswith("/discussions/" + DISCUSSION_A))
            return 200, json.dumps({"id": DISCUSSION_A, "notes": records}).encode()

        executor = RecordingExecutor()
        worker = self.make_worker(executor, gitlab=GitLabClient("https://fixture.invalid", "t", transport=transport))
        worker.process_one()
        self.assertEqual(self.store.get_task(2100).state, STATE_NEEDS_REVIEW)
        worker.reconcile_deliveries()
        worker.reconcile_deliveries()
        completed = self.store.get_task(2100)
        self.assertEqual((completed.state, completed.reply_note_id), (STATE_REPLIED, 2111))
        self.assertEqual(self.store.get_session(completed.session_key).turns, 1)
        self.assertEqual(methods, ["POST", "GET", "GET"])
        self.assertEqual(len(executor.contexts), 1)

    def test_known_rejection_can_retry_delivery_but_uncertain_absence_never_reposts(self):
        for note, code in ((2200, 429), (2201, 500)):
            with self.subTest(status=code):
                self.enqueue(note)
                transport = RecordingTransport([(code, b'{}'), (200, b'{"id":42}'),
                    (200, json.dumps({"id": DISCUSSION_A, "notes": []}).encode()), (201, b'{"id":2300}')])
                executor = RecordingExecutor()
                worker = self.make_worker(executor, gitlab=GitLabClient("https://fixture.invalid", "t", transport=transport))
                self.assertTrue(worker.process_one())
                worker.reconcile_deliveries()
                task = self.store.get_task(note)
                methods = [r["method"] for r in transport.requests]
                if code == 429:
                    self.assertEqual((task.state, task.reply_note_id), (STATE_REPLIED, 2300))
                    self.assertEqual(methods, ["POST", "GET", "GET", "POST"])
                else:
                    self.assertEqual((task.state, task.reply_note_id), (STATE_NEEDS_REVIEW, None))
                    self.assertEqual(methods, ["POST", "GET", "GET"])
                self.assertEqual(len(executor.contexts), 1)

    def test_retried_rejection_keeps_newer_session_and_both_receipts(self):
        for note in (2210, 2220):
            self.enqueue(note, discussion_id=DISCUSSION_A)
        transport = RecordingTransport([
            (429, b'{}'), (201, b'{"id":2320}'), (200, b'{"id":42}'),
            (200, json.dumps({"id": DISCUSSION_A, "notes": []}).encode()), (201, b'{"id":2310}'),
        ])
        executor = RecordingExecutor()
        worker = self.make_worker(executor, gitlab=GitLabClient("https://fixture.invalid", "t", transport=transport))
        worker.reconcile = False
        with mock.patch.object(executor, "execute", side_effect=[
                ExecutionResult(body="older reply", executor_session_id="ses_older"),
                ExecutionResult(body="newer reply", executor_session_id="ses_newer"),
        ]):
            self.assertTrue(worker.process_one())
            self.assertTrue(worker.process_one())
        older = self.store.get_task(2210)
        self.assertTrue(older.send_rejected)
        self.assertEqual(self.store.get_session(older.session_key).executor_session_id, "ses_newer")
        worker.reconcile_deliveries()
        self.assertEqual(self.store.get_task(2210).reply_note_id, 2310)
        self.assertEqual(self.store.get_task(2220).reply_note_id, 2320)
        session = self.store.get_session(older.session_key)
        self.assertEqual((session.executor_session_id, session.turns), ("ses_newer", 2))

    def test_mcp_reply_preserves_commands_in_a_quoted_fenced_block(self):
        self.enqueue(2202)
        executor = RecordingExecutor()
        worker = self.make_worker(executor)
        worker.reply_worker = mock.Mock()
        worker.reply_worker.send.return_value = 2302
        body = "Run this:\n\n```sh\n/workspace/output --check\n  /workspace/report\n```"
        with mock.patch.object(executor, "execute", return_value=ExecutionResult(body=body)):
            self.assertTrue(worker.process_one())
        sent = worker.reply_worker.send.call_args.args[1]
        self.assertEqual(sent, "> Run this:\n>\n> ```sh\n> /workspace/output --check\n"
                               ">   /workspace/report\n> ```\n\n"
                               "<!-- real-agent:note-2202 -->")
        task = self.store.get_task(2202)
        self.assertEqual((task.reply_body, task.reply_note_id), (sent, 2302))
        self.assertEqual(self.transport.requests, [])

    def test_mcp_permanent_refusal_keeps_evidence_without_a_pending_send(self):
        self.enqueue(2203)
        worker = self.make_worker(RecordingExecutor())
        worker.reply_worker = mock.Mock()
        worker.reply_worker.send.side_effect = GitLabReplyRefused("GitLab MCP rejected the reply (HTTP 403)")
        self.assertTrue(worker.process_one())
        task = self.store.get_task(2203)
        self.assertEqual((task.state, task.reply_note_id, task.send_target), (STATE_NEEDS_REVIEW, None, None))
        self.assertIn("HTTP 403", task.last_error)
        self.assertIn("real-agent:note-2203", task.reply_body)
        worker.reconcile_deliveries()
        worker.reply_worker.send.assert_called_once()
        self.assertEqual(self.transport.requests, [])

    def test_reply_keeps_one_platform_route_footer(self):
        self.enqueue(2204)
        worker = self.make_worker(RecordingExecutor())
        worker.reply_worker = mock.Mock()
        worker.reply_worker.send.return_value = 2304
        footer = "本轮执行 · Claude Code · deepseek-flash · 推理强度 xhigh"
        result = ExecutionResult(body=f"已完成。\n\n{footer}\n\n{footer}",
                                 metadata={"task_route": {"backend": "claude-code", "model": "deepseek-flash",
                                                          "effort": "xhigh"}})
        with mock.patch.object(worker.executor, "execute", return_value=result):
            self.assertTrue(worker.process_one())
        self.assertEqual(worker.reply_worker.send.call_args.args[1],
                         f"已完成。\n\n{footer}\n\n<!-- real-agent:note-2204 -->")

    def test_session_turn_is_incremented_per_task(self):
        self.enqueue(2006, note_type="DiffNote")
        self.enqueue(2007, note_type="DiffNote")
        executor = RecordingExecutor()
        worker = self.make_worker(executor=executor)

        worker.process_one()
        worker.process_one()

        self.assertEqual([c.turn for c in executor.contexts], [1, 2])
        session = self.store.get_session(f"98:MergeRequest:893:{DISCUSSION_A}")
        self.assertEqual(session.executor_session_id, "session-xyz")
        self.assertEqual(session.turns, 2)

    def test_different_notes_get_their_own_task_rows(self):
        self.enqueue(2008, note_type="DiffNote")
        self.enqueue(2009, note_type="DiffNote")
        worker = self.make_worker()
        worker.process_one()
        worker.process_one()
        tasks = self.store.list_tasks()
        self.assertEqual([t.note_id for t in tasks], [2008, 2009])
        self.assertEqual(len(self.transport.requests), 2)

    def test_workspace_is_created_once_per_noteable(self):
        self.enqueue(2010, note_type="DiffNote")
        self.enqueue(2011, note_type="DiffNote")
        worker = self.make_worker()
        worker.process_one()
        worker.process_one()
        # both tasks share one workspace key
        self.assertEqual(self.store.get_task(2010).workspace_key,
                         self.store.get_task(2011).workspace_key)

    def test_recovery_requeues_running_task(self):
        self.enqueue(2012)
        self.store.claim_next(max_attempts=3)  # simulate a crash mid-run
        self.store.recover_inflight()
        worker = self.make_worker()
        worker.process_one()
        self.assertEqual(self.store.get_task(2012).state, STATE_REPLIED)

    def test_recovery_after_last_attempt_only_delivers_failure_to_original_discussion(self):
        self.enqueue(2400)
        self.store.claim_next(1)
        self.store.fail(2400, "old failure without receipt")
        historical = self.store.get_task(2400)
        self.enqueue(2401, note_type="DiffNote", body="@real-agent private fixture text")
        self.store.claim_next(1)
        self.store = Store(self.store.path)
        self.store.recover_inflight()
        # A second crash during the notice-only claim must still cost no attempt.
        self.assertTrue(self.store.claim_next(1).attempt_limit_reached)
        self.store.recover_inflight()
        executor = RecordingExecutor()
        self.transport = RecordingTransport([(201, b'{"id":2402}')])
        worker = self.make_worker(executor)
        worker.max_attempts = 1
        self.assertTrue(worker.process_one())
        self.store.recover_inflight()
        self.assertFalse(worker.process_one())

        task = self.store.get_task(2401)
        self.assertEqual((task.state, task.attempts, task.reply_note_id), (STATE_FAILED, 1, 2402))
        self.assertEqual(executor.contexts, [])
        self.assertEqual(len(self.transport.requests), 1)
        req, = self.transport.requests
        self.assertTrue(req["url"].endswith("/discussions/" + DISCUSSION_A + "/notes"))
        self.assertEqual(json.loads(req["body"])["body"], task.reply_body)
        self.assertIn("<!-- real-agent:note-2401 -->", task.reply_body)
        self.assertIn("执行次数已达上限", task.reply_body)
        self.assertNotIn("private fixture text", task.reply_body)
        self.assertEqual(self.store.get_task(2400), historical)

    def test_exhausted_recovery_respects_both_dry_run_controls(self):
        for note, task_dry in ((2410, True), (2411, False)):
            with self.subTest(task_dry=task_dry):
                ingress = Ingress(make_config(dry_run=task_dry), self.store)
                ingress.handle(headers(), encoded(note_payload(note_id=note)), SOURCE)
                self.store.claim_next(1)
                self.store.recover_inflight()
                executor = RecordingExecutor()
                worker = self.make_worker(executor, dry_run=not task_dry)
                worker.max_attempts = 1
                self.assertTrue(worker.process_one())
                task = self.store.get_task(note)
                self.assertEqual((task.state, task.attempts, task.reply_note_id), (STATE_FAILED, 1, None))
                self.assertIsNone(task.send_target)
                self.assertFalse(self.store.pending_deliveries())
                self.assertEqual(executor.contexts, [])
                self.assertEqual(self.transport.requests, [])

    def test_uncertain_exhaustion_notice_only_reconciles_receipt_after_restart(self):
        self.enqueue(2420)
        self.store.claim_next(1)
        self.store.recover_inflight()
        transport = RecordingTransport([(500, b"{}"), (200, b'{"id":42}'),
            (200, json.dumps({"id": DISCUSSION_A, "notes": []}).encode())])
        gitlab = GitLabClient("https://fixture.invalid", "t", transport=transport)
        executor = RecordingExecutor()
        worker = self.make_worker(executor, gitlab=gitlab)
        worker.max_attempts = 1
        self.assertTrue(worker.process_one())
        pending = self.store.get_task(2420)
        self.assertEqual((pending.state, pending.send_target), (STATE_NEEDS_REVIEW, STATE_FAILED))
        self.store = Store(self.store.path)
        self.store.recover_inflight()
        worker = self.make_worker(executor, gitlab=gitlab)
        self.assertFalse(worker.process_one())
        self.assertIsNone(self.store.get_task(2420).reply_note_id)
        readback = RecordingTransport([(200, b'{"id":42}'), (200, json.dumps({"id": DISCUSSION_A, "notes": [
            {"id": 2421, "author": {"id": 42}, "body": pending.reply_body}]}).encode())])
        worker = self.make_worker(executor, gitlab=GitLabClient("https://fixture.invalid", "t", transport=readback))
        worker.reconcile_deliveries()
        worker.reconcile_deliveries()
        final = self.store.get_task(2420)
        self.assertEqual((final.state, final.reply_note_id, final.send_target), (STATE_FAILED, 2421, None))
        self.assertEqual([r["method"] for r in transport.requests], ["POST", "GET", "GET"])
        self.assertEqual([r["method"] for r in readback.requests], ["GET", "GET"])
        self.assertEqual(executor.contexts, [])

    def test_observer_never_sees_more_replies_than_session_turns(self):
        """A concurrent reader must never see replied > turns during concurrent processing."""
        for index in range(4):
            self.enqueue(2110 + index, note_type="DiffNote")
        worker = self.make_worker()

        violations: list[tuple[int, int]] = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                tasks = self.store.list_tasks()
                session = self.store.get_session(f"98:MergeRequest:893:{DISCUSSION_A}")
                turns = session.turns if session else 0
                replied = sum(1 for t in tasks if t.state == STATE_REPLIED)
                if replied > turns:
                    violations.append((replied, turns))

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        for _ in range(4):
            worker.process_one()
        stop.set()
        thread.join(timeout=2)

        self.assertEqual(violations, [], "replied was observable before the turn was counted")
        self.assertEqual(self.store.get_session(f"98:MergeRequest:893:{DISCUSSION_A}").turns, 4)
        self.assertEqual(len(self.transport.requests), 4)


if __name__ == "__main__":
    unittest.main()
