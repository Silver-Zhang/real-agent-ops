"""V1 evidence for a superproject with a pinned, uninitialized foreign repository."""
import base64
import hashlib
import io
import json
import tarfile
import tempfile
from unittest import mock

from real_agent import evidence
from real_agent.executor import ExecutionResult
from real_agent.handoff import SourceTarInfo, unpack_source
from real_agent.worker_baseline import WorkerBaseline
from real_agent.worker_source import stable_capture
from tests.gitsupport import git
from tests.test_opencode import PipelineFixture
from tests.test_workspace import WorkspaceTestCase
from tools.share_archives import share


class GitlinkEvidenceTests(PipelineFixture):
    profile = "large-review"
    vendor = "third party/unused"

    def setUp(self):
        super().setUp()
        self.origin.commit({"gone.c": "gone\n", ".gitmodules": (
            '[submodule "unused"]\n\tpath = third party/unused\n\turl = file:///nonexistent/unused\n')})
        # Real foreign commit. The superproject never has access to its objects.
        foreign = self.tmp / "upstream"
        foreign.mkdir()
        git("init", "-q", cwd=foreign)
        git("commit", "--allow-empty", "-qm", "foreign", cwd=foreign)
        self.oid = git("rev-parse", "HEAD", cwd=foreign).stdout.strip()
        git("update-index", "--add", "--cacheinfo", "160000," + self.oid + "," + self.vendor, cwd=self.origin.work)
        git("commit", "-qm", "pin foreign repository", cwd=self.origin.work)
        self.origin.push()
        self.backend = self.broker(mock.Mock(), worker_workspace=True)
        self.base = WorkerBaseline.prepare(self.backend.repo_cache, self.identity(), self.baseline(), self.origin.url)
        self.links = {self.vendor: self.oid}
        self.src = self.tmp / "worker"
        git("clone", "-q", str(self.base.repo), str(self.src), cwd=self.tmp)
        git("checkout", "-q", self.base.mr.head_sha, cwd=self.src)
        self.assertTrue((self.src / self.vendor).is_dir())
        self.assertNotEqual(git("cat-file", "-e", self.oid, cwd=self.base.repo, check=False).returncode, 0)

    def capture(self):
        return stable_capture(self.src, source_profile=self.profile, gitlinks=self.links,
                              git_dir=self.base.repo, base_sha=self.base.mr.head_sha)

    def job(self, n):
        job = self.backend.directory(n)
        job.mkdir()
        return job

    def test_worker_profiles_accept_large_blobs_without_a_fixed_byte_budget(self):
        oid = b"a" * 40
        size = 513 * 1024**2
        record = b"100644 blob " + oid + b" " + str(size).encode() + b"\tfixture.bin\0"
        for profile in ("default", "large-review"):
            with self.subTest(profile=profile):
                self.assertEqual(evidence._parse_tree(record, "a" * 40, profile)[0][0][3], size)

    def test_file_backed_worker_capture_keeps_patch_above_inline_limit(self):
        def capture():
            archive = tempfile.TemporaryFile(dir=self.tmp)
            self.addCleanup(archive.close)
            return stable_capture(self.src, output=archive, source_profile=self.profile, gitlinks=self.links,
                                  git_dir=self.base.repo, base_sha=self.base.mr.head_sha)

        (self.src / "README.md").write_text("changed Worker source\n")
        engine = mock.Mock()
        engine.execute.return_value = ExecutionResult(body="fixture review")
        engine.capture_source.side_effect = capture
        self.backend.factory = mock.Mock(return_value=engine)
        self.backend.projects["98"]["source_profile"] = self.profile
        with mock.patch.object(evidence, "WORKER_INLINE_PATCH_BYTES", 32):
            self.assertEqual(self.backend.execute(self.request())["status"], "succeeded")
            preview = self.backend.artifact(1)
            self.assertIsNone(preview["patch"])
            member = self.backend.artifact(1, member=preview["patch_member"])
        patch = base64.b64decode(member["data_base64"])
        self.assertIn(b"+changed Worker source", patch)
        self.assertEqual(evidence.sha(patch), preview["evidence"]["patch_sha256"])

    def test_registered_scope_survives_two_discussion_turns_and_broker_restart(self):
        conversations = []
        engine = mock.Mock()
        def execute(context):
            conversations.append(json.loads(context.task.body))
            return ExecutionResult(body="fixture review", executor_session_id="test-session",
                                   metadata={"adapter": "opencode"})
        engine.execute.side_effect = execute
        engine.capture_source.side_effect = self.capture
        project = {"source_profile": self.profile, "merge_requests": [1]}
        self.backend.projects["98"].update(project)
        self.backend.factory = mock.Mock(return_value=engine)

        outside = self.request(3)
        outside["task"]["noteable_iid"] = outside["baseline"]["iid"] = 2
        with self.assertRaisesRegex(ValueError, "outside registered project scope"):
            self.backend.execute(outside)
        self.assertFalse(self.backend.directory(3).exists())
        self.backend.factory.assert_not_called()

        self.assertEqual(self.backend.execute(self.request())["status"], "succeeded")
        first = self.backend.artifact(1)
        self.assertEqual(first["manifest"]["gitlinks"], self.links)
        self.backend.close()
        self.backend = self.broker(lambda *_: engine, worker_workspace=True)
        self.backend.projects["98"].update(project)
        request = self.request(2)
        request["prior"] = {"discussion_notes": [1], "workspace_note": 1}
        self.assertEqual(self.backend.execute(request)["status"], "succeeded")
        self.assertEqual(conversations[-1]["previous_notes"][0]["note_id"], 1)
        self.assertEqual(conversations[-1]["discussion_session"]["session"], "test-session")
        for n in (1, 2):
            state = self.backend.status(n)
            self.assertEqual((state["source_profile"], state["evidence_source"]), (self.profile, "worker"))
            self.assertEqual(self.backend.artifact(n)["manifest"]["gitlinks"], self.links)
        self.backend.recover()
        self.assertEqual(self.backend.artifact(1), first)

    def test_baseline_and_cumulative_patch_preserve_pin_and_independent_history(self):
        self.assertEqual(evidence.baseline_gitlinks(self.base, source_profile=self.profile), self.links)
        job = self.job(1)
        _, binding = evidence.freeze_worker(self.base, self.identity(), job, source_profile=self.profile)
        manifest, patch = evidence.verify(job, binding, source_profile=self.profile, expected_gitlinks=self.links)
        self.assertEqual((manifest["version"], manifest["gitlinks"], manifest["deleted"], patch), (1, self.links, [], b""))
        with tarfile.open(job / "source.tar") as ar:
            placeholder = ar.getmember(self.vendor)
            self.assertTrue(placeholder.isdir())
            self.assertEqual((placeholder.size, placeholder.mode), (0, 0o755))

        index = (self.src / ".git/index").read_bytes()
        (self.src / "gone.c").unlink()
        (self.src / "README.md").write_bytes(b"changed\r\n")
        binary = self.src / "new"
        binary.write_bytes(b"\0\xff\x10")
        binary.chmod(0o755)
        modified = self.capture()
        second = self.job(2)
        snapshot, binding2 = evidence.freeze_worker(self.base, self.identity(), second, captured=modified, source_profile=self.profile)
        m2, patch2 = evidence.verify(second, binding2, source_profile=self.profile, expected_gitlinks=self.links)
        self.assertTrue(snapshot["dirty"])
        self.assertEqual(m2["gitlinks"], self.links)
        self.assertEqual(m2["deleted"], [{"path": "gone.c", "size": 5, "sha256": evidence.sha(b"gone\n")}])
        self.assertIn({"path": "new", "size": 3, "mode": 0o755, "sha256": evidence.sha(b"\0\xff\x10")}, m2["files"])
        self.assertNotIn(self.vendor.encode(), patch2)
        self.assertEqual((self.src / ".git/index").read_bytes(), index)

        restored = self.tmp / "restored"
        restored.mkdir()
        unpack_source(modified, restored, source_profile=self.profile, gitlinks=self.links)
        self.assertEqual(list((restored / self.vendor).iterdir()), [])
        self.assertEqual((restored / "README.md").read_bytes(), b"changed\r\n")
        self.assertEqual((restored / "new").read_bytes(), binary.read_bytes())
        git("clone", "-q", str(self.base.repo), str(self.tmp / "replay"), cwd=self.tmp)
        replay = self.tmp / "replay"
        git("checkout", "-q", self.base.mr.head_sha, cwd=replay)
        git("apply", "--binary", str(second / "changes.patch"), cwd=replay)
        self.assertEqual(stable_capture(replay, source_profile=self.profile, gitlinks=self.links,
                                        git_dir=self.base.repo, base_sha=self.base.mr.head_sha), modified)
        self.assertTrue(git("ls-files", "--stage", "--", self.vendor, cwd=replay).stdout.startswith("160000 " + self.oid + " "))

        for n, folder, snap, receipt in ((1, job, manifest["snapshot"], binding), (2, second, snapshot, binding2)):
            state = {"request": self.request(n), "snapshot": snap, "evidence": receipt, "status": "completed",
                     "source_profile": self.profile}
            (folder / "state.json").write_text(json.dumps(state))
        self.backend.close()
        self.assertEqual(share(self.backend.root, apply=True)["verified"], 2)

    def test_unapproved_corrupt_and_unverifiable_gitlinks_refused(self):
        with self.assertRaises(ValueError):
            evidence.baseline_gitlinks(self.base)
        with self.assertRaises(ValueError):
            evidence.freeze_worker(self.base, self.identity(), self.job(1))
        raw = self.capture()
        for name, kind in ((self.vendor, tarfile.REGTYPE), (self.vendor, tarfile.SYMTYPE),
                           (self.vendor + "/new.c", tarfile.REGTYPE), ("wrong", tarfile.DIRTYPE)):
            output = io.BytesIO()
            with tarfile.open(fileobj=output, mode="w") as ar:
                info = tarfile.TarInfo(name)
                info.type = kind
                info.mode = 0o755
                ar.addfile(info)
            with self.subTest(name=name, kind=kind), self.assertRaises(ValueError):
                evidence.freeze_worker(self.base, self.identity(), self.backend.directory(1),
                                       captured=output.getvalue(), source_profile=self.profile)
        folder = self.job(2)
        _, binding = evidence.freeze_worker(self.base, self.identity(), folder, captured=raw, source_profile=self.profile)
        with self.assertRaises(ValueError):
            evidence.verify(folder, binding)
        with self.assertRaises(ValueError):
            evidence.verify(folder, binding, source_profile=self.profile)
        # Even rehashing a forged manifest cannot establish a different foreign commit.
        path = folder / "evidence.json"
        forged = json.loads(path.read_text())
        forged["gitlinks"][self.vendor] = self.base.mr.head_sha
        path.write_text(json.dumps(forged))
        binding["manifest_sha256"] = evidence.sha(path.read_bytes())
        with self.assertRaises(ValueError):
            evidence.verify(folder, binding, source_profile=self.profile, expected_gitlinks=self.links)

