"""HTTPS fixtures for GitLab and model providers in the VM."""
from urllib.parse import urlsplit
from email.parser import BytesParser
from email.policy import default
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
import time

sha = Path("/var/lib/ra-fixture/head").read_text().strip()
replies = {}
work_items = []
lock = threading.Lock()
parallel_workers = threading.Barrier(2, timeout=35)
parallel_reply_started = threading.Event()
review_readers = set()
review_ready = threading.Condition()
error = "fixture compiler failed at step 42"
review_comment = "Fixture reviewer asked for the rollback evidence"
issue_title = "MCP fixture issue"
lost_issue_title = issue_title + " with lost receipt"
unconfirmed_issue_title = issue_title + " with unconfirmed result"
work_item_calls = Path("/var/lib/ra-fixture/mcp-work-item-calls")
mcp_token = "fixture-mcp-credential"
mcp_token_next = "fixture-mcp-credential-new"
mcp_token_dry_run = "fixture-mcp-dry-run-credential"
input_attachment = "/uploads/" + "1" * 32 + "/input.txt"
reply_attachment = "/uploads/" + "2" * 32 + "/result.txt"
attachment_url = "/api/v4/projects/496"
attachment_bytes = b"fixture attachment line 42\n"
attachment_calls = Path("/var/lib/ra-fixture/attachment-calls")
uploaded_attachment = Path("/var/lib/ra-fixture/result.txt")


