"""S4.4 independent-review regressions. No server/Docker daemon access."""
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from real_agent.local_docker import DockerAdapter, DockerError
from real_agent.local_runtime import LocalRuntime, RuntimeRejected
from real_agent.runtime_socket import main
from tests.test_local_runtime import ComputeTestCase

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("compute_smoke", ROOT / "agent/tools/local_compute_smoke.py")
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)


class CompatibilityTests(unittest.TestCase):
    def test_manual_command_uses_only_3124_arguments(self):
        command = smoke.build_command()[2]
        self.assertIn("cd /build && cmake /src", command)
        self.assertIn("cmake --build . --parallel 1", command)
        self.assertIn("ctest --output-on-failure", command)
        for unsupported in ("--test-dir", " -S ", " -B ", "--preset", "--parallel="):
            self.assertNotIn(unsupported, command)
        for filename in ("docs/real-agent-local-runtime.md", "runbooks/agent-server29-local-runtime.md"):
            self.assertNotIn('"-S", "/src"', (ROOT / filename).read_text())

    @unittest.skipUnless(os.environ.get("RA_TEST_CMAKE312_BIN"), "set RA_TEST_CMAKE312_BIN to verified official 3.12.4 binaries")
    def test_real_cmake_ctest_3124_build_incremental_and_failure(self):
        bindir = Path(os.environ["RA_TEST_CMAKE312_BIN"])
        for binary in ("cmake", "ctest"):
            version = subprocess.check_output([str(bindir / binary), "--version"], text=True)
            self.assertIn("version 3.12.4", version)
        with tempfile.TemporaryDirectory(prefix="s44-compat-") as directory:
            source, build = Path(directory) / "source space", Path(directory) / "build space"
            source.mkdir()
            build.mkdir()
            smoke.write_source(source)
            command = smoke.build_command(str(source), str(build))
            env = {**os.environ, "PATH": str(bindir) + os.pathsep + os.environ["PATH"]}
            first = subprocess.run(command, env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            self.assertIn("100% tests passed", first.stdout)
            before = (build / "smoke").stat().st_mtime_ns
            again = subprocess.run(command, env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
            self.assertEqual((build / "smoke").stat().st_mtime_ns, before)
            (source / "main.c").write_text("invalid C fixture;\n")
            failed = subprocess.run(command, env=env, text=True, capture_output=True, timeout=30)
            self.assertNotEqual(failed.returncode, 0)

    def test_release_template_is_fixed_readonly_data_path(self):
        template = (ROOT / "agent/tests/fixtures/legacy-deploy/real-agent-compute.service.example").read_text()
        guide = (ROOT / "runbooks/agent-stage45.md").read_text()
        release = "/data/real-agent-compute/releases/s4.5-r2"
        self.assertIn("WorkingDirectory=" + release, template)
        self.assertIn("Environment=PYTHONPATH=" + release, template)
        self.assertIn("ReadOnlyPaths=" + release, template)
        self.assertIn("/usr/bin/python3 -B -s -P -m", template)
        self.assertIn("StandardError=append:/data/real-agent-runtime/compute/service.log", template)
        self.assertNotIn(release, template.split("ReadWritePaths=")[1].splitlines()[0])
        self.assertNotIn("/opt/real-agent-compute", guide + template)
        for required in ("root:root 0555", "root:root 0444", "RELEASE_COMMIT", "namei -l", "祖先"):
            self.assertIn(required, guide)

    def test_manual_bash_examples_parse_without_execution(self):
        guide = (ROOT / "runbooks/agent-server29-local-runtime.md").read_text()
        blocks = re.findall(r"```bash\n(.*?)```", guide, flags=re.S)
        self.assertTrue(blocks)
        result = subprocess.run(["/bin/bash", "-n"], input="\n".join(blocks),
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


class FailureTests(ComputeTestCase):
    def test_each_execution_failure_cleans_and_retains_safe_diagnostics(self):
        self.runtime.log_seconds = 0.001
        for phase in ("create", "start", "inspect", "logs"):
            with self.subTest(phase=phase):
                original = getattr(self.docker, phase)
                self.docker.running = phase != "create"
                def fail(*args):
                    if phase == "create":
                        original(*args)  # partial create must still be removed
                    raise DockerError("SOURCE_SENTINEL credential=SECRET_SENTINEL", operation=phase,
                                      kind="exit_nonzero", returncode=125)
                with mock.patch.object(self.docker, phase, side_effect=fail):
                    result = self.runtime.submit(self.request("failure-" + phase))
                self.assertEqual(result["status"], "failed")
                self.assertFalse(self.docker.jobs)
                diagnostic = next(d for d in result["diagnostics"] if d["phase"] == phase)
                self.assertEqual(diagnostic["returncode"], 125)
                self.assertNotIn("SENTINEL", json.dumps(result))
                self.docker.running, self.docker.exit_code = False, 0
                self.assertEqual(self.runtime.submit(self.request("after-" + phase))["status"], "succeeded")

    def test_timeout_and_cancel_with_residue_block_admission(self):
        self.docker.fail_remove = True
        self.docker.running = True
        result = self.runtime.submit(self.request(timeout_seconds=0.025))
        self.assertEqual(result["status"], "cleanup_blocked")
        self.assertEqual(result["execution_status"], "timed_out")
        with self.assertRaises(RuntimeRejected):
            self.runtime.submit(self.request("blocked"))
        self.docker.fail_remove = False
        self.runtime.close()
        self.runtime = LocalRuntime(self.tmp / "runtime", self.docker, poll_seconds=0.005)
        self.docker.fail_remove = True
        thread, output = self.start_job(self.request("cancel-with-residue"))
        self.runtime.cancel("cancel-with-residue")
        thread.join(5)
        self.assertEqual(output[0]["status"], "cleanup_blocked")
        self.assertEqual(output[0]["execution_status"], "canceled")
        with self.assertRaises(RuntimeRejected):
            self.runtime.submit(self.request("still-blocked"))

    def test_stop_failure_still_attempts_verified_remove(self):
        self.docker.running = True
        with mock.patch.object(self.docker, "stop", side_effect=RuntimeError("SECRET_SENTINEL")):
            result = self.runtime.submit(self.request(timeout_seconds=0.025))
        self.assertEqual(result["status"], "timed_out")
        self.assertIn("stop", [d["phase"] for d in result["diagnostics"]])
        self.assertNotIn("SECRET_SENTINEL", json.dumps(result))
        self.assertFalse(self.docker.jobs)

    def test_failed_final_log_fetch_is_not_success_and_does_not_skip_remove(self):
        with mock.patch.object(self.docker, "logs", side_effect=PermissionError("SECRET_SENTINEL")):
            result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["diagnostics"][0]["phase"], "final_logs")
        self.assertFalse(self.docker.jobs)
        self.assertNotIn("SECRET_SENTINEL", json.dumps(result))

    def test_cancel_race_with_exited_container_keeps_exit_code(self):
        def exited(_):
            self.runtime.cancel_event.set()
            return {"Running": False, "ExitCode": 7}
        with mock.patch.object(self.docker, "inspect", side_effect=exited):
            result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "canceled")
        self.assertEqual(result["exit_code"], 7)
        self.assertFalse(self.docker.jobs)

    def test_dead_or_daemon_error_state_is_never_success(self):
        for index, bad in enumerate(({"Dead": True}, {"Error": "SOURCE_SENTINEL SECRET_SENTINEL"}, {"Status": "created"})):
            with mock.patch.object(self.docker, "inspect", return_value={"Running": False, "ExitCode": 0, **bad}):
                result = self.runtime.submit(self.request("bad-state-" + str(index)))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["diagnostics"][0]["kind"], "container_state_error")
            self.assertNotIn("SENTINEL", json.dumps(result))
            self.assertFalse(self.docker.jobs)

    def test_log_failure_preserves_previously_saved_tail(self):
        self.docker.running = True
        self.runtime.log_seconds = 0.001
        with mock.patch.object(self.docker, "logs", side_effect=[(b"prior tail", b""),
                                                               DockerError("fixture"), DockerError("fixture")]):
            result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.runtime.logs("run-1")["data"], "prior tail")
        self.assertFalse(self.docker.jobs)

    def test_default_poll_cadence_and_no_duplicate_log_fsync(self):
        self.runtime.close()
        self.runtime = LocalRuntime(self.tmp / "default-runtime", self.docker)
        request = self.request(timeout_seconds=30)
        class Clock:
            now = 0.0
            def clear(self): pass
            def is_set(self): return False
            def wait(self, duration): self.now += duration
        clock = Clock()
        self.runtime.cancel_event = clock
        inspect_count = []
        def inspect(_):
            inspect_count.append(clock.now)
            return {"Running": clock.now < 12, "ExitCode": 0}
        with mock.patch("real_agent.local_runtime.time.monotonic", side_effect=lambda: clock.now), \
                mock.patch.object(self.docker, "inspect", side_effect=inspect), \
                mock.patch.object(self.docker, "logs", wraps=self.docker.logs) as logs:
            result = self.runtime.submit(request)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(inspect_count, list(range(13)))
        self.assertEqual(logs.call_count, 3, "logs at 5s, 10s and final only")
        with mock.patch("real_agent.local_runtime.os.fsync") as fsync:
            self.runtime._store_logs(self.runtime._directory("run-1"), self.docker.logs("unused"))
        fsync.assert_not_called()


