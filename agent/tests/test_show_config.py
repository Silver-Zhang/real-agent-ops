import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.site_fixture import fixture_site, write_profile
from tools import show_config


class PublicConfigurationTests(unittest.TestCase):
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
            self.assertEqual(report["backends"]["uninstalled"], {"verified": False})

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
