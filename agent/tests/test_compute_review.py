"""S4.4 independent-review regressions. No server/Docker daemon access."""
import shlex
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from real_agent.deployment import RUNTIME_UID, RUNTIME_GID
from real_agent.local_docker import DockerAdapter, DockerError
from real_agent.local_runtime import RuntimeRejected
from real_agent.runtime_socket import main

ROOT = Path(__file__).resolve().parents[2]


def build_command(source="/src", build="/build"):
    """CMake/CTest 3.12.4 compatible; parameters also permit local regression."""
    return ["/bin/sh", "-c",
            f"cd {shlex.quote(build)} && cmake {shlex.quote(source)} && "
            "cmake --build . --parallel 1 && ctest --output-on-failure && "
            "stat -c '%Y' smoke"]


def write_source(origin):
    (origin / "main.c").write_text('int main(void) { return 0; }\n')
    (origin / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\nproject(smoke C)\n"
        "add_executable(smoke main.c)\nenable_testing()\nadd_test(NAME smoke COMMAND smoke)\n")


class CompatibilityTests(unittest.TestCase):
    def test_manual_command_uses_only_3124_arguments(self):
        command = build_command()[2]
        self.assertIn("cd /build && cmake /src", command)
        self.assertIn("cmake --build . --parallel 1", command)
        self.assertIn("ctest --output-on-failure", command)
        for unsupported in ("--test-dir", " -S ", " -B ", "--preset", "--parallel="):
            self.assertNotIn(unsupported, command)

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
            write_source(source)
            command = build_command(str(source), str(build))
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


    def test_deployment_bash_examples_parse_without_execution(self):
        guide = (ROOT / "docs/deployment.md").read_text()
        blocks = re.findall(r"```bash\n(.*?)```", guide, flags=re.S)
        self.assertTrue(blocks)
        result = subprocess.run(["/bin/bash", "-n"], input="\n".join(blocks),
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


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

    def test_retired_peer_override_is_rejected_before_startup(self):
        result = subprocess.run([sys.executable, "-B", "-m", "real_agent.runtime_socket", "--exec-uid", "123"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn("unrecognized arguments", result.stderr)

    def test_failed_socket_start_releases_runtime_owner(self):
        with mock.patch("sys.argv", ["runtime"]), mock.patch("real_agent.runtime_socket.os.getuid", return_value=RUNTIME_UID), \
                mock.patch("real_agent.runtime_socket.os.getgid", return_value=RUNTIME_GID), \
                mock.patch("real_agent.runtime_socket.LocalRuntime") as runtime, \
                mock.patch("real_agent.runtime_socket.control_uid", return_value=os.getuid()), \
                mock.patch("real_agent.runtime_socket.logging.basicConfig"), \
                mock.patch("real_agent.runtime_socket.WatchedFileHandler"), \
                mock.patch("real_agent.environments.Environments"), \
                mock.patch("real_agent.runtime_socket.prepare_control_endpoint"), \
                mock.patch("real_agent.runtime_socket.RuntimeServer", side_effect=PermissionError("SECRET_SENTINEL")):
            with self.assertRaises(RuntimeRejected) as error:
                main()
        runtime.return_value.close.assert_called_once()
        self.assertNotIn("SECRET_SENTINEL", str(error.exception))


class AdapterTests(unittest.TestCase):
    def test_control_process_os_error_is_sanitized(self):
        with mock.patch("real_agent.local_docker.subprocess.run", side_effect=PermissionError(13, "SECRET_SENTINEL")):
            with self.assertRaises(DockerError) as error:
                DockerAdapter().call("inspect", "unused")
        self.assertEqual(error.exception.diagnostic["errno"], 13)
        self.assertNotIn("SENTINEL", str(error.exception))
