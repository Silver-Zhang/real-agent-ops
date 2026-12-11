"""Exercise native OpenCode configuration and transport with synthetic credentials."""
from contextlib import chdir
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from real_agent.agent_backend import OpenCodeBackend
from real_agent.task_routing import TaskRouter
from tests.test_opencode import LocalProvider, event_stream


class DirectModelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.credentials = self.root / r"real-agent-worker@496-mr\x2d1.service"
        self.credentials.mkdir()
        (self.credentials / "model-api-key").write_text("fixture-secret\n")
        environment = {"CREDENTIALS_DIRECTORY": str(self.credentials), "HOME": temp.name, "PATH": os.defpath,
                       "RA_OPENCODE": os.getenv("RA_TEST_OPENCODE_BIN", "opencode")}
        for key in ("CONFIG", "CACHE", "DATA", "STATE"):
            environment[f"XDG_{key}_HOME"] = str(self.root / key.lower())
        self.enterContext(mock.patch.dict(os.environ, environment, clear=True))
        self.settings = {"model": "test-model", "endpoint": "https://model.invalid/v1",
                         "context_tokens": 65536, "output_tokens": 2048, "timeout": 2}

    def test_credential_reference_and_request_timeout(self):
        argv, env = OpenCodeBackend(self.settings).launch(None)
        raw = env["OPENCODE_CONFIG_CONTENT"]
        self.assertNotIn("fixture-secret", raw)
        config = json.loads(raw)
        provider = config["provider"]["broker"]
        self.assertEqual(config["model"], "broker/model")
        self.assertEqual(config["small_model"], "broker/model")
        self.assertIn("broker/model", argv)
        self.assertNotIn("--variant", argv)
        self.assertEqual(provider["options"]["timeout"], 2000)
        self.assertEqual(provider["options"]["apiKey"], "{file:{env:CREDENTIALS_DIRECTORY}/model-api-key}")

    def test_named_profile_config_uses_its_model_variant_and_credential_reference(self):
        settings = {**self.settings, "profile": "review", "provider": "openai-compatible",
                    "model": "example/alternative", "endpoint": "https://review.invalid/v1",
                    "credential_id": "model-api-key-review", "effort": "high"}
        (self.credentials / settings["credential_id"]).write_text("fixture-review-key\n")
        argv, env = OpenCodeBackend(settings).launch("ses_fixture")
        raw = env["OPENCODE_CONFIG_CONTENT"]
        self.assertNotIn("fixture-review-key", raw)
        config = json.loads(raw)
        self.assertEqual(config["model"], "ra-review/model")
        self.assertEqual(config["small_model"], "ra-review/model")
        self.assertEqual(argv[argv.index("--model") + 1], "ra-review/model")
        self.assertEqual(argv[argv.index("--variant") + 1], "high")
        self.assertEqual(argv[argv.index("--session") + 1], "ses_fixture")
        provider = config["provider"]["ra-review"]
        self.assertEqual(provider["npm"], "@ai-sdk/openai-compatible")
        self.assertEqual(provider["options"]["baseURL"], settings["endpoint"])
        self.assertEqual(provider["options"]["apiKey"], "{file:{env:CREDENTIALS_DIRECTORY}/model-api-key-review}")
        model = provider["models"]["model"]
        self.assertEqual(model["id"], settings["model"])
        self.assertEqual(model["variants"]["high"]["reasoningEffort"], "high")
        self.assertNotEqual(env["XDG_DATA_HOME"], os.environ["XDG_DATA_HOME"])

    @unittest.skipUnless(os.getenv("RA_TEST_OPENCODE_BIN"), "verified OpenCode binary required")
    def test_native_request_uses_site_model_and_credential(self):
        upstream = LocalProvider(lambda _: event_stream(text="fixture complete"))
        self.addCleanup(upstream.close)
        self.settings["endpoint"] = upstream.endpoint
        argv, env = OpenCodeBackend(self.settings).launch(None)
        result = subprocess.run(argv, env=env, cwd=self.root, input="Answer briefly.", text=True,
                                capture_output=True, timeout=20, check=True)
        self.assertIn("fixture complete", result.stdout)
        calls = [(body, auth) for body, auth in upstream.requests if body.get("tools")]
        self.assertTrue(calls)
        for body, auth in calls:
            self.assertEqual((body["model"], auth), ("test-model", "Bearer fixture-secret"))
            self.assertNotIn("reasoning_effort", body)

    @unittest.skipUnless(os.getenv("RA_TEST_OPENCODE_BIN"), "verified OpenCode binary required")
    def test_native_request_uses_selected_model_and_reasoning_effort(self):
        upstream = LocalProvider(lambda _: event_stream(text="selected model complete"))
        self.addCleanup(upstream.close)
        (self.credentials / "model-api-key-review").write_text("fixture-review-key\n")
        settings = {**self.settings, "endpoint": upstream.endpoint, "model": "example/alternative",
                    "profile": "review", "provider": "openai-compatible",
                    "credential_id": "model-api-key-review"}
        def decide(_selector, _state, questions, _timeout):
            from tests.test_task_routing import choose_route
            return choose_route({"questions": questions}, backend="opencode", profile="review", effort="high")

        router = TaskRouter({"backend": "opencode", "backends": {"opencode": {
            "model": self.settings, "model_profiles": {"default": self.settings, "review": settings}}}},
                            decide=decide)
        goal = "@real-agent 用 OpenCode 跑 example/alternative，推理强度设为 high，请核对。"
        route = router.select({}, goal)
        argv, env = OpenCodeBackend(route.first["model"]).launch(None)
        result = subprocess.run(argv, env=env, cwd=self.root, input=goal, text=True,
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("selected model complete", result.stdout)
        calls = [(body, auth) for body, auth in upstream.requests if body.get("tools")]
        self.assertTrue(calls)
        for body, auth in calls:
            self.assertEqual(body["model"], "example/alternative")
            self.assertEqual(body["reasoning_effort"], "high")
            self.assertEqual(auth, "Bearer fixture-review-key")

        output = self.root / "response.jsonl"
        output.write_text(result.stdout)
        body, session = OpenCodeBackend.response(output)
        self.assertEqual(body, "selected model complete")
        self.assertIsNotNone(session)
        _, legacy_env = OpenCodeBackend(self.settings).launch(None)
        _, other_env = OpenCodeBackend({**settings, "profile": "other"}).launch(None)
        with chdir(self.root):
            self.assertTrue(OpenCodeBackend.session_exists(argv[0], session, env, timeout=10))
            self.assertFalse(OpenCodeBackend.session_exists(argv[0], session, legacy_env, timeout=10))
            self.assertFalse(OpenCodeBackend.session_exists(argv[0], session, other_env, timeout=10))

    @unittest.skipUnless(os.getenv("RA_TEST_OPENCODE_BIN"), "verified OpenCode binary required")
    def test_native_issue_session_is_found_without_a_git_checkout(self):
        upstream = LocalProvider(lambda _: event_stream(text="issue fixture reply"))
        self.addCleanup(upstream.close)
        backend = OpenCodeBackend({**self.settings, "endpoint": upstream.endpoint, "profile": "issue-fixture"})
        workspace = self.root / "issue"
        workspace.mkdir()
        output = self.root / "issue-response.jsonl"
        with chdir(workspace):
            argv, env = backend.launch(None, context_only=True)
            response = subprocess.run(argv, env=env, input="First Issue question", text=True,
                                      capture_output=True, timeout=20, check=True)
            output.write_text(response.stdout)
            first, session = backend.response(output)
            self.assertEqual(first, "issue fixture reply")
            self.assertFalse((workspace / ".git").exists())
            self.assertTrue(backend.session_exists(argv[0], session, env, 10, context_only=True))
            self.assertFalse(backend.session_exists(argv[0], "ses_MissingFixture", env, 10, context_only=True))
            argv, env = backend.launch(session, context_only=True)
            followup = subprocess.run(argv, env=env, input="Follow-up", text=True,
                                      capture_output=True, timeout=20, check=True)
            output.write_text(followup.stdout)
            self.assertEqual(backend.response(output, session), (first, session))
            self.assertTrue(any("First Issue question" in json.dumps(body) and "Follow-up" in json.dumps(body)
                                for body, _ in upstream.requests))

    @unittest.skipUnless(os.getenv("RA_TEST_OPENCODE_BIN"), "verified OpenCode binary required")
    def test_native_provider_uses_its_protocol_and_reasoning_options(self):
        requests = []

        class CaptureRequest(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((self.path, self.headers, body))
                # The compatible-provider test covers a successful response. This
                # fixture only captures native request paths, headers and payloads.
                raw = b'{"type":"error","error":{"type":"invalid_request_error","message":"fixture request captured"}}'
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), CaptureRequest)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        (self.credentials / "model-api-key-native").write_text("fixture-native-key\n")
        for provider, model, path, auth_header, auth, effort_field in (
            ("openai", "gpt-5.4", "/v1/responses", "Authorization", "Bearer fixture-native-key", "reasoning"),
            ("anthropic", "claude-sonnet-4-6", "/v1/messages", "x-api-key", "fixture-native-key", "output_config"),
        ):
            with self.subTest(provider=provider):
                settings = {**self.settings, "endpoint": f"http://127.0.0.1:{server.server_port}/v1",
                            "model": model, "profile": provider, "provider": provider, "effort": "high",
                            "credential_id": "model-api-key-native"}
                argv, env = OpenCodeBackend(settings).launch(None)
                result = subprocess.run(argv, env=env, cwd=self.root, input="Answer briefly.", text=True,
                                        capture_output=True, timeout=20)
                calls = [(url, headers, body) for url, headers, body in requests
                         if body.get("tools") and body.get("model") == model]
                self.assertTrue(calls, (result.stdout, result.stderr))
                for url, headers, body in calls:
                    self.assertEqual(url, path)
                    self.assertEqual(headers[auth_header], auth)
                    self.assertEqual(body[effort_field]["effort"], "high")

    @unittest.skipUnless(os.getenv("RA_TEST_OPENCODE_BIN"), "verified OpenCode binary required")
    def test_native_timeout_disconnects_stalled_model(self):
        started, disconnected = threading.Event(), threading.Event()

        class SlowModel(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                started.set()
                self.connection.settimeout(5)
                try:
                    if self.connection.recv(1) == b"":
                        disconnected.set()
                except ConnectionResetError:
                    disconnected.set()
                except socket.timeout:
                    pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), SlowModel)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.settings.update(endpoint=f"http://127.0.0.1:{server.server_port}/v1", timeout=1)
        argv, env = OpenCodeBackend(self.settings).launch(None)
        with subprocess.Popen([*argv, "Read this."], cwd=self.root, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
            try:
                self.assertTrue(started.wait(15))
                self.assertTrue(disconnected.wait(4))
            finally:
                child.kill()
