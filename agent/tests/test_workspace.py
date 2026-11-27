"""Workspace lifecycle tests.

These run real ``git`` against a throw-away bare repository. Nothing touches the
network, RMC, or any real checkout, but every operation the service performs
(clone --bare, worktree add, fetch, ff-only merge, worktree remove, branch -D,
bundle) is exercised for real — a mock of git would prove nothing about the
parts that actually break (registrations, refs, shared object storage).
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from real_agent import workspace as workspace_module
from real_agent.store import Store
from real_agent.workspace import (
    MergeRequestBaseline,
    NullBaselineResolver,
    StaticBaselineResolver,
    WorkspaceBaselineError,
    WorkspaceDirtyError,
    WorkspaceIdentity,
    WorkspaceIdentityError,
    WorkspaceManager,
    WorkspaceUnsafeError,
)
from tests.gitsupport import Origin, git, head_of, status_porcelain


class WorkspaceTestCase(unittest.TestCase):
    """Base: a temp tree, an origin repo, a store and a manager."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="real-agent-ws-"))
        self.addCleanup(_rmtree, self.tmp)
        self.origin = Origin(self.tmp / "origin")
        self.store = Store(str(self.tmp / "state" / "agent.sqlite3"))
        self.manager = self.make_manager()

    def make_manager(self, **overrides) -> WorkspaceManager:
        kwargs = dict(
            workspace_root=self.tmp / "root" / "workspaces",
            repo_cache_root=self.tmp / "root" / "repos",
            archive_root=self.tmp / "root" / "archived",
        )
        kwargs.update(overrides)
        return WorkspaceManager(self.store, **kwargs)

    def identity(self, iid: int = 1, project_id: int = 98,
                 noteable_type: str = "MergeRequest") -> WorkspaceIdentity:
        return WorkspaceIdentity(project_id, noteable_type, iid)

    def baseline(self, iid: int = 1, project_id: int = 98,
                 branch: str | None = None, head_sha: str | None = None,
                 **overrides) -> MergeRequestBaseline:
        """The fixture's merge request source branch is ``main`` for brevity."""
        values = dict(
            project_id=project_id,
            iid=iid,
            source_project_id=project_id,
            source_branch=branch or self.origin.branch,
            head_sha=head_sha or self.origin.branch_head(self.origin.branch),
            target_branch="develop",
        )
        values.update(overrides)
        return MergeRequestBaseline(**values)

    def ensure(self, identity: WorkspaceIdentity | None = None, **kwargs):
        identity = identity or self.identity()
        kwargs.setdefault("remote_url", self.origin.url)
        if "baseline" not in kwargs:
            kwargs["baseline"] = self.baseline(iid=identity.iid,
                                               project_id=identity.project_id)
        return self.manager.ensure(identity, **kwargs)


def _rmtree(path: Path) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


class IdentityTests(unittest.TestCase):
    def test_key_matches_ingress_format(self):
        identity = WorkspaceIdentity(98, "MergeRequest", 893)
        self.assertEqual(identity.key, "98:MergeRequest:893")

    def test_directory_and_branch(self):
        mr = WorkspaceIdentity(98, "MergeRequest", 7)
        issue = WorkspaceIdentity(98, "Issue", 7)
        self.assertEqual(mr.directory, "7")
        self.assertEqual(issue.directory, "issue-7")
        self.assertNotEqual(mr.directory, issue.directory, "MR and Issue must not collide")
        self.assertEqual(mr.branch, "agent/mr-7")
        self.assertEqual(issue.branch, "agent/issue-7")

    def test_rejects_non_positive_and_non_integer(self):
        for args in ((0, "MergeRequest", 1), (-1, "MergeRequest", 1),
                     (98, "MergeRequest", 0), (98, "MergeRequest", -3),
                     (98, "MergeRequest", "7"), (True, "MergeRequest", 1),
                     (98, "MergeRequest", 7.0)):
            with self.subTest(args=args):
                with self.assertRaises(WorkspaceIdentityError):
                    WorkspaceIdentity(*args)

    def test_rejects_unknown_noteable_type(self):
        for value in ("MergeRequest/../../etc", "Note", "", "merge_request"):
            with self.subTest(value=value):
                with self.assertRaises(WorkspaceIdentityError):
                    WorkspaceIdentity(98, value, 1)

    def test_from_key_round_trip(self):
        identity = WorkspaceIdentity(98, "MergeRequest", 893)
        self.assertEqual(WorkspaceIdentity.from_key(identity.key), identity)
        with self.assertRaises(WorkspaceIdentityError):
            WorkspaceIdentity.from_key("98:MergeRequest")


