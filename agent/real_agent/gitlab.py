"""GitLab API adapter for task context and discussion delivery.

The transport is injectable so tests can check metadata and discussion
requests without a network or a real token.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Protocol
from uuid import uuid4

# (method, url, headers, body, timeout) -> (status, raw_body)
Transport = Callable[[str, str, Mapping[str, str], bytes, float], tuple[int, bytes]]
DEVELOPER_ACCESS = 30  # GitLab API access_level for a Developer.
MCP_PROTOCOL_VERSION = "2025-06-18"
MCP_NOTE_MAX_LENGTH = 1024 * 1024
ISSUE_RESPONSE_LIMIT = 2 * 1024 * 1024
# GitLab 19.5.8 rejects quick actions in save_note before invoking the mutation.
QUICK_ACTION = re.compile(r"^[^\S\n]*/\w", re.MULTILINE | re.ASCII)
QUICK_ACTION_ERROR = "Validation error: Quick actions (commands starting with /) are not allowed in note body"
MCP_REPLY_REFUSALS = {
    QUICK_ACTION_ERROR: "GitLab MCP rejected the reply because it contains a quick action",
    "Validation error: body is invalid": "GitLab MCP rejected the reply body",
    "insufficient_granular_scope": "GitLab MCP credential lacks reply permission",
}


def public_issue_repository(project):
    return project.get("visibility") == "public" and all(project.get(key) == "enabled" for key in
        ("issues_access_level", "repository_access_level", "merge_requests_access_level"))


def literal_quick_actions(body):
    """Quote the entire Markdown block so nested fences cannot reactivate a GitLab command."""
    if QUICK_ACTION.search(body):
        return "\n".join(f"> {line}" if line else ">" for line in body.split("\n"))
    return body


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


class GitLabReviewPositionError(GitLabError):
    """A published review marker belongs to a different diff position."""


class GitLabReplyNotSent(GitLabError):
    """MCP initialization failed before a reply request was sent."""


class GitLabReplyRefused(GitLabError):
    """A definitive GitLab rejection that repeating the reply won't resolve."""


def reply_rejected(error):
    return isinstance(error, GitLabReplyNotSent) or (
        isinstance(error, GitLabError) and error.status in (400, 401, 403, 404, 422, 429))


class GitLabAssignmentDenied(GitLabError):
    """The triggering user does not have the required access."""


class GitLabIssueAssignmentDenied(GitLabAssignmentDenied):
    """The project's current configuration excludes Issue tasks."""


def urllib_transport(method: str, url: str, headers: Mapping[str, str],
                     body: bytes, timeout: float, *, max_response_bytes=None) -> tuple[int, bytes]:
    def read(response):
        if max_response_bytes is None:
            return response.read()
        raw = response.read(max_response_bytes + 1)
        if len(raw) > max_response_bytes:
            raise GitLabError("GitLab response exceeds the Issue context limit", status=413)
        return raw

    request = urllib.request.Request(url, data=body if body else None,
                                     headers=dict(headers), method=method)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, read(response)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, read(exc)
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        raise GitLabPreflightTransient("GitLab connection unavailable") from None


