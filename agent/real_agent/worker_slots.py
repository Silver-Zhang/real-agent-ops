"""Prepare a Worker slot below enrolled project roots as the three data owners."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from .deployment import (
    CONTROL_STATE, CONTROL_UID, ENV_KEY, ISSUE_SLOT, RUNTIME_ENVIRONMENTS, RUNTIME_GID, RUNTIME_UID, SLOT_ID,
    SETTINGS, WORKER_GID, WORKER_UID, WORKER_WORKSPACES, worker_path,
)
from .retention_files import slot_files

# A Control channel inherits the Worker's group so systemd-created task sockets
# and handoff files can be read through its read-only bind in the Worker.
OWNERS = {"worker": (WORKER_UID, WORKER_GID, Path(WORKER_WORKSPACES)),
          "runtime": (RUNTIME_UID, RUNTIME_GID, Path(RUNTIME_ENVIRONMENTS)),
          "control": (CONTROL_UID, WORKER_GID, Path(CONTROL_STATE) / "channels")}
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def acl(fd, spec):
    subprocess.run(["/usr/bin/setfacl", "-m", spec, "--", f"/proc/self/fd/{fd}"],
                   pass_fds=(fd,), stdin=subprocess.DEVNULL, check=True, timeout=3)


def directory(parent, name, uid, *, create=False):
    if create:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    fd = os.open(name, DIRECTORY, dir_fd=parent)
    info = os.fstat(fd)
    if info.st_uid != uid or info.st_mode & 0o022:
        os.close(fd)
        raise ValueError("unexpected directory owner or write grant")
    return fd


def create_leaf(parent, name, uid, readers):
    fd = directory(parent, name, uid, create=True)
    try:
        if readers:
            rights = [f"{prefix}u:{reader}:rx" for reader in readers for prefix in ("", "d:")]
            acl(fd, ",".join([*rights, "g::---", "o::---", "d:g::---", "d:o::---"]))
    except (OSError, subprocess.SubprocessError):
        os.rmdir(name, dir_fd=parent)
        raise
    finally:
        os.close(fd)


def owned_slot(role, operation, key):
    uid, gid, base = OWNERS[role]
    if (os.getuid(), os.getgid()) != (uid, gid) or os.getgroups():
        raise ValueError("unexpected provisioning credentials")
    caps = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines()
                if line.startswith(("CapPrm:", "CapEff:", "CapAmb:")))
    if any(int(caps[field], 16) for field in ("CapPrm", "CapEff", "CapAmb")):
        raise ValueError("provisioning child retained capabilities")
    if operation == "inventory":
        if not re.fullmatch(SLOT_ID, key):
            raise ValueError("invalid project")
        relative = Path(key)
    else:
        relative = worker_path(key)
    if operation in ("measure", "retire") and (
        role == "worker" or role == "runtime" and not ENV_KEY.fullmatch(key)
    ):
        return slot_files(base / relative, apply=operation == "retire")
    # Resolve every writable component under the actual owner. Root never
    # opens a path supplied by the Worker. No operation follows a symlink.
    parent = os.open("/", DIRECTORY)
    try:
        home = base.parent if role != "control" else base.parent.parent
        for index, name in enumerate((*base.parts[1:], relative.parts[0]), start=1):
            system_path = index < len(home.parts) - 1
            protected_home = role == "worker" and index == len(home.parts) - 1 and os.stat(
                name, dir_fd=parent, follow_symlinks=False).st_uid == 0
            if protected_home:
                child = os.open(name, DIRECTORY, dir_fd=parent)
                info = os.fstat(child)
                if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o1770:
                    os.close(child)
                    raise ValueError("invalid protected Worker home")
            else:
                try:
                    child = directory(parent, name, 0 if system_path else uid)
                except FileNotFoundError:
                    if operation == "inventory" and index == len(base.parts):
                        return []  # The owner has not provisioned this project.
                    raise
            os.close(parent)
            parent = child
            if not system_path and not protected_home:
                mode = stat.S_IMODE(os.fstat(parent).st_mode)
                expected = 0o710 if role == "worker" else 0o700
                if mode != expected or "system.posix_acl_default" in os.listxattr(parent):
                    raise ValueError("unenrolled project ancestry")
            if name == relative.parts[0] and role == "worker":
                entries = subprocess.check_output(["/usr/bin/getfacl", "-cpn", "--", f"/proc/self/fd/{parent}"],
                                                  pass_fds=(parent,), text=True, timeout=3)
                if set(entries.split()) != {"user::rwx", f"user:{RUNTIME_UID}:--x", f"user:{CONTROL_UID}:--x", "group::---",
                                            "mask::--x", "other::---"}:
                    raise ValueError("invalid Worker project traversal ACL")
        if operation == "inventory":
            # Enumerate only the enrolled owner's immediate project directory.
            # Include suspicious names matching the schema for operator review;
            # measure/retire independently reject symlinks and foreign owners.
            return [name for name in os.listdir(parent) if ISSUE_SLOT.fullmatch(name)]
        slot = relative.parts[1]
        if operation == "check-absent":
            try:
                os.stat(slot, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return
            raise ValueError("existing or incomplete slot requires review")
        if role == "worker" and operation in ("ensure-home", "ensure-repo"):
            name = operation.removeprefix("ensure-")
            try:
                fd = directory(parent, slot, uid)
            except FileNotFoundError:
                if name == "home":
                    raise
                operation = "create"
            else:
                try:
                    create_leaf(fd, name, uid, (RUNTIME_UID, CONTROL_UID) if name == "repo" else ())
                finally:
                    os.close(fd)
                return
        if operation != "create":
            raise ValueError("unknown slot operation")
        fd = directory(parent, slot, uid, create=True)
        try:
            if os.fstat(fd).st_gid != gid:
                raise ValueError("unexpected new slot group")
            if role == "control":
                os.fchmod(fd, 0o2750)
                return
            leaves = ("repo", "home") if role == "worker" else ("build", "logs")
            for name in leaves:
                readers = (RUNTIME_UID, CONTROL_UID) if name == "repo" else (WORKER_UID,) if name == "build" else ()
                create_leaf(fd, name, uid, readers)
            if role == "worker":
                acl(fd, f"u:{CONTROL_UID}:--x,u:{RUNTIME_UID}:--x,g::---,o::---,m::--x")
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def check_absent(key):
    run_slot_operation(key, "check-absent")


def run_slot_operation(key, operation, roles=OWNERS):
    worker_path(key)
    for role in roles:
        uid, gid, _ = OWNERS[role]
        subprocess.run(["/usr/bin/python3", "-B", "-s", "-P", "-m", __name__, role, operation, key],
                       user=uid, group=gid, extra_groups=[], cwd="/", umask=0o077,
                       env={"PATH": "/usr/bin:/bin", "RA_SITE_PROFILE": SETTINGS["PROFILE"],
                                 "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True, timeout=3)


def create_slot(key):
    # Both the command and the credential transitions are fixed. Check all
    # three roots before creating anything. An interrupted create is retained
    # and a later request refuses the partial slot.
    check_absent(key)
    run_slot_operation(key, "create")


def inspect_slots(key, operation):
    # Source-backed builds belong to Runtime's lease-aware retirement.
    roles = OWNERS
    if operation != "inventory":
        roles = ("worker",) if ENV_KEY.fullmatch(key) else ("worker", "runtime")
    size = 0
    slots = set()
    for role in roles:
        uid, gid, _ = OWNERS[role]
        result = subprocess.run(["/usr/bin/python3", "-B", "-s", "-P", "-m", __name__, role, operation, key],
                                user=uid, group=gid, extra_groups=[], cwd="/", umask=0o077,
                                env={"PATH": "/usr/bin:/bin", "RA_SITE_PROFILE": SETTINGS["PROFILE"],
                                     "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                                stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=26)
        value = json.loads(result.stdout)
        if operation == "inventory":
            slots.update(value)
        else:
            size += value
    return {"slots": sorted(slots)} if operation == "inventory" else {"bytes": size}


if __name__ == "__main__":
    value = owned_slot(*sys.argv[1:])
    if value is not None:
        print(json.dumps(value))
