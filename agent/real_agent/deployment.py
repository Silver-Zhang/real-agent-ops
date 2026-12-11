"""Identities and layout shared by the three service accounts."""
from pathlib import Path
import pwd
import re
import stat

from .site_settings import read_profile, values

SITE = read_profile()
SETTINGS = values(SITE)
CONTROL_ACCOUNT = SETTINGS["CONTROL_USER"]
CONTROL_UID = int(SETTINGS["CONTROL_UID"])
CONTROL_GID = int(SETTINGS["CONTROL_GID"])
WORKER_UID = int(SETTINGS["WORKER_UID"])
WORKER_GID = int(SETTINGS["WORKER_GID"])
RUNTIME_UID = int(SETTINGS["RUNTIME_UID"])
RUNTIME_GID = int(SETTINGS["RUNTIME_GID"])
WORKER_WORKSPACES = SETTINGS["WORKER_WORKSPACES"]
CONTROL_STATE = SETTINGS["CONTROL_STATE"]
RUNTIME_ENVIRONMENTS = SETTINGS["RUNTIME_ENVIRONMENTS"]
RUNTIME_SOCKET = SETTINGS["RUNTIME_SOCKET"]
SLOT_ID = r"[1-9][0-9]{0,14}"
ISSUE_SLOT = re.compile(rf"issue-({SLOT_ID})(?:-note-({SLOT_ID}))?")
ENV_KEY = re.compile(rf"{SLOT_ID}-(?:(?:mr|hub)-{SLOT_ID}|issue-{SLOT_ID}-note-{SLOT_ID})")
WORKER_KEY = re.compile(rf"{SLOT_ID}-(?:(?:mr|hub)-{SLOT_ID}|{ISSUE_SLOT.pattern})")


def worker_path(key):
    if not isinstance(key, str) or not WORKER_KEY.fullmatch(key):
        raise ValueError("invalid Worker identity")
    project, slot = key.split("-", 1)
    return Path(project, slot)


def mr_path(key):
    if not isinstance(key, str) or not ENV_KEY.fullmatch(key):
        raise ValueError("invalid MR identity")
    return worker_path(key)


def checked_worker_directory(root, key, name, uid):
    """Accept only the fixed Worker-owned tree and a real directory at each step."""
    root = Path(root).absolute()
    for parent in reversed(root.parent.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("unsafe system ancestor for Worker")
    relative = worker_path(key)
    target = root / relative / name
    for directory in (root.parent, root, root / relative.parent, root / relative, target):
        info = directory.lstat()
        if directory == root.parent and stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o1770:
            continue
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o027:
            raise ValueError("unsafe Worker directory")
    return target


def control_uid():
    account = pwd.getpwnam(CONTROL_ACCOUNT)
    if (account.pw_uid, account.pw_gid) != (CONTROL_UID, CONTROL_GID):
        raise ValueError("Control account does not match the deployment profile")
    return account.pw_uid


def worker_uid():
    account = pwd.getpwnam(SETTINGS["WORKER_USER"])
    if (account.pw_uid, account.pw_gid) != (WORKER_UID, WORKER_GID):
        raise ValueError("Worker account does not match the deployment profile")
    return account.pw_uid
