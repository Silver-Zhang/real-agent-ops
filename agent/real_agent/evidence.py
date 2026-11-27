"""Frozen note-end source, independent of the live worktree and its index.

The archive holds file bytes. For an uninitialized submodule it holds an empty
directory and the manifest binds its foreign commit ID to the trusted MR tree.
Only the manifest published last makes an evidence set complete.
"""
from __future__ import annotations

import base64
from contextlib import nullcontext
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
from pathlib import Path

from .handoff import SourceTarInfo, export_source, source_members, source_name, unpack_source, MAX_ARCHIVE_BYTES
from .source_limits import WORKER_INLINE_PATCH_BYTES, check_source_profile
from .workspace import SnapshotRef
from .local_runtime import _write_json
from .storage import StoragePolicy, available_storage, tree_bytes

MAX_PATCH_BYTES = 1024**2
MAX_MANIFEST_BYTES = 1024**2

archive_lock = threading.Lock()
# Serialize the disk-heavy part of evidence preparation across Worker tasks.
capture_lock = threading.RLock()


def collect_archive(jobs, digest):
    if not digest or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return
    pool = jobs / ".source-archives"
    with archive_lock:
        path = pool / digest
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            path.unlink()
            sync_directory(pool)


def sha(data):
    if isinstance(data, bytes):
        return hashlib.sha256(data).hexdigest()
    data.seek(0)
    digest = hashlib.file_digest(data, "sha256").hexdigest()
    data.seek(0)
    return digest


def _size(data):
    if isinstance(data, bytes):
        return len(data)
    size = data.seek(0, os.SEEK_END)
    data.seek(0)
    return size


def _copy(data, output):
    if isinstance(data, bytes):
        output.write(data)
    else:
        data.seek(0)
        shutil.copyfileobj(data, output, length=1024**2)


def durable_bytes(path, data):
    with Path(path).open("xb") as output:
        _copy(data, output)
        output.flush(); os.fsync(output.fileno())
    sync_directory(Path(path).parent)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def _archive_object(jobs, data):
    """Publish once by digest. Each v1 job keeps its own ordinary file link."""
    pool = jobs / ".source-archives"
    pool.mkdir(mode=0o700, exist_ok=True)
    info = pool.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("private Control archive directory required")
    digest = sha(data)
    size = _size(data)
    path = pool / digest
    if not path.exists():
        if size > available_storage(pool):
            raise ValueError("insufficient disk space for frozen source evidence")
        with tempfile.TemporaryDirectory(dir=pool) as temp:
            draft = Path(temp) / "source.tar"
            with draft.open("xb") as stream:
                os.fchmod(stream.fileno(), 0o400)
                _copy(data, stream)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(draft, path)
                sync_directory(pool)
            except FileExistsError:
                pass
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o777 != 0o400
                or info.st_size != size or hashlib.file_digest(stream, "sha256").hexdigest() != digest):
            raise ValueError("shared source archive failed integrity check")
    return path


def _parse_tree(raw, head, source_profile):
    check_source_profile(source_profile)
    entries, gitlinks, seen = [], {}, set()
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, kind, oid, length = meta.split()
        name = source_name(path.decode())
        if (name == "." or name in seen or len(oid) != len(head) or not re.fullmatch(b"[0-9a-f]+", oid)
                or not oid.strip(b"0")):
            raise ValueError("invalid baseline tree entry")
        seen.add(name)
        if mode == b"160000" and kind == b"commit" and length == b"-" and source_profile == "large-review":
            gitlinks[name] = oid.decode("ascii")
        elif kind == b"blob" and mode in (b"100644", b"100755"):
            size = int(length)
            entries.append((name, mode, oid, size))
        else:
            raise ValueError("baseline contains unsupported Git entries")
    return entries, gitlinks


def baseline_tree(cache, repo, head_sha, source_profile):
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head_sha):
        raise ValueError("full baseline commit required")
    if Path(repo).is_symlink():
        raise ValueError("pinned Git tree unavailable")
    tree = cache._git(["--no-replace-objects", "--git-dir=.", "ls-tree", "-r", "-l", "-z", head_sha],
                      cwd=repo)
    return _parse_tree(tree.stdout.encode(), head_sha, source_profile)


