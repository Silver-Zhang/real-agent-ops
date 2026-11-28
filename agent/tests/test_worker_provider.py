"""Exercise native OpenCode configuration and transport with synthetic credentials."""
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
from tests.test_opencode import LocalProvider, event_stream


class DirectModelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        credentials = self.root / r"real-agent-worker@496-mr\x2d1.service"
        credentials.mkdir()
        (credentials / "model-api-key").write_text("fixture-secret\n")
        environment = {"CREDENTIALS_DIRECTORY": str(credentials), "HOME": temp.name,
                       "RA_OPENCODE": os.getenv("RA_TEST_OPENCODE_BIN", "opencode")}
        for key in ("CONFIG", "CACHE", "DATA", "STATE"):
            environment[f"XDG_{key}_HOME"] = str(self.root / key.lower())
        self.enterContext(mock.patch.dict(os.environ, environment))
        self.settings = {"model": "test-model", "endpoint": "https://model.invalid/v1",
                         "context_tokens": 65536, "output_tokens": 2048, "timeout": 2}

    def test_credential_reference_and_request_timeout(self):
        _, env = OpenCodeBackend(self.settings).launch(None)
        raw = env["OPENCODE_CONFIG_CONTENT"]
        self.assertNotIn("fixture-secret", raw)
        provider = json.loads(raw)["provider"]["broker"]
        self.assertEqual(provider["options"]["timeout"], 2000)
        self.assertEqual(provider["options"]["apiKey"], "{file:{env:CREDENTIALS_DIRECTORY}/model-api-key}")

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