class BaselineTests(unittest.TestCase):
    """The baseline is the only source of truth for what to check out."""

    SHA = "a" * 40

    def make(self, **overrides) -> MergeRequestBaseline:
        values = dict(project_id=98, iid=7, source_project_id=98,
                      source_branch="feature/x", head_sha=self.SHA)
        values.update(overrides)
        return MergeRequestBaseline(**values)

    def test_accepts_a_normal_merge_request(self):
        baseline = self.make()
        self.assertEqual(baseline.source_branch, "feature/x")
        self.assertEqual(baseline.head_sha, self.SHA)

    def test_rejects_a_cross_fork_merge_request(self):
        with self.assertRaises(WorkspaceBaselineError):
            self.make(source_project_id=31)

    def test_rejects_bad_shas(self):
        for sha in ("", "abc", "A" * 40, "a" * 39, "z" * 40):
            with self.subTest(sha=sha):
                with self.assertRaises(WorkspaceBaselineError):
                    self.make(head_sha=sha)

    def test_rejects_unusable_branch_names(self):
        for branch in ("", "-x", "a..b", "feature/", "x.lock", "with space", "a@{1}"):
            with self.subTest(branch=branch):
                with self.assertRaises(WorkspaceBaselineError):
                    self.make(source_branch=branch)

    def test_rejects_bad_ids(self):
        for overrides in ({"project_id": 0}, {"iid": -1}, {"source_project_id": 0}):
            with self.subTest(overrides=overrides):
                with self.assertRaises(WorkspaceBaselineError):
                    self.make(**overrides)

    def test_resolvers(self):
        baseline = self.make()
        static = StaticBaselineResolver()
        static.add(baseline)
        identity = WorkspaceIdentity(98, "MergeRequest", 7)
        self.assertEqual(static(identity), baseline)
        self.assertIsNone(static(WorkspaceIdentity(98, "MergeRequest", 8)))
        self.assertIsNone(NullBaselineResolver()(identity))


