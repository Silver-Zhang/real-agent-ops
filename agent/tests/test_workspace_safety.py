"""S4.4 data-loss regressions, with real temporary Git repos and bundles."""
import shutil
from unittest import mock

from real_agent.workspace import (WorkspaceUnsafeError, WorkspaceGitError,
                                  WorkspaceBaselineError)
from tests.test_workspace import WorkspaceTestCase
from tests.gitsupport import git, head_of


class WorkspaceSafetyTests(WorkspaceTestCase):
    def local_commit(self, handle):
        (handle.paths.src / "unique.cpp").write_text("unique work\n")
        git("add", "unique.cpp", cwd=handle.paths.src)
        git("commit", "-m", "only here", cwd=handle.paths.src)
        return head_of(handle.paths.src)

    def test_missing_directory_does_not_delete_unique_branch_on_ensure(self):
        handle = self.ensure()
        unique = self.local_commit(handle)
        shutil.rmtree(handle.paths.src)
        with self.assertRaises(WorkspaceUnsafeError):
            self.ensure()
        self.assertEqual(git("rev-parse", self.identity().branch,
                             cwd=self.manager.repo_path(98)).stdout.strip(), unique)

    def test_missing_directory_archive_refuses_unique_branch(self):
        handle = self.ensure()
        unique = self.local_commit(handle)
        shutil.rmtree(handle.paths.src)
        with self.assertRaises(WorkspaceUnsafeError):
            self.manager.archive(self.identity())
        self.assertEqual(git("rev-parse", self.identity().branch,
                             cwd=self.manager.repo_path(98)).stdout.strip(), unique)

    def test_missing_directory_can_rescue_unique_commits(self):
        handle = self.ensure()
        unique = self.local_commit(handle)
        shutil.rmtree(handle.paths.src)
        archive = self.manager.archive(self.identity(), force=True)
        bundle = archive / "rescue" / "commits.bundle"
        # Restore the unique commit into an independent repository, not just
        # list bundle metadata against the original object database.
        restored = self.tmp / "restored"
        git("clone", self.origin.url, str(restored), cwd=self.tmp)
        git("fetch", str(bundle), "refs/heads/agent/mr-1", cwd=restored)
        self.assertEqual(git("rev-parse", "FETCH_HEAD", cwd=restored).stdout.strip(), unique)
        self.assertIn("unique work", git("show", "FETCH_HEAD:unique.cpp", cwd=restored).stdout)

    def test_failed_bundle_stops_forced_archive(self):
        handle = self.ensure()
        unique = self.local_commit(handle)
        original = self.manager._git

        def fail(args, **kwargs):
            if args[:2] == ["bundle", "create"]:
                raise WorkspaceGitError(args, 1, "synthetic archive failure")
            return original(args, **kwargs)

        with mock.patch.object(self.manager, "_git", side_effect=fail):
            with self.assertRaises(WorkspaceGitError):
                self.manager.archive(self.identity(), force=True)
        self.assertEqual(head_of(handle.paths.src), unique)

    def test_bundle_verification_failure_preserves_workspace(self):
        handle = self.ensure()
        self.local_commit(handle)
        original = self.manager._git

        def fail(args, **kwargs):
            if args[:2] == ["bundle", "verify"]:
                raise WorkspaceGitError(args, 1, "synthetic corrupt bundle")
            return original(args, **kwargs)

        with mock.patch.object(self.manager, "_git", side_effect=fail):
            with self.assertRaises(WorkspaceGitError):
                self.manager.archive(self.identity(), force=True)
        self.assertTrue(handle.paths.src.exists())

    def test_empty_or_corrupted_rescue_stops_archive(self):
        handle = self.ensure()
        (handle.paths.src / "new.cpp").write_text("unsaved")
        for result in (None, self.tmp / "nonexistent"):
            with mock.patch.object(self.manager, "rescue", return_value=result):
                with self.assertRaises(WorkspaceUnsafeError):
                    self.manager.archive(self.identity(), force=True)
            self.assertTrue(handle.paths.src.exists())

    def test_copy_failure_preserves_workspace(self):
        handle = self.ensure()
        (handle.paths.src / "new.cpp").write_text("unsaved")
        with mock.patch("real_agent.workspace.shutil.copy2", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.manager.archive(self.identity(), force=True)
        self.assertTrue((handle.paths.src / "new.cpp").exists())

    def test_fsync_failure_preserves_workspace(self):
        handle = self.ensure()
        (handle.paths.src / "new.cpp").write_text("unsaved")
        with mock.patch("real_agent.workspace.os.fsync", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                self.manager.archive(self.identity(), force=True)
        self.assertTrue(handle.paths.src.exists())

    def test_corrupt_rescue_readback_preserves_workspace(self):
        handle = self.ensure()
        (handle.paths.src / "new.cpp").write_text("unsaved")
        original = self.manager.rescue
        def corrupt(identity):
            path = original(identity)
            (path / "untracked/new.cpp").write_text("corrupted")
            return path
        with mock.patch.object(self.manager, "rescue", side_effect=corrupt):
            with self.assertRaises(WorkspaceUnsafeError):
                self.manager.archive(self.identity(), force=True)
        self.assertEqual((handle.paths.src / "new.cpp").read_text(), "unsaved")

    def test_staged_and_worktree_versions_can_both_be_restored(self):
        handle = self.ensure()
        source = handle.paths.src / "README.md"
        source.write_text("staged version\n")
        git("add", "README.md", cwd=handle.paths.src)
        source.write_text("worktree version\n")
        archive = self.manager.archive(self.identity(), force=True)
        restored = self.tmp / "restore-index"
        git("clone", self.origin.url, str(restored), cwd=self.tmp)
        git("apply", str(archive / "rescue/uncommitted.patch"), cwd=restored)
        git("apply", "--cached", str(archive / "rescue/staged.patch"), cwd=restored)
        self.assertEqual((restored / "README.md").read_text(), "worktree version\n")
        self.assertEqual(git("show", ":README.md", cwd=restored).stdout, "staged version\n")

    def test_reused_workspace_checks_baseline_tip(self):
        handle = self.ensure()
        old = self.baseline()
        self.origin.commit({"later.txt": "later"})
        self.origin.push()
        with self.assertRaises(WorkspaceBaselineError):
            self.ensure(baseline=old)
        self.assertEqual(head_of(handle.paths.src), old.head_sha)

    def test_wrong_workspace_baseline_is_rejected(self):
        with self.assertRaises(WorkspaceBaselineError):
            self.ensure(baseline=self.baseline(iid=999))

    def test_newline_and_quoted_untracked_names_are_not_skipped(self):
        handle = self.ensure()
        for name in ('line\nbreak.cpp', '"quote.cpp'):
            path = handle.paths.src / name
            path.write_text("work")
            self.assertIn(name, self.manager._untracked_files(handle.paths.src))
            self.assertFalse(self.manager.snapshot(self.identity()).complete)
            path.unlink()

    def test_unreadable_size_is_incomplete(self):
        handle = self.ensure()
        (handle.paths.src / "new.cpp").write_text("unsaved")
        with mock.patch.object(self.manager, "_size", return_value=None):
            self.assertFalse(self.manager.snapshot(self.identity()).complete)

    def test_untracked_scan_error_is_not_complete_snapshot(self):
        handle = self.ensure()
        (handle.paths.src / "new.cpp").write_text("unsaved")
        with mock.patch.object(self.manager, "_untracked_files", side_effect=WorkspaceGitError([], 1, "denied")):
            with self.assertRaises(WorkspaceGitError):
                self.manager.snapshot(self.identity())

    def test_external_symlink_is_incomplete(self):
        handle = self.ensure()
        (handle.paths.src / "link").symlink_to("/etc/hostname")
        self.assertFalse(self.manager.snapshot(self.identity()).complete)
