"""Isolated filesystem and SQLite tests for release transactions."""
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

AGENT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("deploy_agent", AGENT / "tools/deploy_agent.py")
deploy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deploy)
SITE_EXAMPLE = json.loads((AGENT / "deploy/control/sites/server29/deployment.json").read_text())


class FakeDeployment(deploy.Deployment):
    def __init__(self, location):
        super().__init__({**SITE_EXAMPLE, "site": "test-lab", "health_url": "http://localhost:18080/healthz"})
        self.releases = location / "releases"
        self.systemd = location / "systemd"
        self.config = location / "config"
        self.state = location / "deployment"
        self.database = location / "tasks.sqlite"
        self.runtime_environments = location / "runtime"
        self.online = set()
        self.actions = []
        self.unhealthy = None

    def current(self):
        working = self.systemd.joinpath(deploy.CONTROL).read_text().splitlines()[0]
        return Path(working.removeprefix("WorkingDirectory="))

    def ctl(self, action, *args):
        self.actions.append((action, *args))
        if action == "show" and args[:2] == ("-p", "LoadState"):
            return "loaded" if (self.systemd / args[-1]).exists() else "not-found"
        if action == "list-units":
            return ""
        if action == "stop":
            self.online.difference_update(args)
        if action == "start":
            self.online.update(args)
            if deploy.CONTROL in args:
                self.online.update((deploy.RUNTIME, deploy.LAUNCH))
        return ""

    def active(self, unit):
        return unit in self.online

    def start(self, release, timer_active, receipts):
        if release == self.unhealthy:
            raise deploy.DeploymentError("synthetic health failure")
        return super().start(release, timer_active, receipts)


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.host = FakeDeployment(self.root)
        self.old = self.host.releases / ("1" * 40)
        self.new = self.host.releases / ("2" * 40)
        self.host.config.mkdir()
        self.previous_policy = {
            "max_workers": 2,
            "compute": {"cpus": 2, "memory_mib": 2048, "pids": 128, "preserved": 9},
            "backends": {"opencode": {
                "binary": str(self.old / "worker-root/opt/real-agent/opencode"),
                "provider": {"max_calls": 32, "timeout": 30, "model": "mock"},
            }},
            "projects": {"496": {"path": "test/project"}},
        }
        self.host.worker_settings.write_text(json.dumps(self.previous_policy))
        with sqlite3.connect(self.host.database) as db:
            db.executescript("""CREATE TABLE tasks (note_id INTEGER, reply_note_id INTEGER,
                state TEXT, send_target TEXT);
                INSERT INTO tasks VALUES (4, 5, 'replied', 'replied');""")
        for release in (self.old, self.new):
            binary = release / "worker-root/opt/real-agent/opencode"
            binary.parent.mkdir(parents=True)
            binary.touch()
            site = self.host.release_site(release)
            for component in ("control", "worker", "runtime"):
                shutil.copytree(AGENT / f"deploy/{component}/sites/server29", site, dirs_exist_ok=True)
            shutil.copyfile(AGENT / "deploy/control/gitconfig", release / "deploy/gitconfig.example")
            for source in self.host.files(release).values():
                if not source.exists():
                    source.parent.mkdir(parents=True, exist_ok=True)
                    source.write_text(f"WorkingDirectory={release}\n")
            (release / "RELEASE_COMMIT").write_text(release.name + "\n")
        for dest, source in self.host.files(self.old).items():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
        self.host.online.update((deploy.CONTROL, deploy.RUNTIME, deploy.LAUNCH, deploy.HTTPS))
        self.original_files = {path: path.read_bytes() for path in self.host.files(self.old)}
        for target, replacement in (("trusted", lambda path: path), ("verify_release", lambda release: None)):
            patch = mock.patch.object(deploy, target, replacement)
            patch.start()
            self.addCleanup(patch.stop)
        ownership = mock.patch.object(deploy.os, "fchown")
        ownership.start()
        self.addCleanup(ownership.stop)
        health = mock.patch.object(deploy.urllib.request, "urlopen")
        response = health.start()
        response.return_value.__enter__.return_value.status = 200
        self.addCleanup(health.stop)

    def test_apply_and_rollback_restore_policy_preserving_new_projects(self):
        self.host.switch(self.new)
        self.assertEqual(self.host.current(), self.new)
        data = self.host.settings()
        self.assertEqual(data["compute"]["cpus"], 32)
        self.assertEqual(data["compute"]["preserved"], 9)
        self.assertEqual(data["backends"]["opencode"]["provider"]["timeout"], 0)
        self.assertEqual(Path(data["backends"]["opencode"]["binary"]).parents[3], self.new)
        self.assertIn(self.new.name, (self.host.config / "gitconfig").read_text())
        self.assertFalse(self.host.active(deploy.TIMER))
        data["projects"]["441"] = {"path": "test/another-project"}
        self.host.worker_settings.write_text(json.dumps(data))
        self.host.switch()
        self.assertEqual(self.host.current(), self.old)
        self.assertEqual(self.host.receipts(), {(4, 5)})
        self.assertEqual(self.host.settings()["compute"], self.previous_policy["compute"])
        self.assertEqual(set(self.host.settings()["projects"]), {"441", "496"})
        for path, content in self.original_files.items():
            self.assertEqual(path.read_bytes(), content)

    def test_failed_activation_automatically_restores_prior_files_and_receipts(self):
        self.host.unhealthy = self.new
        with self.assertRaisesRegex(deploy.DeploymentError, "restored .*synthetic health failure"):
            self.host.switch(self.new)
        self.assertEqual(self.host.current(), self.old)
        self.assertEqual(self.host.receipts(), {(4, 5)})
        self.assertEqual(self.host.settings(), self.previous_policy)
        self.assertFalse((self.host.state / "pending").exists())

    def test_pending_snapshot_recovers_an_interrupted_deployment(self):
        self.host.state.mkdir(mode=0o700)
        pending = self.host.state / "pending"
        pending.mkdir()
        self.host.checkpoint(pending, self.old)
        (self.host.systemd / deploy.CONTROL).unlink()
        self.host.switch()
        self.assertEqual(self.host.current(), self.old)
        self.assertFalse(pending.exists())

    def test_pending_tasks_refuse_to_stop_services_or_change_files(self):
        with sqlite3.connect(self.host.database) as database:
            database.execute("INSERT INTO tasks VALUES (6, NULL, 'sending', 'replied')")
        with self.assertRaisesRegex(deploy.DeploymentError, "pending sends"):
            self.host.switch(self.new)
        self.assertEqual(self.host.current(), self.old)
        self.assertFalse(any(action[0] == "stop" for action in self.host.actions))

    def test_policy_manifest_is_valid(self):
        policy = deploy.read_policy(AGENT / "deploy/worker/sites/server29/worker-policy.json")
        runtime_site = AGENT / "deploy/runtime/sites/server29"
        runtime = (runtime_site / f"systemd/{deploy.RUNTIME}.d/95-validation-compute.conf").read_text()
        for flag, value in zip(("--compute-cpus", "--compute-memory-mib", "--compute-pids"), policy[1:4]):
            self.assertIn(f"{flag}={value}", runtime)

    def test_unconfirmed_runtime_lease_refuses_to_switch(self):
        directory = self.host.runtime_environments / "496-mr-1"
        directory.mkdir(parents=True)
        (directory / "environment.json").write_text('{"lease":"test","status":"running"}')
        with self.assertRaisesRegex(deploy.DeploymentError, "unconfirmed Runtime lease"):
            self.host.switch(self.new)
        self.assertEqual(self.host.current(), self.old)

    def test_profile_validation_rejects_another_host_and_unsafe_paths(self):
        profile = self.root / "deployment.json"
        site = {**self.host.site, "hostname": "test-host"}
        with mock.patch.object(deploy.socket, "gethostname", return_value="test-host.example.test"):
            profile.write_text(json.dumps(site))
            self.assertEqual(deploy.read_site(profile), site)
            profile.write_text(json.dumps({**site, "hostname": "another-host"}))
            with self.assertRaisesRegex(deploy.DeploymentError, "does not match this host"):
                deploy.read_site(profile)
            profile.write_text(json.dumps({**site, "systemd": ["../other.service"]}))
            with self.assertRaisesRegex(deploy.DeploymentError, "invalid deployment profile systemd"):
                deploy.read_site(profile)

    def test_rollback_refuses_changed_site_paths_before_stopping_services(self):
        self.host.switch(self.new)
        self.host.actions.clear()
        self.host.site["environment"] = ["another.env"]
        with self.assertRaisesRegex(deploy.DeploymentError, "destinations differ"):
            self.host.switch()
        self.assertFalse(any(action[0] == "stop" for action in self.host.actions))
        self.assertEqual(self.host.current(), self.new)


if __name__ == "__main__":
    unittest.main()
