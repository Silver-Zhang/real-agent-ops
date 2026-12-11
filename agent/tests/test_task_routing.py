from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from real_agent.agent_backend import OpenCodeBackend
from real_agent.claude_backend import ClaudeCodeBackend
from real_agent.executor import ExecutionResult, ExecutionStatus
from real_agent.task_routing import RouteError, TaskRouter, runner_start_events
from tests.support import DISCUSSION_A, make_store
from tests.test_opencode import PipelineFixture
from tests.test_store import enqueue


@contextmanager
def selector_service(respond):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers["Authorization"], payload))
            status, response = respond(payload)
            self.send_response(status)
            self.end_headers()
            try:
                self.wfile.write(json.dumps(response).encode())
            except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                pass  # A deadline test closes its client before the fixture responds.

    with tempfile.TemporaryDirectory() as folder, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        root = Path(folder)
        cert, key = root / "cert", root / "key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, CREDENTIALS_DIRECTORY=folder, SSL_CERT_FILE=str(cert)):
                yield f"https://127.0.0.1:{server.server_port}/v1", root, calls
        finally:
            server.shutdown()
            thread.join()


def settings(endpoint="https://model.invalid/api"):
    base = {"model": "deepseek-flash", "endpoint": endpoint, "output_tokens": 128, "context_tokens": 1024,
            "timeout": 10, "allowed_efforts": ["low", "high"]}
    review = {**base, "profile": "review", "model": "review-pro", "effort": "high", "provider": "openai"}
    return {"backend": "opencode", "auto_selector_profile": "default",
            "backends": {"opencode": {"model": base, "model_profiles": {"default": base, "review": review}},
                         "claude-code": {"model": {**base, "model": "deepseek-flash"}},
                         "text-cli": {"type": "text-command"}}}


ROUTE = {"backend": "opencode", "profile": "default", "effort": "low"}


def decision_for(*, base="discussion", action="task", cli="keep", model="keep", effort="keep", auto_effort="low",
                 review_mode="inline"):
    return dict(base=base, cli=cli, model=model, effort=effort, auto_effort=auto_effort, action=action, review_mode=review_mode)


def choose_route(payload, *, action="task", backend=None, profile=None, model=None, effort="keep"):
    connection = "keep"
    if profile is not None or model is not None:
        options = payload["questions"]["model"]["criteria"]
        filters = {k: v for k, v in (("backend", backend), ("profile", profile), ("model", model)) if v is not None}
        connection = next(key for key, option in options.items() if isinstance(option, dict)
                          and all(option.get(k) == v for k, v in filters.items()))
    return decision_for(cli=backend or "keep", model=connection, effort=effort,
                        action="review" if action == "review_summary" else action,
                        review_mode="summary" if action == "review_summary" else "inline")


def chat_reply(decision):
    return 200, {"choices": [{"message": {"content": json.dumps(decision)}}]}


