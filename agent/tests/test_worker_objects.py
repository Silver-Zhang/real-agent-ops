"""Reachability, physical sharing and history retention with real Git objects."""
from pathlib import Path
import shutil
import tempfile
import unittest

from real_agent.worker_baseline import WorkerBaseline
from real_agent.worker_objects import install, release_unused
from real_agent.workspace import GitRepositoryCache, MergeRequestBaseline, WorkspaceIdentity
from tests.gitsupport import Origin, git


class WorkerObjectTests(unittest.TestCase):
    def test_scoped_history_survives_peer_retirement_and_cache_gc(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            origin = Origin(root / "origin", "topic")
            base = origin.commit({"shared": "before\n"})
            head = origin.commit({"change": "only on topic\n"})
            origin.push()
            git("checkout", "-qb", "other", base, cwd=origin.work)
            secret = origin.commit({"other": "out of scope"})
            git("push", origin.url, "other", cwd=origin.work)
            cache = GitRepositoryCache(root / "cache")
            views = []
            for iid, branch, tip, unrelated in ((1, "topic", head, secret), (2, "topic", head, secret),
                                                 (3, "other", secret, head)):
                mr = MergeRequestBaseline(42, iid, 42, branch, tip, base_sha=base, start_sha=base)
                baseline = WorkerBaseline.prepare(cache, WorkspaceIdentity(42, "MergeRequest", iid), mr, origin.url)
                view = root / f"mr-{iid}"
                git("init", "-q", str(view), cwd=root)
                packs = view / ".git/objects/shared/pack"
                packs.mkdir(parents=True)
                info = view.stat()
                install(baseline, view, (info.st_dev, info.st_ino))
                (view / ".git/objects/info/alternates").write_text("shared\n")
                git("checkout", "-qb", "work", tip, cwd=view)
                self.assertNotEqual(git("cat-file", "-e", unrelated, cwd=view, check=False).returncode, 0)
                views.append(packs)
            files = list(views[0].glob("*.pack"))
            self.assertEqual(len(files), 2)
            for pack in files:
                self.assertTrue(pack.samefile(views[1] / pack.name))
            common = [p for p in files if (views[2] / p.name).exists()]
            self.assertEqual(len(common), 1)
            self.assertTrue(common[0].samefile(views[2] / common[0].name))
            shutil.rmtree(root / "mr-1")
            release_unused(baseline.repo)
            git("gc", "--prune=now", cwd=baseline.repo)
            git("fsck", "--full", cwd=root / "mr-2")
            self.assertEqual((root / "mr-2/shared").read_text(), "before\n")
            canonical = baseline.repo / "objects/pack"
            for pack in files:
                self.assertTrue((canonical / pack.name).samefile(views[1] / pack.name))
            shutil.rmtree(root / "mr-2")
            shutil.rmtree(root / "mr-3")
            release_unused(baseline.repo)
            self.assertFalse(list(canonical.glob("*.keep")))
            git("gc", "--prune=now", cwd=baseline.repo)
            git("cat-file", "-e", head, cwd=baseline.repo)
