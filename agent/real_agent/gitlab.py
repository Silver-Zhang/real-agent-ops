"""GitLab API adapter for task context and discussion delivery.

The transport is injectable so tests can check metadata and discussion
requests without a network or a real token.
"""

from __future__ import annotations

from datetime import datetime, timezone
from itertools import islice
import json
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol
from uuid import uuid4

# (method, url, headers, body, timeout) -> (status, raw_body)
Transport = Callable[[str, str, Mapping[str, str], bytes, float], tuple[int, bytes]]
DEVELOPER_ACCESS = 30  # GitLab API access_level for a Developer.
DISCUSSIONS_PER_PAGE = 10
COMMENT_PART_CHARS = 2048
COMMENT_PARTS_PER_PAGE = 4
MCP_PROTOCOL_VERSION = "2025-06-18"


def _discussion_comments(notes):
    for note in notes:
        if (note.get("system") or note.get("internal") or note.get("confidential")
                or type(note.get("id")) is not int or not isinstance(note.get("body"), str)):
            continue
        comment = {
            "note_id": note["id"],
            "author": (note.get("author") or {}).get("username"),
            "body": re.sub(r"\n\n<!-- real-agent:note-\d+ -->\s*\Z", "", note["body"]),
        }
        if isinstance(note.get("position"), dict):
            comment["position"] = {key: note["position"][key] for key in
                                   ("old_path", "old_line", "new_path", "new_line") if key in note["position"]}
        yield comment


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse to follow redirects.

    The default handler builds a new request for whatever URL the response
    names and copies the original headers into it - including ``PRIVATE-TOKEN``.
    A redirect from a compromised GitLab, a mistyped reverse proxy or an active
    attacker on the path would therefore hand the bot token to another host.
    Returning ``None`` makes urllib raise ``HTTPError`` instead, which the
    transport reports as a normal non-2xx status.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirectHandler)