class CreateAndReuseTests(WorkspaceTestCase):
    def test_creates_a_worktree_at_the_expected_path(self):
        handle = self.ensure()

        self.assertTrue(handle.created)
        expected = self.tmp / "root" / "workspaces" / "98" / "1"
        self.assertEqual(Path(handle.paths.root), expected)
        self.assertTrue((expected / "src" / "README.md").is_file())
        self.assertTrue((expected / "meta.json").is_file())
        self.assertEqual(head_of(expected / "src"), self.origin.head)
        self.assertEqual(handle.record.state, "active")
        self.assertEqual(handle.record.branch, "agent/mr-1")
        self.assertEqual(handle.record.base_sha, self.origin.head)
        self.assertEqual(handle.record.source_branch, "main")

    def test_creation_without_a_baseline_is_refused(self):
        identity = self.identity()
        with self.assertRaises(WorkspaceBaselineError):
            self.manager.ensure(identity, remote_url=self.origin.url)
        self.assertFalse((self.tmp / "root" / "workspaces" / "98" / "1").exists())
        self.assertIsNone(self.store.get_workspace(identity.key))

    def test_the_default_branch_is_never_silently_used(self):
        # origin's default branch is `develop`; the merge request says `main`.
        # The workspace must follow the merge request, not origin/HEAD.
        self.origin.new_branch("develop", {"develop.txt": "default branch\n"})
        self.origin.set_bare_head("develop")

        handle = self.ensure(baseline=self.baseline(branch="main"))

        self.assertEqual(handle.record.source_branch, "main")
        self.assertTrue((handle.paths.src / "README.md").is_file())
        self.assertFalse((handle.paths.src / "develop.txt").exists(),
                         "checking out the default branch would be a silent, wrong review")

    def test_head_must_exist_in_the_mirror(self):
        with self.assertRaises(WorkspaceBaselineError):
            self.ensure(baseline=self.baseline(head_sha="b" * 40))

    def test_source_branch_must_exist_in_the_mirror(self):
        with self.assertRaises(WorkspaceBaselineError):
            self.ensure(baseline=self.baseline(branch="feature/never-pushed"))

    def test_rewritten_source_branch_is_refused(self):
        other = self.origin.new_branch("other", {"other.txt": "x\n"})
        with self.assertRaises(WorkspaceBaselineError):
            self.ensure(baseline=self.baseline(branch="main", head_sha=other))

    def test_stale_but_reachable_head_is_refused(self):
        old = self.origin.head
        self.origin.commit({"later.cpp": "// later\n"}, message="newer")
        self.origin.push()
        with self.assertRaises(WorkspaceBaselineError):
            self.ensure(baseline=self.baseline(head_sha=old))

    def test_second_task_for_the_same_mr_reuses_the_workspace(self):
        first = self.ensure()
        (first.paths.src / "local.txt").write_text("agent edit\n", encoding="utf-8")

        second = self.ensure(allow_dirty=True)

        self.assertFalse(second.created)
        self.assertEqual(second.paths.src, first.paths.src)
        self.assertTrue((second.paths.src / "local.txt").is_file())
        self.assertEqual(len(self.store.list_workspaces()), 1)

    def test_dirty_workspace_is_refused_by_default(self):
        handle = self.ensure()
        (handle.paths.src / "README.md").write_text("edited\n", encoding="utf-8")

        with self.assertRaises(WorkspaceDirtyError):
            self.ensure()

        status = self.manager.status(self.identity())
        self.assertTrue(status.dirty)
        self.assertIn("README.md", status.changed_paths)

    def test_reuse_with_a_changed_source_branch_is_refused(self):
        self.ensure()
        self.origin.new_branch("feature/other", {"x.txt": "x\n"})

        with self.assertRaises(WorkspaceBaselineError):
            self.ensure(baseline=self.baseline(branch="feature/other"))

    def test_different_mrs_get_independent_directories(self):
        one = self.ensure(self.identity(1))
        two = self.ensure(self.identity(2))

        self.assertNotEqual(one.paths.root, two.paths.root)
        (two.paths.src / "only-two.txt").write_text("x\n", encoding="utf-8")
        self.assertFalse((one.paths.src / "only-two.txt").exists())
        self.assertEqual(one.record.branch, "agent/mr-1")
        self.assertEqual(two.record.branch, "agent/mr-2")

    def test_same_iid_in_different_projects_does_not_collide(self):
        a = self.ensure(self.identity(iid=5, project_id=98))
        b = self.ensure(self.identity(iid=5, project_id=99))

        self.assertNotEqual(a.paths.root, b.paths.root)
        self.assertEqual(a.paths.root.parts[-2], "98")
        self.assertEqual(b.paths.root.parts[-2], "99")
        self.assertTrue((self.tmp / "root" / "repos" / "98.git").is_dir())
        self.assertTrue((self.tmp / "root" / "repos" / "99.git").is_dir())

    def test_projects_share_one_object_cache(self):
        for iid in (1, 2, 3):
            self.ensure(self.identity(iid))

        repos = sorted(p.name for p in (self.tmp / "root" / "repos").iterdir())
        self.assertEqual(repos, ["98.git"], "one mirror per project, not per MR")

    def test_worktrees_share_the_object_store_but_not_the_index(self):
        one = self.ensure(self.identity(1))
        two = self.ensure(self.identity(2))

        common_one = git("rev-parse", "--git-common-dir", cwd=one.paths.src).stdout.strip()
        common_two = git("rev-parse", "--git-common-dir", cwd=two.paths.src).stdout.strip()
        gitdir_one = git("rev-parse", "--absolute-git-dir", cwd=one.paths.src).stdout.strip()
        gitdir_two = git("rev-parse", "--absolute-git-dir", cwd=two.paths.src).stdout.strip()

        self.assertEqual(Path(common_one).resolve(), Path(common_two).resolve(),
                         "objects must be shared")
        self.assertNotEqual(gitdir_one, gitdir_two,
                            "each worktree needs its own index/HEAD directory")

    def test_commit_sha_and_metadata_are_recorded(self):
        handle = self.ensure()
        record = self.store.get_workspace(handle.identity.key)

        self.assertIsNotNone(record)
        self.assertEqual(record.path, str(handle.paths.root))
        self.assertEqual(record.repo_path, str(self.tmp / "root" / "repos" / "98.git"))
        self.assertEqual(record.commit_sha, self.origin.head)
        self.assertEqual(record.state, "active")
        self.assertFalse(record.dirty)


