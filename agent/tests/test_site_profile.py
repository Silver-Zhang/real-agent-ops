"""Exercise configuration consumers with a second site and local TLS fixture."""
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from urllib.parse import urlsplit

from tests.site_fixture import fixture_site, write_profile

from real_agent.site_settings import agent_profile_path, decision_connection, read_profile, render, values

AGENT = Path(__file__).resolve().parents[1]
DEPLOY = AGENT / "deploy"
HOST = "gitlab.second-site.test"
IMAGE = "images.second-site.test/build/base@sha256:" + "2" * 64
EXTRA_IMAGE = "images.second-site.test/build/extra@sha256:" + "3" * 64


class SiteProfileTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="ra-site-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.site = fixture_site()
        self.site.update(hostname="alternate-host", control_url="http://127.0.0.1:18123",
                         listen_host="127.0.0.1")
        self.site["gitlab"].update(url=f"https://{HOST}:18443", proxy_ip="127.0.0.1",
                                  allowed_sources=["198.51.100.0/27"], bot_username="second-site-bot")
        self.site["control"]["http_timeout_seconds"] = 11
        self.site["compute"].update(image=IMAGE, allowed_images=[EXTRA_IMAGE])
        for index, role in enumerate(("control", "worker", "runtime"), start=1):
            self.site["accounts"][role] = {"user": f"alternate_{role}", "group": f"alternate_{role}_group",
                                            "uid": 3400 + index, "gid": 3500 + index}
        self.site["accounts"].update(rpc={"group": "alternate_rpc", "gid": 3510},
                                     workspace={"group": "alternate_workspace", "gid": 3511})
        paths = self.site["paths"]
        for name in paths:
            paths[name] = str(self.root / name)
        paths["runtime_run"] = "/run/ra-alternate-runtime"
        self.profile = self.root / "deployment.toml"
        self.commit = "b" * 40
        self.projects = {"17": {"path": "lab/project", "remote": f"https://{HOST}:18443/lab/project.git"}}
        config = Path(paths["config_dir"])
        config.mkdir()
        (config / "worker.json").write_text(json.dumps({"projects": self.projects}))

    def save(self):
        write_profile(self.profile, self.site)
        self.settings = values(self.site, self.profile, self.commit)
        self.assertEqual(Path(self.settings["RETENTION_SOCKET"]).parent, Path(self.settings["CONTROL_TASK_ROOT"]))
        self.env = {**os.environ, "RA_SITE_PROFILE": str(self.profile), "PYTHONPATH": str(AGENT),
                    "RA_WEBHOOK_SECRET": "fixture", "RA_EXECUTOR": "worker",
                    "RA_GITLAB_BASE_URL": "https://stale.invalid", "RA_BOT_USERNAME": "stale",
                    "RA_ALLOWED_SOURCES": "*", "RA_DB_PATH": "/stale/db", "RA_WORKER_CONFIG": "/stale/worker.json"}

    def unit(self, template):
        return render((DEPLOY / template).read_text(), self.settings)

    def test_managed_agent_replaces_host_models_in_preflight_and_runtime(self):
        self.save()
        agent = copy.deepcopy(self.site["agent"])
        agent["opencode"].update(model="managed-model", credential="managed-model-key")
        agent["jev"] = {"endpoint": "https://decision.fixture.test", "model": "fixture-jev",
                        "credential": "managed-jev-key"}
        models = self.root / "agent.toml"
        write_profile(models, {"agent": agent})
        archive = self.root / "release.tar"
        location = agent_profile_path(self.site["hostname"])
        with tarfile.open(archive, "w") as release:
            release.add(models, arcname=str(Path("agent") / location))

        preflight = read_profile(self.profile, archive=archive)
        self.assertEqual(preflight["agent"], agent)
        self.assertEqual(preflight["paths"], self.site["paths"])
        self.assertEqual(read_profile(self.profile)["agent"], self.site["agent"])
        self.assertEqual(decision_connection(preflight["agent"])[0]["model"], "fixture-jev")
        settings = values(preflight, self.profile, self.commit)
        credentials = Path(self.site["paths"]["config_dir"]) / "credentials"
        self.assertEqual(settings["MODEL_CREDENTIAL"], str(credentials / "managed-model-key"))
        self.assertEqual(settings["DECISION_CREDENTIAL"], str(credentials / "managed-jev-key"))
        other_site = self.root / "other.toml"
        write_profile(other_site, {**self.site, "hostname": "other-host"})
        self.assertEqual(read_profile(other_site, archive=archive)["agent"], self.site["agent"])

        installed = self.root / location
        installed.parent.mkdir(parents=True)
        shutil.copyfile(models, installed)
        write_profile(self.profile, {**self.site, "managed_agent": True})
        self.assertEqual(read_profile(self.profile), preflight)
        installed.unlink()
        with self.assertRaises(FileNotFoundError):
            read_profile(self.profile)

    def test_mcp_loads_a_worker_credential_only_when_enabled(self):
        self.save()
        unit = "worker/real-agent-worker@.service"
        control = "control/real-agent-control.service"
        self.assertNotIn("gitlab-mcp", self.unit(unit))
        self.assertNotIn("real-agent-worker-reply.socket", self.unit(control))
        self.site["gitlab"]["mcp_enabled"] = True
        self.site["resources"]["worker_policy"]["max_workers"] = 2
        self.save()
        rendered = self.unit(unit)
        load = f"LoadCredential=gitlab-mcp-token:{self.settings['CONFIG_DIR']}/credentials/gitlab-mcp-token"
        self.assertIn(load, rendered)
        self.assertIn(load, self.unit("worker/real-agent-worker-reply@.service"))
        self.assertNotIn(load, self.unit(control))
        self.assertNotIn("gitlab-mcp-dry-run-token", rendered)
        self.site["gitlab"]["mcp_dry_run_enabled"] = True
        self.save()
        dry_run_load = f"LoadCredential=gitlab-mcp-dry-run-token:{self.settings['CONFIG_DIR']}/credentials/gitlab-mcp-dry-run-token"
        self.assertIn(dry_run_load, self.unit(unit))
        self.assertNotIn(dry_run_load, self.unit("worker/real-agent-worker-reply@.service"))
        self.assertNotIn(dry_run_load, self.unit(control))
        self.assertIn("Requires=real-agent-worker-reply.socket", self.unit(control))
        relay = self.unit("worker/real-agent-worker-reply.socket")
        self.assertIn(f"ListenStream={self.settings['LAUNCHER_SOCKET']}.reply", relay)
        self.assertIn("SocketGroup=alternate_control_group\nSocketMode=0660", relay)
        self.site["gitlab"]["mcp_enabled"] = False
        with self.assertRaisesRegex(ValueError, "mcp_dry_run_enabled"):
            self.save()
        self.site["gitlab"]["mcp_enabled"] = "true"
        with self.assertRaisesRegex(ValueError, "mcp_enabled"):
            self.save()

    def test_site_config_reaches_units_control_runtime_and_credentials(self):
        self.save()
        active = self.settings["ACTIVE_PROFILE"]
        control = self.unit("control/real-agent-control.service")
        worker = self.unit("worker/real-agent-worker@.service")
        runtime = self.unit("runtime/real-agent-runtime.service")
        launcher = self.unit("worker/real-agent-worker-launch.socket")

        self.assertIn(f"RA_SITE_PROFILE={active}", control)
        self.assertIn(f"TasksMax={self.site['resources']['control']['tasks']}", control)
        self.assertIn(f"RA_SITE_PROFILE={active}", runtime)
        self.assertIn("User=alternate_control\nGroup=alternate_control_group", control)
        self.assertIn("User=alternate_runtime\nGroup=alternate_runtime_group", runtime)
        self.assertIn("User=alternate_worker\nGroup=alternate_worker_group", worker)
        self.assertIn("RA_WORKER_UID=3402\nEnvironment=RA_WORKER_GID=3502", worker)
        self.assertIn(f"RA_GITLAB_BASE_URL=https://{HOST}:18443", worker)
        self.assertNotIn("RA_SITE_PROFILE", worker)
        self.assertIn(f"ListenStream={self.settings['LAUNCHER_SOCKET']}", launcher)
        self.assertIn(f"LoadCredential=model-api-key:{self.settings['CONFIG_DIR']}/credentials/model-api-key", worker)
        self.assertIn(f"LoadCredential=gitlab-ca-bundle:{self.settings['GITLAB_CA']}", worker)
        self.assertIn(f"{self.settings['WORKER_WORKSPACES']}/%I/repo:/workspace", worker)
        self.assertIn(f"BindReadOnlyPaths=/run/user/{self.site['accounts']['runtime']['uid']}/docker.sock", runtime)
        self.assertNotIn("agent-sandbox", control + runtime + worker + launcher)
        self.assertNotIn("fixture.test", control + runtime + worker)
        self.assertNotIn("/srv/ra-fixture/", control + runtime + worker)

        check = """
import json
from unittest.mock import patch
from real_agent.config import Config
from real_agent.local_docker import DockerAdapter, STANDARD_IMAGE
from real_agent.runtime_socket import RUNTIME_SOCKET
from real_agent.worker_execution import SystemWorker
from real_agent.worker_slots import OWNERS
with patch("real_agent.control_worker.trusted_path"):
    config = Config.from_env()
print(json.dumps({
    "gitlab": config.gitlab_base_url, "sources": config.allowed_sources,
    "allowed": config.source_allowed("198.51.100.6"),
    "denied": not config.source_allowed("127.0.0.1"),
    "bot": config.bot_username, "db": config.db_path, "tasks": config.task_root, "listen": config.listen_port,
    "worker_settings": config.worker_config, "image": STANDARD_IMAGE,
    "docker": DockerAdapter().prefix[2],
    "runtime": RUNTIME_SOCKET, "launcher": SystemWorker("/ignored", 3402).activation.path,
    "worker_owner": list(OWNERS["worker"][:2]),
}))
"""
        actual = json.loads(subprocess.check_output([sys.executable, "-c", check], env=self.env))
        self.assertEqual(actual, {
            "gitlab": f"https://{HOST}:18443", "sources": ["198.51.100.0/27"],
            "allowed": True, "denied": True, "bot": "second-site-bot", "listen": 18123,
            "db": self.settings["CONTROL_STATE"] + "/database/agent.sqlite3",
            "tasks": str(Path(self.site["paths"]["control_home"]) / "state/tasks"),
            "worker_settings": self.settings["CONFIG_DIR"] + "/worker.json",
            "image": IMAGE, "docker": "unix://" + self.settings["DOCKER_SOCKET"],
            "runtime": self.settings["RUNTIME_SOCKET"],
            "launcher": self.settings["LAUNCHER_SOCKET"], "worker_owner": [3402, 3502],
        })
        for host, allowed in ((f"{HOST}:18443", True), ("stale.invalid", False)):
            response = subprocess.check_output(
                [str(AGENT / "tools/git-credential-agent"), "get"], text=True,
                input=f"protocol=https\nhost={host}\npath=lab/project.git\n\n",
                env={**self.env, "RA_GITLAB_TOKEN": "fixture"})
            self.assertEqual(response, "username=oauth2\npassword=fixture\n" if allowed else "")

    def test_model_credential_selection_and_legacy_call_limit(self):
        self.site["agent"]["opencode"]["credential"] = "second-provider"
        policy = self.site["resources"]["worker_policy"]
        policy["provider_max_calls"] = 0
        self.save()
        self.assertEqual(self.settings["MODEL_CREDENTIAL"], self.settings["CONFIG_DIR"] + "/credentials/second-provider")
        self.assertNotIn("RESOURCE_WORKER_POLICY_PROVIDER_MAX_CALLS", self.settings)
        policy["provider_max_calls"] = 5
        with self.assertRaisesRegex(ValueError, "provider_max_calls"):
            self.save()

    @unittest.skipUnless(shutil.which("curl") and shutil.which("openssl"), "local TLS tools unavailable")
    def test_job_log_skill_reads_second_site_through_https(self):
        seen = []

        class GitLab(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers["Host"], self.headers["PRIVATE-TOKEN"]))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"alternate-site job trace\n")

            def log_message(self, *_):
                pass

        ca = Path(self.site["paths"]["gitlab_ca"])
        key = self.root / "tls.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", f"/CN={HOST}", "-addext", f"subjectAltName=DNS:{HOST}",
                        "-keyout", key, "-out", ca], check=True, capture_output=True)
        server = ThreadingHTTPServer(("127.0.0.1", 0), GitLab)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(ca, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.site["gitlab"]["url"] = f"https://{HOST}:{server.server_port}"
        self.save()

        credentials = self.root / "credentials"
        credentials.mkdir()
        (credentials / "gitlab-ca-bundle").symlink_to(ca)
        (credentials / "gitlab-api-header").write_text("PRIVATE-TOKEN: fixture-only\n")
        skill = (DEPLOY / "worker/skills/gitlab-job-diagnosis/SKILL.md").read_text()
        command = skill.split("```sh\n", 1)[1].split("```", 1)[0]
        command = command.replace("curl -q", f"curl -q --resolve {HOST}:{server.server_port}:127.0.0.1")
        command = command.replace("PROJECT_ID", "17").replace("JOB_ID", "23")
        worker = self.unit("worker/real-agent-worker@.service")
        gitlab_env = dict(line.removeprefix("Environment=").split("=", 1) for line in worker.splitlines()
                          if line.startswith("Environment=RA_GITLAB_"))
        self.assertEqual(gitlab_env["RA_GITLAB_HTTP_TIMEOUT"], "11")
        url = gitlab_env["RA_GITLAB_BASE_URL"]
        result = subprocess.check_output(
            ["/bin/sh", "-ec", command], text=True, timeout=5,
            env={**self.env, "no_proxy": "*", "NO_PROXY": "*",
                 **gitlab_env, "CREDENTIALS_DIRECTORY": str(credentials)})
        self.assertEqual(result, "alternate-site job trace\n")
        self.assertEqual(seen, [("/api/v4/projects/17/jobs/23/trace",
                                 urlsplit(url).netloc, "fixture-only")])

    def test_mock_control_and_worker_use_site_defaults_and_accept_overrides(self):
        self.site["mock"].update(listen_host="127.0.0.2", listen_port=15001,
                                           max_attempts=7, executor_timeout_seconds=205)
        self.site["control"].update(poll_seconds=2.5, http_timeout_seconds=17,
                                    max_body_bytes=20000, log_level="DEBUG")
        self.save()
        check = """
from real_agent.config import Config
from real_agent.worker import Worker
from real_agent.deployment import SETTINGS

env = {"RA_WEBHOOK_SECRET": "fixture"}
config = Config.from_env(env)
assert config.db_path == SETTINGS["LEGACY_MOCK_DB"]
assert (config.listen_host, config.listen_port, config.max_attempts,
        config.executor_timeout_seconds) == ("127.0.0.2", 15001, 7, 205)
assert (config.poll_interval, config.http_timeout, config.max_body_bytes, config.log_level) == (2.5, 17, 20000, "DEBUG")
worker = Worker(store=None, executor=None, gitlab=None)
assert (worker.poll_interval, worker.max_attempts, worker.timeout_seconds) == (2.5, 7, 205)
overrides = Config.from_env(dict(env, RA_LISTEN_HOST="127.0.0.3", RA_LISTEN_PORT="18005",
                                 RA_MAX_ATTEMPTS="2", RA_EXECUTOR_TIMEOUT="15", RA_POLL_INTERVAL="0.5"))
assert (overrides.listen_host, overrides.listen_port, overrides.max_attempts,
        overrides.executor_timeout_seconds, overrides.poll_interval) == ("127.0.0.3", 18005, 2, 15, 0.5)
"""
        subprocess.run([sys.executable, "-c", check], env=self.env, check=True)

    def test_runtime_consumes_alternate_container_and_service_budgets(self):
        self.site["resources"]["compute"].update(cpus=3, memory_mib=3072, pids=80,
                                                 max_environments=2, max_lease_seconds=123)
        self.site["resources"]["runtime"].update(cpu_percent=60, memory_mib=768, tasks=72,
                                                  rpc_timeout_seconds=24, max_connections=3)
        self.site["resources"]["worker"]["retained_log_mib"] = 2
        self.site["resources"]["storage"]["max_entries"] = 111
        self.save()
        runtime_unit = self.unit("runtime/real-agent-runtime.service")
        for directive in ("CPUQuota=60%", "MemoryMax=768M", "TasksMax=72"):
            self.assertIn(directive, runtime_unit)
        # Use the service entry point. Substitute only the host identity, state owner
        # and listening sockets; the real adapter and storage policy consume the profile.
        check = """
import struct
import sys
from unittest.mock import patch
from real_agent import runtime_socket as runtime
from real_agent.worker_execution import WORKER_LOG_LIMIT
expected_image = sys.argv[1]
assert WORKER_LOG_LIMIT == 2 * 1024**2
with (patch.object(runtime.socket, "socket") as connect,
      patch.object(runtime, "send"), patch.object(runtime, "receive", return_value={"result": True})):
    client = runtime.RuntimeClient("/unused", expected_uid=123)
    connection = connect.return_value.__enter__.return_value
    connection.getsockopt.return_value = struct.pack("3i", 1, 123, 123)
    for operation, expected in (("environment", 24), ("retention", 24)):
        assert client.call(operation)
        connection.settimeout.assert_called_with(expected)
with (patch("sys.argv", ["runtime"]),
      patch.object(runtime.os, "getuid", return_value=3403),
      patch.object(runtime.os, "getgid", return_value=3503),
      patch.object(runtime, "control_uid", return_value=3401),
      patch.object(runtime, "LocalRuntime") as manager,
      patch.object(runtime, "WatchedFileHandler"), patch.object(runtime.logging, "basicConfig"),
      patch("real_agent.environments.Environments") as environments,
      patch.object(runtime, "prepare_control_endpoint"), patch.object(runtime, "RuntimeServer")):
    runtime.main()
    limits = manager.call_args.args[1].compute_limits
    assert (limits.cpus, limits.memory_mib, limits.pids) == (3, 3072, 80)
    assert manager.call_args.kwargs["storage_policy"].max_entries == 111
    assert environments.call_args.kwargs["max_environments"] == 2
    assert environments.call_args.kwargs["max_lease_seconds"] == 123
    assert environments.call_args.kwargs["allowed_images"] == [expected_image]
"""
        subprocess.run([sys.executable, "-c", check, EXTRA_IMAGE], env=self.env, check=True)

    def test_shared_runtime_uses_site_lease_for_omitted_seconds(self):
        check = """
from pathlib import Path
import os, sys, threading
from unittest.mock import patch
from real_agent.environments import Environments
from real_agent.local_runtime import LocalRuntime, RuntimeRejected
from real_agent.runtime_socket import RuntimeClient, RuntimeServer
from tests.test_compute_environments import FakeEnvironment

root = Path.cwd()
limit = int(sys.argv[1])
clock = [1000]
docker = FakeEnvironment()
runtime = LocalRuntime(root / "state", docker)
envs = Environments(runtime, docker, shared_workspaces=root, data_root=root / "mrs",
                    clock=lambda: clock[0], watch=False)
runtime.environments = envs
assert envs.max_lease_seconds == limit
with RuntimeServer(root / "runtime.sock", runtime, allowed_uids=(os.getuid(),)) as server:
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
    thread.start()
    client = RuntimeClient(server.server_address, expected_uid=os.getuid())
    try:
        with patch.object(envs, "shared_source", return_value=root):
            for i, params in enumerate(({}, {"seconds": 0}, {"seconds": 5}, {"seconds": limit + 1}), 1):
                key = f"17-mr-{i}"
                (root / "mrs" / "17" / f"mr-{i}" / "build").mkdir(mode=0o700, parents=True)
                def call(action, **fields):
                    return client.call("environment", key=key, lease=f"note-{i}", action=action, **fields)
                seconds = params.get("seconds", limit)
                if limit and (seconds == 0 or seconds > limit):
                    try:
                        call("acquire", **params)
                    except RuntimeRejected:
                        continue
                    raise AssertionError("Runtime accepted a lease outside the site limit")
                start = clock[0]
                call("acquire", **params)
                assert call("status")["deadline"] == (start + seconds if seconds else 0)
                clock[0] += seconds if seconds else 86400
                envs.reap()
                assert call("status")["lease"] == (None if seconds else f"note-{i}")
                if not seconds:
                    call("release")
    finally:
        server.shutdown()
        thread.join()
        envs.close()
        runtime.close()
"""
        for limit in (0, 123):
            with self.subTest(max_lease_seconds=limit):
                self.site["resources"]["compute"]["max_lease_seconds"] = limit
                self.save()
                scratch = self.root / str(limit)
                scratch.mkdir(mode=0o700)
                subprocess.run([sys.executable, "-B", "-c", check, str(limit)], cwd=scratch,
                               env=self.env, check=True, timeout=15)

    def test_control_starts_and_stops_the_retention_socket_from_the_profile(self):
        self.save()
        check = """
import os
import socket
from pathlib import Path
from unittest.mock import patch
from real_agent import retention
from real_agent.store import Store
endpoint = Path(retention.CONTROL_STATE) / "tasks/retention.sock"
endpoint.parent.mkdir(mode=0o700, parents=True)
with socket.socket(socket.AF_UNIX) as stale:
    stale.bind(str(endpoint))
service = retention.Retention(Store(str(endpoint.parent / "test.sqlite3")), None, None, None)
with patch.object(retention, "control_uid", return_value=os.getuid()):
    stop = retention.serve(service)
try:
    assert endpoint.is_socket()
finally:
    stop()
assert not endpoint.exists()
"""
        subprocess.run([sys.executable, "-c", check], env=self.env, check=True, timeout=5)

    def test_invalid_site_fails_before_rendering(self):
        for section, key, wrong in (("paths", "worker_home", "/srv/../unrelated"),
                                    ("compute", "image", "images.test/build:latest"),
                                    ("gitlab", "allowed_sources", ["*"]),
                                    ("gitlab", "allowed_sources", [42]),
                                    ("gitlab", "allowed_sources", ["198.51.100.1/24"]),
                                    ("paths", "release_home", "/home/agent/releases"),
                                    ("paths", "legacy_broker_socket", "/run/retired.sock"),
                                    ("gitlab", "url", f"https://{HOST}/unexpected")):
            bad = copy.deepcopy(self.site)
            bad[section][key] = wrong
            with self.subTest(key=key), self.assertRaises(ValueError):
                values(bad, self.profile, self.commit)

    def test_git_timeouts_and_free_space_reserve_use_second_site(self):
        self.site["resources"]["git"].update(cache_command_seconds=13, workspace_command_seconds=31)
        self.site["resources"]["storage"]["task_start_reserve_mib"] = 2
        self.save()
        check = """
from pathlib import Path
from unittest.mock import Mock, patch
from real_agent import broker, evidence
from real_agent.workspace import GitRepositoryCache, WorkspaceManager

root = Path.cwd()
for cache, expected in (
    (GitRepositoryCache(root / 'bare'), 13),
    (WorkspaceManager(None, repo_cache_root=root / 'repos', workspace_root=root / 'workspaces'), 31),
):
    with patch('real_agent.workspace.subprocess.run') as run:
        run.return_value.returncode = 0
        cache._git(['status'], cwd=root)
        assert run.call_args.kwargs['timeout'] == expected
assert broker.TASK_START_RESERVE_BYTES == 2 * 1024**2
"""
        subprocess.run([sys.executable, "-B", "-c", check], cwd=self.root, env=self.env, check=True)

    def test_enrollment_owner_reads_public_release_snapshot(self):
        release = self.root / "release"
        (release / "tools").mkdir(parents=True)
        (release / "real_agent").mkdir()
        shutil.copyfile(AGENT / "tools/prepare.sh", release / "tools/prepare.sh")
        shutil.copyfile(AGENT / "real_agent/site_settings.py", release / "real_agent/site_settings.py")
        (release / "RELEASE_COMMIT").write_text(self.commit + "\n")
        uid, gid = (os.getuid(), os.getgid()) if os.getuid() else (2401, 2501)
        self.site["accounts"]["control"].update(uid=uid, gid=gid)
        snapshot = release / "deployment.toml"
        write_profile(snapshot, self.site)
        for path in release.rglob("*"):
            path.chmod(0o555 if path.is_dir() else 0o444)
        release.chmod(0o755)
        bootstrap = self.root / "private-bootstrap.toml"
        bootstrap.touch(mode=0)
        home = Path(self.site["paths"]["control_home"])
        home.mkdir(mode=0o700)
        prefix = []
        if os.getuid() == 0:
            self.root.chmod(0o755)
            os.chown(home, uid, gid)
            prefix = ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups"]
        subprocess.run([*prefix, "bash", str(release / "tools/prepare.sh"), "enroll-owner", "control", "37"],
                       env={**os.environ, "RA_SITE_PROFILE": str(bootstrap)}, check=True)
        self.assertEqual((home / "state/channels/37").stat().st_uid, uid)
        self.assertEqual(bootstrap.stat().st_mode & 0o777, 0)
