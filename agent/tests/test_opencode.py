"""Actual pinned CLI + real namespaces + synthetic model protocol fixtures.

No external model request. These prove the adapter/tool loop, not model quality.
Docker effects are simulated; a fixed test-authored C compile is real and small.
"""
import dataclasses
import http.server
import json
import os
import shutil
import subprocess
import threading
import unittest
from pathlib import Path
from unittest import mock

from real_agent.broker import BrokerExecutor, BrokerService, BrokerServer
from real_agent.executor import (ExecutionArtifacts, ExecutionContext, ExecutionResult, ExecutionStatus,
                                 ExecutorNeedsReview, ExecutorPermanentError)
from real_agent.gitlab import GitLabClient, RecordingTransport
from real_agent.local_runtime import LocalRuntime, _write_json
from real_agent.opencode import OpenCodeExecutor, ModelGateway, OPENCODE_VERSION
from real_agent.runtime_socket import RuntimeClient, RuntimeServer
from real_agent.store import Task
from tests.test_local_runtime import FakeDocker
from tests.test_workspace import WorkspaceTestCase


def event_stream(text=None, tool=None):
    delta = {"role": "assistant"}
    if tool:
        delta["tool_calls"] = [{"index": 0, "id": "call-" + tool[0], "type": "function",
                                "function": {"name": tool[0], "arguments": json.dumps(tool[1])}}]
    else:
        delta["content"] = text
    base = {"id": "local-protocol-fixture", "object": "chat.completion.chunk", "created": 1, "model": "model"}
    chunks = [{**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
              {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls" if tool else "stop"}],
               "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}]
    return {"status": 200, "content_type": "text/event-stream",
            "body": "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"}


class ScriptedModel:
    def __init__(self, tools=()):
        self.tools, self.calls, self.messages = list(tools), 0, []
    def __call__(self, body):
        if not body.get("tools"):
            return event_stream(text="Synthetic title")
        self.messages.append(body)
        self.calls += 1
        if self.tools:
            return event_stream(tool=self.tools.pop(0))
        return event_stream(text="Synthetic task complete; inspect recorded tool results.")


class LocalProvider:
    def __init__(self, callback):
        self.requests = []
        outer = self
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append((body, self.headers.get("Authorization")))
                result = callback(body)
                raw = result["body"].encode()
                self.send_response(result["status"])
                self.send_header("Content-Type", result["content_type"])
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers();self.wfile.write(raw)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01})
        self.thread.start()
        self.endpoint = "http://127.0.0.1:" + str(self.server.server_port) + "/v1"
    def close(self):
        self.server.shutdown();self.server.server_close();self.thread.join()


class PipelineFixture(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        self.origin.commit({"main.c": "int main(void) { return 1; }\n"}); self.origin.push()
        self.docker = FakeDocker()
        self.runtime = LocalRuntime(self.tmp / "runtime", self.docker, poll_seconds=.005)
        self.runtime_server = RuntimeServer(self.tmp / "runtime.sock", self.runtime, allowed_uids=(os.getuid(),))
        self.runtime_thread = threading.Thread(target=self.runtime_server.serve_forever, kwargs={"poll_interval": .01})
        self.runtime_thread.start()
        self.client = RuntimeClient(self.tmp / "runtime.sock", expected_uid=os.getuid())
        self.addCleanup(self.close_runtime)

    def close_runtime(self):
        self.runtime_server.shutdown();self.runtime_server.server_close();self.runtime_thread.join();self.runtime.close()

    def request(self, note=1):
        return {"version": 1, "task": {"note_id": note, "project_id": 98, "project_path": "lab/synthetic",
                "noteable_type": "MergeRequest", "noteable_iid": 1, "discussion_id": "synthetic-thread", "author_id": 7,
                "author_username": "fixture", "body": "Fix the return value and verify with a small compilation.", "mode": "dry_run"},
                "baseline": dataclasses.asdict(self.baseline()), "timeout": 20}

    def broker(self, factory, *, worker_workspace=False):
        backend = BrokerService(self.tmp / "broker", {"98": {"path": "lab/synthetic", "remote": self.origin.url}}, self.client, factory, worker_workspace=worker_workspace)
        self.addCleanup(backend.close)
        return backend


class BrokerTests(PipelineFixture):
    def test_journal_exactly_once_and_scope(self):
        count = []
        class Engine:
            def execute(inner, context):
                count.append(context.task.note_id)
                return ExecutionResult(body="synthetic result")
        backend = self.broker(lambda manager, root: Engine())
        request = self.request()
        first = backend.execute(request)
        self.assertEqual(first, backend.execute(request))
        self.assertEqual(count, [1])
        wrong = self.request(); wrong["task"]["body"] = "different"
        with self.assertRaises(ValueError): backend.execute(wrong)
        wrong = self.request(2);wrong["task"]["project_path"] = "other/project"
        with self.assertRaises(ValueError): backend.execute(wrong)

    def test_restart_fences_never_admitted_compute_and_does_not_replay(self):
        backend = self.broker(lambda manager, root: self.fail("must not invoke model"))
        request = self.request()
        folder = backend.directory(1);folder.mkdir()
        import hashlib
        fingerprint = hashlib.sha256(json.dumps({"task": request["task"], "baseline": request["baseline"]}, sort_keys=True).encode()).hexdigest()
        _write_json(folder / "state.json", {"status": "running", "request": request, "fingerprint": fingerprint})
        _write_json(folder / "compute-runs.json", {"runs": ["note-1-pending"]})
        backend.recover()
        self.assertEqual(backend.status(1)["status"], "interrupted")
        self.assertEqual(self.runtime.status("note-1-pending")["status"], "canceled")
        self.assertEqual(backend.execute(request)["status"], "failed")
        self.assertEqual(self.docker.creates, 0)

    def test_control_cancellation_fence_prevents_late_note(self):
        backend = self.broker(lambda *_: self.fail("must not start model"))
        self.assertEqual(backend.fence(1)["result"]["status"], "canceled")
        self.assertEqual(backend.execute(self.request())["status"], "canceled")

    def test_single_slot_pending_duplicate_and_cancel_race(self):
        entered, release = threading.Event(), threading.Event()
        class Engine:
            def execute(inner, _):
                entered.set();release.wait(3);return ExecutionResult(body="finished")
            def cancel(inner): pass
        backend = self.broker(lambda *_: Engine())
        output = []
        thread = threading.Thread(target=lambda: output.append(backend.execute(self.request())))
        thread.start();self.assertTrue(entered.wait(2))
        try:
            self.assertEqual(backend.execute(self.request()), {"pending": True})
            with self.assertRaises(ValueError): backend.execute(self.request(2))
            self.assertTrue(backend.cancel(1))
        finally:
            release.set();thread.join(5)
        self.assertEqual(output[0]["status"], "canceled")

    def test_worker_manager_scopes_cancellation_and_cleanup_review_to_one_mr(self):
        entered = threading.Barrier(3)
        release = threading.Event()
        canceled = []

        class Engine:
            def execute(self, context):
                self.note = context.task.note_id
                entered.wait(5)
                if not release.wait(5):
                    raise TimeoutError
                if self.note == 1:
                    return ExecutionResult(status=ExecutionStatus.FAILED, metadata={"cleanup_blocked": True})
                return ExecutionResult(status=ExecutionStatus.FAILED, error="independent Task finished")

            def cancel(self):
                canceled.append(self.note)

            def capture_source(self):
                return None

        backend = self.broker(lambda *_: Engine(), worker_workspace=True)
        backend.max_workers = 2
        mr2 = self.request(2)
        mr2["task"]["noteable_iid"] = mr2["baseline"]["iid"] = 2
        outcome = {}
        threads = [threading.Thread(target=lambda n, task: outcome.update({n: backend.execute(task)}), args=args)
                   for args in ((1, self.request(1)), (2, mr2))]
        for thread in threads:
            thread.start()
        try:
            entered.wait(5)
            self.assertTrue(backend.cancel(1))
            self.assertEqual(canceled, [1])
            with self.assertRaisesRegex(ValueError, "already in use"):
                backend.execute(self.request(3))
        finally:
            release.set()
            for thread in threads:
                thread.join(6)
        self.assertTrue(outcome[1]["metadata"]["review_required"])
        self.assertTrue(outcome[2]["metadata"]["evidence_verified"])
        self.assertEqual(backend.blocked_workspaces, {self.identity().key})
        self.assertFalse(backend.poisoned)
        backend.recover()
        self.assertTrue(backend.execute(self.request(4))["metadata"]["review_required"])

    def test_socket_uid_denial_and_existing_listener_preserved(self):
        backend = self.broker(lambda m, r: None)
        server = BrokerServer(self.tmp / "broker.sock", backend, os.getuid() + 10000)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01});thread.start()
        try:
            client = RuntimeClient(self.tmp / "broker.sock", expected_uid=os.getuid())
            with self.assertRaises(ValueError): client.call("status", note_id=1)
            with self.assertRaises(OSError): BrokerServer(self.tmp / "broker.sock", backend, os.getuid())
            self.assertTrue((self.tmp / "broker.sock").exists())
        finally:
            server.shutdown();server.server_close();thread.join()

    def test_frozen_patch_is_bound_to_note_not_later_workspace(self):
        class Engine:
            def __init__(inner, manager): inner.manager = manager
            def execute(inner, context):
                path = inner.manager.paths_for(self.identity()).src / "README.md"
                path.write_text("note " + str(context.task.note_id))
                return ExecutionResult(body="fixture edited")
        backend = self.broker(lambda manager, root: Engine(manager))
        backend.execute(self.request(1)); first = backend.artifact(1)
        backend.execute(self.request(2))
        self.assertEqual(backend.artifact(1), first)
        self.assertIn("+note 1", first["patch"])
        self.assertIn("+note 2", backend.artifact(2)["patch"])

    def test_root_program_ancestry_and_project_clean_update(self):
        from real_agent.broker import trusted_path
        with self.assertRaises(ValueError): trusted_path(self.tmp)
        class Engine:
            def execute(inner, _): return ExecutionResult(body="fixture result")
        backend = self.broker(lambda *_: Engine())
        backend.execute(self.request(1))
        self.origin.commit({"new.c": "int fixture;\n"});self.origin.push()
        result = backend.execute(self.request(2))
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(backend.manager.status(self.identity()).head_sha, self.origin.head)

    def test_history_is_bounded_and_scoped_to_same_workspace(self):
        bodies = []
        class Engine:
            def execute(inner, context):
                bodies.append(json.loads(context.task.body))
                return ExecutionResult(body="previous response")
        backend = self.broker(lambda *_: Engine())
        backend.execute(self.request(1)); backend.execute(self.request(2))
        self.assertEqual(bodies[-1]["previous_notes"][0]["note_id"], 1)
        request = self.request(3);request["task"]["noteable_iid"] = 2;request["baseline"]["iid"] = 2
        backend.execute(request)
        self.assertEqual(bodies[-1]["previous_notes"], [])

    def test_control_adapter_sends_baseline_but_never_token(self):
        client = mock.Mock()
        client.call.return_value = {"status": "succeeded", "body": "ok"}
        mr = (200, json.dumps({"target_project_id": 98, "iid": 1, "source_project_id": 98,
                              "source_branch": "main", "sha": self.origin.head}).encode())
        transport = RecordingTransport([(503, b"{}"), mr, mr, (403, b"{}")])
        gitlab = GitLabClient("https://example.invalid", "SYNTHETIC_CREDENTIAL", transport=transport)
        task = Task(**self.request()["task"], note_type=None, state="running", attempts=1,
                    session_key=self.identity().key, workspace_key=self.identity().key, created_at="", updated_at="")
        executor = BrokerExecutor(client, gitlab.baseline)
        result = executor.execute(ExecutionContext(task, None, None, 1, timeout_seconds=30))
        self.assertTrue(result.deliverable)
        self.assertEqual([req["method"] for req in transport.requests], ["GET", "GET"])
        self.assertNotIn("SYNTHETIC_CREDENTIAL", repr(client.call.call_args))
        client.call.side_effect = TimeoutError("untrusted detailed error")
        with self.assertRaises(ExecutorNeedsReview): executor.execute(ExecutionContext(task, None, None, 1))
        count = client.call.call_count
        with self.assertRaises(ExecutorPermanentError):
            executor.execute(ExecutionContext(task, None, None, 1, timeout_seconds=30))
        self.assertEqual(client.call.call_count, count)
        self.assertEqual(len(transport.requests), 4)


