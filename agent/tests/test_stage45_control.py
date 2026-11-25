import json
import re
import subprocess
import threading
import unittest
from unittest import mock
from pathlib import Path

from real_agent.__main__ import build_executor
from real_agent.config import ConfigError
from real_agent.broker import BrokerExecutor
from real_agent.executor import ExecutorNeedsReview
from real_agent.gitlab import GitLabClient, RecordingTransport
from real_agent.worker import Worker
from real_agent.workspace import WorkspaceIdentity
from tests.test_local_runtime import ComputeTestCase
from tests.support import make_config, make_store, headers, encoded, note_payload
from real_agent.ingress import Ingress


class ControlTests(unittest.TestCase):
    def test_configuration_builds_broker_adapter_and_keeps_default_mock(self):
        self.assertEqual(build_executor(make_config()).name, "mock")
        config = make_config(executor_name="opencode")
        self.assertIsInstance(build_executor(config), BrokerExecutor)
        config = make_config(executor_name="opencode", workspace_root="/data/wrong-owner")
        with self.assertRaises(ConfigError): build_executor(config)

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

    def test_new_units_and_operator_examples_keep_legacy_service_unchanged(self):
        root = Path(__file__).parents[2]
        broker = (root / "agent/tests/fixtures/legacy-deploy/real-agent-broker.service.example").read_text()
        pilot = (root / "agent/tests/fixtures/legacy-deploy/real-agent-pilot.service.example").read_text()
        self.assertIn("MemoryMax=2G", broker)
        self.assertIn("CPUQuota=200%", broker)
        self.assertIn("TasksMax=128", broker)
        self.assertIn("/data/real-agent-exec/broker", broker)
        self.assertIn("real-agent-pilot", pilot)
        guide = (root / "runbooks/agent-stage45.md").read_text()
        blocks = re.findall(r"```bash\n(.*?)```", guide, flags=re.S)
        result = subprocess.run(["/bin/bash", "-n"], input="\n".join(blocks), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        baseline = (root / "agent/tests/fixtures/legacy-deploy/baseline/real-agent.service").read_bytes()
        self.assertEqual((root / "agent/deploy/real-agent.service").read_bytes(), baseline)


class FenceTests(ComputeTestCase):
    def test_durable_cancel_fence_prevents_late_submit(self):
        request = self.request("late")
        self.assertEqual(self.runtime.fence("late")["status"], "canceled")
        with self.assertRaises(ValueError): self.runtime.submit(request)
        self.assertEqual(self.docker.creates, 0)
        self.runtime.close()
        from real_agent.local_runtime import LocalRuntime
        self.runtime = LocalRuntime(self.tmp / "runtime", self.docker)
        with self.assertRaises(ValueError): self.runtime.submit(request)
        self.assertEqual(self.docker.creates, 0)
