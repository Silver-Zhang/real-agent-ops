"""Contract tests for the execution boundary.

These tests exist because the most expensive possible bug is a failed run
being posted to GitLab as if it were an answer. Every case below asserts both
*what* the worker stored and *whether* a request was sent.
"""

from __future__ import annotations

import json
import threading
import unittest

from real_agent.executor import (
    ExecutionArtifacts,
    ExecutionContext,
    ExecutionResult,
    ExecutionStatus,
    ExecutorCanceled,
    ExecutorError,
    ExecutorPermanentError,
    ExecutorTimeout,
    MockExecutor,
    SupportsCancel,
)
from real_agent.gitlab import GitLabClient, RecordingTransport
from real_agent.ingress import Ingress
from real_agent.store import (
    STATE_FAILED,
    STATE_NEEDS_REVIEW,
    STATE_QUEUED,
    STATE_REPLIED,
    STATE_RUNNING,
    STATE_SIMULATED,
)
from real_agent.worker import Worker
from tests.support import DISCUSSION_A, encoded, headers, make_config, make_store, note_payload

SOURCE = "192.168.9.74"


class ArtifactTests(unittest.TestCase):
    def test_round_trip_keeps_every_field(self):
        artifacts = ExecutionArtifacts(
            files_changed=("src/a.py", "src/b.py"),
            branch="agent/task-7",
            commit_sha="0" * 40,
            merge_request_url="https://gitlab.example.invalid/thu-real/RMC/-/merge_requests/12",
            merge_request_iid=12,
        )
        restored = ExecutionArtifacts.from_dict(artifacts.as_dict())
        self.assertEqual(restored, artifacts)

    def test_from_dict_tolerates_missing_and_odd_input(self):
        self.assertEqual(ExecutionArtifacts.from_dict(None), ExecutionArtifacts())
        self.assertEqual(ExecutionArtifacts.from_dict({}), ExecutionArtifacts())
        # A bare string must become one entry, never one entry per character.
        self.assertEqual(
            ExecutionArtifacts.from_dict({"files_changed": "src/a.py"}).files_changed,
            ("src/a.py",),
        )
        self.assertIsNone(
            ExecutionArtifacts.from_dict({"merge_request_iid": "12"}).merge_request_iid
        )


class ResultTests(unittest.TestCase):
    def test_success_with_body_is_deliverable(self):
        result = ExecutionResult(body="hello")
        self.assertIs(result.status, ExecutionStatus.SUCCEEDED)
        self.assertTrue(result.deliverable)
        result.require_deliverable()  # must not raise

    def test_empty_body_is_not_deliverable(self):
        for body in ("", "   \n\t "):
            with self.subTest(body=body):
                result = ExecutionResult(body=body)
                self.assertFalse(result.succeeded)
                self.assertFalse(result.deliverable)
                with self.assertRaises(ExecutorPermanentError):
                    result.require_deliverable()

    def test_failure_carrying_text_is_still_not_deliverable(self):
        # An executor that puts a diagnostic in ``body`` must not get it posted.
        result = ExecutionResult(body="Error: tests failed", status=ExecutionStatus.FAILED)
        self.assertFalse(result.deliverable)

    def test_status_is_ignored_if_not_succeeded_even_with_body(self):
        for status in (ExecutionStatus.TIMED_OUT, ExecutionStatus.CANCELED,
                       ExecutionStatus.FAILED):
            with self.subTest(status=status):
                self.assertFalse(ExecutionResult(body="x", status=status).deliverable)

    def test_as_dict_is_json_serialisable_and_truncates_error(self):
        result = ExecutionResult(
            body="b", status=ExecutionStatus.FAILED, summary="s",
            artifacts=ExecutionArtifacts(files_changed=("a",)), error="e" * 2000,
            retryable=True,
        )
        payload = result.as_dict()
        self.assertEqual(json.loads(json.dumps(payload))["status"], "failed")
        self.assertLessEqual(len(payload["error"]), 500)
        self.assertNotIn("body", payload)  # the reply text is not metadata


class ContextTests(unittest.TestCase):
    def test_zero_timeout_means_no_deadline(self):
        context = ExecutionContext(task=None, session=None, workspace=None, turn=1)
        self.assertIsNone(context.deadline_monotonic)
        self.assertIsNone(context.remaining_seconds())
        self.assertFalse(context.expired())

    def test_deadline_tracks_elapsed_time(self):
        context = ExecutionContext(task=None, session=None, workspace=None, turn=1,
                                   timeout_seconds=60)
        self.assertFalse(context.expired())
        self.assertAlmostEqual(context.remaining_seconds(), 60, delta=1.0)

    def test_expired_flips_once_the_budget_is_spent(self):
        context = ExecutionContext(task=None, session=None, workspace=None, turn=1,
                                   timeout_seconds=1, started_monotonic=0.0)
        self.assertTrue(context.expired())
        self.assertEqual(context.remaining_seconds(), 0.0)