class TaskRoutingTests(unittest.TestCase):
    def test_issue_selector_only_gets_execution_settings(self):
        def choose(_selector, _state, questions, _timeout):
            self.assertEqual(set(questions), {"base", "cli", "model", "effort", "auto_effort"})
            return {key: decision_for(cli="claude-code")[key] for key in questions}

        router = TaskRouter(settings(), decide=choose)
        for enabled in (False, True):
            route = router.select({"allow_issue_development": enabled}, "修复缺陷并提 Draft MR", merge_request=False)
            self.assertEqual(route.action, "task")
            self.assertEqual(route.first["public"]["backend"], "claude-code")

    def test_deepseek_gets_every_comment_and_can_change_one_field_without_phrase_matching(self):
        comments = ("@real-agent 这轮拿 Claude Code 搭 Flash，强度上到 high。",
                    "@real-agent 接着。刚才那套继续，只把脑力降一档。", "@real-agent 继续",
                    "@real-agent 依照项目预设再过一遍这个 MR，还是只在此处告诉我结果。")
        picks = ({"backend": "claude-code", "model": "deepseek-flash", "effort": "high"},
                 {"backend": "claude-code", "model": "deepseek-flash", "effort": "low"},
                 {"backend": "claude-code", "model": "deepseek-flash", "effort": "low"}, ROUTE)
        expected_previous = None

        def respond(request):
            data = json.loads(request["messages"][1]["content"])
            state = data["state"]
            if expected_previous is None:
                self.assertIsNone(state["previous"])
            else:
                self.assertEqual(state["previous"]["effort"], expected_previous["effort"])
            index = comments.index(state["comment"])
            decisions = (choose_route(data, **picks[0]), decision_for(effort="low"), decision_for(),
                         decision_for(cli="project", model="project", effort="low", action="review", review_mode="summary"))
            return chat_reply(decisions[index])

        with selector_service(respond) as (endpoint, root, calls):
            (root / "task-decision-key").write_text("fixture-only")
            cfg = settings()
            cfg["decision_selector"] = {"protocol": "openai-compatible", "endpoint": endpoint,
                                        "model": "deepseek-flash", "credential_id": "task-decision-key"}
            router = TaskRouter(cfg)
            for index, comment in enumerate(comments):
                plan = router.select({}, comment, expected_previous, has_history=bool(index))
                public = plan.first["public"]
                for key, value in picks[index].items():
                    self.assertEqual(public[key], value)
                expected_previous = plan.metadata([{"stage": "AGENT_STARTED", "backend": public["backend"]}])["task_route"]
                self.assertTrue(expected_previous["executed"])
                self.assertNotIn("auto_route", plan.worker_fields())
            self.assertEqual(plan.workflow, "mr_review")
            self.assertEqual(plan.action, "review_summary")
            self.assertEqual(len(calls), len(comments))
            for path, auth, data in calls:
                self.assertEqual((path, auth, data["model"]), ("/v1/chat/completions", "Bearer fixture-only", "deepseek-flash"))
                self.assertEqual(data["response_format"], {"type": "json_object"})
                self.assertEqual(data["thinking"], {"type": "disabled"})
                self.assertEqual(data["temperature"], 0)
                self.assertNotIn("tools", data)
                self.assertNotIn("endpoint", str(data))
                self.assertNotIn("fixture-only", str(data))

    def test_rejects_extra_fields_unknown_routes_and_actions_without_guessing(self):
        for decision in (decision_for(model="other"), decision_for(action="push"),
                         {**decision_for(action="review"), "command": "anything"},
                         decision_for(effort=[]), decision_for(model="unavailable"),
                         decision_for(action="review_summary"), None):
            with self.subTest(decision=decision), self.assertRaises(RouteError):
                TaskRouter(settings(), decide=lambda *args: decision).select({}, "Any wording")

    def test_jev_uses_one_request_with_all_choices_and_does_not_get_secrets(self):
        def respond(request):
            self.assertEqual(set(request["questions"]), {"base", "cli", "model", "effort", "auto_effort"})
            result = {key: decision_for(model="deepseek-flash")[key] for key in request["questions"]}
            return 200, {"answers": {k: {"type": "choice", "choice": v, "confidence": .9}
                                     for k, v in result.items()}}

        with selector_service(respond) as (endpoint, root, calls):
            (root / "task-decision-key").write_text("fixture-jev")
            cfg = settings()
            cfg["decision_selector"] = {"protocol": "jev", "endpoint": endpoint,
                                        "model": "fixture-jev", "credential_id": "task-decision-key"}
            opus = {"model": "claude-opus-5-5", "endpoint": "https://relay.invalid", "output_tokens": 128}
            flash = {**cfg["backends"]["claude-code"]["model"], "allowed_efforts": ["high", "xhigh"]}
            cfg["backends"]["claude-code"].update(model=opus, model_profiles={"default": opus, "flash": flash})
            previous = {"backend": "claude-code", "profile": "default", "model": "claude-opus-5-5",
                        "provider": "anthropic", "effort": "xhigh"}
            comment = "@real-agent 换成deepseek继续完成"
            plan = TaskRouter(cfg).select({}, comment, previous, has_history=True)
            route = plan.first["public"]
            self.assertEqual((route["backend"], route["model"], route["effort"], route["selector"]),
                             ("claude-code", "deepseek-flash", "xhigh", "fixture-jev"))
            self.assertEqual(route["selector_protocol"], "jev")
            self.assertEqual(plan.action, "task")
            self.assertIsNone(plan.workflow)
            (path, auth, data), = calls
            self.assertEqual((path, auth), ("/v1/systemone", "Bearer fixture-jev"))
            self.assertIn(comment, str(data["state"]))
            self.assertIn("No CLI change requested", str(data["questions"]["cli"]))
            self.assertIn("continue with DeepSeek", data["questions"]["model"]["instructions"])
            self.assertNotIn("endpoint", str(data))

    def test_single_candidate_still_interprets_action_and_returns_default_context(self):
        cfg = {"backend": "text-cli", "backends": {"text-cli": {"type": "text-command"}}}
        seen = []
        def decide(_selector, state, questions, _timeout):
            seen.append(state)
            self.assertEqual(set(questions["cli"]["criteria"]),
                             {"keep", "project", "unavailable", "text-cli", "opencode", "claude-code"})
            return decision_for(action="gitlab")
        plan = TaskRouter(cfg, decide=decide).select({}, "@real-agent Which pipeline ran?")
        self.assertEqual(plan.action, "gitlab")
        self.assertEqual(len(seen), 1)

    def test_timeout_does_not_fall_back_to_a_route(self):
        release = threading.Event()
        def respond(_):
            release.wait(4)
            return 503, {}
        with selector_service(respond) as (endpoint, root, calls):
            (root / "task-decision-key").write_text("fixture")
            cfg = {**settings(), "decision_selector": {"protocol": "openai-compatible", "endpoint": endpoint,
                                                        "model": "deepseek-flash", "credential_id": "task-decision-key"}}
            start = time.monotonic()
            try:
                with self.assertRaisesRegex(RouteError, "分流服务暂时不可用"):
                    TaskRouter(cfg).select({}, "Use Claude Code with high effort", timeout=1)
            finally:
                release.set()
            self.assertLess(time.monotonic() - start, 3)
            self.assertEqual(len(calls), 1)

    def test_selected_capability_reaches_the_native_cli_and_receipt(self):
        def decide(_selector, state, questions, _timeout):
            return choose_route({"questions": questions}, effort="high", backend=state["defaults"]["backend"])
        router = TaskRouter(settings(), decide=decide)
        route = router.select({}, "新任务")
        argv, _ = OpenCodeBackend(route.first["model"]).launch(None)
        self.assertEqual(argv[argv.index("--variant") + 1], "high")
        claude = router.select({"backend": "claude-code"}, "再查一轮")
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, CREDENTIALS_DIRECTORY=folder):
            (Path(folder) / "claude-api-key").write_text("fixture-only")
            argv, _ = ClaudeCodeBackend(claude.first["model"]).launch(None)
            self.assertEqual(argv[argv.index("--effort") + 1], "high")
            log = Path(folder) / "worker.log"
            log.write_text('RA_WORKER {"stage":"REQUEST_LOADED"}\nRA_WORKER {"stage":"AGENT_STARTED","backend":"opencode"}\n')
            self.assertTrue(route.metadata(runner_start_events(log))["task_route"]["executed"])
            self.assertFalse(route.metadata([])["task_route"]["executed"])
        self.assertNotEqual(route.first["binding"], claude.first["binding"])

    def test_keep_and_project_resolve_independently_and_incompatible_switch_refuses(self):
        cfg = settings()
        router = TaskRouter(cfg, decide=lambda _selector, _state, questions, _timeout:
                            choose_route({"questions": questions}, backend="opencode", profile="review", effort="low"))
        previous = router.select({}, "select a review model").first["public"]
        router.decide = lambda *_: decision_for(effort="high")
        result = router.select({}, "more thinking, same model", previous).first["public"]
        self.assertEqual((result["backend"], result["profile"], result["effort"]), ("opencode", "review", "high"))
        router.decide = lambda *_: decision_for(cli="claude-code")
        with self.assertRaisesRegex(RouteError, "缺少可唯一匹配"):
            router.select({}, "switch only CLI", previous)
        router.decide = lambda *_: decision_for(base="project")
        result = router.select({"model_profile": "review", "reasoning_effort": "low"}, "reset", previous).first["public"]
        self.assertEqual((result["backend"], result["profile"], result["effort"]), ("opencode", "review", "low"))

    def test_named_model_is_mapped_to_the_already_selected_cli(self):
        cfg = settings()
        router = TaskRouter(cfg, decide=lambda _selector, _state, questions, _timeout:
                            choose_route({"questions": questions}, backend="claude-code", effort="low"))
        previous = router.select({}, "initial configured choice").first["public"]

        def decide(_selector, _state, questions, _timeout):
            supplied = choose_route({"questions": questions}, backend="opencode", profile="default")
            return {**supplied, "cli": "keep"}

        router.decide = lambda *_: decision_for(model="deepseek-flash")
        choice = router.select({}, "same CLI, Flash model", previous).first["public"]
        self.assertEqual((choice["backend"], choice["model"], choice["effort"]), ("claude-code", "deepseek-flash", "low"))
        router.decide = decide
        choice = router.select({}, "same CLI, another same-model connection", previous).first["public"]
        self.assertEqual((choice["backend"], choice["model"], choice["effort"]), ("claude-code", "deepseek-flash", "low"))
        router.profiles["claude-code"]["default"] = {**router.profiles["claude-code"]["default"], "vendor": "different-vendor"}
        with self.assertRaisesRegex(RouteError, "缺少可唯一匹配"):
            router.select({}, "same CLI, another same-model connection", previous)

    def test_automatic_recommendation_only_applies_when_delegated(self):
        router = TaskRouter(settings(), decide=lambda *_: decision_for(auto_effort="high", action="review"))
        first = router.select({}, "configured selection").first["public"]
        self.assertIsNone(first["effort"])
        router.decide = lambda *_: decision_for(effort="auto", auto_effort="high")
        self.assertEqual(router.select({}, "delegate now", first).first["public"]["effort"], "high")
        router.decide = lambda *_: decision_for(auto_effort="high")
        self.assertEqual(router.select({"reasoning_effort": "auto"}, "project automatic effort").first["public"]["effort"], "high")

    def test_followup_keeps_provider_default_when_saved_route_omits_effort(self):
        router = TaskRouter(settings(), decide=lambda *_: decision_for())
        previous = router.select({}, "First request").first["public"]
        self.assertIsNone(previous.pop("effort"))

        followup = router.select({}, "Continue in the same discussion", previous).first["public"]

        self.assertEqual(followup, {**previous, "effort": None})

    def test_legacy_named_auto_and_project_automatic_effort_are_distinct(self):
        cfg = settings()
        cfg["backends"]["opencode"]["model_profiles"]["auto"] = cfg["backends"]["opencode"]["model"]
        router = TaskRouter(cfg)
        self.assertFalse(router.defaults_for({"model_profile": "auto"})["auto_model"])
        defaults = router.defaults_for({"model_profile": "Auto", "reasoning_effort": "auto"})
        self.assertEqual(defaults, {"backend": "opencode", "profile": None, "effort": None,
                                    "auto_model": True, "auto_effort": True})

    def test_project_auto_applies_its_effort_to_the_recommended_model(self):
        def decide(_selector, state, questions, _timeout):
            self.assertIsNone(state["defaults"]["profile"])
            options = questions["auto_model"]["criteria"]
            self.assertEqual({option["backend"] for option in options.values()}, {"opencode"})
            self.assertEqual(options["connection-1"]["allowed_efforts"],
                             router.profiles["opencode"]["review"]["allowed_efforts"])
            return {**answer, "auto_model": "connection-1"}

        router = TaskRouter(settings(), decide=decide)
        previous = router.resolve(decision_for(effort="high"), router.defaults_for({}), None)["public"]
        for effort, expected in ((None, "high"), ("low", "low"), ("auto", "low")):
            project = {"model_profile": "Auto"}
            if effort is not None:
                project["reasoning_effort"] = effort
            for answer, prior in ((decision_for(), None),
                                  (decision_for(base="project", model="project", effort="project"), previous)):
                with self.subTest(effort=effort, has_previous=bool(prior)):
                    result = router.select(project, "fixture", prior).first["public"]
                    self.assertEqual((result["profile"], result["effort"]), ("review", expected))

        for answer, expected in ((decision_for(), ("default", "high")),
                                 (decision_for(effort="low"), ("default", "low")),
                                 (decision_for(model="review-pro"), ("review", "high")),
                                 (decision_for(base="project", model="deepseek-flash", effort="high"),
                                  ("default", "high"))):
            with self.subTest(answer=answer):
                result = router.select(project, "fixture", previous).first["public"]
                self.assertEqual((result["profile"], result["effort"]), expected)

        answer = decision_for()
        router.profiles["opencode"]["review"]["allowed_efforts"] = ["high"]
        with self.assertRaisesRegex(RouteError, "不支持该推理强度"):
            router.select({"model_profile": "Auto", "reasoning_effort": "low"}, "fixture")

    def test_http_failure_logs_only_a_safe_diagnostic(self):
        statuses = iter((401, 429, 500, 200))
        response = {"fixture-secret": "sensitive payload"}
        with selector_service(lambda _: (next(statuses), response)) as (endpoint, root, calls):
            cfg = settings()
            cfg["decision_selector"] = {"protocol": "openai-compatible", "endpoint": endpoint,
                                        "model": "deepseek-flash", "credential_id": "task-decision-key"}
            router = TaskRouter(cfg)
            with self.assertLogs("real_agent.task_routing", "WARNING") as log:
                with self.assertRaisesRegex(RouteError, "任务分流服务暂时不可用"):
                    router.select({}, "fixture comment")
                (root / "task-decision-key").write_text("fixture-secret")
                for _ in range(4):
                    with self.assertRaisesRegex(RouteError, "任务分流服务暂时不可用"):
                        router.select({}, "fixture comment")
            self.assertEqual(len(calls), 4)
            self.assertEqual([line.rsplit(": ", 1)[-1] for line in log.output],
                             ["credential_error", "http_status=401", "http_status=429", "http_status=500",
                              "invalid_response"])
            self.assertNotIn("fixture-secret", str(log.output))
            self.assertNotIn("sensitive payload", str(log.output))
            self.assertNotIn("fixture comment", str(log.output))


