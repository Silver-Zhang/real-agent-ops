"""Application admission/monitoring budgets, NOT a filesystem hard quota.

No automatic deletion. Offline cache GC requires a reviewed exact plan hash and
the Runtime's exclusive owner lock. Task evidence, logs and rescue are never GC.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .deployment import RUNTIME_ENVIRONMENTS, SITE, mr_path


class StorageExceeded(RuntimeError):
    pass


MIB = 1024**2
MIN_FREE_BYTES = SITE["resources"]["storage"]["min_free_mib"] * MIB
TASK_START_RESERVE_BYTES = SITE["resources"]["storage"]["task_start_reserve_mib"] * MIB


def available_storage(path, min_free_bytes=MIN_FREE_BYTES):
    return max(0, shutil.disk_usage(path).free - min_free_bytes)


@dataclass(frozen=True)
class StoragePolicy:
    task_bytes: int | None = SITE["resources"]["storage"]["task_mib"] * MIB or None
    cache_bytes: int | None = SITE["resources"]["storage"]["cache_mib"] * MIB or None
    total_bytes: int | None = SITE["resources"]["storage"]["total_mib"] * MIB or None
    min_free_bytes: int = MIN_FREE_BYTES
    max_entries: int | None = SITE["resources"]["storage"]["max_entries"] or None

    @classmethod
    def for_shared_workspace(cls, budgets):
        # TOML uses zero for an unlimited application budget.
        return cls(task_bytes=budgets["task_mib"] * MIB or None,
                   cache_bytes=budgets["cache_mib"] * MIB or None,
                   total_bytes=budgets["total_mib"] * MIB or None,
                   min_free_bytes=budgets["min_free_mib"] * MIB,
                   max_entries=budgets["max_entries"] or None)

    def __post_init__(self):
        required = (self.min_free_bytes,)
        optional = (self.task_bytes, self.cache_bytes, self.total_bytes, self.max_entries)
        sizes = required + tuple(value for value in optional if value is not None)
        if any(type(value) is not int or value < 1 for value in sizes):
            raise ValueError("storage limits must be positive integers")


def inventory(root: Path, max_entries=None):
    """Inspect one directory at a time without following links."""
    def row(name, info):
        return (name, info.st_mode, info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino)
    first = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    entries = [row(".", os.fstat(first))]
    def walk(fd, prefix):
        try:
            with os.scandir(fd) as scan:
                for entry in scan:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    relative = prefix + entry.name
                    entries.append(row(relative, info))
                    if max_entries is not None and len(entries) > max_entries:
                        raise StorageExceeded("storage entry budget exceeded")
                    if stat.S_ISDIR(info.st_mode):
                        try:
                            child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                        except OSError as exc:
                            if exc.errno not in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
                                raise
                        else:
                            walk(child, relative + "/")
        finally:
            os.close(fd)

    walk(first, "")
    return sorted(entries)


def tree_usage(path, limit):
    if not path.exists():
        return 0, 0
    entries = inventory(path, limit)
    sizes = {(dev, inode): size for _, mode, size, _, dev, inode in entries if not stat.S_ISDIR(mode)}
    return sum(sizes.values()), len(entries)


def tree_bytes(path, limit):
    return tree_usage(path, limit)[0]


class StorageBudget:
    def __init__(self, root, policy=None, *, shared_environments=None):
        self.root = Path(root)
        self.policy = policy or StoragePolicy()
        self.shared_environments = Path(shared_environments) if shared_environments else None

    @property
    def results_root(self):
        return self.shared_environments.parent / "results"

    def environment_build(self, key):
        if self.shared_environments is None:
            return self.root / "environments" / key / "build"
        return self.shared_environments / mr_path(key) / "build"

    def free_bytes(self):
        free = shutil.disk_usage(self.root).free
        if self.shared_environments is not None:
            if any(path.is_symlink() for path in (self.shared_environments, *self.shared_environments.parents)):
                raise StorageExceeded("unsafe shared environment root")
            free = min(free, shutil.disk_usage(self.shared_environments).free)
            if self.results_root.exists():
                free = min(free, shutil.disk_usage(self.results_root).free)
        return free

    def report(self):
        policy = self.policy
        cache_paths = [self.root / "cache", *(self.root / "environments").glob("*/build")]
        free = self.free_bytes()
        roots = [self.root]
        if self.shared_environments is not None:
            roots.extend((self.shared_environments, self.results_root))
            cache_paths.extend(path for path in self.shared_environments.glob("*/mr-*/build")
                               if not any(parent.is_symlink() for parent in (path, path.parent, path.parent.parent)))
        total, remaining = 0, policy.max_entries
        for root in roots:
            size, count = tree_usage(root, remaining)
            total += size
            if remaining is not None:
                remaining -= count
                if remaining < 0:
                    raise StorageExceeded("storage entry budget exceeded")
        return {"total_bytes": total, "cache_bytes": sum(tree_bytes(path, policy.max_entries) for path in cache_paths),
                "free_bytes": free, "policy": asdict(policy),
                "enforcement": "application sampling, not hard quota"}

    def check(self, task=None, reserve=0):
        if task is not None and self.policy.task_bytes is not None:
            used = tree_bytes(Path(task), self.policy.max_entries)
            if self.shared_environments and Path(task).is_relative_to(self.shared_environments):
                used += tree_bytes(self.results_root / Path(task).relative_to(self.shared_environments), self.policy.max_entries)
            if used + reserve > self.policy.task_bytes:
                raise StorageExceeded("task disk budget exceeded")
        if all(limit is None for limit in (self.policy.total_bytes, self.policy.cache_bytes, self.policy.max_entries)):
            if self.free_bytes() - reserve < self.policy.min_free_bytes:
                raise StorageExceeded("insufficient free disk space")
            return
        value = self.report()
        if (self.policy.total_bytes is not None and value["total_bytes"] + reserve > self.policy.total_bytes
                or self.policy.cache_bytes is not None and value["cache_bytes"] > self.policy.cache_bytes
                or value["free_bytes"] - reserve < self.policy.min_free_bytes):
            raise StorageExceeded("storage admission/monitoring budget exceeded")
        return value

    def gc_plan(self):
        terminal = {"succeeded", "failed", "timed_out", "canceled", "interrupted"}
        known = set()
        for path in (self.root / "tasks").glob("*/state.json"):
            data = json.loads(path.read_text())
            if data["status"] not in terminal:
                raise StorageExceeded("unfinished tasks protect all caches")
            if data.get("cache_key"):
                known.add(data["cache_key"])
        targets = []
        for key in sorted(known):
            if not re.fullmatch(r"[0-9a-f]{64}", key):
                raise StorageExceeded("invalid cache identity")
            for kind in ("cache", "sources"):
                path = self.root / kind / key
                if path.exists():
                    if path.is_symlink() or not path.is_dir():
                        raise StorageExceeded("unsafe cache directory")
                    material = inventory(path, self.policy.max_entries)
                    targets.append({"path": str(path.relative_to(self.root)),
                                    "bytes": sum(e[2] for e in material if not stat.S_ISDIR(e[1])),
                                    "fingerprint": hashlib.sha256(json.dumps(material).encode()).hexdigest()})
        for record in sorted((self.root / "environments").glob("*/environment.json")):
            data = json.loads(record.read_text())
            if data.get("keep_pending"):
                raise StorageExceeded("pending result delivery protects build files")
            if data["status"] not in ("destroyed", "paused") or data["lease"] is not None:
                raise StorageExceeded("unfinished environments protect all caches")
            path = self.environment_build(record.parent.name)
            if path.exists():
                if (not re.fullmatch(r"[1-9][0-9]{0,14}-mr-[1-9][0-9]{0,14}", record.parent.name)
                        or record.parent.is_symlink() or any(part.is_symlink() for part in (path, *path.parents)) or not path.is_dir()):
                    raise StorageExceeded("unsafe environment cache")
                if self.shared_environments is not None and any(path.iterdir()):
                    policy_file = self.root / "legacy-builds.json"
                    if not policy_file.is_file() or record.parent.name in json.loads(policy_file.read_text()):
                        continue
                material = inventory(path, self.policy.max_entries)
                base = self.shared_environments or self.root
                target = {"path": str(path.relative_to(base)),
                          "bytes": sum(e[2] for e in material if not stat.S_ISDIR(e[1])),
                          "fingerprint": hashlib.sha256(json.dumps(material).encode()).hexdigest()}
                if self.shared_environments is not None:
                    target["root"] = str(self.shared_environments)
                targets.append(target)
        body = {"root": str(self.root.resolve()), "targets": targets,
                "scope": "rebuildable inactive caches/sources only"}
        return {**body, "plan_id": hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()}

    def apply_gc(self, approved_plan_id):
        plan = self.gc_plan()
        if not approved_plan_id or approved_plan_id != plan["plan_id"]:
            raise StorageExceeded("explicit exact plan approval required")
        audit = self.root / "maintenance"
        audit.mkdir(mode=0o700, exist_ok=True)
        record = audit / (str(time.time_ns()) + ".json")
        _atomic_json(record, {**plan, "status": "started"})
        for target in plan["targets"]:
            path = Path(target.get("root", self.root)) / target["path"]
            if "root" in target or path.parent.parent == self.root / "environments":
                # Keep the bind mount root inode for stopped containers.
                for child in path.iterdir():
                    if child.is_dir() and not child.is_symlink():
                        shutil.rmtree(child)
                    else:
                        child.unlink()
            else:
                shutil.rmtree(path)
        _atomic_json(record, {**plan, "status": "completed"})
        return plan


def _atomic_json(path, data):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        json.dump(data, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("action", choices=("report", "plan", "apply"))
    parser.add_argument("--approve-plan")
    parser.add_argument("--shared-environments", action="store_true")
    args = parser.parse_args()
    root = args.root.absolute()
    if any(p.is_symlink() for p in (root, *root.parents)):
        raise StorageExceeded("symlink state root refused")
    info = root.stat()
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise StorageExceeded("private owner-only state root required")
    # Same lifetime lock as LocalRuntime; no GC races with execution/recovery.
    with (root / "owner.lock").open("a+") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        policy = StoragePolicy.for_shared_workspace(SITE["resources"]["storage"]) if args.shared_environments else None
        budget = StorageBudget(root, policy, shared_environments=RUNTIME_ENVIRONMENTS if args.shared_environments else None)
        result = (budget.report() if args.action == "report" else budget.gc_plan()
                  if args.action == "plan" else budget.apply_gc(args.approve_plan))
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
