"""Tests for payload normalisation."""

from __future__ import annotations

import unittest

from real_agent.events import PayloadError, parse_note_event
from tests.support import DISCUSSION_A, note_payload


class ParseNoteEventTests(unittest.TestCase):
    def test_merge_request_diff_note(self):
        event = parse_note_event(note_payload(note_type="DiffNote"))
        self.assertEqual(event.project_path, "thu-real/RMC")
        self.assertEqual(event.noteable_type, "MergeRequest")
        self.assertEqual(event.noteable_iid, 893)
        self.assertEqual(event.discussion_id, DISCUSSION_A)
        self.assertEqual(event.note_type, "DiffNote")
        self.assertTrue(event.is_review_comment)
        self.assertEqual(event.session_key, f"98:MergeRequest:893:{DISCUSSION_A}")

    def test_top_level_merge_request_note(self):
        event = parse_note_event(note_payload(note_type=None))
        self.assertIsNone(event.note_type)
        self.assertFalse(event.is_review_comment)

    def test_issue_note(self):
        event = parse_note_event(note_payload(noteable_type="Issue", iid=512))
        self.assertEqual(event.noteable_type, "Issue")
        self.assertEqual(event.noteable_iid, 512)
        self.assertEqual(event.session_key, f"98:Issue:512:{DISCUSSION_A}")

    def test_discussion_note(self):
        event = parse_note_event(note_payload(note_type="DiscussionNote"))
        self.assertTrue(event.is_review_comment)

    def test_non_note_object_kind_rejected(self):
        payload = note_payload()
        payload["object_kind"] = "merge_request"
        with self.assertRaises(PayloadError):
            parse_note_event(payload)

    def test_unsupported_noteable_rejected(self):
        payload = note_payload()
        payload["object_attributes"]["noteable_type"] = "Commit"
        with self.assertRaises(PayloadError):
            parse_note_event(payload)

    def test_missing_iid_rejected(self):
        payload = note_payload()
        payload["merge_request"].pop("iid")
        with self.assertRaises(PayloadError):
            parse_note_event(payload)

    def test_missing_discussion_id_rejected(self):
        payload = note_payload()
        payload["object_attributes"]["discussion_id"] = ""
        with self.assertRaises(PayloadError):
            parse_note_event(payload)

    def test_missing_project_rejected(self):
        payload = note_payload()
        payload.pop("project")
        with self.assertRaises(PayloadError):
            parse_note_event(payload)

    def test_delivery_uuid_is_carried(self):
        event = parse_note_event(note_payload(), delivery_uuid="uuid-1")
        self.assertEqual(event.delivery_uuid, "uuid-1")

    def test_defaults_for_action_and_system(self):
        payload = note_payload()
        payload["object_attributes"].pop("action")
        event = parse_note_event(payload)
        self.assertEqual(event.action, "create")
        self.assertFalse(event.system)


if __name__ == "__main__":
    unittest.main()
