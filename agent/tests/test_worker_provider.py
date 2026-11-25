"""The Worker loopback HTTP -> task socket -> Control gateway path."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import http.server
import itertools
import json
import os
from pathlib import Path
from queue import Queue
import socketserver
import tempfile
import threading
import unittest
from unittest import mock

from real_agent.opencode import ModelGateway
from real_agent.runtime_socket import receive
from real_agent.sandbox_client import Provider
from real_agent.worker_execution import WorkerChannel, WorkerExecutor
from tests.test_opencode import LocalProvider, event_stream


class WorkerProviderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="worker-provider-")
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "job.sock"
        environment = mock.patch.dict(os.environ, {"RA_JOB_SOCKET": str(self.path)})
        environment.start()
        self.addCleanup(environment.stop)
        self.events = Queue()

    def serve(self, server):
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .01})
        thread.start()

        def stop():
            server.shutdown()
            server.server_close()
            thread.join(3)
            self.assertFalse(thread.is_alive())

        self.addCleanup(stop)
        return server

    def setup_mock_upstream(self, callback, **limits):
        upstream = LocalProvider(callback)
        self.addCleanup(upstream.close)
        self.setup_gateway(upstream.endpoint, **limits)
        return upstream

    def setup_gateway(self, endpoint, **limits):
        self.gateway = ModelGateway(endpoint, "synthetic-flash", "SYNTHETIC_UPSTREAM_KEY",
                                    allow_loopback_http=True, **limits)
        self.addCleanup(self.gateway.close)
        worker = WorkerExecutor(None, None, self.path.parent, None, None)
        worker.provider = self.gateway
        self.serve(WorkerChannel(self.path, worker.channel_request, os.getuid()))
        self.setup_loopback()

    def setup_loopback(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        server.provider_diagnostics = (lambda stage, **fields: self.events.put((stage, fields)), itertools.count(1))
        self.port = self.serve(server).server_port

    def request(self, body):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        try:
            connection.request("POST", "/v1/chat/completions", json.dumps(body),
                               {"Authorization": "Bearer SYNTHETIC_WORKER_HEADER"})
            with connection.getresponse() as response:
                return response.status, response.getheader("Content-Type"), response.read().decode()
        finally:
            connection.close()

    def response_event(self, index):
        self.assertEqual(self.events.get(timeout=2), ("PROVIDER_REQUEST", {"request": index}))
        stage, fields = self.events.get(timeout=2)
        self.assertEqual((stage, fields["request"]), ("PROVIDER_RESPONSE", index))
        self.assertNotIn("SYNTHETIC", json.dumps(fields))
        return fields

    def test_sse_json_and_multiturn_forwarding(self):
        stream = event_stream(tool=("synthetic", {}))
        ordinary = '{"choices":[{"message":{"content":"fixture answer"}}]}'
        upstream = self.setup_mock_upstream(lambda body: stream if body["stream"] else
                                             {"status": 200, "content_type": "application/json", "body": ordinary})
        first = {"model": "untrusted", "messages": [{"role": "user", "content": "SYNTHETIC_PROMPT"}],
                 "stream": True, "max_tokens": 99999}
        second = {**first, "stream": False, "messages": [*first["messages"],
                  {"role": "tool", "tool_call_id": "test", "content": "fixture tool result"}]}
        self.assertEqual(self.request(first), (200, "text/event-stream", stream["body"]))
        self.assertEqual(self.request(second), (200, "application/json", ordinary))
        for index, sent in enumerate((first, second), 1):
            body, auth = upstream.requests[index - 1]
            self.assertEqual(body["messages"], sent["messages"])
            self.assertEqual((body["model"], body["max_tokens"], auth), ("synthetic-flash", 99999, "Bearer SYNTHETIC_UPSTREAM_KEY"))
            event = self.response_event(index)
            self.assertEqual(event["upstream_status"], 200)
            self.assertTrue(event["response_written"])

    def test_upstream_401_429_500_are_classified_and_bodies_are_redacted(self):
        responses = iter((401, 429, 500))
        self.setup_mock_upstream(lambda _: {"status": next(responses), "content_type": "text/plain",
                                            "body": "SYNTHETIC_UPSTREAM_KEY SYNTHETIC_PROMPT"})
        for index, upstream_status in enumerate((401, 429, 500), 1):
            with self.subTest(upstream_status=upstream_status):
                status, content_type, body = self.request({})
                self.assertEqual((status, content_type), (502, "application/json"))
                self.assertNotIn("SYNTHETIC", body)
                event = self.response_event(index)
                self.assertEqual((event["status"], event["upstream_status"], event["error_category"]),
                                 (502, upstream_status, "upstream_http"))

    def test_request_budget_is_reported_without_a_second_upstream_call(self):
        upstream = self.setup_mock_upstream(lambda _: event_stream(text="fixture"), max_calls=1)
        self.assertEqual(self.request({})[0], 200)
        self.assertEqual(self.request({})[0], 502)
        self.assertEqual(self.response_event(1)["status"], 200)
        self.assertEqual(self.response_event(2)["error_category"], "request_budget")
        self.assertEqual(len(upstream.requests), 1)

    def test_job_socket_disconnect_is_classified(self):
        class Disconnect(socketserver.BaseRequestHandler):
            def handle(self):
                receive(self.request, allow_model_frame=True)

        self.serve(socketserver.UnixStreamServer(str(self.path), Disconnect))
        self.setup_loopback()
        self.assertEqual(self.request({})[0], 502)
        self.assertEqual(self.response_event(1)["socket_error"], "disconnected")

    def test_model_frames_exceed_old_message_limits(self):
        size = 8 * 1024**2 + 1
        payload = "x" * size
        upstream = self.setup_mock_upstream(lambda body: {"status": 200, "content_type": "application/json",
                                                         "body": json.dumps(body["messages"])})
        self.gateway.calls = 128
        status, _, returned = self.request({"messages": [payload]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(returned), [payload])
        self.assertNotIn("max_tokens", upstream.requests[0][0])

    def setup_blocked_upstream(self, timeout):
        started, disconnected = threading.Event(), threading.Event()

        class HoldStream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(b"data: partial fixture")
                self.wfile.flush()
                started.set()
                self.connection.settimeout(3)
                try:
                    eof = self.connection.recv(1) == b""
                except ConnectionResetError:
                    # Killing a client with unread data can produce a TCP reset.
                    disconnected.set()
                else:
                    if eof:
                        disconnected.set()

        upstream = self.serve(http.server.ThreadingHTTPServer(("127.0.0.1", 0), HoldStream))
        self.setup_gateway(f"http://127.0.0.1:{upstream.server_port}/v1", timeout=timeout)
        return started, disconnected

    def test_upstream_timeout_discards_partial_sse_and_closes_socket(self):
        started, disconnected = self.setup_blocked_upstream(.25)
        status, _, body = self.request({"stream": True})
        self.assertTrue(started.is_set())
        self.assertEqual(status, 502)
        self.assertNotIn("partial", body)
        event = self.response_event(1)
        self.assertEqual(event["error_category"], "upstream_timeout")
        self.assertTrue(event["timed_out"])
        self.assertTrue(disconnected.wait(2))

    def test_close_ends_active_request_and_refuses_new_connections(self):
        started, disconnected = self.setup_blocked_upstream(0)
        with ThreadPoolExecutor(max_workers=1) as pool:
            outcome = pool.submit(self.request, {"stream": True})
            self.assertTrue(started.wait(2))
            self.gateway.close()
            self.assertEqual(outcome.result(timeout=2)[0], 502)
        self.assertTrue(disconnected.wait(2))
        self.assertEqual(self.response_event(1)["error_category"], "gateway_closed")
        self.assertEqual(self.request({})[0], 502)
        self.assertEqual(self.response_event(2)["error_category"], "gateway_closed")

    def test_close_ends_tls_handshake_and_reaps_request_child(self):
        started, disconnected = threading.Event(), threading.Event()

        class StalledTLS(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(4)
                if self.request.recv(4096):
                    started.set()
                    try:
                        while self.request.recv(4096):
                            pass
                    except ConnectionResetError:
                        pass
                    disconnected.set()

        upstream = self.serve(socketserver.TCPServer(("127.0.0.1", 0), StalledTLS))
        self.setup_gateway(f"https://127.0.0.1:{upstream.server_address[1]}/v1", timeout=10)
        with ThreadPoolExecutor(max_workers=1) as pool:
            outcome = pool.submit(self.request, {})
            self.assertTrue(started.wait(2))
            self.gateway.close()
            self.assertFalse(self.gateway.children)
            self.assertEqual(outcome.result(timeout=2)[0], 502)
        self.assertTrue(disconnected.wait(2))
        self.assertEqual(self.response_event(1)["error_category"], "gateway_closed")

    def test_truncated_content_length_is_rejected(self):
        class Truncated(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "1024")
                self.end_headers()
                self.wfile.write(b'{"content":"SYNTHETIC_PARTIAL"}')

        upstream = self.serve(http.server.HTTPServer(("127.0.0.1", 0), Truncated))
        self.setup_gateway(f"http://127.0.0.1:{upstream.server_port}/v1")
        status, _, body = self.request({})
        self.assertEqual(status, 502)
        self.assertNotIn("SYNTHETIC_PARTIAL", body)
        event = self.response_event(1)
        self.assertEqual((event["upstream_status"], event["error_category"]), (200, "upstream_truncated"))
