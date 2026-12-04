"""Pinned review delivery, durable progress and original-thread summary receipts."""

from dataclasses import replace
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from real_agent.executor import ExecutionArtifacts, ExecutionResult
from real_agent.gitlab import GitLabClient, GitLabError, GitLabMCP, GitLabReplyRefused, MCP_NOTE_MAX_LENGTH
from real_agent.ingress import Ingress
from real_agent.retention import Retention
from real_agent.worker import Worker
from tests.support import DISCUSSION_A, encoded, headers, make_config, make_store, note_payload


REFS = {key: ch * 40 for key, ch in zip(("base_sha", "start_sha", "head_sha"), "abc")}
FINDINGS = [
    {"path": "now.cpp", "old_path": "old.cpp", "new_path": "now.cpp", "line": 10, "side": "new",
     "title": "Missing assignment", "body": "Assign the value.", "evidence": "Caller reads the result."},
    {"path": "deleted.cpp", "old_path": "deleted.cpp", "new_path": "deleted.cpp", "line": 2, "side": "old",
     "title": "Removed guard", "body": "Keep the condition.", "evidence": "Caller passes zero."},
]


class ReviewGitLab:
    """A local GitLab discussion fixture using the real REST parser and Worker state machine."""
    def __init__(self):
        self.posts = []
        self.discussions = []
        self.reply_bodies = []
        self.current_refs = REFS.copy()
        self.visible = True

    def rest(self, method, url, headers, body, timeout):
        assert method == "GET"
        if url.endswith("/user"):
            data = {"id": 42}
        elif url.endswith("/merge_requests/893"):
            data = {"source_project_id": 98, "target_project_id": 98, "iid": 893, "source_branch": "feature",
                    "target_branch": "main", "sha": self.current_refs["head_sha"], "diff_refs": self.current_refs}
        elif url.endswith("/discussions/" + DISCUSSION_A):
            data = {"id": DISCUSSION_A, "notes": [
                {"id": 1060, "author": {"id": 42}, "body": reply} for reply in self.reply_bodies]}
        else:
            page = int(url.split("&page=")[1])
            data = self.discussions[(page-1)*100:page*100] if self.visible else []
        return 200, json.dumps(data).encode()

    def send_diff_note(self, task, body, anchor):
        self.posts.append(anchor)
        note = {"id": 1040 + len(self.posts), "author": {"id": 42}, "body": body, "type": "DiffNote",
                "position": {**self.current_refs, **anchor, "position_type": "text"}}
        self.discussions.append({"id": str(note["id"]), "notes": [note]})

    def send(self, task, body):
        assert task.discussion_id == DISCUSSION_A
        self.reply_bodies.append(body)
        return 1060


class ReviewDeliveryFixture(unittest.TestCase):
    request = "@real-agent please review this MR"
    summary_only = False

    def setUp(self):
        self.store = make_store()
        self.ingress = Ingress(make_config(), self.store)
        self.remote = ReviewGitLab()
        self.executor = Mock()
        self.executor.execute.return_value = ExecutionResult(
            body="审查总结", artifacts=ExecutionArtifacts(commit_sha=REFS["head_sha"]),
            metadata={"workspace_verified": True, "review_summary_only": self.summary_only, "task_route": {"backend": "opencode", "model": "fixture/model"},
                      "mr_review": {"workflow": "mr_review", "version": 1, "status": "complete",
                                    "diff_refs": REFS.copy(), "findings": list(FINDINGS)}})
        self.worker = Worker(store=self.store, executor=self.executor, reply_worker=self.remote,
                             gitlab=GitLabClient("https://fixture.invalid", "fixture", transport=self.remote.rest))
        self.event = encoded(note_payload(note_id=1010, discussion_id=DISCUSSION_A, body=self.request))
        self.assertEqual(self.ingress.handle(headers(), self.event, "192.0.2.42")[0], 200)

    def task(self):
        return self.store.get_task(1010)

    def progress(self):
        return json.loads(self.task().result_json)["review_delivery"]


