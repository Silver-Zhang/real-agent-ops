"""Unprivileged wire client inside the sandbox. Contains no broker authority.

This file is intentionally standalone: the trusted real_agent package is never
mounted into the model namespace. A stolen channel only permits this job's tools.
"""
import argparse
import http.server
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time

MAX_MESSAGE = 8 * 1024 * 1024


class JobChannelClosed(ConnectionError):
    pass


def call(message):
    def exact(connection, count):
        body = bytearray()
        while len(body) < count:
            data = connection.recv(min(count - len(body), 65536))
            if not data:
                raise JobChannelClosed("job channel closed")
            body.extend(data)
        return body
    raw = json.dumps(message).encode()
    model_request = message.get("kind") == "provider"
    if not model_request and len(raw) > MAX_MESSAGE:
        raise ValueError("channel message too large")
    with socket.socket(socket.AF_UNIX) as connection:
        deadline = os.environ.get("RA_JOB_DEADLINE")
        timeout = 330
        if deadline == "unlimited":
            timeout = None
        elif deadline:
            timeout = max(1, float(deadline) - time.monotonic())
        connection.settimeout(5 if timeout is None else timeout)
        connection.connect(os.environ.get("RA_JOB_SOCKET", "/run/job.sock"))
        connection.settimeout(timeout)
        if model_request:
            connection.sendall(b"\0" * 4)
        connection.sendall(struct.pack("!I", len(raw)) + raw)
        size = struct.unpack("!I", exact(connection, 4))[0]
        if not model_request and size > MAX_MESSAGE:
            raise ValueError("channel response too large")
        return json.loads(exact(connection, size))


class Provider(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_): pass

    def do_POST(self):
        diagnostics = getattr(self.server, "provider_diagnostics", None)
        if diagnostics:
            report, counter = diagnostics
            request_id = next(counter)
            report("PROVIDER_REQUEST", request=request_id)
        upstream_status, category, socket_error = None, None, None
        status, content_type = 502, "application/json"
        raw = b'{"error":{"message":"model channel failed"}}'
        try:
            count = int(self.headers.get("Content-Length", "0"))
            if self.path != "/v1/chat/completions" or count <= 0:
                raise ValueError("unsupported model operation")
            result = call({"kind": "provider", "body": json.loads(self.rfile.read(count))})
            if "error" in result:
                category = "channel_refused"
            else:
                raw = result["body"].encode()
                status, content_type = result["status"], result["content_type"]
                upstream_status, category = result.get("upstream_status"), result.get("error_category")
        except TimeoutError:
            socket_error = "timeout"
        except FileNotFoundError:
            socket_error = "missing"
        except PermissionError:
            socket_error = "permission"
        except ConnectionRefusedError:
            socket_error = "refused"
        except ConnectionError:
            socket_error = "disconnected"
        except OSError:
            socket_error = "io"
        except (ValueError, TypeError, KeyError, AttributeError):
            category = "invalid_request_or_frame"
        response_written = False
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            response_written = True
        except OSError:
            category = category or "client_disconnected"
        finally:
            if diagnostics:
                report("PROVIDER_RESPONSE", request=request_id, status=status,
                       response_written=response_written,
                       upstream_status=upstream_status, error_category=category, socket_error=socket_error,
                       timed_out=category == "upstream_timeout" or socket_error == "timeout")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "publish":
        parser = argparse.ArgumentParser(prog="ra-publish",
                                         description="Request authorized GitLab publication after verification.")
        parser.add_argument("-m", "--message", required=True, help="commit title and optional body")
        parser.add_argument("--file", dest="files", action="append", required=True,
                            help="repository-relative changed path, repeat for each file")
        parser.add_argument("--draft", dest="mode", action="store_const", const="draft", default="source",
                            help="create an independent branch and Draft MR")
        parser.add_argument("--title", help="title for an authorized Draft MR")
        parser.add_argument("--description", default="", help="description for an authorized Draft MR")
        args = parser.parse_args(sys.argv[2:])
        try:
            result = call({"kind": "publish", **vars(args)})
        except (OSError, ValueError):
            parser.exit(1, "Publication tool unavailable\n")
        if "error" in result:
            parser.exit(1, result["error"] + "\n")
        print(json.dumps(result, ensure_ascii=False))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "discussions":
        parser = argparse.ArgumentParser(prog="ra-discussions", description="Read discussions on the current GitLab MR.")
        parser.add_argument("view", nargs="?", choices=("show", "list"), default="show")
        parser.add_argument("discussion_id", nargs="?")
        parser.add_argument("--page", type=int, default=1)
        args = parser.parse_args(sys.argv[2:])
        try:
            result = call({"kind": "discussions", **vars(args)})
        except (OSError, ValueError):
            parser.exit(1, "GitLab MR discussions unavailable\n")
        if "error" in result:
            parser.exit(1, result["error"] + "\n")
        print(json.dumps(result, ensure_ascii=False))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "mcp":
        for line in sys.stdin:
            try:
                message = json.loads(line)
                result = call({"kind": "mcp", "message": message})
                if "id" in message:
                    print(json.dumps(result), flush=True)
            except Exception:
                print(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": "job tool failed"}}), flush=True)
        return
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 27080), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = {
        "model": "broker/model", "small_model": "broker/model", "autoupdate": False,
        "share": "disabled", "snapshot": False,
        "permission": {"*": "allow", "bash": "deny", "edit": "deny", "task": "deny", "question": "deny"},
        "provider": {"broker": {"npm": "@ai-sdk/openai-compatible", "name": "Scoped gateway",
                                "options": {"baseURL": "http://127.0.0.1:27080/v1", "apiKey": "local-job",
                                            "timeout": False, "headerTimeout": False, "chunkTimeout": False},
                                "models": {"model": {"name": "model"}}}},
        "mcp": {"agent": {"type": "local", "command": ["/usr/bin/python3", "-B", "/channel.py", "mcp"], "enabled": True}},
    }
    os.environ["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
    # Prompt via stdin: never interpreted as CLI flags, never host argv.
    prompt = sys.stdin.read()
    child = subprocess.Popen(["/opencode", "run", "--pure", "--format", "json", "--model", "broker/model"], stdin=subprocess.PIPE)
    try:
        child.communicate(input=prompt.encode())
        raise SystemExit(child.returncode)
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
