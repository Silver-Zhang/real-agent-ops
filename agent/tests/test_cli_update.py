import base64
import json
import unittest
from unittest.mock import Mock, call, patch
from urllib.parse import parse_qs, urlsplit

from tools.update_cli import propose, scheduled_project


class CLIUpdateProposalTests(unittest.TestCase):
    def setUp(self):
        self.gitlab = Mock()
        self.gitlab.project_id = 41
        self.base = "1" * 40
        self.head = "3" * 40
        self.path = "agent/real_agent/opencode.lock.json"
        self.lock = {"version": "1.19.6", "binary_sha256": "2" * 64}

    def propose(self):
        return propose(self.gitlab, "main", self.base, "opencode", "OpenCode", self.path, self.lock)

    def test_proposal_writes_only_the_expected_lock_and_targets_default_branch(self):
        fork = {"iid": 9, "state": "closed", "source_project_id": 42}
        self.gitlab.request.side_effect = [[fork], None, {}, {"iid": 10, "state": "opened"}]
        self.assertEqual(self.propose()["iid"], 10)
        calls = self.gitlab.request.call_args_list
        branch = "automation/cli/opencode-1.19.6"
        self.assertEqual(parse_qs(urlsplit(calls[0].args[1]).query),
                         {"state": ["all"], "source_branch": [branch], "target_branch": ["main"]})
        commit = calls[2].args[2]
        self.assertEqual(calls[2].args[:2], ("POST", "/repository/commits"))
        self.assertEqual((commit["branch"], commit["start_sha"]), (branch, self.base))
        self.assertEqual(commit["actions"], [
            {"action": "update", "file_path": self.path, "content": json.dumps(self.lock, indent=2) + "\n"}
        ])
        self.assertEqual(calls[3].args[:2], ("POST", "/merge_requests"))
        self.assertEqual(calls[3].args[2]["source_branch"], branch)
        self.assertEqual(calls[3].args[2]["target_branch"], "main")

    def test_already_proposed_release_is_not_reopened(self):
        existing = {"iid": 10, "state": "closed", "source_project_id": 41}
        self.gitlab.request.return_value = [{**existing, "iid": 11, "source_project_id": 42}, existing]
        self.assertEqual(self.propose(), existing)
        self.assertEqual(self.gitlab.request.call_count, 1)

    def test_retry_after_commit_uses_the_existing_lock(self):
        contents = base64.b64encode((json.dumps(self.lock, indent=2) + "\n").encode()).decode()
        branch = {"commit": {"id": self.head}}
        comparison = self.lock_comparison()
        self.gitlab.request.side_effect = [[], branch, comparison, {"content": contents},
                                           {"iid": 10, "state": "opened"}]
        self.assertEqual(self.propose()["iid"], 10)
        calls = self.gitlab.request.call_args_list
        self.assertEqual(parse_qs(urlsplit(calls[2].args[1]).query), {"from": [self.base], "to": [self.head]})
        self.assertEqual(parse_qs(urlsplit(calls[3].args[1]).query), {"ref": [self.head]})
        posts = [item.args[1] for item in calls if item.args[0] == "POST"]
        self.assertEqual(posts, ["/merge_requests"])
        self.gitlab.reset_mock()
        self.gitlab.request.side_effect = [[], branch, comparison, {"content": base64.b64encode(b"{}").decode()}]
        with self.assertRaisesRegex(ValueError, "different lock"):
            self.propose()
        self.assertEqual(self.gitlab.request.call_count, 4)

    def lock_comparison(self):
        return {"compare_timeout": False, "commits": [{"id": self.head}], "diffs": [
            {"old_path": self.path, "new_path": self.path, "a_mode": "100644", "b_mode": "100644",
             "diff": "lock content diff"},
        ]}

    def test_retry_rejects_an_unverified_branch_diff(self):
        comparison = self.lock_comparison()
        diff = comparison["diffs"][0]
        bad_comparisons = (
            {"diffs": [diff, {"old_path": "extra", "new_path": "extra"}]},
            {"diffs": [{**diff, "b_mode": "100755"}]},
            {"compare_timeout": True},
            {"commits": [{"id": self.head}, {"id": "4" * 40}]},
        )
        for changes in bad_comparisons:
            with self.subTest(changes=changes):
                self.gitlab.reset_mock()
                self.gitlab.request.side_effect = [[], {"commit": {"id": self.head}}, {**comparison, **changes}]
                with self.assertRaisesRegex(ValueError, "does not contain only the lock update"):
                    self.propose()
                self.assertEqual(self.gitlab.request.call_count, 3)

    @patch("tools.update_cli.GitLab")
    def test_proposals_are_bound_to_the_protected_scheduled_head(self, client):
        env = {"CI_PIPELINE_SOURCE": "schedule", "CI_COMMIT_REF_PROTECTED": "true", "CI_DEFAULT_BRANCH": "main",
               "CI_COMMIT_BRANCH": "main", "CI_COMMIT_SHA": self.base, "CI_API_V4_URL": "https://gitlab.invalid/api/v4",
               "CI_PROJECT_ID": "41", "RA_CLI_UPDATE_TOKEN": "fixture-update-token"}
        client.return_value.request.return_value = {"commit": {"id": self.base}}
        selected, branch, base = scheduled_project(env)
        self.assertEqual((selected, branch, base), (client.return_value, "main", self.base))
        self.assertEqual(selected.request.call_args, call("GET", "/repository/branches/main"))
        for key, value in (("CI_PIPELINE_SOURCE", "push"), ("CI_COMMIT_REF_PROTECTED", "false"),
                           ("CI_COMMIT_BRANCH", "feature")):
            with self.assertRaisesRegex(ValueError, "protected default branch"):
                scheduled_project({**env, key: value})
        selected.request.return_value = {"commit": {"id": "3" * 40}}
        with self.assertRaisesRegex(ValueError, "branch moved"):
            scheduled_project(env)
