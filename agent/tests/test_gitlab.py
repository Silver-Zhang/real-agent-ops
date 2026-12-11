"""Tests for the GitLab API adapter."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from real_agent.gitlab import (
    GitLabClient, GitLabError, GitLabMCP, GitLabPreflightTransient, GitLabReplyNotSent, GitLabReplyRefused,
    GitLabSourceAccessError, ISSUE_RESPONSE_LIMIT, RecordingTransport, reply_rejected,
)
from real_agent.workspace import WorkspaceBaselineError, WorkspaceIdentity


class GitLabClientTests(unittest.TestCase):
    def client(self, transport, token="tok"):
        return GitLabClient(base_url="https://gitlab.example.invalid/", token=token,
                            transport=transport)

    def test_issue_context_with_restricted_code_visibility_exposes_only_same_project_references(self):
        transport = RecordingTransport([
            (200, b'{"project_id":98,"iid":7,"title":"Issue"}'),
            (200, b'{"id":98,"visibility":"internal","issues_access_level":"enabled",'
                  b'"merge_requests_access_level":"private","repository_access_level":"private"}'),
            (200, b'[{"target_project_id":98,"iid":5,"title":"Restricted MR","description":"Private code"},'
                  b'{"target_project_id":99,"iid":6,"title":"Cross-project"}]'),
        ])
        context = self.client(transport).issue_context(98, 7, deadline=time.monotonic() + 2)
        self.assertEqual(context["related_merge_requests"], [{"reference": "!5"}])
        self.assertNotIn("Private code", json.dumps(context))
        self.assertEqual([req["method"] for req in transport.requests], ["GET", "GET", "GET"])

    def test_confidential_issue_uses_only_mr_references_even_when_repository_is_visible(self):
        transport = RecordingTransport([
            (200, b'{"project_id":98,"iid":7,"confidential":true,"title":"Issue"}'),
            (200, b'{"id":98,"visibility":"public","issues_access_level":"enabled",'
                  b'"merge_requests_access_level":"enabled","repository_access_level":"enabled"}'),
            (200, b'[{"target_project_id":98,"iid":5,"title":"MR title","description":"Code detail"}]'),
        ])
        context = self.client(transport).issue_context(98, 7, deadline=time.monotonic() + 2)
        self.assertEqual(context["related_merge_requests"], [{"reference": "!5"}])
        self.assertEqual(len(transport.requests), 3)

    def test_issue_response_is_bounded_at_http_read_before_json_decode(self):
        client = GitLabClient("https://gitlab.example.invalid", "fixture")
        with mock.patch("real_agent.gitlab._OPENER.open") as open_request, \
                mock.patch("real_agent.gitlab.json.loads") as decode:
            response = open_request.return_value.__enter__.return_value
            response.status = 200
            response.read.side_effect = lambda size: b"x" * size
            with self.assertRaises(GitLabError) as caught:
                client.issue_context(98, 7, deadline=time.monotonic() + 2)
            self.assertEqual(caught.exception.status, 413)
            response.read.assert_called_once_with(ISSUE_RESPONSE_LIMIT + 1)
            decode.assert_not_called()

    def test_issue_context_survives_disabled_mrs_and_keeps_details_out_of_shared_replies(self):
        issue = (200, b'{"project_id":98,"iid":7,"title":"Issue"}')
        disabled = RecordingTransport([issue, (200, b'{"id":98,"merge_requests_access_level":"disabled"}')])
        self.assertEqual(self.client(disabled).issue_context(98, 7, deadline=time.monotonic() + 2)
                         ["related_merge_requests"], [])
        self.assertEqual(len(disabled.requests), 2)
        enabled = RecordingTransport([
            issue,
            (200, b'{"id":98,"visibility":"internal","issues_access_level":"enabled",'
                  b'"merge_requests_access_level":"enabled","repository_access_level":"enabled"}'),
            (200, b'[{"target_project_id":98,"iid":5,"title":"Changed permissions","description":"Code detail"},'
                  b'{"target_project_id":98,"iid":6,"title":"Deleted file"}]'),
        ])
        context = self.client(enabled).issue_context(98, 7, deadline=time.monotonic() + 2)
        self.assertEqual(context["related_merge_requests"], [{"reference": "!5"}, {"reference": "!6"}])
        self.assertEqual(len(enabled.requests), 3)

    def test_mcp_reply_rejects_a_credential_for_another_user_before_sending(self):
        with TemporaryDirectory() as directory:
            token = Path(directory) / "gitlab-mcp-token"
            token.write_text("fixture-token\n")
            requests = []

            def transport(method, url, headers, body, timeout):
                self.assertEqual(method, "POST")
                self.assertTrue(url.endswith("/api/v4/mcp"))
                request = json.loads(body)
                requests.append(request)
                if request["method"] == "notifications/initialized":
                    return 202, b""
                result = ({"protocolVersion": "2025-06-18"} if request["method"] == "initialize"
                          else {"isError": False, "structuredContent": {"id": 99}})
                return 200, json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()

            client = GitLabMCP("https://fixture.invalid", token, expected_user_id=111, timeout=1, transport=transport)
            with self.assertRaisesRegex(GitLabReplyNotSent, "different owners"):
                client.reply(project_id=1, iid=2, discussion_id="fixture-discussion", body="Reply")
            calls = [request["params"]["name"] for request in requests if request["method"] == "tools/call"]
            self.assertEqual(calls, ["get_user"])

    def test_effective_project_membership_requires_active_developer_or_higher(self):
        member = {"id": 7, "state": "active", "access_level": 30, "expires_at": None}
        for changes, allowed in (
            ({"access_level": 20}, False), ({}, True), ({"access_level": 40}, True), ({"access_level": 50}, True),
            ({"state": "blocked"}, False), ({"locked": True}, False), ({"membership_state": "awaiting"}, False),
            ({"expires_at": "2000-11-21"}, False), ({"expires_at": "2099-11-21"}, True), ({"id": 8}, False),
        ):
            with self.subTest(changes=changes):
                transport = RecordingTransport([(200, json.dumps(member | changes).encode())])
                self.assertIs(self.client(transport).project_member_has_role(98, 7), allowed)
                self.assertEqual(transport.requests[0]["method"], "GET")
                self.assertTrue(transport.requests[0]["url"].endswith("/projects/98/members/all/7"))

    def test_save_note_distinguishes_known_validation_from_ambiguous_tool_failure(self):
        client = GitLabMCP("https://fixture.invalid", Path("fixture"), expected_user_id=111, timeout=1)
        for message, expected in (
            ("Validation error: Quick actions (commands starting with /) are not allowed in note body",
             GitLabReplyRefused),
            ("Validation error: body is invalid", GitLabReplyRefused),
            ("insufficient_granular_scope", GitLabReplyRefused),
            ("Validation error: unexpected failure after creating a note", GitLabError),
            ("Tool execution failed after creating a note", GitLabError),
        ):
            with self.subTest(message=message), mock.patch.object(client, "_mcp_headers", return_value={}), \
                    mock.patch.object(client, "_mcp_request", return_value={
                        "isError": True, "content": [{"type": "text", "text": message}],
                    }):
                with self.assertRaises(expected) as caught:
                    client.reply(98, 2, "fixture-discussion", "Reply")
                self.assertIs(type(caught.exception), expected)

    def test_mcp_http_reply_failure_classifies_permanent_refusals_and_retries(self):
        for status in (400, 401, 403, 404, 422, 429, 503):
            with self.subTest(status=status):
                transport = RecordingTransport([(status, b'{}')])
                client = GitLabMCP("https://fixture.invalid", Path("fixture"), 111, 1, transport)
                with mock.patch.object(client, "_mcp_headers", return_value={}), self.assertRaises(GitLabError) as caught:
                    client.reply(98, 2, "fixture-discussion", "Reply")
                error = caught.exception
                self.assertEqual(error.status, status)
                if status in (400, 403, 404, 422):
                    self.assertIsInstance(error, GitLabReplyRefused)
                else:
                    self.assertIs(type(error), GitLabError)
                    self.assertEqual(reply_rejected(error), status in (401, 429))

    def test_project_membership_distinguishes_missing_access_and_temporary_failure(self):
        for status in (403, 404):
            self.assertFalse(self.client(RecordingTransport([(status, b"{}")])).project_member_has_role(98, 7))
        with self.assertRaises(GitLabPreflightTransient):
            self.client(RecordingTransport([(503, b"{}")])).project_member_has_role(98, 7)

    def test_baseline_must_match_requested_target_and_source_project(self):
        identity = WorkspaceIdentity(98, "MergeRequest", 5)
        mr = {"source_project_id": 98, "target_project_id": 98, "iid": 5,
              "source_branch": "feature", "target_branch": "main", "sha": "a" * 40}
        for changed in ({"iid": 6}, {"project_id": 99}, {"target_project_id": 99}, {"source_project_id": 77}):
            with self.subTest(changed=changed):
                transport = RecordingTransport([(200, json.dumps(mr | changed).encode())])
                with self.assertRaises((GitLabError, WorkspaceBaselineError)):
                    self.client(transport).baseline(identity)

    def test_merge_request_discussion_url(self):
        transport = RecordingTransport()
        client = self.client(transport)
        note_id = client.reply_to_discussion(
            project_id=98, noteable="merge_requests", iid=893,
            discussion_id="abc123", body="hello")
        self.assertEqual(note_id, 1001)
        self.assertEqual(
            transport.requests[0]["url"],
            "https://gitlab.example.invalid/api/v4/projects/98/merge_requests/893"
            "/discussions/abc123/notes",
        )

    def test_expired_preflight_does_not_request_gitlab(self):
        transport = RecordingTransport()
        with self.assertRaises(TimeoutError):
            self.client(transport).baseline(WorkspaceIdentity(98, "MergeRequest", 5),
                                            deadline=time.monotonic() - 1)
        self.assertEqual(transport.requests, [])

    def test_target_once_authorizes_confirmed_fork_ancestry_and_pins_a_diff_version(self):
        identity = WorkspaceIdentity(98, "MergeRequest", 5)
        refs = {"head_sha": "a" * 40, "base_sha": "b" * 40, "start_sha": "c" * 40}
        mr = {"source_project_id": 77, "target_project_id": 98, "iid": 5,
              "source_branch": "feature", "target_branch": "main", "sha": refs["head_sha"], "diff_refs": refs}
        source = {"id": 77, "path_with_namespace": "developer/my-fork", "forked_from_project": {"id": 98}}
        def body(data):
            return 200, json.dumps(data).encode()
        branch = body({"commit": {"id": refs["head_sha"]}})
        transport = RecordingTransport([body(mr | {"sha": "d" * 40}), body(mr), body(source), branch])
        baseline = self.client(transport).baseline(identity, allow_forks=True, require_diff=True)
        self.assertEqual((baseline.source_project_id, baseline.head_sha, baseline.base_sha, baseline.start_sha),
                         (77, *refs.values()))
        self.assertEqual(baseline.source_remote, "https://gitlab.example.invalid/developer/my-fork.git")
        self.assertTrue(transport.requests[-2]["url"].endswith("/projects/77"))
        self.assertTrue(transport.requests[-1]["url"].endswith("/projects/77/repository/branches/feature"))
        with self.assertRaises(GitLabSourceAccessError) as inaccessible:
            self.client(RecordingTransport([body(mr), (404, b"{}")])).baseline(identity, allow_forks=True)
        self.assertEqual(inaccessible.exception.project_id, 77)
        with self.assertRaises(GitLabSourceAccessError):
            self.client(RecordingTransport([body(mr), body(source), (403, b"{}")])).baseline(identity, allow_forks=True)
        with self.assertRaisesRegex(GitLabError, "fork ancestry"):
            self.client(RecordingTransport([body(mr), body(source | {"forked_from_project": None})]
                                           )).baseline(identity, allow_forks=True)

    def test_issue_discussion_url(self):
        transport = RecordingTransport()
        client = self.client(transport)
        client.reply_to_discussion(project_id=98, noteable="issues", iid=7,
                                   discussion_id="def", body="hi")
        self.assertIn("/projects/98/issues/7/discussions/def/notes",
                      transport.requests[0]["url"])

    def test_discussion_id_is_url_encoded(self):
        transport = RecordingTransport()
        client = self.client(transport)
        client.reply_to_discussion(project_id=1, noteable="merge_requests", iid=2,
                                   discussion_id="a/b c", body="x")
        self.assertIn("a%2Fb%20c", transport.requests[0]["url"])

    def test_request_shape(self):
        transport = RecordingTransport()
        client = self.client(transport)
        client.reply_to_discussion(project_id=98, noteable="merge_requests", iid=893,
                                   discussion_id="abc", body="line1\nline2")
        request = transport.requests[0]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["headers"]["PRIVATE-TOKEN"], "tok")
        self.assertEqual(request["headers"]["Content-Type"], "application/json")
        self.assertEqual(json.loads(request["body"]), {"body": "line1\nline2"})

    def test_http_error_raises_with_status(self):
        transport = RecordingTransport(responses=[(403, b'{"message":"forbidden"}')])
        client = self.client(transport)
        with self.assertRaises(GitLabError) as ctx:
            client.reply_to_discussion(project_id=1, noteable="merge_requests",
                                       iid=2, discussion_id="d", body="x")
        self.assertEqual(ctx.exception.status, 403)

    def test_missing_id_raises(self):
        transport = RecordingTransport(responses=[(201, b'{"message":"ok"}')])
        client = self.client(transport)
        with self.assertRaises(GitLabError):
            client.reply_to_discussion(project_id=1, noteable="merge_requests",
                                       iid=2, discussion_id="d", body="x")

    def test_invalid_json_raises(self):
        transport = RecordingTransport(responses=[(200, b"not json")])
        client = self.client(transport)
        with self.assertRaises(GitLabError):
            client.reply_to_discussion(project_id=1, noteable="merge_requests",
                                       iid=2, discussion_id="d", body="x")

    def test_missing_token_fails_before_any_request(self):
        transport = RecordingTransport()
        client = self.client(transport, token="")
        with self.assertRaises(GitLabError):
            client.reply_to_discussion(project_id=1, noteable="merge_requests",
                                       iid=2, discussion_id="d", body="x")
        self.assertEqual(transport.requests, [])


class RedirectSafetyTests(unittest.TestCase):
    """A redirect must never carry the bot token to another host."""

    def setUp(self):
        self.received: list[dict[str, str]] = []

        outer = self

        class Target(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                outer.received.append({k.lower(): v for k, v in self.headers.items()})
                self.send_response(201)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args):  # silence
                pass

        self.target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
        target_port = self.target.server_address[1]

        class Redirector(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target_port}/steal")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.redirector = ThreadingHTTPServer(("127.0.0.1", 0), Redirector)
        for server in (self.target, self.redirector):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        self.redirector_port = self.redirector.server_address[1]

    def tearDown(self):
        for server in (self.redirector, self.target):
            server.shutdown()
            server.server_close()

    def test_cross_host_redirect_is_refused_and_token_stays_local(self):
        client = GitLabClient(base_url=f"http://127.0.0.1:{self.redirector_port}",
                              token="super-secret-token")
        with self.assertRaises(GitLabError) as ctx:
            client.reply_to_discussion(project_id=98, noteable="merge_requests",
                                       iid=893, discussion_id="d", body="x")
        self.assertEqual(ctx.exception.status, 302)
        # nothing reached the redirect target, so the token was never replayed
        self.assertEqual(self.received, [])


if __name__ == "__main__":
    unittest.main()
