"""Local-only compute acceptance: real Git/files/socket; no Docker daemon."""
import base64
import io
import json
import os
import shutil
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from real_agent.handoff import export_source, unpack_source
from real_agent.local_docker import DockerAdapter, DockerError, STANDARD_IMAGE
from real_agent.local_runtime import LocalRuntime, RuntimeRejected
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
        self.runtime = LocalRuntime(self.tmp / "runtime", self.docker)
        self.addCleanup(lambda: self.runtime.close())

    def export(self):
        return export_source(self.manager, self.identity(), self.manager.snapshot(self.identity()).as_dict())


class ComputeTests(ComputeTestCase):
    def test_recovery_removes_crashed_container_without_replay(self):
        state_path = self.tmp / "runtime/tasks/run-1/state.json"
        state_path.parent.mkdir()
        state = {"status": "running", "container": "historical-task"}
        state_path.write_text(json.dumps(state))
        self.docker.jobs[state["container"]] = {}
        self.runtime.close()
        self.runtime = LocalRuntime(self.tmp / "runtime", self.docker)
        self.assertEqual(self.runtime.status("run-1")["status"], "interrupted")
        self.assertFalse(self.docker.jobs)
        self.assertIn("stdout", self.runtime.logs("run-1")["data"])

    def test_failed_state_initialization_releases_owner_for_retry(self):
        root = self.tmp / "retry"
        root.mkdir(mode=0o700)
        tasks = root / "tasks"
        tasks.touch()
        try:
            LocalRuntime(root, self.docker)
        except FileExistsError:
            # Keep the failed constructor's traceback alive while retrying.
            tasks.unlink()
            retry = LocalRuntime(root, self.docker)
            retry.close()
        else:
            self.fail("expected a non-directory tasks path to prevent startup")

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
        self.runtime.fence("run-1")
        with self.assertRaises(RuntimeRejected):
            self.runtime.logs("run-1", stream="../../etc/passwd")
        with self.assertRaises(RuntimeRejected):
            self.runtime.logs("run-1", offset=-1)

    def test_git_and_ignored_files_not_exported(self):
        (self.handle.paths.src / ".gitignore").write_text("ignored\n")
        (self.handle.paths.src / "ignored").write_text("not source")
        request = self.export()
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
            self.export()

    def test_deleted_tracked_file_not_exported(self):
        path = self.handle.paths.src / "gone.c"
        path.write_text("int i;")
        git("add", "gone.c", cwd=self.handle.paths.src)
        git("commit", "-m", "fixture", cwd=self.handle.paths.src)
        path.unlink()
        request = self.export()
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(request["archive"]))) as archive:
            self.assertNotIn("gone.c", archive.getnames())

    def test_deleted_tracked_directory_not_exported(self):
        path = self.handle.paths.src / "nested/gone.c"
        path.parent.mkdir()
        path.write_text("int i;")
        git("add", "nested", cwd=self.handle.paths.src)
        git("commit", "-m", "fixture", cwd=self.handle.paths.src)
        shutil.rmtree(path.parent)
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(self.export()["archive"]))) as archive:
            self.assertNotIn("nested/gone.c", archive.getnames())

    def test_source_permission_failure_is_propagated(self):
        with mock.patch("real_agent.handoff.os.open", side_effect=PermissionError("fixture denied")):
            with self.assertRaises(PermissionError):
                self.export()

    def test_workspace_symlink_within_root_is_rejected(self):
        snapshot = self.manager.snapshot(self.identity()).as_dict()
        moved = self.manager.workspace_root / "held"
        self.handle.paths.root.rename(moved)
        self.handle.paths.root.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(WorkspaceUnsafeError):
            export_source(self.manager, self.identity(), snapshot)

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

    def test_retired_submit_is_refused_even_for_the_authorized_uid(self):
        with self.assertRaises(RuntimeRejected):
            self.client.call("submit", request={})
        self.assertEqual(self.docker.creates, 0)
        self.assertEqual(self.socket_path.stat().st_mode & 0o777, 0o660)

    def test_kernel_peer_uid_allowlist_denies_request(self):
        self.server.allowed_uids = frozenset({os.getuid() + 10000})
        with self.assertRaises(RuntimeRejected):
            self.client.call("status", run_id="socket-job")
        self.assertEqual(self.docker.creates, 0)

    def test_client_checks_runtime_peer_uid(self):
        wrong = RuntimeClient(self.socket_path, expected_uid=os.getuid() + 10000)
        with self.assertRaises(RuntimeRejected):
            wrong.call("status", run_id="socket-job")

    def test_bind_failure_keeps_existing_listener(self):
        before = self.socket_path.lstat().st_ino
        with self.assertRaises(OSError):
            RuntimeServer(self.socket_path, self.runtime, allowed_uids=(os.getuid(),))
        self.assertEqual(self.socket_path.lstat().st_ino, before)
        self.assertEqual(self.client.fence("historical")["status"], "canceled")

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
                RuntimeServer(new_path, self.runtime, allowed_uids=(os.getuid(),))
        self.assertFalse(new_path.exists())


class DockerCommandTests(unittest.TestCase):
    def test_container_flags_and_no_host_secret_inheritance(self):
        docker = DockerAdapter()
        with mock.patch.object(docker, "call") as call, mock.patch.object(docker, "find_environment"):
            docker.create_environment("test", "owner", Path("/source"), Path("/build"), shared=True)
        args = call.call_args_list[0].args
        for expected in ("--network=none", "--read-only", "--cap-drop=ALL",
                         "--security-opt=no-new-privileges", "--pull=never", f"--pids-limit={docker.compute_limits.pids}"):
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
        container = {"Id": "test", "Config": {"Image": STANDARD_IMAGE, "Labels": {"org.real-agent.environment": "owner"}},
                     "HostConfig": {}, "Mounts": []}
        with mock.patch.object(docker, "call", return_value=json.dumps([container])):
            with self.assertRaises(DockerError):
                docker.check_environment("test", "owner")
