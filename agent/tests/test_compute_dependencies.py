"""Real smart HTTPS Git and lazy, versioned Runtime mounts."""
import http.server
import hashlib
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from real_agent.dependencies import DependencyCache, check_package_sources, check_remotes, mount_paths, package_directory
from real_agent.environments import Environments
from real_agent.local_runtime import LocalRuntime
from real_agent.worker_execution import WorkerChannel, WorkerExecutor
from real_agent.local_docker import ComputeLimits, DockerAdapter
from tests.gitsupport import git


class GitHTTP(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path.startswith("/software/"):
            self.server.paths.append(self.path)
            self.server.auth.append(self.headers.get("Authorization"))
            data = b"#define MIRROR_VALUE 23\n"
            if self.path.endswith("/redirect"):
                self.send_response(302)
                self.send_header("Location", "/off-source/secret")
            else:
                self.send_response(200)
            length = len(data) + int(self.path.endswith("/short"))
            self.send_header("Content-Length", str(length))
            self.end_headers()
            self.wfile.write(data)
            return
        self.serve_git()

    def do_POST(self):
        self.serve_git()

    def serve_git(self):
        url = urlsplit(self.path)
        self.server.paths.append(url.path)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        env = dict(os.environ, GIT_PROJECT_ROOT=str(self.server.root), GIT_HTTP_EXPORT_ALL="1",
                   PATH_INFO=url.path, QUERY_STRING=url.query, REQUEST_METHOD=self.command,
                   CONTENT_TYPE=self.headers.get("Content-Type", ""), CONTENT_LENGTH=str(len(body)))
        reply = subprocess.check_output(["git", "http-backend"], input=body, env=env)
        head, content = reply.split(b"\r\n\r\n", 1)
        headers = dict(line.decode().split(": ", 1) for line in head.split(b"\r\n"))
        self.send_response(int(headers.get("Status", "200").split()[0]))
        self.send_header("Content-Type", headers["Content-Type"])
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)


class DependenciesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.cache = self.tmp / "cache"
        self.cache.mkdir(mode=0o700)
        cert, key = self.tmp / "tls.crt", self.tmp / "tls.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-days", "1", "-nodes",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), GitHTTP)
        self.addCleanup(server.server_close)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        server.root, server.paths, server.auth = self.tmp, [], []
        self.server = server
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        environment = patch.dict(os.environ, {"GIT_SSL_CAINFO": str(cert), "CURL_CA_BUNDLE": str(cert),
                                             "GIT_CONFIG_GLOBAL": os.devnull,
                                             "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"})
        environment.start()
        self.addCleanup(environment.stop)
        self.url = f"https://127.0.0.1:{server.server_port}"
        _, self.leaf = self.repository("leaf", {"value.hpp": "#define VALUE 42\n"})
        _, self.dep = self.repository("dep", {"include.hpp": '#include "nested/value.hpp"\n',
                                             "CMakeLists.txt": "add_library(numbers INTERFACE)\n"},
                                      {"nested": ("../leaf.git", self.leaf)})
        self.app, base = self.repository("app", {
            "main.cpp": '#include "deps/dep/include.hpp"\nint main(){return VALUE == 42 ? 0 : 1;}\n',
            "CMakeLists.txt": (
                "cmake_minimum_required(VERSION 3.10)\nproject(smoke CXX)\n"
                "execute_process(COMMAND git submodule sync WORKING_DIRECTORY ${CMAKE_SOURCE_DIR} RESULT_VARIABLE rc)\n"
                "if(rc)\n message(FATAL_ERROR sync)\nendif()\n"
                "execute_process(COMMAND git submodule update --init -- deps/dep WORKING_DIRECTORY ${CMAKE_SOURCE_DIR} RESULT_VARIABLE update_rc)\n"
                "message(STATUS \"submodule update rc=${update_rc}\")\n"
                "add_subdirectory(deps/dep)\nadd_executable(smoke main.cpp)\ntarget_link_libraries(smoke numbers)\n"
            )
        }, {"deps/dep": ("../dep.git", self.dep)})
        remotes = {self.url + "/" + name + ".git": self.url + "/" + name + ".git" for name in ("dep", "leaf")}
        baseline = SimpleNamespace(repo=self.app, cache=SimpleNamespace(git="git"),
                                   mr=SimpleNamespace(head_sha=base, project_id=44))
        self.cache_api = DependencyCache(baseline, self.url + "/app.git", remotes, root=self.cache)
        self.stop = threading.Event()

    def repository(self, name, files, modules=None):
        repo = self.tmp / name
        repo.mkdir()
        git("init", "-q", cwd=repo)
        for path, content in files.items():
            (repo / path).write_text(content)
        if modules:
            for path, (url, oid) in modules.items():
                git("config", "-f", ".gitmodules", f"submodule.{path}.path", path, cwd=repo)
                git("config", "-f", ".gitmodules", f"submodule.{path}.url", url, cwd=repo)
                git("update-index", "--add", "--cacheinfo", f"160000,{oid},{path}", cwd=repo)
                (repo / path).mkdir(parents=True)
        git("add", "--", *files, *([".gitmodules"] if modules else []), cwd=repo)
        git("commit", "-qm", "fixture", cwd=repo)
        git("clone", "--bare", str(repo), str(self.tmp / (name + ".git")), cwd=self.tmp)
        return repo, git("rev-parse", "HEAD", cwd=repo).stdout.strip()

    def prepare(self):
        return self.cache_api.prepare(time.monotonic() + 15, self.stop)

    def test_lazy_checkout_once_per_pin_across_notes(self):
        runtime = Mock()
        jobs = self.tmp / "jobs"
        jobs.mkdir()
        for note in (1, 2):
            worker = WorkerExecutor(self.cache_api.baseline, runtime, jobs, Mock(), None,
                                    temporary_only=True, dependencies=self.cache_api)
            worker.key, worker.lease = "44-mr-1", f"note-{note}"
            worker.compute_mode, worker.compute_deadline = "temporary", time.monotonic() + 15
            worker.gitlinks = {"deps/dep": self.dep}
            (jobs / worker.lease).mkdir()
            requests = list(self.server.paths)
            self.assertEqual(worker.channel_request({"kind": "compute", "action": "sessions"}), {"sessions": []})
            self.assertEqual(requests, self.server.paths)
            self.assertFalse(runtime.call.called)
            worker.channel_request({"kind": "compute", "action": "open", "with_dependencies": True})
            self.assertEqual(runtime.call.call_args_list[0].kwargs["action"], "acquire")
            manifest = json.loads((jobs / worker.lease / "compute-dependencies.json").read_text())
            self.assertEqual(manifest["baseline"], self.cache_api.baseline.mr.head_sha)
            mounts = runtime.call.call_args_list[0].kwargs["dependencies"]
            self.assertEqual(set(mounts), {"deps/dep", "deps/dep/nested"})
            self.assertEqual(manifest["submodules"]["deps/dep/nested"]["commit"], self.leaf)
            if note == 1:
                self.assertTrue(self.server.paths)
            else:
                self.assertEqual(requests, self.server.paths)
            runtime.reset_mock()
        self.assertFalse(list((self.app / "deps/dep").iterdir()))
        self.assertFalse(git("status", "--porcelain", cwd=self.app).stdout)

    def test_plain_compute_does_not_fetch_configured_ci_modules(self):
        runtime = Mock()
        worker = WorkerExecutor(self.cache_api.baseline, runtime, self.tmp, Mock(), None,
                                temporary_only=True, dependencies=self.cache_api)
        worker.key, worker.lease = "44-mr-1", "note-1"
        worker.compute_mode, worker.compute_deadline = "temporary", time.monotonic() + 15
        worker.gitlinks = {"deps/dep": self.dep}
        worker.channel_request({"kind": "compute", "action": "open", "argv": ["python3", "-V"]})
        self.assertEqual(self.server.paths, [])
        self.assertNotIn("dependencies", runtime.call.call_args_list[0].kwargs)
        self.assertEqual(runtime.call.call_args.kwargs["argv"], ["python3", "-V"])

    def test_unapproved_nested_url_fails_before_fetch_and_can_retry(self):
        remote = self.cache_api.remotes.pop(self.url + "/leaf.git")
        with self.assertRaisesRegex(ValueError, "not approved"):
            self.prepare()
        self.assertFalse(any(p.startswith("/leaf.git/") for p in self.server.paths))
        self.cache_api.remotes[remote] = remote
        self.assertEqual(len(self.prepare()), 2)
        self.stop.set()
        with self.assertRaisesRegex(ValueError, "interrupted"):
            self.prepare()

    def test_revision_change_only_retrieves_changed_dependency(self):
        before = self.prepare()
        self.server.paths.clear()
        dep = self.tmp / "dep"
        (dep / "new").write_text("new revision")
        git("add", "new", cwd=dep)
        git("commit", "-qm", "advance", cwd=dep)
        git("push", str(self.tmp / "dep.git"), "HEAD", cwd=dep)
        updated = git("rev-parse", "HEAD", cwd=dep).stdout.strip()
        git("update-index", "--cacheinfo", f"160000,{updated},deps/dep", cwd=self.app)
        git("commit", "-qm", "pin update", cwd=self.app)
        self.cache_api.baseline.mr.head_sha = git("rev-parse", "HEAD", cwd=self.app).stdout.strip()
        after = self.prepare()
        self.assertNotEqual(before["deps/dep"]["key"], after["deps/dep"]["key"])
        self.assertEqual(before["deps/dep/nested"], after["deps/dep/nested"])
        self.assertTrue(self.server.paths)
        self.assertTrue(all(path.startswith("/dep.git/") for path in self.server.paths))

    def test_cache_rejects_damaged_identity(self):
        pins = self.prepare()
        record = self.cache / "44" / pins["deps/dep"]["key"] / "manifest.json"
        data = json.loads(record.read_bytes())
        record.write_text(json.dumps({**data, "commit": self.leaf}))
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            self.prepare()

    def test_failed_pin_download_leaves_plain_compute_available(self):
        missing = "a" * 40
        git("update-index", "--cacheinfo", f"160000,{missing},deps/dep", cwd=self.app)
        git("commit", "-qm", "unavailable pin", cwd=self.app)
        self.cache_api.baseline.mr.head_sha = git("rev-parse", "HEAD", cwd=self.app).stdout.strip()
        runtime = Mock()
        job = self.tmp / "tasks" / "note-3"
        job.mkdir(parents=True)
        worker = WorkerExecutor(self.cache_api.baseline, runtime, job.parent, Mock(), None,
                                temporary_only=True, dependencies=self.cache_api)
        worker.key, worker.lease = "44-mr-1", job.name
        worker.compute_mode, worker.compute_deadline = "temporary", time.monotonic() + 15
        worker.gitlinks = {"deps/dep": missing}
        result = worker.channel_request({"kind": "compute", "action": "open", "with_dependencies": True})
        self.assertIn("unavailable", result["error"])
        self.assertTrue(self.server.paths)
        runtime.call.assert_not_called()
        self.assertEqual(list((self.cache / "44").iterdir()), [])
        self.assertEqual(list(job.iterdir()), [])
        worker.channel_request({"kind": "compute", "action": "open"})
        self.assertNotIn("dependencies", runtime.call.call_args_list[0].kwargs)

    def test_preparation_does_not_acquire_and_reopen_preserves_lease_identity(self):
        runtime = Mock()
        runtime.call.return_value = {"status": "running"}
        job = self.tmp / "tasks" / "note-1"
        job.mkdir(parents=True)
        worker = WorkerExecutor(self.cache_api.baseline, runtime, job.parent, Mock(), None,
                                temporary_only=True, dependencies=self.cache_api)
        worker.key, worker.lease = "44-mr-1", job.name
        worker.compute_mode, worker.compute_deadline = "temporary", time.monotonic() + 15
        worker.gitlinks = {"deps/dep": self.dep}
        self.assertEqual(worker.channel_request({"kind": "compute", "action": "prepare"}), {"prepared": 2})
        runtime.call.assert_not_called()
        worker.channel_request({"kind": "compute", "action": "open"})
        worker.channel_request({"kind": "compute", "action": "open", "with_dependencies": True})
        calls = [item.kwargs for item in runtime.call.call_args_list]
        self.assertEqual([item["action"] for item in calls], ["acquire", "open", "reopen", "open"])
        self.assertTrue(all((item["key"], item["lease"]) == (worker.key, worker.lease) for item in calls))
        self.assertEqual(set(calls[2]["dependencies"]), {"deps/dep", "deps/dep/nested"})

    def test_invalid_paths_and_cross_host_mirror(self):
        for path in ("../.git", "lib/.git/config", "/etc", "lib,b"):
            with self.assertRaises(ValueError):
                mount_paths("44", {path: "a" * 64})
        with self.assertRaises(ValueError):
            mount_paths("44", {"lib": "/tmp"})
        with self.assertRaises(ValueError):
            check_remotes({self.url + "/dep.git": "https://wrong.example/x.git"}, self.url + "/app.git")

    def package_cache(self):
        return DependencyCache(self.cache_api.baseline, self.url + "/app.git", self.cache_api.remotes,
                               root=self.cache, package_sources=[self.url + "/software/"])

    def test_agent_fetches_from_project_sources_and_reuses_verified_artifact(self):
        deps = self.package_cache()
        jobs = self.tmp / "jobs"
        (jobs / "note-8").mkdir(parents=True)
        runtime = Mock()
        worker = WorkerExecutor(deps.baseline, runtime, jobs, Mock(), None, temporary_only=True, dependencies=deps)
        worker.key, worker.lease = "44-mr-1", "note-8"
        worker.compute_deadline = time.monotonic() + 15
        def invoke(action, **fields):
            return worker.channel_request({"kind": "compute", "action": action, **fields})
        self.assertEqual(invoke("sources"), {"sources": [self.url + "/software/"]})
        self.assertFalse(self.server.paths)
        self.assertEqual(list(self.cache.iterdir()), [])
        url = self.url + "/software/test-1.hpp"
        result = invoke("fetch", url=url)
        expected = hashlib.sha256(b"#define MIRROR_VALUE 23\n").hexdigest()
        self.assertEqual(result["sha256"], expected)
        self.assertEqual(invoke("fetch", url=url), result)
        self.assertEqual([result], json.loads((jobs / worker.lease / "compute-packages.json").read_text()))
        endpoint = self.tmp / "job.sock"
        with WorkerChannel(endpoint, worker.channel_request, os.getuid()) as channel:
            thread = threading.Thread(target=channel.serve_forever)
            thread.start()
            try:
                cli = subprocess.run([sys.executable, "-B", "-m", "real_agent.compute_terminal",
                                      "fetch", url, "--sha256", expected],
                                     env={**os.environ, "RA_JOB_SOCKET": str(endpoint)},
                                     capture_output=True, text=True, check=True)
                self.assertEqual(cli.stdout.strip(), result["path"])
                self.assertIn(expected, cli.stderr)
            finally:
                channel.shutdown()
                thread.join()
        self.assertEqual(self.server.paths, ["/software/test-1.hpp"])
        self.assertEqual(self.server.auth, [None])
        for forbidden in (self.url + "/software-other/a", self.url + "/software/../private",
                          self.url + "/software/%2e%2e/x", url + "?token=bad", "file:///etc/passwd"):
            self.assertIn("error", invoke("fetch", url=forbidden))
        self.assertEqual(self.server.paths, ["/software/test-1.hpp"])
        self.assertIn("error", invoke("fetch", url=self.url + "/software/redirect"))
        self.assertEqual(self.server.paths[-1], "/software/redirect")
        self.assertIn("error", invoke("fetch", url=url, sha256="a" * 64))
        self.assertIn("error", invoke("fetch", url=self.url + "/software/short"))
        with patch("real_agent.dependencies.available_storage", return_value=1):
            self.assertIn("error", invoke("fetch", url=self.url + "/software/too-large"))
        self.assertEqual(self.server.paths[-1], "/software/too-large")
        self.assertEqual([result], json.loads((jobs / worker.lease / "compute-packages.json").read_text()))
        self.assertFalse(list((self.cache / "44").glob(".download-*")))
        self.assertFalse(list(deps.package_view("44-mr-2").iterdir()))
        revised = DependencyCache(deps.baseline, deps.remote, {}, root=self.cache,
                                  package_sources=[self.url + "/other/"])
        self.assertFalse(list(revised.package_view("44-mr-1").iterdir()))
        self.assertFalse(runtime.call.called)
        for invalid in (["http://host/"], [self.url + "/software"], [self.url + "/software/../"], []):
            with self.assertRaises(ValueError):
                check_package_sources(invalid)

    def test_runtime_recovers_the_recorded_mr_package_mount(self):
        deps = self.package_cache()
        root = self.tmp / "runtime"
        root.mkdir(mode=0o700)
        budget = ComputeLimits(4, 4096, 256)
        docker = Mock(compute_limits=budget)
        docker.create_environment.return_value = "container-id"
        docker.inspect.return_value = {"Running": True}
        runtime = LocalRuntime(root, docker)
        self.addCleanup(runtime.close)
        key = "44-mr-1"
        view = deps.package_view(key)
        view.chmod(0o550)
        expected = {"/ra-packages": str(view)}
        with (patch("real_agent.environments.CONTROL_UID", os.getuid()),
              patch("real_agent.environments.package_directory",
                    side_effect=lambda key, policy: package_directory(key, policy, self.cache)),
              patch.object(Environments, "shared_source", return_value=self.app)):
            envs = Environments(runtime, docker, shared_workspaces=self.tmp, watch=False)
            (envs.directory(key) / "build").mkdir(mode=0o700, parents=True)
            envs.call(key, "note-1", "acquire", package_policy=deps.package_policy, limits={"memory_mib": 3072})
            self.assertEqual(docker.create_environment.call_args.kwargs["dependencies"], expected)
            self.assertEqual(docker.create_environment.call_args.kwargs["limits"], ComputeLimits(budget.cpus, 3072, budget.pids))
            self.assertEqual(envs.load(envs.directory(key))["package_policy"], deps.package_policy)
            docker.reset_mock()
            recovered = Environments(runtime, docker, shared_workspaces=self.tmp, watch=False)
            self.assertEqual(docker.check_environment.call_args.kwargs["dependencies"], expected)
            self.assertEqual(docker.check_environment.call_args.kwargs["limits"], ComputeLimits(budget.cpus, 3072, budget.pids))
            docker.remove_environment.assert_called_once_with("container-id")
            self.assertEqual(recovered.call(key, "note-1", "status")["status"], "destroyed")

    @unittest.skipUnless(os.getenv("RA_TEST_OCI_ROOT"), "rootless local OCI toolchain required")
    def test_real_readonly_nested_mounts_and_incremental_cpp(self):
        store = Path(os.environ["RA_TEST_OCI_ROOT"])
        podman = ["podman", "--root", str(store / "store"), "--runroot", str(store / "run")]
        build = self.tmp / "build"
        build.mkdir()
        pins = self.prepare()
        mounts = mount_paths("44", {path: row["key"] for path, row in pins.items()}, self.cache)
        deps = self.package_cache()
        mounts["/ra-packages"] = str(deps.package_view("44-mr-1"))
        command = [*podman, "run", "-d", "--pull=never", "--network=none", "--read-only",
                   "-e", "HOME=/tmp", "--cap-drop=ALL", "--cpus=1", "--memory=512m", "--pids-limit=64",
                   "-v", "/usr:/usr:ro", "-v", f"{self.app}:/workspace:ro", "-v", f"{build}:/build:rw"]
        # Exercise the Docker adapter's actual mount arguments in the local OCI runtime.
        adapter = DockerAdapter(compute_limits=ComputeLimits(1, 2048, 64))
        with patch.object(adapter, "call") as invoked, patch.object(adapter, "find_environment"):
            adapter.create_environment("sample", "owner", self.app, build, shared=True, dependencies=mounts)
        argv = invoked.call_args.args
        self.assertEqual(argv[argv.index("--tmpfs") + 1], "/tmp:rw,nosuid,nodev,size=2048m")
        self.assertIn("--shm-size=2048m", argv)
        self.assertNotIn("fsize=1073741824:1073741824", argv)
        self.assertNotIn("nofile=1024:1024", argv)
        command.extend(["--tmpfs", argv[argv.index("--tmpfs") + 1], "--shm-size=2048m"])
        binds = [argv[i+1] for i, arg in enumerate(argv) if arg == "--mount"]
        for bind in binds:
            if "dst=/workspace/" in bind or "dst=/ra-packages," in bind:
                command.extend(["--mount", bind])
        if os.getenv("RA_TEST_CMAKE312_BIN"):
            cmake = Path(os.environ["RA_TEST_CMAKE312_BIN"]).parent
            command.extend(["-v", f"{cmake}:/cmake:ro", "-e", "PATH=/cmake/bin:/usr/bin:/bin"])
        command.extend(["-w", "/build", "ra-worker-synthetic:local", "sleep", "120"])
        obj = build / "CMakeFiles/smoke.dir/main.cpp.o"
        for cold in (True, False):
            container = subprocess.check_output(command, text=True).strip()
            try:
                def call(*args):
                    return subprocess.check_output([*podman, *args], text=True, stderr=subprocess.STDOUT)
                with patch.object(adapter, "call", side_effect=call):
                    adapter.prepare_dependency_view(container, mounts)
                if cold:
                    # Publish a missing header after container startup. Compile inside the offline container.
                    package = deps.fetch_package("44-mr-1", self.url + "/software/test-1.hpp", None,
                                                 time.monotonic() + 10, self.stop)
                    (build / "extra.cpp").write_text("int main() { return MIRROR_VALUE == 23 ? 0 : 1; }\n")
                    call("exec", container, "g++", "-include", package["path"], "extra.cpp", "-o", "extra")
                    call("exec", container, "./extra")
                    status = call("exec", container, "git", "-C", "/workspace", "submodule", "status", "--", "deps/dep")
                    self.assertEqual(status.strip(), f"-{self.dep} deps/dep")
                    output = call("exec", container, "cmake", "/workspace")
                    self.assertIn("submodule update rc=128", output)
                    self.assertIn("Read-only file system", output)
                    self.assertIn("Build files have been written", output)
                call("exec", container, "cmake", "--build", ".", "--", "-j1")
                call("exec", container, "./smoke")
                call("exec", container, "sh", "-ec", "! touch /workspace/deps/dep/nested/should-fail")
                call("exec", container, "sh", "-ec", "! touch /ra-packages/should-fail")
                if cold:
                    first_build = obj.stat().st_mtime_ns
                else:
                    self.assertEqual(obj.stat().st_mtime_ns, first_build)
            finally:
                subprocess.run([*podman, "rm", "-f", "--time", "0", container], check=True, capture_output=True)
        self.assertFalse(list((self.app / "deps/dep").iterdir()))