class StartupTests(unittest.TestCase):
    def setUp(self):
        previous = os.umask(0o077)
        os.umask(previous)
        self.addCleanup(os.umask, previous)

    def test_cli_rejects_wrong_runtime_uid_before_opening_state(self):
        with mock.patch("sys.argv", ["runtime"]), mock.patch("real_agent.runtime_socket.os.getuid", return_value=0), \
                mock.patch("real_agent.runtime_socket.LocalRuntime") as runtime:
            with self.assertRaises(RuntimeRejected):
                main()
        runtime.assert_not_called()

    def test_failed_socket_start_releases_runtime_owner(self):
        with mock.patch("sys.argv", ["runtime"]), mock.patch("real_agent.runtime_socket.os.getuid", return_value=994), \
                mock.patch("real_agent.runtime_socket.LocalRuntime") as runtime, \
                mock.patch("real_agent.runtime_socket.RuntimeServer", side_effect=PermissionError("SECRET_SENTINEL")):
            with self.assertRaises(RuntimeRejected) as error:
                main()
        runtime.return_value.close.assert_called_once()
        self.assertNotIn("SECRET_SENTINEL", str(error.exception))


# A real child-process CLI shim exercises DockerAdapter subprocess/JSON/error
# paths. It never opens a Docker socket or starts a workload on the host.
DOCKER_SHIM = '''#!/usr/bin/python3
import json, os, sys, time
from pathlib import Path
root = Path(os.environ["HOME"])
args = sys.argv[5:]
operation = args[0]
mode = (root / "mode").read_text()
job = root / "container.json"
with (root / "calls").open("a") as stream:
    stream.write(operation + "\\n")
def fail():
    sys.stderr.write("permission denied: /private/SOURCE_SENTINEL credential=SECRET_SENTINEL")
    sys.exit(125)
if operation == "create":
    def value(flag): return args[args.index(flag)+1]
    config = {"NanoCpus": round(float(value("--cpus"))*1000000000),
              "Memory": int(value("--memory")[:-1])*1048576,
              "MemorySwap": int(value("--memory-swap")[:-1])*1048576,
              "PidsLimit": int(value("--pids-limit")), "NetworkMode": "none", "ReadonlyRootfs": True}
    job.write_text(json.dumps({"name": value("--name"), "config": config, "running": False}))
    if mode == "create_fail": fail()
    print("synthetic-container-id")
elif operation == "start":
    data = json.loads(job.read_text()); data["running"] = True; job.write_text(json.dumps(data))
    if mode == "start_fail": fail()
    if mode == "start_timeout": time.sleep(0.5)
elif operation == "inspect":
    data = json.loads(job.read_text())
    if "HostConfig" in args[2]: print(json.dumps(data["config"]))
    else:
        if mode == "inspect_fail": fail()
        if mode == "inspect_bad_json": print("invalid JSON"); sys.exit(0)
        print(json.dumps({"Running": data["running"] if mode == "start_timeout" else False,
                          "ExitCode": 0, "OOMKilled": False}))
elif operation == "kill":
    data = json.loads(job.read_text()); data["running"] = False; job.write_text(json.dumps(data))
elif operation == "logs":
    if mode == "logs_fail": fail()
    print("synthetic container tail")
elif operation == "ps":
    if mode == "ps_fail": fail()
    if job.exists(): print(json.loads(job.read_text())["name"])
elif operation == "rm":
    if mode != "rm_residue": job.unlink(missing_ok=True)
else: fail()
'''


