#!/usr/bin/env python3
"""One-time legacy data cutover. Run as the data owner for each role."""
import argparse
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import subprocess
import tempfile
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from real_agent.deployment import SETTINGS, SITE

if __package__:
    from .import_task_history import import_history
else:
    from import_task_history import import_history

UNITS = ("real-agent.service", "real-agent-pilot.service", "real-agent-compute-r3.service",
         "real-agent-control.service", "real-agent-runtime.service", "real-agent-worker-launch.socket")
CONTROL = Path(SETTINGS["CONTROL_HOME"])
RUNTIME = Path(SETTINGS["RUNTIME_HOME"])
MOCK_DB = Path(SETTINGS["LEGACY_MOCK_DB"])
STAMP = ".single-workspace-cutover.json"


class CutoverRefused(ValueError):
    """A precondition failed without exposing private state."""


def require(condition, message):
    if not condition:
        raise CutoverRefused(message)


def command(*args):
    result = subprocess.run(args, capture_output=True, timeout=45,
                            env={"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": "/nonexistent",
                                 "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                                 "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"})
    require(result.returncode == 0, f"{Path(args[0]).name} query failed")
    return result.stdout


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def stopped():
    for unit in UNITS:
        values = command("systemctl", "show", unit, "-p", "ActiveState", "-p", "Job", "--all").decode().splitlines()
        require("ActiveState=inactive" in values and ("Job=" in values or "Job=0" in values),
                f"{unit} must be inactive and job-free")
    for args in (("list-units", "--state=activating,active,reloading,deactivating,failed"),
                 ("list-jobs",)):
        found = command("systemctl", *args, "--no-legend", "--plain").decode().splitlines()
        require(not any("real-agent-worker@" in row or "real-agent-worker-launch@" in row for row in found),
                "Worker/launcher instance or pending job requires review")


def safe_directory(path):
    require(path.is_dir() and path.resolve(strict=True) == path and path.stat().st_uid == os.getuid(),
            "expected existing account-owned state directory")


def git(repo, *args):
    return command("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(repo), *args)


def worktrees(root, *, repair=False):
    """Check both Git links and hash ignored/untracked bytes across the rename."""
    tasks = root / "tasks"
    known = {}
    for entry in (tasks / "workspaces").glob("*/*/src"):
        pid, iid, _ = entry.relative_to(tasks / "workspaces").parts
        require(pid.isdigit() and iid.isdigit() and entry.resolve(strict=True) == entry,
                "unrecognized legacy worktree")
        repo = tasks / "repos" / (pid + ".git")
        require(repo.resolve(strict=True) == repo and stat.S_ISREG((entry / ".git").lstat().st_mode),
                "unrecognized linked Git metadata")
        if repair:
            git(repo, "worktree", "repair", str(entry))
        common = Path(git(entry, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip())
        admin = Path(git(entry, "rev-parse", "--absolute-git-dir").decode().strip())
        require(common == repo and admin.parent == repo / "worktrees"
                and (admin / "gitdir").read_text().strip() == str(entry / ".git"),
                "both worktree links must resolve to the existing bare cache")
        digest = hashlib.sha256()
        for item in sorted(entry.rglob("*")):
            if item == entry / ".git":
                continue
            mode = item.lstat().st_mode
            require(stat.S_ISDIR(mode) or stat.S_ISREG(mode), "unexpected legacy worktree object")
            digest.update(os.fsencode(item.relative_to(entry)) + b"\0" + str(mode).encode() + b"\0")
            if stat.S_ISREG(mode):
                with item.open("rb") as source:
                    digest.update(hashlib.file_digest(source, "sha256").digest())
        known[f"{pid}/{iid}"] = {"head": git(entry, "rev-parse", "HEAD").decode().strip(),
                                "tree_bytes": digest.hexdigest()}
    registrations = list((tasks / "repos").glob("*.git/worktrees/*/gitdir"))
    require(len(registrations) == len(known), "unaccounted linked worktree")
    return known


def database(path):
    return closing(sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True))


def quiet_control(root, allowed_notes=()):
    with database(root / "database/agent.sqlite3") as db:
        require(db.execute("PRAGMA quick_check").fetchone() == ("ok",), "Control database integrity")
        unsettled = db.execute("""SELECT note_id,state FROM tasks WHERE state NOT IN ('replied','simulated','failed')""")
        require(all(state == "needs_review" and note_id in allowed_notes for note_id, state in unsettled),
                "unfinished delivery or task")
        if "send_target" in {r[1] for r in db.execute("PRAGMA table_info(tasks)")}:
            require(not db.execute("SELECT 1 FROM tasks WHERE send_target IS NOT NULL LIMIT 1").fetchone(),
                    "unconfirmed delivery")
    jobs = root / "tasks/jobs"
    require(jobs.is_dir() and not any(jobs.glob("note-*/*-REVIEW.json")), "unresolved active job marker")
    for state in jobs.glob("note-*/state.json"):
        require(json.loads(state.read_bytes())["status"] in ("completed", "interrupted"), "unfinished broker job")


def quiet_runtime(root):
    require((root / "environments").is_dir() and (root / "tasks").is_dir(), "Runtime layout mismatch")
    for path in (root / "environments").glob("*/environment.json"):
        state = json.loads(path.read_bytes())
        require(state["status"] == "destroyed" and state["lease"] is None and state["id"] is None,
                "Runtime environment is not released")
    for path in (root / "tasks").glob("*/state.json"):
        require(json.loads(path.read_bytes())["status"] in ("succeeded","failed","canceled","timed_out","interrupted"),
                "unfinished Runtime job")


def archive_mock(root, source):
    history = root / "history"
    history.mkdir(mode=0o700, exist_ok=True)
    safe_directory(history)
    archive = history / "retired-mock.sqlite3"
    with database(source) as old:
        def fingerprint(conn):
            digest = hashlib.sha256()
            for line in conn.iterdump():
                digest.update(line.encode() + b"\0")
            return digest.digest()
        if not archive.exists():
            with tempfile.TemporaryDirectory(dir=history) as tmp:
                tmpdb = Path(tmp) / "copy.sqlite3"
                with closing(sqlite3.connect(tmpdb)) as copy:
                    old.backup(copy)
                    require(copy.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",),
                            "historical archive journal unavailable")
                    require(copy.execute("PRAGMA quick_check").fetchone() == ("ok",), "historical DB integrity")
                os.chmod(tmpdb, 0o400)
                with tmpdb.open("rb") as stream:
                    os.fsync(stream.fileno())
                os.link(tmpdb, archive)
                sync_dir(history)
        require(stat.S_ISREG(archive.lstat().st_mode), "historical archive must be regular")
        with database(archive) as copy:
            require(fingerprint(copy) == fingerprint(old), "historical SQLite archive differs")
    return archive


def move_state(action, role, old, new, mock_db=None, *, allowed_notes=()):
    require(old.exists() != new.exists() and not old.is_symlink() and not new.is_symlink(),
            "expected exactly one original or migrated state directory")
    current = old if old.exists() else new
    safe_directory(current)
    stamp = current / STAMP
    token = [current.stat().st_dev, current.stat().st_ino]
    prior = json.loads(stamp.read_text()) if stamp.exists() else None
    if prior:
        require(prior.get("inode") == token and prior.get("role") == role, "cutover marker mismatch")
    if current == new:
        require(prior is not None, "existing destination has no matching cutover marker")
    check = (lambda root: quiet_control(root, allowed_notes)) if role == "control" else quiet_runtime
    check(current)
    if role == "control" and action != "rollback":
        import_history(mock_db, current / "database/agent.sqlite3")
    if action == "check":
        if role == "control":
            worktrees(current)
        return
    lockpath = current / ("tasks/owner.lock" if role == "control" else "owner.lock")
    with lockpath.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        check(current)
        target = new if action == "apply" else old
        if prior is None:
            require(action == "apply", "rollback marker missing")
            prior = {"inode": token, "role": role, "trees": worktrees(current) if role == "control" else {}}
            with tempfile.NamedTemporaryFile(dir=current, mode="w") as f:
                json.dump(prior, f)
                f.flush()
                os.fsync(f.fileno())
                os.link(f.name, stamp)
                sync_dir(current)
        if current != target:
            if role == "control":
                # Detect changes made since this move was first prepared.
                require(worktrees(current, repair=True) == prior["trees"], "legacy workspace changed; preserve and review")
            require(not target.exists() and not target.is_symlink(), "state destination already exists")
            current.rename(target)
            sync_dir(target.parent)
        if role == "control":
            require(worktrees(target, repair=True) == prior["trees"], "legacy worktree readback differs")
            if action == "apply":
                archive = archive_mock(target, mock_db)
                import_history(archive, target / "database/agent.sqlite3", apply=True)
        check(target)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("check","apply","rollback"))
    p.add_argument("role", choices=("control","runtime"))
    p.add_argument("--host", required=True, help="expected short name of the approved host")
    p.add_argument("--allow-unsettled-note", type=int, action="append", default=[],
                   help="explicitly approved needs_review note ID (repeatable)")
    args = p.parse_args()
    try:
        require(socket.gethostname().split(".")[0] == args.host == SITE["hostname"], "requested hostname does not match this host")
        role = args.role
        uid, gid = (int(SETTINGS[f"{role.upper()}_{key}"]) for key in ("UID", "GID"))
        require((os.getuid(), os.getgid()) == (uid, gid), f"run as {SETTINGS[role.upper() + '_USER']}")
        os.umask(0o077)
        if args.action != "check":
            stopped()
        if role == "control":
            move_state(args.action, role, CONTROL / "r3", CONTROL / "state", MOCK_DB,
                       allowed_notes=args.allow_unsettled_note)
        else:
            move_state(args.action, role, RUNTIME / "compute-r3-home", RUNTIME / "runtime-state")
        print(f"{role} {args.action}: verified")
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
        p.exit(1, f"Migration stopped: {str(exc) if isinstance(exc, CutoverRefused) else type(exc).__name__}\n")


if __name__ == "__main__":
    main()
