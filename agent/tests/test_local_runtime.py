"""Local-only compute acceptance: real Git/files/socket; no Docker daemon."""
import base64
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from real_agent.handoff import export_source, unpack_source, LocalComputeTool
from real_agent.local_docker import DockerAdapter, DockerError, STANDARD_IMAGE
from real_agent.local_runtime import LocalRuntime, RuntimeRejected, LOCAL_NODE_POLICY, request_for
from real_agent.remote import (BuildSpec, ImageRef, ResourceLimits,
                               SourceSnapshot, plan_remote_task)
from real_agent.runtime_socket import RuntimeServer, RuntimeClient
from real_agent.workspace import WorkspaceUnsafeError
from tests.test_workspace import WorkspaceTestCase
from tests.gitsupport import git


class FakeDocker:
    """Emulates adapter effects, never executes the request on the host."""
    def __init__(self):
        self.jobs = {}
        self.creates = 0
        self.exit_code = 0
        self.oom = False
        self.running = False
        self.deny = False
        self.fail_remove = False
        self.stops = 0

    def preflight(self, image):
        if self.deny:
            raise PermissionError("synthetic permission denial")

    def create(self, name, request, source, build):
        self.creates += 1
        self.jobs[name] = dict(request=request, source=source, build=build)

    def start(self, name):
        pass

    def inspect(self, name):
        return {"Running": self.running, "ExitCode": self.exit_code, "OOMKilled": self.oom}

    def stop(self, name):
        self.stops += 1
        self.running = False
        self.exit_code = 137

    def logs(self, name):
        return b"synthetic stdout\n", b"synthetic stderr\n"

    def remove(self, name):
        if self.fail_remove:
            raise DockerError("synthetic daemon inaccessible")
        self.jobs.pop(name, None)

    def recover(self, name):
        output = self.logs(name) if name in self.jobs else None
        self.remove(name)
        return output


