"""Real Git/evidence, process-death recovery and fail-closed fault injection."""
import base64
import hashlib
import io
import json
import os
import subprocess
import tarfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from real_agent import evidence, opencode
from real_agent.broker import BrokerExecutor
from real_agent.executor import ExecutionContext, ExecutionResult, ExecutorNeedsReview
from real_agent.job_tools import JobTools, JobServer
from real_agent.local_runtime import _write_json
from real_agent.sandbox import Sandbox
from real_agent.store import Task
from tests.gitsupport import git
from tests.test_opencode import PipelineFixture, ScriptedModel


class FrozenTests(PipelineFixture):
    def engine(self, callback=lambda manager, context: None):
        class Engine:
            def execute(inner, context):
                callback(inner.manager, context)
                return ExecutionResult(body="synthetic success", metadata={"executor": "opencode"})
        def factory(manager, _):
            engine = Engine();engine.manager = manager
            return engine
        return self.broker(factory)

    def restart(self, backend):
        factory = backend.factory
        backend.close()
        return self.broker(factory)

    def test_complete_new_modified_deleted_binary_and_index_unchanged(self):
        before_binary = b"\0old\xffbinary"
        (self.origin.work / "binary.dat").write_bytes(before_binary)
        self.origin.commit({"delete.txt": "deleted bytes\n"});self.origin.push()
        captured = {}
        def edit(manager, context):
            source = manager.paths_for(self.identity()).src
            (source / "README.md").write_text("staged fixture\n")
            git("add", "README.md", cwd=source)
            index = Path(git("rev-parse", "--git-path", "index", cwd=source).stdout.strip())
            captured.update(index=index, bytes=index.read_bytes(), mtime=index.stat().st_mtime_ns)
            (source / "README.md").write_text("working bytes\n")
            (source / "new.txt").write_text("new bytes\n")
            (source / "new.bin").write_bytes(b"\0new untracked binary\xfe")
            (source / "delete.txt").unlink()
            (source / "binary.dat").write_bytes(b"\0new\xfe\xffbinary")
        backend = self.engine(edit)
        self.assertEqual(backend.execute(self.request())["status"], "succeeded")
        artifact = backend.artifact(1)
        self.assertEqual(captured["index"].read_bytes(), captured["bytes"])
        self.assertEqual(captured["index"].stat().st_mtime_ns, captured["mtime"])
        raw = (backend.directory(1) / "source.tar").read_bytes()
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            tree = {m.name: archive.extractfile(m).read() for m in archive}
        self.assertEqual(tree["new.txt"], b"new bytes\n")
        self.assertEqual(tree["binary.dat"], b"\0new\xfe\xffbinary")
        self.assertNotIn("delete.txt", tree)
        for entry in artifact["manifest"]["files"]:
            self.assertEqual(entry["sha256"], hashlib.sha256(tree[entry["path"]]).hexdigest())
        self.assertEqual(artifact["manifest"]["deleted"], [{"path": "delete.txt", "size": 14,
                          "sha256": hashlib.sha256(b"deleted bytes\n").hexdigest()}])
        # Applying the exact patch to HEAD must recreate all captured bytes.
        clone = self.tmp / "apply-clone"
        git("clone", self.origin.url, str(clone), cwd=self.tmp)
        applied = subprocess.run(["git", "apply", "--binary", str(backend.directory(1) / "changes.patch")],
                                 cwd=clone, capture_output=True)
        self.assertEqual(applied.returncode, 0, applied.stderr)
        for name, data in tree.items(): self.assertEqual((clone / name).read_bytes(), data)
        self.assertFalse((clone / "delete.txt").exists())
        page = backend.artifact(1, member="source.tar")
        self.assertEqual(base64.b64decode(page["data_base64"]), raw)

    def test_two_notes_new_files_remain_frozen_across_restart(self):
        def edit(manager, context):
            (manager.paths_for(self.identity()).src / "new.txt").write_text(str(context.task.note_id))
        backend = self.engine(edit)
        backend.execute(self.request(1));first = backend.artifact(1)
        first_raw = (backend.directory(1) / "source.tar").read_bytes()
        backend.execute(self.request(2))
        self.assertNotEqual(backend.artifact(2)["evidence"], first["evidence"])
        backend = self.restart(backend)
        self.assertEqual(backend.artifact(1), first)
        self.assertEqual((backend.directory(1) / "source.tar").read_bytes(), first_raw)
        self.assertIn("+1", first["patch"])
        self.assertIn("+2", backend.artifact(2)["patch"])

    def test_evidence_write_failure_suppresses_success_and_preserves_source(self):
        backend = self.engine(lambda m, _: (m.paths_for(self.identity()).src / "new.txt").write_text("keep proposal"))
        with mock.patch.object(evidence, "durable_bytes", side_effect=OSError("SYNTHETIC_TOKEN MODEL_KEY OTHER_WORKSPACE")):
            result = backend.execute(self.request())
        self.assert_review_blocked(backend, result)
        self.assertEqual((backend.manager.paths_for(self.identity()).src / "new.txt").read_text(), "keep proposal")
        self.assertNotIn("SYNTHETIC_TOKEN", json.dumps(result))
        with self.assertRaises(ValueError): self.restart(backend)

    def assert_review_blocked(self, backend, result):
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["body"], "")
        self.assertTrue(result["metadata"]["review_required"])
        with self.assertRaises(ValueError): backend.execute(self.request(2))
        client = mock.Mock();client.call.return_value = result
        executor = BrokerExecutor(client, lambda _: self.baseline())
        task = Task(**self.request()["task"], note_type=None, state="running", attempts=1,
                    session_key=self.identity().key, workspace_key=self.identity().key, created_at="", updated_at="")
        with self.assertRaises(ExecutorNeedsReview): executor.execute(ExecutionContext(task, None, None, 1))

    def test_patch_limit_is_review(self):
        backend = self.engine(lambda m, _: (m.paths_for(self.identity()).src / "new.txt").write_text("proposal"))
        with mock.patch.object(evidence, "MAX_PATCH_BYTES", 1): result = backend.execute(self.request())
        self.assert_review_blocked(backend, result)
        self.assertTrue((backend.directory(1) / "EVIDENCE-REVIEW.json").exists())

    def test_incomplete_snapshot_is_review(self):
        backend = self.engine(lambda m, _: (m.paths_for(self.identity()).src / "new.txt").write_text("proposal"))
        from real_agent import workspace
        with mock.patch.object(workspace, "MAX_UNTRACKED_BYTES", 1): result = backend.execute(self.request())
        self.assert_review_blocked(backend, result)

    def test_job_evidence_budget_is_review(self):
        backend = self.engine()
        with mock.patch.object(evidence, "MAX_JOB_BYTES", 1): result = backend.execute(self.request())
        self.assert_review_blocked(backend, result)

    def test_manifest_commit_failure_keeps_partial_bytes_but_not_success(self):
        backend = self.engine()
        with mock.patch.object(evidence, "_write_json", side_effect=OSError("synthetic disk full")):
            result = backend.execute(self.request())
        self.assert_review_blocked(backend, result)
        self.assertTrue((backend.directory(1) / "source.tar").exists())

    def test_corrupt_completed_evidence_is_rejected_on_restart(self):
        backend = self.engine();backend.execute(self.request())
        (backend.directory(1) / "source.tar").write_bytes(b"corrupt")
        with self.assertRaises(ValueError): self.restart(backend)
        state = json.loads((backend.directory(1) / "state.json").read_text())
        self.assertEqual(state["result"]["status"], "failed")
        self.assertEqual(state["result"]["body"], "")

    def test_duplicate_success_is_reverified_before_delivery(self):
        backend = self.engine();backend.execute(self.request())
        (backend.directory(1) / "changes.patch").unlink()
        with self.assertRaises(ValueError): backend.execute(self.request())
        with self.assertRaises(ValueError): backend.execute(self.request(2))

    def test_old_artifact_damage_during_new_note_keeps_global_latch(self):
        backend = None
        def edit(manager, context):
            if context.task.note_id == 2:
                (backend.directory(1) / "changes.patch").unlink()
                with self.assertRaises(ValueError): backend.artifact(1)
        backend = self.engine(edit)
        backend.execute(self.request(1))
        self.assertEqual(backend.execute(self.request(2))["status"], "succeeded")
        self.assertTrue(backend.poisoned)
        with self.assertRaises(ValueError): backend.execute(self.request(3))

    def test_final_state_persistence_failure_keeps_admission_closed(self):
        backend = self.engine()
        from real_agent import broker
        original = broker._write_json
        def fail(path, value):
            if path.name == "state.json" and value.get("status") == "completed": raise OSError("synthetic full disk")
            return original(path, value)
        with mock.patch.object(broker, "_write_json", side_effect=fail):
            with self.assertRaises(OSError): backend.execute(self.request())
        self.assertTrue(backend.poisoned)
        with self.assertRaises(ValueError): backend.execute(self.request(2))
        # Simulate process exit for the fixture's owner-lock cleanup.
        backend.active_tasks.clear()

    def test_unexpected_executor_exception_retains_block_across_restart(self):
        class Engine:
            def execute(inner, _): raise OSError("SYNTHETIC_TOKEN MODEL_KEY OTHER_WORKSPACE")
        backend = self.broker(lambda *_: Engine())
        result = backend.execute(self.request())
        self.assert_review_blocked(backend, result)
        self.assertTrue(result["metadata"]["cleanup_blocked"])
        self.assertNotIn("SYNTHETIC_TOKEN", json.dumps(result))
        with self.assertRaises(ValueError): self.restart(backend)

    def test_cancel_exception_late_in_finalization_is_not_erased(self):
        entered, release = threading.Event(), threading.Event()
        class Engine:
            def execute(inner, _): return ExecutionResult(body="synthetic")
            def cancel(inner): raise OSError("SYNTHETIC_TOKEN")
        backend = self.broker(lambda *_: Engine())
        original = evidence.freeze
        def hold(*args):
            entered.set();release.wait(5);return original(*args)
        results = []
        with mock.patch.object(evidence, "freeze", side_effect=hold):
            thread = threading.Thread(target=lambda: results.append(backend.execute(self.request())))
            thread.start();self.assertTrue(entered.wait(3))
            try: self.assertTrue(backend.cancel(1))
            finally: release.set();thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assert_review_blocked(backend, results[0])
        self.assertEqual(backend.status(1)["status"], "cleanup_blocked")
        with self.assertRaises(ValueError): self.restart(backend)


