"""Exercise a second site and interrupt result publication on a real filesystem."""
import hashlib
import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest import mock

from real_agent import compute_results
from real_agent.environments import Environments
from real_agent.local_runtime import LocalRuntime
from real_agent.site_settings import read_profile
from real_agent.storage import StorageExceeded, StoragePolicy
from tests.site_fixture import fixture_site, write_profile
from tests.test_compute_environments import FakeEnvironment


class KeepTests(unittest.TestCase):
    key, note = "98-mr-889", "note-71"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        site = fixture_site()
        site["paths"]["runtime_home"] = str(root)
        site["resources"]["storage"].update(min_free_mib=1, task_mib=1)
        profile = root / "deployment.toml"
        write_profile(profile, site)
        site = read_profile(profile)
        self.data = Path(site["paths"]["runtime_home"]) / "environments"
        self.build = self.data / "98/mr-889/build"
        self.legacy = self.data / "98/mr-891/build"
        self.legacy.mkdir(mode=0o700, parents=True)
        (self.legacy / "old-object.o").write_text("existing before startup")
        self.docker = FakeEnvironment()
        self.runtime = LocalRuntime(root / "runtime-state", self.docker,
                                   storage_policy=StoragePolicy.for_shared_workspace(site["resources"]["storage"]))
        self.addCleanup(self.runtime.close)
        self.env = self.start()
        self.addCleanup(lambda: self.env.close())
        self.build.mkdir(mode=0o700, parents=True)
        for filename in ("a", "b", "CMakeCache.txt"):
            (self.build / filename).write_text(filename)
        self.dest = self.runtime.storage.results_root / "98/mr-889" / self.note
        with mock.patch.object(self.env, "shared_source", return_value=self.build):
            self.env.call(self.key, self.note, "acquire", mode="temporary", seconds=0)

    def start(self):
        return Environments(self.runtime, self.docker, shared_workspaces=self.data.parent,
                            data_root=self.data, watch=False)

    def keep(self, *files):
        return self.env.call(self.key, self.note, "keep", files=list(files))

    def interrupted(self, after_rename):
        original_copy = compute_results.copy_result
        original_sync = compute_results.sync_directory
        def copy(*args):
            original_copy(*args)
            if not after_rename:
                os.kill(os.getpid(), signal.SIGKILL)
        def sync(path):
            original_sync(path)
            if after_rename and self.dest.is_dir() and path == self.dest.parent:
                os.kill(os.getpid(), signal.SIGKILL)
        child = os.fork()
        if child == 0:
            try:
                with mock.patch.object(compute_results, "copy_result", copy), mock.patch.object(compute_results, "sync_directory", sync):
                    self.keep("a", "b")
            finally:
                os._exit(1)
        _, status = os.waitpid(child, 0)
        self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGKILL)
        self.assertEqual(self.dest.exists(), after_rename)
        inode = self.dest.stat().st_ino if after_rename else None
        self.assertTrue((self.build / "a").is_file() and (self.build / "b").is_file())
        self.assertIn("pending", self.env.retention("workspace", key=self.key, apply=True)["skip"])
        with self.assertRaisesRegex(StorageExceeded, "pending"):
            self.runtime.storage.gc_plan()
        self.env.close()
        self.env = self.start()
        saved = self.keep("a", "b")
        self.assertEqual(saved["paths"], ["results/98/mr-889/note-71/a", "results/98/mr-889/note-71/b"])
        self.assertEqual(sorted(f.name for f in self.dest.parent.iterdir()), [self.note])
        if after_rename:
            self.assertEqual(self.dest.stat().st_ino, inode)
        for name in ("a", "b"):
            self.assertEqual(hashlib.sha256((self.dest / name).read_bytes()).digest(), hashlib.sha256(name.encode()).digest())
        self.assertEqual(self.env.retention("retry-keep", key=self.key), saved)
        self.assertTrue(self.keep("b").get("error"))
        self.env.retention("workspace", key=self.key, apply=True)
        self.assertFalse(self.build.parent.exists())
        self.assertTrue((self.dest / "b").is_file())

    def test_process_kill_after_first_file_retries_whole_batch(self):
        self.interrupted(False)

    def test_hub_result_reconciliation_returns_every_published_batch(self):
        key = "98-hub-889"
        build = self.data / "98/hub-889/build"
        build.mkdir(mode=0o700, parents=True)
        for note in ("note-500000000000001", "note-500000000000002"):
            (build / "result").write_text(note)
            compute_results.publish(self.runtime.storage, key, note, ["result"],
                                    compute_results.source_identities(build, ["result"]))
        self.assertEqual(self.env.retention("retry-keep", key=key)["batches"], {
            f"note-{number}": [f"results/98/hub-889/note-{number}/result"]
            for number in (500000000000001, 500000000000002)})

    def test_process_kill_after_publish_reuses_complete_directory(self):
        self.interrupted(True)

    def test_existing_build_uses_regular_cleanup_after_upgrade(self):
        inventory = self.runtime.root / "legacy-builds.json"
        self.assertFalse(inventory.exists())
        inventory.write_text('["98-mr-891"]')  # Left behind by the previous release.
        self.env.close()
        self.env = self.start()
        self.assertGreater(self.env.retention("workspace", key="98-mr-891")["bytes"], 0)
        self.assertTrue((self.legacy / "old-object.o").is_file())
        self.env.retention("workspace", key="98-mr-891", apply=True)
        self.assertFalse(self.legacy.parent.exists())
        self.assertTrue(self.build.is_dir())

    def test_retry_refuses_modified_input_and_preserves_old_build(self):
        with mock.patch.object(compute_results, "copy_result", side_effect=OSError("save interrupted")):
            self.assertIn("pending", self.keep("a")["error"])
        (self.build / "a").write_text("changed after interruption")
        with self.assertRaisesRegex(ValueError, "original result changed"):
            self.env.retention("retry-keep", key=self.key)
        self.assertFalse(self.dest.exists())
        self.assertIn("pending", self.env.retention("workspace", key=self.key, apply=True)["skip"])

    def test_invalid_selection_and_disk_budget_keep_originals(self):
        (self.build / "link").symlink_to(self.legacy / "old-object.o")
        for files in (["link"], ["../old-result"], ["."], ["/etc/passwd"], ["missing"], ["a", "run/a"]):
            self.assertIn("error", self.keep(*files))
        self.assertNotIn("keep_pending", self.env.load(self.env.directory(self.key)))
        (self.build / "large").write_bytes(b"x" * 400_000)
        (self.build / "unrelated").write_bytes(b"y" * 300_000)
        self.assertIn("pending", self.keep("large")["error"])
        self.assertFalse(self.dest.exists())
        self.assertEqual((self.build / "large").stat().st_size, 400_000)
        self.assertTrue(self.env.retention("workspace", key=self.key, apply=True)["skip"])
        # Use the unchanged site budget and free unrelated bytes, then retry.
        (self.build / "unrelated").unlink()
        self.assertIn("paths", self.env.retention("retry-keep", key=self.key))
        (self.build / "unrelated").write_bytes(b"x" * 300_000)
        with self.assertRaisesRegex(StorageExceeded, "task disk"):
            self.runtime.storage.check(self.build.parent)
        self.env.retention("workspace", key=self.key, apply=True)
        self.assertGreaterEqual(self.runtime.storage.report()["total_bytes"], 400_000)
        self.assertEqual((self.dest / "large").stat().st_size, 400_000)
