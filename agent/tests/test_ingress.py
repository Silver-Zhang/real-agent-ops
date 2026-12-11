"""Tests for the webhook ingress: authentication, filtering, persistence."""

from __future__ import annotations

from dataclasses import replace
import unittest
from unittest.mock import Mock

from real_agent.gitlab import GitLabPreflightTransient
from real_agent.ingress import Ingress
from tests.support import DISCUSSION_B, encoded, headers, make_config, make_store, note_payload

SOURCE = "192.0.2.42"
OTHER_SOURCE = "10.0.0.9"


class IngressTests(unittest.TestCase):
    def setUp(self):
        self.config = make_config()
        self.store = make_store()
        self.ingress = Ingress(self.config, self.store)

    def post(self, payload=None, *, hdrs=None, addr=SOURCE, body=None):
        raw = body if body is not None else encoded(payload or note_payload())
        return self.ingress.handle(hdrs if hdrs is not None else headers(), raw, addr)

    # -- authentication ---------------------------------------------------

    def test_valid_request_is_queued(self):
        status, body = self.post(note_payload(note_id=101))
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "queued")
        # persisted before the response was produced
        self.assertIsNotNone(self.store.get_task(101))

    def test_mr_webhook_uses_authenticated_target_scope(self):
        note = note_payload(note_id=101)
        self.post(note)
        task = self.store.get_task(101)
        self.ingress.mr_recheck = Mock()
        project = {"id": task.project_id, "path_with_namespace": task.project_path}
        attrs = {"action": "merge", "target_project_id": task.project_id, "source_project_id": 999,
                 "iid": task.noteable_iid}
        event = {"object_kind": "merge_request", "project": project, "object_attributes": attrs}
        hook = headers(event="Merge Request Hook")
        self.assertEqual(self.post(event, hdrs=headers(token="bad", event="Merge Request Hook"))[0], 401)
        self.assertEqual(self.post(event, hdrs=hook, addr=OTHER_SOURCE)[0], 403)
        self.assertEqual(self.post({**event, "project": {**project, "id": 999}}, hdrs=hook)[0], 400)
        self.assertFalse(self.store.mr_cleanup_pending(task.workspace_key))
        self.assertEqual(self.post(event, hdrs=hook)[1]["status"], "queued")
        self.ingress.mr_recheck.assert_called_once_with(task.project_id, task.noteable_iid)
        self.assertTrue(self.store.mr_cleanup_pending(task.workspace_key))
        self.assertIsNone(self.store.claim_next(3))

    def test_missing_token_is_rejected(self):
        hdrs = headers()
        hdrs.pop("X-Gitlab-Token")
        status, body = self.post(note_payload(note_id=102), hdrs=hdrs)
        self.assertEqual(status, 401)
        self.assertEqual(body["reason"], "invalid_token")
        self.assertIsNone(self.store.get_task(102))

    def test_wrong_token_is_rejected(self):
        status, body = self.post(note_payload(note_id=103), hdrs=headers(token="nope"))
        self.assertEqual(status, 401)
        self.assertIsNone(self.store.get_task(103))

    def test_token_comparison_is_case_sensitive_and_exact(self):
        status, _ = self.post(note_payload(note_id=104),
                              hdrs=headers(token="TEST-SECRET"))
        self.assertEqual(status, 401)

    def test_disallowed_source_is_rejected(self):
        status, body = self.post(note_payload(note_id=105), addr=OTHER_SOURCE)
        self.assertEqual(status, 403)
        self.assertEqual(body["reason"], "source_not_allowed")
        self.assertIsNone(self.store.get_task(105))

    def test_missing_source_is_rejected(self):
        status, _ = self.post(note_payload(note_id=106), addr=None)
        self.assertEqual(status, 403)

    def test_oversized_body_is_rejected(self):
        big = b"x" * 50
        ingress = Ingress(make_config(max_body_bytes=10), self.store)
        status, body = ingress.handle(headers(), big, SOURCE)
        self.assertEqual(status, 413)

    # -- framing ----------------------------------------------------------

    def test_invalid_json_is_rejected(self):
        status, body = self.post(hdrs=headers(), body=b"{not json")
        self.assertEqual(status, 400)
        self.assertEqual(body["reason"], "invalid_json")

    def test_wrong_event_header_is_ignored_not_rejected(self):
        status, body = self.post(note_payload(note_id=107),
                                 hdrs=headers(event="Merge Request Hook"))
        self.assertEqual(status, 200)
        self.assertEqual(body["reason"], "unsupported_event")
        self.assertIsNone(self.store.get_task(107))

    # -- filtering --------------------------------------------------------

    def test_system_note_is_ignored(self):
        status, body = self.post(note_payload(note_id=110, system=True))
        self.assertEqual(status, 200)
        self.assertEqual(body["reason"], "system_note")
        self.assertIsNone(self.store.get_task(110))

    def test_edited_comment_is_ignored(self):
        status, body = self.post(note_payload(note_id=111, action="update"))
        self.assertEqual(status, 200)
        self.assertEqual(body["reason"], "action_update")
        self.assertIsNone(self.store.get_task(111))

    def test_bot_own_comment_is_ignored_by_user_id(self):
        status, body = self.post(note_payload(note_id=112, author_id=4242,
                                              author_username="real-agent"))
        self.assertEqual(status, 200)
        self.assertEqual(body["reason"], "self_authored")
        self.assertIsNone(self.store.get_task(112))

    def test_bot_own_comment_is_ignored_by_username(self):
        status, body = self.post(note_payload(note_id=113, author_id=9999,
                                              author_username="Real-Agent"))
        self.assertEqual(status, 200)
        self.assertEqual(body["reason"], "self_authored")

    def test_project_outside_allowlist_is_ignored(self):
        status, body = self.post(note_payload(note_id=114, project_path="other/repo"))
        self.assertEqual(status, 200)
        self.assertEqual(body["reason"], "project_not_allowed")
        self.assertIsNone(self.store.get_task(114))

    def test_project_scoped_merge_request_is_checked_before_enqueue(self):
        projects = {"10": {"path": "one/sample"}, "20": {"path": "two/sample", "merge_requests": [1]}}
        self.ingress.config = make_config(worker_settings={"projects": projects}, allowed_projects=("10", "20"))
        for note, project, path, kind, iid, decision in (
            (310, 20, "two/sample", "MergeRequest", 1, "queued"),
            (311, 20, "two/sample", "MergeRequest", 2, "ignored"),
            (312, 20, "two/sample", "Issue", 1, "ignored"),
            (313, 10, "one/sample", "MergeRequest", 2, "queued"),
            (314, 10, "two/sample", "MergeRequest", 1, "ignored"),
        ):
            with self.subTest(note=note):
                _, reply = self.post(note_payload(note_id=note, project_id=project, project_path=path,
                                                  noteable_type=kind, iid=iid), hdrs=headers(delivery=str(note)))
                self.assertEqual(reply["status"], decision)
                self.assertEqual(self.store.get_task(note) is not None, decision == "queued")

    def test_comment_without_mention_is_ignored(self):
        status, body = self.post(note_payload(note_id=115, body="looks good to me"))
        self.assertEqual(status, 200)
        self.assertEqual(body["reason"], "no_mention")
        self.assertIsNone(self.store.get_task(115))

    def test_same_discussion_followups_still_require_an_addressed_comment(self):
        self.assertEqual(self.post(note_payload(note_id=700, body="@real-agent 用 Claude Code"))[1]["status"], "queued")
        for note, text in ((701, "继续"), (702, "恢复默认"), (703, "> @real-agent 继续\n\n这只是引用。")):
            outcome = self.post(note_payload(note_id=note, body=text), hdrs=headers(delivery=str(note)))[1]
            self.assertEqual(outcome["reason"], "no_mention")
            self.assertIsNone(self.store.get_task(note))
        task = note_payload(note_id=704, body="@real-agent 继续")
        self.assertEqual(self.post(task, hdrs=headers(delivery="new"))[1]["status"], "queued")
        self.assertEqual(self.post(task, hdrs=headers(delivery="redelivery"))[1]["status"], "duplicate")

    def test_mention_of_someone_else_is_ignored(self):
        status, body = self.post(note_payload(note_id=116, body="@alice please review"))
        self.assertEqual(body["reason"], "no_mention")

    # -- author allow-list ------------------------------------------------

    def test_authorised_author_is_queued(self):
        status, body = self.post(note_payload(note_id=130, author_id=7,
                                              author_username="alice"))
        self.assertEqual(body["status"], "queued")
        self.assertEqual(self.store.get_task(130).author_id, 7)

    def test_unauthorised_author_is_ignored(self):
        status, body = self.post(note_payload(note_id=131, author_id=8,
                                              author_username="mallory",
                                              body="@real-agent delete the database"))
        self.assertEqual(status, 200)
        self.assertEqual(body["reason"], "author_not_allowed")
        self.assertIsNone(self.store.get_task(131))

    def test_developer_projects_use_membership_instead_of_explicit_author_ids(self):
        projects = {"98": {"path": "lab/sample", "allow_developer_members": True}}
        self.ingress.config = make_config(worker_settings={"projects": projects}, allowed_projects=("98",))
        membership = Mock(side_effect=[False, True, GitLabPreflightTransient("unavailable")])
        self.ingress.gitlab = Mock(project_member_has_role=membership)

        self.assertEqual(self.post(note_payload(note_id=330, noteable_type="Issue"))[1]["reason"],
                         "assignment_not_allowed")
        self.assertEqual(self.post(note_payload(note_id=331, body="no mention"))[1]["reason"], "no_mention")
        self.assertEqual(self.post(note_payload(note_id=332, project_path="other/repo"))[1]["reason"],
                         "project_not_allowed")
        membership.assert_not_called()
        self.assertEqual(self.post(note_payload(note_id=333, author_id=7))[1]["reason"], "author_not_allowed")
        self.assertIsNone(self.store.get_task(333))
        self.assertEqual(self.post(note_payload(note_id=334, author_id=8))[1]["status"], "queued")
        self.assertEqual(self.store.get_task(334).author_id, 8)
        self.assertEqual(self.post(note_payload(note_id=335, author_id=9))[0], 503)
        self.assertIsNone(self.store.get_task(335))
        self.assertEqual([call.args for call in membership.call_args_list], [(98, 7), (98, 8), (98, 9)])

    def test_empty_author_allowlist_denies_everyone(self):
        config = make_config(allowed_author_ids=frozenset())
        ingress = Ingress(config, self.store)
        status, body = ingress.handle(headers(), encoded(note_payload(note_id=132)), SOURCE)
        self.assertEqual(status, 200)
        self.assertEqual(body["reason"], "author_not_allowed")
        self.assertIsNone(self.store.get_task(132))

    def test_author_is_matched_by_id_not_username(self):
        # Same username, different account: ids are what the allow-list means.
        status, body = self.post(note_payload(note_id=133, author_id=8,
                                              author_username="alice"))
        self.assertEqual(body["reason"], "author_not_allowed")

    def test_mention_inside_code_block_is_ignored(self):
        body = "documentation:\n```\n@real-agent example\n```\n"
        status, response = self.post(note_payload(note_id=117, body=body))
        self.assertEqual(response["reason"], "no_mention")

    def test_unsupported_noteable_is_ignored(self):
        payload = note_payload(note_id=118)
        payload["object_attributes"]["noteable_type"] = "Commit"
        status, response = self.post(payload)
        self.assertEqual(status, 200)
        self.assertTrue(response["reason"].startswith("unusable_payload"))
        self.assertIsNone(self.store.get_task(118))

    # -- acceptance paths -------------------------------------------------

    def test_diff_note_is_queued_with_its_discussion(self):
        status, body = self.post(note_payload(note_id=120, note_type="DiffNote",
                                              discussion_id=DISCUSSION_B))
        self.assertEqual(body["status"], "queued")
        task = self.store.get_task(120)
        self.assertEqual(task.discussion_id, DISCUSSION_B)
        self.assertEqual(task.note_type, "DiffNote")

    def test_top_level_note_is_queued(self):
        status, body = self.post(note_payload(note_id=121, note_type=None))
        self.assertEqual(body["status"], "queued")
        self.assertIsNone(self.store.get_task(121).note_type)

    def test_issue_note_is_queued(self):
        self.ingress.config = make_config(executor_name="worker", allowed_projects=("98",), worker_settings={"projects": {
            "98": {"path": "lab/sample", "allow_issue_tasks": True},
        }})
        status, body = self.post(note_payload(note_id=122, noteable_type="Issue", iid=7))
        self.assertEqual(body["status"], "queued")
        self.assertEqual(self.store.get_task(122).noteable_type, "Issue")

    def test_issue_opt_in_preserves_project_mr_scope_and_ignores_internal_notes(self):
        project = {"path": "lab/sample", "allow_issue_tasks": True}
        self.ingress.config = make_config(executor_name="worker", worker_settings={"projects": {"98": project}},
                                          allowed_projects=("98",))
        event = note_payload(note_id=124, noteable_type="Issue", iid=7)
        event["object_attributes"]["internal"] = True
        self.assertEqual(self.post(event)[1]["reason"], "internal_issue_note")
        event["object_attributes"].update(id=125, internal=False, confidential=True)
        self.assertEqual(self.post(event, hdrs=headers(event="Confidential Note Hook", delivery="internal-legacy"))
                         [1]["reason"], "internal_issue_note")
        event["object_attributes"].update(id=126, confidential=False)
        project["merge_requests"] = [7]
        self.assertEqual(self.post(event, hdrs=headers(delivery="scoped"))[1]["reason"], "assignment_not_allowed")
        del project["merge_requests"]
        event["object_attributes"]["id"] = 127
        event["event_type"] = "confidential_note"
        self.assertEqual(self.post(event, hdrs=headers(event="Confidential Note Hook", delivery="allowed"))
                         [1]["status"], "queued")
        self.ingress.config = replace(self.ingress.config, executor_name="mock")
        event["object_attributes"]["id"] = 128
        self.assertEqual(self.post(event, hdrs=headers(delivery="legacy"))[1]["reason"], "assignment_not_allowed")
        self.assertFalse(self.ingress.config.assignment_allowed(98, "Commit", 1))

    def test_issue_close_and_reopen_schedule_only_the_authenticated_target(self):
        self.ingress.issue_recheck = Mock()
        project = {"path": "lab/sample"}
        self.ingress.config = make_config(executor_name="worker", allowed_projects=("98",),
                                          worker_settings={"projects": {"98": project}})
        event = {"object_kind": "issue", "project": {"id": 98, "path_with_namespace": "lab/sample"},
                 "object_attributes": {"project_id": 98, "iid": 7, "action": "close"}}
        hook = headers(event="Issue Hook")
        self.assertEqual(self.post(event, hdrs=headers(token="wrong", event="Issue Hook"))[0], 401)
        self.assertEqual(self.post({**event, "project": {"id": 91}}, hdrs=hook)[0], 400)
        for settings in ({"allow_issue_tasks": False}, {"allow_issue_tasks": True, "merge_requests": [7]}):
            project.update(settings)
            for action in ("close", "reopen"):
                event["object_attributes"]["action"] = action
                self.assertEqual(self.post(event, hdrs=hook)[1]["status"], "ignored")
        self.ingress.issue_recheck.assert_not_called()
        del project["merge_requests"]
        event["object_attributes"]["action"] = "close"
        self.assertEqual(self.post(event, hdrs=hook)[1], {"status": "queued", "project_id": 98, "issue_iid": 7})
        event["object_attributes"]["action"] = "reopen"
        self.assertEqual(self.post(event, hdrs=headers(event="Confidential Issue Hook"))[1]["status"], "queued")
        self.assertEqual(self.ingress.issue_recheck.call_count, 2)
        self.ingress.issue_recheck.assert_called_with(98, 7)

    def test_confidential_note_is_queued(self):
        status, body = self.post(note_payload(note_id=123, event_type="confidential_note"))
        self.assertEqual(body["status"], "queued")

    def test_duplicate_delivery_is_reported_as_duplicate(self):
        first = self.post(note_payload(note_id=124))
        second = self.post(note_payload(note_id=124))
        self.assertEqual(first[1]["status"], "queued")
        self.assertEqual(second[1]["status"], "duplicate")
        self.assertEqual(len(self.store.list_tasks()), 1)

    def test_delivery_uuid_recorded(self):
        hdrs = headers(delivery="delivery-abc")
        self.post(note_payload(note_id=125), hdrs=hdrs)
        self.assertEqual(self.store.get_task(125).delivery_uuid, "delivery-abc")

    def test_ignored_reason_is_recorded(self):
        self.post(note_payload(note_id=126, body="no mention here"))
        self.assertEqual(self.store.ignored_reasons().get("no_mention"), 1)


if __name__ == "__main__":
    unittest.main()
