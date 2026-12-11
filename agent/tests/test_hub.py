from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from real_agent.deployment import ENV_KEY, worker_path
from real_agent.broker import TaskManager
from real_agent.control_worker import ControlWorkerExecutor
from real_agent.hub import Hub
from real_agent.progress import MRProgress, ProgressError
from real_agent.retention import Retention
from real_agent.store import Store
from real_agent.workspace import WorkspaceIdentity
from real_agent.worker_host import Supervisor, WorkerHost


class HubTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store_path = Path(directory) / "control.sqlite3"
        self.store = Store(self.store_path)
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

    def test_project_writes_require_the_current_turns_explicit_grants(self):
        data = self.fields(attachments=[{"name": "instructions.txt", "text": "Create an Issue. Create a Draft MR."}])
        first = self.hub.send(1, "owner", data)
        self.assertEqual(self.store.hub_request(first["note_id"], 1)["grants"], [])
        body = "Verify the result. Create an Issue. Create a Draft MR."
        next_turn = self.hub.send(1, "owner", self.fields(conversation_id=first["conversation_id"], body=body,
                                 grants=["draft", "issue_create"]))
        self.assertEqual(set(self.store.hub_request(next_turn["note_id"], 1)["grants"]), {"draft", "issue_create"})
        readback = self.hub.send(1, "owner", self.fields(conversation_id=first["conversation_id"], body=body))
        self.assertEqual(self.store.hub_request(readback["note_id"], 1)["grants"], [])

    def test_read_and_explanatory_language_grant_no_project_writes(self):
        for body in ("Please explain how to create an Issue.", "Open issue #42 and summarize the current discussion.",
                     "Open an issue #42 and summarize the current discussion.",
                     "Create an issue title and description for this defect.",
                     "Create a Draft MR description for this change.", "Open a merge request comment and summarize it.",
                     "Tell me how to create a Draft MR for the change.",
                     "Create an Issue for the defect. For now, just plan the validation."):
            with self.subTest(body=body):
                result = self.hub.send(1, "owner", self.fields(body=body))
                self.assertEqual(self.store.hub_request(result["note_id"], 1)["grants"], [])

    def test_restart_drops_unverified_preview_grants_but_keeps_request_and_receipt(self):
        original = self.fields(grants=["draft", "issue_create"])
        first = self.hub.send(1, "owner", original)
        second = self.hub.send(1, "owner", self.fields(conversation_id=first["conversation_id"], grants=["draft"]))
        receipt = {"kind": "issue", "status": "confirmed", "iid": 7}
        self.store.record_hub_issue(first["note_id"], receipt)
        with sqlite3.connect(self.store_path) as db:
            db.execute("UPDATE hub_requests SET grants_explicit=0 WHERE request_id=?", (original["request_id"],))

        restarted = Store(self.store_path)
        self.hub.store = restarted
        self.assertEqual(restarted.hub_request(first["note_id"], 1)["grants"], [])
        self.assertEqual(restarted.hub_request(first["note_id"], 1)["issue_receipt"], receipt)
        self.assertEqual(restarted.hub_request(second["note_id"], 1)["grants"], ["draft"])
        self.assertEqual(self.hub.send(1, "owner", original), first)
        self.assertEqual(restarted.get_task(first["note_id"]).state, "queued")

    def test_native_delivery_link_is_visible_only_to_the_conversation_owner(self):
        first = self.hub.send(1, "owner", self.fields())
        self.store.claim_next(2)
        body = f"Delivered\n\n<!-- real-agent:note-{first['note_id']}-retry-1 -->"
        self.store.begin_send(first["note_id"], body, target="replied", result_json=json.dumps({
            "publication": {"status": "published", "mr_iid": 39, "commit": "a" * 40},
            "hub_issue": {"status": "confirmed", "iid": 56}}))
        [turn] = self.hub.read(1, first["conversation_id"])["tasks"]
        self.assertEqual(turn["reply"], "Delivered")
        self.assertEqual(self.store.get_task(first["note_id"]).reply_body, body)
        for kind, iid in (("mr", 39), ("issue", 56)):
            subject = {"project_id": 98, "kind": kind, "iid": iid}
            [related] = self.hub.related(1, subject)["conversations"]
            self.assertEqual(related["id"], first["conversation_id"])
            self.assertEqual(self.hub.related(2, subject)["conversations"], [])

    def test_tracked_older_turn_refreshes_its_authoritative_result(self):
        first = self.hub.send(1, "owner", self.fields(grants=["issue_create"]))
        self.store.claim_next(1)
        for _ in range(21):
            self.hub.send(1, "owner", self.fields(conversation_id=first["conversation_id"]))
        self.store.begin_send(first["note_id"], "Could not create issue", target="replied")
        self.store.complete_replied(first["note_id"], first["note_id"])
        latest = self.hub.read(1, first["conversation_id"])["tasks"]
        self.assertNotIn(first["note_id"], {turn["note_id"] for turn in latest})
        [older] = self.hub.read(1, first["conversation_id"], tracked=[first["note_id"]])["tasks"]
        self.assertEqual((older["state"], older["issue_delivery"]), ("replied", "unconfirmed"))

    def test_hub_compute_slot_is_not_a_retention_candidate_for_the_same_numbered_mr(self):
        manager = Mock(projects=self.projects)
        manager.client.call.return_value = {"keys": ["98-hub-1", "98-mr-1"]}
        retention = Retention(self.store, manager, Mock(), self.gitlab)
        identity = WorkspaceIdentity(98, "MergeRequest", 1)
        scopes, _, disk = retention.scopes(98, 1, None)
        self.assertEqual(scopes, [identity])
        self.assertEqual(disk, {(98, "MergeRequest", 1): {"98-mr-1"}})

    def test_conversation_list_pages_and_older_direct_reads_are_owner_checked(self):
        turns = [self.hub.send(1, "owner", self.fields()) for _ in range(51)]
        page = self.hub.list(1)
        self.assertEqual(len(page["conversations"]), 50)
        next_page = self.hub.list(1, before=page["next_before_conversation_id"])
        [old] = next_page["conversations"]
        self.assertEqual(old["id"], turns[0]["conversation_id"])
        self.assertEqual(self.hub.read(1, old["id"])["conversation"]["id"], old["id"])

    def test_supervisor_exposes_only_the_pinned_baseline_for_hub_recovery(self):
        note = self.hub.send(1, "owner", self.fields())["note_id"]
        task = self.store.get_task(note)
        identity = WorkspaceIdentity.from_key(task.workspace_key)
        manager = TaskManager(self.store_path.parent / "broker", self.projects, Mock(), Mock(), task_store=self.store)
        self.addCleanup(manager.close)
        host = WorkerHost.__new__(WorkerHost)
        host.tasks = manager
        self.assertIn("hub_baseline", Supervisor._registry["worker"][1])
        consumer = ControlWorkerExecutor(host, projects=self.projects, gitlab=self.gitlab)
        context = SimpleNamespace(task=task, deadline_monotonic=None)
        self.assertIs(consumer.resolve_baseline(identity, context), self.gitlab.project_baseline.return_value)
        pinned = {"project_id": 98, "iid": identity.iid, "source_project_id": 98,
                  "source_branch": "main", "head_sha": "a" * 40, "target_branch": "main"}
        directory = manager.directory(note)
        directory.mkdir()
        (directory / "state.json").write_text(json.dumps(
            {"status": "completed", "request": {"baseline": pinned, "task": {"noteable_type": "Hub"}}}))
        self.assertFalse((manager.jobs / directory.name).exists())
        self.assertEqual(consumer.resolve_baseline(identity, context).head_sha, pinned["head_sha"])
        self.gitlab.project_baseline.assert_called_once()

    def test_existing_hub_journal_moves_out_of_the_legacy_worker_directory_on_start(self):
        note = self.hub.send(1, "owner", self.fields())["note_id"]
        root = self.store_path.parent / "broker"
        root.mkdir(mode=0o700)
        original = root / "jobs" / f"note-{note}"
        original.mkdir(parents=True)
        state = {"status": "completed", "result": {"body": "Existing result"}}
        (original / "state.json").write_text(json.dumps(state))
        manager = TaskManager(root, self.projects, Mock(), Mock(), task_store=self.store)
        self.addCleanup(manager.close)
        self.assertFalse(original.exists())
        self.assertEqual(manager.status(note), state)

    def test_kept_results_recovery_targets_the_hub_scope_and_restores_the_receipt(self):
        turn = self.hub.send(1, "owner", self.fields())
        follow = self.hub.send(1, "owner", self.fields(conversation_id=turn["conversation_id"]))
        manager = Mock(projects=self.projects)
        paths = {f"note-{item['note_id']}": [f"results/note-{item['note_id']}/output.txt"] for item in (turn, follow)}
        manager.client.call.return_value = {"batches": paths}
        retention = Retention(self.store, manager, Mock(), self.gitlab)
        retention.run(project=98, hub=turn["conversation_id"], build_action="retry-keep")
        manager.client.call.assert_called_once_with("retention", action="retry-keep", key=f"98-hub-{turn['conversation_id']}")
        tasks = self.hub.read(1, turn["conversation_id"])["tasks"]
        self.assertEqual({f"note-{task['note_id']}": task["artifacts"] for task in tasks}, paths)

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

    def test_restart_claim_can_reconcile_an_ordinary_hub_turn_at_its_attempt_limit(self):
        first = self.hub.send(1, "owner", self.fields())
        self.assertEqual(self.store.claim_next(1).attempts, 1)
        self.assertEqual(self.store.recover_inflight()["requeued"], 1)
        recovered = self.store.claim_next(1)
        self.assertEqual((recovered.note_id, recovered.attempts), (first["note_id"], 1))
        self.assertFalse(recovered.attempt_limit_reached)

    def test_confirmation_survives_replacing_the_interrupted_worker_result(self):
        first = self.hub.send(1, "owner", self.fields(grants=["issue_create"]))
        self.store.claim_next(1)
        self.store.record_hub_issue(first["note_id"], {"kind": "issue", "iid": 7, "status": "confirmed"})
        self.store.begin_send(first["note_id"], "Worker interrupted", target="failed", result_json='{"status":"failed"}')
        self.store.complete_replied(first["note_id"], first["note_id"])
        [turn] = self.hub.read(1, first["conversation_id"])["tasks"]
        self.assertEqual(turn["outputs"], [{"kind": "issue", "iid": 7}])
        self.assertEqual(turn["issue_delivery"], "confirmed")
        self.assertEqual(self.hub.related(1, {"project_id": 98, "kind": "issue", "iid": 7})["conversations"][0]["id"],
                         first["conversation_id"])

    def test_admission_gate_ends_when_the_deployment_process_releases_its_lock(self):
        directory = self.store_path.parent
        task = self.hub.send(1, "owner", self.fields())
        gate = directory / "hub-admission.lock"
        gate.touch()
        with patch.dict("real_agent.hub.SETTINGS", {"CONFIG_DIR": str(directory)}):
            with gate.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                with self.assertRaisesRegex(ProgressError, "hub_temporarily_paused"):
                    self.hub.send(1, "owner", self.fields())
                with self.assertRaisesRegex(ProgressError, "hub_temporarily_paused"):
                    self.hub.act(1, {**task, "action": "resume"})
                with self.assertRaisesRegex(ProgressError, "hub_temporarily_paused"):
                    self.hub.act(1, {**task, "action": "retry", "expected_attempt": 1})
            self.assertTrue(gate.exists())
            self.assertIn("note_id", self.hub.send(1, "owner", self.fields()))
