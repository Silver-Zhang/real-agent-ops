"""Static deployment contracts; tests need neither service accounts nor PID 1 access."""
from datetime import date
import json
import logging
from logging.handlers import WatchedFileHandler
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from real_agent import control_worker, deployment
from real_agent.site_settings import render, values
from real_agent.retention_files import rotate_service_log
from real_agent.worker_execution import SystemWorker
from real_agent.worker_launch import unit_name


AGENT = Path(__file__).resolve().parents[1]
DEPLOY = AGENT / "deploy"
SETTINGS = values(deployment.SITE, commit="a" * 40)
RELEASE = SETTINGS["RELEASE"]
SLOT = SETTINGS["WORKER_WORKSPACES"] + "/%I"
CHANNEL = SETTINGS["CONTROL_STATE"] + "/channels/%I"
BUILD = SETTINGS["RUNTIME_ENVIRONMENTS"] + "/%I/build"


def render_unit(template):
    return render(template.read_text(), SETTINGS)


def unit_file(name):
    directives = {}
    template, = DEPLOY.glob(f"*/{name}")
    for line in render_unit(template).splitlines():
        if line and not line.startswith(("#", "[")):
            key, value = line.split("=", 1)
            directives.setdefault(key, []).append(value)
    return directives


class DeploymentTests(unittest.TestCase):
    def test_retention_rotates_and_reopens_only_the_service_log(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "service.log"
            handler = WatchedFileHandler(log)
            self.addCleanup(handler.close)
            emit = lambda text: handler.emit(logging.LogRecord("fixture", logging.INFO, "", 0, text, (), None))
            emit("before")
            today, cutoff = date(2026, 11, 21), date(2026, 11, 7)
            old = log.with_name("service.log.2026-11-07")
            old.write_text("expired")
            self.assertEqual(rotate_service_log(log, today, cutoff)["expired"], 1)
            self.assertTrue(old.exists())
            rotate_service_log(log, today, cutoff, apply=True)
            emit("after")
            self.assertFalse(old.exists())
            self.assertEqual(log.read_text(), "after\n")
            self.assertEqual(log.with_name("service.log.2026-11-21").read_text(), "before\n")
            self.assertFalse(rotate_service_log(log, today, cutoff, apply=True)["rotate"])

    def test_control_account_lookup_uses_renamed_account_and_numeric_identity(self):
        with patch.object(deployment.pwd, "getpwnam") as lookup:
            lookup.return_value = SimpleNamespace(pw_uid=deployment.CONTROL_UID, pw_gid=deployment.CONTROL_GID)
            self.assertEqual(deployment.control_uid(), deployment.CONTROL_UID)
            lookup.assert_called_once_with(SETTINGS["CONTROL_USER"])
            for uid, gid in ((deployment.RUNTIME_UID, deployment.CONTROL_GID), (deployment.CONTROL_UID, deployment.RUNTIME_GID)):
                lookup.return_value = SimpleNamespace(pw_uid=uid, pw_gid=gid)
                with self.assertRaises(ValueError):
                    deployment.control_uid()

    def test_worker_lookup_requires_the_private_home_account(self):
        with patch.object(deployment.pwd, "getpwnam") as lookup:
            lookup.return_value = SimpleNamespace(pw_uid=deployment.WORKER_UID, pw_gid=deployment.WORKER_GID)
            self.assertEqual(deployment.worker_uid(), deployment.WORKER_UID)
            lookup.assert_called_once_with(SETTINGS["WORKER_USER"])
            lookup.return_value = SimpleNamespace(pw_uid=deployment.WORKER_UID, pw_gid=deployment.CONTROL_GID)
            with self.assertRaises(ValueError):
                deployment.worker_uid()

    def test_socket_groups_and_path_agree_with_peers(self):
        pilot = unit_file("real-agent-control.service")
        runtime = unit_file("real-agent-runtime.service")
        launcher = unit_file("real-agent-worker-launch.socket")
        self.assertEqual(pilot["User"], [SETTINGS["CONTROL_USER"]])
        self.assertEqual(pilot["Group"], [SETTINGS["CONTROL_GROUP"]])
        self.assertEqual(pilot["SupplementaryGroups"], [SETTINGS["RPC_GROUP"]])
        self.assertEqual(runtime["User"], [SETTINGS["RUNTIME_USER"]])
        self.assertEqual(runtime["Group"], [SETTINGS["RUNTIME_GROUP"]])
        self.assertEqual(runtime["SupplementaryGroups"], [SETTINGS["RPC_GROUP"] + " " + SETTINGS["WORKSPACE_GROUP"]])
        self.assertEqual(runtime["ExecStart"][0].split()[-2:], ["-m", "real_agent.runtime_socket"])
        self.assertEqual(runtime["RuntimeDirectory"], [SETTINGS["RUNTIME_DIRECTORY"]])
        self.assertEqual(runtime["RuntimeDirectoryMode"], ["0750"])
        self.assertEqual(runtime["BindReadOnlyPaths"], [SETTINGS["DOCKER_SOCKET"]])
        self.assertEqual(runtime["ProtectHome"], ["tmpfs"])
        self.assertEqual(runtime["WorkingDirectory"], [RELEASE])
        self.assertEqual(runtime["ReadOnlyPaths"], [RELEASE])
        self.assertNotIn(RELEASE, " ".join(runtime["ReadWritePaths"]).split())
        self.assertEqual(control_worker.RUNTIME_SOCKET, "/run/" + runtime["RuntimeDirectory"][0] + "/runtime.sock")
        self.assertEqual(launcher["SocketUser"], ["root"])
        self.assertEqual(launcher["SocketGroup"], pilot["Group"])
        self.assertEqual(launcher["SocketMode"], ["0660"])
        self.assertEqual(launcher["ListenStream"], [SystemWorker("/slots", 12345).activation.path])

    def test_unit_ordering_preserves_worker_stop_before_runtime_stop(self):
        pilot = unit_file("real-agent-control.service")
        worker = unit_file("real-agent-worker@.service")
        launcher = unit_file("real-agent-worker-launch.socket")
        activation = unit_file("real-agent-worker-launch@.service")
        dependencies = {"real-agent-runtime.service", "real-agent-worker-launch.socket"}
        self.assertEqual(set(pilot["Requires"][0].split()), dependencies)
        self.assertLessEqual(dependencies, set(pilot["After"][0].split()))
        self.assertEqual(worker["BindsTo"], ["real-agent-control.service"])
        self.assertEqual(worker["After"], worker["BindsTo"])
        self.assertEqual(worker["KillMode"], ["control-group"])
        self.assertEqual(launcher["Accept"], ["yes"])
        self.assertEqual(activation["StandardInput"], ["socket"])
        self.assertEqual(activation["StandardOutput"], ["socket"])

    def test_worker_root_view_mounts_only_current_slot_and_build(self):
        worker = unit_file("real-agent-worker@.service")
        self.assertEqual(worker["User"], [SETTINGS["WORKER_USER"]])
        self.assertEqual(worker["Group"], [SETTINGS["WORKER_GROUP"]])
        self.assertNotIn("SupplementaryGroups", worker)
        self.assertNotIn("EnvironmentFile", worker)
        self.assertEqual(worker["RootDirectory"], [RELEASE + "/worker-root"])
        self.assertEqual(worker["BindPaths"], [f"{SLOT}/repo:/workspace:norbind", f"{SLOT}/home:/home/agent:norbind"])
        self.assertEqual(worker["BindReadOnlyPaths"], [
            f"{CHANNEL}:/control:norbind", f"{BUILD}:/build:norbind",
            "/etc/hosts /etc/resolv.conf /etc/ssl/certs/ca-certificates.crt",
        ])
        self.assertEqual(worker["ReadWritePaths"], ["+/workspace +/home/agent"])
        self.assertEqual(worker["MountAPIVFS"], ["yes"])
        self.assertEqual(worker["ProtectSystem"], ["strict"])
        self.assertNotIn("PrivateNetwork", worker)
        self.assertIn("RA_JOB_SOCKET=/control/job.sock", worker["Environment"])
        self.assertIn("PYTHONPATH=/opt/real-agent/lib", worker["Environment"])
        self.assertEqual(worker["ExecStart"], ["!/opt/real-agent/bin/worker-namespace"])
        self.assertEqual(set(worker["CapabilityBoundingSet"][0].split()),
                         {"CAP_SYS_ADMIN", "CAP_SETUID", "CAP_SETGID", "CAP_SETPCAP"})
        self.assertEqual(worker["NoNewPrivileges"], ["yes"])
        self.assertEqual(worker["RestrictNamespaces"], ["~user net ipc uts cgroup"])

    def test_prepare_and_runbook_match_unit_and_rootfs_paths(self):
        worker = json.loads((DEPLOY / "worker/worker.example.json").read_text())
        docs = AGENT.parent / "docs"
        runbook = "\n".join((docs / page).read_text() for page in (
            "architecture.md", "deployment.md", "projects.md", "build-worker-rootfs.md",
        ))
        script = AGENT / "tools/prepare.sh"
        subprocess.run(["bash", "-n", str(script)], check=True)
        self.assertNotIn("worker", worker)
        self.assertEqual(deployment.WORKER_WORKSPACES, SLOT.rsplit("/", 1)[0])
        self.assertEqual(unit_file("real-agent-control.service")["ReadWritePaths"],
                         [deployment.CONTROL_STATE, SETTINGS["WORKER_HOME"],
                          "-" + SETTINGS["DEPENDENCIES"]])
        self.assertEqual(worker["backends"]["opencode"]["binary"], "RELEASE_MANAGED")
        for path in ("real-agent-runtime.service",
                     "prepare.sh rootfs", "prepare.sh project"):
            self.assertIn(path, runbook)
        for component in ("worker_runner.py", "agent_backend.py", "sandbox_client.py", "compute_terminal.py",
                          "ra-compute", "ra-discussions", "chroot", "setfacl"):
            self.assertIn(component, script.read_text())

    def test_systemd_instance_unescapes_to_project_and_mr(self):
        actual = subprocess.check_output(["systemd-escape", "--path", "/496/mr-1"], text=True).strip()
        self.assertEqual(unit_name("496-mr-1"), f"real-agent-worker@{actual}.service")

    def test_control_and_worker_import_independently_with_same_timeout_exit(self):
        package = AGENT / "real_agent"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            control = root / "control"
            worker = root / "worker"
            shutil.copytree(package, control / "real_agent",
                            ignore=shutil.ignore_patterns("worker_runner.py", "__pycache__"))
            (worker / "real_agent").mkdir(parents=True)
            for name in ("__init__.py", "worker_runner.py", "agent_backend.py", "sandbox_client.py", "compute_terminal.py"):
                shutil.copyfile(package / name, worker / "real_agent" / name)
            for directory, module in ((control, "worker_execution"), (worker, "worker_runner")):
                with self.subTest(module=module):
                    result = subprocess.check_output(
                        [sys.executable, "-I", "-B", "-c",
                         "import importlib, sys; sys.path.insert(0, sys.argv[1]); "
                         "print(importlib.import_module('real_agent.' + sys.argv[2]).WORKER_TIMEOUT_EXIT)",
                         str(directory), module], text=True)
                    self.assertEqual(result.strip(), "124")


class SystemWorkerStopTests(unittest.TestCase):
    def setUp(self):
        self.key = "496-mr-1"
        self.unit = SystemWorker("/workspaces", 12345)
        self.unit.activation = Mock()
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "cgroup.controllers").touch()
        self.group = "/real.slice/real-agent.slice/real-agent-workers.slice/" + unit_name(self.key)
        self.events = self.root / self.group.lstrip("/") / "cgroup.events"
        root_patch = patch("real_agent.worker_execution.CGROUP_ROOT", self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.status = {"Id": unit_name(self.key), "Job": "0", "MainPID": "0", "ActiveState": "failed", "ControlGroup": "",
                       "SubState": "failed", "Result": "exit-code", "ExecMainCode": "1", "ExecMainStatus": "231"}
        show_patch = patch("real_agent.worker_execution.subprocess.run", side_effect=self.systemctl_show)
        self.show = show_patch.start()
        self.addCleanup(show_patch.stop)

    def systemctl_show(self, *_args, **_kwargs):
        output = "".join(f"{field}={value}\n" for field, value in self.status.items())
        return subprocess.CompletedProcess([], 0, output.encode(), b"")

    def write_events(self, content):
        self.events.parent.mkdir(parents=True, exist_ok=True)
        self.events.write_text(content)

    def test_inactive_without_cgroup(self):
        self.status.update(ActiveState="inactive", SubState="dead")
        self.assertEqual(self.unit.stop(self.key), self.status)
        self.unit.activation.call.assert_not_called()

    def test_failed_without_cgroup_preserves_status(self):
        self.status["Job"] = ""
        self.assertEqual(self.unit.stop(self.key), {**self.status, "Job": "0"})
        self.unit.activation.call.assert_not_called()

    def test_failed_with_empty_cgroup(self):
        self.status["ControlGroup"] = self.group
        self.write_events("populated 0\nfrozen 0\n")
        self.assertEqual(self.unit.stop(self.key), self.status)

    def test_failed_with_main_pid(self):
        self.status["MainPID"] = "99"
        with self.assertRaisesRegex(ValueError, "stop unconfirmed"):
            self.unit.stop(self.key)
        self.unit.activation.call.assert_not_called()

    def test_failed_with_descendants_even_when_systemd_clears_path(self):
        self.write_events("populated 1\n")
        with self.assertRaisesRegex(ValueError, "descendants still active"):
            self.unit.stop(self.key)

    def test_unreadable_cgroup(self):
        with patch("real_agent.worker_execution.Path.read_text", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.unit.stop(self.key)

    def test_missing_events_in_existing_cgroup(self):
        self.events.parent.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "state unavailable"):
            self.unit.stop(self.key)

    def test_missing_or_ambiguous_populated_state(self):
        for content in ("frozen 0\n", "populated 1\npopulated 0\n"):
            with self.subTest(content=content):
                self.write_events(content)
                with self.assertRaisesRegex(ValueError, "state unavailable"):
                    self.unit.stop(self.key)

    def test_systemctl_query_failed(self):
        self.show.side_effect = None
        self.show.return_value = subprocess.CompletedProcess([], 1, b"", b"fixture")
        with self.assertRaisesRegex(ValueError, "unit operation failed"):
            self.unit.stop(self.key)
        self.unit.activation.call.assert_not_called()

    def test_wrong_cgroup_path_even_when_expected_group_is_empty(self):
        self.write_events("populated 0\n")
        self.status["ControlGroup"] = self.group.rsplit("/", 1)[0] + "/" + unit_name("496-mr-2")
        with self.assertRaisesRegex(ValueError, "placement unconfirmed"):
            self.unit.stop(self.key)

    def test_unrelated_unit_is_rejected_even_without_cgroup(self):
        self.status["Id"] = unit_name("496-mr-2")
        with self.assertRaisesRegex(ValueError, "unit status unavailable"):
            self.unit.stop(self.key)

    def test_active_unit_is_stopped_then_verified(self):
        self.status.update(ActiveState="active", MainPID="99")
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.status.update(
            ActiveState="inactive", MainPID="0", SubState="dead")
        self.assertEqual(self.unit.stop(self.key), self.status)
        self.unit.activation.call.assert_called_once_with("stop", key=self.key)
        self.assertEqual(self.show.call_count, 2)

    def test_inactive_after_unconfirmed_start_still_cancels_pending_job(self):
        self.status.update(ActiveState="inactive", SubState="dead")
        self.assertEqual(self.unit.stop(self.key, cancel_pending_start=True), self.status)
        self.unit.activation.call.assert_called_once_with("stop", key=self.key)