class ErrorTests(unittest.TestCase):
    def test_retryability_defaults(self):
        self.assertTrue(ExecutorError("x").retryable)
        self.assertFalse(ExecutorPermanentError("x").retryable)
        self.assertTrue(ExecutorTimeout("x").retryable)
        self.assertFalse(ExecutorCanceled("x").retryable)

    def test_retryability_can_be_overridden(self):
        self.assertFalse(ExecutorError("x", retryable=False).retryable)
        self.assertTrue(ExecutorError("x", retryable=True).retryable)

    def test_errors_are_runtime_errors(self):
        self.assertIsInstance(ExecutorTimeout("x"), RuntimeError)


class ProtocolTests(unittest.TestCase):
    def test_mock_executor_satisfies_the_contract(self):
        from real_agent.executor import Executor
        self.assertIsInstance(MockExecutor(), Executor)
        self.assertFalse(isinstance(MockExecutor(), SupportsCancel))

    def test_mock_executor_output_is_deliverable(self):
        task = _stub_task()
        context = ExecutionContext(task=task, session=None, workspace=None, turn=1)
        result = MockExecutor().execute(context)
        self.assertTrue(result.deliverable)
        self.assertEqual(result.metadata["executor"], "mock")


class _StubTask:
    note_id = 1
    project_path = "thu-real/RMC"
    noteable_type = "MergeRequest"
    noteable_iid = 893
    note_type = None


def _stub_task():
    return _StubTask()


class StatusAwareExecutor:
    """Returns whatever it is told to, and records the context it received."""

    name = "status-aware"

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.contexts: list[ExecutionContext] = []
        self.calls = 0

    def execute(self, context: ExecutionContext) -> ExecutionResult:
        self.calls += 1
        self.contexts.append(context)
        if self.error is not None:
            raise self.error
        return self.result


class CancelableExecutor(MockExecutor):
    name = "cancelable"

    def __init__(self):
        self.canceled = 0

    def cancel(self) -> None:
        self.canceled += 1


