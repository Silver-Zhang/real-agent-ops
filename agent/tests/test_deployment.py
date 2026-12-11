"""Isolated filesystem and SQLite tests for release transactions."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from real_agent.site_settings import agent_profile_path, render, values
from tests.site_fixture import fixture_site, write_profile

AGENT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("deploy_agent", AGENT / "tools/deploy_agent.py")
deploy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deploy)


class FakeDeployment(deploy.Deployment):
    def __init__(self, location):
        site = fixture_site()
        super().__init__({**site, "health_url": site["control_url"] + "/healthz",
                          "webhook_url": site["control_url"] + "/webhook/gitlab"})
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
        hostname = mock.patch.object(deploy.socket, "gethostname", return_value=self.host.site["hostname"])
        hostname.start()
        self.addCleanup(hostname.stop)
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
            binary.chmod(0o555)
            (release / "deploy").mkdir()
            write_profile(release / "deployment.toml", fixture_site())
            profile = {**fixture_site(), "paths": {**self.host.site["paths"], "release_home": str(self.root)}}
            gitconfig = (AGENT / "deploy/control/gitconfig").read_text()
            (release / "deploy/gitconfig.example").write_text(render(gitconfig, values(profile, commit=release.name)))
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
        self.health = health.start()
        self.health.return_value.__enter__.return_value.status = 200
        self.addCleanup(health.stop)

    def test_ci_plan_allows_missing_cli_seeds_without_staging(self):
        args = SimpleNamespace(action="plan", locked_cli=False, archive=self.root / "release.tar", sha256="a" * 64,
                               commit=self.new.name, worker_base=self.root / "base",
                               opencode=self.root / "missing-opencode")
        claude = {"binary": str(self.root / "missing-claude")}
        with mock.patch.object(deploy.os, "geteuid", return_value=0), \
             mock.patch.object(deploy, "parse_args", return_value=args), \
             mock.patch.object(deploy, "Deployment", return_value=self.host), \
             mock.patch.object(deploy, "read_site", return_value=self.host.site), \
             mock.patch.object(deploy, "verify_archive"), \
             mock.patch.object(deploy, "archive_worker_layout", return_value=(set(), False)), \
             mock.patch.object(deploy, "check_credential"), \
             mock.patch.object(deploy, "stage") as stage, \
             mock.patch.dict(self.host.site["agent"], {"claude_code": claude}):
            with mock.patch.dict(deploy.os.environ, {"RA_FETCH_LOCKED_CLI": "1"}, clear=True):
                with self.assertRaisesRegex(deploy.DeploymentError, "configured CLI input"):
                    deploy.main()
            args.locked_cli = True
            with mock.patch.dict(deploy.os.environ, {}, clear=True):
                deploy.main()
                args.opencode.mkdir()
                with self.assertRaisesRegex(deploy.DeploymentError, "configured CLI input"):
                    deploy.main()
            stage.assert_not_called()
        self.assertEqual(self.host.current(), self.old)

    def test_apply_and_rollback_restore_policy_preserving_new_projects(self):
        new_site = {**fixture_site(), "control_url": "http://127.0.0.1:18222"}
        write_profile(self.new / "deployment.toml", new_site)
        self.host.switch(self.new)
        self.health.assert_called_with(new_site["control_url"] + "/healthz", timeout=2)
        self.assertEqual(self.host.current(), self.new)
        data = self.host.settings()
        self.assertNotIn("cpus", data["compute"])
        self.assertEqual(data["compute"]["preserved"], 9)
        self.assertNotIn("timeout", data["backends"]["opencode"]["provider"])
        self.assertEqual(Path(data["backends"]["opencode"]["binary"]).parents[3], self.new)
        self.assertIn(self.new.name, (self.host.config / "gitconfig").read_text())
        self.assertFalse(self.host.active(deploy.TIMER))
        data["projects"]["441"] = {"path": "test/another-project"}
        self.host.worker_settings.write_text(json.dumps(data))
        self.host.switch()
        self.health.assert_called_with(self.host.site["health_url"], timeout=2)
        self.assertEqual(self.host.current(), self.old)
        self.assertEqual(self.host.receipts(), {(4, 5)})
        self.assertEqual(self.host.settings()["compute"], self.previous_policy["compute"])
        self.assertEqual(set(self.host.settings()["projects"]), {"441", "496"})
        for path, content in self.original_files.items():
            self.assertEqual(path.read_bytes(), content)

    def test_switch_to_pre_hub_release_cannot_consume_parked_hub_tasks(self):
        with sqlite3.connect(self.host.database) as db:
            db.executescript("""CREATE TABLE hub_conversations (id INTEGER);
                ALTER TABLE tasks ADD COLUMN noteable_type TEXT;
                INSERT INTO tasks VALUES (500000000000001, NULL, 'queued', NULL, 'Hub');""")
        self.host.dispatch("pause")
        with self.assertRaisesRegex(deploy.DeploymentError, "settle active Real Hub tasks"):
            self.host.switch(self.new)
        self.assertEqual(self.host.current(), self.old)
        self.assertEqual(self.host.rows("SELECT state FROM tasks WHERE noteable_type='Hub'"), [("queued",)])

    def test_failed_upgrade_preserves_newly_admitted_hub_task_on_the_installed_release(self):
        with sqlite3.connect(self.host.database) as db:
            db.executescript("""CREATE TABLE hub_conversations (id INTEGER);
                ALTER TABLE tasks ADD COLUMN noteable_type TEXT;""")
        (self.new / "real_agent").mkdir()
        (self.new / "real_agent/hub.py").touch()
        self.host.dispatch("pause")
        start = self.host.start
        calls = []

        def fail_first(release, timer_active, receipts):
            calls.append(release)
            if len(calls) == 1:
                self.assertTrue((self.host.config / "hub-admission.lock").is_file())
                with sqlite3.connect(self.host.database) as db:
                    db.execute("INSERT INTO tasks VALUES (500000000000001,NULL,'queued',NULL,'Hub')")
                raise deploy.DeploymentError("first activation failed after an existing admission completed")
            return start(release, timer_active, receipts)

        with mock.patch.object(self.host, "start", side_effect=fail_first), \
                self.assertRaisesRegex(deploy.DeploymentError, "checkpoint retained"):
            self.host.switch(self.new)
        self.assertEqual(calls, [self.new, self.new])
        self.assertTrue(self.host.active(deploy.CONTROL))
        self.assertEqual(self.host.rows("SELECT state FROM tasks WHERE noteable_type='Hub'"), [("queued",)])
        self.assertTrue((self.host.state / "pending").exists())
        self.assertFalse((self.host.config / "hub-admission.lock").exists())

    def test_rollback_rejects_older_hub_layout_after_journals_were_moved(self):
        database = self.root / "state/database/agent.sqlite3"
        database.parent.mkdir(parents=True)
        self.host.database.rename(database)
        self.host.database = database
        journal = database.parent.parent / "tasks/hub-jobs/note-500000000000001"
        journal.mkdir(parents=True)
        (self.old / "real_agent").mkdir()
        (self.old / "real_agent/hub.py").touch()
        with self.assertRaisesRegex(deploy.DeploymentError, "cannot read"):
            self.host.require_compatible_queue(self.old)
        (self.old / "real_agent/broker.py").write_text(
            'return (self.hub_jobs if note_id >= HUB_NOTE_ID_BASE else self.jobs) / f"note-{note_id}"\n')
        self.host.require_compatible_queue(self.old)
        (self.old / "real_agent/hub-journal-layout").write_text("1\n")
        self.host.require_compatible_queue(self.old)

    def test_interrupted_switch_restarts_installed_hub_when_legacy_cannot_read_its_queue(self):
        (self.new / "real_agent").mkdir()
        (self.new / "real_agent/hub.py").touch()
        self.host.switch(self.new)
        with sqlite3.connect(self.host.database) as db:
            db.executescript("""CREATE TABLE hub_conversations (id INTEGER);
                ALTER TABLE tasks ADD COLUMN noteable_type TEXT;
                INSERT INTO tasks VALUES (500000000000001,NULL,'queued',NULL,'Hub');""")
        (self.host.state / "previous").rename(self.host.state / "pending")
        self.host.ctl("stop", deploy.CONTROL, deploy.RUNTIME, deploy.LAUNCH)
        with self.assertRaisesRegex(deploy.DeploymentError, "settle active Real Hub tasks"):
            self.host.switch()
        self.assertEqual(self.host.current(), self.new)
        self.assertTrue(self.host.active(deploy.CONTROL))
        self.assertTrue(self.host.active(deploy.RUNTIME))
        self.assertTrue((self.host.state / "pending").exists())

    def test_interrupted_switch_restarts_control_when_an_older_release_admits_after_drain(self):
        (self.new / "real_agent").mkdir()
        (self.new / "real_agent/hub.py").touch()
        self.host.switch(self.new)
        with sqlite3.connect(self.host.database) as db:
            db.executescript("""CREATE TABLE hub_conversations (id INTEGER);
                ALTER TABLE tasks ADD COLUMN noteable_type TEXT;""")
        (self.host.state / "previous").rename(self.host.state / "pending")
        stop = self.host.stop

        def admit_then_stop():
            with sqlite3.connect(self.host.database) as db:
                db.execute("INSERT INTO tasks VALUES (500000000000001,NULL,'queued',NULL,'Hub')")
            stop()

        with mock.patch.object(self.host, "stop", side_effect=admit_then_stop), \
                self.assertRaisesRegex(deploy.DeploymentError, "drain the queue"):
            self.host.switch()
        self.assertEqual(self.host.current(), self.new)
        self.assertTrue(self.host.active(deploy.CONTROL))
        self.assertEqual(self.host.rows("SELECT state FROM tasks WHERE noteable_type='Hub'"), [("queued",)])
        self.assertTrue((self.host.state / "pending").exists())

    def test_legacy_hub_can_read_issue_receipts_preserved_on_new_versions(self):
        (self.old / "real_agent").mkdir()
        (self.old / "real_agent/hub.py").touch()
        with sqlite3.connect(self.host.database) as db:
            db.executescript("""CREATE TABLE hub_requests (id INTEGER, issue_receipt TEXT);
                ALTER TABLE tasks ADD COLUMN noteable_type TEXT;
                ALTER TABLE tasks ADD COLUMN result_json TEXT;
                INSERT INTO hub_requests VALUES (1,'{"kind":"issue","iid":7,"status":"confirmed"}');
                INSERT INTO tasks VALUES (500000000000001,500000000000001,'failed','failed','Hub','{"status":"failed"}');""")
        self.host.restore_legacy_hub_receipts(self.old)
        [row] = self.host.rows("SELECT result_json FROM tasks WHERE noteable_type='Hub'")
        self.assertEqual(json.loads(row[0]), {"status": "failed",
                                              "hub_issue": {"kind": "issue", "iid": 7, "status": "confirmed"}})

    def test_managed_model_profile_is_verified_and_restored_by_release(self):
        host_profile = self.old / "deployment.toml"
        location = agent_profile_path(self.host.site["hostname"])
        for release, model, credential in ((self.old, "previous-model", "previous-key"),
                                           (self.new, "next-model", "next-key")):
            site = fixture_site()
            site["agent"]["opencode"].update(model=model, credential=credential)
            if release == self.old:
                site["agent"]["jev"] = {"enabled": False, "endpoint": "https://jev.fixture.test/v1",
                                        "model": "jev-latest", "credential": "unused-jev-key"}
            write_profile(release / "deployment.toml", {**fixture_site(), "managed_agent": True})
            installed = release / location
            installed.parent.mkdir(parents=True)
            write_profile(installed, {"agent": site["agent"]})

        archive = self.root / "release.tar"
        installed = self.new / location
        with tarfile.open(archive, "w") as packaged:
            packaged.add(installed, arcname=str(Path("agent") / location))
        self.host.site = deploy.read_site(self.new / "deployment.toml")
        original = installed.read_bytes()
        installed.write_bytes(original + b"# different bytes\n")
        with self.assertRaisesRegex(deploy.DeploymentError, "differs from the archive"):
            deploy.stage(self.host, archive, "", self.new.name, None, None)
        installed.write_bytes(original)
        with mock.patch.object(deploy.subprocess, "run"):
            self.assertEqual(deploy.stage(self.host, archive, "", self.new.name, None, None), self.new)

        self.host.switch(self.new)
        self.assertEqual(deploy.read_site(self.host.current() / "deployment.toml")["agent"]["opencode"]["model"],
                         "next-model")
        with self.assertRaisesRegex((OSError, deploy.DeploymentError), "previous-key"):
            self.host.switch()
        self.assertEqual(self.host.current(), self.new)
        key = self.host.config / "credentials/previous-key"
        key.parent.mkdir()
        key.write_text("fixture-only")
        key.chmod(0o600)
        with mock.patch.object(deploy, "check_credential") as checked:
            self.host.switch()
        checked.assert_called_once_with(key, "model credential")
        self.assertEqual(deploy.read_site(host_profile)["agent"]["opencode"]["model"], "previous-model")
        self.assertEqual(key.read_text(), "fixture-only")
        self.assertEqual(self.host.receipts(), {(4, 5)})

    def test_apply_removes_only_unreferenced_versioned_releases(self):
        absent, base, mounted, opened, dependency, unknown = (
            self.host.releases / (character * 40) for character in "345678"
        )
        for path in (absent, base, mounted, opened, dependency, unknown):
            path.mkdir()
        (self.host.releases / ("9" * 40)).symlink_to(self.old, target_is_directory=True)
        pending_input = self.host.releases / ".unpublished"
        pending_input.mkdir()
        record = self.host.runtime_environments / "fixture/environment.json"
        record.parent.mkdir(parents=True)
        record.write_text(json.dumps({"dependencies": {"/workspace/vendor": str(dependency / "vendor")},
                                      "lease": None, "status": "destroyed"}))

        def verify(path):
            if path == unknown:
                raise deploy.DeploymentError("wrong release identity")

        with mock.patch.object(deploy, "verify_release", side_effect=verify) as checked, \
             mock.patch.object(deploy, "process_release_references", return_value={opened}), \
             mock.patch.object(self.host, "runtime_mount_sources", return_value=[str(mounted / "debug-tools")]), \
             mock.patch.object(deploy, "stage", return_value=self.new):
            self.host.switch(staging=(), keep_paths=(base / "worker-root",))
        self.assertEqual(self.host.current(), self.new)
        self.assertFalse(absent.exists())
        for path in (self.old, base, mounted, opened, dependency, unknown, pending_input,
                     self.host.releases / ("9" * 40)):
            self.assertTrue(path.exists(), path)
        self.assertEqual(json.loads((self.host.state / "previous/state.json").read_text())["release"], self.old.name)
        self.assertNotIn(mock.call(mounted), checked.call_args_list)
        self.host.switch()
        self.assertEqual(self.host.current(), self.old)

    def test_release_cleanup_defaults_to_preview_and_protects_pending_recovery(self):
        other = self.host.releases / ("3" * 40)
        other.mkdir()
        with mock.patch.object(deploy, "process_release_references", return_value=set()), \
             mock.patch.object(self.host, "runtime_mount_sources", return_value=[]), \
             self.host.lock():
            self.host.prune((self.root / "worker-base",))
            self.assertTrue(other.exists())
            (self.host.state / "pending").mkdir()
            with self.assertRaisesRegex(deploy.DeploymentError, "finish the pending deployment"):
                self.host.prune((self.root / "worker-base",), apply=True)
            self.assertTrue(other.exists())

    def test_release_prune_also_cleans_cache_when_only_current_and_rollback_remain(self):
        helper = self.old / "tools/cli_assets.py"
        helper.parent.mkdir()
        shutil.copyfile(AGENT / "tools/cli_assets.py", helper)
        for release, digest in ((self.old, "a"), (self.new, "b")):
            folder = release / "real_agent"
            folder.mkdir()
            (folder / "opencode.lock.json").write_text(json.dumps({"binary_sha256": digest * 64}))
        cache = self.root / "cli-cache"
        cache.mkdir()
        current, rollback, stale = [cache / ("opencode-" + c * 64) for c in "abc"]
        for path in (current, rollback, stale):
            path.touch()
        previous = self.host.state / "previous"
        previous.mkdir(parents=True)
        self.host.checkpoint(previous, self.new)
        with mock.patch.object(deploy, "process_release_references", return_value=set()), \
             mock.patch.object(self.host, "runtime_mount_sources", return_value=[]), self.host.lock():
            self.host.prune(())
            self.assertTrue(stale.exists())
            self.host.prune((), apply=True)
        self.assertFalse(stale.exists())
        for path in (self.old, self.new, current, rollback):
            self.assertTrue(path.exists())

    def test_process_references_include_bind_sources_and_mapped_files(self):
        proc = self.root / "proc"
        (proc / "self").mkdir(parents=True)
        dev = self.host.releases.stat().st_dev
        device = f"{os.major(dev)}:{os.minor(dev)}"
        (proc / "self/mountinfo").write_text(f"1 0 {device} /data /tmp rw - ext4 /dev/fixture rw\n")
        process = proc / "123"
        (process / "ns").mkdir(parents=True)
        (process / "fd").mkdir()
        (process / "root").symlink_to("/")
        (process / "ns/mnt").symlink_to("mnt:[123]")
        mounted = self.host.releases / ("3" * 40)
        opened = self.host.releases / ("4" * 40)
        mapped = self.host.releases / ("5" * 40)
        filesystem_path = Path("/data") / mounted.relative_to("/tmp")
        (process / "mountinfo").write_text(
            f"2 1 {device} {filesystem_path}/worker-root /container/readonly rw - ext4 /dev/fixture rw\n"
            f"3 1 {device} / /run/namespace-root rw - ext4 /dev/fixture rw\n")
        (process / "fd/3").symlink_to(opened / "README.md")
        (process / "maps").write_text(f"100000-100040 r-xp 00000000 01:02 42 {mapped}/module.so (deleted)\n")
        with mock.patch.object(deploy, "PROC", proc):
            self.assertEqual(deploy.process_release_references(self.host.releases), {mounted, opened, mapped})

    def test_incomplete_release_reference_audit_keeps_all_candidates(self):
        other = self.host.releases / ("3" * 40)
        other.mkdir()
        record = self.host.runtime_environments / "fixture/environment.json"
        record.parent.mkdir(parents=True)
        record.write_text("[]")
        with mock.patch.object(self.host, "runtime_mount_sources") as inspect, self.host.lock():
            self.host.prune_after_apply((self.root / "worker-base",))
            self.assertTrue(other.exists())
            inspect.assert_not_called()

    def test_runtime_mount_scan_includes_stopped_containers_and_only_reads_sources(self):
        container = "1" * 64
        source = str(self.old / "debug-tools")
        with mock.patch.object(deploy.subprocess, "check_output", side_effect=[container + "\n", source + "\n"]) as check:
            self.assertEqual(self.host.runtime_mount_sources(), [source])
        listed, inspected = [call.args[0] for call in check.call_args_list]
        self.assertEqual(listed[-4:], ["ps", "--all", "--quiet", "--no-trunc"])
        self.assertEqual(inspected[-6:], ["inspect", "--type", "container", "--format",
                                          "{{range .Mounts}}{{println .Source}}{{end}}", container])
        self.assertEqual(listed[:3], ["/usr/sbin/runuser", "-u", self.host.site["accounts"]["runtime"]["user"]])

    def test_legacy_unit_is_removed_during_upgrade_and_restored_on_rollback(self):
        (self.old / "deployment.toml").unlink()
        installed = self.host.systemd / deploy.LEGACY_RUNTIME_DROPIN
        historical = self.old / "deploy/sites/previous-site/systemd" / deploy.LEGACY_RUNTIME_DROPIN
        for path in (installed, historical):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("[Service]\nEnvironment=FIXTURE=1\n")
        installed.write_text("[Service]\nEnvironment=LOCAL_OVERRIDE=1\n")
        with self.assertRaises(deploy.DeploymentError):
            self.host.switch(self.new)
        self.assertFalse(any(action[0] == "stop" for action in self.host.actions))
        installed.write_bytes(historical.read_bytes())
        self.host.switch(self.new)
        self.assertFalse(installed.exists())
        self.host.switch()
        self.assertEqual(installed.read_bytes(), historical.read_bytes())

    def test_external_runtime_overrides_require_the_source_release_and_exact_content(self):
        # Both files reset ExecStart. Leaving the earlier one installed reactivates it.
        overrides = {}
        digests = {}
        for name in (deploy.LEGACY_RUNTIME_TIME_DROPIN, deploy.LEGACY_RUNTIME_DROPIN):
            path = self.host.systemd / name
            path.parent.mkdir(parents=True, exist_ok=True)
            content = f"[Service]\nExecStart=\nExecStart=/bin/echo {path.stem}\n".encode()
            path.write_bytes(content)
            path.chmod(0o640)
            overrides[path] = content
            digests["systemd/" + name] = hashlib.sha256(content).hexdigest()
        directory = self.new / "deploy/migrations"
        directory.mkdir()
        manifest = directory / (self.new.name + ".json")
        manifest.write_text(json.dumps(digests))
        with self.assertRaisesRegex(deploy.DeploymentError, "unrecognized retired site file"):
            self.host.switch(self.new)
        manifest.rename(directory / (self.old.name + ".json"))
        for path, content in overrides.items():
            with self.subTest(override=path.name):
                path.write_bytes(content + b"Environment=LOCAL_EDIT=1\n")
                with self.assertRaisesRegex(deploy.DeploymentError, "unrecognized retired site file"):
                    self.host.switch(self.new)
                self.assertEqual(path.read_bytes(), content + b"Environment=LOCAL_EDIT=1\n")
                self.assertFalse(any(action[0] == "stop" for action in self.host.actions))
                path.write_bytes(content)
        self.host.switch(self.new)
        self.assertTrue(all(not path.exists() for path in overrides))
        self.host.switch()
        for path, content in overrides.items():
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)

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
        settings = self.host.settings()
        settings["projects"]["496"]["backend"] = "claude-code"
        self.host.worker_settings.write_text(json.dumps(settings))
        with self.assertRaisesRegex(deploy.DeploymentError, "does not support backend claude-code for project 496"):
            self.host.switch()
        self.assertTrue(pending.exists())
        self.assertFalse(any(action[0] == "stop" for action in self.host.actions))
        del settings["projects"]["496"]["backend"]
        self.host.worker_settings.write_text(json.dumps(settings))
        (self.host.systemd / deploy.CONTROL).unlink()
        self.host.switch()
        self.assertEqual(self.host.current(), self.old)
        self.assertFalse(pending.exists())

    def test_rollback_checks_project_backend_before_stopping_services(self):
        site = fixture_site()
        site["agent"]["claude_code"] = {"binary": "/opt/claude", "endpoint": "https://models.example.test",
                                        "model": "fixture", "output_tokens": 2048}
        write_profile(self.new / "deployment.toml", site)
        (self.new / "worker-root/opt/real-agent/claude").touch()
        self.host.switch(self.new)
        settings = self.host.settings()
        settings["projects"]["496"]["backend"] = "claude-code"
        settings["projects"]["441"] = {"path": "test/another-project", "backend": "opencode"}
        self.host.worker_settings.write_text(json.dumps(settings))
        self.host.actions.clear()
        checkpoint = self.host.state / "previous/state.json"
        previous = checkpoint.read_bytes()
        with self.assertRaisesRegex(deploy.DeploymentError,
                                   f"{self.old.name} does not support backend claude-code for project 496"):
            self.host.switch()
        self.assertFalse(any(action[0] == "stop" for action in self.host.actions))
        self.assertTrue(self.host.active(deploy.CONTROL))
        self.assertEqual(self.host.current(), self.new)
        self.assertEqual(self.host.settings(), settings)
        self.assertEqual(checkpoint.read_bytes(), previous)
        self.assertFalse((self.host.state / "pending").exists())
        del settings["projects"]["496"]["backend"]
        self.host.worker_settings.write_text(json.dumps(settings))
        self.host.switch()
        self.assertEqual(self.host.current(), self.old)
        self.assertEqual(self.host.receipts(), {(4, 5)})
        self.assertEqual(self.host.settings()["projects"], settings["projects"])
        # The new release remains a usable rollback point for a Claude project.
        settings = self.host.settings()
        settings["projects"]["496"]["backend"] = "claude-code"
        self.host.worker_settings.write_text(json.dumps(settings))
        self.host.switch()
        self.assertEqual(self.host.current(), self.new)
        self.assertEqual(self.host.settings()["projects"], settings["projects"])

    def test_first_start_failure_stops_reply_socket_before_removing_units(self):
        for destination in self.host.files(self.old):
            destination.unlink()
        self.host.online.clear()
        for unit in deploy.REPLY_UNITS:
            (self.new / "units" / unit).write_text("[Unit]\nDescription=Fixture\n")
        listener = deploy.REPLY_UNITS[0]

        def fail_after_socket_started(*_):
            self.host.ctl("start", listener)
            raise deploy.DeploymentError("synthetic first start failure")

        with mock.patch.object(deploy.subprocess, "run"), \
                mock.patch.object(self.host, "start", side_effect=fail_after_socket_started):
            with self.assertRaisesRegex(deploy.DeploymentError, "synthetic first start failure"):
                self.host.switch(self.new)
        self.assertFalse(self.host.active(listener))
        self.assertFalse((self.host.systemd / listener).exists())
        self.assertFalse((self.host.state / "pending").exists())

    def test_pending_tasks_refuse_to_stop_services_or_change_files(self):
        with sqlite3.connect(self.host.database) as database:
            database.execute("INSERT INTO tasks VALUES (6, NULL, 'sending', 'replied')")
        with self.assertRaisesRegex(deploy.DeploymentError, "pending sends"):
            self.host.switch(self.new)
        self.assertEqual(self.host.current(), self.old)
        self.assertFalse(any(action[0] == "stop" for action in self.host.actions))

    def test_runtime_limits_follow_the_deployed_policy(self):
        profile = fixture_site()
        compute = profile["resources"]["compute"]
        compute.update(cpus=3, memory_mib=3000, pids=88)
        runtime = render((AGENT / "deploy/runtime" / deploy.RUNTIME).read_text(), values(profile, commit="a" * 40))
        mapping = values(profile, commit="a" * 40)
        self.assertIn(f"RA_SITE_PROFILE={mapping['ACTIVE_PROFILE']}", runtime)
        for field, value in compute.items():
            self.assertEqual(mapping["RESOURCE_COMPUTE_" + field.upper()], str(value))

    def test_unconfirmed_runtime_lease_refuses_to_switch(self):
        directory = self.host.runtime_environments / "496-mr-1"
        directory.mkdir(parents=True)
        (directory / "environment.json").write_text('{"lease":"test","status":"running"}')
        with self.assertRaisesRegex(deploy.DeploymentError, "unconfirmed Runtime lease"):
            self.host.switch(self.new)
        self.assertEqual(self.host.current(), self.old)

    def test_profile_validation_rejects_another_host_and_unsafe_paths(self):
        profile = self.root / "deployment.toml"
        site = {**fixture_site(), "hostname": "test-host"}
        with mock.patch.object(deploy.socket, "gethostname", return_value="test-host.example.test"):
            write_profile(profile, site)
            self.assertEqual(deploy.read_site(profile)["hostname"], "test-host")
            write_profile(profile, {**site, "hostname": "another-host"})
            with self.assertRaisesRegex(deploy.DeploymentError, "does not match this host"):
                deploy.read_site(profile)
            write_profile(profile, {**site, "paths": {**site["paths"], "control_home": "../unsafe"}})
            with self.assertRaises((deploy.DeploymentError, ValueError)):
                deploy.read_site(profile)

    def test_incomplete_candidate_keeps_the_current_service_online(self):
        settings = self.host.settings()
        settings["backends"]["alternate"] = {"type": "text-command", "binary": "/previous/alternate",
                                              "sha256": hashlib.sha256(b"registered executable").hexdigest()}
        self.host.worker_settings.write_text(json.dumps(settings))
        registered = self.host.worker_settings.read_bytes()
        binary = self.new / "worker-root/opt/real-agent/adapters/alternate"
        binary.parent.mkdir()
        unit = self.new / "units" / deploy.RUNTIME
        for defect, expected in (("missing backend", "release lacks"), ("mode", "readable and executable"),
                                 ("digest", "digest mismatch"), ("missing unit", "release lacks")):
            with self.subTest(defect=defect):
                if defect == "mode":
                    binary.touch(mode=0o644)
                elif defect == "digest":
                    binary.chmod(0o555)
                elif defect == "missing unit":
                    unit.unlink()
                with self.assertRaisesRegex(deploy.DeploymentError, expected):
                    self.host.switch(self.new)
                self.assertFalse(any(action[0] == "stop" for action in self.host.actions))
                self.assertTrue(self.host.active(deploy.CONTROL))
                self.assertEqual(self.host.current(), self.old)
                self.assertEqual(self.host.worker_settings.read_bytes(), registered)
                self.assertFalse((self.host.state / "pending").exists())
        unit.write_text(f"WorkingDirectory={self.new}\n")
        binary.unlink()
        binary.write_bytes(b"registered executable")
        binary.chmod(0o555)
        self.host.switch(self.new)
        self.assertEqual(self.host.settings()["backends"]["alternate"]["binary"], str(binary))

    def test_rollback_refuses_changed_site_paths_before_stopping_services(self):
        self.host.switch(self.new)
        self.host.actions.clear()
        snapshot = self.host.state / "previous/state.json"
        saved = json.loads(snapshot.read_text())
        saved["destinations"][0] = str(self.root / "unexpected-destination")
        snapshot.write_text(json.dumps(saved))
        with self.assertRaisesRegex(deploy.DeploymentError, "destinations differ"):
            self.host.switch()
        self.assertFalse(any(action[0] == "stop" for action in self.host.actions))
        self.assertEqual(self.host.current(), self.new)


if __name__ == "__main__":
    unittest.main()
