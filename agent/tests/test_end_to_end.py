"""End-to-end test through the real HTTP listener.

Everything is synthetic: the payloads are generated locally, the GitLab API is
replaced by a recording transport, and the executor is the mock. No network
call leaves the machine and no token is used.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
import unittest

from real_agent.executor import MockExecutor
from real_agent.gitlab import GitLabClient, RecordingTransport
from real_agent.httpd import AgentHTTPServer
from real_agent.ingress import Ingress
from real_agent.store import STATE_QUEUED
from real_agent.worker import Worker
from tests.support import DISCUSSION_A, DISCUSSION_B, encoded, headers, make_config, make_store, note_payload


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.config = make_config(poll_interval=0.02)
        self.store = make_store()
        self.transport = RecordingTransport()
        self.client = GitLabClient(base_url="https://gitlab.example.invalid",
                                   token="t", transport=self.transport)
        self.worker = Worker(store=self.store, executor=MockExecutor(),
                             gitlab=self.client, poll_interval=0.02, max_attempts=3)
        self.worker.start()
        self.server = AgentHTTPServer(("127.0.0.1", 0), Ingress(self.config, self.store),
                                      self.store, self.config)
        self.port = self.server.server_address[1]
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.stop()
        self.worker.join(timeout=5)

    # -- helpers ----------------------------------------------------------

    def post(self, payload, hdrs=None):
        body = encoded(payload)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("POST", "/webhook/gitlab", body=body,
                         headers=hdrs if hdrs is not None else headers())
            response = conn.getresponse()
            return response.status, json.loads(response.read() or b"{}")
        finally:
            conn.close()

    def wait_for(self, note_id: int, state: str, timeout: float = 5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            task = self.store.get_task(note_id)
            if task is not None and task.state == state:
                return task
            time.sleep(0.02)
        task = self.store.get_task(note_id)
        self.fail(f"note {note_id} did not reach {state}; last state={task and task.state}")

    def get_health(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/healthz")
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    # -- scenarios --------------------------------------------------------

    def test_health_endpoint(self):
        status, body = self.get_health()
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

    def test_diff_note_is_answered_in_the_same_discussion(self):
        status, body = self.post(note_payload(note_id=3001, note_type="DiffNote",
                                              discussion_id=DISCUSSION_A))
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "queued")

        task = self.wait_for(3001, "replied")
        self.assertEqual(task.discussion_id, DISCUSSION_A)
        self.assertEqual(len(self.transport.requests), 1)
        self.assertIn(DISCUSSION_A, self.transport.requests[0]["url"])

    def test_review_final_comment_is_answered_in_its_own_thread(self):
        # A final comment is a plain top-level note with its own discussion id.
        status, _ = self.post(note_payload(note_id=3002, note_type=None,
                                           discussion_id=DISCUSSION_B,
                                           body="@real-agent 请总结这次 review"))
        self.assertEqual(status, 200)
        task = self.wait_for(3002, "replied")
        self.assertEqual(task.discussion_id, DISCUSSION_B)
        self.assertIn(DISCUSSION_B, self.transport.requests[0]["url"])

    def test_issue_comment_is_answered_on_the_issue(self):
        self.server.ingress.config = make_config(executor_name="worker", allowed_projects=("98",), worker_settings={"projects": {
            "98": {"path": "lab/sample", "allow_issue_tasks": True},
        }})
        status, _ = self.post(note_payload(note_id=3003, noteable_type="Issue", iid=512,
                                           discussion_id=DISCUSSION_A))
        self.assertEqual(status, 200)
        self.wait_for(3003, "replied")
        self.assertIn("/issues/512/discussions/", self.transport.requests[0]["url"])

    def test_batch_publish_claims_only_the_mentioned_comment(self):
        notes = [
            note_payload(note_id=3010, note_type="DiffNote", body="nit: rename this"),
            note_payload(note_id=3011, note_type="DiffNote", body="@real-agent 解释这里"),
            note_payload(note_id=3012, note_type="DiscussionNote", body="looks fine"),
        ]
        for payload in notes:
            status, _ = self.post(payload)
            self.assertEqual(status, 200)

        self.wait_for(3011, "replied")
        time.sleep(0.3)
        # comments without a mention never become tasks at all (R8)
        self.assertIsNone(self.store.get_task(3010))
        self.assertIsNone(self.store.get_task(3012))
        self.assertEqual(len(self.transport.requests), 1)
        self.assertIn("3011", self.transport.requests[0]["body"].decode())

    def test_duplicate_delivery_produces_one_reply(self):
        payload = note_payload(note_id=3020, note_type="DiffNote")
        self.assertEqual(self.post(payload)[1]["status"], "queued")
        self.assertEqual(self.post(payload)[1]["status"], "duplicate")
        self.post(payload)
        self.wait_for(3020, "replied")
        time.sleep(0.2)
        self.assertEqual(len(self.transport.requests), 1)

    def test_agent_reply_does_not_trigger_itself(self):
        status, body = self.post(note_payload(note_id=3030, author_id=4242,
                                              author_username="real-agent",
                                              body="@real-agent echo"))
        self.assertEqual(status, 200)
        self.assertEqual(body["reason"], "self_authored")
        self.assertIsNone(self.store.get_task(3030))
        self.assertEqual(self.transport.requests, [])

    def test_mention_in_code_block_does_nothing(self):
        status, body = self.post(note_payload(
            note_id=3040, body="see below\n```\n@real-agent do not run\n```\n"))
        self.assertEqual(body["reason"], "no_mention")
        self.assertIsNone(self.store.get_task(3040))

    def test_bad_token_over_http(self):
        status, body = self.post(note_payload(note_id=3050), hdrs=headers(token="wrong"))
        self.assertEqual(status, 401)
        self.assertIsNone(self.store.get_task(3050))

    def test_two_discussions_share_workspace_but_have_distinct_sessions(self):
        self.post(note_payload(note_id=3060, note_type="DiffNote",
                               discussion_id=DISCUSSION_A))
        self.wait_for(3060, "replied")
        self.post(note_payload(note_id=3061, note_type="DiffNote",
                               discussion_id=DISCUSSION_B))
        self.wait_for(3061, "replied")
        tasks = [self.store.get_task(n) for n in (3060, 3061)]
        self.assertEqual(tasks[0].workspace_key, tasks[1].workspace_key)
        self.assertNotEqual(tasks[0].session_key, tasks[1].session_key)
        self.assertEqual([self.store.get_session(t.session_key).turns for t in tasks], [1, 1])
        self.assertEqual(len(self.transport.requests), 2)
        self.assertNotEqual(self.transport.requests[0]["url"],
                            self.transport.requests[1]["url"])


if __name__ == "__main__":
    unittest.main()
