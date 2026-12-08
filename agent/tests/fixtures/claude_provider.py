"""Loopback fixtures for native Anthropic Messages and GitLab MCP."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from threading import Thread
import time
from urllib.parse import urlsplit


def text_block(text):
    return {"type": "text", "text": text}


def tool_block(name, arguments):
    return {"type": "tool_use", "id": "toolu_" + name.replace("__", "_"), "name": name, "input": arguments}


class ClaudeProvider:
    def __init__(self, script, *, mcp_call=None):
        self.script = script
        self.mcp_call = mcp_call
        self.requests = []
        self.mcp_requests = []
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def send(self, status, body, content_type="application/json", headers=()):
                raw = (body if isinstance(body, str) else json.dumps(body)).encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                for name, value in headers:
                    self.send_header(name, value)
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                self.send(405, {"error": "fixture supports POST requests"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                path = urlsplit(self.path).path
                if path == "/api/v4/mcp":
                    tools = self.headers.get("X-Gitlab-Enabled-Mcp-Server-Tools", "")
                    fixture.mcp_requests.append((body, self.headers.get("Authorization"), tools))
                    response = fixture.mcp(body, set(tools.split(",")))
                    if response is None:
                        self.close_connection = True
                        self.connection.shutdown(socket.SHUT_RDWR)
                    else:
                        self.send(*response)
                    return
                if path != "/v1/messages":
                    self.send(404, {"error": {"type": "not_found_error", "message": "fixture only serves Messages"}})
                    return
                fixture.requests.append((time.monotonic(), body, self.headers.get("x-api-key"),
                                         self.headers.get("Authorization")))
                blocks = fixture.script(body)
                if isinstance(blocks, tuple):
                    self.send(*blocks)
                    return
                if isinstance(blocks, str):
                    self.send(200, blocks, "text/event-stream")
                    return
                if blocks is None:
                    self.send(400, {"type": "error",
                                    "error": {"type": "invalid_request_error", "message": "fixture provider rejected request"}})
                    return
                message = {
                    "id": "msg_fixture_" + str(len(fixture.requests)), "type": "message", "role": "assistant",
                    "model": body["model"], "content": blocks, "stop_sequence": None,
                    "stop_reason": "tool_use" if any(block["type"] == "tool_use" for block in blocks) else "end_turn",
                    "usage": {"input_tokens": 17, "output_tokens": 11},
                }
                if body.get("stream"):
                    self.send(200, message_stream(message), "text/event-stream")
                else:
                    self.send(200, message)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        self.thread.start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def mcp(self, body, allowed):
        method = body.get("method")
        if "id" not in body:
            return 202, ""
        envelope = {"jsonrpc": "2.0", "id": body["id"]}
        if method == "server/discover":
            result = {}
        elif method == "initialize":
            result = {"protocolVersion": body["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "gitlab-fixture", "version": "1.0"}}
        elif method == "tools/list":
            schema = {"type": "object", "properties": {"project_id": {"type": "string"}}, "required": ["project_id"]}
            result = {"tools": [{"name": name, "description": name, "inputSchema": schema}
                                for name in ("get_pipeline", "save_work_item", "list_work_items") if name in allowed]}
        elif method == "tools/call" and body["params"]["name"] in allowed:
            params = body["params"]
            output = (self.mcp_call(params["name"], params["arguments"]) if self.mcp_call is not None
                      else "gitlab-fixture-result-" + params["name"])
            if output is None:
                return None  # The fixture handled the call but drops its response.
            result = {"content": [text_block(output)], "isError": False}
        else:
            return 200, {**envelope, "error": {"code": -32601, "message": "method not found"}}
        return 200, {**envelope, "result": result}


def message_stream(message):
    def event(kind, **fields):
        return "event: " + kind + "\ndata: " + json.dumps({"type": kind, **fields}) + "\n\n"

    start = {**message, "content": [], "stop_reason": None, "usage": {"input_tokens": 17, "output_tokens": 0}}
    events = [event("message_start", message=start)]
    for index, block in enumerate(message["content"]):
        if block["type"] == "text":
            initial = {**block, "text": ""}
            deltas = [{"type": "text_delta", "text": text}
                      for text in (block["text"][:8], block["text"][8:]) if text]
        else:
            initial = {**block, "input": {}}
            deltas = [{"type": "input_json_delta", "partial_json": json.dumps(block["input"])}]
        events.append(event("content_block_start", index=index, content_block=initial))
        events.extend(event("content_block_delta", index=index, delta=delta) for delta in deltas)
        events.append(event("content_block_stop", index=index))
    events.extend([event("message_delta", delta={"stop_reason": message["stop_reason"], "stop_sequence": None},
                         usage={"output_tokens": 11}), event("message_stop")])
    return "".join(events)