class SourceUpdateTests(WorkspaceTestCase):
    def test_clean_workspace_fast_forwards_when_the_source_branch_moves(self):
        handle = self.ensure()
        old_base = handle.record.base_sha
        new_sha = self.origin.commit({"src/new.cpp": "int x;\n"}, message="upstream")
        self.origin.push()

        outcome = self.manager.sync(self.identity())

        self.assertEqual(outcome.status, "updated")
        self.assertEqual(outcome.previous_base, old_base)
        self.assertEqual(outcome.new_base, new_sha)
        self.assertEqual(head_of(handle.paths.src), new_sha)
        self.assertTrue((handle.paths.src / "src" / "new.cpp").is_file())
        self.assertFalse(outcome.dirty)
        self.assertEqual(self.store.get_workspace(self.identity().key).base_sha, new_sha)

    def test_unchanged_source_reports_unchanged(self):
        self.ensure()
        outcome = self.manager.sync(self.identity())
        self.assertEqual(outcome.status, "unchanged")
        self.assertFalse(outcome.changed)

    def test_local_commits_are_never_rewritten(self):
        handle = self.ensure()
        (handle.paths.src / "local.cpp").write_text("// agent\n", encoding="utf-8")
        git("add", "-A", cwd=handle.paths.src)
        git("commit", "--quiet", "-m", "agent work", cwd=handle.paths.src)
        agent_sha = head_of(handle.paths.src)

        self.origin.commit({"upstream.cpp": "// up\n"}, message="upstream moved")
        self.origin.push()

        outcome = self.manager.sync(self.identity())

        self.assertEqual(outcome.status, "diverged")
        self.assertTrue(outcome.conflict_risk)
        self.assertEqual(head_of(handle.paths.src), agent_sha,
                         "an agent commit must never be discarded by a sync")
        self.assertEqual(self.store.get_workspace(self.identity().key).state, "diverged")

    def test_dirty_workspace_blocks_sync(self):
        handle = self.ensure()
        (handle.paths.src / "README.md").write_text("dirty\n", encoding="utf-8")
        self.origin.commit({"x.cpp": "\n"}, message="upstream")
        self.origin.push()

        outcome = self.manager.sync(self.identity())

        self.assertEqual(outcome.status, "blocked")
        self.assertTrue(outcome.dirty)
        self.assertIn("README.md", status_porcelain(handle.paths.src))

    def test_sync_with_allow_dirty_keeps_reporting_the_tree_as_dirty(self):
        handle = self.ensure()
        # Touch a file the upstream commit does not modify, so the merge works.
        (handle.paths.src / "unrelated.txt").write_text("pending edit\n", encoding="utf-8")
        new_sha = self.origin.commit({"other/upstream.cpp": "int u;\n"}, message="upstream")
        self.origin.push()

        outcome = self.manager.sync(self.identity(), allow_dirty=True)

        self.assertEqual(outcome.status, "updated")
        self.assertEqual(outcome.new_base, new_sha)
        self.assertTrue(outcome.dirty, "a merge does not clean the tree")
        record = self.store.get_workspace(self.identity().key)
        self.assertTrue(record.dirty, "the record must not claim a clean tree")
        self.assertTrue(self.manager.status(self.identity()).dirty)
        self.assertEqual((handle.paths.src / "unrelated.txt").read_text(encoding="utf-8"),
                         "pending edit\n", "the edit must survive the fast-forward")


class SnapshotTests(WorkspaceTestCase):
    def test_clean_snapshot_is_just_the_head(self):
        handle = self.ensure()
        snapshot = self.manager.snapshot(self.identity())

        self.assertEqual(snapshot.head_sha, head_of(handle.paths.src))
        self.assertFalse(snapshot.dirty)
        self.assertIsNone(snapshot.patch_sha256)
        self.assertTrue(snapshot.complete)

    def test_dirty_snapshot_hashes_the_uncommitted_diff(self):
        handle = self.ensure()
        (handle.paths.src / "README.md").write_text("changed\n", encoding="utf-8")

        first = self.manager.snapshot(self.identity())
        second = self.manager.snapshot(self.identity())

        self.assertTrue(first.dirty)
        self.assertIsNotNone(first.patch_sha256)
        self.assertTrue(first.complete)
        self.assertEqual(first.patch_sha256, second.patch_sha256)

        (handle.paths.src / "README.md").write_text("changed again\n", encoding="utf-8")
        third = self.manager.snapshot(self.identity())
        self.assertNotEqual(third.patch_sha256, first.patch_sha256,
                            "a different patch must hash differently")

    def test_untracked_file_content_changes_the_snapshot(self):
        handle = self.ensure()
        target = handle.paths.src / "new_file.cpp"
        target.write_text("int first;\n", encoding="utf-8")
        first = self.manager.snapshot(self.identity())

        target.write_text("int second;\n", encoding="utf-8")
        second = self.manager.snapshot(self.identity())

        self.assertTrue(first.dirty)
        self.assertEqual(first.head_sha, second.head_sha, "HEAD did not move")
        self.assertNotEqual(first.patch_sha256, second.patch_sha256,
                            "same path but different bytes must change the identity")

    def test_untracked_binary_content_is_hashed(self):
        handle = self.ensure()
        target = handle.paths.src / "blob.bin"
        target.write_bytes(bytes(range(256)))
        first = self.manager.snapshot(self.identity())

        target.write_bytes(bytes(range(255, -1, -1)))
        second = self.manager.snapshot(self.identity())

        self.assertNotEqual(first.patch_sha256, second.patch_sha256)

    def test_too_many_untracked_files_marks_the_snapshot_incomplete(self):
        handle = self.ensure()
        for index in range(3):
            (handle.paths.src / f"untracked{index}.txt").write_text(
                f"{index}\n", encoding="utf-8")

        with mock.patch.object(workspace_module, "MAX_UNTRACKED_FILES", 1):
            snapshot = self.manager.snapshot(self.identity())

        self.assertTrue(snapshot.dirty)
        self.assertFalse(snapshot.complete,
                         "an incomplete hash must never look like a full snapshot")

    def test_oversized_untracked_files_mark_the_snapshot_incomplete(self):
        handle = self.ensure()
        (handle.paths.src / "big.bin").write_bytes(b"x" * 4096)

        with mock.patch.object(workspace_module, "MAX_UNTRACKED_BYTES", 1024):
            snapshot = self.manager.snapshot(self.identity())

        self.assertFalse(snapshot.complete)

    def test_ignored_files_do_not_affect_the_snapshot(self):
        handle = self.ensure()
        (handle.paths.src / ".gitignore").write_text("build/\n", encoding="utf-8")
        (handle.paths.src / "build").mkdir()
        (handle.paths.src / "build" / "artifact.o").write_bytes(b"\x7fELF")
        git("add", ".gitignore", cwd=handle.paths.src)
        git("commit", "--quiet", "-m", "ignore build", cwd=handle.paths.src)

        snapshot = self.manager.snapshot(self.identity())

        self.assertFalse(snapshot.dirty, "build output must not make the tree dirty")
        self.assertIsNone(snapshot.patch_sha256)


