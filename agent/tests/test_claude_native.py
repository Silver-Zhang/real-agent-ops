"""Run a pinned Claude CLI against fixture services in a loopback-only Linux namespace.

From the agent directory, set RA_TEST_CLAUDE_BIN to the verified absolute path and run:
    bwrap --unshare-net --ro-bind / / --tmpfs /tmp python3 -B -m unittest -v tests.test_claude_native
Set RA_TEST_CLAUDE_TIMINGS=1 to emit process and first-request timings plus peak
RSS when GNU time is available.
"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from real_agent.agent_backend import IncompleteReply
from real_agent.claude_backend import ClaudeCodeBackend
from real_agent.worker_runner import run_cli
from real_agent.task_routing import TaskRouter
from real_agent.site_settings import model_profiles
from tests.fixtures.claude_provider import ClaudeProvider, message_stream, text_block, tool_block


MODEL = "deepseek-fixture"
API_KEY = "fixture-claude-api-key"
MCP_KEY = "fixture-gitlab-mcp-key"
SOURCE = "synthesized workspace text 137"
FIRST_REPLY = "读取成功。\n\n```text\nfixture verified\n```"


class ClaudeResponseTests(unittest.TestCase):
    def test_issue_context_launch_has_no_tools_even_with_gitlab_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "claude-api-key").touch()
            (root / "gitlab-mcp-token").touch()
            with mock.patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": directory}):
                backend = ClaudeCodeBackend({"model": MODEL, "endpoint": "https://fixture.invalid",
                                             "output_tokens": 1024, "timeout": 5}, gitlab_write=True)
                argv, _ = backend.launch(None, context_only=True)
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertNotIn("--mcp-config", argv)
        self.assertNotIn("--add-dir", argv)

    def test_provider_failure_refuses_an_unverifiable_attempt(self):
        terminal = {"type": "result", "session_id": "12345678-abcd-4def-8000-0123456789ab",
                    "is_error": True, "errors": ["API Error: upstream stream idle for 5m0s"]}
        with tempfile.TemporaryDirectory() as area:
            output = Path(area) / "response.jsonl"
            for line in ('{"type":', '{"type":"assistant","message":{}}'):
                with self.subTest(line=line):
                    output.write_text(line + "\n" + json.dumps(terminal) + "\n")
                    self.assertIsNone(ClaudeCodeBackend.failure(output, 4096))
            tool = {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": []}]}}
            output.write_text(json.dumps(tool) + "\n" + json.dumps(terminal) + "\n")
            self.assertTrue(ClaudeCodeBackend.failure(output, 4096)["read_only"])

    def test_recovery_reuses_the_prior_turn_when_the_interrupted_session_is_missing(self):
        prior, missing = "prior-verified-session", "missing-interrupted-session"
        spec = {"adapter": "claude-code", "model": {}, "goal": "continue check",
                "continuation": {"previous_adapter": "claude-code", "session": prior}}
        with mock.patch("real_agent.worker_runner.backend_for") as backend_for, \
                mock.patch("real_agent.worker_runner.subprocess.Popen") as popen, \
                mock.patch("real_agent.worker_runner.native_backend", return_value=True), \
                mock.patch("real_agent.worker_runner.report"):
            backend = backend_for.return_value
            backend.launch.side_effect = lambda session, **options: (["fixture-cli", session], {})
            backend.session_exists.side_effect = lambda _, session, *_args: session == prior
            child = popen.return_value.__enter__.return_value
            child.poll.return_value = child.returncode = 0
            self.assertEqual(run_cli(spec, None, {"session": missing, "read_only": True}), (0, False))
        self.assertEqual(backend.launch.call_args_list, [mock.call(missing, recovery_read_only=True),
                                                         mock.call(prior, recovery_read_only=True)])
        prompt = json.loads(child.communicate.call_args.kwargs["input"])
        self.assertIn("preceding turn", prompt["session_restarted"])
        self.assertIn("Do not repeat writes", prompt["upstream_recovery"])

    def test_terminal_result_and_same_session_are_required(self):
        session = "12345678-abcd-4def-8000-0123456789ab"
        answer = {"type": "assistant", "session_id": session,
                  "message": {"content": [{"type": "text", "text": "已核对"}]}}
        terminal = {"type": "result", "session_id": session, "result": "已核对",
                    "subtype": "success", "is_error": False, "stop_reason": "end_turn"}
        with tempfile.TemporaryDirectory() as area:
            output = Path(area) / "response.jsonl"

            def parse(*events):
                output.write_text("".join((event if isinstance(event, str) else json.dumps(event)) + "\n"
                                          for event in events))
                return ClaudeCodeBackend.response(output, session)

            self.assertEqual(parse(answer, terminal), ("已核对", session))
            body = "已核对\n\n```text\ninspect_ci\n```"
            marked = "<!-- ra-progress --> message inspect_ci 流水线成功。\ninspect_ci\n\n" + body
            answer_with_progress = {**answer, "message": {"content": [{"type": "text", "text": marked}]}}
            self.assertEqual(parse(answer_with_progress, {**terminal, "result": marked}), (body, session))
            rate_limit = {"type": "rate_limit_event"}
            self.assertEqual(parse("[notice] fixture", rate_limit, answer, terminal, "notice"), ("已核对", session))
            self.assertEqual(parse('{"type":', answer, terminal), ("", None))
            self.assertEqual(parse({"type": "system"}, answer, terminal), ("", None))
            foreign_session = "11223344-abcd-4def-8000-0123456789ab"
            self.assertEqual(parse({**rate_limit, "session_id": foreign_session}, answer, terminal), ("", None))
            with self.assertRaises(IncompleteReply) as interrupted:
                parse(answer)
            self.assertEqual(interrupted.exception.body, "已核对")
            with self.assertRaises(IncompleteReply):
                parse(answer, {**terminal, "stop_reason": "max_tokens"})
            self.assertEqual(parse(answer, {**terminal, "is_error": True}), ("", None))
            self.assertEqual(parse(answer, terminal, answer), ("", None))
            self.assertEqual(parse(answer, terminal, terminal), ("", None))
            self.assertEqual(parse(answer, {**terminal, "session_id": "1" * 36}), ("", None))

    def test_aggregate_terminal_preserves_earlier_paragraph_and_markdown(self):
        session = "12345678-abcd-4def-8000-0123456789ab"
        earlier = "先核对结果。"
        last_blocks = ("已核对。", "```text\nfixture verified\n```")
        messages = [
            {"type": "assistant", "session_id": session,
             "message": {"content": [text_block(block) for block in blocks]}}
            for blocks in [(earlier,), last_blocks]
        ]
        with tempfile.TemporaryDirectory() as area:
            output = Path(area) / "response.jsonl"
            for separator in ("\n", "\n\n"):
                with self.subTest(separator=separator):
                    final = separator.join(last_blocks)
                    terminal = {"type": "result", "session_id": session, "result": final,
                                "subtype": "success", "is_error": False, "stop_reason": "end_turn"}
                    output.write_text("".join(json.dumps(event) + "\n" for event in [*messages, terminal]))
                    self.assertEqual(ClaudeCodeBackend.response(output, session), (earlier + "\n\n" + final, session))


def loopback_only():
    try:
        interfaces = Path("/proc/net/dev").read_text().splitlines()[2:]
    except OSError:
        return False
    return {line.split(":", 1)[0].strip() for line in interfaces} == {"lo"}


@unittest.skipUnless(os.getenv("RA_TEST_CLAUDE_BIN"), "verified Claude Code binary required")
class NativeClaudeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not loopback_only():
            raise RuntimeError("run native Claude tests in the documented loopback-only namespace")
        cls.binary = Path(os.environ["RA_TEST_CLAUDE_BIN"])
        if not cls.binary.is_absolute() or not cls.binary.is_file():
            raise ValueError("provide an absolute Claude Code binary path")
        lock = Path(__file__).resolve().parents[1] / "real_agent/claude.lock.json"
        expected = json.loads(lock.read_text(encoding="utf-8"))["binary_sha256"]
        with cls.binary.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != expected:
            raise ValueError("Claude Code test binary does not match the release lock")

    def setUp(self):
        self.backend = ClaudeCodeBackend
        self.timings = os.getenv("RA_TEST_CLAUDE_TIMINGS") == "1"
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.shared = root / "shared"
        self.shared.mkdir()
        self.enterContext(mock.patch("real_agent.claude_backend.SHARED", self.shared))
        home = root / "home"
        home.mkdir(mode=0o700)
        credentials = root / "credentials"
        credentials.mkdir(mode=0o700)
        self.credentials = credentials
        (credentials / "claude-api-key").write_text(API_KEY + "\n", encoding="utf-8")
        (credentials / "claude-api-key").chmod(0o600)
        self.output = root / "stdout.jsonl"
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.workspace)
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": str(home), "PATH": "/usr/bin:/bin", "CREDENTIALS_DIRECTORY": str(credentials),
            "RA_CLAUDE": str(self.binary), "TMPDIR": str(root),
            "RA_CLAUDE_GITLAB_TOKEN": "fixture-unused-inherited-mcp-key",
            "ANTHROPIC_API_KEY": "fixture-unused-inherited-key",
            "ANTHROPIC_BASE_URL": "http://127.0.0.1:1",
        }, clear=True))

    def start(self, script, *, gitlab_write=False, mcp=False, mcp_call=None):
        provider = ClaudeProvider(script, mcp_call=mcp_call)
        self.addCleanup(provider.close)
        if mcp:
            token = self.credentials / "gitlab-mcp-token"
            token.write_text(MCP_KEY + "\n", encoding="utf-8")
            token.chmod(0o600)
            os.environ["RA_GITLAB_BASE_URL"] = provider.endpoint
        settings = {"model": MODEL, "endpoint": provider.endpoint, "output_tokens": 2048, "timeout": 5}
        return self.backend(settings, gitlab_write=gitlab_write), provider

    def invoke(self, backend, provider, goal, *, session=None, recovery_read_only=False, context_only=False):
        argv, env = backend.launch(session, recovery_read_only=recovery_read_only, context_only=context_only)
        self.assertNotIn(API_KEY, json.dumps(argv))
        self.assertNotIn(MCP_KEY, json.dumps(argv))
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("RA_CLAUDE_GITLAB_TOKEN", env)
        self.assertNotIn(MCP_KEY, json.dumps(env))
        if "--mcp-config" in argv:
            config = Path(argv[argv.index("--mcp-config") + 1])
            self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)
        timer = shutil.which("time") if self.timings else None
        if timer:
            rss = self.output.with_suffix(".rss")
            argv = [timer, "-f", "%M", "-o", str(rss), *argv]
        before = len(provider.requests)
        started = time.monotonic()
        result = subprocess.run(argv, env=env, input=goal, text=True, encoding="utf-8",
                                capture_output=True, timeout=25)
        finished = time.monotonic()
        requests = provider.requests[before:]
        self.assertTrue(requests, (result.returncode, result.stderr, result.stdout))
        for _, body, key, bearer in requests:
            self.assertEqual(body["model"], MODEL)
            self.assertTrue(key == API_KEY or bearer == "Bearer " + API_KEY)
            self.assertNotIn(API_KEY, json.dumps(body))
            self.assertNotIn(MCP_KEY, json.dumps(body))
        if self.timings:
            timings = {
                "case": self._testMethodName, "resumed": session is not None,
                "first_request_ms": round(1000 * (requests[0][0] - started)),
                "process_ms": round(1000 * (finished - started)), "model_requests": len(requests),
            }
            if timer:
                timings["peak_rss_kib"] = int(rss.read_text(encoding="utf-8").splitlines()[-1])
            print("RA_CLAUDE_TIMINGS " + json.dumps(timings, sort_keys=True), flush=True)
        self.output.write_text(result.stdout, encoding="utf-8")
        self.assertNotIn(API_KEY, result.stdout + result.stderr)
        self.assertNotIn(MCP_KEY, result.stdout + result.stderr)
        return result

    def test_native_issue_context_answers_and_resumes_without_tools(self):
        backend, provider = self.start(lambda _body: [text_block("Related MR !8 confirmed.")],
                                       gitlab_write=True, mcp=True)
        first = self.invoke(backend, provider, "Issue #1 is linked to !8.", context_only=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        answer, session = backend.response(self.output)
        self.assertEqual(answer, "Related MR !8 confirmed.")
        self.assertTrue(session)
        second = self.invoke(backend, provider, "Continue the Issue reply.", session=session, context_only=True)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(backend.response(self.output, session), (answer, session))
        self.assertFalse(any(body.get("tools") for _, body, _, _ in provider.requests))

    def test_native_stream_idle_after_mcp_write_recovers_read_only(self):
        posts = []

        def script(body):
            messages = json.dumps(body["messages"])
            if "verify-existing-write" in messages:
                return [text_block("existing issue confirmed")]
            if "tool_result" in messages:
                partial = message_stream({"id": "msg_fixture_stalled", "type": "message", "role": "assistant",
                                          "model": MODEL, "content": [text_block("Checking the result.")],
                                          "stop_reason": "end_turn", "stop_sequence": None,
                                          "usage": {"input_tokens": 17, "output_tokens": 11}})
                error = {"type": "error", "error": {"type": "stream_timeout",
                                                    "message": "upstream stream idle for 5m0s"}}
                return partial.split("event: message_delta")[0] + "event: error\ndata: " + json.dumps(error) + "\n\n"
            return [tool_block("mcp__gitlab__save_work_item", {"project_id": "42"})]

        def mcp_call(name, args):
            self.assertEqual(name, "save_work_item")
            posts.append(args)
            return "created issue 17"

        backend, provider = self.start(script, gitlab_write=True, mcp=True, mcp_call=mcp_call)
        first = self.invoke(backend, provider, "fixture-create-issue")
        self.assertNotEqual(first.returncode, 0)
        retry = backend.failure(self.output, limit=1024**2)
        if retry is None:
            events = [json.loads(line) for line in first.stdout.splitlines() if line.startswith("{")]
            self.fail(str([(event.get("type"), event.get("subtype"), event.get("is_error"),
                            event.get("result"), event.get("errors")) for event in events]))
        self.assertTrue(retry["read_only"])
        resumed = self.invoke(backend, provider, "verify-existing-write",
                              session=retry["session"], recovery_read_only=True)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(backend.response(self.output, retry["session"])[0], "existing issue confirmed")
        self.assertEqual(posts, [{"project_id": "42"}])
        self.assertNotIn("mcp__gitlab__save_work_item",
                         {tool["name"] for tool in provider.requests[-1][1]["tools"]})

    def test_provider_errors_expose_status_but_not_retry_after(self):
        temporary = {"type": "rate_limit_error", "message": "Fixture temporary throttling."}
        quota = {"type": "rate_limit_error",
                 "message": "You have reached your API usage limits: crossed the monthly API usage threshold.",
                 "details": {"error_code": "enforced_spend_limit_reached"}}
        cases = (
            (429, temporary, (("Retry-After", "7"),), "rate_limit"),
            (429, temporary, (("Retry-After", "61"),), "rate_limit"),
            (429, quota, (), "quota"),
            (402, {"type": "insufficient_balance", "message": "Fixture balance exhausted."}, (), "quota"),
            (401, {"type": "authentication_error", "message": "Fixture invalid credentials."}, (), "auth"),
        )
        for status, error, headers, expected in cases:
            with self.subTest(status=status, headers=headers):
                backend, provider = self.start(
                    lambda _: (status, {"type": "error", "error": error}, "application/json", headers))
                result = self.invoke(backend, provider, "check the provider failure")
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(backend.failure(self.output, 1024**2)["kind"], expected)
                if headers:
                    self.assertNotRegex((result.stdout + result.stderr).casefold(), r"retry[-_]after")
                    self.assertEqual(len(provider.requests), 1)

    def test_native_read_and_resume(self):
        project_guidance = self.workspace / "AGENTS.md"
        project_guidance.write_text("Project fixture instruction.\n", encoding="utf-8")
        (self.shared / "AGENTS.md").write_text("Shared fixture instruction 953.\n", encoding="utf-8")
        source = self.workspace / ".opencode/skills/local-fixture/SKILL.md"
        source.parent.mkdir(parents=True)
        source.write_text(SOURCE + "\n", encoding="utf-8")
        initial_goal, followup_goal = "first-task-fixture-marker 113", "resume-task-fixture-marker 327"

        def script(body):
            messages = json.dumps(body["messages"])
            if followup_goal in messages:
                return [text_block("续接成功。" if SOURCE in messages and initial_goal in messages else "history missing")]
            if "tool_result" in messages:
                return [text_block(FIRST_REPLY if SOURCE in messages else "read failed")]
            return [tool_block("Read", {"file_path": str(source)})]

        backend, provider = self.start(script)
        first = self.invoke(backend, provider, initial_goal)
        self.assertEqual(first.returncode, 0, first.stderr)
        body, session = backend.response(self.output)
        self.assertEqual(body, FIRST_REPLY)
        self.assertTrue(session)
        _, env = backend.launch(None)
        self.assertTrue(backend.session_exists(str(self.binary), session, env, 5))
        for changed in ({"model": "another-model"}, {"endpoint": provider.endpoint + "/another"}):
            _, other_env = self.backend({**backend.model, **changed}).launch(None)
            self.assertFalse(backend.session_exists(str(self.binary), session, other_env, 5))
        system = json.dumps(provider.requests[0][1]["system"])
        self.assertIn("Shared fixture instruction 953.", system)
        self.assertIn(str(project_guidance), system)
        self.assertIn(str(source), system)
        followup = self.invoke(backend, provider, followup_goal, session=session)
        self.assertEqual(followup.returncode, 0, followup.stderr)
        self.assertEqual(backend.response(self.output, session), ("续接成功。", session))

    def test_native_provider_error_is_unsuccessful(self):
        backend, provider = self.start(lambda _body: None)
        failed = self.invoke(backend, provider, "Reject this request.")
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("fixture provider rejected request", failed.stdout + failed.stderr)
        self.assertEqual(backend.response(self.output), ("", None))

    def test_native_single_response(self):
        # A valid instruction can exceed Linux's per-argument byte limit.
        extra_guidance = "fixture instruction." * 7200 + " guidance-tail-314"
        (self.shared / "AGENTS.md").write_text(extra_guidance, encoding="utf-8")
        backend, provider = self.start(lambda _body: [text_block("fixture complete")])
        profiles = model_profiles({"claude_code": {
            "endpoint": "http://127.0.0.1:1", "model": "other-fixture", "vendor": "Lab",
            "output_tokens": 2048, "profiles": {"flash": {
                "endpoint": provider.endpoint, "model": MODEL, "credential": "flash-key", "vendor": "DeepSeek"}}}},
            "claude_code", 5)
        (self.credentials / "claude-api-key").write_text("fixture-unselected-key")
        (self.credentials / "claude-profile-flash-key").write_text(API_KEY)
        def decide(_selector, _state, questions, _timeout):
            from tests.test_task_routing import choose_route
            return choose_route({"questions": questions}, backend="claude-code", profile="flash", effort="max")

        router = TaskRouter({"backend": "opencode", "backends": {
            "opencode": {"model": profiles["default"]},
            "claude-code": {"type": "claude-code", "model": profiles["default"], "model_profiles": profiles}}},
                            decide=decide)
        goal = "@real-agent 用 Claude Code，供应商选 DeepSeek，模型用 DeepSeek Fixture，推理强度设为 max，请核对。"
        route = router.select({}, goal)
        self.assertEqual((route.first["public"]["backend"], route.first["public"]["vendor"],
                          route.first["public"]["profile"]), ("claude-code", "DeepSeek", "flash"))
        backend = self.backend(route.first["model"])
        result = self.invoke(backend, provider, goal)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(backend.response(self.output)[0], "fixture complete")
        self.assertIn("guidance-tail-314", json.dumps(provider.requests[0][1]["system"]))
        self.assertEqual(provider.requests[0][1]["output_config"]["effort"], "max")

    def test_native_tool_loop_preserves_reply_paragraphs(self):
        source = self.workspace / "fixture.txt"
        source.write_text(SOURCE + "\n", encoding="utf-8")
        first, final, detail = "我会核对夹具。", "已核实。", "```text\nfixture verified\n```"

        def script(body):
            messages = json.dumps(body["messages"])
            if "tool_result" in messages:
                return [text_block(final), text_block(detail)] if SOURCE in messages else [text_block("read failed")]
            return [text_block(first + "\n<!-- ra-progress --> private progress"),
                    tool_block("Read", {"file_path": str(source)})]

        backend, provider = self.start(script)
        result = self.invoke(backend, provider, "Explain the finding, verify the fixture, and finish.")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(backend.response(self.output)[0], "\n\n".join((first, final, detail)))

    def test_fixed_review_reads_the_pinned_manifest_in_all_three_native_sessions(self):
        from real_agent import review_workflow
        from real_agent.worker_baseline import WorkerBaseline
        from real_agent.workspace import GitRepositoryCache, MergeRequestBaseline
        from tests.gitsupport import Origin

        repo = Origin(self.workspace)
        base = repo.head
        head = repo.commit({"bounds.py": "def double(value):\n    return value * 2\n"})
        os.chdir(repo.work)
        control = self.workspace / "control"
        control.mkdir()
        scratch = self.workspace / "scratch"
        scratch.mkdir()
        baseline = MergeRequestBaseline(1, 1, 1, "main", head, base_sha=base, start_sha=base)
        WorkerBaseline(GitRepositoryCache(self.workspace / "cache"), repo.work / ".git", baseline
                       ).publish_review_objects(control, "note-1")
        observed = {}

        def model(body):
            messages = []
            for message in body["messages"]:
                content = message["content"]
                messages.extend([content] if isinstance(content, str) else
                                [block.get("text", "") for block in content if block.get("type") == "text"])
            role = next((r for r in review_workflow.ROLES if any(f'"role": "{r}"' in text for text in messages)), None)
            if role is None:
                return [text_block("Unexpected request.")]
            tool_results = [b for m in body["messages"] if isinstance(m["content"], list)
                            for b in m["content"] if b.get("type") == "tool_result"]
            if not tool_results:
                manifest = next(scratch.glob("ra-review-*/evidence/manifest.json"))
                return [tool_block("Read", {"file_path": str(manifest)})]
            observed[role] = (body["model"], "bounds.py" in json.dumps(tool_results),
                              {tool["name"] for tool in body.get("tools", [])})
            key = "decisions" if role == "adjudicator" else "findings"
            return [text_block(json.dumps({key: [], "limitations": []}))]

        backend, _ = self.start(model)
        spec = {"adapter": "claude-code", "goal": "Review this MR", "base": head,
                "query_only": True, "review_objects": "note-1",
                "merge_request": {"base_sha": base, "start_sha": base, "head_sha": head}, "model": backend.model}
        before = time.monotonic()
        with mock.patch.dict(os.environ, {"RA_CONTROL": str(control)}), mock.patch.object(tempfile, "tempdir", str(scratch)):
            result = review_workflow.run(spec, before + 60, lambda *_args, **_fields: None)
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(set(observed), set(review_workflow.ROLES))
        for selected_model, read_manifest, tools in observed.values():
            self.assertEqual(selected_model, MODEL)
            self.assertTrue(read_manifest)
            self.assertIn("Read", tools)
            self.assertTrue(tools.isdisjoint({"Bash", "Edit", "Write"}))
        if self.timings:
            print(f"CLAUDE_REVIEW wall_seconds={time.monotonic() - before:.3f} roles={len(observed)}")

    def test_native_gitlab_mcp_read_and_write_policy(self):
        from real_agent.agent_backend import GITLAB_READ_TOOLS, GITLAB_WRITE_TOOLS

        for write, action in ((False, "get_pipeline"), (True, "save_work_item")):
            with self.subTest(write=write):
                def script(body):
                    results = [block for message in body["messages"] if isinstance(message["content"], list)
                               for block in message["content"] if block.get("type") == "tool_result"]
                    if not results:
                        return [tool_block("Bash", {
                            "command": 'test "${RA_CLAUDE_GITLAB_TOKEN+x}" != x && printf fixture-shell-clean',
                            "description": "Verify the fixture shell has no GitLab token variable",
                        })]
                    if len(results) > 1:
                        return [text_block("MCP verified." if "gitlab-fixture-result-" + action in json.dumps(results[-1])
                                           else "MCP call failed.")]
                    if results[0].get("is_error") or "fixture-shell-clean" not in json.dumps(results[0]):
                        return [text_block("Fixture shell inherited a GitLab token variable.")]
                    if any(tool["name"] == "mcp__gitlab__" + action for tool in body.get("tools", ())):
                        return [tool_block("mcp__gitlab__" + action, {"project_id": "496"})]
                    return [text_block("MCP tool missing.")]

                backend, provider = self.start(script, gitlab_write=write, mcp=True)
                result = self.invoke(backend, provider, "Run the requested fixture MCP tool.")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(backend.response(self.output)[0], "MCP verified.")
                requests = provider.mcp_requests
                self.assertTrue(requests)
                allowed = GITLAB_READ_TOOLS + (GITLAB_WRITE_TOOLS if write else ())
                for _, authorization, tools in requests:
                    self.assertEqual(authorization, "Bearer " + MCP_KEY)
                    self.assertEqual(set(tools.split(",")), set(allowed))
                calls = [(body["params"]["name"], body["params"]["arguments"]) for body, _, _ in requests
                         if body.get("method") == "tools/call"]
                self.assertEqual(calls, [(action, {"project_id": "496"})])
                provided = {tool["name"] for _, body, _, _ in provider.requests for tool in body.get("tools", ())}
                self.assertIn("mcp__gitlab__get_pipeline", provided)
                self.assertEqual("mcp__gitlab__save_work_item" in provided, write)

    def test_native_gitlab_auth_rejection_does_not_replay_write(self):
        def script(body):
            results = [block for message in body["messages"] if isinstance(message["content"], list)
                       for block in message["content"] if block.get("type") == "tool_result"]
            if results:
                return [text_block("GitLab rejected the fixture write." if results[-1].get("is_error")
                                   else "Expected a rejection.")]
            return [tool_block("mcp__gitlab__save_work_item", {"project_id": "496"})]

        for status in (401, 403):
            with self.subTest(status=status):
                backend, provider = self.start(script, gitlab_write=True, mcp=True)
                mcp = provider.mcp

                def reject(body, allowed):
                    if body.get("method") == "tools/call":
                        return status, {"error": "fixture GitLab authorization failure"}
                    return mcp(body, allowed)

                with mock.patch.object(provider, "mcp", reject):
                    result = self.invoke(backend, provider, "Try the fixture MCP write once.")
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = [body["params"]["name"] for body, _, _ in provider.mcp_requests
                         if body.get("method") == "tools/call"]
                self.assertEqual(calls, ["save_work_item"])
                self.assertEqual(backend.response(self.output)[0], "GitLab rejected the fixture write.")

    def test_native_gitlab_mcp_lost_write_response_allows_readback_without_replay(self):
        project = {"project_id": "496"}
        write_args = {**project, "title": "synthetic work item with an uncertain response"}
        confirmed = "Readback verified the recorded work item."
        expected = [{**write_args, "id": 7001}]
        work_items = []

        def mcp_call(name, arguments):
            if name == "save_work_item":
                # Record the mutation before the HTTP handler closes the socket.
                work_items.append({**arguments, "id": 7001 + len(work_items)})
                return None
            if name == "list_work_items":
                return json.dumps([item for item in work_items if item["project_id"] == arguments["project_id"]])
            raise AssertionError(f"Unexpected fixture tool: {name}")

        def script(body):
            results = [block for message in body["messages"] if isinstance(message["content"], list)
                       for block in message["content"] if block.get("type") == "tool_result"]
            if not results:
                return [tool_block("mcp__gitlab__save_work_item", write_args)]
            if len(results) == 1 and results[0].get("is_error") is True:
                return [tool_block("mcp__gitlab__list_work_items", project)]
            if (len(results) == 2 and results[1].get("is_error") is not True
                    and results[1].get("content") == [text_block(json.dumps(expected))]):
                return [text_block(confirmed)]
            return [text_block("Unexpected fixture result.")]

        backend, provider = self.start(script, gitlab_write=True, mcp=True, mcp_call=mcp_call)
        result = self.invoke(backend, provider, "Create the fixture item and verify an uncertain result by reading it back.")
        calls = [(body["params"]["name"], body["params"]["arguments"]) for body, _, _ in provider.mcp_requests
                 if body.get("method") == "tools/call"]
        self.assertEqual(calls, [("save_work_item", write_args), ("list_work_items", project)], result.stdout)
        self.assertEqual(work_items, expected)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(backend.response(self.output)[0], confirmed)
