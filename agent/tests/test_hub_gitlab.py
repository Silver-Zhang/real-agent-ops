from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from real_agent.hub_gitlab import HubGitLab


class HubGitLabTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.task = SimpleNamespace(project_id=98, author_id=1, note_id=500_000_000_000_001,
                                    body='{"current_goal": "请更新 #7。"}', mode="live")
        self.client = Mock()
        self.client.token_user_id.return_value = 17
        self.client.project_member_has_role.return_value = True
        self.tools = HubGitLab(self.client, self.task, self.directory, ["issue_create", "issue_update"], goal="请更新 #7。")

    def test_update_uses_the_original_goal_from_the_worker_envelope(self):
        self.client._read_issue.return_value = {"iid": 7, "confidential": False, "title": "Updated"}
        self.tools.submit_issue = Mock(return_value={})
        self.assertEqual(self.tools.command({"action": "issue_update", "id": 7, "title": "Updated"})["iid"], 7)
        self.tools.submit_issue.assert_called_once()

    def test_update_grant_is_restricted_to_the_named_project_issue(self):
        with self.assertRaisesRegex(ValueError, "one Issue number"):
            self.tools.command({"action": "issue_update", "id": 8, "title": "Wrong object"})
        self.client.metadata_request.assert_not_called()
        self.client.project_member_has_role.return_value = False
        with self.assertRaisesRegex(ValueError, "no longer"):
            self.tools.command({"action": "issue", "id": 7})
        self.client._read_issue.assert_not_called()

    def test_lost_create_receipt_reads_back_one_issue_without_repeating_the_write(self):
        fields = {"action": "issue_create", "title": "A project issue", "description": "A summary"}
        marker = f"<!-- real-hub-task:{self.task.note_id} -->"
        item = {"iid": 9, "project_id": 98, "author": {"id": 17}, "title": "A project issue",
                "description": "A summary\n\n" + marker, "confidential": False, "web_url": "https://gitlab.test/issues/9"}
        self.tools.submit_issue = Mock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            self.tools.command(fields)
        self.client._issue_get.return_value = [item]
        self.client._read_issue.return_value = item
        settled = self.tools.receipt()
        self.assertEqual(settled, {"kind": "issue", "iid": 9, "url": item["web_url"], "status": "confirmed"})
        self.assertEqual(self.tools.command(fields), settled)
        self.tools.submit_issue.assert_called_once()