class LargeArchiveTests(WorkspaceTestCase):
    def test_worker_freezes_large_tree_and_long_paths(self):
        count = 12500
        self.origin.commit({f"{index:05d}-" + "x" * 240: "" for index in range(count)})
        self.origin.push()
        base = WorkerBaseline.prepare(self.manager, self.identity(), self.baseline(), self.origin.url)
        src = self.tmp / "worker"
        git("clone", "-q", str(base.repo), str(src), cwd=self.tmp)
        git("checkout", "-q", base.mr.head_sha, cwd=src)
        job = self.tmp / "jobs" / "note-1"
        job.mkdir(parents=True)
        with tempfile.TemporaryFile(dir=self.tmp) as raw:
            stable_capture(src, git_dir=base.repo, base_sha=base.mr.head_sha, output=raw)
            _, binding = evidence.freeze_worker(base, self.identity(), job, captured=raw)
        manifest, patch = evidence.verify(job, binding)
        self.assertGreaterEqual(len(manifest["files"]), count)
        self.assertGreater((job / "evidence.json").stat().st_size, 4 * 1024**2)
        self.assertEqual(patch, b"")
        large = SourceTarInfo("large.bin")
        large.size = 8 * 1024**3
        with tarfile.open(fileobj=io.BytesIO(large.tobuf(tarfile.USTAR_FORMAT, "utf-8", "strict"))) as archive:
            self.assertEqual(archive.next().size, large.size)

    def test_default_worker_archive_exceeds_legacy_transfer_budget(self):
        payload = self.origin.work / "fixture.bin"
        with payload.open("wb") as stream:
            stream.truncate(32 * 1024**2 + 1)
        git("add", "--", payload.name, cwd=self.origin.work)
        git("commit", "-qm", "larger fixture", cwd=self.origin.work)
        self.origin.push()
        base = WorkerBaseline.prepare(self.manager, self.identity(), self.baseline(), self.origin.url)
        job = self.tmp / "jobs" / "note-1"
        job.mkdir(parents=True)
        _, binding = evidence.freeze_worker(base, self.identity(), job)
        m, patch = evidence.verify(job, binding)
        with payload.open("rb") as f:
            expected = hashlib.file_digest(f, "sha256").hexdigest()
        self.assertEqual(patch, b"")
        self.assertIn({"path": payload.name, "size": payload.stat().st_size, "mode": 0o644, "sha256": expected}, m["files"])
        restored = self.tmp / "restored"
        restored.mkdir()
        legacy = self.tmp / "legacy"
        legacy.mkdir()
        raw = (job / "source.tar").read_bytes()
        with self.assertRaisesRegex(ValueError, "budget"):
            unpack_source(raw, legacy)
        unpack_source(raw, restored, source_profile="default")
        with (restored / payload.name).open("rb") as f:
            self.assertEqual(hashlib.file_digest(f, "sha256").hexdigest(), expected)
