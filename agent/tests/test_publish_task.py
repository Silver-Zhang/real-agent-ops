import base64
from pathlib import Path
import unittest
from urllib.parse import unquote

from tools.publish_task import approved_paths, draft
from real_agent.workspace import MergeRequestBaseline


BASE = "a" * 40
NEXT = "b" * 40
PATH = "tests/execute.py"
MR_URL = "https://gitlab.example.test/user/repo/-/merge_requests/21"


class PublishFixture:
    def __init__(self):
        self.base = BASE
        self.commit = None
        self.mr = None
        self.writes = []

    def request(self, route, *, method="GET", data=None, query=None, missing=False):
        endpoint = unquote(route).removeprefix("/projects/468/")
        if method == "POST":
            self.writes.append(data)
            if endpoint == "repository/commits":
                self.commit = {"id": NEXT, "parent_ids": [data["start_sha"]], "message": data["commit_message"]}
                return self.commit
            if endpoint == "merge_requests":
                self.mr = {"iid": 22, "draft": True, "source_project_id": 468, "target_project_id": 468,
                           "sha": NEXT, "web_url": MR_URL[:-2] + "22", **data}
                return self.mr
        if endpoint == "merge_requests/21":
            return {"iid": 21, "state": "opened", "source_branch": "sync/work", "sha": self.base,
                    "source_project_id": 468, "target_project_id": 468, "web_url": MR_URL}
        if endpoint == "merge_requests/22":
            return self.mr
        if endpoint == "merge_requests":
            return [self.mr] if self.mr else []
        if endpoint == "repository/branches/sync/work":
            return {"commit": {"id": self.base}}
        if endpoint == "repository/branches/real-agent/note-123":
            return {"commit": self.commit} if self.commit else None
        if endpoint == f"repository/commits/{NEXT}/diff":
            return [{"old_path": PATH, "new_path": PATH}]
        if endpoint == f"repository/files/{PATH}":
            data = b"new\n" if query["ref"] == NEXT else b"old\n"
            return {"content": base64.b64encode(data).decode(), "execute_filemode": False}
        raise AssertionError(f"unhandled {method} {endpoint}")


class TestPublishTask(unittest.TestCase):
    def setUp(self):
        self.baseline = MergeRequestBaseline(468, 21, 468, "sync/work", BASE)
        self.updates = {PATH: (b"new\n", False)}

    def test_preview_and_idempotent_publish_to_new_branch_and_source_mr(self):
        api = PublishFixture()
        preview = draft(api, self.baseline, 123, 124, self.updates)
        self.assertEqual(preview["paths"], [PATH])
        self.assertFalse(api.writes)
        result = draft(api, self.baseline, 123, 124, self.updates, apply=True)
        self.assertEqual(result["commit"], NEXT)
        self.assertEqual(result, draft(api, self.baseline, 123, 124, self.updates, apply=True))
        commit, mr = api.writes
        self.assertEqual(commit["branch"], "real-agent/note-123")
        self.assertEqual(commit["start_sha"], BASE)
        self.assertFalse(commit["force"])
        self.assertEqual(mr["target_branch"], "sync/work")
        self.assertIn(MR_URL + "#note_124", mr["description"])

    def test_rejects_stale_base_or_unapproved_mode_changes_before_writing(self):
        api = PublishFixture()
        api.base = NEXT
        with self.assertRaisesRegex(ValueError, "MR moved"):
            draft(api, self.baseline, 123, 124, self.updates, apply=True)
        api.base = BASE
        with self.assertRaisesRegex(ValueError, "file mode"):
            draft(api, self.baseline, 123, 124, {PATH: (b"new\n", True)}, apply=True)
        self.assertFalse(api.writes)

    def test_paths_are_exact_relative_names(self):
        self.assertEqual(approved_paths([PATH, PATH]), [PATH])
        for bad in (str(Path("/") / PATH), "tests/../.git/config", "tests//execute.py", "tests/bad\npath"):
            with self.assertRaises(ValueError):
                approved_paths([bad])