class GitLabError(RuntimeError):
    """A GitLab call failed. ``status`` is None for transport-level failures."""

    def __init__(self, message: str, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


class GitLabSourceAccessError(GitLabError):
    def __init__(self, project_id, status=None):
        super().__init__("GitLab source repository is not readable", status=status)
        self.project_id = project_id


class GitLabPreflightTransient(GitLabError):
    """A read-only preflight may succeed on retry."""


class GitLabReplyNotSent(GitLabError):
    """MCP initialization failed before a reply request was sent."""


def reply_rejected(error):
    return isinstance(error, GitLabReplyNotSent) or (
        isinstance(error, GitLabError) and error.status in (400, 401, 403, 404, 422, 429))


class GitLabAssignmentDenied(GitLabError):
    """The triggering user does not have the required access."""


def urllib_transport(method: str, url: str, headers: Mapping[str, str],
                     body: bytes, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body if body else None,
                                     headers=dict(headers), method=method)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        raise GitLabPreflightTransient("GitLab connection unavailable") from None


@dataclass
class GitLabClient:
    """Read GitLab context and reply inside an existing discussion."""

    base_url: str
    token: str
    timeout: float = 30.0
    transport: Transport = urllib_transport

    def project_member_has_role(self, project_id, user_id, *, minimum=DEVELOPER_ACCESS, deadline=None):
        if not self.token:
            raise GitLabError("GitLab project membership credential is not configured")
        timeout = self.timeout if deadline is None else min(self.timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("GitLab membership check deadline reached")
        url = f"{self.base_url.rstrip('/')}/api/v4/projects/{project_id}/members/all/{user_id}"
        status, raw = self.transport("GET", url, {"PRIVATE-TOKEN": self.token}, b"", timeout)
        if status in (403, 404):
            return False
        if status in (429, 500, 502, 503, 504):
            raise GitLabPreflightTransient("GitLab project membership temporarily unavailable", status=status)
        if status != 200:
            raise GitLabError("GitLab project membership check failed", status=status)
        try:
            member = json.loads(raw)
            expires = member.get("expires_at")
            expires = datetime.fromisoformat(expires).date() if expires else None
        except (ValueError, TypeError, AttributeError):
            raise GitLabError("GitLab membership response is invalid") from None
        access = member.get("access_level")
        return (member.get("id") == user_id and member.get("state") == "active"
                and not member.get("locked", False)
                and member.get("membership_state", "active") == "active"
                and type(access) is int and access >= minimum
                and (expires is None or expires > datetime.now(timezone.utc).date()))

    def merge_request_state(self, project_id, iid):
        if not self.token:
            raise GitLabError("GitLab metadata credential is not configured")
        url = f"{self.base_url.rstrip('/')}/api/v4/projects/{project_id}/merge_requests/{iid}"
        status, raw = self.transport("GET", url, {"PRIVATE-TOKEN": self.token}, b"", self.timeout)
        if status != 200:
            raise GitLabError("GitLab MR state unavailable", status=status)
        data = json.loads(raw)
        if data.get("target_project_id") != project_id or data.get("iid") != iid:
            raise GitLabError("GitLab merge request identity mismatch")
        return data["state"]

    def baseline(self, identity, *, allow_forks=False, require_diff=False, use_target_mr_ref=False, deadline=None):
        """Trusted control-side metadata. Never forward this client's token."""
        from .workspace import MergeRequestBaseline
        def get(path):
            if not self.token:
                raise GitLabError("GitLab metadata credential is not configured")
            timeout = self.timeout if deadline is None else min(self.timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError("GitLab preflight deadline reached")
            status, raw = self.transport("GET", self.base_url.rstrip("/") + "/api/v4" + path,
                                         {"PRIVATE-TOKEN": self.token, "User-Agent": "real-agent/1.0"}, b"", timeout)
            if status in (429, 500, 502, 503, 504):
                raise GitLabPreflightTransient("GitLab metadata temporarily unavailable", status=status)
            if not 200 <= status < 300:
                raise GitLabError("GitLab metadata request failed", status=status)
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise GitLabError("GitLab metadata is not an object")
            return data
        prefix = f"/projects/{identity.project_id}"
        if identity.noteable_type == "MergeRequest":
            for _ in range(2):
                data = get(prefix + f"/merge_requests/{identity.iid}")
                if (data.get("target_project_id") != identity.project_id or data.get("iid") != identity.iid
                        or data.get("project_id", identity.project_id) != identity.project_id):
                    raise GitLabError("GitLab merge request identity mismatch")
                refs = data.get("diff_refs") or {}
                head = refs.get("head_sha")
                pinned = head and refs.get("base_sha") and refs.get("start_sha")
                if pinned and data.get("sha") in (None, head):
                    break
                if not require_diff and not refs and data.get("sha"):
                    break
            else:
                raise GitLabPreflightTransient("GitLab MR diff references not ready")
            source = data["source_project_id"]
            if type(source) is not int or source <= 0:
                raise GitLabError("GitLab MR source project no longer exists")
            path = remote = ""
            if source != identity.project_id:
                if not allow_forks or not pinned:
                    raise GitLabError("cross-fork source is not authorized for this target")
                if not use_target_mr_ref:
                    path, remote = self._fork_source(get, source, identity.project_id)
                    branch = urllib.parse.quote(data["source_branch"], safe="")
                    try:
                        visible = get(f"/projects/{source}/repository/branches/{branch}")
                    except GitLabError as exc:
                        if exc.status in (401, 403, 404):
                            raise GitLabSourceAccessError(source, exc.status) from None
                        raise
                    if visible.get("commit", {}).get("id") != head:
                        raise GitLabError("GitLab fork branch advanced after the MR diff was pinned")
            return MergeRequestBaseline(project_id=identity.project_id, iid=identity.iid,
                                        source_project_id=source, source_branch=data["source_branch"],
                                        head_sha=head or data["sha"],
                                        target_branch=data.get("target_branch", ""),
                                        base_sha=refs.get("base_sha") or "", start_sha=refs.get("start_sha") or "",
                                        source_path=path, source_remote=remote,
                                        use_target_mr_ref=use_target_mr_ref and source != identity.project_id)
        # Issues explicitly use API-confirmed project default branch and tip;
        # this is never a guessed fallback for an MR.
        branch = get(prefix)["default_branch"]
        data = get(prefix + "/repository/branches/" + urllib.parse.quote(branch, safe=""))
        return MergeRequestBaseline(project_id=identity.project_id, iid=identity.iid,
                                    source_project_id=identity.project_id, source_branch=branch, head_sha=data["commit"]["id"])

    def _fork_source(self, get, source, target):
        """Authorize a GitLab-attested descendant of the configured target."""
        current, seen = source, set()
        path = None
        for _ in range(16):
            if type(current) is not int or current <= 0 or current in seen:
                break
            seen.add(current)
            try:
                data = get(f"/projects/{current}")
            except GitLabError as exc:
                if exc.status in (401, 403, 404):
                    raise GitLabSourceAccessError(current, exc.status) from None
                raise
            if data.get("id") != current:
                raise GitLabError("GitLab fork project identity mismatch")
            if current == source:
                path = data.get("path_with_namespace")
            parent = data.get("forked_from_project") or {}
            current = parent.get("id")
            if current == target:
                if (not isinstance(path, str) or len(path) > 512
                        or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)+", path, re.ASCII)
                        or any(part in (".", "..") for part in path.split("/"))):
                    raise GitLabError("invalid GitLab source repository path")
                origin = urllib.parse.urlsplit(self.base_url)
                if (origin.scheme != "https" or not origin.hostname or origin.username
                        or origin.password or origin.query or origin.fragment):
                    raise GitLabError("cross-fork requires a trusted HTTPS GitLab origin")
                return path, self.base_url.rstrip("/") + "/" + path + ".git"
        raise GitLabError("source is outside the authorized target fork ancestry")

    def _url(self, project_id: int, noteable: str, iid: int,
             discussion_id: str) -> str:
        quoted = urllib.parse.quote(discussion_id, safe="")
        return (
            f"{self.base_url.rstrip('/')}/api/v4/projects/{project_id}"
            f"/{noteable}/{iid}/discussions/{quoted}/notes"
        )

    def _read_discussions(self, url, timeout):
        if not self.token:
            raise GitLabError("no GitLab token configured")
        headers = {"PRIVATE-TOKEN": self.token, "User-Agent": "real-agent/1.0"}
        status, raw = self.transport("GET", url, headers, b"",
                                     self.timeout if timeout is None else min(self.timeout, timeout))
        if status != 200:
            raise GitLabError("discussion unavailable", status=status)
        return json.loads(raw)

    def discussion(self, task, *, timeout=None, discussion_id=None):
        selected = task.discussion_id if discussion_id is None else discussion_id
        url = self._url(task.project_id, task.api_noteable, task.noteable_iid, selected)
        discussion = self._read_discussions(url.removesuffix("/notes"), timeout)
        if discussion["id"] != selected or not isinstance(discussion["notes"], list):
            raise GitLabError("discussion identity unconfirmed")
        return discussion["notes"]

    def mr_discussion_page(self, task, *, view, page=1, discussion_id=None, timeout):
        if task.api_noteable != "merge_requests" or type(page) is not int or page < 1:
            raise ValueError("invalid MR discussion request")
        if view == "list" and discussion_id is None:
            url = (f"{self.base_url.rstrip('/')}/api/v4/projects/{task.project_id}/merge_requests/"
                   f"{task.noteable_iid}/discussions?page={page}&per_page={DISCUSSIONS_PER_PAGE}")
            discussions = self._read_discussions(url, timeout)
            if not isinstance(discussions, list):
                raise GitLabError("MR discussions unavailable")
            items = []
            for entry in discussions:
                first = next(_discussion_comments(entry["notes"]), None)
                if first:
                    items.append({"discussion_id": entry["id"], "first_comment": first | {
                        "body": first["body"][:512], "truncated": len(first["body"]) > 512}})
            return {"discussions": items, "next_page": page + 1 if len(discussions) == DISCUSSIONS_PER_PAGE else None}
        if view != "show" or (discussion_id is not None and
                              (not isinstance(discussion_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", discussion_id))):
            raise ValueError("invalid MR discussion view")
        selected = task.discussion_id if discussion_id is None else discussion_id
        notes = _discussion_comments(self.discussion(task, timeout=timeout, discussion_id=selected))
        parts = (note | {"body": note["body"][offset:offset + COMMENT_PART_CHARS], "offset": offset}
                 for note in notes for offset in range(0, len(note["body"]) or 1, COMMENT_PART_CHARS))
        start = (page - 1) * COMMENT_PARTS_PER_PAGE
        items = list(islice(parts, start, start + COMMENT_PARTS_PER_PAGE + 1))
        return {"discussion_id": selected, "comments": items[:COMMENT_PARTS_PER_PAGE],
                "next_page": page + 1 if len(items) > COMMENT_PARTS_PER_PAGE else None}

    def token_user_id(self) -> int:
        if not self.token:
            raise GitLabError("no GitLab token configured")
        headers = {"PRIVATE-TOKEN": self.token, "User-Agent": "real-agent/1.0"}
        url = self.base_url.rstrip("/") + "/api/v4/user"
        status, raw = self.transport("GET", url, headers, b"", self.timeout)
        if status != 200:
            raise GitLabError("delivery confirmation unavailable", status=status)
        try:
            uid = json.loads(raw)["id"]
        except (ValueError, TypeError, KeyError):
            raise GitLabError("bot identity unconfirmed") from None
        if type(uid) is not int or uid <= 0:
            raise GitLabError("bot identity unconfirmed")
        return uid

    def confirmed_reply(self, task, outgoing: str) -> int | None:
        """Find this token owner's exact note in the original discussion."""
        uid = self.token_user_id()
        found = [note["id"] for note in self.discussion(task)
                 if note.get("author", {}).get("id") == uid and note.get("body") == outgoing]
        if len(found) > 1 or any(type(note) is not int or note <= task.note_id for note in found):
            raise GitLabError("ambiguous discussion receipts")
        return found[0] if found else None

    def reply_to_discussion(self, *, project_id: int, noteable: str, iid: int,
                            discussion_id: str, body: str) -> int:
        """Post ``body`` as a reply inside ``discussion_id``; return the note id.

        The discussion endpoint is used on purpose: posting a plain note to the
        merge request would create a new thread and violate R9.
        """
        if not self.token:
            raise GitLabError("no GitLab token configured")
        url = self._url(project_id, noteable, iid, discussion_id)
        payload = json.dumps({"body": body}).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "PRIVATE-TOKEN": self.token,
            "User-Agent": "real-agent/1.0",
        }
        status, raw = self.transport("POST", url, headers, payload, self.timeout)
        text = raw.decode("utf-8", "replace")
        if status < 200 or status >= 300:
            raise GitLabError(f"POST {url} returned {status}", status=status, body=text[:500])
        try:
            data: Any = json.loads(text) if text else {}
        except json.JSONDecodeError as exc:
            raise GitLabError("response was not JSON", status=status, body=text[:500]) from exc
        note_id = data.get("id") if isinstance(data, dict) else None
        if type(note_id) is not int or note_id <= 0:
            raise GitLabError("response did not contain a note id", status=status,
                              body=text[:500])
        return note_id


@dataclass
class GitLabMCP:
    """The official GitLab MCP endpoint used by the reply Worker."""

    base_url: str
    token_file: Path
    expected_user_id: int
    timeout: float
    transport: Transport = urllib_transport
    def _mcp_request(self, headers, method, params):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if method != "notifications/initialized":
            message["id"] = uuid4().hex
        status, raw = self.transport("POST", self.base_url.rstrip("/") + "/api/v4/mcp", headers,
                                     json.dumps(message).encode(), self.timeout)
        if not 200 <= status < 300:
            raise GitLabError("GitLab MCP request failed", status=status)
        if "id" not in message and status == 202:
            return {}
        try:
            response = json.loads(raw)
            if (response["jsonrpc"] == "2.0" and response["id"] == message["id"]
                    and isinstance(response["result"], dict)):
                return response["result"]
        except (ValueError, TypeError, KeyError):
            pass
        raise GitLabError("GitLab MCP response did not confirm the request")

    def _mcp_tool(self, headers, name, arguments):
        result = self._mcp_request(headers, "tools/call", {"name": name, "arguments": arguments})
        data = result.get("structuredContent")
        if result.get("isError") is not False or not isinstance(data, dict):
            raise GitLabError("GitLab MCP tool did not confirm success")
        return data

    def _mcp_headers(self):
        if not self.base_url.startswith("https://"):
            raise GitLabError("GitLab MCP requires HTTPS")
        try:
            token = self.token_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise GitLabError("GitLab MCP credential is unreadable") from None
        if not token or any(ch.isspace() for ch in token):
            raise GitLabError("GitLab MCP credential is invalid")
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "User-Agent": "real-agent/1.0",
                   "MCP-Protocol-Version": MCP_PROTOCOL_VERSION}
        init = self._mcp_request(headers, "initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "REAL Agent", "version": "1.0"},
        })
        if init.get("protocolVersion") != MCP_PROTOCOL_VERSION:
            raise GitLabError("GitLab MCP protocol version mismatch")
        self._mcp_request(headers, "notifications/initialized", {})
        user = self._mcp_tool(headers, "get_user", {"me": True})
        if type(user.get("id")) is not int or user["id"] != self.expected_user_id:
            raise GitLabError("GitLab MCP and REST credentials have different owners")
        return headers

    def reply(self, project_id, iid, discussion_id, body):
        try:
            headers = self._mcp_headers()
        except GitLabError as exc:
            raise GitLabReplyNotSent(str(exc), status=exc.status) from exc
        discussion_gid = "gid://gitlab/Discussion/" + discussion_id
        data = self._mcp_tool(headers, "save_note", {
            "project_id": str(project_id), "merge_request_iid": iid,
            "discussion_id": discussion_gid, "body": body,
        })
        try:
            note = data["note"]
            note_id = re.fullmatch(r"gid://gitlab/(?:Note|DiscussionNote|DiffNote|LegacyDiffNote)/([1-9][0-9]*)",
                                   note["id"])
            if not data["errors"] and note_id and note["discussion"]["id"] == discussion_gid:
                return int(note_id[1])
        except (TypeError, KeyError):
            pass
        raise GitLabError("GitLab MCP reply did not contain a receipt for the original discussion")


class RecordingTransport:
    """Test double: records requests and replays scripted responses."""

    def __init__(self, responses: list[tuple[int, bytes]] | None = None):
        self.requests: list[dict[str, Any]] = []
        self._responses = list(responses or [])

    def __call__(self, method: str, url: str, headers: Mapping[str, str],
                 body: bytes, timeout: float) -> tuple[int, bytes]:
        self.requests.append({"method": method, "url": url,
                              "headers": dict(headers), "body": body})
        if self._responses:
            return self._responses.pop(0)
        return 201, json.dumps({"id": 1000 + len(self.requests)}).encode()