CRASH_EDIT = r'''
import json,os,sys
from pathlib import Path
from real_agent.workspace import WorkspaceManager,WorkspaceIdentity
from real_agent.store import Store
from real_agent.job_tools import JobTools
root=Path(sys.argv[1]); phase=sys.argv[2]
manager=WorkspaceManager(Store(str(root/'workspaces.sqlite3')), workspace_root=root/'workspaces',repo_cache_root=root/'repos')
tools=JobTools(manager,WorkspaceIdentity(98,'MergeRequest',1),root/'jobs/note-1',None,'note-1')
audit=tools.audit; refresh=tools.refresh; replace=os.replace
def interrupt_audit(action,**kw):
 if phase=='complete' and action=='edit-complete': os._exit(42)
 audit(action,**kw)
 if phase=='intent' and action=='edit-intent': os._exit(42)
def interrupt_replace(src,dst):
 replace(src,dst)
 if (phase=='replace' and Path(dst)==tools.source/'README.md') or (phase=='new' and Path(dst)==tools.source/'new.txt'): os._exit(42)
def interrupt_refresh():
 result=refresh()
 if phase=='view': os._exit(42)
 return result
tools.audit=interrupt_audit; tools.refresh=interrupt_refresh; os.replace=interrupt_replace
tools.invoke('write_file',{'path':'new.txt' if phase=='new' else 'README.md','content':'proposed bytes'})
if phase=='new': os._exit(42)
raise RuntimeError('crash hook did not run')
'''