class RestartTests(WorkspaceTestCase):
    def test_metadata_survives_a_new_process(self):
        handle = self.ensure()
        before = self.store.get_workspace(handle.identity.key)

        reopened = Store(str(self.tmp / "state" / "agent.sqlite3"))
        manager = WorkspaceManager(
            reopened,
            workspace_root=self.tmp / "root" / "workspaces",
            repo_cache_root=self.tmp / "root" / "repos",
            archive_root=self.tmp / "root" / "archived",
        )
        after = reopened.get_workspace(handle.identity.key)

        self.assertEqual(after.branch, before.branch)
        self.assertEqual(after.base_sha, before.base_sha)
        self.assertEqual(after.path, str(handle.paths.root))

        again = manager.ensure(self.identity(), remote_url=self.origin.url,
                               refresh=False, baseline=self.baseline())
        self.assertFalse(again.created, "restart must not rebuild an existing workspace")
        self.assertEqual(again.paths.src, handle.paths.src)


class SafetyTests(WorkspaceTestCase):
    def test_identity_cannot_escape_the_root(self):
        for iid in (0, -1, -999):
            with self.subTest(iid=iid):
                with self.assertRaises(WorkspaceIdentityError):
                    self.identity(iid=iid)

    def test_repo_path_rejects_bad_project_ids(self):
        for value in (0, -5, "98", None):
            with self.subTest(value=value):
                with self.assertRaises(WorkspaceIdentityError):
                    self.manager.repo_path(value)

    def test_paths_stay_inside_the_root(self):
        paths = self.manager.paths_for(self.identity(iid=42))
        self.assertTrue(str(paths.root).startswith(str(self.tmp / "root" / "workspaces")))
        self.assertEqual(paths.src.parent, paths.root)

    def test_symlinked_workspace_root_is_refused(self):
        identity = self.identity()
        project_dir = self.tmp / "root" / "workspaces" / "98"
        project_dir.mkdir(parents=True)
        victim = self.tmp / "victim"
        victim.mkdir()
        os.symlink(victim, project_dir / "1")

        with self.assertRaises(WorkspaceUnsafeError):
            self.ensure(identity)
        self.assertEqual(list(victim.iterdir()), [], "the symlink target must stay untouched")

    def test_symlinked_src_is_refused(self):
        identity = self.identity()
        root = self.tmp / "root" / "workspaces" / "98" / "1"
        root.mkdir(parents=True)
        victim = self.tmp / "victim-src"
        victim.mkdir()
        os.symlink(victim, root / "src")

        with self.assertRaises(WorkspaceUnsafeError):
            self.ensure(identity)

    def test_existing_non_worktree_directory_is_never_overwritten(self):
        identity = self.identity()
        src = self.tmp / "root" / "workspaces" / "98" / "1" / "src"
        src.mkdir(parents=True)
        (src / "someone-elses-file.txt").write_text("keep me\n", encoding="utf-8")

        with self.assertRaises(WorkspaceUnsafeError):
            self.ensure(identity)
        self.assertTrue((src / "someone-elses-file.txt").is_file())

    def test_relative_or_shallow_roots_are_rejected(self):
        for root in ("relative/path", "/tmp", "/"):
            with self.subTest(root=root):
                with self.assertRaises(WorkspaceUnsafeError):
                    WorkspaceManager(self.store, workspace_root=root,
                                     repo_cache_root=self.tmp / "root" / "repos")

    def test_workspace_roots_may_not_live_in_the_control_state(self):
        from real_agent.deployment import SETTINGS

        legacy = Path(SETTINGS["LEGACY_CONTROL_HOME"])
        current = Path(SETTINGS["CONTROL_STATE"])
        for root in (legacy / "workspaces", legacy, current / "channels", current):
            with self.subTest(root=root):
                with self.assertRaises(WorkspaceUnsafeError):
                    WorkspaceManager(self.store, workspace_root=root,
                                     repo_cache_root=self.tmp / "root/repos")
        cache = current / "tasks/repos"
        manager = WorkspaceManager(self.store, workspace_root=self.tmp / "root/workspaces", repo_cache_root=cache)
        self.assertEqual(manager.repo_cache_root, cache)

    def test_repo_cache_rejects_a_url_that_looks_like_a_flag(self):
        with self.assertRaises(WorkspaceUnsafeError):
            self.manager.ensure(self.identity(iid=99), baseline=self.baseline(iid=99),
                                remote_url="--upload-pack=touch /tmp/pwned")

    def test_credential_bearing_remote_url_is_refused(self):
        with self.assertRaises(WorkspaceUnsafeError):
            self.manager.ensure(
                self.identity(iid=98), baseline=self.baseline(iid=98),
                remote_url="https://oauth2:glpat-secret@gitlab.example.invalid/g/r.git")
        self.assertFalse((self.tmp / "root" / "repos" / "98.git").exists())


