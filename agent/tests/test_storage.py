import fcntl
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from real_agent.deployment import SITE
from real_agent.storage import StorageBudget, StorageExceeded, StoragePolicy, inventory, main


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.budget = StorageBudget(self.root)

    def cache(self, status="succeeded"):
        key = "a" * 64
        path = self.root / "cache" / key
        path.mkdir(parents=True)
        (path / "object").write_bytes(b"cache")
        task = self.root / "tasks/run"
        task.mkdir(parents=True)
        (task / "state.json").write_text(json.dumps({"status": status, "cache_key": key}))
        (task / "rescue").mkdir()
        (task / "rescue/source").write_text("preserve")
        return path, task

    def test_invalid_policy(self):
        for value in (0, -1, True, 0.5):
            with self.assertRaises(ValueError):
                StoragePolicy(task_bytes=value)

    def test_budget_and_free_capacity(self):
        (self.root / "file").write_bytes(b"x" * 100)
        self.budget = StorageBudget(self.root, StoragePolicy(total_bytes=99))
        with self.assertRaises(StorageExceeded):
            self.budget.check()
        with mock.patch("real_agent.storage.shutil.disk_usage", return_value=type("Usage", (), {"free": 0})()):
            with self.assertRaises(StorageExceeded):
                StorageBudget(self.root).check()

    def test_unset_byte_budgets_still_require_free_capacity(self):
        (self.root / "file").touch()
        policy = StoragePolicy(task_bytes=None, cache_bytes=None, total_bytes=None, min_free_bytes=10)
        budget = StorageBudget(self.root, policy)
        with (mock.patch("real_agent.storage.shutil.disk_usage", return_value=mock.Mock(free=30)),
              mock.patch("real_agent.storage.inventory", side_effect=AssertionError("unneeded inventory"))):
            budget.check(self.root, reserve=20)
            with self.assertRaises(StorageExceeded):
                budget.check(self.root, reserve=21)

    def test_scan_does_not_follow_links(self):
        (self.root / "external").symlink_to("/usr")
        names = [row[0] for row in inventory(self.root)]
        self.assertEqual(names, [".", "external"])
        with self.assertRaises(StorageExceeded):
            inventory(self.root, max_entries=1)

    def test_gc_requires_exact_confirmation_and_preserves_evidence(self):
        cache, task = self.cache()
        plan = self.budget.gc_plan()
        with self.assertRaises(StorageExceeded):
            self.budget.apply_gc("wrong")
        self.budget.apply_gc(plan["plan_id"])
        self.assertFalse(cache.exists())
        self.assertEqual((task / "rescue/source").read_text(), "preserve")
        self.assertTrue((task / "state.json").exists())
        audit = list((self.root / "maintenance").glob("*.json"))
        self.assertEqual(json.loads(audit[0].read_text())["status"], "completed")

    def test_changed_plan_and_unfinished_tasks_refuse_gc(self):
        cache, task = self.cache()
        old = self.budget.gc_plan()
        (cache / "new").write_text("new")
        with self.assertRaises(StorageExceeded):
            self.budget.apply_gc(old["plan_id"])
        (task / "state.json").write_text(json.dumps({"status": "cleanup_blocked"}))
        with self.assertRaises(StorageExceeded):
            self.budget.gc_plan()
        self.assertTrue(cache.exists())

    def test_unknown_cache_is_not_deleted(self):
        unknown = self.root / "cache/unknown"
        unknown.mkdir(parents=True)
        self.assertEqual(self.budget.gc_plan()["targets"], [])
        self.assertTrue(unknown.exists())

    def test_offline_cli_refuses_live_owner(self):
        with (self.root / "owner.lock").open("a+") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            with mock.patch("sys.argv", ["storage", str(self.root), "plan"]):
                with self.assertRaises(BlockingIOError):
                    main()

    def test_offline_shared_report_shows_the_runtime_policy(self):
        shared = self.root / "shared"
        shared.mkdir()
        with (mock.patch.dict(SITE["resources"]["storage"], task_mib=17, max_entries=100),
              mock.patch("real_agent.storage.RUNTIME_ENVIRONMENTS", shared),
              mock.patch("sys.argv", ["storage", str(self.root), "report", "--shared-environments"]),
              mock.patch("sys.stdout", new_callable=io.StringIO) as output):
            main()
        policy = json.loads(output.getvalue())["policy"]
        self.assertEqual(policy["task_bytes"], 17 * 1024**2)
        self.assertEqual(policy["max_entries"], 100)
