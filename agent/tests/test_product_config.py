import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tests.site_fixture import fixture_site, write_profile

from real_agent.config import Config

AGENT = Path(__file__).resolve().parents[1]


class ProductConfigTests(unittest.TestCase):
    def test_worker_ingress_matches_id_and_path_from_one_mapping(self):
        settings = {"projects": {"10": {"path": "one/sample"}, "20": {"path": "two/sample"}}}
        env = {"RA_WEBHOOK_SECRET": "fixture", "RA_EXECUTOR": "worker", "RA_WORKER_CONFIG": "/etc/private"}
        with tempfile.TemporaryDirectory() as tmp, patch("real_agent.control_worker.read_settings", return_value=settings):
            site = fixture_site()
            site["resources"]["worker_policy"]["executor_timeout_seconds"] = 170
            profile = Path(tmp, "deployment.toml")
            write_profile(profile, site)
            env.update(RA_EXECUTOR_TIMEOUT="600", RA_SITE_PROFILE=str(profile))
            config = Config.from_env(env)
            self.assertEqual(config.executor_timeout_seconds, 170)
            self.assertTrue(config.project_allowed("two/sample", 20))
            self.assertFalse(config.project_allowed("one/sample", 20))
            narrowed = Config.from_env(dict(env, RA_ALLOWED_PROJECTS="10"))
            self.assertFalse(narrowed.project_allowed("two/sample", 20))
            self.assertTrue(narrowed.project_allowed("one/sample", 10))

    def test_root_managed_project_scope_and_source_profile(self):
        from real_agent.config import ConfigError
        from real_agent.control_worker import read_settings
        base = {"path": "two/sample", "remote": "https://git.example/two/sample.git"}
        with tempfile.TemporaryDirectory() as tmp, patch("real_agent.control_worker.trusted_path"):
            path = Path(tmp, "settings.json")
            for override, valid in (({}, True), ({"source_profile": "large-review", "merge_requests": [3]}, True),
                                    ({"source_profile": "unlimited"}, False), ({"merge_requests": [True]}, False),
                                    ({"merge_requests": []}, False), ({"allow_developer_members": True}, True),
                                    ({"allow_developer_members": "true"}, False)):
                with self.subTest(override=override):
                    path.write_text(json.dumps({"projects": {"20": {**base, **override}}}))
                    if valid:
                        self.assertEqual(read_settings(path)["projects"]["20"], {**base, **override})
                    else:
                        with self.assertRaises(ConfigError):
                            read_settings(path)

    def test_git_fetch_auth_is_bound_to_configured_https_remote(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "worker.json")
            profile = Path(directory, "deployment.toml")
            site = fixture_site()
            site["gitlab"]["url"] = "https://git.example"
            site["paths"]["config_dir"] = directory
            write_profile(profile, site)
            path.write_text(json.dumps({"projects": {"10": {"remote": "https://git.example/team/a.git",
                                                        "submodule_remotes": {"https://external.example/lib":
                                                                              "https://git.example/team/lib.git"}}}}))
            env = dict(os.environ, RA_SITE_PROFILE=str(profile), RA_GITLAB_TOKEN="fixture-only")
            for protocol, host, repo, allowed in (
                ("https", "git.example", "team/a.git", True), ("https", "git.example", "team/b.git", False),
                ("https", "git.example", "team/lib.git", True), ("https", "external.example", "lib", False),
                ("https", "git.example", "team/lib.git/other", False),
                ("http", "git.example", "team/a.git", False), ("https", "other.example", "team/a.git", False),
            ):
                ask = f"protocol={protocol}\nhost={host}\npath={repo}\n\n"
                with self.subTest(host=host, repo=repo, protocol=protocol):
                    result = subprocess.run([str(AGENT / "tools/git-credential-agent"), "get"],
                                            input=ask, capture_output=True, text=True, env=env, check=True)
                    self.assertEqual(result.stdout, "username=oauth2\npassword=fixture-only\n" if allowed else "")
