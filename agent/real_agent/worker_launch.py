"""Root socket helper for fixed systemd Worker instances.

systemd passes the accepted socket as stdin. The wire request supplies neither
unit properties nor executable paths. Only the Control account can prepare or activate a fixed Worker instance.
"""
import socket
import struct
import subprocess

from .deployment import control_uid, worker_path
from .runtime_socket import receive, send
from .worker_slots import check_absent, create_slot, run_slot_operation, inspect_slots


def unit_name(key):
    relative = worker_path(key)
    # systemd path escaping maps / to - and encodes literal hyphens as \x2d.
    # The template uses %I for the resulting unescaped project/slot path.
    instance = str(relative).replace("-", r"\x2d").replace("/", "-")
    return "real-agent-worker@" + instance + ".service"


def activate(uid, request, *, control_uid):
    if (uid != control_uid or set(request) != {"op", "key"}
            or request["op"] not in ("start", "stop", "prepare", "check-absent", "ensure-home", "ensure-repo",
                                     "measure", "retire", "inventory")):
        raise ValueError("launcher authorization refused")
    if request["op"] == "inventory":
        return inspect_slots(request["key"], "inventory")
    name = unit_name(request["key"])
    if request["op"] == "prepare":
        create_slot(request["key"])
        return {}
    if request["op"] == "check-absent":
        check_absent(request["key"])
        return {}
    if request["op"] in ("ensure-home", "ensure-repo"):
        run_slot_operation(request["key"], request["op"], ("worker",))
        return {}
    if request["op"] in ("measure", "retire"):
        return inspect_slots(request["key"], request["op"])
    result = subprocess.run(["/usr/bin/systemctl", "--system", "--no-ask-password", request["op"], name],
                            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=24)
    if result.returncode:
        raise ValueError("Worker unit operation failed")
    return {}


def main():
    with socket.socket(fileno=0) as connection:
        try:
            uid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
            response = {"result": activate(uid, receive(connection, max_frame=4096), control_uid=control_uid())}
        except Exception:
            response = {"error": "Worker launch operation refused"}
        send(connection, response)


if __name__ == "__main__":
    main()
