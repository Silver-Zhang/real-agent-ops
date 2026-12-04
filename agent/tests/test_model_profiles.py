import copy
import json
import unittest

from real_agent.config import ConfigError
from real_agent.control_worker import parse_settings
from real_agent.deployment import SITE
from real_agent.site_settings import decision_connection, model_credential_names, model_profiles, opencode_profiles, values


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

    def test_jev_is_optional_and_only_accepts_a_site_https_endpoint_and_credential_filename(self):
        baseline = decision_connection(self.agent)
        baseline_credential = values(self.site)["DECISION_CREDENTIAL"]
        self.assertNotIn("jev-api-key", values(self.site)["MODEL_CREDENTIAL_UNITS"])
        config = {"endpoint": "https://jev.invalid/v1", "model": "jev-fixture", "credential": "site-jev"}
        self.agent["jev"] = config
        self.assertNotIn("site-jev", values(self.site)["MODEL_CREDENTIAL_UNITS"])
        self.assertTrue(values(self.site)["DECISION_CREDENTIAL"].endswith("/credentials/site-jev"))
        self.assertEqual(decision_connection(self.agent), ({"endpoint": "https://jev.invalid/v1", "model": "jev-fixture",
                         "protocol": "jev", "credential_id": "task-decision-key"}, "site-jev"))
        self.agent["jev"] = {**config, "enabled": False}
        self.assertEqual(decision_connection(self.agent), baseline)
        self.assertEqual(values(self.site)["DECISION_CREDENTIAL"], baseline_credential)
        for change in ({"credential": "../site-jev"}, {"endpoint": "http://jev.invalid"},
                       {"model": ""}, {"api_key": "synthetic"}, {"enabled": "false"}):
            self.agent["jev"] = {**config, **change}
            with self.assertRaises(ValueError):
                values(self.site)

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

    def test_project_auto_preserves_a_legacy_connection_with_that_name(self):
        project = {"path": "lab/project", "remote": "https://gitlab.invalid/lab/project.git"}
        self.open_code["profiles"]["auto"] = {"model": "historic-model", "allowed_efforts": ["low"]}
        values(self.site)
        def parse(profile, effort):
            return parse_settings(json.dumps({"projects": {"42": {
                **project, "model_profile": profile, "reasoning_effort": effort}}}), self.site)
        self.assertEqual(parse("auto", "low")["projects"]["42"]["model_profile"], "auto")
        with self.assertRaises(ConfigError):
            parse("auto", "high")
        self.assertEqual(parse("Auto", "high")["projects"]["42"]["model_profile"], "Auto")
        del self.open_code["profiles"]["auto"]
        self.assertEqual(parse("auto", "high")["projects"]["42"]["model_profile"], "auto")

    def test_explicit_project_default_and_named_profile(self):
        project = {"path": "lab/project", "remote": "https://gitlab.invalid/lab/project.git"}
        for name in ("default", "review"):
            request = {"projects": {"42": {**project, "model_profile": name}}}
            result = parse_settings(json.dumps(request), self.site)
            self.assertEqual(result["projects"]["42"]["model_profile"], name)

    def test_model_settings_reject_mistyped_values_and_whitespace(self):
        self.agent["claude_code"] = {
            "binary": "/opt/fixtures/claude", "endpoint": "https://model.invalid/anthropic",
            "model": "flash-fixture", "output_tokens": 2048,
        }
        for backend in ("opencode", "claude_code"):
            for key, invalid in (("model", 123), ("model", "a b"), ("endpoint", 123),
                                 ("endpoint", "https://model.invalid/v1 bad"),
                                 ("endpoint", "https://model.invalid/v1\n"), ("credential", 123)):
                with self.subTest(backend=backend, key=key, value=invalid):
                    candidate = copy.deepcopy(self.site)
                    candidate["agent"][backend][key] = invalid
                    with self.assertRaisesRegex(ValueError, "endpoint or model|credential filename"):
                        values(candidate)

    def test_claude_named_connections_have_separate_models_credentials_and_project_defaults(self):
        self.agent["claude_code"] = {
            "binary": "/opt/fixtures/claude", "endpoint": "https://first.invalid", "model": "first",
            "vendor": "Lab", "output_tokens": 2048, "default_profile": "second",
            "profiles": {"second": {"endpoint": "https://second.invalid", "vendor": "DeepSeek", "model": "flash",
                                    "allowed_efforts": ["low", "high"], "credential": "second-key"}}}
        project = {"path": "lab/project", "remote": "https://gitlab.invalid/lab/project.git",
                   "backend": "claude-code", "model_profile": "second", "reasoning_effort": "high"}
        parsed = parse_settings(json.dumps({"projects": {"1": project}}), self.site)
        self.assertEqual(parsed["projects"]["1"], project)
        with self.assertRaises(ConfigError):
            parse_settings(json.dumps({"projects": {"1": {**project, "reasoning_effort": "max"}}}), self.site)
        models = model_profiles(self.agent, "claude_code", 9)
        self.assertEqual(models["second"]["model"], "flash")
        self.assertEqual(models["second"]["credential_id"], "claude-profile-second-key")
        self.assertEqual(model_credential_names(self.agent)["claude-profile-second-key"], "second-key")
        self.assertIn("LoadCredential=claude-profile-second-key:", values(self.site)["MODEL_CREDENTIAL_UNITS"])
        self.assertNotIn("profile", models["default"])
        self.agent["claude_code"]["profiles"]["second"]["vendor"] = "https://bad.invalid"
        with self.assertRaises(ValueError):
            values(self.site)

    def test_named_profile_credential_id_must_fit_the_filesystem(self):
        self.open_code["profiles"]["review"]["credential"] = "k" * (255 - len("opencode-"))
        values(self.site)
        self.open_code["profiles"]["review"]["credential"] += "k"
        with self.assertRaisesRegex(ValueError, "credential filename or identifier is too long"):
            values(self.site)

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
