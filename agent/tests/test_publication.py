"""Real local Git updates with a simulated GitLab authorization and MR API."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from real_agent.gitlab import GitLabClient
from real_agent.publication import Publication, PublicationRefused, check_scope, confirm_interrupted, publish
from real_agent.worker_baseline import WorkerBaseline
from real_agent.workspace import GitRepositoryCache, MergeRequestBaseline, WorkspaceIdentity
from tests.gitsupport import Origin, git


class PublicationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.origin = Origin(self.root / "project", "sync/upstream-develop")
        self.base = self.origin.commit({"test[1].py": "old\n", "ignored.py": "old\n"})
        self.origin.push()
        self.ident = WorkspaceIdentity(1, "MergeRequest", 21)
        baseline = MergeRequestBaseline(1, 21, 1, self.origin.branch, self.base)
        cache = GitRepositoryCache(self.root / "cache", user_name="Site Bot", user_email="bot@git.example")
        self.source = WorkerBaseline.prepare(cache, self.ident, baseline, self.origin.url)
        (self.origin.work / "test[1].py").write_text("new\n")
        (self.origin.work / "ignored.py").write_text("private scratch\n")
        (self.root / "changes.patch").write_text(git("diff", "--binary", cwd=self.origin.work).stdout)
        self.task = {"note_id": 55, "author_id": 3}
        self.writes = []
        self.client = GitLabClient("https://gitlab.example.invalid", "fixture", transport=self.transport)

    def transport(self, method, url, headers, payload, timeout):
        if url.endswith("/members/all/3"):
            response = {"id": 3, "state": "active", "access_level": 30}
        elif url.endswith("/merge_requests/21"):
            response = {"iid": 21, "state": "opened", "source_project_id": 1, "target_project_id": 1,
                        "sha": self.base, "source_branch": self.origin.branch,
                        "web_url": "https://gitlab.example.invalid/lab/synthetic/-/merge_requests/21"}
        elif method == "POST" and url.endswith("/merge_requests"):
            data = json.loads(payload)
            self.writes.append(data)
            response = {"iid": 22, "draft": True, "source_project_id": 1, "target_project_id": 1, **data}
        else:
            self.fail(f"unexpected operation {method} {url}")
        return 200, json.dumps(response).encode()

    def run_publish(self, mode="source", **draft):
        proposal = Publication.parse(mode=mode, message="修复验证\n\nAdd the missing case.", files=["test[1].py"], **draft)
        return publish(self.client, self.source, self.root, self.task, mode, proposal)

    def test_source_push_uses_agent_message_and_only_selected_files(self):
        result = self.run_publish()
        sha = git("rev-parse", self.origin.branch, cwd=self.origin.bare).stdout.strip()
        self.assertEqual(result["commit"], sha)
        identity = git("show", "-s", "--format=%an <%ae>|%cn <%ce>", sha, cwd=self.origin.bare).stdout.strip()
        self.assertEqual(identity, "Site Bot <bot@git.example>|Site Bot <bot@git.example>")
        self.assertEqual(git("show", "-s", "--format=%P", sha, cwd=self.origin.bare).stdout.strip(), self.base)
        self.assertEqual(git("show", "-s", "--format=%B", sha, cwd=self.origin.bare).stdout.strip(),
                         "修复验证\n\nAdd the missing case.")
        self.assertEqual(git("show", f"{sha}:test[1].py", cwd=self.origin.bare).stdout, "new\n")
        self.assertEqual(git("show", f"{sha}:ignored.py", cwd=self.origin.bare).stdout, "old\n")
        self.assertEqual(git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=self.origin.bare).stdout.strip(),
                         self.origin.branch)
        self.assertEqual(self.writes, [])

    def test_scope_and_recovery_after_a_successful_push_without_receipt(self):
        plan = Publication.parse(mode="source", message="edit", files=["test[1].py"])
        for denied in ("post a review", 'publish-source: ["other"]', 'publish-draft: ["test[1].py"]'):
            with self.assertRaises(PublicationRefused):
                check_scope(denied, "source", plan)
        check_scope('publish-source: ["test[1].py"]\n@real-agent publish this file', "source", plan)
        published = self.run_publish()
        intent = json.loads((self.root / "PUBLICATION-REVIEW.json").read_text())
        def confirmed():
            return confirm_interrupted(self.source.cache, self.origin.url, intent, self.task, self.source.mr)
        self.assertEqual(confirmed()["commit"], published["commit"])
        git("fetch", self.origin.url, self.origin.branch, cwd=self.origin.work)
        git("reset", "--hard", "FETCH_HEAD", cwd=self.origin.work)
        tip = self.origin.commit({"later": "next"})
        self.origin.push()
        self.assertEqual(confirmed()["commit"], published["commit"])
        self.assertEqual(git("rev-parse", self.origin.branch, cwd=self.origin.bare).stdout.strip(), tip)
        git("update-ref", "refs/heads/" + self.origin.branch, self.base, cwd=self.origin.bare)
        self.assertIsNone(confirmed())

    def test_draft_uses_agent_title_and_description_with_original_source_as_target(self):
        result = self.run_publish("draft", title="Exercise the new case", description="Verified with the focused test.")
        self.assertTrue(result["draft_mr"].endswith("/22"))
        self.assertEqual(git("rev-parse", self.origin.branch, cwd=self.origin.bare).stdout.strip(), self.base)
        self.assertEqual(git("rev-parse", "real-agent/note-55", cwd=self.origin.bare).stdout.strip(), result["commit"])
        self.assertEqual(self.writes, [{"title": "Draft: Exercise the new case",
                                       "description": "Verified with the focused test.",
                                       "source_branch": "real-agent/note-55", "target_branch": self.origin.branch}])

    def test_lease_refuses_concurrent_rewind_even_after_preflight(self):
        real_run = subprocess.run
        older = git("rev-parse", f"{self.base}^", cwd=self.origin.bare).stdout.strip()

        def rewind_before_push(args, **kwargs):
            if "push" in args:
                git("update-ref", "refs/heads/" + self.origin.branch, older, self.base, cwd=self.origin.bare)
            return real_run(args, **kwargs)

        with mock.patch("real_agent.publication.subprocess.run", side_effect=rewind_before_push):
            with self.assertRaisesRegex(PublicationRefused, "branch moved"):
                self.run_publish()
        self.assertEqual(git("rev-parse", self.origin.branch, cwd=self.origin.bare).stdout.strip(), older)
        self.assertFalse((self.root / "PUBLICATION-REVIEW.json").exists())
        self.assertEqual(self.writes, [])

    def test_publish_request_has_only_current_source_and_draft_modes(self):
        with self.assertRaisesRegex(PublicationRefused, "choose source"):
            Publication.parse(mode="merge", message="message", files=["test.py"])
        with self.assertRaisesRegex(PublicationRefused, "Draft MR fields"):
            Publication.parse(mode="source", message="message", files=["test.py"], title="create a draft")

    def test_author_without_current_developer_access_cannot_publish(self):
        with mock.patch.object(self.client, "project_member_has_role", return_value=False):
            with self.assertRaisesRegex(PublicationRefused, "Developer access"):
                self.run_publish()
        self.assertEqual(git("rev-parse", self.origin.branch, cwd=self.origin.bare).stdout.strip(), self.base)
        self.assertFalse((self.root / "PUBLICATION-REVIEW.json").exists())
