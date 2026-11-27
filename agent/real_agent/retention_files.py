"""Filesystem operations used by the three existing service accounts."""
from contextlib import contextmanager
from datetime import date
import os
from pathlib import Path
import shutil
import stat


@contextmanager
def open_directory(path, *, traversal_only=False):
    flags = (os.O_PATH if traversal_only else os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in Path(path).absolute().parts[1:]:
            if part == "..":
                raise ValueError("unsafe retention path")
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def tree_bytes(path):
    total = 0
    for root, _, files in os.walk(path, followlinks=False):
        for name in files:
            info = os.lstat(os.path.join(root, name))
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                total += info.st_blocks * 512
    return total


def slot_files(path, *, apply=False):
    try:
        with open_directory(path.parent) as parent:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError("invalid retention directory")
            anchored = Path(f"/proc/self/fd/{parent}") / path.name
            size = tree_bytes(anchored)
            if apply:
                shutil.rmtree(path.name, dir_fd=parent)
                os.fsync(parent)
            return size
    except FileNotFoundError:
        return 0


def rotate_service_log(path, today, cutoff, *, apply=False):
    path = Path(path)
    expired, freed = 0, 0
    with open_directory(path.parent) as parent:
        stamp = f"{path.name}.{today}"
        names = set(os.listdir(parent))
        for name in sorted(names):
            if not name.startswith(path.name + "."):
                continue
            try:
                day = date.fromisoformat(name[len(path.name) + 1:])
            except ValueError:
                continue
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode) and day <= cutoff:
                expired += 1
                freed += info.st_blocks * 512
                if apply:
                    os.unlink(name, dir_fd=parent)
        rotate = False
        if path.name in names and stamp not in names:
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            rotate = stat.S_ISREG(info.st_mode) and info.st_size > 0
            if apply and rotate:
                os.rename(path.name, stamp, src_dir_fd=parent, dst_dir_fd=parent)
        if apply and (rotate or expired):
            os.fsync(parent)
    return {"rotate": rotate, "expired": expired, "bytes": freed}
