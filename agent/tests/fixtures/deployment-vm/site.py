"""HTTPS fixtures for GitLab and the OpenAI-compatible provider in the VM."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import shutil
import re
import os
from pathlib import Path
import ssl
import socket
import subprocess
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
        if "/merge_requests/" in route and route.rsplit("/", 1)[1].isdigit():
            iid = int(route.rsplit("/", 1)[1])
            statefile = Path(f"/var/lib/ra-fixture/mr-{iid}.state")
            state = statefile.read_text().strip() if statefile.is_file() else "opened"
            branch = "topic/publish" if iid == 5 else "main"
            tip = subprocess.check_output(["git", "-c", "safe.directory=/opt/fixture.git", "--git-dir=/opt/fixture.git",
                                           "rev-parse", "refs/heads/" + branch], text=True).strip()
            return self.reply({"id": 122 + iid, "iid": iid, "state": state, "source_branch": branch,
                               "target_branch": "main", "source_project_id": 496, "target_project_id": 496,
                               "project_id": 496, "sha": tip,
                               "diff_refs": {"head_sha": tip, "base_sha": sha, "start_sha": sha}})
        if route.endswith("/jobs/90729/trace"):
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
        # A resumed OpenCode session also contains tool calls from earlier comments.
        # Only an observation made after the current assignment may satisfy the fixture.
        last_user = max((i for i, row in enumerate(messages) if row.get("role") == "user"), default=0)
        messages = messages[last_user:]
        evidence = any(row.get("role") == "tool" and error in row.get("content", "") for row in messages)
        build = any("ACCEPT_COMPILE" in str(row.get("content")) for row in messages if row.get("role") == "user")
        expected = "29" if any("ACCEPT_COMPILE_29" in str(row.get("content")) for row in messages
                               if row.get("role") == "user") else "17"
        built = any("REAL_RESULT=" + expected in str(row.get("content")) and "100% tests passed" in str(row.get("content"))
                    for row in messages if row.get("role") == "tool")
        has_tool = any(item["function"]["name"] == "bash" for item in payload.get("tools", []))
        delta = {"role": "assistant"}
        reason = "stop"
        publish = any("ACCEPT_PUBLICATION" in str(row.get("content")) for row in messages if row.get("role") == "user")
        proposed = any("pending_verified_workspace" in str(row.get("content")) for row in messages
                       if row.get("role") == "tool")
        keep = any("ACCEPT_KEEP" in str(row.get("content")) for row in messages if row.get("role") == "user")
        if keep and any(row.get("role") == "tool" for row in messages):
            delta["content"] = "Result request finished."
        elif publish and proposed:
            delta["content"] = "Verified requested file."
        elif build and built:
            delta["content"] = f"CTest 1/1, REAL_RESULT={expected}"
        elif build and any(row.get("role") == "tool" for row in messages):
            last = next(row for row in reversed(messages) if row.get("role") == "tool")
            print("COMPUTE_TOOL_RESULT", str(last.get("content"))[-1400:], flush=True)
            delta["content"] = "Fixture build did not pass"
        elif evidence and not build:
            delta["content"] = "Verified CI trace: " + error
        elif has_tool:
            reason = "tool_calls"
            command = ('curl -qfsS --unix-socket /tmp/gitlab-https.sock '
                       '--cacert "$CREDENTIALS_DIRECTORY/gitlab-ca-bundle" '
                       '--header "@$CREDENTIALS_DIRECTORY/gitlab-api-header" '
                       '"${RA_GITLAB_BASE_URL:?}/api/v4/projects/496/jobs/90729/trace"')
            if keep:
                command = ("ra-compute run /bin/sh -ec 'mkdir -p /build/run; echo 29 > /build/run/tally.csv; "
                           "echo cache > /build/CMakeCache.txt' && ra-compute keep run/tally.csv")
            elif publish:
                command = ("printf published > publication.txt && ra-publish -m 'Publish selected fixture' "
                           "--file publication.txt")
            elif build:
                command = ("ra-compute run /bin/sh -ec 'cmake -S /workspace -B /build/cmake && "
                           "cmake --build /build/cmake && ctest --test-dir /build/cmake --output-on-failure && "
                           "cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max /sys/fs/cgroup/pids.max > /build/limits.txt && "
                           "printf REAL_RESULT= && /build/cmake/check'")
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


if Path("/fixture/compute").is_dir():
    class Registry(BaseHTTPRequestHandler):
        def do_GET(self):
            digest = self.path.rsplit("/", 1)[-1].removeprefix("sha256:")
            if self.path == "/v2/":
                self.send_response(200)
                self.end_headers()
                return
            if not re.fullmatch("[0-9a-f]{64}", digest):
                return self.send_error(404)
            manifest = "/manifests/" in self.path
            file = Path("/fixture/compute/registry") / ("manifest" if manifest else digest)
            if not file.is_file() or (manifest and hashlib.sha256(file.read_bytes()).hexdigest() != digest):
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Docker-Content-Digest", "sha256:" + digest)
            self.send_header("Content-Type", "application/vnd.docker.distribution.manifest.v2+json" if manifest
                             else "application/octet-stream")
            self.send_header("Content-Length", str(file.stat().st_size))
            self.end_headers()
            if self.command != "HEAD":
                with file.open("rb") as source:
                    shutil.copyfileobj(source, self.wfile)

        do_HEAD = do_GET

    registry = ThreadingHTTPServer(("127.0.0.1", 5000), Registry)
    threading.Thread(target=registry.serve_forever, daemon=True).start()
else:
    threading.Thread(target=docker_socket, daemon=True).start()
address, port = os.environ["GITLAB_UPSTREAM"].split(":")
server = ThreadingHTTPServer((address, int(port)), Site)
tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
tls.load_cert_chain("/var/lib/ra-fixture/tls.crt", "/var/lib/ra-fixture/tls.key")
server.socket = tls.wrap_socket(server.socket, server_side=True)
server.serve_forever()
