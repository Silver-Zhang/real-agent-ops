"""Identities and layout shared by the three service accounts."""
from pathlib import Path
import pwd
import re
import stat

CONTROL_ACCOUNT = "real-agent-control"
CONTROL_UID = 997
CONTROL_GID = 983
WORKER_WORKSPACES = "/data/real-agent-worker/workspaces"
CONTROL_STATE = "/data/real-agent-control/state"
RUNTIME_ENVIRONMENTS = "/data/real-agent-runtime/environments"
RUNTIME_SOCKET = "/run/real-agent-runtime/runtime.sock"
ENV_KEY = re.compile(r"[1-9][0-9]{0,14}-mr-[1-9][0-9]{0,14}")


def mr_path(key):
    if not isinstance(key, str) or not ENV_KEY.fullmatch(key):
        raise ValueError("invalid MR identity")
    project, iid = key.split("-mr-")
    return Path(project, "mr-" + iid)


def checked_worker_directory(root, key, name, uid):
    """Accept only the fixed Worker-owned tree and a real directory at each step."""
    root = Path(root).absolute()
    for parent in reversed(root.parent.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("unsafe system ancestor for Worker")
    relative = mr_path(key)
    target = root / relative / name
    for directory in (root.parent, root, root / relative.parent, root / relative, target):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o027:
            raise ValueError("unsafe Worker directory")
    return target


def control_uid():
    account = pwd.getpwnam(CONTROL_ACCOUNT)
    if (account.pw_uid, account.pw_gid) != (CONTROL_UID, CONTROL_GID):
        raise ValueError("Control account must use UID 997 and GID 983")
    return account.pw_uid


def worker_uid():
    account = pwd.getpwnam("real-agent-worker")
    if (account.pw_uid, account.pw_gid) != (993, 979):
        raise ValueError("Worker account must use UID 993 and GID 979")
    return account.pw_uid
