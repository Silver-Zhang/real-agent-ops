"""Real Git/evidence, process-death recovery and fail-closed fault injection."""
import base64
import hashlib
import io
import json
import subprocess
import tarfile
import threading
from pathlib import Path
from unittest import mock

from real_agent import evidence
from real_agent.control_worker import ControlWorkerExecutor
from real_agent.executor import ExecutionContext, ExecutionResult, ExecutorNeedsReview
from real_agent.local_runtime import _write_json
from real_agent.store import Task
from tests.gitsupport import git
from tests.test_opencode import PipelineFixture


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
        manager = mock.Mock(projects=backend.projects)
        manager.task_budget.return_value = backend.max_timeout
        manager.execute.return_value = result
        executor = ControlWorkerExecutor(manager, lambda _: self.baseline())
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
        with mock.patch.object(evidence, "available_storage", return_value=1): result = backend.execute(self.request())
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


class EditRecoveryTests(PipelineFixture):
    def test_historical_interrupted_edits_are_reconciled_without_replaying(self):
        from real_agent.job_tools import recover_edits
        self.ensure()
        source = self.manager.paths_for(self.identity()).src
        target = source / "README.md"
        original = target.read_bytes()
        proposal = b"proposed bytes"
        before = hashlib.sha256(original).hexdigest()
        after = hashlib.sha256(proposal).hexdigest()
        for case in ("before", "applied", "unknown", "bad-preimage", "staging", "no-workspace"):
            with self.subTest(case=case):
                directory = self.tmp / case
                rescue = directory / "rescue"
                rescue.mkdir(parents=True)
                (rescue / "original").write_bytes(b"damaged" if case == "bad-preimage" else original)
                current = {"applied": proposal, "unknown": b"unrelated"}.get(case, original)
                target.write_bytes(current)
                intent = dict(action="edit-intent", transaction="job", path="README.md",
                              before=before, after=after, preimage="rescue/original")
                audit = directory / "audit.jsonl"
                audit.write_text(json.dumps(intent) + "\n")
                marker = source / ".agent-edit-unconfirmed"
                if case == "staging":
                    marker.touch()
                manager = None if case == "no-workspace" else self.manager
                if case in ("before", "applied"):
                    recover_edits(manager, self.identity(), directory)
                    self.assertEqual(json.loads(audit.read_text().splitlines()[-1])["action"],
                                     "edit-recovered-" + case)
                else:
                    with self.assertRaises(ValueError):
                        recover_edits(manager, self.identity(), directory)
                    self.assertTrue((directory / "WORKSPACE-REVIEW.json").exists())
                self.assertEqual(target.read_bytes(), current)
                marker.unlink(missing_ok=True)

    def test_truncated_audit_is_retained_and_blocks_restart(self):
        backend = self.broker(lambda *_: None)
        directory = backend.directory(1);directory.mkdir()
        _write_json(directory / "state.json", {"status": "running", "fingerprint": "fixture", "request": self.request()})
        raw = b'{"action":"edit-intent",'
        (directory / "audit.jsonl").write_bytes(raw)
        backend.close()
        with self.assertRaises(ValueError): self.broker(backend.factory)
        self.assertEqual((directory / "audit.jsonl").read_bytes(), raw)