class EditRecoveryTests(PipelineFixture):
    def crash(self, phase, unknown=False, corrupt_preimage=False):
        backend = self.broker(lambda *_: self.fail("must not replay crashed note"))
        backend.manager.ensure(self.identity(), baseline=self.baseline(), remote_url=self.origin.url)
        directory = backend.directory(1);directory.mkdir()
        _write_json(directory / "state.json", {"status": "running", "fingerprint": "fixture", "request": self.request()})
        result = subprocess.run(["/usr/bin/python3", "-c", CRASH_EDIT, str(backend.root), phase],
                                env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(Path(__file__).parents[1])},
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 42, result.stderr)
        old_audit = (directory / "audit.jsonl").read_bytes()
        if unknown: (backend.manager.paths_for(self.identity()).src / "README.md").write_text("unknown bytes")
        if corrupt_preimage: next((directory / "rescue").iterdir()).write_text("corrupt backup")
        backend.close()
        if unknown or corrupt_preimage:
            with self.assertRaises(ValueError): self.broker(backend.factory)
            self.assertTrue((directory / "WORKSPACE-REVIEW.json").exists())
        else:
            restored = self.broker(backend.factory)
            self.assertEqual(restored.status(1)["status"], "interrupted")
            current = (restored.manager.paths_for(self.identity()).src / "README.md").read_text()
            self.assertEqual(current, "seed\n" if phase in ("intent", "new") else "proposed bytes")
            if phase == "new":
                self.assertEqual((restored.manager.paths_for(self.identity()).src / "new.txt").read_text(), "proposed bytes")
            # A newly constructed job exports the observed source, never an old view.
            fresh = restored.directory(2);fresh.mkdir()
            tools = JobTools(restored.manager, self.identity(), fresh, self.client, "note-2")
            self.assertEqual((tools.view / "README.md").read_text(), current)
            self.assertIn("edit-recovered-", (directory / "audit.jsonl").read_text())
        self.assertTrue((directory / "audit.jsonl").read_bytes().startswith(old_audit))

    def test_process_death_after_intent(self): self.crash("intent")
    def test_process_death_after_atomic_replace(self): self.crash("replace")
    def test_process_death_after_view_publish(self): self.crash("view")
    def test_process_death_before_complete_audit(self): self.crash("complete")
    def test_process_death_after_creating_new_file(self): self.crash("new")
    def test_unknown_current_bytes_require_review(self): self.crash("replace", unknown=True)
    def test_unverified_preimage_requires_review(self): self.crash("replace", corrupt_preimage=True)

    def test_unconfirmed_staging_file_blocks_recovery(self):
        from real_agent.job_tools import recover_edits
        self.ensure()
        directory = self.tmp / "staging-job";directory.mkdir()
        tools = JobTools(self.manager, self.identity(), directory, self.client, "note-1")
        original = tools.audit
        def interrupt(action, **kwargs):
            original(action, **kwargs)
            if action == "edit-intent":
                (tools.source / ".agent-edit-unconfirmed").write_text("proposal")
                raise OSError("synthetic interruption")
        with mock.patch.object(tools, "audit", side_effect=interrupt):
            with self.assertRaises(OSError): tools.invoke("write_file", {"path": "README.md", "content": "proposed"})
        self.assertTrue(tools.poisoned)
        with self.assertRaises(ValueError): recover_edits(self.manager, self.identity(), directory)
        self.assertTrue((tools.source / ".agent-edit-unconfirmed").exists())
        self.assertEqual((tools.source / "README.md").read_text(), "seed\n")

    def test_truncated_audit_is_retained_and_blocks_restart(self):
        backend = self.broker(lambda *_: None)
        directory = backend.directory(1);directory.mkdir()
        _write_json(directory / "state.json", {"status": "running", "fingerprint": "fixture", "request": self.request()})
        raw = b'{"action":"edit-intent",'
        (directory / "audit.jsonl").write_bytes(raw)
        backend.close()
        with self.assertRaises(ValueError): self.broker(backend.factory)
        self.assertEqual((directory / "audit.jsonl").read_bytes(), raw)


