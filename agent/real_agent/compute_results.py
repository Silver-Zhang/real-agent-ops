"""Publish one immutable batch of regular build files per GitLab comment."""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import shutil
import stat

from .deployment import mr_path
from .evidence import sync_directory
from .handoff import source_name
from .retention_files import open_directory
from .storage import available_storage, StorageExceeded


def selection(files):
    if not isinstance(files, list) or not files or not all(isinstance(f, str) for f in files):
        raise ValueError("keep requires relative file paths under /build")
    paths = sorted({source_name(f) for f in files})
    names = {Path(f).name for f in paths}
    if "." in paths or len(names) != len(paths):
        raise ValueError("selected files must have distinct filenames")
    return paths


def private_directory(path):
    try:
        path.mkdir(mode=0o700)
        sync_directory(path.parent)
    except FileExistsError:
        pass
    with open_directory(path) as fd:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("result directory must be private to Runtime")


@contextmanager
def source_file(build, name):
    source = build / name
    with open_directory(source.parent) as parent:
        fd = os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as src:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("keep accepts ordinary files inside /build only")
        yield src


def identity(src):
    info = os.fstat(src.fileno())
    return [info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns]


def source_identities(build, files):
    identities = {}
    for name in files:
        with source_file(build, name) as src:
            identities[name] = identity(src)
    return identities


def copy_result(build, name, destination, budget, task, expected):
    with source_file(build, name) as src:
        if identity(src) != expected:
            raise ValueError("original result changed before keep completed")
        budget.check(task, reserve=expected[2])
        with destination.open("xb") as out:
            while chunk := src.read(1024 * 1024):
                if len(chunk) > available_storage(destination, budget.policy.min_free_bytes):
                    raise StorageExceeded("insufficient result storage")
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if identity(src) != expected:
            raise ValueError("result changed during keep")


def publish(budget, key, note, files, identities):
    relative = mr_path(key) / note
    root = budget.results_root
    parent = root / relative.parent
    for path in (root, parent.parent, parent):
        private_directory(path)
    final = root / relative
    stage = parent / ("." + note + ".pending")
    task = budget.shared_environments / relative.parent
    names = sorted(Path(f).name for f in files)
    if not os.path.lexists(final):
        if stage.exists():
            shutil.rmtree(stage)  # A previous attempt stopped before the atomic rename.
        stage.mkdir(mode=0o700)
        try:
            for name in files:
                copy_result(task / "build", name, stage / Path(name).name, budget, task, identities[name])
            budget.check(task)
            sync_directory(stage)
            stage.rename(final)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    with open_directory(final) as fd:
        if sorted(os.listdir(fd)) != names or any(
                not stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode) for name in names):
            raise ValueError("existing result delivery does not match the selection")
    sync_directory(parent)
    return [str(Path("results") / relative / name) for name in names]


def saved_batches(budget, key):
    relative = mr_path(key)
    root = budget.results_root / relative
    if not root.is_dir():
        return {}
    with open_directory(root) as parent:
        batches = {}
        for note in sorted(os.listdir(parent)):
            if not re.fullmatch(r"note-[1-9][0-9]{0,14}", note):
                continue
            with open_directory(root / note) as fd:
                names = sorted(os.listdir(fd))
                if any(not stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode) for name in names):
                    raise ValueError("saved result batch contains a non-regular file")
                if names:
                    batches[note] = [str(Path("results") / relative / note / name) for name in names]
        return batches