class OriginalDiscussionTests(ReviewDeliveryFixture):
    request = "@real-agent 请审查这个 MR，但只在原讨论回复总结。"
    summary_only = True

    def test_only_summary_is_sent_even_with_publishable_findings(self):
        self.worker.process_one()
        self.ingress.handle(headers(), self.event, "192.0.2.42")
        self.worker.reconcile_deliveries()
        self.assertFalse(self.worker.process_one())
        self.assertEqual(self.remote.posts, [])
        self.assertEqual(self.remote.reply_bodies, [self.task().reply_body])
        self.assertEqual((self.task().state, self.task().reply_note_id), ("replied", 1060))

    def test_summary_discloses_a_changed_baseline(self):
        self.remote.current_refs["head_sha"] = "d" * 40
        self.worker.process_one()
        self.assertEqual(self.remote.posts, [])
        self.assertEqual(len(self.remote.reply_bodies), 1)
        self.assertIn("MR 差异版本已变化", self.task().reply_body)
        self.assertNotIn("行内投递未完成", self.task().reply_body)

    def test_existing_uncertain_inline_write_is_read_back_without_posting_another(self):
        # A prior version may have sent the first finding before the new delivery policy loaded.
        self.remote.visible = False
        self.executor.execute.return_value.metadata["review_summary_only"] = False
        self.worker.process_one()
        self.executor.execute.return_value.metadata["review_summary_only"] = True
        self.assertTrue(self.progress()["attempted"])
        self.assertEqual(len(self.remote.posts), 1)
        with self.store._connect() as connection:
            connection.execute("UPDATE tasks SET result_json=json_remove(result_json, '$.review_delivery.summary_only') WHERE note_id=1010")
        self.worker.reconcile_deliveries()
        self.assertEqual(self.remote.reply_bodies, [])
        self.remote.visible = True
        self.worker.reconcile_deliveries()
        self.assertEqual(self.progress()["receipts"], [1041])
        self.assertEqual(len(self.remote.posts), 1)
        self.assertEqual(self.remote.reply_bodies, [self.task().reply_body])