def gitlinks_at(cache, repo, head_sha, *, source_profile="default"):
    """Read foreign commit IDs from the pinned superproject, without resolving them."""
    return baseline_tree(cache, repo, head_sha, source_profile)[1]


def matches_baseline(raw, entries, gitlinks, source_profile, base):
    expected = {name: (mode, oid) for name, mode, oid, _ in entries}
    algorithm = "sha1" if len(base) == 40 else "sha256"
    for member, stream in source_members(raw, source_profile=source_profile, gitlinks=gitlinks):
        if stream is None:
            continue
        mode = b"100755" if member.mode == 0o755 else b"100644"
        blob = hashlib.new(algorithm, f"blob {member.size}\0".encode())
        while chunk := stream.read(1024**2):
            blob.update(chunk)
        if expected.pop(member.name, None) != (mode, blob.hexdigest().encode()):
            return False
    return not expected


def baseline_gitlinks(baseline, *, source_profile="default"):
    return gitlinks_at(baseline.cache, baseline.repo, baseline.mr.head_sha, source_profile=source_profile)


def _baseline_archive(git, entries, gitlinks, output, temp):
    """Serialize committed blobs and empty gitlink placeholders without checkout."""
    entries = sorted(entries)
    if 2 * sum(entry[3] for entry in entries) + 1024 * (len(entries) + len(gitlinks)) > available_storage(temp):
        raise ValueError("insufficient disk space for baseline source evidence")
    with tempfile.TemporaryFile(dir=temp) as blobs:
        git("cat-file", "--batch", stdin=b"".join(oid + b"\n" for _, _, oid, _ in entries), stdout=blobs)
        blobs.seek(0)
        with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name, mode, oid, size in sorted(entries + [(name, b"160000", None, 0) for name in gitlinks]):
                info = SourceTarInfo(name)
                if mode == b"160000":
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    archive.addfile(info)
                    continue
                if blobs.readline().split() != [oid, b"blob", str(size).encode()]:
                    raise ValueError("unexpected baseline blob")
                info.size = size
                info.mode = 0o755 if mode == b"100755" else 0o644
                archive.addfile(info, blobs)
                if blobs.read(1) != b"\n":
                    raise ValueError("incomplete baseline blob")
        if blobs.read(1):
            raise ValueError("unexpected trailing baseline blobs")
    output.seek(0)


def _file_manifest(raw, source_profile, gitlinks):
    files = []
    for member, stream in source_members(raw, source_profile=source_profile, gitlinks=gitlinks):
        if stream is not None:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            files.append({"path": member.name, "size": member.size, "mode": member.mode, "sha256": digest})
    return files


def freeze(manager, identity, directory, *, captured=None):
    snapshot = manager.snapshot(identity).as_dict()
    raw = captured
    if raw is None:
        exported = export_source(manager, identity, snapshot)
        raw = base64.b64decode(exported["archive"], validate=True)
    return _freeze(manager, manager.paths_for(identity).src, identity, directory, snapshot, raw,
                   exact_bytes=captured is not None, current_snapshot=lambda: manager.snapshot(identity).as_dict(),
                   source_profile=None)


def freeze_worker(baseline, identity, directory, *, captured=None, source_profile="default"):
    snapshot = SnapshotRef(head_sha=baseline.mr.head_sha, dirty=False).as_dict()
    return _freeze(baseline.cache, baseline.repo, identity, directory, snapshot, captured,
                   exact_bytes=True, isolated_objects=True, source_profile=source_profile)


def _freeze(cache, repo, identity, directory, snapshot, raw, *, exact_bytes, current_snapshot=None,
            isolated_objects=False, source_profile="default"):
    directory = Path(directory)
    baseline_only = raw is None
    archive_context = tempfile.TemporaryFile(dir=directory) if baseline_only else nullcontext(raw)
    with archive_context as archive, tempfile.TemporaryFile(dir=directory) as patch:
        return _freeze_files(cache, repo, identity, directory, snapshot, archive, patch, baseline_only,
                             exact_bytes, current_snapshot, isolated_objects, source_profile)


