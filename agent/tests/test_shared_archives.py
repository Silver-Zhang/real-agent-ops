"""Control evidence remains independently restorable after sharing identical tar files."""
import json
import os
from pathlib import Path
import shutil
import tempfile
from unittest import mock

from real_agent import evidence
from real_agent.handoff import unpack_source
from real_agent.worker_baseline import WorkerBaseline
from real_agent.worker_source import stable_capture
from tests.gitsupport import git
from tests.test_opencode import PipelineFixture
from tools.share_archives import share


class SharedArchiveTests(PipelineFixture):
    def test_current_and_migrated_jobs_keep_independent_verified_history(self):
        backend = self.broker(mock.Mock(), worker_workspace=True)
        base = WorkerBaseline.prepare(backend.repo_cache, self.identity(), self.baseline(), self.origin.url)
        source = self.tmp / "synthetic-source"
        source.mkdir()
        binary = source / "new.bin"
        binary.write_bytes(b"\x00\xfe")
        binary.chmod(0o755)

        def record(note):
            job = backend.directory(note)
            job.mkdir()
            snapshot, binding = evidence.freeze_worker(base, self.identity(), job, captured=stable_capture(source))
            state = {"request": self.request(note), "snapshot": snapshot, "evidence": binding, "status": "completed"}
            (job / "state.json").write_text(json.dumps(state))
            return job / "source.tar", binding

        first, binding1 = record(1)
        second, binding2 = record(2)
        self.assertTrue(first.samefile(second))
        self.assertEqual(first.stat().st_mode & 0o777, 0o400)
        binary.write_bytes(b"changed later")
        third, _ = record(3)
        self.assertFalse(first.samefile(third))

        # Re-create separate writable v1 file, as an older release would leave it.
        legacy = second.with_name("older.tar")
        shutil.copyfile(second, legacy)
        os.replace(legacy, second)
        first_bytes = first.read_bytes()
        manifest_before = (second.parent / "evidence.json").read_bytes()
        with self.assertRaises(BlockingIOError):
            share(backend.root, apply=True)
        backend.close()
        ref = "refs/real-agent/baselines/" + base.mr.head_sha
        git("update-ref", "-d", ref, cwd=base.repo)
        self.assertEqual(share(backend.root)["verified"], 3)
        self.assertFalse(first.samefile(second))
        self.assertEqual(share(backend.root, apply=True), {"verified": 3, "linked": 1, "retained": 0, "unverified": []})
        self.assertEqual(git("rev-parse", ref, cwd=base.repo).stdout.strip(), base.mr.head_sha)
        self.assertEqual(share(backend.root, apply=True)["linked"], 0)
        self.assertTrue(first.samefile(second))
        self.assertEqual((second.parent / "evidence.json").read_bytes(), manifest_before)
        for archive, binding in ((first, binding1), (second, binding2)):
            evidence.verify(archive.parent, binding)
            self.assertEqual(archive.read_bytes(), first_bytes)
            with tempfile.TemporaryDirectory() as tmp:
                unpack_source(archive.read_bytes(), Path(tmp))
                self.assertEqual((Path(tmp) / "new.bin").read_bytes(), b"\x00\xfe")
                self.assertTrue((Path(tmp) / "new.bin").stat().st_mode & 0o100)
                self.assertFalse((Path(tmp) / "README.md").exists())
        damaged = second.with_name("damaged")
        damaged.write_bytes(b"retain for review")
        os.replace(damaged, second)
        self.assertEqual(share(backend.root, apply=True)["unverified"], ["note-2"])
        self.assertEqual(second.read_bytes(), b"retain for review")
        self.assertEqual(first.read_bytes(), first_bytes)