class ArchiveDataSafetyTests(WorkspaceTestCase):
    """Archive must never be the reason work disappears."""

    def make_dirty(self, handle) -> None:
        """One tracked edit plus one brand-new file: both must survive."""
        (handle.paths.src / "README.md").write_text("edited by the agent\n",
                                                     encoding="utf-8")
        (handle.paths.src / "work_in_progress.cpp").write_text(
            "int wip() { return 1; }\n", encoding="utf-8")

    def make_local_commit(self, handle) -> str:
        (handle.paths.src / "committed.cpp").write_text("// agent commit\n", encoding="utf-8")
        git("add", "-A", cwd=handle.paths.src)
        git("commit", "--quiet", "-m", "agent: work not yet pushed", cwd=handle.paths.src)
        return head_of(handle.paths.src)

    def test_clean_archive_unregisters_the_worktree_and_keeps_a_copy(self):
        handle = self.ensure()
        (handle.paths.logs / "run.log").write_text("output\n", encoding="utf-8")

        archived = self.manager.archive(self.identity())

        self.assertIsNotNone(archived)
        self.assertFalse(handle.paths.root.exists())
        self.assertTrue((archived / "logs" / "run.log").is_file())
        self.assertEqual(self.store.get_workspace(self.identity().key).state, "archived")
        self.assertIsNone(self.store.get_workspace(self.identity().key).path)

        listing = git("worktree", "list", "--porcelain",
                      cwd=self.tmp / "root" / "repos" / "98.git").stdout
        self.assertNotIn(str(handle.paths.src), listing)
        branch = git("rev-parse", "--verify", "refs/heads/agent/mr-1",
                     cwd=self.tmp / "root" / "repos" / "98.git", check=False)
        self.assertNotEqual(branch.returncode, 0, "the MR branch must be gone")

    def test_dirty_workspace_is_refused(self):
        handle = self.ensure()
        self.make_dirty(handle)

        with self.assertRaises(WorkspaceUnsafeError) as caught:
            self.manager.archive(self.identity())

        self.assertIn("unsaved work", str(caught.exception))
        self.assertTrue((handle.paths.src / "work_in_progress.cpp").is_file(),
                        "a refused archive must not delete anything")
        branch = git("rev-parse", "--verify", "refs/heads/agent/mr-1",
                     cwd=self.tmp / "root" / "repos" / "98.git", check=False)
        self.assertEqual(branch.returncode, 0, "the branch must survive a refused archive")

    def test_unpushed_commits_are_refused(self):
        handle = self.ensure()
        agent_sha = self.make_local_commit(handle)

        with self.assertRaises(WorkspaceUnsafeError):
            self.manager.archive(self.identity())

        self.assertEqual(head_of(handle.paths.src), agent_sha)
        reachable = git("cat-file", "-e", f"{agent_sha}^{{commit}}",
                        cwd=self.tmp / "root" / "repos" / "98.git", check=False)
        self.assertEqual(reachable.returncode, 0, "the commit must still exist")

    def test_rescue_saves_a_patch_for_dirty_work(self):
        handle = self.ensure()
        self.make_dirty(handle)

        rescue_dir = self.manager.rescue(self.identity())

        self.assertIsNotNone(rescue_dir)
        patch = (rescue_dir / "uncommitted.patch").read_text(encoding="utf-8")
        self.assertIn("edited by the agent", patch)
        self.assertTrue((rescue_dir / "RESTORE.md").is_file())
        self.assertTrue((handle.paths.src / "README.md").is_file(),
                        "rescue copies, it does not move")

    def test_rescue_copies_untracked_files(self):
        handle = self.ensure()
        self.make_dirty(handle)

        rescue_dir = self.manager.rescue(self.identity())

        copied = rescue_dir / "untracked" / "work_in_progress.cpp"
        self.assertTrue(copied.is_file())
        self.assertIn("int wip()", copied.read_text(encoding="utf-8"))

    def test_rescue_bundles_unpushed_commits(self):
        handle = self.ensure()
        agent_sha = self.make_local_commit(handle)

        rescue_dir = self.manager.rescue(self.identity())

        bundle = rescue_dir / "commits.bundle"
        self.assertTrue(bundle.is_file())
        heads = git("bundle", "list-heads", str(bundle), cwd=self.tmp).stdout
        self.assertIn(agent_sha, heads, "the bundle must contain the agent commit")

    def test_rescue_returns_none_for_a_clean_workspace(self):
        self.ensure()
        self.assertIsNone(self.manager.rescue(self.identity()))

    def test_forced_archive_saves_before_removing(self):
        handle = self.ensure()
        self.make_local_commit(handle)

        archived = self.manager.archive(self.identity(), force=True)

        self.assertFalse(handle.paths.root.exists())
        rescue = archived / "rescue"
        self.assertTrue((rescue / "commits.bundle").is_file())
        heads = git("bundle", "list-heads", str(rescue / "commits.bundle"),
                    cwd=self.tmp).stdout
        self.assertIn("agent/mr-1", heads, heads)

    def test_forced_archive_with_dirty_tree_keeps_a_patch(self):
        handle = self.ensure()
        self.make_dirty(handle)

        archived = self.manager.archive(self.identity(), force=True)

        rescue = archived / "rescue"
        self.assertTrue((rescue / "uncommitted.patch").is_file())
        self.assertIn("edited by the agent",
                      (rescue / "uncommitted.patch").read_text(encoding="utf-8"))
        self.assertTrue((rescue / "untracked" / "work_in_progress.cpp").is_file())

    def test_archive_can_skip_the_rescue_copy_on_request(self):
        handle = self.ensure()
        self.make_dirty(handle)

        archived = self.manager.archive(self.identity(), force=True, rescue=False)

        self.assertFalse((archived / "rescue").exists())

    def test_archive_refuses_a_directory_that_is_not_a_worktree(self):
        self.ensure(self.identity(iid=2))
        src = self.tmp / "root" / "workspaces" / "98" / "1" / "src"
        src.mkdir(parents=True)
        (src / "keep.txt").write_text("keep\n", encoding="utf-8")

        with self.assertRaises(WorkspaceUnsafeError):
            self.manager.archive(self.identity())
        self.assertTrue((src / "keep.txt").is_file())

    def test_ensure_recreates_after_archive(self):
        first = self.ensure()
        self.manager.archive(self.identity())
        second = self.ensure()

        self.assertTrue(second.created)
        self.assertEqual(second.paths.root, first.paths.root)
        self.assertTrue((second.paths.src / "README.md").is_file())


