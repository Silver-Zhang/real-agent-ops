"""Deliver one prepared MR reply from the Worker RootFS."""

from functools import cached_property
import json
import os
from pathlib import Path
import socket
import struct
import sys

from .gitlab import GitLabError, GitLabMCP, GitLabReplyNotSent, GitLabReplyRefused, reply_rejected


def peer_uid(connection):
    return struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]


class WorkerReply:
    """Control hands the recorded reply to a socket-activated Worker."""

    def __init__(self, path, gitlab):
        self.path, self.gitlab = path, gitlab

    @cached_property
    def expected_user_id(self):
        return self.gitlab.token_user_id()

    def send(self, task, body):
        return self._request(task, {"discussion_id": task.discussion_id, "body": body})

    def send_diff_note(self, task, body, head_sha, anchor):
        return self._request(task, {"operation": "create_diff_note", "body": body,
                             "head_sha": head_sha, "anchor": anchor})

    def _request(self, task, payload):
        try:
            request = {"project_id": task.project_id, "iid": task.noteable_iid,
                       "expected_user_id": self.expected_user_id, **payload}
        except GitLabError as exc:
            raise GitLabReplyNotSent(str(exc)) from exc

        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(5)
            try:
                connection.connect(self.path)
                if peer_uid(connection) != 0:
                    raise GitLabReplyNotSent("unexpected reply socket owner")
            except OSError:
                raise GitLabReplyNotSent("reply Worker unavailable") from None
            connection.settimeout(self.gitlab.timeout * 4 + 10)
            connection.sendall(json.dumps(request).encode() + b"\n")
            with connection.makefile("rb") as stream:
                result = json.loads(stream.readline(1024))
        if payload.get("operation") == "create_diff_note" and result.get("submitted") is True:
            return result.get("discussion_id")  # A lookup hint, never a delivery receipt.
        if type(result.get("reply_id")) is int and result["reply_id"] > 0:
            return result["reply_id"]
        if isinstance(result.get("refused"), str):
            raise GitLabReplyRefused(result["refused"])
        if result.get("rejected") is True:
            raise GitLabReplyNotSent("reply Worker reported a rejection before delivery")
        raise GitLabError("reply Worker did not confirm delivery")


def main():
    with socket.socket(fileno=sys.stdin.fileno()) as connection:
        if peer_uid(connection) != int(os.environ["RA_CONTROL_UID"]):
            return
        connection.settimeout(15)
        with connection.makefile("rb") as stream:
            request = json.loads(stream.readline(8 * 1024 * 1024))
        client = GitLabMCP(os.environ["RA_GITLAB_BASE_URL"],
                          Path(os.environ["CREDENTIALS_DIRECTORY"]) / "gitlab-mcp-token",
                          request.pop("expected_user_id"), float(os.environ["RA_GITLAB_HTTP_TIMEOUT"]))
        try:
            if request.pop("operation", "reply") == "create_diff_note":
                discussion_id = client.create_diff_note(**request)
                result = {"submitted": True, "discussion_id": discussion_id}
            else:
                note_id = client.reply(**request)
                print(f"GitLab MCP save_note returned reply {note_id}", file=sys.stderr)
                result = {"reply_id": note_id}
        except GitLabError as exc:
            print(f"GitLab MCP reply failed (status={exc.status}): {exc}", file=sys.stderr)
            result = ({"refused": str(exc)} if isinstance(exc, GitLabReplyRefused)
                      else {"rejected": reply_rejected(exc)})
        connection.sendall(json.dumps(result).encode() + b"\n")


if __name__ == "__main__":
    main()