def member_has_role(member, user_id, minimum):
    expires = member.get("expires_at")
    expires = datetime.fromisoformat(expires).date() if expires else None
    access = member.get("access_level")
    return (member.get("id") == user_id and member.get("state") == "active"
            and not member.get("locked", False)
            and member.get("membership_state", "active") == "active"
            and type(access) is int and access >= minimum
            and (expires is None or expires > datetime.now(timezone.utc).date()))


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
        status, raw = self.metadata_request("GET", url, {"PRIVATE-TOKEN": self.token}, b"", timeout)
        if status in (403, 404):
            return False
        if status in (429, 500, 502, 503, 504):
            raise GitLabPreflightTransient("GitLab project membership temporarily unavailable", status=status)
        if status != 200:
            raise GitLabError("GitLab project membership check failed", status=status)
        try:
            return member_has_role(json.loads(raw), user_id, minimum)
        except (ValueError, TypeError, AttributeError):
            raise GitLabError("GitLab membership response is invalid") from None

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

    def baseline(self, identity, *, allow_forks=False, require_diff=False, use_target_mr_ref=False,
                 require_current_head=False, deadline=None):
        """Trusted control-side metadata. Never forward this client's token."""
        from .workspace import MergeRequestBaseline
        def get(path):
            if not self.token:
                raise GitLabError("GitLab metadata credential is not configured")
            timeout = self.timeout if deadline is None else min(self.timeout, deadline - time.monotonic())
            if timeout <= 0:
                raise TimeoutError("GitLab preflight deadline reached")
            status, raw = self.metadata_request("GET", self.base_url.rstrip("/") + "/api/v4" + path,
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
                current = data.get("sha")
                if pinned and (current == head or current is None and not require_current_head):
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
                                        use_target_mr_ref=use_target_mr_ref and source != identity.project_id,
                                        closed=data.get("state") in ("closed", "merged"))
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

    def discussion(self, task, *, timeout=None):
        if not self.token:
            raise GitLabError("no GitLab token configured")
        url = self._url(task.project_id, task.api_noteable, task.noteable_iid,
                        task.discussion_id).removesuffix("/notes")
        headers = {"PRIVATE-TOKEN": self.token, "User-Agent": "real-agent/1.0"}
        status, raw = self.transport("GET", url, headers, b"",
                                     self.timeout if timeout is None else min(self.timeout, timeout))
        if status != 200:
            raise GitLabError("discussion unavailable", status=status)
        discussion = json.loads(raw)
        if discussion["id"] != task.discussion_id or not isinstance(discussion["notes"], list):
            raise GitLabError("discussion identity unconfirmed")
        return discussion["notes"]

    def metadata_request(self, *args):
        if self.transport is urllib_transport:
            return urllib_transport(*args, max_response_bytes=ISSUE_RESPONSE_LIMIT)
        status, raw = self.transport(*args)
        if len(raw) > ISSUE_RESPONSE_LIMIT:
            raise GitLabError("GitLab response exceeds the Issue context limit", status=413)
        return status, raw

    def _issue_get(self, project_id, path, expected, deadline):
        if not self.token:
            raise GitLabError("no GitLab token configured")
        timeout = self.timeout if deadline is None else min(self.timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError("Issue context lookup deadline reached")
        url = f"{self.base_url.rstrip('/')}/api/v4/projects/{project_id}{path}"
        args = ("GET", url, {"PRIVATE-TOKEN": self.token}, b"", timeout)
        status, raw = self.metadata_request(*args)
        if status != 200:
            raise GitLabError("Issue context unavailable", status=status)
        result = json.loads(raw)
        if not isinstance(result, expected):
            raise GitLabError("invalid Issue context response")
        return result

    def _read_issue(self, project_id, iid, deadline):
        issue = self._issue_get(project_id, f"/issues/{iid}", dict, deadline)
        if issue.get("project_id") != project_id or issue.get("iid") != iid:
            raise GitLabError("Issue identity mismatch")
        return issue

    def project_baseline(self, identity, project_path, *, deadline=None):
        from .workspace import MergeRequestBaseline

        project_id = identity.project_id
        info = self._issue_get(project_id, "", dict, deadline)
        branch = info.get("default_branch")
        if (info.get("id") != project_id or info.get("path_with_namespace") != project_path
                or info.get("repository_access_level") not in ("private", "enabled")
                or not isinstance(branch, str) or not branch):
            raise GitLabError("project default branch unavailable or not authorized")
        head = self._issue_get(project_id, "/repository/branches/" + urllib.parse.quote(branch, safe=""), dict, deadline)
        if head.get("name") != branch:
            raise GitLabError("project branch identity mismatch")
        return MergeRequestBaseline(project_id, identity.iid, project_id, branch, head["commit"]["id"], branch)

    def issue_state(self, project_id, iid):
        return self._read_issue(project_id, iid, None).get("state")

    def public_issue_source(self, pid, iid, source_project=None):
        """Only material already readable without membership can be posted to an ordinary Issue."""
        deadline = time.monotonic() + self.timeout
        issue = self._read_issue(pid, iid, deadline)
        project = self._issue_get(pid, "", dict, deadline)
        if source_project and source_project != pid:
            source = self._issue_get(source_project, "", dict, deadline)
            if (source.get("id") != source_project or source.get("visibility") != "public"
                    or source.get("repository_access_level") != "enabled"):
                return False
        return (issue.get("confidential") is False and project.get("id") == pid
                and public_issue_repository(project))

    def issue_context(self, project_id, iid, *, deadline):
        """Return bounded, same-project context for an Issue reply."""
        issue = self._read_issue(project_id, iid, deadline)
        context = {
            "issue": {"iid": iid, "title": str(issue.get("title") or "")[:512],
                      "description": str(issue.get("description") or "")[:6000],
                      "state": issue.get("state")},
            "related_merge_requests": [],
        }
        project = self._issue_get(project_id, "", dict, deadline)
        if project.get("id") != project_id:
            raise GitLabError("Issue project identity mismatch")
        if project.get("merge_requests_access_level") == "disabled":
            context["related_merge_request_details"] = "Merge requests are disabled for this project."
            return context
        try:
            links = self._issue_get(project_id, f"/issues/{iid}/related_merge_requests?per_page=8", list, deadline)
        except GitLabError as exc:
            if exc.status not in (403, 404, 413):
                raise
            context["related_merge_request_details"] = "GitLab did not provide the related merge requests."
            return context
        # Project feature settings do not establish repository access for every
        # reader of an Issue reply. Pass only references to same-project MRs.
        seen = set()
        for mr in links[:8]:
            if not isinstance(mr, dict) or mr.get("target_project_id") != project_id:
                continue
            number = mr.get("iid")
            if type(number) is not int or number <= 0 or number in seen:
                continue
            seen.add(number)
            context["related_merge_requests"].append({"reference": f"!{number}"})
        if seen:
            context["related_merge_request_details"] = "Only MR references are included due to visibility restrictions."
        if len(links) >= 8:
            context["related_merge_requests_may_be_truncated"] = True
        return context

    def token_user_id(self) -> int:
        if not self.token:
            raise GitLabError("no GitLab token configured")
        headers = {"PRIVATE-TOKEN": self.token, "User-Agent": "real-agent/1.0"}
        url = self.base_url.rstrip("/") + "/api/v4/user"
        status, raw = self.metadata_request("GET", url, headers, b"", self.timeout)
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

    def confirmed_diff_note(self, task, body, refs, anchor, *, uid, stop_event, discussion_id=None):
        """Read a returned discussion directly, or find a lost receipt by its marker."""
        marker = body.rsplit("\n", 1)[-1]
        expected = {"position_type": "text", "old_line": None, "new_line": None, **refs, **anchor}
        receipt = None

        def inspect(notes):
            nonlocal receipt
            for note in notes:
                if note.get("author", {}).get("id") != uid or marker not in (note.get("body") or ""):
                    continue
                pos = note.get("original_position") or note.get("position") or {}
                if (note.get("body") != body or note.get("type") != "DiffNote"
                        or any(pos.get(key) != value for key, value in expected.items())):
                    raise GitLabReviewPositionError("review note text or diff position differs")
                if receipt is not None or type(note["id"]) is not int or note["id"] <= task.note_id:
                    raise GitLabError("ambiguous review receipts")
                receipt = note["id"]

        if discussion_id and not stop_event.is_set():
            try:
                inspect(self.discussion(replace(task, discussion_id=discussion_id)))
            except GitLabError as exc:
                if exc.status != 404:
                    raise
            if receipt is not None:
                return receipt
        url = (f"{self.base_url.rstrip('/')}/api/v4/projects/{task.project_id}"
               f"/merge_requests/{task.noteable_iid}/discussions")
        headers = {"PRIVATE-TOKEN": self.token}
        seen = set()
        page = 1
        while True:
            if stop_event.is_set():
                raise GitLabPreflightTransient("review receipt lookup interrupted")
            status, raw = self.transport("GET", f"{url}?per_page=100&page={page}", headers, b"", self.timeout)
            if status != 200:
                raise GitLabError("review discussion lookup failed", status=status)
            discussions = json.loads(raw)
            if not isinstance(discussions, list):
                raise GitLabError("invalid review discussion page")
            for discussion in discussions:
                if discussion["id"] in seen:
                    raise GitLabError("unstable review discussion pagination")
                seen.add(discussion["id"])
                inspect(discussion["notes"])
            if len(discussions) < 100:
                return receipt
            page += 1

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
        if status in (400, 403, 404, 422):
            raise GitLabReplyRefused(f"GitLab MCP rejected the reply (HTTP {status})", status=status)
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
        if name in ("save_note", "save_merge_request_review") and result.get("isError") is True:
            # GitLab 19.5.8 omits its internal error reason on the wire. Match
            # only known pre-write errors and log fixed, credential-free text.
            for text, reason in MCP_REPLY_REFUSALS.items():
                if result.get("content") == [{"type": "text", "text": text}]:
                    raise GitLabReplyRefused(reason)
        data = result.get("structuredContent")
        if name == "save_merge_request_review" and result.get("isError") is False and data is None:
            return {}  # A text-only MCP success still requires position readback.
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

    def _delivery_headers(self):
        try:
            return self._mcp_headers()
        except GitLabReplyRefused:
            raise
        except GitLabError as exc:
            raise GitLabReplyNotSent(str(exc), status=exc.status) from exc

    def create_diff_note(self, project_id, iid, body, anchor):
        # GitLab derives the diff refs for create_diff_note. Control checks them
        # before calling the Worker and verifies the position on readback.
        if not isinstance(anchor, dict) or not {"old_path", "new_path"} <= anchor.keys() <= {
            "old_path", "new_path", "old_line", "new_line"
        } or not ({"old_line", "new_line"} & anchor.keys()):
            raise GitLabReplyRefused("review Worker received an invalid diff anchor")
        data = self._mcp_tool(self._delivery_headers(), "save_merge_request_review", {
            "method": "create_diff_note", "project_id": str(project_id), "merge_request_iid": iid,
            "body": body, **anchor,
        })
        gid = data.get("discussion_id")
        if isinstance(gid, str) and re.fullmatch(r"gid://gitlab/Discussion/[a-f0-9]{40}", gid):
            return gid.rsplit("/", 1)[1]
        return None

    def reply(self, project_id, iid, discussion_id, body):
        headers = self._delivery_headers()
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