class PurgeTests(WorkspaceTestCase):
    def test_purge_requires_force(self):
        self.ensure()
        with self.assertRaises(WorkspaceUnsafeError):
            self.manager.purge(self.identity())

    def test_purge_removes_the_workspace_and_leaves_neighbours(self):
        handle = self.ensure()
        neighbour = self.ensure(self.identity(iid=2))

        removed = self.manager.purge(self.identity(), force=True)

        self.assertTrue(removed)
        self.assertFalse(handle.paths.root.exists())
        self.assertTrue((neighbour.paths.src / "README.md").is_file())
        self.assertEqual(self.store.get_workspace(self.identity().key).state, "purged")

    def test_purge_only_removes_this_identitys_archives(self):
        self.ensure(self.identity(iid=1))
        self.ensure(self.identity(iid=2))
        self.manager.archive(self.identity(iid=1))
        self.manager.archive(self.identity(iid=2))

        self.manager.purge(self.identity(iid=1), force=True)

        remaining = sorted(p.name for p in
                           (self.tmp / "root" / "archived" / "98").iterdir())
        self.assertEqual(len(remaining), 1)
        self.assertTrue(remaining[0].startswith("2."), remaining)

    def test_purge_never_follows_a_symlink(self):
        self.ensure()
        victim = self.tmp / "victim-purge"
        victim.mkdir()
        (victim / "important.txt").write_text("do not delete\n", encoding="utf-8")

        handle_root = self.tmp / "root" / "workspaces" / "98" / "1"
        self.manager.archive(self.identity())
        handle_root.symlink_to(victim)

        with self.assertRaises(WorkspaceUnsafeError):
            self.manager.purge(self.identity(), force=True)
        self.assertTrue((victim / "important.txt").is_file())


