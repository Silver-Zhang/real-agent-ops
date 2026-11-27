"""Remote execution contract tests.

Nothing here connects anywhere: the point is that a task description *cannot*
describe a run that is unpinned, out of bounds, or pointed at a CI directory.
The last group ties the description to a real workspace so the "same code"
claim is checked against actual git state.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from real_agent.remote import (
    BuildSpec,
    BuildSpecError,
    DisabledRemoteRunner,
    ImageRef,
    ImageRefError,
    MockRemoteRunner,
    NodePolicy,
    RemoteNotConfigured,
    RemotePolicyError,
    RemoteResult,
    RemoteStatus,
    RemoteTask,
    RemoteWorkspace,
    ResourceLimits,
    SourceSnapshot,
    SyncPlan,
    plan_remote_task,
)
from real_agent.store import Store
from real_agent.workspace import (
    MergeRequestBaseline,
    WorkspaceIdentity,
    WorkspaceManager,
)
from tests.gitsupport import Origin

DIGEST = "sha256:" + "a" * 64
FIXTURE_NODE = NodePolicy(
    name="sandbox-node",
    address="192.0.2.21",
    workspace_root="/srv/fixture-agent",
    forbidden_prefixes=(
        "/tmp/builds",
        "/srv/fixture-runner",
        "/srv/fixture-backups",
        "/srv/fixture-archive",
    ),
    max_concurrent=1,
    max_cpus=16.0,
    max_memory_mb=32768,
    max_timeout_seconds=3600.0,
)


REPO = "registry.fixture.test/compute/base"


def pinned_image() -> ImageRef:
    return ImageRef(repository=REPO, digest=DIGEST)


class ImageRefTests(unittest.TestCase):
    def test_digest_reference_is_pinned(self):
        image = pinned_image()
        self.assertTrue(image.pinned)
        self.assertEqual(image.reference, f"{REPO}@{DIGEST}")

    def test_tag_reference_is_not_pinned(self):
        image = ImageRef(repository=REPO, tag="2026-11-01")
        self.assertFalse(image.pinned)
        self.assertEqual(image.reference, f"{REPO}:2026-11-01")

    def test_latest_is_refused_by_default(self):
        with self.assertRaises(ImageRefError):
            ImageRef(repository=REPO, tag="latest")

    def test_latest_can_be_forced_but_stays_unpinned(self):
        image = ImageRef(repository=REPO, tag="latest", allow_latest=True)
        self.assertFalse(image.pinned)
        self.assertEqual(image.reference, f"{REPO}:latest")

    def test_tag_and_digest_together_are_rejected(self):
        with self.assertRaises(ImageRefError):
            ImageRef(repository=REPO, tag="v1", digest=DIGEST)

    def test_missing_pin_is_rejected(self):
        with self.assertRaises(ImageRefError):
            ImageRef(repository=REPO)

    def test_malformed_digest_is_rejected(self):
        for digest in ("sha256:abc", "md5:" + "a" * 32, "a" * 64 + ":sha256"):
            with self.subTest(digest=digest):
                with self.assertRaises(ImageRefError):
                    ImageRef(repository=REPO, digest=digest)

    def test_repository_must_be_lowercase_and_not_flag_like(self):
        for repository in ("Registry/rmc", "--upload-pack=x", "", "re po"):
            with self.subTest(repository=repository):
                with self.assertRaises(ImageRefError):
                    ImageRef(repository=repository, tag="v1")

    def test_from_spec_understands_both_forms(self):
        self.assertEqual(ImageRef.from_spec(f"{REPO}@{DIGEST}").digest, DIGEST)
        self.assertEqual(ImageRef.from_spec(f"{REPO}:v2").tag, "v2")
        with self.assertRaises(ImageRefError):
            ImageRef.from_spec(REPO)  # no tag, no digest

    def test_registry_port_is_allowed(self):
        image = ImageRef(repository="registry.example.invalid:5000/lab/sample", tag="v1")
        self.assertEqual(image.reference, "registry.example.invalid:5000/lab/sample:v1")

    def test_as_dict_records_why_it_is_pinned(self):
        payload = pinned_image().as_dict()
        self.assertTrue(payload["pinned"])
        self.assertEqual(payload["reference"], f"{REPO}@{DIGEST}")


class NodePolicyTests(unittest.TestCase):
    def test_accepts_paths_under_the_workspace_root(self):
        self.assertIsNone(FIXTURE_NODE.check_path("/srv/fixture-agent/ws/98/1/src"))

    def test_rejects_runner_and_backup_directories(self):
        for path in ("/tmp/builds/fixture-runner/1/lab/sample",
                     "/tmp/builds",
                     "/srv/fixture-runner/RMC_DATA",
                     "/srv/fixture-backups/gitlab"):
            with self.subTest(path=path):
                self.assertIsNotNone(FIXTURE_NODE.check_path(path))

    def test_rejects_paths_outside_the_root(self):
        for path in ("/etc/passwd", "/srv/other/src", "relative/dir"):
            with self.subTest(path=path):
                self.assertIsNotNone(FIXTURE_NODE.check_path(path))

    def test_rejects_traversal_and_root(self):
        self.assertIsNotNone(FIXTURE_NODE.check_path("/srv/fixture-agent/../../etc"))
        self.assertIsNotNone(FIXTURE_NODE.check_path("/"))

    def test_node_policy_limits_are_documented(self):
        self.assertEqual(FIXTURE_NODE.address, "192.0.2.21")
        self.assertEqual(FIXTURE_NODE.max_concurrent, 1)
        self.assertIn("/tmp/builds", FIXTURE_NODE.forbidden_prefixes)


class RemoteWorkspaceTests(unittest.TestCase):
    def test_layout_follows_the_agreed_tree(self):
        identity = WorkspaceIdentity(98, "MergeRequest", 7)
        workspace = RemoteWorkspace.for_identity(FIXTURE_NODE, identity)

        self.assertEqual(workspace.root, "/srv/fixture-agent/ws/98/7")
        self.assertEqual(workspace.source_dir, "/srv/fixture-agent/ws/98/7/src")
        self.assertEqual(workspace.build_dir, "/srv/fixture-agent/ws/98/7/build")
        self.assertTrue(workspace.cache_dir.startswith("/srv/fixture-agent/build-cache/98/7"))
        self.assertTrue(workspace.log_dir.startswith("/srv/fixture-agent/logs/98/7"))
        for path in workspace.as_dict().values():
            self.assertIsNone(FIXTURE_NODE.check_path(path))

    def test_issues_do_not_collide_with_mrs(self):
        mr = RemoteWorkspace.for_identity(FIXTURE_NODE, WorkspaceIdentity(98, "MergeRequest", 7))
        issue = RemoteWorkspace.for_identity(FIXTURE_NODE, WorkspaceIdentity(98, "Issue", 7))
        self.assertNotEqual(mr.root, issue.root)


class BuildSpecTests(unittest.TestCase):
    def test_cmake_options_mirror_the_ci_variables(self):
        spec = BuildSpec(mode="debug", parallel="mpi_omp", mpi_processes=10, omp_threads=2)
        self.assertEqual(spec.cmake_options(), {
            "CMAKE_BUILD_TYPE": "debug", "mpi": "on", "openmp": "on",
            "mpiproc": "10", "ompthrd": "2",
        })
        self.assertEqual(spec.environment()["RMC_MPI_TEST"], "10")
        self.assertEqual(spec.environment()["RMC_OMP_TEST"], "2")
        self.assertEqual(spec.environment()["RMC_BUILD_DEBUG"], "true")

    def test_serial_release_turns_parallelism_off(self):
        spec = BuildSpec(mode="release", parallel="serial")
        self.assertEqual(spec.cmake_options()["mpi"], "off")
        self.assertEqual(spec.cmake_options()["openmp"], "off")
        self.assertNotIn("RMC_TEST_FILTER", spec.environment())

    def test_four_parallel_modes_map_to_distinct_cmake_and_env(self):
        # serial / mpi / omp / mpi_omp must each be verifiable on its own.
        matrix = {
            "serial": ("off", "off", "1", "1"),
            "mpi": ("on", "off", "4", "1"),
            "omp": ("off", "on", "1", "2"),
            "mpi_omp": ("on", "on", "4", "2"),
        }
        for parallel, (mpi, openmp, mpi_test, omp_test) in matrix.items():
            with self.subTest(parallel=parallel):
                spec = BuildSpec(parallel=parallel, mpi_processes=4, omp_threads=2)
                options = spec.cmake_options()
                env = spec.environment()
                self.assertEqual(options["mpi"], mpi)
                self.assertEqual(options["openmp"], openmp)
                self.assertEqual(env["RMC_MPI_TEST"], mpi_test)
                self.assertEqual(env["RMC_OMP_TEST"], omp_test)

    def test_omp_is_not_a_mpi_mode(self):
        spec = BuildSpec(parallel="omp", mpi_processes=8, omp_threads=2)
        self.assertFalse(spec.uses_mpi)
        self.assertTrue(spec.uses_openmp)
        self.assertEqual(spec.cmake_options()["mpi"], "off")
        self.assertEqual(spec.cmake_options()["mpiproc"], "1",
                         "mpiproc is meaningless when mpi is off")
        self.assertEqual(spec.environment()["RMC_MPI_TEST"], "1")

    def test_test_filter_is_passed_through(self):
        spec = BuildSpec(test_filter=r"^test_poi$|test_burst")
        self.assertEqual(spec.environment()["RMC_TEST_FILTER"], r"^test_poi$|test_burst")

    def test_invalid_selections_are_rejected(self):
        for kwargs in ({"mode": "Debug"}, {"parallel": "omp-mpi"},
                       {"mpi_processes": 0}, {"make_procs": 0},
                       {"mpi_processes": "10"}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(BuildSpecError):
                    BuildSpec(**kwargs)

    def test_filter_cannot_break_out_of_a_quoted_argument(self):
        for value in ("a'b", "a\nb", "a\rb"):
            with self.subTest(value=value):
                with self.assertRaises(BuildSpecError):
                    BuildSpec(test_filter=value)

    def test_filter_must_be_a_valid_regex(self):
        with self.assertRaises(BuildSpecError):
            BuildSpec(test_filter="test_(poi")

    def test_filter_length_is_bounded(self):
        with self.assertRaises(BuildSpecError):
            BuildSpec(test_filter="t" * 500)


class RemoteTaskTests(unittest.TestCase):
    def snapshot(self, sha: str = "1" * 40) -> SourceSnapshot:
        return SourceSnapshot(head_sha=sha)

    def task(self, **overrides) -> RemoteTask:
        identity = WorkspaceIdentity(98, "MergeRequest", 7)
        kwargs = dict(
            run_id="run-1", project_id=98, mr_iid=7, node="sandbox-node",
            workspace=RemoteWorkspace.for_identity(FIXTURE_NODE, identity),
            image=pinned_image(), build=BuildSpec(), limits=ResourceLimits(),
            snapshot=self.snapshot(),
        )
        kwargs.update(overrides)
        return RemoteTask(**kwargs)

    def test_a_well_formed_task_has_no_violations(self):
        self.assertEqual(self.task().violations(FIXTURE_NODE), [])

    def test_unpinned_image_is_a_violation(self):
        task = self.task(image=ImageRef(repository=REPO, tag="latest", allow_latest=True))
        violations = task.violations(FIXTURE_NODE)
        self.assertTrue(any("not pinned" in v for v in violations))

    def test_wrong_node_is_a_violation(self):
        self.assertTrue(self.task(node="other-node").violations(FIXTURE_NODE))

    def test_forbidden_workspace_path_is_a_violation(self):
        bad = RemoteWorkspace(root="/tmp/builds/x", source_dir="/tmp/builds/x/src",
                              build_dir="/tmp/builds/x/build",
                              cache_dir="/tmp/builds/x/cache", log_dir="/tmp/builds/x/log")
        violations = self.task(workspace=bad).violations(FIXTURE_NODE)
        self.assertTrue(any("forbidden prefix" in v for v in violations))

    def test_resource_limits_are_enforced_against_the_node(self):
        for limits in (ResourceLimits(cpus=64), ResourceLimits(memory_mb=1 << 20),
                       ResourceLimits(timeout_seconds=99999)):
            with self.subTest(limits=limits):
                self.assertTrue(self.task(limits=limits).violations(FIXTURE_NODE))

    def test_plan_refuses_to_return_an_invalid_task(self):
        identity = WorkspaceIdentity(98, "MergeRequest", 7)
        with self.assertRaises(RemotePolicyError):
            plan_remote_task(
                run_id="run-1", identity=identity, policy=FIXTURE_NODE,
                image=ImageRef(repository=REPO, tag="latest", allow_latest=True),
                build=BuildSpec(), limits=ResourceLimits(),
                snapshot=self.snapshot(),
            )

    def test_plan_builds_a_valid_task(self):
        identity = WorkspaceIdentity(98, "MergeRequest", 7)
        task = plan_remote_task(
            run_id="run-2", identity=identity, policy=FIXTURE_NODE, image=pinned_image(),
            build=BuildSpec(mode="debug", parallel="mpi", mpi_processes=10),
            limits=ResourceLimits(), snapshot=self.snapshot(),
        )
        self.assertEqual(task.node, "sandbox-node")
        self.assertEqual(task.workspace.root, "/srv/fixture-agent/ws/98/7")
        self.assertEqual(task.violations(FIXTURE_NODE), [])

    def test_cache_key_is_stable_and_sensitive_to_code_and_image(self):
        base = self.task().cache_key
        self.assertEqual(base, self.task().cache_key)
        self.assertNotEqual(base, self.task(snapshot=self.snapshot("2" * 40)).cache_key)
        self.assertNotEqual(
            base,
            self.task(image=ImageRef(repository=REPO, digest="sha256:" + "b" * 64)).cache_key,
        )
        dirty = self.task(snapshot=SourceSnapshot(head_sha="1" * 40, dirty=True,
                                                  patch_sha256="c" * 64, patch_bytes=42))
        self.assertNotEqual(base, dirty.cache_key)

    def test_serialised_task_is_self_describing(self):
        payload = self.task().as_dict()
        self.assertEqual(payload["image"]["digest"], DIGEST)
        self.assertTrue(payload["image"]["pinned"])
        self.assertEqual(payload["workspace"]["source_dir"],
                         "/srv/fixture-agent/ws/98/7/src")
        self.assertIn("cache_key", payload)

    def test_snapshot_validates_the_sha_it_is_given(self):
        for sha in ("", "xyz", "not-a-sha"):
            with self.subTest(sha=sha):
                with self.assertRaises(Exception):
                    SourceSnapshot(head_sha=sha)

    def test_incomplete_snapshot_is_a_violation(self):
        task = self.task(snapshot=SourceSnapshot(head_sha="1" * 40, dirty=True,
                                                 patch_sha256="c" * 64,
                                                 complete=False))
        violations = task.violations(FIXTURE_NODE)
        self.assertTrue(any("incomplete" in v for v in violations), violations)

    def test_different_test_filters_share_a_build_but_not_a_run(self):
        build_left = self.task(build=BuildSpec(test_filter="^test_poi$"))
        build_right = self.task(build=BuildSpec(test_filter="^test_burst$"))

        self.assertEqual(build_left.cache_key, build_right.cache_key,
                         "the same code and flags reuse one compiled artefact")
        self.assertNotEqual(build_left.run_key, build_right.run_key,
                            "two different test selections are different runs")

    def test_a_different_build_mode_changes_both_identities(self):
        debug = self.task(build=BuildSpec(mode="debug"))
        release = self.task(build=BuildSpec(mode="release"))

        self.assertNotEqual(debug.cache_key, release.cache_key)
        self.assertNotEqual(debug.run_key, release.run_key)


class RunnerTests(unittest.TestCase):
    def test_disabled_runner_refuses_instead_of_pretending(self):
        runner = DisabledRemoteRunner()
        identity = WorkspaceIdentity(98, "MergeRequest", 7)
        task = plan_remote_task(
            run_id="r", identity=identity, policy=FIXTURE_NODE, image=pinned_image(),
            build=BuildSpec(), limits=ResourceLimits(),
            snapshot=SourceSnapshot(head_sha="1" * 40),
        )
        with self.assertRaises(RemoteNotConfigured):
            runner.submit(task)
        self.assertFalse(runner.cancel("r"))

    def test_mock_runner_records_and_reports(self):
        runner = MockRemoteRunner()
        identity = WorkspaceIdentity(98, "MergeRequest", 7)
        task = plan_remote_task(
            run_id="r1", identity=identity, policy=FIXTURE_NODE, image=pinned_image(),
            build=BuildSpec(), limits=ResourceLimits(),
            snapshot=SourceSnapshot(head_sha="1" * 40),
        )
        result = runner.submit(task)

        self.assertEqual(len(runner.tasks), 1)
        self.assertEqual(result.status, RemoteStatus.SUCCEEDED)
        self.assertTrue(result.succeeded)
        self.assertEqual(result.run_key, task.run_key,
                         "a result must say which run it answers")
        self.assertTrue(result.stdout_ref.startswith("/srv/fixture-agent/logs/"))
        self.assertTrue(runner.cancel("r1"))

    def test_failure_result_is_not_a_success(self):
        result = RemoteResult(run_id="r", status=RemoteStatus.FAILED, exit_code=2)
        self.assertFalse(result.succeeded)
        timed_out = RemoteResult(run_id="r", status=RemoteStatus.TIMED_OUT, exit_code=0)
        self.assertFalse(timed_out.succeeded, "a timed-out run is never a success")


class SyncPlanTests(unittest.TestCase):
    def test_plan_excludes_build_and_metadata(self):
        plan = SyncPlan(source_dir="/srv/fixture-source/workspaces/98/7/src",
                        remote_source_dir="/srv/fixture-agent/ws/98/7/src")
        self.assertIn("build/", plan.excludes)
        self.assertIn(".git/", plan.excludes)
        hint = plan.command_hint()
        self.assertEqual(hint[0], "rsync")
        self.assertIn("--delete", hint)
        self.assertEqual(hint[-2], "/srv/fixture-source/workspaces/98/7/src/")
        self.assertEqual(plan.as_dict()["transport"], "rsync-over-ssh")


class WorkspaceConsistencyTests(unittest.TestCase):
    """The remote task must describe the same bytes the workspace has."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="real-agent-remote-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.origin = Origin(self.tmp / "origin")
        self.store = Store(str(self.tmp / "state" / "agent.sqlite3"))
        self.manager = WorkspaceManager(
            self.store,
            workspace_root=self.tmp / "root" / "workspaces",
            repo_cache_root=self.tmp / "root" / "repos",
            archive_root=self.tmp / "root" / "archived",
        )
        self.identity = WorkspaceIdentity(98, "MergeRequest", 7)

    def baseline(self, head_sha: str | None = None) -> MergeRequestBaseline:
        return MergeRequestBaseline(
            project_id=98, iid=7, source_project_id=98,
            source_branch=self.origin.branch,
            head_sha=head_sha or self.origin.branch_head(self.origin.branch),
        )

    def open_workspace(self, head_sha: str | None = None):
        return self.manager.ensure(self.identity, remote_url=self.origin.url,
                                   baseline=self.baseline(head_sha))

    def plan(self):
        snapshot = self.manager.snapshot(self.identity)
        return plan_remote_task(
            run_id="run-consistency", identity=self.identity, policy=FIXTURE_NODE,
            image=pinned_image(), build=BuildSpec(), limits=ResourceLimits(),
            snapshot=SourceSnapshot(**snapshot.as_dict()),
        )

    def test_task_snapshot_matches_the_workspace_head(self):
        self.open_workspace()

        task = self.plan()

        self.assertEqual(task.snapshot.head_sha, self.manager.status(self.identity).head_sha)
        self.assertFalse(task.snapshot.dirty)

    def test_uncommitted_edits_are_visible_in_the_task_description(self):
        self.open_workspace()
        clean_key = self.plan().cache_key

        (self.tmp / "root" / "workspaces" / "98" / "7" / "src" / "README.md").write_text(
            "edited by the agent\n", encoding="utf-8")
        task = self.plan()

        self.assertTrue(task.snapshot.dirty)
        self.assertIsNotNone(task.snapshot.patch_sha256)
        self.assertNotEqual(task.cache_key, clean_key,
                            "same sha but an edited tree must not reuse the cache key")

    def test_after_a_source_update_the_task_points_at_the_new_commit(self):
        self.open_workspace()
        new_sha = self.origin.commit({"src/extra.cpp": "int y;\n"}, message="upstream")
        self.origin.push()
        self.manager.sync(self.identity)

        self.assertEqual(self.plan().snapshot.head_sha, new_sha)


if __name__ == "__main__":
    unittest.main()