@unittest.skipUnless(os.environ.get("RA_TEST_OPENCODE_BIN"), "verified pinned CLI required")
class CleanupFailureTests(PipelineFixture):
    restart = FrozenTests.restart
    assert_review_blocked = FrozenTests.assert_review_blocked
    def fault(self, phase):
        model = ScriptedModel([("agent_compute", {"request_id": "cleanup", "argv": ["/bin/true"]})]
                              if phase == "compute-fence" else [])
        engines = []
        def factory(manager, root):
            engine = opencode.OpenCodeExecutor(manager, self.client, root, os.environ["RA_TEST_OPENCODE_BIN"],
                                               lambda: model, budget_guard=lambda: None)
            engines.append(engine);return engine
        backend = self.broker(factory)
        secret = "SYNTHETIC_TOKEN MODEL_KEY OTHER_WORKSPACE"
        def fail_after(original):
            def wrapped(*args, **kw):
                original(*args, **kw)
                raise OSError(secret)
            return wrapped
        if phase == "sandbox-stop":
            patch = mock.patch.object(Sandbox, "stop", fail_after(Sandbox.stop))
        elif phase == "job-server-close":
            patch = mock.patch.object(JobServer, "server_close", fail_after(JobServer.server_close))
        elif phase == "compute-fence":
            patch = mock.patch.object(self.client, "fence", side_effect=OSError(secret))
        else:
            patch = mock.patch.object(opencode, "durable_bytes", side_effect=OSError(secret))
        with patch: result = backend.execute(self.request())
        self.assert_review_blocked(backend, result)
        self.assertTrue(result["metadata"]["cleanup_blocked"])
        self.assertIn(phase, result["metadata"]["cleanup_failures"])
        self.assertEqual(backend.status(1)["status"], "cleanup_blocked")
        self.assertTrue((backend.directory(1) / "EXECUTION-REVIEW.json").exists())
        self.assertNotIn(secret, json.dumps(backend.status(1)))
        self.assertNotIn("SYNTHETIC_TOKEN", json.dumps(result))
        self.assertIsNotNone(engines[0].sandbox.child.poll())
        with self.assertRaises(ValueError): self.restart(backend)

    def test_sandbox_stop_failure_blocks_live_and_restart(self): self.fault("sandbox-stop")
    def test_jobserver_close_failure_blocks_live_and_restart(self): self.fault("job-server-close")
    def test_compute_fence_failure_blocks_live_and_restart(self): self.fault("compute-fence")
    def test_log_persistence_failure_blocks_live_and_restart(self): self.fault("stdout-persist")


class DeploymentReviewTests(unittest.TestCase):
    def test_three_units_change_only_the_fixed_release_path(self):
        fixtures = Path(__file__).parent / "fixtures/legacy-deploy"
        for name in ("real-agent-compute", "real-agent-broker", "real-agent-pilot"):
            filename = name + ".service.example"
            before = (fixtures / "baseline" / filename).read_bytes()
            self.assertEqual((fixtures / filename).read_bytes().replace(b"s4.5-r2", b"s4.5-r1"), before)
