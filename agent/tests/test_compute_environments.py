"""Persistent compute tests, including real PTY and an optional local OCI fixture."""
import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock

from real_agent.environments import Environments, WAITING_TICKET_SECONDS
from real_agent.local_runtime import LocalRuntime
from real_agent.local_docker import ComputeLimits, DockerError, STANDARD_IMAGE, require_limits
from real_agent.storage import MIB, StorageExceeded, StoragePolicy
from real_agent.site_settings import read_profile
from tests.site_fixture import fixture_site, write_profile
from real_agent.worker_execution import WorkerChannel


class FakeEnvironment:
    def __init__(self):
        self.containers = {}
        self.created = 0
        self.fail_stop = False

    def preflight(self, _):
        pass

    def create_environment(self, name, owner, source, build, *, shared=False, image=STANDARD_IMAGE, limits=None):
        self.created += 1
        self.containers[name] = {"image": image, "owner": owner, "Running": False,
                                 "build": build, "source": source, "limits": limits}
        return name

    def find_environment(self, name, owner, image=STANDARD_IMAGE, *, limits=None):
        if name in self.containers:
            self.check_environment(name, owner, image, limits=limits)
            return name
        return None

    def check_environment(self, container, owner, image=STANDARD_IMAGE, *, limits=None):
        if (self.containers[container]["owner"], self.containers[container]["image"],
                self.containers[container]["limits"]) != (owner, image, limits):
            raise ValueError("identity mismatch")

    def inspect(self, container):
        return self.containers[container]

    def start(self, container):
        self.containers[container]["Running"] = True

    def stop(self, container):
        if self.fail_stop:
            raise OSError("synthetic unconfirmed stop")
        self.containers[container]["Running"] = False

    def remove_environment(self, container):
        del self.containers[container]

    def verify_environment_limits(self, container, limits=None):
        assert self.containers[container]["limits"] == limits

    def verify_shared_workspace(self, container, source, build):
        state = self.containers[container]
        assert (state["source"], state["build"]) == (source, build)

    def terminal_command(self, container, argv, tty):
        return ["/usr/bin/env", *argv], {"PATH": "/usr/bin:/bin", "TERM": "dumb"}


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="ra-worker-runtime-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.docker = FakeEnvironment()
        self.runtime = LocalRuntime(self.root, self.docker)
        self.now = time.time()
        self.envs = Environments(self.runtime, self.docker, clock=lambda: self.now, watch=False, max_lease_seconds=300)
        self.addCleanup(self.close)

    def close(self):
        self.envs.close()
        self.runtime.close()

    def call(self, action, *, key="496-mr-1", note=1, **params):
        return self.envs.call(key, f"note-{note}", action, **params)

    def output(self, session, match=None, stream="stdout", note=1):
        deadline = time.monotonic() + 10
        offset, raw = 0, bytearray()
        while time.monotonic() < deadline:
            result = self.call("read", session=session, offset=offset, stream=stream, note=note)
            offset = result["offset"]
            raw.extend(base64.b64decode(result["data"]))
            if match is not None and match in raw or not result["active"]:
                return bytes(raw), result
            time.sleep(.025)
        self.fail("terminal did not produce expected output")

    def send(self, session, data, note=1):
        return self.call("write", note=note, session=session, data=base64.b64encode(data).decode())

    def test_multiple_interactive_sessions_reconnect_and_incremental_output(self):
        self.call("acquire", mode="persistent")
        for session in ("first", "second"):
            self.call("open", session=session)
        self.send("first", b"export NAME=first; printf '\\n%s\\n' \"$NAME\"\n")
        self.assertIn(b"\nfirst\n", self.output("first", b"\nfirst\n")[0])
        self.assertEqual(self.call("release")["status"], "running")
        self.call("acquire", note=2, mode="paused")
        with self.assertRaises(ValueError):
            self.call("read", session="first")
        self.send("first", b"printf 'continued-%s\\n' \"$NAME\"; exit 7\n", note=2)
        self.send("second", b"echo other; exit\n", note=2)
        out, result = self.output("first", note=2)
        self.assertIn(b"continued-first", out)
        self.assertEqual(result["exit_code"], 7)
        self.assertIn(b"other", self.output("second", note=2)[0])
        self.assertEqual(self.call("release", note=2)["status"], "paused")
        self.assertEqual(self.docker.created, 1)

    def test_noninteractive_streams_exit_and_temporary_retains_cache(self):
        self.call("acquire")
        build = self.envs.directory("496-mr-1") / "build"
        (build / "cache").write_text("retain")
        self.call("open", session="cmd", tty=False, argv=["/bin/sh", "-c", "echo out; echo err >&2; exit 3"])
        self.assertEqual(self.output("cmd")[0], b"out\n")
        error, result = self.output("cmd", stream="stderr")
        self.assertEqual((error, result["exit_code"]), (b"err\n", 3))
        self.assertEqual(self.call("release")["status"], "destroyed")
        self.assertEqual((build / "cache").read_text(), "retain")
        self.assertFalse(self.docker.containers)

    def test_detached_command_can_be_reattached_without_restarting_it(self):
        self.call("acquire")

        def compute(message):
            message.pop("kind")
            return self.call(message.pop("action"), **message)

        path = self.root / "job.sock"
        outcome = self.root / "ran"
        with WorkerChannel(path, compute, os.getuid()) as channel:
            server = threading.Thread(target=channel.serve_forever)
            server.start()
            try:
                def cli(*args):
                    return subprocess.run(
                        [sys.executable, "-B", "-m", "real_agent.compute_terminal", *args],
                        env={**os.environ, "RA_JOB_SOCKET": str(path)},
                        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)

                launched = cli("run", "--detach", "/bin/sh", "-c",
                               'echo ran >> "$1"; echo complete; echo diagnostic >&2; exit 9', "sh", str(outcome))
                self.assertEqual(launched.returncode, 0, launched.stderr)
                attached = cli("attach", launched.stdout.strip(), "--no-input")
                self.assertEqual((attached.returncode, attached.stdout), (9, "complete\n"))
                self.assertIn("diagnostic", attached.stderr)
                self.assertEqual(outcome.read_text(), "ran\n")
            finally:
                channel.shutdown()
                server.join()
        self.assertEqual(self.call("release")["status"], "destroyed")

    def test_temporary_logs_are_scoped_to_the_note_while_build_is_shared(self):
        self.call("acquire")
        self.call("open", session="first", tty=False, argv=["/bin/echo", "prior"])
        self.assertEqual(self.output("first")[0], b"prior\n")
        self.call("release")
        self.call("acquire", note=2)
        self.assertEqual(self.call("sessions", note=2), {"sessions": []})
        # Historical logs do not exhaust a new task's terminal limit.
        logs = self.envs.session_directory(self.envs.directory("496-mr-1"))
        for n in range(256):
            (logs / f"old-{n}").mkdir()
        self.assertEqual(self.call("open", session="second", note=2, tty=False, argv=["/bin/true"]),
                         {"session": "second"})
        with self.assertRaises(ValueError):
            self.call("read", note=2, session="first")

    def test_moved_runtime_root_retains_historical_owner_on_new_container(self):
        self.call("acquire")
        self.call("release")
        record = self.envs.directory("496-mr-1") / "environment.json"
        old = json.loads(record.read_text())
        old["owner"] = "a" * 64
        old["name"] = "real-agent-env-" + old["owner"][:24]
        record.write_text(json.dumps(old))
        self.call("acquire", note=2)
        self.assertEqual(self.docker.containers[old["name"]]["owner"], old["owner"])
        self.call("open", note=2, session="moved", tty=False, argv=["/bin/true"])
        self.assertEqual(self.call("release", note=2)["status"], "destroyed")
        self.assertFalse(self.docker.containers)

    def test_image_must_be_allowed_and_lease_keeps_exact_digest(self):
        image = "registry.invalid/demo/test@sha256:" + "a" * 64
        with self.assertRaises(ValueError):
            self.call("acquire", image=image)
        self.assertEqual(self.docker.created, 0)
        envs = Environments(self.runtime, self.docker, allowed_images=[image], watch=False, max_lease_seconds=300)
        self.addCleanup(envs.close)
        envs.call("496-mr-1", "note-1", "acquire", mode="paused", image=image)
        self.assertEqual(next(iter(self.docker.containers.values()))["image"], image)
        envs.call("496-mr-1", "note-1", "release")
        with self.assertRaises(ValueError):
            envs.call("496-mr-1", "note-2", "acquire", image=STANDARD_IMAGE)
        self.assertEqual(envs.call("496-mr-1", "note-2", "abort")["status"], "absent")
        self.assertEqual(envs.call("496-mr-1", "note-1", "status")["status"], "paused")

    def test_abort_fences_late_acquisition(self):
        self.assertEqual(self.call("abort")["status"], "absent")
        with self.assertRaises(ValueError):
            self.call("acquire")
        self.assertEqual(self.docker.created, 0)

    def test_pause_resume_idle_and_global_budget(self):
        self.call("acquire", mode="paused")
        with self.assertRaises(ValueError): self.call("acquire", key="496-mr-2")
        with self.assertRaises(StorageExceeded): self.runtime.storage.gc_plan()
        self.assertEqual(self.call("release")["status"], "paused")
        self.call("acquire", note=2, mode="persistent")
        self.assertEqual(self.docker.created, 1)
        self.call("release", note=2)
        self.now += 61
        self.envs.reap()
        self.assertEqual(self.call("status")["status"], "paused")
        self.assertEqual(self.call("acquire", key="496-mr-2")["status"], "running")

    def test_shared_disk_budget_on_admission_and_while_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            site = fixture_site()
            site["resources"]["storage"].update(task_mib=1, min_free_mib=1)
            profile = Path(tmp, "deployment.toml")
            write_profile(profile, site)
            policy = StoragePolicy.for_shared_workspace(read_profile(profile)["resources"]["storage"])
            self.runtime.storage.policy = policy
            env = Environments(self.runtime, self.docker, shared_workspaces=self.root,
                               data_root=Path(tmp, "environments"), max_environments=2, watch=False)
            self.addCleanup(env.close)
            for iid in ("1", "2"):
                (env.data_root / "7" / ("mr-" + iid) / "build").mkdir(mode=0o700, parents=True)
            build = env.data_root / "7/mr-1/build/output"
            build.write_bytes(b"x" * (MIB + 1))
            with self.assertRaisesRegex(StorageExceeded, "task disk budget"):
                env.call("7-mr-1", "note-1", "acquire")
            self.assertEqual(self.docker.created, 0)

            build.write_bytes(b"x" * MIB)
            with mock.patch.object(env, "shared_source", return_value=self.root):
                for iid in ("1", "2"):
                    env.call("7-mr-" + iid, "note-" + iid, "acquire")
                # Output and build files share one budget. Equality is allowed.
                (env.data_root / "7/mr-1/logs/output").write_bytes(b"x")
                env.reap()
                self.assertEqual(env.call("7-mr-1", "note-1", "status")["status"], "paused")
                self.assertEqual(env.call("7-mr-2", "note-2", "status")["status"], "running")
                self.assertTrue(build.exists())
                with self.assertRaises(StorageExceeded):
                    env.call("7-mr-1", "note-3", "acquire")
                build.unlink()
                self.assertEqual(env.call("7-mr-1", "note-3", "acquire")["status"], "running")
                for key, lease in (("7-mr-1", "note-3"), ("7-mr-2", "note-2")):
                    env.call(key, lease, "release")

                site["resources"]["storage"]["task_mib"] = 0
                env.runtime.storage.policy = StoragePolicy.for_shared_workspace(site["resources"]["storage"])
                build.write_bytes(b"x" * (MIB + 1))
                self.assertEqual(env.call("7-mr-1", "note-4", "acquire")["status"], "running")
                env.call("7-mr-1", "note-4", "release")

    def test_six_compute_slots_and_cancel_waiting_request(self):
        class SharedFixture(Environments):
            def shared_source(self, directory):
                return directory / "workspace"

        env = SharedFixture(self.runtime, self.docker, shared_workspaces=self.root,
                            max_environments=6, watch=False)
        self.addCleanup(env.close)
        for index in range(1, 9):
            path = env.directory(f"496-mr-{index}")
            (path / "workspace").mkdir(parents=True)
            (path / "build").mkdir(mode=0o700)

        def call(index, action):
            return env.call(f"496-mr-{index}", f"note-{index}", action)

        for index in range(1, 7):
            self.assertEqual(call(index, "acquire")["status"], "running")
        for index in (7, 8):
            self.assertEqual(call(index, "acquire")["status"], "waiting")
        self.assertEqual(call(7, "abort")["status"], "absent")
        self.assertEqual(call(1, "release")["status"], "destroyed")
        self.assertEqual(call(8, "acquire")["status"], "running")
        with self.assertRaisesRegex(ValueError, "fenced"):
            call(7, "acquire")

    def test_waiting_tickets_expire_without_expiring_running_leases(self):
        env = Environments(self.runtime, self.docker, shared_workspaces=self.root, max_environments=1,
                           max_lease_seconds=0, clock=lambda: self.now, watch=False)
        self.addCleanup(env.close)
        for iid in (1, 2, 3, 4):
            (env.directory(f"496-mr-{iid}") / "build").mkdir(parents=True, mode=0o700)

        def call(iid, action):
            return env.call(f"496-mr-{iid}", f"note-{iid}", action)["status"]

        with mock.patch.object(env, "shared_source", return_value=self.root):
            self.assertEqual(call(1, "acquire"), "running")
            self.assertEqual(call(2, "acquire"), "waiting")
            self.assertEqual(call(3, "acquire"), "waiting")
            self.now += WAITING_TICKET_SECONDS - 1
            self.assertEqual(call(3, "acquire"), "waiting")
            self.assertEqual(call(4, "acquire"), "waiting")
            self.assertEqual(call(2, "acquire"), "waiting")
            self.assertEqual(call(1, "release"), "destroyed")
            self.assertEqual(call(3, "acquire"), "waiting")  # Refreshing 2 preserved its place.
            self.now += 2
            env.reap()
            self.assertEqual(call(4, "acquire"), "waiting")
            self.now += WAITING_TICKET_SECONDS - 3
            self.assertEqual(call(4, "acquire"), "waiting")
            self.now += 1
            self.assertNotIn("skip", env.retention("workspace", key="496-mr-2"))
            self.assertEqual(call(4, "acquire"), "running")
            self.now += WAITING_TICKET_SECONDS * 2
            env.reap()
            self.assertEqual(call(4, "status"), "running")
            self.assertEqual(call(4, "release"), "destroyed")

    def test_recovery_stops_container_and_blocks_on_uncertainty(self):
        self.call("acquire", mode="persistent")
        restarted = Environments(self.runtime, self.docker, clock=lambda: self.now, watch=False, max_lease_seconds=300)
        self.assertEqual(restarted.call("496-mr-1", "note-1", "status")["status"], "paused")
        self.call("acquire", note=2)
        self.docker.fail_stop = True
        with self.assertRaises(ValueError): self.call("release", note=2)
        self.assertTrue(self.runtime.poisoned)
        with self.assertRaises(ValueError): Environments(self.runtime, self.docker, watch=False, max_lease_seconds=300)

    def test_sync_is_scoped_and_rejects_active_terminals(self):
        self.call("acquire")
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as archive:
            info = tarfile.TarInfo("source.txt")
            info.size = 3
            archive.addfile(info, io.BytesIO(b"src"))
        encoded = base64.b64encode(data.getvalue()).decode()
        self.call("sync", archive=encoded)
        self.assertEqual((self.envs.directory("496-mr-1") / "workspace/source.txt").read_bytes(), b"src")
        self.call("open", session="shell")
        with self.assertRaises(ValueError): self.call("sync", archive=encoded)
        with self.assertRaises(ValueError): self.call("read", key="../other", session="shell")
        self.send("shell", b"exit\n")
        self.output("shell")

    def test_foreign_identity_is_not_stopped_or_removed(self):
        self.call("acquire")
        container = next(iter(self.docker.containers))
        self.docker.containers[container]["owner"] = "different synthetic owner"
        with self.assertRaises(ValueError):
            self.call("release")
        self.assertTrue(self.docker.containers[container]["Running"])
        self.assertTrue(self.runtime.poisoned)

    def test_kernel_limits_refuse_missing_or_oversized_budgets(self):
        budget = ComputeLimits(2, 2048, 128)
        require_limits(["200000 100000", "2147483648", "128"], budget)
        for values in (["max 100000", "2147483648", "128"],
                       ["201000 100000", "2147483648", "128"],
                       ["200000 100000", "2147483649", "128"],
                       ["200000 100000", "2147483648", "129"]):
            with self.assertRaises(DockerError):
                require_limits(values, budget)

    def test_implicit_compute_limits_respect_adapter_ceiling(self):
        self.docker.compute_limits = ComputeLimits(4, 4096, 256)
        info = self.call("limits")
        self.assertEqual((info["cpus"], info["memory_bytes"], info["pids"], info["max_lease_seconds"]),
                         (4, 4 * 1024**3, 256, 300))
        with self.assertRaisesRegex(ValueError, "Runtime ceilings"):
            self.call("acquire", limits={"cpus": 5})
        with self.assertRaisesRegex(ValueError, "invalid environment lease"):
            self.call("acquire", seconds=301)
        self.assertEqual(self.docker.created, 0)
        self.call("acquire")
        self.assertIsNone(next(iter(self.docker.containers.values()))["limits"])  # adapter default
        self.call("release")

    def test_task_timeout_releases_environment_and_keeps_build(self):
        self.call("acquire", seconds=2)
        directory = self.envs.directory("496-mr-1")
        marker = directory / "build/cached"
        marker.write_text("keep")
        self.envs.shared_workspaces = self.root
        self.assertIn("skip", self.envs.retention("workspace", key=directory.name, apply=True))
        self.now += 3
        self.envs.reap()
        self.assertFalse(self.docker.containers)
        self.assertEqual(marker.read_text(), "keep")

    def test_unlimited_temporary_lease_survives_reap_and_is_fenced_on_abort(self):
        with self.assertRaisesRegex(ValueError, "invalid environment lease"):
            self.call("acquire", seconds=0)
        self.envs = Environments(self.runtime, self.docker, clock=lambda: self.now, watch=False,
                                 shared_workspaces=self.root, max_lease_seconds=0)
        build = self.envs.directory("496-mr-1") / "build"
        build.mkdir(parents=True, mode=0o700)
        marker = build / "cached"
        marker.write_text("keep")
        with mock.patch.object(self.envs, "shared_source", return_value=self.root):
            self.call("acquire", seconds=0)
        self.now += 3600
        self.envs.reap()
        self.assertIn("skip", self.envs.retention("workspace", key="496-mr-1", apply=True))
        self.call("open", session="still-running", argv=["/bin/true"], tty=False)
        self.assertEqual(self.output("still-running")[1]["exit_code"], 0)
        self.assertEqual(self.call("abort")["status"], "destroyed")
        self.assertFalse(self.docker.containers)
        self.assertEqual(marker.read_text(), "keep")
        with self.assertRaisesRegex(ValueError, "fenced"):
            self.call("acquire", seconds=0)

    def test_mr_retirement_removes_all_runtime_data_and_legacy_logs(self):
        self.envs.close()
        self.envs = Environments(self.runtime, self.docker, data_root=self.root / "shared",
                                 watch=False, max_lease_seconds=300)
        (self.envs.data_root / "496/mr-1").mkdir(parents=True)
        self.call("acquire")
        self.call("open", session="test", argv=["/bin/echo", "recorded"], tty=False)
        self.output("test", b"recorded")
        self.call("release")
        self.envs.shared_workspaces = self.root
        directory = self.envs.directory("496-mr-1")
        legacy = directory / "retained-logs-note-1"
        legacy.mkdir()
        (legacy / "stdout").write_text("legacy")
        self.assertGreater(self.envs.retention("workspace", key=directory.name)["bytes"], 0)
        self.assertTrue(legacy.exists())
        self.envs.retention("workspace", key=directory.name, apply=True)
        self.assertFalse(self.envs.data_directory(directory).exists())
        self.assertFalse(directory.exists())

    def test_terminal_log_exceeds_old_limit_and_releases_container(self):
        size = 2 * 1024**2 + 1
        self.call("acquire")
        self.call("open", session="verbose", tty=False,
                  argv=["/usr/bin/head", "-c", str(size), "/dev/zero"])
        _, result = self.output("verbose")
        self.assertEqual((result["exit_code"], result["truncated"]), (0, False))
        directory = self.envs.session_directory(self.envs.directory("496-mr-1"))
        self.assertEqual((directory / "verbose/stdout").stat().st_size, size)
        self.envs.reap()
        self.assertIsNone(self.call("release")["lease"])
        self.assertFalse(self.docker.containers)
        self.assertFalse(self.call("report")["sessions"][0]["truncated"])

    def test_terminal_allows_long_arguments_and_preserves_exit_when_disk_is_low(self):
        self.call("acquire")
        with mock.patch("real_agent.terminal.available_storage", return_value=0):
            self.call("open", session="low-disk", tty=False,
                      argv=["/bin/echo", "x" * 5000, "", *(["fixture"] * 65)])
            output, result = self.output("low-disk")
        self.assertEqual((output, result["exit_code"], result["truncated"]), (b"", 0, True))

    def test_kernel_argument_limit_leaves_lease_available(self):
        self.call("acquire")
        refused = self.call("open", session="retry", tty=False, argv=["/bin/echo", "x" * 512 * 1024])
        self.assertIn("operating system argument limit", refused["error"])
        self.call("open", session="retry", tty=False, argv=["/bin/echo", "retried"])
        self.assertEqual(self.output("retry")[0], b"retried\n")
        self.assertEqual(self.call("release")["status"], "destroyed")

    def test_missing_build_is_recreated_without_a_container(self):
        self.envs.close()
        self.envs = Environments(self.runtime, self.docker, shared_workspaces=self.root,
                                 data_root=self.root / "shared", watch=False, max_lease_seconds=300)
        mr = self.envs.data_root / "496/mr-1"
        (mr / "logs").mkdir(parents=True)
        mr.chmod(0o700)
        mr.parent.chmod(0o700)
        (mr / "logs/history").write_text("retained")
        from real_agent.deployment import WORKER_UID
        with mock.patch("real_agent.environments.worker_uid", return_value=WORKER_UID):
            self.call("ensure-build")
            inode = (mr / "build").stat().st_ino
            self.call("ensure-build")
        self.assertEqual((mr / "build").stat().st_ino, inode)
        acl = subprocess.check_output(["getfacl", "-cpn", str(mr / "build")], text=True)
        self.assertIn(f"user:{WORKER_UID}:r-x\n", acl)
        self.assertIn(f"default:user:{WORKER_UID}:r-x\n", acl)
        self.assertEqual((mr / "logs/history").read_text(), "retained")
        self.assertEqual(self.docker.created, 0)

    def test_cache_gc_needs_approval_and_keeps_root(self):
        self.call("acquire", mode="paused")
        build = self.envs.directory("496-mr-1") / "build"
        ino = build.stat().st_ino
        (build / "cache").write_text("hello")
        self.call("release")
        plan = self.runtime.storage.gc_plan()
        with self.assertRaises(StorageExceeded): self.runtime.storage.apply_gc("")
        self.runtime.storage.apply_gc(plan["plan_id"])
        self.assertEqual(list(build.iterdir()), [])
        self.assertEqual(build.stat().st_ino, ino)

    def test_external_build_counts_toward_budget_and_gc_retains_logs(self):
        with tempfile.TemporaryDirectory(prefix="ra-worker-build-") as data:
            data_root = Path(data)
            envs = Environments(self.runtime, self.docker, data_root=data_root, watch=False, max_lease_seconds=300)
            self.addCleanup(envs.close)
            budget = self.runtime.storage
            mr = data_root / "496/mr-1"
            mr.mkdir(parents=True, mode=0o700)
            envs.call("496-mr-1", "note-1", "acquire", mode="paused")
            build = mr / "build"
            log = mr / "logs/session.log"
            log.write_bytes(b"retain log")
            (build / "cache").write_bytes(b"cache entry")
            inode = build.stat().st_ino
            self.assertEqual(budget.report()["cache_bytes"], len(b"cache entry"))
            self.assertGreaterEqual(budget.report()["total_bytes"], len(b"cache entryretain log"))
            with self.assertRaises(StorageExceeded):
                budget.gc_plan()
            envs.call("496-mr-1", "note-1", "release")
            plan = budget.gc_plan()
            self.assertEqual([(target["root"], target["path"]) for target in plan["targets"]],
                             [(data, "496/mr-1/build")])
            budget.apply_gc(plan["plan_id"])
            self.assertEqual(build.stat().st_ino, inode)
            self.assertEqual(list(build.iterdir()), [])
            self.assertEqual(log.read_bytes(), b"retain log")
