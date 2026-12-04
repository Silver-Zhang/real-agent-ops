from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.site_fixture import fixture_site, write_profile
from tools import show_config


class PublicConfigurationTests(unittest.TestCase):
    def test_reports_commit_of_the_running_control_release(self):
        commit = "2" * 40
        with tempfile.TemporaryDirectory() as tmp:
            release = Path(tmp) / commit
            release.mkdir()
            marker = release / "RELEASE_COMMIT"
            marker.write_text(commit + "\n", encoding="ascii")
            env = {"RA_SITE_PROFILE": str(release / "deployment.toml"), "RA_EXECUTOR": "worker"}
            with patch.object(show_config, "RELEASE", release), patch("sys.argv", ["show_config.py"]), \
                    patch.object(show_config.control, "control_environment", return_value=env) as running, \
                    patch.object(show_config.control, "read_site"), patch.object(show_config.control.Config, "from_env"), \
                    patch.object(show_config, "report", return_value={}) as render, redirect_stdout(io.StringIO()) as out:
                show_config.main()
                running.assert_called_once_with(release=release)
                self.assertEqual(json.loads(out.getvalue())["release_commit"], commit)
                render.reset_mock()
                marker.write_text("3" * 40 + "\n", encoding="ascii")
                with self.assertRaises(SystemExit):
                    show_config.main()
                render.assert_not_called()

    def test_effective_site_registration_and_installed_adapters(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "deployment.toml"
            site = fixture_site()
            site["paths"]["config_dir"] = tmp
            site["control"].update(allowed_projects=[], allowed_author_ids=[])
            site["gitlab"].pop("bot_user_id", None)
            site["agent"]["backend"] = "test-adapter"
            site["agent"]["opencode"]["endpoint"] = "https://model.example/api/private-path-secret"
            write_profile(profile, site)

            worker_root = root / "worker-root"
            binary = worker_root / "opt/real-agent/adapters/test-adapter"
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"fixture adapter")
            binary.chmod(0o555)
            legacy_claude = binary.with_name("claude-code")
            legacy_claude.write_bytes(binary.read_bytes())
            legacy_claude.chmod(0o555)
            backend = {"type": "text-command", "binary": str(binary),
                       "sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
                       "private_option": "custom-field-secret"}
            project = {"path": "group/project",
                       "remote": "https://name:userinfo-secret@git.example/git/path-secret?s=query-secret#fragment-secret",
                       "compute": {"cpus": 1},
                       "merge_requests": [4], "allow_forks": True, "allow_developer_members": True,
                       "timeout_seconds": 19, "source_profile": "large-review",
                       "package_sources": ["https://packages.example/private-package-secret/"],
                       "private_field": "project-field-secret"}
            other = {**project, "path": "other/project", "remote": "https://git.example/other/project.git",
                     "submodule_remotes": {"https://src.example/private-source-secret": "https://git.example/private-mirror-secret"}}
            worker_settings = {"projects": {"3": project, "5": other},
                               "backends": {"test-adapter": backend,
                                            "claude-code": {**backend, "binary": str(legacy_claude)},
                                            "uninstalled": {**backend, "binary": str(binary.with_name("uninstalled"))}},
                               "arbitrary": {"token": "registration-secret"}}
            (root / "worker.json").write_text(json.dumps(worker_settings))
            env = {"RA_SITE_PROFILE": str(profile), "RA_EXECUTOR": "worker",
                   "RA_WEBHOOK_SECRET": "webhook-secret", "RA_MODEL_API_KEY": "provider-secret",
                   "RA_GITLAB_TOKEN": "gitlab-secret", "RA_ALLOWED_PROJECTS": "group/project",
                   "RA_ALLOWED_AUTHOR_IDS": "41,12", "RA_BOT_USER_ID": "73"}
            with patch("real_agent.control_worker.trusted_path"), patch("real_agent.control_worker.WORKER_ROOT", worker_root):
                config = show_config.control.Config.from_env(env)
                # Reporting independently filters private fields even in an in-memory registration.
                config.worker_settings["projects"]["3"]["compute"]["private_option"] = "compute-field-secret"
                report = show_config.report(profile, site, config)
            encoded = json.dumps(report)
            self.assertNotIn("secret", encoded)
            self.assertNotIn("private_option", encoded)
            self.assertNotIn("private_field", encoded)
            self.assertEqual(report["deployment"]["agent"]["opencode"]["endpoint"], "https://model.example")
            effective = report["effective"]
            self.assertEqual(effective["docker_socket"], f'/run/user/{site["accounts"]["runtime"]["uid"]}/docker.sock')
            self.assertEqual(effective["gitlab_url"], site["gitlab"]["url"])
            self.assertEqual(effective["enrollment_projects"], ["group/project"])
            self.assertEqual(effective["allowed_author_ids"], [12, 41])
            self.assertEqual(effective["bot_user_id"], 73)
            self.assertEqual(effective["allowed_projects"], ["3"])
            registered = report["projects"]["3"]
            self.assertTrue(registered["enabled"])
            self.assertFalse(report["projects"]["5"]["enabled"])
            self.assertEqual(report["projects"]["5"]["submodule_origins"],
                             [{"source": "https://src.example", "mirror": "https://git.example"}])
            self.assertEqual(registered["remote_origin"], "https://git.example")
            self.assertEqual(registered["package_source_origins"], ["https://packages.example"])
            self.assertEqual(registered["compute"]["cpus"], 1)
            self.assertEqual(registered["compute"]["image"], site["compute"]["image"])
            self.assertEqual(registered["merge_requests"], [4])
            self.assertEqual(registered["source_profile"], "large-review")
            self.assertEqual(registered["backend"], "test-adapter")
            self.assertEqual(report["backends"]["test-adapter"],
                             {"verified": True, "binary": str(binary), "sha256": backend["sha256"]})
            self.assertEqual(report["backends"]["claude-code"],
                             {"verified": True, "binary": str(legacy_claude), "sha256": backend["sha256"]})
            self.assertEqual(report["backends"]["uninstalled"], {"verified": False})

    def test_model_profiles_and_pinned_claude_are_reported_without_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "deployment.toml"
            site = fixture_site()
            site["paths"]["config_dir"] = tmp
            site["agent"]["opencode"].update(
                endpoint="https://model.example/base-path-secret", credential="base-credential-secret",
                default_profile="review",
                profiles={"review": {"endpoint": "https://review.example:9443/review-path-secret",
                                     "model": "vendor/review:free", "credential": "review-credential-secret"},
                          "inherited": {"model": "vendor/inherited"}},
            )
            site["agent"]["claude_code"] = {
                "binary": "/opt/claude-fixture", "endpoint": "https://claude.example/claude-path-secret",
                "credential": "claude-credential-secret", "model": "claude-fixture", "output_tokens": 2048,
                "default_profile": "flash",
                "profiles": {"flash": {"vendor": "DeepSeek", "model": "deepseek-flash", "credential": "named-secret",
                                       "endpoint": "https://flash.example/path-secret"}},
            }
            write_profile(profile, site)
            project = {"path": "group/project", "remote": "https://git.example/group/project.git"}
            settings = {"backends": {"opencode": {"binary": "RELEASE_MANAGED"}},
                        "projects": {"1": project, "2": {**project, "model_profile": "inherited"},
                                     "3": {**project, "backend": "claude-code"}}}
            (root / "worker.json").write_text(json.dumps(settings))
            env = {"RA_SITE_PROFILE": str(profile), "RA_EXECUTOR": "worker", "RA_WEBHOOK_SECRET": "fixture"}
            with patch("real_agent.control_worker.trusted_path"), patch.object(show_config, "verify_backend") as verify:
                config = show_config.control.Config.from_env(env)
                report = show_config.report(profile, site, config)
            verify.assert_any_call("claude-code", config.worker_settings["backends"]["claude-code"])
            self.assertNotIn("secret", json.dumps(report))
            models = report["deployment"]["agent"]
            self.assertEqual(models["opencode"]["endpoint"], "https://model.example")
            self.assertEqual(models["opencode"]["profiles"]["review"]["endpoint"], "https://review.example:9443")
            self.assertEqual(models["opencode"]["profiles"]["review"]["model"], "vendor/review:free")
            self.assertEqual(models["opencode"]["profiles"]["inherited"], {"model": "vendor/inherited"})
            self.assertEqual(models["claude_code"]["endpoint"], "https://claude.example")
            self.assertEqual(report["projects"]["1"]["model_profile"], "review")
            self.assertEqual(report["projects"]["2"]["model_profile"], "inherited")
            self.assertEqual(report["projects"]["3"]["model_profile"], "flash")
            self.assertEqual(models["claude_code"]["profiles"]["flash"],
                             {"model": "deepseek-flash", "endpoint": "https://flash.example", "vendor": "DeepSeek"})
            lock = json.loads((show_config.RELEASE / "real_agent/claude.lock.json").read_text())
            self.assertEqual(report["backends"]["claude-code"], {
                "verified": True, "binary": config.worker_settings["backends"]["claude-code"]["binary"],
                "version": lock["version"], "sha256": lock["binary_sha256"],
            })

    def test_invalid_url_or_settings_never_echo_input(self):
        for url in ("bad-raw-secret", "https://host:port-secret", "https://bad%2Fsecret/"):
            self.assertIsNone(show_config.origin(url))
        self.assertEqual(show_config.origin("ssh://user:secret@[::1]:2222/secret"), "ssh://[::1]:2222")
        with patch("sys.argv", ["show_config.py"]), patch.object(
                show_config.control, "control_environment", side_effect=ValueError("raw-input-secret")):
            with self.assertRaises(SystemExit) as stopped:
                show_config.main()
        self.assertNotIn("raw-input-secret", str(stopped.exception))

    def test_mismatched_release_snapshot_rejected_before_opening_files(self):
        with patch("sys.argv", ["show_config.py"]), patch.object(
                show_config.control, "control_environment", return_value={"RA_SITE_PROFILE": "/wrong"}), patch.object(
                show_config.control, "read_site") as read:
            with self.assertRaises(SystemExit):
                show_config.main()
            read.assert_not_called()
