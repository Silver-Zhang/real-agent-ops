"""Startup wiring tests: the service must refuse to half-enable checkouts."""

from __future__ import annotations

import tempfile
import unittest

from real_agent.__main__ import build_workspace_manager
from real_agent.config import Config, ConfigError
from real_agent.store import Store
from real_agent.workspace import WorkspaceManager


def _config(**overrides) -> Config:
    values = dict(webhook_secret="x")
    values.update(overrides)
    return Config(**values)


class BuildWorkspaceManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="real-agent-main-")
        self.store = Store(f"{self.tmp}/agent.sqlite3")

    def test_disabled_by_default(self):
        self.assertIsNone(build_workspace_manager(_config(), self.store))

    def test_enabling_without_a_cache_root_is_a_config_error(self):
        config = _config(workspace_root=f"{self.tmp}/workspaces")
        with self.assertRaises(ConfigError):
            build_workspace_manager(config, self.store)

    def test_enabling_without_a_baseline_source_is_refused(self):
        # The whole point: no source branch, no checkout. Guessing `main` would
        # review the wrong code, so the service refuses to start that way.
        config = _config(workspace_root=f"{self.tmp}/workspaces",
                         repo_cache_root=f"{self.tmp}/repos",
                         git_remote_template="https://gitlab.example.invalid/{project_path}.git")
        with self.assertRaises(ConfigError) as caught:
            build_workspace_manager(config, self.store)
        self.assertIn("baseline", str(caught.exception))

    def test_enabling_with_a_resolver_builds_a_manager(self):
        config = _config(workspace_root=f"{self.tmp}/workspaces",
                         repo_cache_root=f"{self.tmp}/repos",
                         git_remote_template="https://gitlab.example.invalid/{project_path}.git")
        manager = build_workspace_manager(config, self.store,
                                          baseline_resolver=lambda identity: None)
        self.assertIsInstance(manager, WorkspaceManager)

    def test_remote_template_needs_the_placeholder(self):
        config = _config(workspace_root=f"{self.tmp}/workspaces",
                         repo_cache_root=f"{self.tmp}/repos",
                         git_remote_template="https://gitlab.example.invalid/fixed.git")
        with self.assertRaises(ConfigError):
            build_workspace_manager(config, self.store,
                                    baseline_resolver=lambda identity: None)


if __name__ == "__main__":
    unittest.main()
