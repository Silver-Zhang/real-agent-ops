"""Trusted exec-side exporter. Only source bytes cross the UID boundary.

Call from the WorkspaceManager owner, never from an untrusted model process.
The model must be sandboxed separately from this broker and its Unix socket.
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import stat
import tarfile
from pathlib import PurePosixPath

from .workspace import WorkspaceIdentity, WorkspaceManager, WorkspaceUnsafeError, _guard_symlinks

MAX_SOURCE_BYTES = 32 * 1024 * 1024
MAX_SOURCE_FILES = 4000
MAX_ARCHIVE_BYTES = 40 * 1024 * 1024


class SourceTarInfo(tarfile.TarInfo):
    def tobuf(self, format, encoding, errors):
        # Preserve existing archive bytes, using PAX only for entries USTAR cannot encode.
        try:
            return super().tobuf(format, encoding, errors)
        except ValueError:
            if format != tarfile.USTAR_FORMAT:
                raise
            return super().tobuf(tarfile.PAX_FORMAT, encoding, errors)


def source_name(name: str) -> str:
    """Reject ambiguous paths, Git metadata, links and control characters."""
    path = PurePosixPath(name)
    if (not name or path.is_absolute() or str(path) != name
            or any(p in ("..", ".git") for p in path.parts)
            or any(ord(c) < 32 for c in name) or "\\" in name):
        raise ValueError("unsafe source path")
    return name


def export_source(manager: WorkspaceManager, identity: WorkspaceIdentity,
                  expected: dict) -> dict:
    """Export tracked + nonignored untracked regular files, with two observations.

    Ignored build products and .git (including credential-bearing configuration)
    never enter the payload. O_NOFOLLOW openat on every component prevents a
    concurrent symlink substitution from reading outside this source tree.
    A second export detects byte changes that Git's status cache might miss.
    """
    paths = manager.paths_for(identity)
    _guard_symlinks(paths)
    if not manager.status(identity).exists:
        raise WorkspaceUnsafeError("workspace is missing")
    before = manager.snapshot(identity).as_dict()
    if not before["complete"] or before != expected:
        raise WorkspaceUnsafeError("snapshot is incomplete or changed")

    def collect():
        names = manager._git(["ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                             cwd=paths.src).stdout.split("\0")
        names = sorted(set(n for n in names if n))
        if len(names) > MAX_SOURCE_FILES:
            raise WorkspaceUnsafeError("too many source files")
        files = []
        total = 0
        root_fd = os.open(paths.src, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for name in names:
                source_name(name)
                fd = os.dup(root_fd)
                try:
                    parts = name.split("/")
                    for part in parts[:-1]:
                        next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                        os.close(fd)
                        fd = next_fd
                    try:
                        file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                    except FileNotFoundError:
                        # A tracked deletion is represented by absence in this full tree.
                        continue
                    with os.fdopen(file_fd, "rb") as stream:
                        info = os.fstat(stream.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise WorkspaceUnsafeError("source must be a regular, non-hardlinked file")
                        data = stream.read(MAX_SOURCE_BYTES - total + 1)
                        total += len(data)
                        if total > MAX_SOURCE_BYTES:
                            raise WorkspaceUnsafeError("source byte budget exceeded")
                        files.append((name, data, bool(info.st_mode & 0o111)))
                except FileNotFoundError:
                    continue
                finally:
                    os.close(fd)
        finally:
            os.close(root_fd)
        return files

    files = collect()
    if files != collect() or manager.snapshot(identity).as_dict() != before:
        raise WorkspaceUnsafeError("workspace changed during handoff")
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, data, executable in files:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if executable else 0o644
            archive.addfile(info, io.BytesIO(data))
    raw = output.getvalue()
    if len(raw) > MAX_ARCHIVE_BYTES:
        raise WorkspaceUnsafeError("archive byte budget exceeded")
    return {"archive": base64.b64encode(raw).decode("ascii"),
            "source_sha256": hashlib.sha256(raw).hexdigest()}


def source_members(raw, *, source_profile=None, gitlinks=None):
    """Validate a v1 source archive. Only trusted, uninitialized gitlinks may be directories."""
    from .source_limits import check_source_profile
    archive_file = io.BytesIO(raw) if isinstance(raw, bytes) else raw
    if source_profile is None:
        if archive_file.seek(0, io.SEEK_END) > MAX_ARCHIVE_BYTES:
            raise ValueError("archive too large")
    else:
        check_source_profile(source_profile)
    if gitlinks and source_profile != "large-review":
        raise ValueError("unsupported gitlinks")
    archive_file.seek(0)
    links = set(gitlinks or ())
    seen, directories, parents = set(), set(), set()
    total = 0
    with tarfile.open(fileobj=archive_file, mode="r:") as archive:
        for member in archive:
            name = source_name(member.name)
            ancestors = PurePosixPath(name).parents
            if (name == "." or name in seen or name in parents or member.size < 0
                    or any(str(p) in links or str(p) in seen for p in ancestors)):
                raise ValueError("duplicate or invalid archive entry")
            seen.add(name)
            parents.update(str(p) for p in ancestors)
            total += member.size
            if source_profile is None and (len(seen) > MAX_SOURCE_FILES or total > MAX_SOURCE_BYTES):
                raise ValueError("source budget exceeded")
            if name in links:
                if not member.isdir() or member.size or member.mode != 0o755 or member.linkname:
                    raise ValueError("invalid gitlink placeholder")
                directories.add(name)
                yield member, None
            elif member.isfile():
                stream = archive.extractfile(member)
                if stream is None:
                    raise ValueError("missing file body")
                with stream:
                    yield member, stream
            else:
                raise ValueError("nonregular archive entry")
    if directories != links:
        raise ValueError("missing gitlink placeholder")


def unpack_source(raw, destination, *, source_profile=None, gitlinks=None) -> None:
    """Extract into a fresh private directory without tar.extractall()."""
    for member, stream in source_members(raw, source_profile=source_profile, gitlinks=gitlinks):
        target = destination / member.name
        if stream is None:
            target.mkdir(parents=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            remaining = member.size
            while remaining:
                data = stream.read(min(65536, remaining))
                if not data:
                    raise ValueError("truncated source")
                output.write(data)
                remaining -= len(data)
        target.chmod(0o755 if member.mode & 0o111 else 0o644)


class LocalComputeTool:
    """Exec-side tool for a future Executor; has no model policy or task recipe.

    Its owner must serialize workspace edits while exporting. Only this trusted
    broker can reach RuntimeClient; an untrusted model receives tool results.
    """

    def __init__(self, manager, client):
        self.manager = manager
        self.client = client

    def submit(self, task, argv, *, cache_epoch="v1"):
        from .local_runtime import request_for
        identity = WorkspaceIdentity(task.project_id, task.noteable_type, task.mr_iid)
        source = export_source(self.manager, identity, task.snapshot.as_dict())
        return self.client.submit(request_for(task, argv, source, cache_epoch=cache_epoch))

    def status(self, run_id):
        return self.client.status(run_id)

    def cancel(self, run_id):
        return self.client.cancel(run_id)

    def logs(self, run_id, **cursor):
        return self.client.logs(run_id, **cursor)
