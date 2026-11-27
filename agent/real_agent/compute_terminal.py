"""Worker's terminal client. It has no Docker or Runtime management authority."""
import argparse
import base64
import json
import os
import secrets
import select
import sys
import termios
import time
import tty

from real_agent.sandbox_client import call


class ComputeUnavailable(ValueError):
    """A model-facing diagnostic from the trusted task channel."""


def request(action, **data):
    result = call({"kind": "compute", "action": action, **data})
    if "error" in result:
        raise ComputeUnavailable(result["error"])
    return result


def drain(session, interactive, offset=0):
    cursors = {"stdout": offset, "stderr": 0}
    with_terminal = interactive and sys.stdin.isatty()
    stdin = sys.stdin.fileno()
    terminal = termios.tcgetattr(stdin) if with_terminal else None
    try:
        if with_terminal:
            tty.setraw(stdin)
            size = os.get_terminal_size(stdin)
            request("resize", session=session, rows=size.lines, cols=size.columns)
        print("session " + session + (" (Ctrl-] detaches)" if interactive else ""), file=sys.stderr, flush=True)
        truncated = False
        while True:
            active = False
            delivered = False
            code = None
            for stream, output in (("stdout", sys.stdout.buffer), ("stderr", sys.stderr.buffer)):
                page = request("read", session=session, stream=stream, offset=cursors[stream])
                if page["failed"]:
                    raise ValueError("terminal evidence unavailable")
                raw = base64.b64decode(page["data"])
                output.write(raw)
                output.flush()
                cursors[stream] = page["offset"]
                delivered |= bool(raw)
                active |= page["active"]
                code = page["exit_code"]
                truncated |= page["truncated"]
            if not active and not delivered:
                if truncated:
                    print("Some command output was truncated.", file=sys.stderr)
                return code if code is not None else 1
            if interactive and select.select([stdin], [], [], 0.1)[0]:
                raw = os.read(stdin, 4096)
                if not raw or b"\x1d" in raw:
                    print("detached at offset " + str(cursors["stdout"]), file=sys.stderr)
                    return 0
                while raw:
                    written = request("write", session=session, data=base64.b64encode(raw).decode())["written"]
                    if written <= 0:
                        raise ValueError("terminal input not accepted")
                    raw = raw[written:]
            elif not interactive:
                time.sleep(0.1)
    finally:
        if terminal is not None:
            termios.tcsetattr(stdin, termios.TCSADRAIN, terminal)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    keep = commands.add_parser("keep", help="finish compute and save selected /build files as one result batch")
    keep.add_argument("files", nargs="+", help="relative regular file paths under /build")
    commands.add_parser("info", help="show the compute image, limits and available dependency support")
    commands.add_parser("prepare", help="prepare the pinned dependency files without opening a container")
    commands.add_parser("sources", help="list this project's approved software sources")
    fetch = commands.add_parser("fetch", help="make an HTTPS artifact available read-only inside compute")
    fetch.add_argument("url")
    fetch.add_argument("--sha256", help="verify and reuse an exact artifact")
    shell = commands.add_parser("shell")
    shell.add_argument("--session", default=None)
    run = commands.add_parser("run")
    for opening in (run, shell):
        options = opening.add_mutually_exclusive_group()
        options.add_argument("--plain", action="store_true", help="start without preparing dependencies (default)")
        options.add_argument("--with-dependencies", action="store_true", help="prepare and mount pinned dependencies")
    run.add_argument("--tty", action="store_true", help="allocate a PTY for this command")
    run.add_argument("--detach", action="store_true", help="start the command and return its session ID")
    run.add_argument("argv", nargs=argparse.REMAINDER)
    attach = commands.add_parser("attach")
    attach.add_argument("session")
    attach.add_argument("--offset", type=int, default=0)
    attach.add_argument("--no-input", action="store_true", help="wait for output and exit status without sending input")
    args = parser.parse_args()
    if args.command == "keep":
        print("\n".join(request("keep", files=args.files)["paths"]))
        return 0
    if args.command == "sources":
        print("\n".join(request("sources")["sources"]))
        return 0
    if args.command in ("info", "prepare"):
        print(json.dumps(request(args.command), ensure_ascii=False, indent=2))
        return 0
    if args.command == "fetch":
        result = call({"kind": "compute", "action": "fetch", "url": args.url, "sha256": args.sha256})
        if "error" in result:
            raise SystemExit(result["error"])
        print(result["path"])
        print("sha256 " + result["sha256"], file=sys.stderr)
        return 0
    if args.command == "list":
        print(json.dumps(request("sessions")["sessions"], indent=2))
        return 0
    if args.command == "attach":
        return drain(args.session, not args.no_input, args.offset)
    session = getattr(args, "session", None) or secrets.token_hex(8)
    view = {"with_dependencies": True} if args.with_dependencies else {}
    if args.command == "shell":
        request("open", session=session, tty=True, **view)
    else:
        request("open", session=session, tty=args.tty, argv=args.argv, **view)
        if args.detach:
            print(session)
            return 0
    return drain(session, args.command == "shell")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ComputeUnavailable as exc:
        raise SystemExit(str(exc)) from None
    except (ValueError, OSError):
        raise SystemExit("compute terminal operation unavailable; inspect task evidence") from None