class DockerCLIFailureTests(ComputeTestCase):
    def setUp(self):
        super().setUp()
        self.cli_root = self.tmp / "cli"
        self.cli_root.mkdir()
        shim = self.cli_root / "docker"
        shim.write_text(DOCKER_SHIM)
        shim.chmod(0o755)
        self.adapter = DockerAdapter(docker=str(shim), home=str(self.cli_root))
        # cgroup/image preflight has its own tests; no real daemon access here.
        self.adapter.preflight = lambda _: None
        self.runtime.docker = self.adapter

    def mode(self, mode):
        (self.cli_root / "mode").write_text(mode)

    def test_real_cli_each_stage_failure_removes_partial_container(self):
        for phase in ("create", "start", "inspect", "logs"):
            with self.subTest(phase=phase):
                self.mode(phase + "_fail")
                result = self.runtime.submit(self.request("cli-" + phase))
                self.assertEqual(result["status"], "failed")
                self.assertFalse((self.cli_root / "container.json").exists())
                self.assertNotIn("SENTINEL", json.dumps(result))
                detail = next(d for d in result["diagnostics"] if d.get("operation") == phase)
                self.assertEqual(detail["returncode"], 125)
                self.assertEqual(detail["kind"], "permission_denied")
                self.assertNotIn("SENTINEL", self.runtime.logs("cli-" + phase, stream="stderr")["data"])

    def test_real_cli_start_timeout_still_removes_started_container(self):
        self.mode("start_timeout")
        original = self.adapter.call
        def call(*args, **kwargs):
            return original(*args, timeout=0.05 if args[0] == "start" else 15)
        self.adapter.call = call
        result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["diagnostics"][0]["kind"], "timeout")
        self.assertEqual(result["diagnostics"][0]["phase"], "start")
        self.assertFalse((self.cli_root / "container.json").exists())

    def test_real_cli_malformed_inspect_json_does_not_skip_remove(self):
        self.mode("inspect_bad_json")
        result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["diagnostics"][0]["exception"], "JSONDecodeError")
        self.assertFalse((self.cli_root / "container.json").exists())

    def test_real_cli_false_success_remove_blocks_new_jobs(self):
        self.mode("rm_residue")
        result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "cleanup_blocked")
        self.assertEqual(result["diagnostics"][-1]["kind"], "residue_detected")
        with self.assertRaises(RuntimeRejected):
            self.runtime.submit(self.request("blocked"))
        self.assertTrue((self.cli_root / "container.json").exists())

    def test_real_cli_ps_permission_failure_is_not_container_absence(self):
        self.mode("ps_fail")
        result = self.runtime.submit(self.request())
        self.assertEqual(result["status"], "cleanup_blocked")
        self.assertEqual(result["diagnostics"][-1]["kind"], "permission_denied")
        with self.assertRaises(RuntimeRejected):
            self.runtime.submit(self.request("blocked"))
        self.assertNotIn("SENTINEL", json.dumps(result))

    def test_control_process_os_error_is_sanitized(self):
        with mock.patch("real_agent.local_docker.subprocess.run", side_effect=PermissionError(13, "SECRET_SENTINEL")):
            with self.assertRaises(DockerError) as error:
                self.adapter.call("inspect", "unused")
        self.assertEqual(error.exception.diagnostic["errno"], 13)
        self.assertNotIn("SENTINEL", str(error.exception))
