import json
import unittest

from real_agent.__main__ import build_executor
from real_agent.config import ConfigError
from real_agent.executor import ExecutorNeedsReview
from real_agent.gitlab import GitLabClient, RecordingTransport
from real_agent.worker import Worker
from real_agent.workspace import WorkspaceIdentity
from tests.support import make_config, make_store, headers, encoded, note_payload
from real_agent.ingress import Ingress


class ControlTests(unittest.TestCase):
    def test_control_rejects_the_retired_broker_mode_and_keeps_the_mock(self):
        self.assertEqual(build_executor(make_config()).name, "mock")
        with self.assertRaisesRegex(ConfigError, "expected worker or mock"):
            build_executor(make_config(executor_name="opencode"))

    def test_unknown_broker_outcome_has_review_notice_without_replay(self):
        store = make_store()
        ingress = Ingress(make_config(), store)
        self.assertEqual(ingress.handle(headers(), encoded(note_payload(note_id=100)), "127.0.0.1")[0], 200)
        class Unknown:
            name = "unknown"
            def execute(self, _): raise ExecutorNeedsReview("remote outcome unknown")
        transport = RecordingTransport()
        worker = Worker(store=store, executor=Unknown(), gitlab=GitLabClient("https://example.invalid", "fixture", transport=transport))
        worker.process_one()
        self.assertEqual(store.get_task(100).state, "needs_review")
        self.assertFalse(worker.process_one())
        self.assertEqual(len(transport.requests), 1)
        self.assertIn("核对", store.get_task(100).reply_body)
        self.assertNotIn("remote outcome unknown", store.get_task(100).reply_body)

    def test_issue_baseline_uses_api_confirmed_default_branch(self):
        transport = RecordingTransport([(200, b'{"default_branch":"feature/test"}'),
                                         (200, json.dumps({"commit": {"id": "a" * 40}}).encode())])
        baseline = GitLabClient("https://example.invalid", "fixture", transport=transport).baseline(WorkspaceIdentity(98, "Issue", 12))
        self.assertEqual(baseline.source_branch, "feature/test")
        self.assertEqual(baseline.head_sha, "a" * 40)
        self.assertIn("feature%2Ftest", transport.requests[1]["url"])