def _freeze_files(cache, repo, identity, directory, snapshot, raw, patch, baseline_only,
                  exact_bytes, current_snapshot, isolated_objects, source_profile):
    with tempfile.TemporaryDirectory(prefix="evidence-index-", dir=directory) as temp:
        tree = Path(temp) / "tree"
        tree.mkdir()
        env = os.environ.copy()
        for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_OBJECT_DIRECTORY",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
            env.pop(name, None)
        env.update(GIT_INDEX_FILE=str(Path(temp) / "index"), GIT_OPTIONAL_LOCKS="0",
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_TERMINAL_PROMPT="0")

        if isolated_objects:
            # Captured blobs belong to evidence. Keep them out of the shared cache.
            objects = Path(temp) / "objects"
            info = objects / "info"
            info.mkdir(parents=True)
            (info / "alternates").write_text(str(repo / "objects") + "\n")
            env["GIT_OBJECT_DIRECTORY"] = str(objects)

        def git(*args, stdin=None, stdout=subprocess.PIPE):
            result = subprocess.run([cache.git, "--no-replace-objects", "-C", str(repo),
                                     "--work-tree=" + str(tree), *args],
                                    env=env, stdout=stdout, stderr=subprocess.PIPE, timeout=cache.git_timeout, input=stdin)
            if result.returncode:
                raise ValueError("evidence git operation failed")
            return result.stdout

        head = snapshot["head_sha"]
        gitlinks = {}
        if isolated_objects or baseline_only:
            entries, gitlinks = _parse_tree(git("ls-tree", "-r", "-l", "-z", head), head, source_profile)
            base = {name for name, _, _, _ in entries}
            if baseline_only:
                _baseline_archive(git, entries, gitlinks, raw, temp)
        else:
            base = set(git("ls-tree", "-r", "--name-only", "-z", head).decode().split("\0")) - {""}
        if isolated_objects and 2 * _size(raw) > available_storage(temp):
            raise ValueError("insufficient disk space to verify Worker source evidence")
        unpack_source(raw, tree, source_profile=source_profile, gitlinks=gitlinks)
        files = _file_manifest(raw, source_profile, gitlinks)
        # The disposable index contains only the captured bytes.
        if not exact_bytes:
            git("read-tree", snapshot["head_sha"])
            git("add", "--all", "--force", "--", ".")
        else:
            # Worker bytes must not pass through .gitattributes clean filters,
            # including Git's built-in newline or working-tree encodings.
            git("read-tree", "--empty")
            paths = b"".join(os.fsencode(tree / item["path"]) + b"\n" for item in files)
            index = bytearray()
            if paths:
                oids = git("hash-object", "-w", "--no-filters", "--stdin-paths", stdin=paths).splitlines()
                if len(oids) != len(files):
                    raise ValueError("captured blob count mismatch")
                for item, oid in zip(files, oids):
                    mode = b"100755" if item["mode"] & 0o111 else b"100644"
                    index.extend(mode + b" " + oid + b"\t" + os.fsencode(item["path"]) + b"\0")
            for name, oid in sorted(gitlinks.items()):
                index.extend(b"160000 " + oid.encode("ascii") + b"\t" + os.fsencode(name) + b"\0")
            if index:
                git("update-index", "-z", "--index-info", stdin=index)
        git("diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", snapshot["head_sha"], "--",
            stdout=patch)
        patch_size = _size(patch)
        if not isolated_objects and patch_size > MAX_PATCH_BYTES:
            raise ValueError("patch exceeds evidence limit")
        present = {item["path"] for item in files}
        deleted = []
        with tempfile.TemporaryFile(dir=temp) as removed:
            for name in sorted(base - present):
                removed.seek(0)
                removed.truncate(0)
                git("show", snapshot["head_sha"] + ":" + name, stdout=removed)
                deleted.append({"path": name, "sha256": sha(removed), "size": _size(removed)})
    if current_snapshot is not None and current_snapshot() != snapshot:
        raise ValueError("source changed during evidence freeze")
    if baseline_only and (patch_size or deleted):
        raise ValueError("baseline evidence differs from the confirmed commit")
    patch_digest = sha(patch)
    if exact_bytes and not baseline_only:
        snapshot = {**snapshot, "dirty": bool(patch_size), "patch_sha256": patch_digest, "patch_bytes": patch_size}
    manifest = {"version": 1, "workspace": identity.key, "note": directory.name,
                "snapshot": snapshot, "files": files, "deleted": deleted,
                "source_sha256": sha(raw), "patch_sha256": patch_digest}
    if source_profile == "large-review":
        manifest.update(source_profile=source_profile, gitlinks=gitlinks)
    encoded = json.dumps(manifest, sort_keys=True, allow_nan=False).encode()
    if not isolated_objects and len(encoded) > MAX_MANIFEST_BYTES:
        raise ValueError("manifest exceeds evidence limit")
    if not isolated_objects:
        policy = StoragePolicy()
        needed = _size(raw) + patch_size + len(encoded)
        if needed > available_storage(directory) or (policy.task_bytes is not None and
                tree_bytes(directory, policy.max_entries) + needed > policy.task_bytes):
            raise ValueError("job evidence budget exceeded")
    if isolated_objects:
        with archive_lock:
            os.link(_archive_object(directory.parent, raw), directory / "source.tar", follow_symlinks=False)
        sync_directory(directory)
    else:
        durable_bytes(directory / "source.tar", raw)
    if isolated_objects and patch_size + len(encoded) > available_storage(directory):
        raise ValueError("insufficient disk space for frozen patch and manifest")
    durable_bytes(directory / "changes.patch", patch)
    _write_json(directory / "evidence.json", manifest)
    binding = {"manifest_sha256": sha((directory / "evidence.json").read_bytes()),
               "source_sha256": manifest["source_sha256"], "patch_sha256": patch_digest}
    verify(directory, binding, source_profile=source_profile, expected_gitlinks=gitlinks)
    return snapshot, binding