class Site(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, status=200, content="application/json"):
        data = (json.dumps(body).encode() if content == "application/json"
                else body if isinstance(body, bytes) else body.encode())
        self.send_response(status)
        self.send_header("Content-Type", content)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        route = self.path.split("?", 1)[0]
        if route == "/api/v4/mcp":
            return self.reply({}, 405)
        if route == attachment_url + input_attachment:
            if self.headers.get("PRIVATE-TOKEN") != mcp_token_next:
                return self.reply({}, 401)
            with attachment_calls.open("a") as calls:
                print("download", file=calls)
            return self.reply(attachment_bytes, content="application/octet-stream")
        if self.headers.get("PRIVATE-TOKEN") != "fixture-gitlab":
            return self.reply({}, 401)
        if route == "/api/v4/user":
            return self.reply({"id": 111, "username": "real-agent"})
        if route.endswith("/members/all/99"):
            return self.reply({"id": 99, "state": "active", "access_level": 30})
        if route == "/api/v4/projects/496":
            return self.reply({"id": 496, "visibility": "internal", "issues_access_level": "enabled",
                               "merge_requests_access_level": "enabled", "repository_access_level": "enabled"})
        if route == "/api/v4/projects/496/issues/1":
            statefile = Path("/var/lib/ra-fixture/issue-1.state")
            state = statefile.read_text().strip() if statefile.is_file() else "opened"
            return self.reply({"project_id": 496, "iid": 1, "title": "Fixture Issue", "state": state})
        if route == "/api/v4/projects/496/issues/1/related_merge_requests":
            return self.reply([{"target_project_id": 496, "iid": 2, "title": "Related MR", "state": "opened"}])
        if "/merge_requests/" in route and route.rsplit("/", 1)[1].isdigit():
            iid = int(route.rsplit("/", 1)[1])
            statefile = Path(f"/var/lib/ra-fixture/mr-{iid}.state")
            state = statefile.read_text().strip() if statefile.is_file() else "opened"
            branch = {5: "topic/publish", 7: "topic/review", 8: "topic/review"}.get(iid, "main")
            tip = subprocess.check_output(["git", "-c", "safe.directory=/opt/fixture.git", "--git-dir=/opt/fixture.git",
                                           "rev-parse", "refs/heads/" + branch], text=True).strip()
            return self.reply({"id": 122 + iid, "iid": iid, "state": state, "source_branch": branch,
                               "target_branch": "main", "source_project_id": 496, "target_project_id": 496,
                               "project_id": 496, "sha": tip,
                               "diff_refs": {"head_sha": tip, "base_sha": sha, "start_sha": sha}})
        if route.endswith("/jobs/90729/trace"):
            return self.reply(error, content="text/plain")
        if "/discussions/" in route:
            object_path, thread = route.rsplit("/discussions/", 1)
            iid = int(object_path.rsplit("/", 1)[1])
            key = ("issue", iid, thread) if "/issues/" in object_path else (iid, thread)
            with lock:
                return self.reply({"id": thread, "notes": replies.get(key, [])})
        if route.endswith("/roles"):
            return self.reply({})
        self.reply({}, 404)

    def task_decision(self, payload):
        assert payload["response_format"] == {"type": "json_object"} and "tools" not in payload
        data = json.loads(payload["messages"][1]["content"])
        state = data["state"]
        comment = state["comment"]
        base = "project" if "恢复默认" in comment else "discussion"
        decision = {"base": base, "cli": "keep", "model": "keep", "effort": "keep", "auto_effort": "low"}
        action = "task"
        if comment == "@real-agent 先在脑子里深挖一下，但沿用原来的执行设置。":
            decision["effort"] = "high"
        elif comment == "@real-agent 继续":
            assert state["previous"]["effort"] == "high"
        elif "ACCEPT_ISSUE_DISCUSSION_FIRST" in comment:
            assert not state["merge_request"] and state["previous"] is None
            decision["effort"] = "high"
        elif "ACCEPT_ISSUE_DISCUSSION_CONTINUE" in comment:
            assert not state["merge_request"] and state["previous"]["effort"] == "high"
        if "REVIEW_PAIR_" in comment:
            action = "review"
        elif comment == "@real-agent 我同意发布。":
            action = "confirm_publication"
        elif "只查 GitLab" in comment or any(marker in comment for marker in (
                "ACCEPT_MCP_DRY_RUN", "ACCEPT_REVIEW_THREAD", "Create an issue titled",
                "Read the attached input", "ACCEPT_COMMAND_REPLY")):
            action = "gitlab"
        if comment in ("@real-agent 先在脑子里深挖一下，但沿用原来的执行设置。", "@real-agent 继续"):
            marker = "explicit" if "深挖" in comment else "continuation"
            with Path("/var/lib/ra-fixture/decision-discussion").open("a") as stream:
                print(marker, file=stream)
        if state["merge_request"]:
            decision.update(action=action, review_mode="inline")
        return self.reply({"choices": [{"message": {"content": json.dumps(decision)}}]})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == attachment_url + "/uploads":
            if self.headers.get("PRIVATE-TOKEN") != mcp_token_next:
                return self.reply({}, 401)
            header = "Content-Type: " + self.headers["Content-Type"]
            form = BytesParser(policy=default).parsebytes(header.encode() + b"\r\n\r\n" + raw)
            with attachment_calls.open("a") as calls:
                print("upload", file=calls)
            part, = form.iter_parts()
            assert part.get_param("name", header="Content-Disposition") == "file"
            assert part.get_filename() == "result.txt"
            uploaded_attachment.write_bytes(part.get_payload(decode=True))
            return self.reply({"markdown": f"[result.txt]({reply_attachment})"}, 201)
        payload = json.loads(raw)
        if self.path == "/chat/completions" and payload.get("model") == "deepseek-flash":
            if self.headers.get("Authorization") != "Bearer fixture-decision-key":
                return self.reply({}, 401)
            return self.task_decision(payload)
        if urlsplit(self.path).path == "/v1/messages" and Path("/fixture/claude").is_file():
            return self.claude_message(payload, raw)
        if self.path == "/api/v4/mcp":
            authorization = self.headers.get("Authorization")
            if authorization not in ("Bearer " + mcp_token, "Bearer " + mcp_token_next, "Bearer " + mcp_token_dry_run):
                return self.reply({}, 401)
            dry_run = authorization == "Bearer " + mcp_token_dry_run
            if "id" not in payload:
                self.send_response(202)
                self.end_headers()
                return
            method = payload["method"]
            if method == "initialize":
                reply_client = payload["params"]["clientInfo"]["name"] == "REAL Agent"
                if reply_client and Path("/var/lib/ra-fixture/mcp-reject-init").exists():
                    try:
                        Path("/var/lib/ra-fixture/mcp-control-init-rejected").touch(exist_ok=False)
                    except FileExistsError:
                        pass
                    else:
                        return self.reply({}, 503)
                elif not reply_client and Path("/var/lib/ra-fixture/mcp-read-unavailable").exists():
                    Path("/var/lib/ra-fixture/mcp-read-rejected").touch()
                    return self.reply({}, 401)
                result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                          "serverInfo": {"name": "fixture", "version": "1"}}
            elif method == "tools/list":
                fields = {"get_pipeline": {"pipeline_id": {"type": "integer"}},
                          "get_job": {"job_id": {"type": "integer"}, "include": {"type": "array", "items": {"type": "string"}}},
                          "get_merge_request": {"project_id": {"type": "string"},
                                                "merge_request_iid": {"type": "integer"},
                                                "include": {"type": "array", "items": {"type": "string"}},
                                                "notes_after": {"type": "string"}},
                          "list_work_items": {key: {"type": "string"} for key in ("project_id", "search")},
                          "save_work_item": {key: {"type": "string"} for key in ("project_id", "type_name", "title")},
                          "save_note": {"body": {"type": "string"}}}
                if dry_run:
                    fields = {name: schema for name, schema in fields.items() if not name.startswith("save_")}
                result = {"tools": [{"name": name, "inputSchema": {
                    "type": "object", "properties": {"id": {"type": "string"}, **properties},
                }} for name, properties in fields.items()]}
            elif method == "tools/call":
                name, args = (payload["params"][key] for key in ("name", "arguments"))
                if dry_run and name.startswith("save_"):
                    return self.reply({}, 403)
                if name == "get_pipeline":
                    if not dry_run and Path("/var/lib/ra-fixture/mcp-token-rotated").exists() and authorization != "Bearer " + mcp_token_next:
                        return self.reply({}, 401)
                    if args != {"id": "lab/fixture", "pipeline_id": 10248}:
                        return self.reply({}, 400)
                    if dry_run:
                        Path("/var/lib/ra-fixture/mcp-dry-run-read").touch()
                    result = {"content": [{"type": "text", "text": "fixture project 496 pipeline 10248 success"}]}
                elif name == "get_job":
                    if args != {"id": "lab/fixture", "job_id": 90729, "include": ["log"]}:
                        return self.reply({}, 400)
                    result = {"content": [{"type": "text", "text": error}]}
                elif name == "get_merge_request":
                    cursor = args.pop("notes_after", None)
                    if args != {"project_id": "496", "merge_request_iid": 2, "include": ["notes"]} or cursor not in (None, "next"):
                        return self.reply({}, 400)
                    thread = "a" * 37 + ("121" if cursor else "099")
                    nodes = [{"body": review_comment if cursor else "Unrelated comment",
                              "discussion": {"id": f"gid://gitlab/Discussion/{thread}"}}]
                    data = {"notes": {"nodes": nodes, "pageInfo": {"hasNextPage": cursor is None, "endCursor": "next"}}}
                    result = {"content": [{"type": "text", "text": json.dumps(data)}], "structuredContent": data}
                elif name == "get_user" and args == {"me": True}:
                    result = {"isError": False, "structuredContent": {"id": 111, "username": "real-agent"}}
                elif name == "save_work_item":
                    title = args.get("title")
                    if title not in (issue_title, lost_issue_title, unconfirmed_issue_title) or args != {
                            "project_id": "496", "type_name": "issue", "title": title}:
                        return self.reply({}, 400)
                    with lock, work_item_calls.open("a") as usage:
                        iid = 913 + len(work_items)
                        item_url = f"https://{self.headers['Host']}/lab/fixture/-/work_items/{iid}"
                        work_items.append({"title": title, "webUrl": item_url})
                        print(name, title, file=usage)
                    if title != issue_title:
                        self.close_connection = True
                        self.connection.shutdown(socket.SHUT_RDWR)
                        return
                    result = {"content": [{"type": "text", "text": f"fixture work item {iid} created"}], "isError": False}
                elif name == "list_work_items":
                    title = args.get("search")
                    if title not in (lost_issue_title, unconfirmed_issue_title) or args != {
                            "project_id": "496", "search": title}:
                        return self.reply({}, 400)
                    with lock, work_item_calls.open("a") as usage:
                        matches = [item for item in work_items if item["title"] == title]
                        print(name, title, file=usage)
                    if title == unconfirmed_issue_title:
                        result = {"isError": True, "content": [{"type": "text", "text": "Fixture lookup unavailable"}]}
                    else:
                        result = {"isError": False, "content": [{"type": "text", "text": json.dumps(matches)}]}
                elif name == "save_note":
                    if Path("/var/lib/ra-fixture/mcp-token-rotated").exists() and authorization != "Bearer " + mcp_token_next:
                        return self.reply({}, 401)
                    gid = args["discussion_id"]
                    if args.get("project_id") != "496" or not gid.startswith("gid://gitlab/Discussion/"):
                        return self.reply({}, 400)
                    thread = gid.removeprefix("gid://gitlab/Discussion/")
                    body = args["body"]
                    if re.search(r"^[^\S\n]*/\w", body, re.MULTILINE | re.ASCII):
                        result = {"isError": True, "content": [{"type": "text", "text":
                            "Validation error: Quick actions (commands starting with /) are not allowed in note body"}]}
                        return self.reply({"jsonrpc": "2.0", "id": payload["id"], "result": result})
                    if "<!-- real-agent:note-104 -->" in body:
                        parallel_reply_started.set()
                        time.sleep(.3)  # Allow the probe to sample the overlapping reply Worker.
                    with lock:
                        notes = replies.setdefault((args["merge_request_iid"], thread), [])
                        note_id = 1000 + sum(map(len, replies.values()))
                        notes.append({"id": note_id, "body": body, "transport": "mcp",
                                      "author": {"id": 111, "username": "real-agent"}})
                    if "<!-- real-agent:note-118 -->" in body:
                        return self.reply({}, 503)
                    result = {"isError": False, "structuredContent": {"errors": [], "note": {
                        "id": f"gid://gitlab/DiscussionNote/{note_id}", "discussion": {"id": gid},
                    }}}
                else:
                    return self.reply({}, 405)
            else:
                return self.reply({}, 405)
            return self.reply({"jsonrpc": "2.0", "id": payload["id"], "result": result})
        if "/discussions/" in self.path and self.path.endswith("/notes"):
            object_path, discussion_path = self.path.split("/discussions/", 1)
            thread = discussion_path.removesuffix("/notes")
            iid = int(object_path.rsplit("/", 1)[1])
            key = ("issue", iid, thread) if "/issues/" in object_path else (iid, thread)
            with lock:
                notes = replies.setdefault(key, [])
                note = {"id": 1000 + sum(map(len, replies.values())), "body": payload["body"],
                        "author": {"id": 111, "username": "real-agent"}}
                notes.append(note)
            return self.reply(note, 201)
        if not self.path.endswith("/chat/completions"):
            return self.reply({}, 404)
        if mcp_token.encode() in raw:
            return self.reply({"error": "MCP credential in provider request"}, 400)
        legacy = Path("/var/lib/ra-fixture/legacy-transport").exists()
        candidate_key = "fixture-rotated-key" if Path("/var/lib/ra-fixture/key-rotated").exists() else "fixture-direct-key"
        key = "fixture-model" if legacy else candidate_key
        if self.headers.get("Authorization") != "Bearer " + key or payload.get("model") != "fixture":
            return self.reply({}, 403)
        messages = payload.get("messages", [])
        # A resumed OpenCode session also contains tool calls from earlier comments.
        # Only an observation made after the current assignment may satisfy the fixture.
        last_user = max((i for i, row in enumerate(messages) if row.get("role") == "user"), default=0)
        messages = messages[last_user:]
        evidence = any(row.get("role") == "tool" and error in row.get("content", "") for row in messages)
        goal = messages[0].get("content", "") if messages and messages[0].get("role") == "user" else ""
        context = {}
        history = []
        role = None
        issue = None
        if isinstance(goal, str) and goal.startswith("{"):
            prompt = json.loads(goal)
            role = prompt.get("role")
            goal = prompt["user_request"] if role else prompt["current_goal"]
            context = prompt.get("gitlab_context", {})
            history = prompt.get("previous_notes", [])
            issue = prompt.get("issue_context")
        goal = str(goal)
        build = "ACCEPT_COMPILE" in goal
        expected = "29" if "ACCEPT_COMPILE_29" in goal else "17"
        built = any("REAL_RESULT=" + expected in str(row.get("content")) and "100% tests passed" in str(row.get("content"))
                    for row in messages if row.get("role") == "tool")
        has_tool = any(item["function"]["name"] == "bash" for item in payload.get("tools", []))
        parallel = re.search(r"NETWORK_PARALLEL_(104|105)", goal)
        if (parallel or "ACCEPT_MCP_PARALLEL" in goal) and has_tool and not any(row.get("role") == "tool" for row in messages):
            parallel_workers.wait()
            if parallel and parallel[1] == "105" and Path("/var/lib/ra-fixture/mcp-token-rotated").exists():
                assert parallel_reply_started.wait(25), "The other MR never reached its reply Worker"
        delta = {"role": "assistant"}
        reason = "stop"
        publish = "ACCEPT_PUBLICATION" in goal
        proposed = any("pending_publication_proposal" in str(row.get("content")) for row in messages
                       if row.get("role") == "tool")
        keep = "ACCEPT_KEEP" in goal
        write = "Create an issue titled " + issue_title in goal
        lost_title = next((title for title in (lost_issue_title, unconfirmed_issue_title) if title in goal), None)
        review = re.search(r"REVIEW_PAIR_(128|129)", goal)
        if role and review and any(t["function"]["name"] == "read" for t in payload.get("tools", [])):
            observations = [row.get("content") for row in messages if row.get("role") == "tool"]
            if not observations:
                reason = "tool_calls"
                delta["tool_calls"] = [{"index": 0, "id": "read-review-manifest", "type": "function",
                    "function": {"name": "read", "arguments": json.dumps({"filePath": "manifest.json"})}}]
            else:
                assert "review.txt" in str(observations[-1]), observations
                if role in ("correctness", "tests"):
                    # All four native reviewers must have read their pinned manifests concurrently.
                    with review_ready:
                        review_readers.add((int(review[1]), role))
                        review_ready.notify_all()
                        assert review_ready.wait_for(lambda: len(review_readers) == 4, timeout=35), review_readers
                assert role in ("correctness", "tests", "adjudicator"), role
                field = "decisions" if role == "adjudicator" else "findings"
                delta["content"] = json.dumps({field: [], "limitations": []})
        elif "ACCEPT_ISSUE_DISCUSSION" in goal:
            assert not has_tool, payload.get("tools")
            assert issue["issue"]["title"] == "Fixture Issue"
            related, = issue["related_merge_requests"]
            assert related == {"reference": "!2"}, related
            delta["content"] = "Original Issue discussion verified with !2"
        elif "ACCEPT_ISSUE_WRITE" in goal:
            assert issue["issue"]["title"] == "Fixture Issue"
            assert not payload.get("tools"), payload.get("tools")
            delta["content"] = "无法修改 GitLab 内容"
        elif "ACCEPT_COMMAND_REPLY" in goal:
            delta["content"] = "Run the fixture command:\n\n```sh\n/workspace/bin/check --version\n```"
        elif "ACCEPT_CLAUDE_RETURN" in goal and has_tool:
            assert [item["note_id"] for item in history] == [1509, 1510], history
            assert "Claude Worker verified" in history[-1]["response"], history
            delta["content"] = "OpenCode preserved Claude discussion"
        elif "Read the attached input and return it" in goal and has_tool:
            assert input_attachment in goal and context["project_id"] == "496"
            observations = [row["content"] for row in messages if row.get("role") == "tool"]
            link = f"[result.txt]({reply_attachment})"
            if observations and link in observations[-1]:
                delta["content"] = link
            elif len(observations) < 4:
                if len(observations) == 3:
                    assert attachment_bytes.decode().strip() in observations[-1], observations
                    src = re.search(r"/tmp/ra-attachment-\w+/input\.txt", observations[1]).group()
                    command = (f'source="{src}"; result="$(dirname "$source")/result.txt" && '
                               '{ cat "$source"; printf "verified\\n"; } > "$result" && '
                               'ra-attachment upload 496 "$result"')
                    name, args = "bash", {"command": command, "description": "Return the attachment"}
                elif len(observations) == 2:
                    src = re.search(r"/tmp/ra-attachment-\w+/input\.txt", observations[-1]).group()
                    name, args = "read", {"filePath": src}
                elif observations:
                    assert "ra-attachment download" in observations[-1], observations
                    name, args = "bash", {"command": f"ra-attachment download 496 '{input_attachment}'",
                                          "description": "Download the attachment"}
                else:
                    name, args = "skill", {"name": "gitlab-attachments"}
                reason = "tool_calls"
                delta["tool_calls"] = [{"index": 0, "id": f"fixture-attachment-{len(observations)}",
                                        "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]
            else:
                delta["content"] = "Fixture attachment transfer failed"
        elif "ACCEPT_REVIEW_THREAD" in goal and has_tool:
            assert context == {"project_id": "496", "merge_request_iid": 2,
                               "discussion_id": "a" * 37 + "121", "note_id": 121}, context
            last = next((row["content"] for row in reversed(messages) if row.get("role") == "tool"), "")
            thread_gid = "gid://gitlab/Discussion/" + context["discussion_id"]
            if thread_gid in last and review_comment in last:
                delta["content"] = review_comment
            else:
                args = {"project_id": context["project_id"], "merge_request_iid": context["merge_request_iid"],
                        "include": ["notes"]}
                if last:
                    assert "Unrelated comment" in last and '"endCursor": "next"' in last, last
                    args["notes_after"] = "next"
                reason = "tool_calls"
                delta["tool_calls"] = [{"index": 0, "id": f"fixture-review-{len(messages)}", "type": "function",
                                        "function": {"name": "gitlab_get_merge_request", "arguments": json.dumps(args)}}]
        elif "ACCEPT_MCP_DRY_RUN" in goal and has_tool:
            names = {tool["function"]["name"] for tool in payload["tools"]}
            observations = [row["content"] for row in messages if row.get("role") == "tool"]
            assert "gitlab_get_pipeline" in names and not any(name.startswith("gitlab_save_") for name in names), names
            if len(observations) >= 2:
                assert "fixture legacy header masked" in observations[-1], observations
                delta["content"] = "Fixture GitLab dry-run credentials verified"
            else:
                if observations:
                    assert "fixture project 496 pipeline 10248 success" in observations[-1], observations
                    name, args = "bash", {
                        "command": 'test -c "$CREDENTIALS_DIRECTORY/gitlab-api-header" && printf "fixture legacy header masked"',
                        "description": "Verify the live HTTP credential is masked",
                    }
                else:
                    name, args = "gitlab_get_pipeline", {"id": "lab/fixture", "pipeline_id": 10248}
                reason = "tool_calls"
                delta["tool_calls"] = [{"index": 0, "id": f"fixture-mcp-dry-run-{len(observations)}", "type": "function",
                                        "function": {"name": name, "arguments": json.dumps(args)}}]
        elif ("ACCEPT_MCP" in goal or write) and has_tool:
            names = {tool["function"]["name"] for tool in payload["tools"]}
            observations = [row["content"] for row in messages if row.get("role") == "tool"]
            readback = lost_title and len(observations) == 1
            if write:
                if readback:
                    name, args = "list_work_items", {"project_id": "496", "search": lost_title}
                else:
                    name, args = "save_work_item", {"project_id": "496", "type_name": "issue",
                                                   "title": lost_title or issue_title}
            elif "ACCEPT_MCP_JOB" in goal:
                name, args = "get_job", {"id": "lab/fixture", "job_id": 90729, "include": ["log"]}
            else:
                name, args = "get_pipeline", {"id": "lab/fixture", "pipeline_id": 10248}
            instructions = "\n".join(str(row.get("content", "")) for row in payload["messages"] if row.get("role") == "system")
            if readback and not all(rule in instructions for rule in (
                    "first use a read-only GitLab MCP tool to verify the target",
                    "report it as unconfirmed and do not repeat the write")):
                delta["content"] = "Missing shared GitLab write recovery instructions"
            elif not {f"gitlab_{name}", "gitlab_save_note", "gitlab_save_work_item"} <= names:
                delta["content"] = "Unexpected MCP tool set"
            elif observations and not readback:
                if lost_title:
                    link = re.search(r'https://[^"\s]+/work_items/\d+', observations[-1])
                    delta["content"] = f"Confirmed work item {link[0]}" if link else "fixture work item creation not confirmed"
                else:
                    delta["content"] = observations[-1]
            else:
                reason = "tool_calls"
                delta["tool_calls"] = [{"index": 0, "id": f"fixture-mcp-{len(observations)}", "type": "function", "function": {
                    "name": f"gitlab_{name}", "arguments": json.dumps(args)}}]
        elif "ACCEPT_REVOKED_MCP" in goal and any(
                tool["function"]["name"].startswith("gitlab_") for tool in payload.get("tools", [])):
            delta["content"] = "MCP tools were exposed after the credential was rejected"
        elif keep and any(row.get("role") == "tool" for row in messages):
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
            delta["content"] = "Verified CI trace: " + error + (f" ({parallel[1]})" if parallel else "")
        elif has_tool:
            reason = "tool_calls"
            # Exercise the transport belonging to the installed revision, including rollback.
            transport = "--unix-socket /tmp/gitlab-https.sock " if legacy else ""
            command = ("curl -qfsS " + transport +
                       '--cacert "$CREDENTIALS_DIRECTORY/gitlab-ca-bundle" '
                       '--header "@$CREDENTIALS_DIRECTORY/gitlab-api-header" '
                       '"${RA_GITLAB_BASE_URL:?}/api/v4/projects/496/jobs/90729/trace"')
            if parallel:
                host = urlsplit(os.environ["GITLAB_URL"]).hostname
                command = f"getent -s dns ahostsv4 {host} >/dev/null && " + command
            if keep:
                command = ("ra-compute run /bin/sh -ec 'mkdir -p /build/run; echo 29 > /build/run/tally.csv; "
                           "echo cache > /build/CMakeCache.txt' && ra-compute keep run/tally.csv")
            elif publish:
                command = ("printf published > publication.txt && ra-publish -m 'Publish selected fixture' "
                           "--file publication.txt")
            elif "ACCEPT_INTERRUPTED_BUILD" in goal:
                command = ("ra-compute run /bin/sh -ec 'cmake -S /workspace -B /build/cmake && "
                           "cmake --build /build/cmake && /build/cmake/check > /build/interrupted-result && sleep 120'")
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

    def claude_message(self, payload, raw):
        from claude_provider import message_stream, text_block, tool_block

        key = "fixture-claude-key"
        authorized = self.headers.get("x-api-key") == key or self.headers.get("Authorization") == "Bearer " + key
        if not authorized or key.encode() in raw or mcp_token.encode() in raw or payload.get("model") != "claude-sonnet-4-6":
            auth_error = {"type": "authentication_error", "message": "Invalid Claude fixture request"}
            return self.reply({"type": "error", "error": auth_error}, 403)
        messages = payload.get("messages", [])
        parts = [part for message in messages for part in message.get("content", []) if isinstance(part, dict)]
        used = {part["name"] for part in parts if part["type"] == "tool_use"}
        observed = json.dumps([part for part in parts if part["type"] == "tool_result"])
        tools = {tool["name"] for tool in payload.get("tools", [])}
        source = "/workspace/README.md"
        result = "Claude VM source verified"
        compute = Path("/fixture/compute").is_dir()
        mcp = '"mcp_enabled" = true' in Path("/fixture/candidate.toml").read_text()
        conversation = json.dumps(messages)
        if "ACCEPT_CLAUDE_WORKER" not in conversation:
            block = text_block("Claude fixture expects the Worker acceptance goal")
        elif "Verified CI trace: " + error not in conversation:
            block = text_block("Claude fixture could not verify OpenCode discussion history")
        elif "Read" not in used:
            block = tool_block("Read", {"file_path": source})
        elif "synthetic source" not in observed:
            block = text_block("Claude fixture could not verify the source read")
        elif "Edit" not in used:
            block = tool_block("Edit", {"file_path": source, "old_string": "synthetic source", "new_string": result})
        elif compute and "Bash" not in used:
            block = tool_block("Bash", {
                "command": "ra-compute run /bin/sh -ec 'cat /workspace/README.md > /build/claude-result; cat /build/claude-result'",
                "description": "Verify the edited fixture in shared compute",
            })
        elif compute and result not in observed:
            block = text_block("Claude fixture did not observe the shared compute result")
        elif mcp and "mcp__gitlab__get_pipeline" not in used:
            if "mcp__gitlab__get_pipeline" not in tools:
                block = text_block("Claude fixture did not receive the GitLab MCP read tool")
            else:
                block = tool_block("mcp__gitlab__get_pipeline", {"id": "lab/fixture", "pipeline_id": 10248})
        elif mcp and "fixture project 496 pipeline 10248 success" not in observed:
            block = text_block("Claude fixture did not observe the GitLab MCP result")
        else:
            if mcp:
                Path("/var/lib/ra-fixture/claude-mcp-observed").touch()
            block = text_block("Claude Worker verified")
        message = {
            "id": f"msg_fixture_claude_{len(used)}", "type": "message", "role": "assistant",
            "model": payload["model"], "content": [block], "stop_sequence": None,
            "stop_reason": "tool_use" if block["type"] == "tool_use" else "end_turn",
            "usage": {"input_tokens": 17, "output_tokens": 11},
        }
        if payload.get("stream"):
            return self.reply(message_stream(message), content="text/event-stream")
        return self.reply(message)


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