class WorkerResultRoutingTests(unittest.TestCase):
    def setUp(self):
        self.config = make_config()
        self.store = make_store()
        self.ingress = Ingress(self.config, self.store)
        self.transport = RecordingTransport()

    def enqueue(self, note_id: int, **overrides) -> None:
        status, _ = self.ingress.handle(
            headers(), encoded(note_payload(note_id=note_id, **overrides)), SOURCE)
        self.assertEqual(status, 200)

    def make_worker(self, executor, *, dry_run=False, timeout_seconds=900.0,
                    on_task_done=None):
        client = None
        if not dry_run:
            client = GitLabClient(base_url="https://gitlab.example.invalid",
                                  token="t", transport=self.transport)
        return Worker(store=self.store, executor=executor, gitlab=client,
                      max_attempts=3, dry_run=dry_run, poll_interval=0.01,
                      timeout_seconds=timeout_seconds, on_task_done=on_task_done)

    # -- non-deliverable results ------------------------------------------

    def test_failed_result_is_never_posted(self):
        self.enqueue(3001, discussion_id=DISCUSSION_A)
        executor = StatusAwareExecutor(
            ExecutionResult(body="looks fine to me", status=ExecutionStatus.FAILED,
                            error="tests failed", retryable=False))
        worker = self.make_worker(executor)

        worker.process_one()

        task = self.store.get_task(3001)
        self.assertEqual(task.state, STATE_FAILED)
        self.assertIn("tests failed", task.last_error)
        self.assertEqual(len(self.transport.requests), 1)
        posted = json.loads(self.transport.requests[0]["body"])["body"]
        self.assertIn("未完成", posted)
        self.assertNotIn("looks fine to me", posted)
        self.assertNotIn("tests failed", posted)

    def test_failed_result_with_retryable_flag_is_requeued(self):
        self.enqueue(3002)
        executor = StatusAwareExecutor(
            ExecutionResult(body="partial", status=ExecutionStatus.FAILED,
                            error="flaky", retryable=True))
        worker = self.make_worker(executor)

        worker.process_one()

        self.assertEqual(self.store.get_task(3002).state, STATE_QUEUED)
        self.assertEqual(self.transport.requests, [])

    def test_retryable_failure_stops_at_the_attempt_limit(self):
        self.enqueue(3003)
        executor = StatusAwareExecutor(
            ExecutionResult(status=ExecutionStatus.FAILED, error="still flaky",
                            retryable=True))
        worker = self.make_worker(executor)

        self.assertEqual([worker.process_one() for _ in range(4)],
                         [True, True, True, False])

        self.assertEqual(executor.calls, 3)
        self.assertEqual(self.store.get_task(3003).state, STATE_FAILED)
        self.assertEqual(len(self.transport.requests), 1)

    def test_timed_out_result_is_retryable(self):
        self.enqueue(3004)
        executor = StatusAwareExecutor(
            ExecutionResult(status=ExecutionStatus.TIMED_OUT, error="deadline",
                            retryable=True))
        worker = self.make_worker(executor)

        worker.process_one()

        self.assertEqual(self.store.get_task(3004).state, STATE_QUEUED)

    def test_canceled_result_fails_without_retry(self):
        self.enqueue(3005)
        executor = StatusAwareExecutor(
            ExecutionResult(status=ExecutionStatus.CANCELED, error="shutdown",
                            retryable=False))
        worker = self.make_worker(executor)

        worker.process_one()

        self.assertEqual(self.store.get_task(3005).state, STATE_FAILED)

    def test_empty_body_on_success_is_treated_as_failure(self):
        self.enqueue(3006)
        executor = StatusAwareExecutor(
            ExecutionResult(body="   ", status=ExecutionStatus.SUCCEEDED))
        worker = self.make_worker(executor)

        worker.process_one()

        self.assertEqual(self.store.get_task(3006).state, STATE_FAILED)
        self.assertIn("未完成", self.store.get_task(3006).reply_body)

    # -- exceptions --------------------------------------------------------

    def test_permanent_error_fails_immediately(self):
        self.enqueue(3007)
        executor = StatusAwareExecutor(error=ExecutorPermanentError("no such project"))
        worker = self.make_worker(executor)

        worker.process_one()

        task = self.store.get_task(3007)
        self.assertEqual(task.state, STATE_FAILED)
        self.assertEqual(executor.calls, 1, "a permanent error must not be retried")
        self.assertIn("no such project", task.last_error)

    def test_retryable_executor_error_is_requeued(self):
        self.enqueue(3008)
        executor = StatusAwareExecutor(error=ExecutorError("rate limited"))
        worker = self.make_worker(executor)

        worker.process_one()

        self.assertEqual(self.store.get_task(3008).state, STATE_QUEUED)

    def test_non_retryable_executor_error_fails(self):
        self.enqueue(3009)
        executor = StatusAwareExecutor(error=ExecutorError("bad token", retryable=False))
        worker = self.make_worker(executor)

        worker.process_one()

        self.assertEqual(self.store.get_task(3009).state, STATE_FAILED)

    def test_cancel_exception_fails_without_retry(self):
        self.enqueue(3010)
        executor = StatusAwareExecutor(error=ExecutorCanceled("service stopped"))
        worker = self.make_worker(executor)

        worker.process_one()

        self.assertEqual(self.store.get_task(3010).state, STATE_FAILED)

    def test_unexpected_exception_is_retried(self):
        self.enqueue(3011)
        executor = StatusAwareExecutor(error=ValueError("boom"))
        worker = self.make_worker(executor)

        worker.process_one()

        self.assertEqual(self.store.get_task(3011).state, STATE_QUEUED)

    # -- success path ------------------------------------------------------

    def test_successful_branch_persists_the_structured_result(self):
        self.enqueue(3012)
        result = ExecutionResult(
            body="@alice 已处理",
            status=ExecutionStatus.SUCCEEDED,
            summary="fixed 2 files",
            artifacts=ExecutionArtifacts(
                files_changed=("src/a.py", "src/b.py"),
                branch="agent/3012",
                commit_sha="1" * 40,
                merge_request_url="https://gitlab.example.invalid/-/merge_requests/5",
                merge_request_iid=5,
            ),
            executor_session_id="sess-1",
            exit_code=0,
        )
        seen: list[ExecutionResult] = []
        worker = self.make_worker(StatusAwareExecutor(result),
                                  on_task_done=lambda task, res: seen.append(res))

        worker.process_one()

        task = self.store.get_task(3012)
        self.assertEqual(task.state, STATE_REPLIED)
        self.assertEqual(len(self.transport.requests), 1)
        stored = json.loads(task.result_json)
        self.assertEqual(stored["status"], "succeeded")
        self.assertEqual(stored["artifacts"]["branch"], "agent/3012")
        self.assertEqual(stored["artifacts"]["files_changed"], ["src/a.py", "src/b.py"])
        self.assertEqual(stored["artifacts"]["merge_request_iid"], 5)
        self.assertIsNotNone(stored["duration_ms"])
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].deliverable)

    def test_executor_timeout_is_handed_to_the_context(self):
        self.enqueue(3013)
        executor = StatusAwareExecutor(ExecutionResult(body="ok"))
        worker = self.make_worker(executor, timeout_seconds=42.0)

        worker.process_one()

        self.assertEqual(executor.contexts[0].timeout_seconds, 42.0)
        self.assertIsNotNone(executor.contexts[0].deadline_monotonic)

    def test_dry_run_stores_the_result_but_sends_nothing(self):
        # Dry-run is decided at ingress time and persisted on the task, so the
        # task is queued through an ingress built from a dry-run config.
        dry_config = make_config(dry_run=True)
        status, _ = Ingress(dry_config, self.store).handle(
            headers(), encoded(note_payload(note_id=3014)), SOURCE)
        self.assertEqual(status, 200)

        result = ExecutionResult(body="would have replied",
                                 artifacts=ExecutionArtifacts(branch="agent/3014"))
        worker = self.make_worker(StatusAwareExecutor(result), dry_run=True)

        worker.process_one()

        task = self.store.get_task(3014)
        self.assertEqual(task.state, STATE_SIMULATED)
        self.assertEqual(task.mode, "dry_run")
        self.assertEqual(self.transport.requests, [])
        self.assertEqual(json.loads(task.result_json)["artifacts"]["branch"], "agent/3014")

    def test_reply_failure_still_parks_for_review(self):
        self.enqueue(3015)

        class BrokenTransport(RecordingTransport):
            def __call__(self, *args, **kwargs):
                raise RuntimeError("connection reset")

        client = GitLabClient(base_url="https://gitlab.example.invalid", token="t",
                              transport=BrokenTransport())
        worker = Worker(store=self.store,
                        executor=StatusAwareExecutor(ExecutionResult(body="hi")),
                        gitlab=client, max_attempts=3, poll_interval=0.01)

        worker.process_one()

        self.assertEqual(self.store.get_task(3015).state, STATE_NEEDS_REVIEW)

    # -- shutdown ----------------------------------------------------------

    def test_stop_asks_a_cooperative_executor_to_cancel(self):
        executor = CancelableExecutor()
        worker = self.make_worker(executor, dry_run=True)

        worker.stop()

        self.assertEqual(executor.canceled, 1)
        self.assertTrue(worker.stop_event.is_set())

    def test_stop_tolerates_executors_that_cannot_cancel(self):
        worker = self.make_worker(StatusAwareExecutor(ExecutionResult(body="x")),
                                  dry_run=True)
        worker.stop()  # must not raise
        self.assertTrue(worker.stop_event.is_set())

    def test_stop_survives_a_failing_cancel(self):
        class AngryExecutor(MockExecutor):
            name = "angry"

            def cancel(self) -> None:
                raise RuntimeError("cancel exploded")

        worker = self.make_worker(AngryExecutor(), dry_run=True)
        worker.stop()  # must not raise


