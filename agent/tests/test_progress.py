"""Native progress streaming and the server-to-server HTTP contract."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from real_agent.agent_backend import launch_route
from real_agent.httpd import AgentHTTPServer, MR_PAUSE_PATH, MR_RESUME_PATH, MR_RETRY_PATH, MR_STOP_PATH
from real_agent.progress import MRProgress
from real_agent.progress_stream import PROGRESS_READ_BYTES, ProgressReader
from real_agent.store import PROGRESS_EVENT_LIMIT, PROGRESS_MESSAGE_LIMIT, Store
from tests.support import DISCUSSION_B, make_config, make_store
from tests.test_store import enqueue


class ProgressStreamTests(unittest.TestCase):
    def test_claude_only_exposes_marked_assistant_text_after_frame_is_complete(self):
        event = {"type": "assistant", "message": {"content": [
            {"type": "thinking", "text": "<!-- ra-progress --> inspect_ci"},
            {"type": "tool_use", "name": "Bash", "input": {"cmd": "<!-- ra-progress --> inspect_ci"}},
            {"type": "text", "text": ("普通回复\n<!-- ra-progress --> inspect_diff\n"
                                      "<!-- ra-progress --> cat /workspace/.env\n"
                                      "<!-- ra-progress --> tests_result 12 2\n"
                                      "<!-- ra-progress --> tests_result 100000 2\n"
                                      "<!-- ra-progress --> AWS_SECRET_ACCESS_KEY=fixture\n"
                                      "<!-- ra-progress --> inspect_diff secret suffix")},
        ]}}
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "stdout"
            reader = ProgressReader(path, "claude-code")
            self.assertEqual(list(reader.read()), [])
            payload = json.dumps(event, ensure_ascii=False).encode() + b"\n"
            path.write_bytes(payload[:len(payload) // 2])
            self.assertEqual(list(reader.read()), [])
            with path.open("ab") as stream:
                stream.write(payload[len(payload) // 2:])
                stream.write(json.dumps({**event, "parent_tool_use_id": "subagent"}).encode() + b"\n")
            self.assertEqual(list(reader.read()), [{"activity": "inspect_diff"},
                                                   {"activity": "tests_result", "passed": 12, "failed": 2}])
            self.assertEqual(list(reader.read()), [])

    def test_opencode_resyncs_after_an_overlarge_line_and_ignores_synthetic_text(self):
        def event(text, synthetic=False):
            return json.dumps({"type": "text", "part": {"text": text, "synthetic": synthetic}}).encode() + b"\n"

        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "stdout"
            path.write_bytes(b"{" + b"0" * PROGRESS_READ_BYTES
                             + event("<!-- ra-progress --> inspect_ci")
                             + event("<!-- ra-progress --> inspect_ci", synthetic=True)
                             + event("<!-- ra-progress --> verify_finding"))
            reader = ProgressReader(path, "opencode")
            self.assertEqual(list(reader.read()), [])
            self.assertEqual(list(reader.read()), [{"activity": "verify_finding"}])

    def test_claude_public_message_and_latest_single_call_cached_input(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "stdout"
            model = "claude-sonnet-5-5"
            mark = "<!-- ra-progress --> message "
            events = [
                {"type": "assistant", "parent_tool_use_id": "subagent", "message": {"content": [
                    {"type": "text", "text": mark + "subagent output"}]}},
                {"type": "assistant", "message": {"model": model, "content": [
                    {"type": "thinking", "text": mark + "private reasoning"},
                    {"type": "tool_use", "input": {"command": mark + "tool arguments"}},
                    {"type": "text", "text": "Untagged final text\n" + mark + "MPI 已核对，两个用例均已通过。\n" +
                     mark + "测试地址https://fixture.invalid\n" + mark + "输出sk-fixture123\n" +
                     mark + "请打开/home/fixture/state\n" + mark + "ｇｌｐａｔ－ｆｉｘｔｕｒｅ\n" +
                     mark + "split\u202etext\n" + mark + "a" * 241}],
                    "usage": {"input_tokens": 200, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 500}}},
                {"type": "assistant", "message": {"model": model, "content": [],
                    "usage": {"input_tokens": 100, "cache_read_input_tokens": 1800, "cache_creation_input_tokens": 30}}},
                {"type": "result", "result": mark + "terminal reply", "modelUsage": {
                    model: {"inputTokens": 5_000, "contextWindow": 1_000_000},
                    "side-model": {"contextWindow": 200_000}}},
            ]
            path.write_text("".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events))
            reader = ProgressReader(path, "claude-code")
            self.assertEqual(list(reader.read()), [{"stage": "agent_message", "message": "MPI 已核对，两个用例均已通过。"}])
            self.assertEqual(reader.take_usage(), {"input_tokens": 1930, "reported_model": model,
                                                   "context_window": 1_000_000, "window_source": "cli"})
            reader.reset(reader.offset)
            self.assertEqual(list(reader.read()), [])
            self.assertIsNone(reader.take_usage())

    def test_claude_assistant_model_can_be_reported_before_any_token_count(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "stdout"
            path.write_text(json.dumps({"type": "assistant", "message": {"model": "remote-model", "content": []}}) + "\n")
            reader = ProgressReader(path, "claude-code")
            self.assertEqual(list(reader.read()), [])
            self.assertEqual(reader.take_usage(), {"reported_model": "remote-model"})

    def test_launch_route_attests_flags_and_selected_cli_configuration_only(self):
        requested = {"provider": "wrong-provider", "model": "wrong-model", "effort": "xhigh", "vendor": "REAL 转发"}
        claude = launch_route("claude-code", ["claude", "--model", "actual-claude", "--effort", "low"],
                              {"ANTHROPIC_BASE_URL": "https://fixture.invalid"}, requested, "new")
        self.assertEqual(claude, {"backend": "claude-code", "provider": "anthropic", "model": "actual-claude",
                                  "effort": "low", "context": "new", "vendor": "REAL 转发"})
        configuration = {"provider": {"ra-relay": {"npm": "@ai-sdk/openai-compatible", "models": {
            "model": {"id": "example/actual-model", "options": {"apiKey": "test-value"}}}}}}
        opencode = launch_route("opencode", ["opencode", "--model", "ra-relay/model", "--variant", "high"],
                                {"OPENCODE_CONFIG_CONTENT": json.dumps(configuration)},
                                {**requested, "profile": "relay"}, "resumed")
        self.assertEqual(opencode, {"backend": "opencode", "provider": "openai-compatible",
                                    "model": "example/actual-model", "effort": "high", "profile": "relay",
                                    "context": "resumed", "vendor": "REAL 转发"})
        self.assertNotIn("requested", json.dumps((claude, opencode)))
        self.assertNotIn("test-value", json.dumps(opencode))

    def test_opencode_step_usage_and_explicit_message_only(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "stdout"
            mark = "<!-- ra-progress --> message "
            events = [
                {"type": "text", "part": {"text": mark + "Checked the test fixture."}},
                {"type": "text", "part": {"text": mark + "compaction", "synthetic": True}},
                {"type": "tool_use", "part": {"text": mark + "tool"}},
                {"type": "step_finish", "part": {"tokens": {"input": 124, "output": 999, "reasoning": 777,
                                                           "cache": {"read": 5000, "write": 40}}}},
                {"type": "step_finish", "part": {"tokens": {"input": True, "cache": {"read": 0, "write": 0}}}},
            ]
            path.write_text("".join(json.dumps(event) + "\n" for event in events))
            reader = ProgressReader(path, "opencode", configured_window=240_000)
            self.assertEqual(list(reader.read()), [{"stage": "agent_message", "message": "Checked the test fixture."}])
            self.assertEqual(reader.take_usage(), {"input_tokens": 5164, "context_window": 240_000,
                                                   "window_source": "configured"})


BRIDGE_KEY = "nativefixturebridge00000000000000000000"


class ProgressTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = make_store(temporary.name)
        self.server = AgentHTTPServer(("127.0.0.1", 0), None, self.store, make_config(progress_key=BRIDGE_KEY),
                                      request_stop=self.request_stop, request_pause=self.request_pause,
                                      request_resume=self.request_resume, request_retry=self.store.retry_failed)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request_stop(self, **fields):
        return self.store.request_stop(**fields, running_allowed=True)

    def request_pause(self, **fields):
        return self.store.request_pause(**fields, running_allowed=True)

    def request_resume(self, project_id, iid, note_id, actor_id, *, noteable_type="MergeRequest"):
        return self.store.resume_paused(project_id, iid, note_id, noteable_type=noteable_type)

    def request(self, *, authorization=f"Bearer {BRIDGE_KEY}", url="/progress/mr?project_id=98&iid=893",
                stop=None, action=None, identity=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {"Authorization": authorization} if authorization else {}
        try:
            if stop is not None:
                conn.request("POST", MR_STOP_PATH, json.dumps(stop), {**headers, "Content-Type": "application/json"})
            elif action:
                conn.request("POST", action, json.dumps(identity), {**headers, "Content-Type": "application/json"})
            else:
                conn.request("GET", url, headers=headers)
            result = conn.getresponse()
            return result.status, result.getheader("Cache-Control"), json.load(result)
        finally:
            conn.close()

    def test_projection_keeps_only_the_requested_mr_and_public_events(self):
        enqueue(self.store, note_id=1, body="@real-agent private fixture prompt")
        enqueue(self.store, note_id=2, project_id=496)
        enqueue(self.store, note_id=3, iid=21)
        enqueue(self.store, note_id=4, discussion_id=DISCUSSION_B)
        enqueue(self.store, note_id=5, noteable_type="Issue")
        enqueue(self.store, note_id=6, mode="dry_run")
        self.store.claim_next(2)
        self.store.record_progress(1, "checking_mr")
        self.store.begin_send(1, "private fixture reply")
        self.store.mark_replied(1, 501)
        status, cache, body = self.request()
        self.assertEqual((status, cache), (200, "no-store"))
        self.assertEqual((body["project_id"], body["iid"]), (98, 893))
        self.assertEqual(body["bot_username"], "real-agent")
        queued, task = body["tasks"]
        self.assertEqual((queued["note_id"], queued["discussion_id"]), (4, DISCUSSION_B))
        self.assertEqual((task["note_id"], task["reply_note_id"]), (1, 501))
        self.assertEqual(task["events"][0]["stage"], "checking_mr")
        self.assertNotIn("private fixture", json.dumps(body))

    def test_issue_panel_controls_only_its_own_notes_and_projects_safe_events(self):
        enqueue(self.store, note_id=1, noteable_type="Issue")
        enqueue(self.store, note_id=2)
        root = "/progress/issue"
        identity = {"project_id": 98, "iid": 893, "note_id": 1, "actor_id": 7}
        self.assertEqual(self.request(url=f"{root}?project_id=98&iid=893", authorization="")[0], 401)
        for action in ("pause", "resume", "stop", "retry"):
            request = {**identity, "expected_attempt": 1} if action == "retry" else identity
            self.assertEqual(self.request(action=f"/progress/mr/{action}", identity=request)[0], 404)
            self.assertEqual(self.request(action=f"{root}/{action}", identity={**request, "note_id": 2})[0], 404)
        self.assertEqual(self.request(action=f"{root}/pause", identity=identity)[2], {"status": "paused"})
        self.assertEqual(self.request(action=f"{root}/resume", identity=identity)[2], {"status": "queued"})
        self.assertEqual(self.store.claim_next(2).note_id, 1)
        self.store.record_progress(1, "running_compute")
        self.store.record_progress(1, "agent_message", message="Private source detail")
        row, = self.request(url=f"{root}?project_id=98&iid=893")[2]["tasks"]
        self.assertEqual(row["note_id"], 1)
        self.assertEqual([event["stage"] for event in row["events"]], ["running_compute"])
        self.assertEqual(self.request(action=f"{root}/stop", identity=identity)[2], {"status": "stopping"})

    def test_disabled_wrong_key_and_untrusted_source_provide_no_progress(self):
        self.assertEqual(self.request(authorization="")[0], 401)
        self.assertEqual(self.request(authorization="Bearer fixture-user")[0], 401)
        self.server.config = make_config(progress_key=BRIDGE_KEY, allowed_sources=("192.0.2.42/32",))
        self.assertEqual(self.request()[0], 404)
        self.server.progress = MRProgress(self.store, "", "real-agent")
        self.server.config = make_config()
        self.assertEqual(self.request()[0], 404)

    def test_discussion_filter_applies_before_the_global_progress_limit(self):
        discussion_id = "a" * 40
        enqueue(self.store, note_id=1, discussion_id=discussion_id)
        for note_id in range(2, 24):
            enqueue(self.store, note_id=note_id, discussion_id="b" * 40)
        self.assertNotIn(1, [task["note_id"] for task in self.request()[2]["tasks"]])
        url = f"/progress/mr?project_id=98&iid=893&discussion_id={discussion_id}"
        status, cache, result = self.request(url=url)
        self.assertEqual((status, cache), (200, "no-store"))
        self.assertEqual([task["note_id"] for task in result["tasks"]], [1])
        self.assertEqual(self.request(url=url + "&discussion_id=" + discussion_id)[0], 400)
        self.assertEqual(self.request(url=url.replace(discussion_id, "abc"))[0], 400)

    def test_scoped_progress_keyset_visits_all_retained_rounds_once(self):
        discussion_id = "a" * 40
        for note_id in range(1, 26):
            enqueue(self.store, note_id=note_id, discussion_id=discussion_id)
        self.store.claim_next(3)
        url = f"/progress/mr?project_id=98&iid=893&discussion_id={discussion_id}"
        first = self.request(url=url)[2]
        self.assertEqual([task["note_id"] for task in first["tasks"]], list(range(25, 5, -1)))
        self.assertEqual(first["next_before_note_id"], 6)
        tracked = self.request(url=f"{url}&tracked_note_ids=1,5,99")[2]
        self.assertEqual([task["note_id"] for task in tracked["tasks"]], [5, 1])
        self.assertIsNone(tracked["next_before_note_id"])
        final = self.request(url=f"{url}&before_note_id={first['next_before_note_id']}")[2]
        self.assertEqual([task["note_id"] for task in final["tasks"]], [5, 4, 3, 2, 1])
        self.assertEqual(final["tasks"][-1]["state"], "running")
        self.assertIsNone(final["next_before_note_id"])
        unscoped = self.request()[2]
        self.assertEqual(unscoped["tasks"][0]["note_id"], 1)
        self.assertNotIn("next_before_note_id", unscoped)
        for invalid in ("0", "bad", "", str(2**53), "1&before_note_id=2"):
            self.assertEqual(self.request(url=f"{url}&before_note_id={invalid}")[0], 400)
        self.assertEqual(self.request(url="/progress/mr?project_id=98&iid=893&before_note_id=2")[0], 400)
        self.assertEqual(self.request(url="/progress/mr?project_id=98&iid=893&tracked_note_ids=1")[0], 400)
        self.assertEqual(self.request(url=f"{url}&tracked_note_ids=1&before_note_id=5")[0], 400)

    def test_invalid_scope_and_stop_identity_are_rejected(self):
        self.assertEqual(self.request(url="/progress/mr?project_id=../x&iid=893")[0], 400)
        self.assertEqual(self.request(url="/progress/mr?project_id=98&iid=0")[0], 400)
        self.assertEqual(self.request(url="/progress/mr?project_id=98&iid=1&iid=2")[0], 400)
        enqueue(self.store, note_id=1)
        stop = {"project_id": 98, "iid": 893, "note_id": 1, "actor_id": 7}
        self.assertEqual(self.request(stop={**stop, "actor_id": True})[0], 400)
        self.assertEqual(self.request(stop={**stop, "iid": 21})[0], 404)
        self.assertEqual(self.request(stop=stop, authorization="")[0], 401)
        self.assertEqual(self.store.get_task(1).state, "queued")

    def test_progress_ignores_legacy_text_and_allows_only_typed_updates(self):
        enqueue(self.store, note_id=1)
        self.store.claim_next(3)
        with closing(self.store._connect()) as conn:
            conn.execute("INSERT INTO task_progress (note_id, events) VALUES (?, ?)", (1, json.dumps([
                {"stage": "agent_update", "at": "old", "message": "old raw text"},
                {"stage": "agent_update", "at": "old", "activity": "inspect_diff", "message": "mixed raw text"},
            ])))
        with self.assertRaises(ValueError):
            self.store.record_progress(1, "agent_update", activity="raw command")
        with self.assertRaises(ValueError):
            self.store.record_progress(1, "agent_update", activity="tests_result", passed=True, failed=0)
        self.store.record_progress(1, "agent_update", activity="tests_result", passed=12, failed=2)
        task, = self.request()[2]["tasks"]
        self.assertEqual([event["activity"] for event in task["events"]], ["inspect_diff", "tests_result"])
        self.assertNotIn("raw text", json.dumps(task))
        self.assertEqual({k: task["events"][-1][k] for k in ("passed", "failed")}, {"passed": 12, "failed": 2})

    def test_latest_telemetry_survives_the_bounded_public_message_trail(self):
        enqueue(self.store, note_id=1)
        self.store.claim_next(3)
        route = {"backend": "claude-code", "provider": "anthropic", "context": "new", "vendor": "REAL 中转站",
                 "model": "anthropic/claude-sonnet-5-5-20260930", "effort": "xhigh",
                 "selector": "jev-latest", "selector_protocol": "jev", "endpoint": "https://fixture.invalid"}
        self.store.record_progress(1, "execution_route", route=route)
        self.store.record_progress(1, "agent_message", message="已读完这轮改动。")
        self.assertEqual([e["stage"] for e in self.request()[2]["tasks"][0]["events"]],
                         ["execution_route", "agent_message"])
        for count in range(max(PROGRESS_EVENT_LIMIT, PROGRESS_MESSAGE_LIMIT) + 4):
            self.store.record_progress(1, "agent_message", message=f"复核测试用例 {count}。")
            self.store.record_progress(1, "agent_update", activity="tests_result", passed=count, failed=0)
            self.store.record_progress(1, "context_usage", usage={"input_tokens": count + 200})
        self.store.record_progress(1, "agent_message", message="请检查密码 fixture123")
        events = self.request()[2]["tasks"][0]["events"]
        launch, = [e for e in events if e["stage"] == "execution_route"]
        self.assertEqual(launch["model"], route["model"])
        self.assertEqual(launch["selector_protocol"], "jev")
        self.assertNotIn("endpoint", launch)
        usage, = [e for e in events if e["stage"] == "context_usage"]
        self.assertEqual(usage["input_tokens"], max(PROGRESS_EVENT_LIMIT, PROGRESS_MESSAGE_LIMIT) + 203)
        messages = [e["message"] for e in events if e["stage"] == "agent_message"]
        self.assertEqual(len(messages), PROGRESS_MESSAGE_LIMIT)
        self.assertEqual(messages[0], "已读完这轮改动。")
        self.assertEqual(sum(e["stage"] == "agent_update" for e in events), PROGRESS_EVENT_LIMIT)
        self.assertNotIn("fixture123", json.dumps(events))
        self.store.record_progress(1, "execution_route", route={**route, "context": "resumed"})
        restarted = self.request()[2]["tasks"][0]["events"]
        self.assertNotIn("context_usage", [e["stage"] for e in restarted])
        self.assertEqual(restarted[-1]["context"], "resumed")
        self.store.record_progress(1, "context_usage", usage={"reported_model": "claude-sonnet-5-5"})
        actual = self.request()[2]["tasks"][0]["events"][-1]
        self.assertEqual(actual["reported_model"], "claude-sonnet-5-5")
        self.assertNotIn("input_tokens", actual)

    def test_public_updates_keep_one_message_per_activity_and_preserve_new_milestones(self):
        enqueue(self.store, note_id=1)
        self.store.claim_next(3)
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "stdout"
            prefix = "<!-- ra-progress --> message "
            updates = ["inspect_ci 流水线通过，正在核对作业。", "inspect_ci 已确认流水线成功，逐项核对作业。",
                       "verify_finding 两项作业均通过。", "inspect_ci 再次确认流水线成功。"]
            output.write_text("".join(json.dumps({"type": "text", "part": {"text": prefix + update}}) + "\n"
                                      for update in updates))
            for event in ProgressReader(output, "opencode").read():
                self.store.record_progress(1, **event)

        task, = self.request()[2]["tasks"]
        self.assertEqual([event["message"] for event in task["events"] if event["stage"] == "agent_message"],
                         ["流水线通过，正在核对作业。", "两项作业均通过。"])

    def test_progress_migration_preserves_public_messages_independently_of_event_history(self):
        enqueue(self.store, note_id=1)
        self.store.claim_next(3)
        with closing(self.store._connect()) as conn:
            conn.execute("ALTER TABLE task_progress DROP COLUMN messages")
            conn.execute("INSERT INTO task_progress (note_id, events) VALUES (?, ?)", (1, json.dumps([
                {"stage": "agent_message", "at": "2026-12-07T00:00:00Z", "message": "Tests have started."},
                {"stage": "checking_mr", "at": "2026-12-07T00:00:01Z"},
            ])))
        reopened = Store(self.store.path)
        for count in range(PROGRESS_EVENT_LIMIT + 1):
            reopened.record_progress(1, "agent_update", activity="tests_result", passed=count, failed=0)
        self.assertEqual(reopened.request_pause(98, 893, 1, 7, running_allowed=True), "pausing")
        record, = reopened.mr_progress(98, 893)
        self.assertEqual(record["events"][0]["message"], "Tests have started.")
        self.assertEqual(record["events"][-1]["stage"], "pause_requested")

    def test_stop_is_idempotent_and_the_next_discussion_task_can_be_claimed(self):
        enqueue(self.store, note_id=1)
        enqueue(self.store, note_id=2)
        enqueue(self.store, note_id=3, iid=21)
        self.assertEqual(self.store.claim_next(3).note_id, 1)
        stop = {"project_id": 98, "iid": 893, "note_id": 1, "actor_id": 7}
        self.assertEqual(self.request(stop=stop), (202, "no-store", {"status": "stopping"}))
        self.assertEqual(self.request(stop=stop)[2], {"status": "stopping"})
        running, queued = self.request()[2]["tasks"]
        self.assertEqual((running["note_id"], queued["note_id"]), (1, 2))
        self.assertEqual(running["events"][-1]["stage"], "stop_requested")
        self.assertFalse(self.store.begin_send(1, "already stopped"))
        self.store.requeue(1, "do not retry")
        self.assertEqual(self.store.get_task(1).state, "running")
        self.assertEqual(self.store.claim_next(3).note_id, 3)
        self.assertTrue(self.store.finish_stopped(1))
        self.assertEqual(self.request(stop=stop)[2], {"status": "canceled"})
        self.assertEqual(self.store.claim_next(3).note_id, 2)
        self.assertEqual(self.store.get_task(1).attempts, 1)

    def test_queued_stop_does_not_run_and_sending_cannot_be_stopped(self):
        enqueue(self.store, note_id=1)
        enqueue(self.store, note_id=2)
        stop = {"project_id": 98, "iid": 893, "note_id": 1, "actor_id": 7}
        self.assertEqual(self.request(stop=stop)[2], {"status": "canceled"})
        self.assertEqual(self.store.get_task(1).attempts, 0)
        self.assertEqual(self.store.claim_next(3).note_id, 2)
        self.assertTrue(self.store.begin_send(2, "reply pending"))
        self.assertEqual(self.request(stop={**stop, "note_id": 2})[0], 409)
        self.assertEqual(self.store.get_task(2).state, "sending")

    def test_queued_pause_reserves_order_for_same_mr_and_can_resume_or_stop(self):
        enqueue(self.store, note_id=1)
        enqueue(self.store, note_id=2, discussion_id=DISCUSSION_B)
        enqueue(self.store, note_id=3, iid=21)
        identity = {"project_id": 98, "iid": 893, "note_id": 1, "actor_id": 7}
        self.assertEqual(self.request(action=MR_PAUSE_PATH, identity={**identity, "iid": 21})[0], 404)
        self.assertEqual(self.request(action=MR_PAUSE_PATH, identity=identity, authorization="")[0], 401)
        for _ in range(2):
            self.assertEqual(self.request(action=MR_PAUSE_PATH, identity=identity),
                             (202, "no-store", {"status": "paused"}))
        paused, waiting = self.request()[2]["tasks"]
        self.assertEqual(paused["events"][-1]["stage"], "pause_requested")
        self.assertEqual((paused["state"], paused["can_pause"], paused["can_resume"]), ("paused", False, True))
        self.assertEqual(waiting["state"], "queued")
        self.assertEqual(self.store.claim_next(3).note_id, 3)
        self.assertIsNone(self.store.claim_next(3))
        self.assertEqual(self.request(action=MR_RESUME_PATH, identity=identity),
                         (202, "no-store", {"status": "queued"}))
        claimed = self.store.claim_next(3)
        self.assertEqual((claimed.note_id, claimed.attempts), (1, 1))
        self.assertEqual(self.request(action=MR_PAUSE_PATH, identity=identity)[2], {"status": "pausing"})
        task = self.request()[2]["tasks"][0]
        self.assertFalse(task["can_resume"])
        self.assertEqual(self.request(action=MR_RESUME_PATH, identity=identity)[0], 409)
        self.store.requeue(1, "safe retry boundary")
        self.assertEqual(self.request(stop=identity)[2], {"status": "canceled"})
        self.assertEqual(self.request(action=MR_RESUME_PATH, identity=identity)[0], 409)
        self.assertEqual(self.store.claim_next(3).note_id, 2)

    def test_restart_before_pause_checkpoint_parks_instead_of_replaying(self):
        enqueue(self.store, note_id=1)
        enqueue(self.store, note_id=2, iid=21)
        self.assertEqual(self.store.claim_next(3).note_id, 1)
        identity = {"project_id": 98, "iid": 893, "note_id": 1, "actor_id": 7}
        self.request(action=MR_PAUSE_PATH, identity=identity)
        self.request(action=MR_PAUSE_PATH, identity={**identity, "note_id": 2, "iid": 21})
        self.assertEqual(self.store.recover_inflight(), {"requeued": 0, "needs_review": 1})
        self.assertEqual(self.store.get_task(1).state, "needs_review")
        self.assertEqual(self.store.get_task(2).state, "paused")
        self.assertEqual(self.request(action=MR_RESUME_PATH, identity=identity)[0], 409)

    def test_restart_after_resumed_delivery_claim_preserves_the_exact_outbox(self):
        enqueue(self.store, note_id=1)
        self.assertEqual(self.store.claim_next(3).note_id, 1)
        identity = {"project_id": 98, "iid": 893, "note_id": 1, "actor_id": 7}
        self.assertEqual(self.request(action=MR_PAUSE_PATH, identity=identity)[0], 202)
        self.assertFalse(self.store.begin_send(1, "prepared reply", target="replied"))
        self.assertEqual(self.request(action=MR_RESUME_PATH, identity=identity)[0], 202)
        claimed = self.store.claim_next(3)
        self.assertEqual((claimed.state, claimed.reply_body, claimed.attempts), ("sending", "prepared reply", 1))
        self.assertEqual(self.request(action=MR_PAUSE_PATH, identity=identity)[0], 409)
        self.assertEqual(self.store.recover_inflight(), {"requeued": 0, "needs_review": 1})
        self.assertIsNone(self.store.claim_next(3))
        pending, = self.store.pending_deliveries()
        self.assertEqual((pending.note_id, pending.reply_body, pending.send_rejected), (1, "prepared reply", False))

    def test_a_pause_never_turns_an_unverified_delivery_into_a_resume_point(self):
        enqueue(self.store, note_id=1)
        self.assertEqual(self.store.claim_next(3).note_id, 1)
        identity = {"project_id": 98, "iid": 893, "note_id": 1, "actor_id": 7}
        self.assertEqual(self.request(action=MR_PAUSE_PATH, identity=identity)[0], 202)
        self.assertFalse(self.store.begin_send(1, "unverified review", target="needs_review",
                                              result_json='{"review":"unverified"}'))
        task = self.store.get_task(1)
        self.assertEqual((task.state, task.send_target, task.reply_body), ("needs_review", None, None))
        self.assertEqual(json.loads(task.result_json), {"review": "unverified"})
        self.assertFalse(self.store.pause_requested(1))
        self.assertEqual(self.request(action=MR_RESUME_PATH, identity=identity)[0], 409)
        projected, = self.request()[2]["tasks"]
        self.assertEqual((projected["state"], projected["can_resume"]), ("needs_review", False))
        self.assertEqual(projected["failure"], "outcome_unconfirmed")

    def test_retry_requires_the_current_attempt_and_preserves_prior_receipts(self):
        enqueue(self.store, note_id=1)
        intent = {"project_id": 98, "iid": 893, "note_id": 1, "actor_id": 7, "expected_attempt": 1}
        self.assertEqual(self.request(action=MR_RETRY_PATH, identity=intent)[0], 409)
        with self.subTest("validated identity"):
            self.assertEqual(self.request(action=MR_RETRY_PATH, identity={**intent, "iid": 21})[0], 404)
            self.assertEqual(self.request(action=MR_RETRY_PATH, identity={**intent, "expected_attempt": True})[0], 400)
            self.assertEqual(self.request(action=MR_RETRY_PATH, identity=intent, authorization="")[0], 401)

        original = self.store.claim_next(1)
        self.assertEqual((original.attempts, original.manual_retry_of), (1, None))
        self.assertTrue(self.store.begin_send(1, "first failure", target="failed",
                                             result_json='{"preflight_failure":"preflight_timeout"}'))
        self.assertTrue(self.store.complete_replied(1, 501))
        failed, = self.request()[2]["tasks"]
        self.assertEqual((failed["attempts"], failed["can_retry"], failed["failure"]), (1, True, "preflight_timeout"))
        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(self.request, action=MR_RETRY_PATH, identity=intent) for _ in range(2)]
            results = sorted([request.result(timeout=5) for request in requests], key=lambda result: result[0])
        self.assertEqual(results, [(202, "no-store", {"status": "queued"}),
                                   (409, "no-store", {"status": "cannot_retry"})])
        self.assertEqual(self.request(action=MR_RETRY_PATH, identity=intent)[0], 409)
        retry = self.store.claim_next(1)
        self.assertEqual((retry.attempts, retry.manual_retry_of, retry.attempt_limit_reached), (2, 1, False))
        self.assertTrue(self.store.begin_send(1, "second failure", target="failed",
                                             result_json='{"preflight_failure":"baseline_unavailable"}'))
        self.assertTrue(self.store.complete_replied(1, 502))
        failed, = self.request()[2]["tasks"]
        self.assertEqual((failed["attempts"], failed["can_retry"], failed["failure"]), (2, True, "baseline_unavailable"))
        self.assertEqual(self.request(action=MR_RETRY_PATH, identity=intent)[0], 409)
        self.assertEqual(self.request(action=MR_RETRY_PATH, identity={**intent, "expected_attempt": 2})[0], 202)
        retry = self.store.claim_next(1)
        self.assertEqual((retry.attempts, retry.manual_retry_of), (3, 2))
        event_kinds = [(e["stage"], e["reason"]) for e in self.request()[2]["tasks"][0]["events"]]
        self.assertEqual(event_kinds, [("manual_retry", "preflight_timeout"), ("manual_retry", "baseline_unavailable")])
        with closing(self.store._connect()) as db:
            receipts = db.execute("SELECT previous_reply_note_id FROM task_retries ORDER BY previous_attempts")
            self.assertEqual([row[0] for row in receipts], [501, 502])
        self.assertEqual(self.store.recover_inflight(), {"requeued": 0, "needs_review": 1})
        self.assertEqual(self.request(action=MR_RETRY_PATH, identity={**intent, "expected_attempt": 3})[0], 409)

    def test_needs_review_and_replaced_discussion_turns_cannot_be_retried(self):
        enqueue(self.store, note_id=1)
        self.store.claim_next(3)
        self.store.mark_needs_review(1, "unverified", result_json='{"preflight_failure":"preflight_timeout"}')
        identity = {"project_id": 98, "iid": 893, "note_id": 1, "actor_id": 7, "expected_attempt": 1}
        self.assertEqual(self.request(action=MR_RETRY_PATH, identity=identity)[0], 409)
        enqueue(self.store, note_id=2)
        self.store.claim_next(3)
        self.store.fail(2, "preflight", result_json='{"preflight_failure":"preflight_timeout"}')
        enqueue(self.store, note_id=3)
        self.assertEqual(self.request(action=MR_RETRY_PATH, identity={**identity, "note_id": 2})[0], 409)

    def test_interrupted_stop_requires_review_without_reexecuting(self):
        enqueue(self.store, note_id=1)
        self.store.claim_next(3)
        stop = {"project_id": 98, "iid": 893, "note_id": 1, "actor_id": 7}
        self.assertEqual(self.request(stop=stop)[0], 202)
        self.assertEqual(self.store.recover_inflight(), {"requeued": 0, "needs_review": 1})
        self.assertEqual(self.store.get_task(1).state, "needs_review")
        self.assertIsNone(self.store.claim_next(3))

    def test_an_intervening_queued_stop_does_not_hide_prior_possible_writes(self):
        for note in range(1, 4):
            enqueue(self.store, note_id=note)
        self.assertEqual(self.store.claim_next(3).note_id, 1)
        stop = {"project_id": 98, "iid": 893, "note_id": 1, "actor_id": 7}
        self.assertEqual(self.request(stop=stop)[0], 202)
        self.assertTrue(self.store.finish_stopped(1))
        self.assertEqual(self.request(stop={**stop, "note_id": 2})[2], {"status": "canceled"})
        task = asdict(self.store.get_task(3))
        preceding = self.store.stopped_predecessor(task)
        self.assertEqual(preceding["note_id"], 1)
        self.assertIn("read-only verification", preceding["response"])
        self.assertIsNone(self.store.stopped_predecessor({**task, "discussion_id": DISCUSSION_B}))
