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
        try:
            request = {"project_id": task.project_id, "iid": task.noteable_iid,
                       "discussion_id": task.discussion_id, "body": body,
                       "expected_user_id": self.expected_user_id}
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
            note_id = client.reply(**request)
        except GitLabError as exc:
            print(f"GitLab MCP reply failed (status={exc.status}): {exc}", file=sys.stderr)
            result = ({"refused": str(exc)} if isinstance(exc, GitLabReplyRefused)
                      else {"rejected": reply_rejected(exc)})
        else:
            print(f"GitLab MCP save_note returned reply {note_id}", file=sys.stderr)
            result = {"reply_id": note_id}
        connection.sendall(json.dumps(result).encode() + b"\n")


if __name__ == "__main__":
    main()
