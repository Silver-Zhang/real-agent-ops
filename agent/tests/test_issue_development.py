"""Issue delegation uses the verified upstream checkout and a separately leased fork branch."""
from dataclasses import asdict
from pathlib import Path
import json
import tempfile
import unittest
from unittest import mock

from real_agent import issue_development as dev
from real_agent.broker import TaskManager, decode_result, encode_result
from real_agent.executor import ExecutionResult, ExecutionStatus
from real_agent.gitlab import GitLabClient, GitLabError
from real_agent.publication import Publication, PublicationRefused, _git_commit
from real_agent.task_routing import RouteError
from real_agent.worker_baseline import WorkerBaseline
from real_agent.workspace import GitRepositoryCache, MergeRequestBaseline, WorkspaceIdentity
from tests.gitsupport import Origin, git


class IssueDevelopmentTests(unittest.TestCase):
    def setUp(self):
        self.client = mock.Mock(spec=GitLabClient)
        self.client.base_url = "https://gitlab.invalid"
        self.client.project_member_has_role.return_value = True
        self.client.token_user_id.return_value = 11
        self.task = dict(note_id=19, project_id=9, noteable_iid=1, author_id=7, discussion_id="abc",
                         body="@agent 修复问题并运行测试，在你的仓库建分支，向上游默认分支提一个 MR。")
        self.project = {"path": "lab/RMC", "issue_fork_project_id": 10, "allow_forks": True,
                        "issue_target_branches": ["stable"]}
        self.upstream = {"id": 9, "path_with_namespace": "lab/RMC", "visibility": "private", "default_branch": "main",
                         "issues_access_level": "enabled", "repository_access_level": "enabled",
                         "merge_requests_access_level": "enabled"}
        self.fork = {"id": 10, "namespace": {"kind": "user"}, "owner": {"id": 11}, "forked_from_project": {"id": 9},
                     "shared_with_groups": [], "visibility": "private"}
        self.note = {"id": 19, "author": {"id": 7}, "body": self.task["body"], "noteable_type": "Issue", "noteable_iid": 1}
        self.head = "a" * 40
        self.context = {"related_merge_requests": []}
        self.client._read_issue.return_value = {"project_id": 9, "iid": 1, "confidential": False}
        self.client._fork_source.return_value = ("agent/RMC", self.client.base_url + "/agent/RMC.git")
        self.client._issue_get.side_effect = self.get

    def get(self, pid, path, kind, deadline):
        if not path:
            return {9: self.upstream, 10: self.fork}[pid]
        if path.startswith("/repository/branches/"):
            return {"name": path.split("/")[-1], "commit": {"id": self.head}}
        if path == "/members/all?per_page=100&page=1":
            return [{"id": 11}]
        if path == "/issues/1/discussions/abc":
            return {"id": "abc", "notes": [self.note]}
        raise AssertionError((pid, path))

    def resolve(self, **kwargs):
        return dev.resolve_source(self.client, self.task, self.project, self.context, None, **kwargs)

    def test_default_uses_current_tip_and_explicit_target_must_be_enrolled(self):
        scope, pin, job = self.resolve()
        self.assertEqual((scope.key, pin.head_sha, job["target_branch"], job["fork"]), ("9:Issue:1", self.head, "main", 10))
        self.task["body"] = "@agent 请修改后向 stable 分支提 MR"
        self.assertEqual(self.resolve()[1].source_branch, "stable")
        self.task["body"] = "@agent 修复后合入 stable，提一个 MR。"
        self.assertEqual(self.resolve()[1].source_branch, "stable")
        self.task["body"] = "@agent 请修改后向 unknown 提 MR"
        with self.assertRaises(RouteError):
            self.resolve()
        self.task["body"] = "@agent Look into calc.cpp and create a draft MR targeting stable."
        self.assertEqual(self.resolve()[1].source_branch, "stable")
        self.task["body"] = "@agent 修复以后向 lab/RMC 默认分支提一个 MR。"
        self.assertEqual(self.resolve()[1].source_branch, "main")
        self.client.project_member_has_role.return_value = False
        self.assertIsNone(self.resolve())

    def test_only_authors_active_request_can_authorize_new_draft(self):
        for body in ("@a 不要基于 !4 提一个 MR", "@a 如果 !4 未合并就提一个 MR",
                     "@a Do not base on !4 to create a draft MR.", "@a 提一个 MR，不开新 MR。",
                     "@a 不提一个 Draft MR", "@a 修复问题，不开合并请求", "@a 修复并提一个 MR。暂缓push。",
                     "@a Fix the parser bug based on the open draft MR !7 and run tests.",
                     "@a Do not submit this upstream; fix it and create a draft MR.",
                     "@a Don’t publish; create a draft MR.", "@a Fix it, don't open a draft MR.",
                     "@a 修复并提一个 MR。暂缓推送。", "@a 不推送。修改并提 MR。", "@a 不要提 MR", "@a 解释一下\n> 请提 MR", "@a 例如创建 MR",
                     "@a 修复并提一个 MR。先别新建 MR，先给方案。",
                     "@a 修复并提一个 MR。暂不提一个 MR。", "@a 请解释如何提 MR",
                     "@a 先给方案\n```\nopen a draft MR\n```", '@a 请解释“新建一个 MR”',
                     "@a Can you explain whether to create a merge request?"):
            with self.subTest(body=body):
                self.assertFalse(dev.explicit_draft(body))
        for body in ("@a 修复不稳定的测试并提一个 Draft MR。", "@a 分别修复两个问题并提一个 Draft MR。",
                     "@a 修复无法识别 MR 编号的问题，并提一个 Draft MR。", "@a 修复权限级别错误并向默认分支提 MR。",
                     "@a 修改完成后提一个MR进行合并。", "@a Create a draft merge request.", "@a 只提交 calc.cpp 的修改，提一个 Draft MR。",
                     "@a Fix the bug so it does not create a temp file, and create a draft MR.", self.task["body"]):
            self.assertTrue(dev.explicit_draft(body))

    def test_ambiguous_related_mrs_and_selected_mr_do_not_change_destination(self):
        self.context["related_merge_requests"] = [{"reference": "!1"}, {"reference": "!7"}]
        self.task["body"] = "@agent 继续改那个 MR"
        with self.assertRaises(RouteError) as refused:
            self.resolve()
        self.assertNotIn("!7", str(refused.exception))
        self.upstream["visibility"] = "public"
        with self.assertRaisesRegex(RouteError, "!1.*!7"):
            self.resolve()
        self.task["body"] = "@agent 基于 !7 修改"
        pin = MergeRequestBaseline(9, 7, 9, "topic", self.head)
        self.client.baseline.return_value = pin
        identity, pin, job = self.resolve()
        self.assertEqual((identity.iid, pin, job["source_mr"], job["target_branch"]), (7, self.client.baseline.return_value, 7, "main"))
        self.client.baseline.assert_called_once_with(identity, allow_forks=True, require_diff=True,
                                                      require_current_head=True, use_target_mr_ref=True, deadline=None)
        self.task["body"] = "@agent 继续改那个 MR"
        self.context["related_merge_requests"] = [{"reference": "!7"}]
        self.assertEqual(self.resolve()[0], identity)

    def test_publish_rechecks_actor_note_fork_ownership_audience_and_target_tip(self):
        _, _, job = self.resolve()
        def check():
            return dev.fork_destination(self.client, self.task, self.project, job, None)
        destination, bot = check()
        self.assertEqual((bot, destination["expected"], destination["branch"]), (11, "", "real-agent/issue-1-note-19"))
        for value, change in ((self.fork, {"visibility": "public"}), (self.fork, {"owner": {"id": 99}}),
                              (self.fork, {"forked_from_project": {"id": 8}}), (job, {"fork": 17}),
                              (self.note, {"body": "撤销委托"}), (job, {"target_sha": "b" * 40}),
                              (self.project, {"issue_fork_project_id": 9})):
            with self.subTest(change=change), mock.patch.dict(value, change), self.assertRaises(PublicationRefused):
                check()
        with mock.patch.dict(job, {"target_branch": "stable"}), mock.patch.dict(self.project, {"issue_target_branches": []}):
            with self.assertRaisesRegex(PublicationRefused, "准入"):
                check()
        with mock.patch.dict(self.upstream, {"visibility": "public", "merge_requests_access_level": "private"}), \
                mock.patch.dict(self.fork, {"visibility": "public"}):
            with self.assertRaisesRegex(PublicationRefused, "可见"):
                check()
        self.client._read_issue.return_value["confidential"] = True
        with self.assertRaisesRegex(PublicationRefused, "机密"):
            check()
        self.client._read_issue.return_value["confidential"] = False
        self.client.project_member_has_role.return_value = False
        with self.assertRaisesRegex(PublicationRefused, "权限"):
            check()

    def test_local_workspace_does_not_authorize_a_publication_proposal(self):
        self.task["body"] = "@agent 修改问题并运行测试，先不推送。"
        _, _, development = self.resolve()
        self.client.reset_mock()
        with self.assertRaisesRegex(PublicationRefused, "未明确授权"):
            dev.publish_development(self.client, None, None, self.task, self.project, development, {}, None)
        self.client._issue_get.assert_not_called()

    def test_followup_uses_bound_mr_and_local_only_cannot_authorize_a_push(self):
        binding = {"fork": 10, "project": 9, "target_branch": "main", "branch": "real-agent/issue-1-note-10",
                   "commit": self.head, "mr_iid": 4, "issue": 1}
        mr = {"source_project_id": 10, "target_project_id": 9, "source_branch": binding["branch"],
              "target_branch": "main", "state": "opened", "author": {"id": 11}, "iid": 4, "sha": self.head}
        self.client._issue_get.side_effect = lambda pid, path, kind, deadline: (
            mr if path == "/merge_requests/4" else self.get(pid, path, kind, deadline))
        self.client.baseline.return_value = MergeRequestBaseline(9, 4, 9, "topic", self.head)
        self.task["body"] = "@agent 补一条测试并更新现有 MR"
        self.assertEqual(self.resolve(binding=binding)[2]["binding"], binding)
        for text in ("@agent Add a regression test to the open draft MR", "@agent 补一条测试验证不同提交 SHA，并更新现有 MR。",
                     "@agent Add a regression test to the open MR", "@agent 补一条测试，更新 MR", "@agent 补一条测试，只校验本地解析逻辑。"):
            self.task["body"] = text
            self.assertEqual(self.resolve(binding=binding)[2]["binding"], binding)
        for text in ("@agent 补一条测试，不提 Draft MR", "@agent 补一条测试，先别push", "@agent Add a test without pushing", "@agent 补一条测试，暂缓推送",
                     "@agent Add a test without opening a draft MR.", "@agent 仅在本地补一个测试", "@agent 仅在本地改代码并补一个测试", "@agent Add the test locally only"):
            self.task["body"] = text
            delivery = self.resolve(binding=binding)[2]
            self.assertFalse(dev.draft_allowed(delivery))
            self.assertNotIn("binding", delivery)
        for text in ("@agent 修复后创建一个新的 Draft MR", "@agent Create a new draft merge request.",
                     "@agent Fix the parser and create another draft MR.", "@agent Open a separate merge request."):
            self.task["body"] = text
            with self.subTest(text=text):
                delivery = self.resolve(binding=binding)[2]
                self.assertTrue(dev.draft_allowed(delivery))
                self.assertNotIn("binding", delivery)
        for text in ("@agent Create a separate branch and add a test.", "@agent 另建一个分支，补一条测试。"):
            self.task["body"] = text
            delivery = self.resolve(binding=binding)[2]
            self.assertFalse(dev.draft_allowed(delivery))
            self.assertNotIn("binding", delivery)
        for statement in ("不向默认分支提 MR", "别向远端推送", "不能提 MR", "不需要提 MR", "不更新现有 MR",
                          "别直接推送", "千万别提 Draft MR", "暂时别推送", "别更新 MR",
                          "不要更新 !4", "不更新 !4", "do not update !4", "不更新已交付 MR",
                          "不开一个 Draft MR", "不开新 MR", "不开 MR", "不开合并请求"):
            self.task["body"] = "@agent 补一条测试，" + statement
            with self.subTest(statement=statement):
                delivery = self.resolve(binding=binding)[2]
                self.assertFalse(dev.draft_allowed(delivery))
                self.assertNotIn("binding", delivery)
                self.assertFalse(dev.draft_allowed(self.resolve()[2]))
        for statement in ("修复公开 MR 列表", "修复重开 MR 后的状态", "修复后提一个 MR"):
            self.task["body"] = "@agent " + statement
            self.assertEqual(dev.draft_allowed(self.resolve()[2]), statement == "修复后提一个 MR")
        for statement in ("修复公开 MR 列表", "修复重开 MR 后的状态", "修复解析器的一个新问题并跑测试",
                          "修复更新 MR 列表的显示问题", "更新 MR 页面中的状态文本",
                          "Add a feature and run tests", "增加解析器并运行单元测试"):
            self.task["body"] = "@agent " + statement
            with self.subTest(statement=statement):
                delivery = self.resolve(binding=binding)[2]
                self.assertFalse(dev.draft_allowed(delivery))
                self.assertNotIn("binding", delivery)
        for statement in ("修复 !4 的边界错误", "请在同一修复分支修改求和", "请补一条边界测试",
                          "Please add a regression test", "Update the existing MR"):
            self.task["body"] = "@agent " + statement
            self.assertEqual(self.resolve(binding=binding)[2]["binding"], binding)
        self.task["body"] = "@agent 补一条测试"
        mr["state"] = "merged"
        with self.assertRaisesRegex(RouteError, "合并"):
            self.resolve(binding=binding)

    def test_lost_creation_receipt_is_recovered_from_exact_author_source_target_and_head(self):
        receipt = {"project": 9, "fork": 10, "issue": 1, "branch": "real-agent/issue-1-note-19",
                   "target_branch": "main", "expected": "", "commit": self.head}
        mr = {"source_project_id": 10, "target_project_id": 9, "source_branch": receipt["branch"],
              "target_branch": "main", "state": "opened", "draft": True, "author": {"id": 11}, "iid": 3, "sha": self.head}
        plan = Publication("Fix sum", ("calc.py",), "Fix sum", "Regression passed")
        self.client._issue_get.side_effect = [[], [mr], mr, [{**mr, "author": {"id": 23}}]]
        with mock.patch.object(dev, "_api", side_effect=GitLabError("response lost")) as create:
            with self.assertRaises(GitLabError):
                dev.read_or_create_mr(self.client, receipt, 11, "lab/RMC", plan, None)
            self.assertEqual(dev.read_or_create_mr(self.client, receipt, 11, "lab/RMC", plan, None)["mr_iid"], 3)
            with self.assertRaises(PublicationRefused):
                dev.read_or_create_mr(self.client, receipt, 11, "lab/RMC", plan, None)
            self.assertEqual(create.call_count, 1)

    def test_terminal_refusal_records_intent_and_allows_cleanup_but_transient_loss_keeps_fence(self):
        manager = object.__new__(TaskManager)
        manager.projects = {"9": {**self.project, "allow_issue_tasks": True, "allow_issue_development": True}}
        manager.repo_cache, manager.gitlab = mock.Mock(), self.client
        manager.verify_artifact = mock.Mock()
        _, baseline, development = self.resolve()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "PUBLICATION-REVIEW.json"
            marker.write_text(json.dumps({"project": 9, "issue": 1, "fork": 10, "note": 19, "mr": 1, "expected": "",
                                          "branch": "real-agent/issue-1-note-19", "commit": self.head}))
            state = {"request": {"task": self.task, "baseline": asdict(baseline)}, "issue_development": development,
                     "status": "publishing", "issue_publication_plan": {},
                     "issue_result": encode_result(ExecutionResult(status=ExecutionStatus.SUCCEEDED, body="tested"))}
            with mock.patch("real_agent.broker.publish_development", side_effect=GitLabError("unavailable", status=503)):
                self.assertTrue(manager.finish_issue_publication(root, state).metadata["issue_publication_pending"])
            self.assertEqual(state["status"], "publishing")
            self.assertTrue(marker.is_file())
            with mock.patch("real_agent.broker.publish_development", side_effect=GitLabError("forbidden", status=403)):
                result = manager.finish_issue_publication(root, state)
            self.assertTrue(result.metadata["issue_publication_refused"])
            self.assertFalse(marker.exists())
            persisted = json.loads((root / "state.json").read_text())
            self.assertEqual(persisted["status"], "completed")
            self.assertEqual(decode_result(persisted["result"]).metadata["publication"]["status"], "unconfirmed")
            self.assertEqual(persisted["publication_receipt"]["commit"], self.head)

    def test_real_git_lease_uses_only_the_fork_and_rejects_branch_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            up, fork = Origin(root / "up"), Origin(root / "fork")
            source_sha = up.head
            (up.work / "result.txt").write_text("verified output\n")
            git("add", "result.txt", cwd=up.work)
            (root / "changes.patch").write_text(git("diff", "--cached", "--binary", cwd=up.work).stdout)
            baseline = MergeRequestBaseline(9, 1, 9, up.branch, source_sha)
            source = WorkerBaseline.prepare(GitRepositoryCache(root / "cache"), WorkspaceIdentity(9, "Issue", 1),
                                            baseline, up.url)
            dest = {"remote": fork.url, "expected": "", "fork": 10, "issue": 1}
            plan = Publication("Deliver fixture", ("result.txt",), "Fixture", "Tests passed")
            branch = "real-agent/issue-1-note-19"
            commit = _git_commit(source, root, plan, branch, 19, destination=dest)
            self.assertEqual(git("ls-remote", "--heads", fork.url, branch, cwd=root).stdout.split()[0], commit)
            self.assertEqual(git("ls-remote", "--heads", up.url, branch, cwd=root).stdout, "")
            self.assertEqual(git("ls-remote", "--heads", up.url, up.branch, cwd=root).stdout.split()[0], source_sha)
            self.assertEqual(json.loads((root / "PUBLICATION-REVIEW.json").read_text())["fork"], 10)
            with self.assertRaisesRegex(PublicationRefused, "already exists"):
                _git_commit(source, root, plan, branch, 19, destination=dest)