class LegacyCompatibilityTests(WorkspaceTestCase):
    def test_touch_workspace_still_works_and_keeps_manager_fields(self):
        handle = self.ensure()
        record = self.store.touch_workspace(
            key=handle.identity.key, project_id=98, noteable_type="MergeRequest",
            noteable_iid=1, path=None,
        )
        self.assertEqual(record.path, str(handle.paths.root))
        self.assertEqual(record.branch, "agent/mr-1")

    def test_workspace_record_shape_is_backwards_compatible(self):
        record = self.store.touch_workspace(
            key="98:MergeRequest:9", project_id=98, noteable_type="MergeRequest",
            noteable_iid=9, path="/somewhere",
        )
        self.assertEqual(record.workspace_key, "98:MergeRequest:9")
        self.assertEqual(record.path, "/somewhere")
        self.assertIsNone(record.commit_sha)
        self.assertEqual(record.state, "unknown")


class WorkerIntegrationTests(WorkspaceTestCase):
    """The worker must keep behaving exactly as before when workspaces are off."""

    def make_worker(self, manager, resolver=None, **kwargs):
        from real_agent.executor import MockExecutor
        from real_agent.gitlab import GitLabClient, RecordingTransport
        from real_agent.worker import Worker
        transport = RecordingTransport()
        client = GitLabClient(base_url="https://gitlab.example.invalid", token="t",
                              transport=transport)
        worker = Worker(store=self.store, executor=MockExecutor(), gitlab=client,
                        max_attempts=3, poll_interval=0.01,
                        workspace_manager=manager, baseline_resolver=resolver, **kwargs)
        return worker, transport

    def enqueue(self, note_id: int = 5001) -> None:
        from real_agent.ingress import Ingress
        from tests.support import encoded, headers, make_config, note_payload
        ingress = Ingress(make_config(), self.store)
        status, _ = ingress.handle(headers(), encoded(note_payload(note_id=note_id)),
                                   "192.0.2.42")
        self.assertEqual(status, 200)

    def resolver(self) -> StaticBaselineResolver:
        resolver = StaticBaselineResolver()
        # The synthetic webhook is project 98 / MR 893 on branch `main`.
        resolver.add(self.baseline(iid=893))
        return resolver

    def test_worker_creates_the_workspace_before_executing(self):
        self.enqueue()
        manager = self.make_manager(
            remote_url_for=lambda project_path, project_id: self.origin.url)
        worker, transport = self.make_worker(manager, self.resolver())

        worker.process_one()

        task = self.store.get_task(5001)
        self.assertEqual(task.state, "replied")
        record = self.store.get_workspace("98:MergeRequest:893")
        self.assertEqual(record.state, "active")
        self.assertEqual(record.source_branch, "main")
        expected = self.tmp / "root" / "workspaces" / "98" / "893" / "src"
        self.assertTrue((expected / "README.md").is_file())
        self.assertEqual(len(transport.requests), 1)

    def test_worker_without_a_manager_never_touches_git(self):
        self.enqueue()
        worker, _ = self.make_worker(None)

        worker.process_one()

        self.assertEqual(self.store.get_task(5001).state, "replied")
        self.assertFalse((self.tmp / "root").exists(),
                         "no checkout may be created when workspaces are disabled")
        record = self.store.get_workspace("98:MergeRequest:893")
        self.assertEqual(record.state, "unknown")
        self.assertIsNone(record.path)

    def test_missing_baseline_is_retryable_and_posts_nothing(self):
        self.enqueue()
        manager = self.make_manager(
            remote_url_for=lambda project_path, project_id: self.origin.url)
        worker, transport = self.make_worker(manager, StaticBaselineResolver())

        worker.process_one()

        task = self.store.get_task(5001)
        self.assertEqual(task.state, "queued", "a missing baseline may arrive later")
        self.assertIn("no trusted baseline", task.last_error or "")
        self.assertEqual(transport.requests, [])

    def test_missing_resolver_fails_fast(self):
        self.enqueue()
        worker, transport = self.make_worker(self.manager, None)

        worker.process_one()

        task = self.store.get_task(5001)
        self.assertEqual(task.state, "failed",
                         "a configuration gap must not burn three attempts")
        self.assertIn("baseline resolver", task.last_error or "")
        self.assertEqual(len(transport.requests), 1)
        self.assertNotIn("baseline resolver", task.reply_body)

    def test_workspace_failure_does_not_post_a_reply(self):
        self.enqueue()
        worker, transport = self.make_worker(self.manager, self.resolver())

        worker.process_one()

        task = self.store.get_task(5001)
        self.assertEqual(task.state, "queued")
        self.assertIn("workspace:", task.last_error or "")
        self.assertEqual(transport.requests, [])


if __name__ == "__main__":
    unittest.main()
