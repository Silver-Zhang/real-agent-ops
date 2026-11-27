"""UID-authenticated local transport for Control and the shared Runtime."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import grp
import logging
from logging.handlers import WatchedFileHandler
import json
import os
import signal
import socket
import socketserver
import stat
import struct
import threading
import time
from pathlib import Path

from .local_docker import ComputeLimits, DockerAdapter
from .local_runtime import LocalRuntime, RuntimeRejected
from .storage import StoragePolicy
from .deployment import SETTINGS, SITE, RUNTIME_UID, RUNTIME_GID, RUNTIME_ENVIRONMENTS, RUNTIME_SOCKET, WORKER_WORKSPACES, control_uid

MAX_FRAME = 57 * 1024 * 1024


def _read_exact(connection, count):
    output = bytearray()
    deadline = time.monotonic() + 15
    while len(output) < count:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeRejected("frame read deadline exceeded")
        connection.settimeout(remaining)
        chunk = connection.recv(min(count - len(output), 65536))
        if not chunk:
            raise RuntimeRejected("incomplete frame")
        output.extend(chunk)
    return bytes(output)


def receive(connection, max_frame=MAX_FRAME, *, allow_model_frame=False):
    count = struct.unpack("!I", _read_exact(connection, 4))[0]
    # A zero prefix cannot represent a JSON message. Use it to indicate
    # model traffic on an authenticated task socket.
    model_frame = allow_model_frame and count == 0
    if model_frame:
        count = struct.unpack("!I", _read_exact(connection, 4))[0]
    elif count > max_frame:
        raise RuntimeRejected("frame too large")
    value = json.loads(_read_exact(connection, count))
    if model_frame and (not isinstance(value, dict) or value.get("kind") != "provider"):
        raise RuntimeRejected("invalid model frame")
    return value


def send(connection, value, max_frame=MAX_FRAME):
    raw = json.dumps(value, allow_nan=False).encode()
    if max_frame is not None and len(raw) > max_frame:
        raise RuntimeRejected("frame too large")
    connection.settimeout(15)
    connection.sendall(struct.pack("!I", len(raw)) + raw)


class RuntimeClient:
    def __init__(self, path, *, expected_uid=RUNTIME_UID):
        self.path = str(path)
        self.expected_uid = expected_uid

    def call(self, operation, **payload):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            connection.connect(self.path)
            _, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != self.expected_uid:
                raise RuntimeRejected("unexpected Runtime peer UID")
            send(connection, {"op": operation, **payload})
            connection.settimeout(SITE["resources"]["runtime"]["rpc_timeout_seconds"])
            # receive() has a short transfer deadline; wait for the first byte
            # separately so a long job doesn't look like a partial frame.
            if not connection.recv(1, socket.MSG_PEEK):
                raise RuntimeRejected("Runtime disconnected")
            result = receive(connection)
            if "error" in result:
                raise RuntimeRejected(result["error"])
            return result["result"]

    def fence(self, run_id):
        return self.call("fence", run_id=run_id)


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            _, uid, _ = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid not in self.server.allowed_uids:
                raise RuntimeRejected("peer UID is not authorized")
            message = receive(self.request)
            runtime = self.server.runtime
            operation = message.pop("op")
            environments = getattr(runtime, "environments", None)
            if operation == "health" and environments is not None and not message:
                result = {"release": Path(__file__).resolve().parents[1].name}
            elif operation == "environment" and environments is not None:
                result = environments.call(**message)
            elif operation == "retention" and environments is not None:
                result = environments.retention(**message)
            elif operation == "cleanup" and hasattr(runtime, "run"):
                result = runtime.run(**message)
            elif operation in ("status", "fence") and hasattr(runtime, "fence"):
                # Control can still reconcile historical compute-runs.json after a restart.
                result = getattr(runtime, operation)(**message)
            else:
                raise RuntimeRejected("unknown operation")
            send(self.request, {"result": result})
        except Exception:
            # Untrusted request strings, archives and daemon diagnostics do not
            # enter the service log or cross into the model-facing channel.
            try:
                send(self.request, {"error": "Runtime rejected request or operation failed"})
            except (OSError, ValueError):
                pass


class RuntimeServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = False
    block_on_close = True

    def __init__(self, path, runtime, *, allowed_uids):
        self.socket_identity = None
        self.runtime = runtime
        self.allowed_uids = frozenset(allowed_uids)
        self.connections = threading.BoundedSemaphore(SITE["resources"]["runtime"]["max_connections"])
        path = Path(path)
        # Parent is provisioned by an administrator outside both 0700 homes.
        # It must be runtime-owned and not group-writable (setgid is allowed).
        parent = path.parent
        if any(p.is_symlink() for p in (parent, *parent.parents)):
            raise RuntimeRejected("socket parent contains a symlink")
        info = parent.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise RuntimeRejected("socket parent ownership or permissions unsafe")
        super().__init__(str(path), _Handler)
        try:
            os.chmod(path, 0o660)
        except Exception:
            self.server_close()
            raise

    def server_bind(self):
        super().server_bind()
        info = Path(self.server_address).lstat()
        self.socket_identity = (info.st_dev, info.st_ino)

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()

    def server_close(self):
        super().server_close()
        path = Path(self.server_address)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISSOCK(info.st_mode) and self.socket_identity == (info.st_dev, info.st_ino):
            path.unlink()


def prepare_control_endpoint(socket_path):
    """Change the inherited group after systemd has prepared RuntimeDirectory."""
    path = Path(socket_path)
    if path != Path(RUNTIME_SOCKET):
        raise RuntimeRejected("shared Control mode requires its dedicated RPC socket path")
    parent = path.parent
    info = parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022
            or any(part.is_symlink() for part in parent.parents)):
        raise RuntimeRejected("unsafe RuntimeDirectory")
    gid = grp.getgrnam(SETTINGS["RPC_GROUP"]).gr_gid
    if gid != int(SETTINGS["RPC_GID"]):
        raise RuntimeRejected("Runtime socket group does not match the deployment profile")
    os.chown(parent, -1, gid)
    os.chmod(parent, 0o2750)


def main():
    parser = argparse.ArgumentParser(description="REAL local compute Runtime (no deployment actions)")
    parser.add_argument("--debug-tools", help="optional immutable root-owned debugger bundle for persistent environments")
    args = parser.parse_args()
    if (os.getuid(), os.getgid()) != (RUNTIME_UID, RUNTIME_GID):
        raise RuntimeRejected("Runtime account does not match the deployment profile")
    os.umask(0o077)
    resources = SITE["resources"]
    budget = resources["compute"]
    state = Path(SETTINGS["RUNTIME_STATE"])
    peer_uid = control_uid()
    limits = ComputeLimits(budget["cpus"], budget["memory_mib"], budget["pids"])
    with ExitStack() as services:
        runtime = LocalRuntime(state, DockerAdapter(debug_tools=args.debug_tools, compute_limits=limits),
                               storage_policy=StoragePolicy.for_shared_workspace(resources["storage"]))
        services.callback(runtime.close)
        try:
            logging.basicConfig(level=logging.INFO, handlers=[WatchedFileHandler(state / "service.log")],
                                format="%(asctime)s %(levelname)s %(message)s")
            from .environments import Environments
            runtime.environments = Environments(
                runtime, runtime.docker, allowed_images=SITE["compute"].get("allowed_images", []),
                max_environments=budget["max_environments"], max_lease_seconds=budget["max_lease_seconds"],
                shared_workspaces=WORKER_WORKSPACES, data_root=RUNTIME_ENVIRONMENTS,
            )
            services.callback(runtime.environments.close)
            prepare_control_endpoint(RUNTIME_SOCKET)
            server = RuntimeServer(RUNTIME_SOCKET, runtime, allowed_uids=(peer_uid,))
            services.callback(server.server_close)
        except Exception:
            raise RuntimeRejected("Runtime startup failed; check state recovery and socket permissions") from None

        def stop(*_):
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        logging.info("Runtime listening")
        server.serve_forever(poll_interval=0.2)
    logging.info("Runtime stopped")


if __name__ == "__main__":
    main()