class StoreResultColumnTests(unittest.TestCase):
    def test_older_database_gains_the_result_column(self):
        import sqlite3
        import tempfile
        from pathlib import Path

        from real_agent.store import Store

        path = Path(tempfile.mkdtemp(prefix="real-agent-migrate-")) / "old.sqlite3"
        legacy = sqlite3.connect(path)
        legacy.executescript(
            "CREATE TABLE tasks ("
            " note_id INTEGER PRIMARY KEY, delivery_uuid TEXT, project_id INTEGER,"
            " project_path TEXT, noteable_type TEXT, noteable_iid INTEGER,"
            " discussion_id TEXT, session_key TEXT, workspace_key TEXT,"
            " author_id INTEGER, author_username TEXT, note_type TEXT,"
            " body TEXT, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,"
            " reply_body TEXT, reply_note_id INTEGER, last_error TEXT,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
            " started_at TEXT, finished_at TEXT);"
        )
        legacy.commit()
        legacy.close()

        store = Store(str(path))
        task = store.get_task(1)
        self.assertIsNone(task)

        # The migration must have added both columns.
        conn = sqlite3.connect(path)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
        conn.close()
        self.assertIn("result_json", columns)
        self.assertIn("mode", columns)


if __name__ == "__main__":
    unittest.main()