class BrokerRoutingTests(PipelineFixture):
    def test_issue_workspace_follows_project_and_actor_permissions(self):
        factory = Mock()
        executor = factory.return_value
        executor.capture_source.return_value = None
        executor.execute.return_value = ExecutionResult(status=ExecutionStatus.FAILED, error="Worker admission fixture")
        broker = self.broker(factory, worker_workspace=True)
        project = broker.projects["98"]
        project.update(allow_issue_tasks=True, issue_fork_project_id=99)
        broker.gitlab = Mock()
        broker.gitlab.issue_context.return_value = {"related_merge_requests": []}
        tip = self.baseline().head_sha
        upstream = {"id": 98, "path_with_namespace": project["path"], "repository_access_level": "enabled",
                    "default_branch": self.origin.branch}
        head = {"name": self.origin.branch, "commit": {"id": tip}}
        broker.gitlab._issue_get.side_effect = [upstream, head, upstream, head, upstream]

        def choose(_selector, _state, questions, _timeout):
            self.assertNotIn("action", questions)
            return {key: decision_for()[key] for key in questions}

        broker.task_router = TaskRouter(settings(), decide=choose)
        for note, enabled, member, comment, allow_draft in (
            (1, False, True, "@real-agent 请修复代码并创建一个 Draft MR。", False),
            (2, True, False, "@real-agent 请修复代码并创建一个 Draft MR。", False),
            (3, True, True, "@real-agent 请定位问题，给出方案。", False),
            (4, True, True, "@real-agent 请修改源码并运行测试。向上游默认分支创建一个 Draft MR。", True),
            (5, True, True, "@real-agent 请基于 !8 和 !9 分析。", False),
        ):
            with self.subTest(note=note, comment=comment):
                project["allow_issue_development"] = enabled
                broker.gitlab.project_member_has_role.return_value = member
                request = self.request(note)
                request["task"].update(noteable_type="Issue", body=comment)
                request["baseline"] = None
                broker.execute(request)
                self.assertEqual(executor.execute.call_count, note)
                args = factory.call_args.args
                envelope = json.loads(executor.execute.call_args.args[0].task.body)
                self.assertEqual(envelope["current_goal"], comment)
                if note in (3, 4):
                    self.assertEqual(args[0].mr.head_sha, tip)
                    self.assertIs(envelope["issue_development"]["allow_draft"], allow_draft)
                    self.assertNotIn("query_only", envelope)
                else:
                    self.assertIsNone(args[0])
                    self.assertNotIn("issue_development", envelope)
                    self.assertTrue(envelope["query_only"])
                    if note == 5:
                        self.assertIn("指定一个", envelope["issue_checkout_reason"])
        self.assertEqual(broker.gitlab.project_member_has_role.call_count, 4)

    def test_issue_rejects_an_extra_action_and_non_native_backend_before_worker_start(self):
        factory = Mock()
        broker = self.broker(factory, worker_workspace=True)
        broker.projects["98"]["allow_issue_tasks"] = True
        broker.gitlab = Mock()
        for note, comment, decision, expected in (
            (1, "Rename this Issue", decision_for(), "分流返回了无效结果"),
            (2, "Use text-cli to summarize this Issue",
             {key: value for key, value in decision_for(cli="text-cli").items() if key not in ("action", "review_mode")},
             "执行后端不支持 Issue 查询"),
        ):
            with self.subTest(comment=comment):
                broker.task_router = TaskRouter(settings(), decide=Mock(return_value=decision))
                request = self.request(note)
                request["task"].update(noteable_type="Issue", body=comment)
                request["baseline"] = None

                result = broker.execute(request)

                self.assertEqual(result["status"], "failed")
                self.assertIn(expected, result["metadata"]["route_error"])
                self.assertEqual(broker.execute(request), result)
        self.assertFalse(broker.active_tasks)
        broker.gitlab.issue_context.assert_not_called()
        factory.assert_not_called()

    def test_explicit_claude_on_opencode_only_site_reports_unavailable_without_starting_worker(self):
        comment = "@real-agent 使用claude code，默认模型。xhigh强度。重新回答一遍"
        cfg = settings()
        del cfg["backends"]["claude-code"]
        cfg["backends"]["opencode"]["model"]["allowed_efforts"].append("xhigh")

        def decide(_selector, state, questions, _timeout):
            self.assertEqual(state["comment"], comment)
            if "claude-code" not in questions["cli"]["criteria"]:
                return decision_for(effort="xhigh")
            return decision_for(cli="claude-code", model="unavailable", effort="xhigh")

        engine = Mock()
        engine.execute.return_value = ExecutionResult(body="unexpected fallback")
        factory = Mock(return_value=engine)
        broker = self.broker(factory)
        selector = Mock(side_effect=decide)
        broker.task_router = TaskRouter(cfg, decide=selector)
        request = self.request()
        request["task"]["body"] = comment

        result = broker.execute(request)
        factory.assert_not_called()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["metadata"]["route_error"], "你指定的 Claude Code 在当前站点不可用。")
        self.assertEqual(broker.execute(request), result)
        selector.assert_called_once()
        self.assertFalse(broker.active_tasks)

    def test_discussion_selection_preserves_native_session_and_classifies_a_duplicate_once(self):
        contexts = []
        calls = []

        def decide(_selector, state, questions, _timeout):
            calls.append(state)
            if state["comment"] == "@real-agent Invalid fixture route":
                return decision_for(model="unavailable")
            effort = {"@real-agent First": "high", "@real-agent Can you explain more?": "high",
                      "@real-agent Reconsider the level": "low"}[state["comment"]]
            return choose_route({"questions": questions}, backend="opencode", profile="default", effort=effort)

        def factory(source, jobs, plan):
            class Engine:
                def execute(self, context):
                    contexts.append(json.loads(context.task.body))
                    return ExecutionResult(body="fixture result", executor_session_id="fixture-session",
                                           metadata={"adapter": "opencode",
                                                     **plan.metadata([{"stage": "AGENT_STARTED", "backend": "opencode"}])})
            return Engine()

        broker = self.broker(factory)
        broker.task_router = TaskRouter(settings(), decide=decide)
        broker.task_store = make_store(str(self.tmp))
        for n, comment in enumerate(("First", "Can you explain more?", "Reconsider the level", "Invalid fixture route"), 1):
            req = self.request(n)
            req["task"]["body"] = "@real-agent " + comment
            req["task"]["discussion_id"] = DISCUSSION_A
            enqueue(broker.task_store, mode="dry_run", note_id=n, iid=1, discussion_id=DISCUSSION_A)
            result = broker.execute(req)
            broker.task_store.mark_simulated(n, json.dumps(result["metadata"]))
        self.assertEqual([c["discussion_session"] is not None for c in contexts], [False, True, False])
        self.assertEqual(calls[1]["previous"]["effort"], "high")
        self.assertEqual(calls[3]["previous"]["effort"], "low")
        self.assertEqual(result["metadata"]["admission_reason"], "task_route_unavailable")
        self.assertEqual(result, broker.execute(req))
        self.assertEqual(len(calls), 4)
        self.assertEqual(len(contexts), 3)


    def test_model_cannot_authorize_publication_on_behalf_of_the_comment_author(self):
        decide = Mock(return_value=decision_for(action="confirm_publication"))
        broker = self.broker(Mock(), worker_workspace=True)
        broker.task_router = TaskRouter(settings(), decide=decide)
        broker.task_store = make_store(str(self.tmp))
        broker.gitlab = Mock()
        request = self.request()
        request["task"].update(mode="live", body="@real-agent 不同意发布。")
        with patch.object(broker, "approve_publication") as publish:
            result = broker.execute(request)
            self.assertEqual(result["status"], "failed")
            self.assertIn("同意发布", result["metadata"]["route_error"])
            self.assertEqual(broker.execute(request), result)
            publish.assert_not_called()
        decide.assert_called_once()
        broker.factory.assert_not_called()
        self.assertFalse(broker.active_tasks)