class ReviewDeliveryTests(ReviewDeliveryFixture):
    def test_renamed_and_deleted_lines_get_individual_receipts_and_one_final_reply(self):
        self.remote.discussions.extend({"id": "prior-" + str(i), "notes": []} for i in range(100))
        self.assertTrue(self.worker.process_one())
        self.ingress.handle(headers(), self.event, "192.0.2.42")
        self.assertFalse(self.worker.process_one())
        self.assertEqual(self.remote.posts, [
            {"old_path": "old.cpp", "new_path": "now.cpp", "new_line": 10},
            {"old_path": "deleted.cpp", "new_path": "deleted.cpp", "old_line": 2}])
        task = self.task()
        self.assertEqual((task.state, task.reply_note_id), ("replied", 1060))
        self.assertEqual(self.progress()["receipts"], [1041, 1042])
        self.assertIn("[1](#note_1041)、[2](#note_1042)", task.reply_body)
        self.assertIn("本轮执行 · OpenCode", task.reply_body)
        self.assertEqual(self.remote.reply_bodies, [task.reply_body])
        self.executor.execute.assert_called_once()

    def test_lost_second_receipt_survives_restart_and_finds_marker_without_resend(self):
        post = self.remote.send_diff_note

        def interrupted(*args):
            post(*args)
            if len(self.remote.posts) == 2:
                raise KeyboardInterrupt("simulated Control exit")

        with patch.object(self.remote, "send_diff_note", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            self.worker.process_one()
        self.assertEqual(self.progress()["receipts"], [1041])
        self.assertTrue(self.progress()["attempted"])
        self.store.recover_inflight()
        self.remote.visible = False
        self.worker.reconcile_deliveries()
        self.assertEqual(self.task().state, "needs_review")
        self.assertEqual(len(self.remote.posts), 2)
        self.assertEqual(self.remote.reply_bodies, [])
        self.remote.visible = True
        self.worker.reconcile_deliveries()
        self.worker.reconcile_deliveries()
        self.assertEqual((self.task().state, self.task().reply_note_id), ("replied", 1060))
        self.assertEqual(self.progress()["receipts"], [1041, 1042])
        self.assertEqual(len(self.remote.posts), 2)
        self.assertEqual(len(self.remote.reply_bodies), 1)

    def test_base_change_after_first_receipt_stops_remaining_writes(self):
        post = self.remote.send_diff_note

        def advancing(*args):
            post(*args)
            self.remote.current_refs["base_sha"] = "d" * 40

        with patch.object(self.remote, "send_diff_note", side_effect=advancing):
            self.worker.process_one()
        self.assertEqual(self.progress()["receipts"], [1041])
        self.assertEqual(len(self.remote.posts), 1)
        self.assertEqual((self.task().state, self.task().reply_note_id), ("needs_review", 1060))
        self.assertIn("MR 差异版本已变化", self.task().reply_body)

    def test_new_tip_after_all_receipts_is_disclosed_without_claiming_missing_posts(self):
        post = self.remote.send_diff_note

        def advancing(*args):
            post(*args)
            if len(self.remote.posts) == 2:
                self.remote.current_refs["head_sha"] = "d" * 40

        with patch.object(self.remote, "send_diff_note", side_effect=advancing):
            self.worker.process_one()
        self.assertEqual(self.progress()["outcome"], "stale")
        self.assertEqual(self.progress()["receipts"], [1041, 1042])
        self.assertIn("MR 差异版本已变化", self.task().reply_body)
        self.assertNotIn("行内投递未完成", self.task().reply_body)

    def test_misanchored_note_is_not_counted_and_not_repeated(self):
        post = self.remote.send_diff_note

        def moved(*args):
            post(*args)
            self.remote.discussions[-1]["notes"][0]["position"]["new_line"] += 1

        with patch.object(self.remote, "send_diff_note", side_effect=moved):
            self.worker.process_one()
        self.worker.reconcile_deliveries()
        self.assertEqual(self.progress()["receipts"], [])
        self.assertEqual(len(self.remote.posts), 1)
        self.assertEqual(self.task().state, "needs_review")
        self.assertIn("差异位置与审查记录不一致", self.task().reply_body)

    def test_summary_receipt_loss_reconciles_only_original_thread(self):
        def timeout(task, body):
            self.remote.reply_bodies.append(body)
            raise TimeoutError("after acceptance")

        with patch.object(self.remote, "send", side_effect=timeout):
            self.worker.process_one()
        self.assertEqual(self.task().state, "needs_review")
        self.worker.reconcile_deliveries()
        self.assertEqual(self.progress()["receipts"], [1041, 1042])
        self.assertEqual((self.task().state, self.task().reply_note_id), ("replied", 1060))
        self.assertEqual(len(self.remote.posts), 2)
        self.assertEqual(len(self.remote.reply_bodies), 1)

    def test_permanent_inline_refusal_explained_in_original_thread(self):
        with patch.object(self.remote, "send_diff_note", side_effect=GitLabReplyRefused("refused")) as post:
            self.worker.process_one()
            self.worker.reconcile_deliveries()
        post.assert_called_once()
        self.assertIn("GitLab 已拒绝行内评论", self.task().reply_body)
        self.assertEqual(self.task().state, "needs_review")
        self.assertEqual(self.task().reply_note_id, 1060)

    def test_rate_limited_inline_can_resume(self):
        with patch.object(self.remote, "send_diff_note", side_effect=GitLabError("before acceptance", status=429)):
            self.worker.process_one()
        self.assertFalse(self.progress()["attempted"])
        self.worker.reconcile_deliveries()
        self.assertEqual(self.task().state, "replied")
        self.assertEqual(len(self.remote.posts), 2)

    def test_unverified_report_cannot_publish_inline(self):
        result = self.executor.execute.return_value
        self.executor.execute.return_value = replace(result, artifacts=ExecutionArtifacts(commit_sha="e" * 40))
        self.worker.process_one()
        self.assertEqual(self.remote.posts, [])
        self.assertEqual(self.task().state, "needs_review")
        self.assertIn("审查记录与已核实的 MR 提交不一致", self.task().reply_body)
        self.assertEqual(self.progress(), {"stage": "summary", "receipts": []})

    def test_dry_run_persists_report_but_makes_no_writes(self):
        self.worker.dry_run = True
        self.worker.process_one()
        self.assertEqual(self.task().state, "simulated")
        self.assertIn("mr_review", json.loads(self.task().result_json))
        self.assertEqual((self.remote.posts, self.remote.reply_bodies), ([], []))

    def test_mr_retirement_preserves_line_and_final_receipts_without_report_text(self):
        self.worker.process_one()
        retention = Retention(self.store, None, None, None)
        for _ in range(2):
            retention.finish(self.task().workspace_key, "2026-01-01T00:00:00+00:00")
            task = self.task()
            self.assertEqual(task.reply_note_id, 1060)
            self.assertIsNone(task.reply_body)
            self.assertEqual(json.loads(task.result_json), {"review_receipts": [1041, 1042]})

    def test_socket_operation_cannot_override_the_review_method(self):
        client = GitLabMCP("https://fixture.invalid", Path("unused"), 42, 1)
        with patch.object(client, "_mcp_headers") as initialize, self.assertRaises(GitLabReplyRefused):
            client.create_diff_note(98, 893, "marked",
                                    {"old_path": "a", "new_path": "b", "old_line": 4, "method": "approve"})
        initialize.assert_not_called()

    def test_retiring_a_closed_mr_during_lost_receipt_preserves_outbox_until_reconciliation(self):
        self.remote.visible = False
        self.worker.process_one()
        self.assertEqual((self.task().state, len(self.remote.posts)), ("needs_review", 1))
        self.store.request_mr_cleanup(98, 893)
        self.worker.reconcile_deliveries()  # Cleanup has exclusive ownership.
        retention = Retention(self.store, None, None, None)
        retention.finish(self.task().workspace_key, "2026-01-01T00:00:00+00:00")
        self.assertTrue(self.progress()["attempted"])
        self.remote.visible = True
        self.worker.reconcile_deliveries()
        task = self.task()
        self.assertEqual((task.state, task.reply_note_id), ("replied", 1060))
        self.assertIsNone(task.reply_body)
        self.assertEqual(json.loads(task.result_json), {"review_receipts": [1041, 1042]})
        self.assertEqual(len(self.remote.posts), 2)
        self.assertIsNone(self.store.get_session(task.session_key))

    def test_mr_retirement_preserves_blocked_review_until_summary_receipt_is_confirmed(self):
        result = self.executor.execute.return_value
        result.metadata["mr_review"].update(status="blocked", findings=[])
        self.executor.execute.return_value = replace(result, body="MR 审查未完成。")

        def lose_receipt(task, body):
            self.remote.reply_bodies.append(body)
            raise TimeoutError("after acceptance")

        with patch.object(self.remote, "send", side_effect=lose_receipt):
            self.worker.process_one()
        self.assertEqual((self.task().state, self.task().reply_note_id), ("needs_review", None))
        self.store.request_mr_cleanup(98, 893)
        Retention(self.store, None, None, None).finish(self.task().workspace_key, "2026-01-01T00:00:00+00:00")
        self.assertEqual(self.task().reply_body, self.remote.reply_bodies[0])
        self.worker.reconcile_deliveries()
        task = self.task()
        self.assertEqual((task.state, task.reply_note_id), ("replied", 1060))
        self.assertEqual((self.remote.posts, len(self.remote.reply_bodies)), ([], 1))
        self.assertIsNone(task.reply_body)
        self.assertEqual(json.loads(task.result_json), {"review_receipts": []})

    def test_stop_after_submit_parks_inflight_note_before_sending_another(self):
        post = self.remote.send_diff_note
        def stop_after_write(*args):
            post(*args)
            self.worker.stop_event.set()
        with patch.object(self.remote, "send_diff_note", side_effect=stop_after_write):
            self.worker.process_one()
        self.assertEqual((self.task().state, len(self.remote.posts)), ("needs_review", 1))
        self.worker.stop_event.clear()  # New Control process resumes from the persisted note marker.
        self.worker.reconcile_deliveries()
        self.assertEqual(self.progress()["receipts"], [1041, 1042])
        self.assertEqual(len(self.remote.posts), 2)

    def test_large_summary_preserves_links_footer_and_marker_within_gitlab_limit(self):
        original = self.executor.execute.return_value
        self.executor.execute.return_value = replace(original, body="x" * MCP_NOTE_MAX_LENGTH)
        self.worker.process_one()
        body = self.task().reply_body
        self.assertLessEqual(len(body), MCP_NOTE_MAX_LENGTH)
        self.assertIn("正文已截短", body)
        self.assertIn("[2](#note_1042)", body)
        self.assertIn("本轮执行 · OpenCode", body)
        self.assertTrue(body.endswith(f"本次 MR 基线提交 `{REFS['head_sha']}`\n\n<!-- real-agent:note-1010 -->"))

    def test_blocked_review_length_limit_still_preserves_its_status_and_baseline(self):
        original = self.executor.execute.return_value
        original.metadata["mr_review"].update(status="blocked", findings=[])
        self.executor.execute.return_value = replace(original, body="MR 审查未完成。\n" + "x" * MCP_NOTE_MAX_LENGTH)
        self.worker.process_one()
        body = self.task().reply_body
        self.assertTrue(body.startswith("MR 审查未完成。"))
        self.assertLessEqual(len(body), MCP_NOTE_MAX_LENGTH)
        self.assertIn("正文已截短", body)
        self.assertTrue(body.endswith(f"本次 MR 基线提交 `{REFS['head_sha']}`\n\n<!-- real-agent:note-1010 -->"))
        self.assertFalse(self.remote.posts)

    def test_returned_discussion_is_read_directly_without_listing_other_threads(self):
        self.executor.execute.return_value.metadata["mr_review"]["findings"] = FINDINGS[:1]
        discussion = "d" * 40
        post = self.remote.send_diff_note
        def post_with_id(*args):
            post(*args)
            return discussion
        def get_one(method, url, headers, body, timeout):
            self.assertNotIn("per_page", url)
            if url.endswith("/discussions/" + discussion):
                return 200, json.dumps({"id": discussion, "notes": self.remote.discussions[0]["notes"]}).encode()
            return self.remote.rest(method, url, headers, body, timeout)
        self.worker.gitlab.transport = get_one
        with patch.object(self.remote, "send_diff_note", side_effect=post_with_id):
            self.worker.process_one()
        self.assertEqual(self.progress()["receipts"], [1041])
        self.assertEqual(self.task().reply_note_id, 1060)

    def test_missing_current_mr_sha_blocks_all_writes_until_verified(self):
        def missing_head(method, url, headers, body, timeout):
            code, raw = self.remote.rest(method, url, headers, body, timeout)
            if url.endswith("/merge_requests/893"):
                data = json.loads(raw)
                del data["sha"]
                raw = json.dumps(data).encode()
            return code, raw
        self.worker.gitlab.transport = missing_head
        self.worker.process_one()
        self.assertEqual(self.task().state, "needs_review")
        self.assertEqual(self.remote.posts, [])
        self.worker.gitlab.transport = self.remote.rest
        self.worker.reconcile_deliveries()
        self.assertEqual(self.progress()["receipts"], [1041, 1042])

    def test_mcp_request_matches_review_tool_schema(self):
        client = GitLabMCP("https://fixture.invalid", Path("unused"), 42, 1)
        anchor = {"old_path": "old", "new_path": "new", "old_line": 4}
        result = {"method": "create_diff_note", "note_id": 1041,
                  "discussion_id": "gid://gitlab/Discussion/" + DISCUSSION_A}
        with patch.object(client, "_mcp_headers", return_value={}), \
                patch.object(client, "_mcp_tool", return_value=result) as tool:
            self.assertEqual(client.create_diff_note(98, 893, "marked", anchor), DISCUSSION_A)
        tool.assert_called_once_with({}, "save_merge_request_review", {
            "project_id": "98", "method": "create_diff_note", "merge_request_iid": 893, "body": "marked",
            **anchor})
