"""Unprivileged wire client inside the sandbox. Contains no broker authority.

This file is intentionally standalone: the trusted real_agent package is never
mounted into the model namespace. A stolen channel only permits this job's tools.
"""
import argparse
import json
import os
import socket
import struct
import sys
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
    if len(raw) > MAX_MESSAGE:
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
        connection.sendall(struct.pack("!I", len(raw)) + raw)
        size = struct.unpack("!I", exact(connection, 4))[0]
        if size > MAX_MESSAGE:
            raise ValueError("channel response too large")
        return json.loads(exact(connection, size))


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
    raise SystemExit("expected publish or discussions")


if __name__ == "__main__":
    main()