def verify(directory, binding, *, source_profile="default", expected_gitlinks=None):
    with capture_lock:
        return _verify(directory, binding, source_profile, expected_gitlinks)


def _verify(directory, binding, source_profile, expected_gitlinks):
    worker_evidence = source_profile is not None
    directory = Path(directory)
    with (directory / "evidence.json").open("rb") as source:
        encoded = source.read() if worker_evidence else source.read(MAX_MANIFEST_BYTES + 1)
    if not worker_evidence and len(encoded) > MAX_MANIFEST_BYTES:
        raise ValueError("evidence exceeds read limit")
    if sha(encoded) != binding["manifest_sha256"]:
        raise ValueError("evidence hash mismatch")
    manifest = json.loads(encoded)
    if manifest.get("source_profile", "default") != (source_profile or "default"):
        raise ValueError("evidence source profile mismatch")
    if source_profile == "large-review":
        if (expected_gitlinks is None or manifest.get("gitlinks") != expected_gitlinks
                or any(item["path"] in expected_gitlinks for item in manifest["deleted"])):
            raise ValueError("evidence gitlinks differ from confirmed baseline")
    elif "gitlinks" in manifest or expected_gitlinks:
        raise ValueError("unexpected gitlinks in evidence")
    with (directory / "source.tar").open("rb") as source:
        if (not worker_evidence and _size(source) > MAX_ARCHIVE_BYTES
                or sha(source) != binding["source_sha256"] or binding["source_sha256"] != manifest["source_sha256"]):
            raise ValueError("source evidence hash or size mismatch")
        observed = _file_manifest(source, source_profile, expected_gitlinks)
    with (directory / "changes.patch").open("rb") as diff:
        size = _size(diff)
        if (not worker_evidence and size > MAX_PATCH_BYTES or sha(diff) != binding["patch_sha256"]
                or binding["patch_sha256"] != manifest["patch_sha256"]):
            raise ValueError("patch evidence hash or size mismatch")
        patch = diff.read() if size <= WORKER_INLINE_PATCH_BYTES else None
    if observed != manifest["files"] or not manifest["snapshot"]["complete"]:
        raise ValueError("incomplete evidence manifest")
    return manifest, patch
