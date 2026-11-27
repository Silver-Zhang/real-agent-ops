"""HTTPS fixtures for GitLab and the OpenAI-compatible provider in the VM."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import ssl
import socket
import threading

sha = Path("/var/lib/ra-fixture/head").read_text().strip()
replies = {}
lock = threading.Lock()
error = "fixture compiler failed at step 42"


class Site(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, status=200, content="application/json"):
        data = json.dumps(body).encode() if content == "application/json" else body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        route = self.path.split("?", 1)[0]
        if self.headers.get("PRIVATE-TOKEN") != "fixture-gitlab":
            return self.reply({}, 401)
        if route.endswith("/members/all/99"):
            return self.reply({"id": 99, "state": "active", "access_level": 30})
        if route.endswith("/merge_requests/1"):
            return self.reply({"id": 123, "iid": 1, "state": "opened", "source_branch": "main",
                               "target_branch": "main", "source_project_id": 496, "target_project_id": 496,
                               "project_id": 496, "sha": sha,
                               "diff_refs": {"head_sha": sha, "base_sha": sha, "start_sha": sha}})
        if route.endswith("/jobs/1/trace"):
            return self.reply(error, content="text/plain")
        if "/discussions/" in route:
            thread = route.rsplit("/", 1)[1]
            with lock:
                return self.reply({"id": thread, "notes": replies.get(thread, [])})
        if route.endswith("/roles"):
            return self.reply({})
        self.reply({}, 404)

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "/discussions/" in self.path and self.path.endswith("/notes"):
            thread = self.path.split("/")[-2]
            with lock:
                notes = replies.setdefault(thread, [])
                note = {"id": 100 + sum(map(len, replies.values())), "body": payload["body"],
                        "author": {"id": 111, "username": "real-agent"}}
                notes.append(note)
            return self.reply(note, 201)
        if not self.path.endswith("/chat/completions"):
            return self.reply({}, 404)
        messages = payload.get("messages", [])
        evidence = any(row.get("role") == "tool" and error in row.get("content", "") for row in messages)
        has_tool = any(item["function"]["name"] == "bash" for item in payload.get("tools", []))
        delta = {"role": "assistant"}
        reason = "stop"
        if evidence:
            delta["content"] = "Verified CI trace: " + error
        elif has_tool:
            reason = "tool_calls"
            command = ('curl -qfsS --unix-socket /tmp/gitlab-https.sock '
                       '--cacert "$CREDENTIALS_DIRECTORY/gitlab-ca-bundle" '
                       '--header "@$CREDENTIALS_DIRECTORY/gitlab-api-header" '
                       '"${RA_GITLAB_BASE_URL:?}/api/v4/projects/496/jobs/1/trace"')
            delta["tool_calls"] = [{"index": 0, "id": "fixture-job-trace", "type": "function",
                                    "function": {"name": "bash", "arguments": json.dumps(
                                        {"command": command, "description": "Read fixture CI log"})}}]
        else:
            delta["content"] = "Fixture title"
        base = {"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": "fixture"}
        chunks = [{**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                  {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": reason}],
                   "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}]
        self.reply("".join("data: " + json.dumps(row) + "\n\n" for row in chunks) + "data: [DONE]\n\n",
                   content="text/event-stream")


def docker_socket():
    endpoint = os.environ["DOCKER_SOCKET"]
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(endpoint)
        os.chown(endpoint, int(os.environ["RUNTIME_UID"]), int(os.environ["RUNTIME_GID"]))
        sock.listen()
        while True:
            client, _ = sock.accept()
            client.close()  # No compute job is submitted by this rehearsal.


threading.Thread(target=docker_socket, daemon=True).start()
address, port = os.environ["GITLAB_UPSTREAM"].split(":")
server = ThreadingHTTPServer((address, int(port)), Site)
tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
tls.load_cert_chain("/var/lib/ra-fixture/tls.crt", "/var/lib/ra-fixture/tls.key")
server.socket = tls.wrap_socket(server.socket, server_side=True)
server.serve_forever()
