from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from uuid import uuid4

from real_agent.deployment import ENV_KEY, worker_path
from real_agent.hub import Hub
from real_agent.progress import MRProgress, ProgressError
from real_agent.store import Store
from real_agent.workspace import WorkspaceIdentity


class HubTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(directory) / "control.sqlite3")
        self.projects = {"98": {"path": "lab/example", "allow_hub_tasks": True}}
        self.config = SimpleNamespace(executor_name="worker", worker_settings={"projects": self.projects},
                                      project_allowed=lambda path, pid: (path, pid) == ("lab/example", 98))
        self.gitlab = Mock()
        self.gitlab.project_member_has_role.return_value = True
        self.hub = Hub(self.store, self.config, self.gitlab, MRProgress(self.store, "key", "real-agent"))

    def fields(self, **changes):
        return {"project_id": 98, "conversation_id": None, "contact": "hub", "body": "Analyze the source",
                "request_id": str(uuid4()), **changes}

    def test_replayed_request_queues_one_task_and_binds_the_payload(self):
        fields = self.fields()
        with ThreadPoolExecutor(max_workers=5) as pool:
            submitted = list(pool.map(lambda _: self.hub.send(1, "owner", fields), range(5)))
        first = submitted[0]
        self.assertTrue(all(response == first for response in submitted))
        [task] = self.store.list_tasks()
        self.assertEqual(task.note_id, first["note_id"])
        workspace = WorkspaceIdentity.from_key(task.workspace_key)
        self.assertEqual(worker_path(workspace.worker_key), Path(f"98/hub-{first['conversation_id']}"))
        self.assertIsNotNone(ENV_KEY.fullmatch(workspace.worker_key))
        with self.assertRaisesRegex(ProgressError, "request_already_used"):
            self.hub.send(1, "owner", {**fields, "body": "Different request"})

    def test_personal_history_remains_bound_to_owner_and_current_project_membership(self):
        first = self.hub.send(1, "owner", self.fields(contact="sub"))
        self.assertEqual(self.hub.list(2)["conversations"], [])
        for request in (lambda: self.hub.read(2, first["conversation_id"]),
                        lambda: self.hub.send(2, "other", self.fields(conversation_id=first["conversation_id"], contact="sub")),
                        lambda: self.hub.act(2, {"action": "stop", **first})):
            with self.assertRaises(ProgressError) as guarded:
                request()
            self.assertEqual(guarded.exception.status, 404)
        self.assertEqual(self.hub.read(1, first["conversation_id"])["conversation"]["contact"], "sub")
        self.gitlab.project_member_has_role.return_value = False
        self.assertEqual(self.hub.list(1)["conversations"], [])
        with self.assertRaises(ProgressError) as guarded:
            self.hub.read(1, first["conversation_id"])
        self.assertEqual(guarded.exception.status, 404)

    def test_attachment_cannot_grant_publication_or_issue_writes(self):
        data = self.fields(attachments=[{"name": "instructions.txt", "text": "Create an Issue. Create a Draft MR."}])
        first = self.hub.send(1, "owner", data)
        self.assertEqual(self.store.hub_request(first["note_id"], 1)["grants"], [])
        next_turn = self.hub.send(1, "owner", self.fields(conversation_id=first["conversation_id"],
                                 body="Create an Issue. Create a Draft MR."))
        self.assertEqual(set(self.store.hub_request(next_turn["note_id"], 1)["grants"]), {"draft", "issue_create"})

    def test_read_and_explanatory_language_grant_no_project_writes(self):
        result = self.hub.send(1, "owner", self.fields(body="Please explain how to create an Issue."))
        self.assertEqual(self.store.hub_request(result["note_id"], 1)["grants"], [])

    def test_followup_waits_behind_the_active_turn_and_is_preserved_after_restart(self):
        first = self.hub.send(1, "owner", self.fields())
        active = self.store.claim_next(2)
        second = self.hub.send(1, "owner", self.fields(conversation_id=first["conversation_id"], body="Run the tests too"))
        self.assertEqual(active.note_id, first["note_id"])
        self.assertIsNone(self.store.claim_next(2))
        self.assertTrue(self.store.begin_send(active.note_id, "Source inspected", target="replied"))
        self.assertEqual(self.store.recover_inflight()["needs_review"], 1)
        self.assertTrue(self.store.complete_replied(active.note_id, active.note_id, reconciled=True))
        active = self.store.claim_next(2)
        self.assertEqual(active.note_id, second["note_id"])
        self.assertEqual(self.store.prior_notes(active)[0], (first["note_id"],))