@unittest.skipUnless(os.environ.get("RA_TEST_OPENCODE_BIN"), "set RA_TEST_OPENCODE_BIN to verified pinned official CLI")
class RealCLITests(PipelineFixture):
    def engine(self, provider, manager=None, root=None):
        return OpenCodeExecutor(manager or self.manager, self.client, root or self.tmp / "jobs",
                                os.environ["RA_TEST_OPENCODE_BIN"], lambda: provider, budget_guard=lambda: None)

    def context(self, timeout=20):
        self.ensure()
        task = Task(**self.request()["task"], note_type=None, state="running", attempts=1,
                    session_key=self.identity().key, workspace_key=self.identity().key, created_at="", updated_at="")
        return ExecutionContext(task, None, None, 1, timeout_seconds=timeout)

    def test_actual_cli_full_broker_edit_compute_and_idempotent_recovery(self):
        model = ScriptedModel([
            ("agent_edit_file", {"path": "main.c", "old": "return 1", "new": "return 0"}),
            ("agent_compute", {"request_id": "build", "argv": ["/bin/sh", "-c", "cc /src/main.c -o /build/main && /build/main"]})])
        def compile_fixed_fixture(name):
            job = self.docker.jobs[name]
            self.assertEqual((job["source"] / "main.c").read_text(), "int main(void) { return 0; }\n")
            self.docker.exit_code = subprocess.run([shutil.which("cc"), str(job["source"] / "main.c"), "-o", str(job["build"] / "main")],
                                                   capture_output=True).returncode
            if self.docker.exit_code == 0:
                self.docker.exit_code = subprocess.run([str(job["build"] / "main")]).returncode
        self.docker.start = compile_fixed_fixture
        backend = self.broker(lambda m, r: self.engine(model, m, r))
        request = self.request()
        result = backend.execute(request)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertIn("return 0", (backend.manager.paths_for(self.identity()).src / "main.c").read_text())
        self.assertEqual(self.runtime.status("note-1-build")["status"], "succeeded")
        self.assertTrue((backend.directory(1) / "rescue").exists())
        self.assertIn("succeeded", json.dumps(model.messages[-1]))
        self.assertEqual(backend.execute(request), result)
        backend.recover()
        self.assertEqual(backend.execute(request), result)
        self.assertEqual(self.docker.creates, 1)

    def test_webhook_worker_broker_real_cli_and_mock_gitlab_reply(self):
        from real_agent.ingress import Ingress
        from real_agent.worker import Worker
        from tests.support import make_config, make_store, headers, encoded, note_payload
        model = ScriptedModel([("agent_edit_file", {"path": "main.c", "old": "return 1", "new": "return 0"})])
        backend = self.broker(lambda manager, root: self.engine(model, manager, root))
        server = BrokerServer(self.tmp / "broker.sock", backend, os.getuid())
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01});thread.start()
        try:
            transport = RecordingTransport([(200, json.dumps({"target_project_id": 98, "iid": 1, "source_project_id": 98, "source_branch": "main", "sha": self.origin.head}).encode()),
                                             (201, b'{"id":9001}')])
            gitlab = GitLabClient("https://gitlab.example.invalid", "SYNTHETIC_CONTROL_ONLY", transport=transport)
            config = make_config(allowed_projects=("lab/synthetic",))
            store = make_store(str(self.tmp / "control"))
            ingress = Ingress(config, store)
            payload = note_payload(note_id=123, project_path="lab/synthetic", iid=1, body="@real-agent fix the return value")
            self.assertEqual(ingress.handle(headers(), encoded(payload), "127.0.0.1")[0], 200)
            client = RuntimeClient(self.tmp / "broker.sock", expected_uid=os.getuid())
            worker = Worker(store=store, executor=BrokerExecutor(client, gitlab.baseline), gitlab=gitlab, timeout_seconds=20)
            self.assertTrue(worker.process_one())
            self.assertEqual(store.get_task(123).state, "replied")
            self.assertEqual(store.get_task(123).reply_note_id, 9001)
            self.assertEqual([r["method"] for r in transport.requests], ["GET", "POST"])
            self.assertIn("return 0", (backend.manager.paths_for(self.identity()).src / "main.c").read_text())
            self.assertEqual(ingress.handle(headers(), encoded(payload), "127.0.0.1")[0], 200)
            self.assertFalse(worker.process_one())
            self.assertEqual(len(transport.requests), 2)
        finally:
            server.shutdown();server.server_close();thread.join()

    def test_restart_reads_saved_model_logs_without_cli_replay(self):
        model = ScriptedModel()
        backend = self.broker(lambda manager, root: self.engine(model, manager, root))
        result = backend.execute(self.request())
        before = backend.logs(1)
        self.assertIn("step_finish", before["data"])
        backend.close()
        backend = BrokerService(self.tmp / "broker", {"98": {"path": "lab/synthetic", "remote": self.origin.url}},
                                self.client, lambda *_: self.fail("must not restart CLI"))
        self.addCleanup(backend.close)
        self.assertEqual(backend.execute(self.request()), result)
        self.assertEqual(backend.logs(1), before)

    def test_actual_cli_malicious_write_denied_by_scoped_tool(self):
        engine = self.engine(ScriptedModel([("agent_write_file", {"path": "../escape", "content": "bad"})]))
        result = engine.execute(self.context())
        self.assertTrue(result.deliverable, result.as_dict())
        self.assertFalse((self.manager.paths_for(self.identity()).root / "escape").exists())
        self.assertFalse((engine.tools.view / ".git").exists())

    def test_actual_cli_provider_failure_is_not_deliverable(self):
        engine = self.engine(lambda _: {"status": 401, "content_type": "application/json", "body": '{"error":{"message":"synthetic refusal"}}'})
        result = engine.execute(self.context(timeout=5))
        self.assertFalse(result.deliverable)
        self.assertTrue((engine.tools.directory / "opencode.stdout.jsonl").exists())

    def test_actual_cli_http_gateway_keeps_credential_outside_model(self):
        provider = LocalProvider(ScriptedModel())
        self.addCleanup(provider.close)
        gateway = ModelGateway(provider.endpoint, "approved-fixture-model", "SYNTHETIC_PRIVATE_KEY", allow_loopback_http=True)
        engine = self.engine(gateway)
        result = engine.execute(self.context())
        self.assertTrue(result.deliverable, result.as_dict())
        self.assertTrue(provider.requests)
        for body, header in provider.requests:
            self.assertEqual(body["model"], "approved-fixture-model")
            self.assertEqual(header, "Bearer SYNTHETIC_PRIVATE_KEY")
        combined = (engine.tools.directory / "opencode.stdout.jsonl").read_text() + (engine.tools.directory / "opencode.stderr.log").read_text()
        self.assertNotIn("SYNTHETIC_PRIVATE_KEY", combined)

    def test_actual_cli_cancel_and_deadline(self):
        entered, release = threading.Event(), threading.Event()
        def provider(_):
            entered.set();release.wait(10);return event_stream(text="too late")
        engine = self.engine(provider)
        output = []
        thread = threading.Thread(target=lambda: output.append(engine.execute(self.context())))
        thread.start()
        self.assertTrue(entered.wait(6))
        engine.cancel();release.set();thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(output[0].status, ExecutionStatus.CANCELED)
        engine = self.engine(ScriptedModel())
        # New isolated note directory; evidence from the previous task retained.
        context = self.context(timeout=.05)
        context = dataclasses.replace(context, task=dataclasses.replace(context.task, note_id=2))
        result = engine.execute(context)
        self.assertEqual(result.status, ExecutionStatus.TIMED_OUT)


