import copy
import json
import unittest

from real_agent.config import ConfigError
from real_agent.control_worker import parse_settings
from real_agent.deployment import SITE
from real_agent.site_settings import model_credential_names, opencode_profiles, values


class OpenCodeModelProfilesTests(unittest.TestCase):
    def setUp(self):
        self.site = copy.deepcopy(SITE)
        self.agent = self.site["agent"]
        self.open_code = self.agent["opencode"]
        self.open_code["profiles"] = {
            "review": {"provider": "anthropic", "model": "claude-fixture",
                       "endpoint": "https://anthropic.invalid/v1", "credential": "review-key", "effort": "high"},
            "fast": {"model": "fast-fixture"},
        }

    def test_resolves_model_provider_effort_and_credential_independently(self):
        self.open_code["effort"] = "max"
        self.open_code["default_profile"] = "review"
        layout = values(self.site)
        profiles = opencode_profiles(self.agent, 3)
        self.assertEqual(profiles["review"]["provider"], "anthropic")
        self.assertEqual(profiles["review"]["model"], "claude-fixture")
        self.assertEqual(profiles["review"]["effort"], "high")
        self.assertEqual(profiles["review"]["timeout"], 3)
        self.assertEqual(profiles["review"]["credential_id"], "opencode-review-key")
        self.assertNotIn("effort", profiles["fast"])
        self.assertNotIn("credential_id", profiles["fast"])
        self.assertNotIn("profile", profiles["default"])
        self.assertEqual(profiles["default"]["effort"], "max")
        self.assertEqual(model_credential_names(self.agent),
                         {"model-api-key": self.open_code.get("credential", "model-api-key"),
                          "opencode-review-key": "review-key"})
        self.assertIn("LoadCredential=opencode-review-key:", layout["MODEL_CREDENTIAL_UNITS"])

    def test_rejects_undefined_model_profile_and_unrecognised_options(self):
        project = {"path": "lab/project", "remote": "https://gitlab.invalid/lab/project.git"}
        for adapter, name in (("opencode", "missing"), ("text-worker", "review")):
            request = {"projects": {"42": {**project, "backend": adapter, "model_profile": name}}}
            with self.assertRaises(ConfigError):
                parse_settings(json.dumps(request), self.site)
        invalid = (
            {"provider": "some-package"},
            {"credential": "../../wrong"},
            {"provider": "anthropic", "effort": "minimal"},
            {"endpoint": "http://wrong.invalid/v1"},
            {"endpoint": "https://wrong.invalid:65536/v1"},
            {"endpoint": "https://wrong.invalid:0/v1"},
            {"output_tokens": False},
        )
        for overrides in invalid:
            with self.subTest(overrides=overrides):
                self.open_code["profiles"]["invalid"] = overrides
                with self.assertRaises(ValueError):
                    values(self.site)

    def test_explicit_project_default_and_named_profile(self):
        project = {"path": "lab/project", "remote": "https://gitlab.invalid/lab/project.git"}
        for name in ("default", "review"):
            request = {"projects": {"42": {**project, "model_profile": name}}}
            result = parse_settings(json.dumps(request), self.site)
            self.assertEqual(result["projects"]["42"]["model_profile"], name)

    def test_claude_credentials_are_loaded_only_when_configured(self):
        self.assertEqual(values(self.site)["CLAUDE_BINARY"], "")
        self.assertNotIn("claude-api-key", model_credential_names(self.agent))
        self.agent["claude_code"] = {
            "binary": "/opt/fixtures/claude", "endpoint": "https://model.invalid/anthropic",
            "model": "flash-fixture", "credential": "messages-key", "output_tokens": 2048, "effort": "high",
        }
        layout = values(self.site)
        self.assertEqual(layout["CLAUDE_BINARY"], "/opt/fixtures/claude")
        self.assertEqual(model_credential_names(self.agent)["claude-api-key"], "messages-key")
        self.assertIn("LoadCredential=claude-api-key:", layout["MODEL_CREDENTIAL_UNITS"])
        endpoint = self.agent["claude_code"]["endpoint"]
        for invalid in ("https://model.invalid:bad", "https://model.invalid:0"):
            self.agent["claude_code"]["endpoint"] = invalid
            with self.assertRaises(ValueError):
                values(self.site)
        self.agent["claude_code"]["endpoint"] = endpoint
        for binary in ("./claude", "/opt/../claude"):
            self.agent["claude_code"]["binary"] = binary
            with self.assertRaises(ValueError):
                values(self.site)
