"""Share only the history reachable from a verified MR with its private checkout."""
import fcntl
import os
from pathlib import Path
import re
import stat
import tempfile

from .retention_files import open_directory


_KEEP = b"REAL Agent active MR checkout\n"


def release_unused(repo):
    """Let Git repack objects after all MR hard links have been released."""
    pack_dir = repo / "objects/pack"
    if not pack_dir.is_dir():
        return
    with repo.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for keep in pack_dir.glob("pack-*.keep"):
            if keep.read_bytes() != _KEEP:
                continue  # Operator-created pins have their own lifecycle.
            if all(not p.exists() or p.stat().st_nlink == 1 for p in
                   (keep.with_suffix(".idx"), keep.with_suffix(".pack"))):
                keep.unlink()


def _pack(baseline, tip, exclude=None):
    repo, cache = baseline.repo, baseline.cache
    pack_dir = repo / "objects/pack"
    # A common diff base is packed once even if many MR heads diverge.
    index = repo / "real-agent-packs"
    index.mkdir(mode=0o700, exist_ok=True)
    record = index / (tip + ("-" + exclude if exclude else ""))
    if record.exists():
        recorded = record.read_text().strip()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", recorded):
            raise ValueError("invalid scoped pack record")
        pair = [pack_dir / f"pack-{recorded}.{ext}" for ext in ("pack", "idx")]
        if all(path.is_file() and not path.is_symlink() and path.stat().st_uid == os.getuid()
               and stat.S_IMODE(path.stat().st_mode) == 0o444 for path in pair):
            return pair
    revisions = tip + "\n" + (f"^{exclude}\n" if exclude else "")
    with tempfile.TemporaryDirectory(dir=repo) as directory:
        prefix = Path(directory) / "pack"
        result = cache._git(["--no-replace-objects", "-c", "pack.threads=1", "pack-objects",
                             "--revs", "--non-empty", str(prefix)], cwd=repo, stdin_text=revisions)
        digest = result.stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", digest):
            raise ValueError("Git did not produce a scoped pack")
        paths = []
        for suffix in ("pack", "idx"):
            name = f"pack-{digest}.{suffix}"
            generated, canonical = prefix.parent / name, pack_dir / name
            try:
                os.link(generated, canonical)
            except FileExistsError:
                pass
            info = canonical.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o222:
                raise ValueError("shared Git pack must be immutable to the Worker")
            # The cache directory is private. Worker and Runtime read these same
            # inodes through links in their authorized MR only.
            canonical.chmod(0o444)
            paths.append(canonical)
        pending = prefix.parent / "record"
        pending.write_text(digest + "\n")
        pending.replace(record)
        return paths


def install(baseline, workspace, identity):
    # The caller supplies a host-verified root. Never follow a checkout's Git
    # configuration, symlinks or directory names supplied by the sandbox.
    with open_directory(workspace, traversal_only=True) as root:
        info = os.fstat(root)
        if (info.st_dev, info.st_ino) != identity:
            raise ValueError("Worker workspace was replaced")
        fd = os.dup(root)
        try:
            for component in (".git", "objects", "shared", "pack"):
                child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            with baseline.repo.with_suffix(".lock").open("a+") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                base, head = baseline.mr.base_sha, baseline.mr.head_sha
                parts = [(base, None), (head, base)] if base and head != base else [(head, None)]
                for tip, exclude in parts:
                    paths = _pack(baseline, tip, exclude)
                    # A normal git gc must preserve the canonical inodes of active MRs.
                    try:
                        with paths[0].with_suffix(".keep").open("xb") as keep:
                            keep.write(_KEEP)
                    except FileExistsError:
                        pass
                    for path in paths:
                        try:
                            os.link(path, path.name, dst_dir_fd=fd)
                        except FileExistsError:
                            if not os.path.samestat(path.stat(), os.stat(path.name, dir_fd=fd, follow_symlinks=False)):
                                raise ValueError("workspace shared pack conflicts with the confirmed baseline")
            os.fsync(fd)
        finally:
            os.close(fd)