class GatewayTests(unittest.TestCase):
    def test_gateway_rejects_endpoint_credentials_and_http(self):
        for url in ("https://user:secret@example.invalid/v1", "http://example.invalid/v1"):
            with self.assertRaises(ValueError): ModelGateway(url, "model")

    def test_gateway_selects_model_passes_token_request_and_sanitizes_remote_failure(self):
        upstream = LocalProvider(lambda _: {"status": 500, "content_type": "text/plain", "body": "SYNTHETIC_KEY SOURCE_SECRET"})
        self.addCleanup(upstream.close)
        gateway = ModelGateway(upstream.endpoint, "approved-model", "SYNTHETIC_KEY", max_calls=1, allow_loopback_http=True)
        result = gateway({"model": "expensive-other", "max_tokens": 999999, "stream": True})
        body, authorization = upstream.requests[0]
        self.assertEqual(body["model"], "approved-model")
        self.assertEqual(body["max_tokens"], 999999)
        self.assertEqual(authorization, "Bearer SYNTHETIC_KEY")
        self.assertEqual(result["status"], 502)
        self.assertNotIn("SYNTHETIC_KEY", json.dumps(result))
        with self.assertRaises(ValueError): gateway({})

    def test_http_redirect_or_denial_does_not_forward_raw_error(self):
        provider = LocalProvider(lambda _: {"status": 302, "content_type": "text/plain", "body": "SYNTHETIC_PRIVATE_KEY"})
        self.addCleanup(provider.close)
        gateway = ModelGateway(provider.endpoint, "fixed", allow_loopback_http=True)
        result = gateway({"model": "other", "stream": True})
        self.assertEqual(result["status"], 502)
        self.assertNotIn("SYNTHETIC_PRIVATE_KEY", result["body"])
        self.assertEqual(len(provider.requests), 1)

    def test_slow_stream_is_interrupted_by_absolute_deadline(self):
        import time
        release = threading.Event()
        class Slow(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200);self.send_header("Content-Type", "text/event-stream");self.end_headers()
                self.wfile.write(b"data: ");self.wfile.flush();release.wait(3)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01});thread.start()
        try:
            gateway = ModelGateway("http://127.0.0.1:" + str(server.server_port) + "/v1", "fixed", timeout=.15, allow_loopback_http=True)
            started = time.monotonic(); result = gateway({"stream": True})
            self.assertEqual(result["status"], 502)
            self.assertLess(time.monotonic() - started, 1.5)
        finally:
            release.set();server.shutdown();server.server_close();thread.join()
