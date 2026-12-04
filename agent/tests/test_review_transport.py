"""Run the production socket-activated reply process against a loopback TLS GitLab fixture."""

import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

from real_agent.executor import ExecutionArtifacts, ExecutionResult
from real_agent.gitlab import GitLabClient, _NoRedirectHandler
from real_agent.ingress import Ingress
from real_agent.worker import Worker
from real_agent.worker_reply import WorkerReply
from tests.support import DISCUSSION_A, encoded, headers, make_config, make_store, note_payload
from tests.test_review_delivery import FINDINGS, REFS

AGENT = Path(__file__).resolve().parents[1]


class ReviewWireTest(unittest.TestCase):
    def test_socket_activated_worker_recovers_real_https_writes_and_deduplicates_webhook(self):
        if not shutil.which("openssl"):
            self.skipTest("fixture TLS certificate generation requires openssl")
        if os.geteuid() != 0:
            # The production client requires a root-owned activation socket.
            # Map only the test user's own UID to namespace root for the rehearsal.
            if not shutil.which("unshare") or subprocess.run(["unshare", "-Ur", "true"], capture_output=True).returncode:
                self.skipTest("root or an unprivileged user namespace required for peer credential check")
            subprocess.run(["unshare", "-Ur", sys.executable, "-B", "-m", "unittest", "-q", self.id()],
                           cwd=AGENT, timeout=35, check=True)
            return
        with tempfile.TemporaryDirectory() as directory:
            self.rehearse(Path(directory))

    def rehearse(self, root):
        certificate, key = root / "ca.pem", root / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(certificate)], capture_output=True, check=True)
        (root / "gitlab-mcp-token").write_text("fixture-worker")
        calls, inline, final, errors = [], [], [], []
        show_inline = threading.Event()

        class GitLab(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, obj, code=200):
                raw = json.dumps(obj).encode() if obj is not None else b""
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.headers.get("PRIVATE-TOKEN") != "fixture-control" or self.headers.get("Authorization"):
                    return self.reply({}, 403)
                prefix = "/api/v4/projects/98/merge_requests/893"
                if self.path == "/api/v4/user":
                    return self.reply({"id": 42})
                if self.path == prefix:
                    return self.reply({"iid": 893, "target_project_id": 98, "source_project_id": 98,
                                       "source_branch": "feature", "sha": REFS["head_sha"], "diff_refs": REFS})
                if self.path == prefix + "/discussions?per_page=100&page=1":
                    return self.reply([{"id": "inline", "notes": inline}] if show_inline.is_set() else [])
                if self.path == prefix + "/discussions/" + DISCUSSION_A:
                    return self.reply({"id": DISCUSSION_A, "notes": final})
                return self.reply({}, 404)

            def do_POST(self):
                if self.path != "/api/v4/mcp" or self.headers.get("Authorization") != "Bearer fixture-worker":
                    return self.reply({}, 403)
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if req["method"] == "notifications/initialized":
                    return self.reply(None, 202)
                if req["method"] == "initialize":
                    result = {"protocolVersion": "2025-06-18"}
                else:
                    args = req["params"]["arguments"]
                    name = req["params"]["name"]
                    calls.append((name, args))
                    if name == "get_user":
                        result = {"isError": False, "structuredContent": {"id": 42}}
                    elif name == "save_merge_request_review":
                        if set(args) != {"method", "project_id", "merge_request_iid", "body",
                                         "old_path", "new_path", "new_line"}:
                            result = {"isError": True}
                            return self.reply({"jsonrpc": "2.0", "id": req["id"], "result": result})
                        inline.append({"type": "DiffNote", "id": 1041, "body": args["body"], "author": {"id": 42},
                                       "position": {**REFS, "position_type": "text", "old_path": "old.cpp",
                                                    "new_path": "now.cpp", "new_line": 10}})
                        self.close_connection = True
                        self.connection.shutdown(socket.SHUT_RDWR)  # GitLab wrote; no HTTP response.
                        return
                    elif name == "save_note":
                        final.append({"id": 1060, "body": args["body"], "author": {"id": 42}})
                        return self.reply({}, 503)  # A gateway lost the final receipt too.
                    else:
                        return self.reply({}, 405)
                return self.reply({"jsonrpc": "2.0", "id": req["id"], "result": result})

        with ThreadingHTTPServer(("127.0.0.1", 0), GitLab) as server, socket.socket(socket.AF_UNIX) as listener:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(certificate, key)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            http = threading.Thread(target=server.serve_forever, daemon=True)
            http.start()
            path = str(root / "reply.sock")
            listener.bind(path)
            listener.listen()
            listener.settimeout(8)
            url = f"https://127.0.0.1:{server.server_port}"
            env = {"PATH": os.defpath, "PYTHONPATH": str(AGENT), "RA_CONTROL_UID": str(os.getuid()),
                   "RA_GITLAB_BASE_URL": url, "RA_GITLAB_HTTP_TIMEOUT": "2", "CREDENTIALS_DIRECTORY": str(root),
                   "SSL_CERT_FILE": str(certificate), "NO_PROXY": "127.0.0.1"}

            def activate():
                try:
                    for _ in range(2):
                        connection, _ = listener.accept()
                        with connection:
                            subprocess.run([sys.executable, "-B", "-s", "-P", "-m", "real_agent.worker_reply"],
                                           env=env, cwd=root, stdin=connection, stdout=subprocess.DEVNULL,
                                           stderr=subprocess.PIPE, timeout=6, check=True)
                except Exception as exc:
                    errors.append(str(exc))

            activator = threading.Thread(target=activate, daemon=True)
            activator.start()
            try:
                with patch.dict(os.environ, {"SSL_CERT_FILE": str(certificate), "NO_PROXY": "127.0.0.1"}), \
                        patch("real_agent.gitlab._OPENER", urllib.request.build_opener(
                            _NoRedirectHandler, urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=str(certificate))))):
                    store = make_store(str(root / "state"))
                    ingress = Ingress(make_config(), store)
                    event = encoded(note_payload(note_id=1010, discussion_id=DISCUSSION_A))
                    rest = GitLabClient(url, "fixture-control", timeout=2)
                    self.assertEqual(rest.token_user_id(), 42)
                    sender = WorkerReply(path, rest)
                    executor = Mock()
                    executor.execute.return_value = ExecutionResult(
                        body="Review completed", artifacts=ExecutionArtifacts(commit_sha=REFS["head_sha"]),
                        metadata={"workspace_verified": True, "review_summary_only": False,
                                  "mr_review": {"workflow": "mr_review", "version": 1, "status": "complete",
                                                "diff_refs": REFS, "findings": [FINDINGS[0]]}})
                    worker = Worker(store=store, executor=executor, gitlab=rest, reply_worker=sender)
                    ingress.handle(headers(), event, "192.0.2.42")
                    self.assertTrue(worker.process_one())
                    self.assertEqual(store.get_task(1010).state, "needs_review")
                    self.assertEqual((len(inline), len(final)), (1, 0))
                    show_inline.set()
                    worker.reconcile_deliveries()
                    self.assertEqual(store.get_task(1010).state, "needs_review")
                    worker.reconcile_deliveries()
                    ingress.handle(headers(), event, "192.0.2.42")
                    self.assertFalse(worker.process_one())
                    executor.execute.assert_called_once()
                    task = store.get_task(1010)
                    self.assertEqual((task.state, task.reply_note_id), ("replied", 1060))
                    self.assertEqual((len(inline), len(final)), (1, 1))
                    self.assertEqual([name for name, _ in calls],
                                     ["get_user", "save_merge_request_review", "get_user", "save_note"])
                    self.assertEqual(calls[1][1], {"method": "create_diff_note", "project_id": "98",
                        "merge_request_iid": 893, "new_line": 10,
                        "old_path": "old.cpp", "new_path": "now.cpp", "body": inline[0]["body"]})
                    self.assertEqual(calls[3][1]["discussion_id"], "gid://gitlab/Discussion/" + DISCUSSION_A)
                    self.assertIn("<!-- real-agent:review-1010-1 -->", inline[0]["body"])
                    self.assertIn("[1](#note_1041)", final[0]["body"])
                    self.assertIn("<!-- real-agent:note-1010 -->", final[0]["body"])
            finally:
                server.shutdown()
                activator.join(timeout=10)
            self.assertEqual(errors, [])