class ComputeTestCase(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        self.handle = self.ensure()
        self.docker = FakeDocker()
        self.runtime = LocalRuntime(self.tmp / "runtime", self.docker, poll_seconds=0.005)
        self.addCleanup(lambda: self.runtime.close())

    def request(self, run_id="run-1", **limits):
        snapshot = self.manager.snapshot(self.identity())
        task = plan_remote_task(
            run_id=run_id, identity=self.identity(), policy=LOCAL_NODE_POLICY,
            image=ImageRef.from_spec(STANDARD_IMAGE), build=BuildSpec(),
            limits=ResourceLimits(cpus=1, memory_mb=128, pids=32,
                                  timeout_seconds=limits.get("timeout_seconds", 3)),
            snapshot=SourceSnapshot(**snapshot.as_dict()))
        source = export_source(self.manager, self.identity(), snapshot.as_dict())
        return request_for(task, ["/usr/bin/cc", "/src/main.c", "-o", "/build/main"], source)

    def start_job(self, request):
        self.docker.running = True
        output = []
        thread = threading.Thread(target=lambda: output.append(self.runtime.submit(request)))
        thread.start()
        self.addCleanup(thread.join, 5)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                if self.runtime.status(request["task"]["run_id"])["status"] == "running":
                    return thread, output
            except RuntimeRejected:
                pass
            time.sleep(0.005)
        self.fail("job did not start")


class ComputeTests(ComputeTestCase):
    def test_success_and_durable_log_exit_code(self):
        result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("synthetic stdout", self.runtime.logs("run-1")["data"])
        self.assertFalse(self.docker.jobs)

    def test_compile_failure_is_not_success(self):
        self.docker.exit_code = 1
        result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 1)

    def test_oom_is_reported_with_exit_code(self):
        self.docker.exit_code, self.docker.oom = 137, True
        result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["oom_killed"])
        self.assertEqual(result["exit_code"], 137)

    def test_pid_limit_failure_retains_logs(self):
        self.docker.exit_code = 2
        self.docker.logs = lambda _: (b"", b"fork: Resource temporarily unavailable")
        result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "failed")
        self.assertIn("fork:", self.runtime.logs("run-1", stream="stderr")["data"])

    def test_excessive_and_nonfinite_limits_are_rejected(self):
        for field, value in (("cpus", 3), ("cpus", float("nan")), ("cpus", True),
                             ("memory_mb", 2049), ("pids", 129), ("pids", 1.5),
                             ("timeout_seconds", float("inf")), ("timeout_seconds", 301)):
            request = self.request()
            request["task"]["limits"][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(RuntimeRejected):
                self.runtime.submit(request)
        self.assertEqual(self.docker.creates, 0)

    def test_invalid_image_and_identity_and_paths(self):
        for field, value in (("image", {"repository": "evil/image", "digest": "sha256:" + "b" * 64}),
                             ("project_id", True), ("run_id", "../escape")):
            request = self.request()
            request["task"][field] = value
            with self.subTest(field=field), self.assertRaises(RuntimeRejected):
                self.runtime.submit(request)
        request = self.request()
        request["task"]["workspace"]["source_dir"] = "/etc"
        with self.assertRaises(RuntimeRejected):
            self.runtime.submit(request)

    def test_incomplete_and_changed_snapshots(self):
        snapshot = self.manager.snapshot(self.identity()).as_dict()
        (self.handle.paths.src / "changed.cpp").write_text("edit")
        with self.assertRaises(WorkspaceUnsafeError):
            export_source(self.manager, self.identity(), snapshot)
        request = self.request()
        request["task"]["snapshot"]["complete"] = False
        with self.assertRaises(RuntimeRejected):
            self.runtime.submit(request)

    def test_payload_hash_mismatch(self):
        request = self.request()
        request["source_sha256"] = "0" * 64
        with self.assertRaises(RuntimeRejected):
            self.runtime.submit(request)

    def test_forged_derived_image_reference_never_reaches_docker(self):
        request = self.request()
        request["task"]["image"]["reference"] = "evil/image:latest"
        recorded = []
        original = self.docker.create
        def create(name, request, source, build):
            recorded.append(request["task"]["image"]["reference"])
            original(name, request, source, build)
        self.docker.create = create
        self.runtime.submit(request)
        self.assertEqual(recorded, [STANDARD_IMAGE])

    def test_duplicate_completed_request_returns_same_result(self):
        request = self.request()
        first = self.runtime.submit(request)
        self.assertEqual(self.runtime.submit(request), first)
        self.assertEqual(self.docker.creates, 1)
        request["argv"].append("changed")
        with self.assertRaises(RuntimeRejected):
            self.runtime.submit(request)

    def test_duplicate_inflight_and_global_single_slot(self):
        request = self.request()
        thread, result = self.start_job(request)
        self.assertEqual(self.runtime.submit(request)["status"], "running")
        with self.assertRaises(RuntimeRejected):
            self.runtime.submit(self.request("other"))
        self.assertTrue(self.runtime.cancel("run-1"))
        thread.join(5)
        self.assertEqual(result[0]["status"], "canceled")
        self.assertEqual(self.docker.creates, 1)

    def test_cancel_and_next_job(self):
        thread, result = self.start_job(self.request())
        self.assertTrue(self.runtime.cancel("run-1"))
        thread.join(5)
        self.assertEqual(result[0]["status"], "canceled")
        self.assertEqual(self.docker.stops, 1)
        self.assertFalse(self.runtime.cancel("run-1"))
        self.docker.exit_code = 0
        self.assertEqual(self.runtime.submit(self.request("next"))["status"], "succeeded")

    def test_timeout_stops_container(self):
        self.docker.running = True
        result = self.runtime.submit(self.request(timeout_seconds=0.05))
        self.assertEqual(result["status"], "timed_out")
        self.assertEqual(self.docker.stops, 1)
        self.assertFalse(self.docker.jobs)

    def test_permission_denial_never_starts_container(self):
        self.docker.deny = True
        result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "failed")
        self.assertIn("PermissionError", result["error"])
        self.assertEqual(self.docker.creates, 0)

    def test_cleanup_failure_blocks_new_jobs_and_restart(self):
        self.docker.fail_remove = True
        result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "cleanup_blocked")
        with self.assertRaises(RuntimeRejected):
            self.runtime.submit(self.request("new"))
        self.runtime.close()
        with self.assertRaises(DockerError):
            LocalRuntime(self.tmp / "runtime", self.docker)
        self.docker.fail_remove = False
        self.runtime = LocalRuntime(self.tmp / "runtime", self.docker)
        self.assertEqual(self.runtime.status("run-1")["status"], "interrupted")
        self.assertEqual(self.docker.creates, 1, "restart must never replay a job")

    def test_logs_results_and_idempotency_survive_restart(self):
        request = self.request()
        before = self.runtime.submit(request)
        self.runtime.close()
        self.runtime = LocalRuntime(self.tmp / "runtime", self.docker)
        self.assertEqual(self.runtime.submit(request), before)
        self.assertEqual(self.docker.creates, 1)
        self.assertIn("stdout", self.runtime.logs("run-1")["data"])

    def test_recovery_removes_crashed_container_without_replay(self):
        self.runtime.submit(self.request())
        state_path = self.tmp / "runtime/tasks/run-1/state.json"
        state = json.loads(state_path.read_text())
        state["status"] = "running"
        state_path.write_text(json.dumps(state))
        self.docker.jobs[state["container"]] = {}
        self.runtime.close()
        self.runtime = LocalRuntime(self.tmp / "runtime", self.docker)
        self.assertEqual(self.runtime.status("run-1")["status"], "interrupted")
        self.assertFalse(self.docker.jobs)
        self.assertIn("stdout", self.runtime.logs("run-1")["data"])

    def test_cache_reused_across_source_changes_and_isolated_by_epoch(self):
        first = self.runtime.submit(self.request())
        (self.handle.paths.src / "new.cpp").write_text("new code")
        second = self.runtime.submit(self.request("second"))
        self.assertEqual(first["cache_key"], second["cache_key"])
        request = self.request("third")
        request["cache_epoch"] = "new-toolchain"
        third = self.runtime.submit(request)
        self.assertNotEqual(third["cache_key"], second["cache_key"])

    def test_unchanged_source_mtime_survives_incremental_reuse(self):
        observed = []
        original = self.docker.create
        def create(name, request, source, build):
            observed.append((source / "README.md").stat().st_mtime_ns)
            original(name, request, source, build)
        self.docker.create = create
        self.runtime.submit(self.request())
        self.runtime.submit(self.request("again"))
        self.assertEqual(observed[0], observed[1])

    def test_cancel_during_cleanup_has_consistent_result(self):
        original = self.docker.remove
        def remove(name):
            self.assertTrue(self.runtime.cancel("run-1"))
            original(name)
        self.docker.remove = remove
        self.assertEqual(self.runtime.submit(self.request())["status"], "canceled")

    def test_expired_create_does_not_start_container(self):
        original = self.docker.create
        def create(*args):
            original(*args)
            time.sleep(0.03)
        self.docker.create = create
        with mock.patch.object(self.docker, "start") as start:
            result = self.runtime.submit(self.request(timeout_seconds=0.02))
        self.assertEqual(result["status"], "timed_out")
        start.assert_not_called()

    def test_single_owner_root_permissions_and_symlink(self):
        with self.assertRaises(RuntimeRejected):
            LocalRuntime(self.tmp / "runtime", self.docker)
        public = self.tmp / "public"
        public.mkdir(mode=0o755)
        with self.assertRaises(RuntimeRejected):
            LocalRuntime(public, self.docker)
        link = self.tmp / "link"
        link.symlink_to(self.tmp / "runtime")
        with self.assertRaises(RuntimeRejected):
            LocalRuntime(link, self.docker)

    def test_unknown_task_and_malicious_log_request(self):
        for run_id in ("../x", "missing"):
            with self.assertRaises(RuntimeRejected):
                self.runtime.logs(run_id)
        self.runtime.submit(self.request())
        with self.assertRaises(RuntimeRejected):
            self.runtime.logs("run-1", stream="../../etc/passwd")
        with self.assertRaises(RuntimeRejected):
            self.runtime.logs("run-1", offset=-1)

    def test_logs_have_bounded_tail_and_cursor(self):
        self.docker.logs = lambda _: (b"x" * 2000000, b"err")
        self.runtime.submit(self.request())
        saved = self.tmp / "runtime/tasks/run-1/stdout.log"
        self.assertEqual(saved.stat().st_size, 1048576)
        self.assertEqual(self.runtime.logs("run-1")["next_offset"], 65536)

    def test_git_and_ignored_files_not_exported(self):
        (self.handle.paths.src / ".gitignore").write_text("ignored\n")
        (self.handle.paths.src / "ignored").write_text("not source")
        request = self.request()
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(request["archive"]))) as archive:
            self.assertNotIn(".git", archive.getnames())
            self.assertNotIn("ignored", archive.getnames())
            self.assertIn(".gitignore", archive.getnames())

    def test_symlink_and_hardlink_handoff_rejected(self):
        secret = self.tmp / "outside"
        secret.write_text("synthetic sentinel")
        link = self.handle.paths.src / "link"
        link.symlink_to(secret)
        with self.assertRaises(WorkspaceUnsafeError):
            export_source(self.manager, self.identity(), self.manager.snapshot(self.identity()).as_dict())
        link.unlink()
        os.link(secret, link)
        with self.assertRaises(WorkspaceUnsafeError):
            self.request()

    def test_deleted_tracked_file_not_exported(self):
        path = self.handle.paths.src / "gone.c"
        path.write_text("int i;")
        git("add", "gone.c", cwd=self.handle.paths.src)
        git("commit", "-m", "fixture", cwd=self.handle.paths.src)
        path.unlink()
        request = self.request()
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(request["archive"]))) as archive:
            self.assertNotIn("gone.c", archive.getnames())

    def test_deleted_tracked_directory_not_exported(self):
        path = self.handle.paths.src / "nested/gone.c"
        path.parent.mkdir()
        path.write_text("int i;")
        git("add", "nested", cwd=self.handle.paths.src)
        git("commit", "-m", "fixture", cwd=self.handle.paths.src)
        shutil.rmtree(path.parent)
        self.assertEqual(self.runtime.submit(self.request())["status"], "succeeded")

    def test_source_permission_failure_is_propagated(self):
        with mock.patch("real_agent.handoff.os.open", side_effect=PermissionError("fixture denied")):
            with self.assertRaises(PermissionError):
                self.request()

    def test_workspace_symlink_within_root_is_rejected(self):
        snapshot = self.manager.snapshot(self.identity()).as_dict()
        moved = self.manager.workspace_root / "held"
        self.handle.paths.root.rename(moved)
        self.handle.paths.root.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(WorkspaceUnsafeError):
            export_source(self.manager, self.identity(), snapshot)

    @unittest.skipUnless(shutil.which("cc"), "a local C compiler is required")
    def test_synthetic_c_compile_and_incremental_build_directory(self):
        # Fixed, test-authored host compile in the mock seam; this never runs
        # arbitrary request argv on the host and isn't a Docker/cgroup test.
        path = self.handle.paths.src / "main.c"
        path.write_text("int main(void) { return 0; }\n")
        original_start = self.docker.start
        def compile_fixture(name):
            job = self.docker.jobs[name]
            self.docker.exit_code = subprocess.run(
                [shutil.which("cc"), str(job["source"] / "main.c"), "-o", str(job["build"] / "main")],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
            self.assertTrue((job["build"] / "sentinel").exists() or self.docker.creates == 1)
            (job["build"] / "sentinel").touch()
            original_start(name)
        self.docker.start = compile_fixture
        self.assertEqual(self.runtime.submit(self.request())["status"], "succeeded")
        path.write_text("this is invalid C;\n")
        self.assertEqual(self.runtime.submit(self.request("bad-compile"))["status"], "failed")


class ArchiveTests(unittest.TestCase):
    def test_malicious_archive_members(self):
        for name, kind in (("../escape", tarfile.REGTYPE), ("/abs", tarfile.REGTYPE),
                           (".git/config", tarfile.REGTYPE), ("a/.git/config", tarfile.REGTYPE),
                           ("link", tarfile.SYMTYPE), ("hard", tarfile.LNKTYPE),
                           ("fifo", tarfile.FIFOTYPE)):
            output = io.BytesIO()
            with tarfile.open(fileobj=output, mode="w") as archive:
                info = tarfile.TarInfo(name)
                info.type = kind
                info.linkname = "/etc/passwd" if kind in (tarfile.SYMTYPE, tarfile.LNKTYPE) else ""
                archive.addfile(info)
            with tempfile.TemporaryDirectory() as root:
                with self.subTest(name=name), self.assertRaises(ValueError):
                    unpack_source(output.getvalue(), Path(root))

    def test_duplicate_member_and_excessive_size_rejected(self):
        output = io.BytesIO()
        with tarfile.open(fileobj=output, mode="w") as archive:
            archive.addfile(tarfile.TarInfo("same"))
            archive.addfile(tarfile.TarInfo("same"))
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(ValueError):
                unpack_source(output.getvalue(), Path(root))
        with mock.patch("real_agent.handoff.MAX_ARCHIVE_BYTES", 10):
            with self.assertRaises(ValueError):
                unpack_source(output.getvalue(), Path("/unused"))


# Socket-only methods share the fixture without duplicate inherited test runs.
class SocketTests(WorkspaceTestCase):
    def setUp(self):
        super().setUp()
        self.handle = self.ensure()
        self.docker = FakeDocker()
        self.runtime = LocalRuntime(self.tmp / "runtime", self.docker)
        self.socket_path = self.tmp / "sock"
        self.server = RuntimeServer(self.socket_path, self.runtime, allowed_uids=(os.getuid(),))
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.client = RuntimeClient(self.socket_path, expected_uid=os.getuid())
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.runtime.close()

    def task(self):
        return plan_remote_task(
            run_id="socket-job", identity=self.identity(), policy=LOCAL_NODE_POLICY,
            image=ImageRef.from_spec(STANDARD_IMAGE), build=BuildSpec(),
            limits=ResourceLimits(cpus=1, memory_mb=128, pids=32, timeout_seconds=3),
            snapshot=SourceSnapshot(**self.manager.snapshot(self.identity()).as_dict()))

    def test_broker_socket_round_trip(self):
        tool = LocalComputeTool(self.manager, self.client)
        result = tool.submit(self.task(), ["/bin/true"])
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(tool.status("socket-job"), result)
        self.assertIn("stdout", tool.logs("socket-job")["data"])
        self.assertFalse(tool.cancel("socket-job"))
        self.assertEqual(self.socket_path.stat().st_mode & 0o777, 0o660)

    def test_kernel_peer_uid_allowlist_denies_request(self):
        self.server.allowed_uids = frozenset({os.getuid() + 10000})
        with self.assertRaises(RuntimeRejected):
            self.client.status("socket-job")
        self.assertEqual(self.docker.creates, 0)

    def test_client_checks_runtime_peer_uid(self):
        wrong = RuntimeClient(self.socket_path, expected_uid=os.getuid() + 10000)
        with self.assertRaises(RuntimeRejected):
            wrong.status("socket-job")

    def test_bind_failure_keeps_existing_listener(self):
        before = self.socket_path.lstat().st_ino
        with self.assertRaises(OSError):
            RuntimeServer(self.socket_path, self.runtime, allowed_uids=(os.getuid(),))
        self.assertEqual(self.socket_path.lstat().st_ino, before)
        tool = LocalComputeTool(self.manager, self.client)
        self.assertEqual(tool.submit(self.task(), ["/bin/true"])["status"], "succeeded")

    def test_close_does_not_unlink_replaced_path(self):
        self.server.shutdown()
        self.thread.join()
        self.socket_path.unlink()
        self.socket_path.write_text("replacement")
        self.server.server_close()
        self.assertEqual(self.socket_path.read_text(), "replacement")

    def test_socket_chmod_failure_cleans_only_own_socket(self):
        new_path = self.tmp / "chmod-failed.sock"
        with mock.patch("real_agent.runtime_socket.os.chmod", side_effect=PermissionError("fixture")):
            with self.assertRaises(PermissionError):
                RuntimeServer(new_path, self.runtime)
        self.assertFalse(new_path.exists())


class DockerCommandTests(unittest.TestCase):
    def test_container_flags_and_no_host_secret_inheritance(self):
        docker = DockerAdapter()
        request = {"task": {"image": {"reference": STANDARD_IMAGE},
                             "limits": {"cpus": 1, "memory_mb": 128, "pids": 32}},
                   "argv": ["/bin/sh", "-c", "cmake /src && make -j1"]}
        configured = {"NanoCpus": 1000000000, "Memory": 128 * 1048576,
                      "MemorySwap": 128 * 1048576, "PidsLimit": 32,
                      "NetworkMode": "none", "ReadonlyRootfs": True}
        with mock.patch.object(docker, "call", side_effect=["id", json.dumps(configured)]) as call:
            docker.create("real-agent-test", request, Path("/private/src"), Path("/private/cache"))
        args = call.call_args_list[0].args
        for expected in ("--network=none", "--read-only", "--cap-drop=ALL",
                         "--security-opt=no-new-privileges", "--pull=never", "--pids-limit"):
            self.assertIn(expected, args)
        self.assertNotIn("--privileged", args)
        self.assertEqual(sum(x == "--mount" for x in args), 2)
        self.assertNotIn("docker.sock", " ".join(args))
        self.assertEqual(set(docker.env), {"PATH", "HOME", "LC_ALL"})

    def test_rootful_or_missing_cgroups_or_digest_are_rejected(self):
        docker = DockerAdapter()
        for info in ({"CgroupVersion": "1"}, {"CgroupVersion": "2", "CgroupDriver": "none"}):
            with mock.patch.object(docker, "call", return_value=json.dumps(info)):
                with self.assertRaises(DockerError):
                    docker.preflight(STANDARD_IMAGE)

    def test_preflight_requires_delegated_controllers_and_local_digest(self):
        docker = DockerAdapter()
        info = json.dumps({"CgroupVersion": "2", "CgroupDriver": "systemd", "SecurityOptions": ["name=rootless"]})
        with mock.patch.object(docker, "call", return_value=info), mock.patch.object(Path, "read_text", return_value="memory pids"):
            with self.assertRaises(DockerError):
                docker.preflight(STANDARD_IMAGE)
        for image in ({"RepoDigests": []}, {"RepoDigests": [STANDARD_IMAGE], "Config": {"Volumes": {"/hidden": {}}}}):
            with mock.patch.object(docker, "call", side_effect=[info, json.dumps([image])]), mock.patch.object(Path, "read_text", return_value="cpu memory pids"):
                with self.assertRaises(DockerError):
                    docker.preflight(STANDARD_IMAGE)

    def test_daemon_ignoring_constraints_is_rejected(self):
        docker = DockerAdapter()
        request = {"task": {"image": {"reference": STANDARD_IMAGE},
                             "limits": {"cpus": 1, "memory_mb": 128, "pids": 32}},
                   "argv": ["/bin/true"]}
        with mock.patch.object(docker, "call", side_effect=["id", "{}"]):
            with self.assertRaises(DockerError):
                docker.create("test", request, Path("/src"), Path("/build"))
