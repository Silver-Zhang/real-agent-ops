"""Bounded export from an untrusted Worker tree, without running Git in it."""
import hashlib
import io
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile

from .handoff import SourceTarInfo, source_name
from .source_limits import check_source_profile
from .storage import available_storage


def _raise_walk_error(error):
    raise error


def _git_file(directory, name, limit):
    """Read a bounded regular file relative to an already-open metadata directory."""
    fd = os.open(name, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise ValueError("unsupported Worker Git metadata")
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            raise ValueError("Worker Git metadata changed")
        return data


def _copy_worker_index(git_fd, path, oid_size):
    """Verify and stage the index without reading it all into Control memory."""
    fd = os.open("index", os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY, dir_fd=git_fd)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_size < 12 + oid_size or info.st_size > available_storage(path.parent)):
            raise ValueError("unsupported Worker Git index or insufficient disk space")
        header = stream.read(12)
        if len(header) != 12 or not header.startswith(b"DIRC"):
            raise ValueError("invalid Worker Git index")
        digest = hashlib.new("sha1" if oid_size == 20 else "sha256", header)
        remaining = info.st_size - len(header) - oid_size
        with path.open("xb") as destination:
            destination.write(header)
            while remaining:
                chunk = stream.read(min(remaining, 1024**2))
                if not chunk:
                    raise ValueError("incomplete Worker Git index")
                destination.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            trailer = stream.read(oid_size)
            if trailer != digest.digest() or stream.read(1):
                raise ValueError("invalid Worker Git index")
            destination.write(trailer)


def _worker_head(git_fd):
    head = _git_file(git_fd, "HEAD", 1024).removesuffix(b"\n")
    if not head.startswith(b"ref: "):
        return head
    ref = head[5:]
    if (not ref.startswith(b"refs/heads/") or not re.fullmatch(rb"[a-zA-Z0-9._/-]+", ref)
            or any(part in (b"", b".", b"..") for part in ref.split(b"/"))):
        raise ValueError("unsupported Worker HEAD reference")
    return _git_ref(git_fd, ref)


def _git_ref(git_fd, ref):
    current = os.dup(git_fd)
    parts = ref.split(b"/")
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=current)
            os.close(current)
            current = child
        return _git_file(current, parts[-1], 128).removesuffix(b"\n")
    except FileNotFoundError:
        refs = _git_file(git_fd, "packed-refs", 1024**2).splitlines()
        matches = []
        for line in refs:
            oid, _, name = line.partition(b" ")
            if name == ref:
                matches.append(oid)
        if len(matches) != 1:
            raise ValueError("Worker HEAD is unresolved") from None
        return matches[0]
    finally:
        os.close(current)


def _add_worker_objects(git_fd, destination, oid_length):
    # Give trusted Git access to object files only. Worker alternates, config,
    # replacement refs and commit graphs are excluded from this view.
    objects = Path(f"/proc/{os.getpid()}/fd/{git_fd}/objects")
    if not stat.S_ISDIR(objects.lstat().st_mode):
        raise ValueError("invalid Worker Git object directory")
    for folder in objects.iterdir():
        if folder.name == "pack":
            pattern = rf"pack-[0-9a-f]{{{oid_length}}}\.(pack|idx)"
        elif re.fullmatch(r"[0-9a-f]{2}", folder.name):
            pattern = rf"[0-9a-f]{{{oid_length - 2}}}"
        else:
            continue
        if not stat.S_ISDIR(folder.lstat().st_mode):
            raise ValueError("invalid Worker Git object directory")
        target = destination / folder.name
        target.mkdir()
        for obj in folder.iterdir():
            if not re.fullmatch(pattern, obj.name):
                continue
            info = obj.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("invalid Worker Git object file")
            # The descriptor stays open in the Control process for this check.
            (target / obj.name).symlink_to(obj)


def _published_stash(git, oid, base):
    saved = git("rev-list", "--parents", "-1", oid)
    parents = saved.stdout.decode("ascii").split()[1:]
    if saved.returncode or len(parents) not in (2, 3):
        return False
    previous, index, *untracked = parents
    if (git("merge-base", "--is-ancestor", previous, base).returncode
            or git("rev-list", "--parents", "-1", index).stdout.decode("ascii").split() != [index, previous]):
        return False
    for snapshot in (oid, index, *untracked):
        args = ["--root", snapshot] if snapshot in untracked else [previous, snapshot]
        changed = git("diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--no-renames", *args)
        if changed.returncode:
            return False
        paths = changed.stdout.split(b"\0")[:-1]
        if paths and git("--literal-pathspecs", "diff", "--quiet", "--no-ext-diff", snapshot, base, "--",
                         *map(os.fsdecode, paths)).returncode:
            return False
    return True


def _verify_repository(root_fd, git_dir, base_sha, gitlinks, advance, clean):
    if git_dir is None or not isinstance(base_sha, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base_sha):
        raise ValueError("trusted superproject baseline required")
    git_fd = os.open(".git", os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=root_fd)
    try:
        if advance and _git_ref(git_fd, f"refs/real-agent/advance/{advance}/prepared".encode()) != base_sha.encode():
            raise ValueError("Worker baseline transition is incomplete")
        head = _worker_head(git_fd).decode("ascii")
        if not re.fullmatch(rf"[0-9a-f]{{{len(base_sha)}}}", head):
            raise ValueError("invalid Worker HEAD")
        with tempfile.TemporaryDirectory(prefix="worker-git-") as temporary:
            path = Path(temporary) / "index"
            _copy_worker_index(git_fd, path, len(base_sha) // 2)
            env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
                   "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_OPTIONAL_LOCKS": "0", "GIT_INDEX_FILE": str(path)}
            git = ["/usr/bin/git", "--no-replace-objects", "-c", "core.fsmonitor=false", "--git-dir", str(git_dir)]
            if head != base_sha:
                objects = Path(temporary) / "objects"
                objects.mkdir()
                _add_worker_objects(git_fd, objects, len(head))
                env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(objects)
                result = subprocess.run([*git, "merge-base", "--is-ancestor", base_sha, head],
                                        cwd=temporary, env=env, capture_output=True, timeout=30)
                if result.returncode:
                    raise ValueError("Worker HEAD does not descend from the confirmed baseline")
            result = subprocess.run([*git, "ls-files", "--stage", "--sparse", "-z"],
                                    cwd=temporary, env=env, capture_output=True, timeout=30)
            if clean:
                if head != base_sha or subprocess.run([*git, "diff-index", "--cached", "--quiet", base_sha, "--"],
                        cwd=temporary, env=env, capture_output=True, timeout=30).returncode:
                    raise ValueError("workspace contains local commits or staged changes")
                metadata = Path(f"/proc/self/fd/{git_fd}")
                refs, changes, stash = set(), set(), set()

                def remember(name, oid):
                    if re.fullmatch(r"refs/real-agent/advance/note-[1-9][0-9]*/changes", name):
                        changes.add(oid)
                    elif name in ("refs/stash", "logs/refs/stash"):
                        stash.add(oid)
                    else:
                        refs.add(oid)

                if (metadata / "packed-refs").exists():
                    for line in _git_file(git_fd, "packed-refs", 1024**2).splitlines():
                        if line and not line.startswith((b"#", b"^")):
                            oid, name = line.split(b" ", 1)
                            remember(os.fsdecode(name), oid)
                for folder in ("refs", "logs"):
                    if not os.path.lexists(metadata / folder):
                        continue
                    if (metadata / folder).is_symlink():
                        raise ValueError("unsupported workspace Git metadata")
                    for root, dirs, files in os.walk(metadata / folder, followlinks=False, onerror=_raise_walk_error):
                        for name in (*dirs, *files):
                            if (Path(root) / name).is_symlink():
                                raise ValueError("unsupported workspace Git metadata")
                        parent = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
                        try:
                            for name in files:
                                content = _git_file(parent, name, 1024**2)
                                relative = str((Path(root) / name).relative_to(metadata))
                                if folder == "refs":
                                    remember(relative, content.strip())
                                else:
                                    for line in content.splitlines():
                                        for oid in line.split(b" ", 2)[:2]:
                                            remember(relative, oid)
                        finally:
                            os.close(parent)
                def invoke(*args):
                    return subprocess.run([*git, *args], cwd=temporary, env=env, capture_output=True, timeout=30)

                for oid in (refs | stash | changes) - {base_sha.encode(), b"0" * len(base_sha)}:
                    if not re.fullmatch(rb"[0-9a-f]+", oid) or len(oid) != len(base_sha):
                        raise ValueError("invalid workspace Git reference")
                    if not invoke("merge-base", "--is-ancestor", oid.decode(), base_sha).returncode:
                        continue
                    # A platform-created stash can duplicate published files
                    # without its commit ID appearing in the upstream history.
                    if oid in changes and oid not in refs:
                        if "GIT_ALTERNATE_OBJECT_DIRECTORIES" not in env:
                            objects = Path(temporary) / "objects"
                            objects.mkdir()
                            _add_worker_objects(git_fd, objects, len(head))
                            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(objects)
                        if _published_stash(invoke, oid.decode(), base_sha):
                            continue
                    raise ValueError("workspace contains unpublished Git history")
    finally:
        os.close(git_fd)
    if result.returncode:
        raise ValueError("Worker Git index cannot be verified")
    pins = {}
    for entry in result.stdout.split(b"\0"):
        if not entry:
            continue
        metadata, raw_name = entry.split(b"\t", 1)
        mode, oid, stage = metadata.split()
        if stage != b"0" or gitlinks is not None and mode not in (b"100644", b"100755", b"160000"):
            raise ValueError("unsupported staged Worker entry")
        if mode == b"160000":
            name = source_name(os.fsdecode(raw_name))
            if name in pins:
                raise ValueError("duplicate staged gitlink")
            pins[name] = oid.decode("ascii")
    if gitlinks is not None and pins != gitlinks:
        raise ValueError("Worker Git index disagrees with confirmed gitlinks")


def capture(root, *, expected=None, source_profile="default", gitlinks=None, git_dir=None, base_sha=None,
            advance=None, clean=False, output=None):
    check_source_profile(source_profile)
    has_gitlink_support = source_profile == "large-review"
    if has_gitlink_support and not isinstance(gitlinks, dict):
        raise ValueError("confirmed gitlink inventory required")
    gitlinks = {} if gitlinks is None else gitlinks
    if gitlinks and not has_gitlink_support:
        raise ValueError("gitlinks require the approved source profile")
    seen_links = set()
    archive_output = io.BytesIO() if output is None else output
    archive_output.seek(0)
    archive_output.truncate()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def walk(directory, prefix, archive):
        names = os.listdir(directory)
        if has_gitlink_support:
            # Match Git tree path order, including a file that shares a directory prefix.
            def archive_order(name):
                mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode) and prefix + name not in gitlinks:
                    return name + "/"
                return name
            names.sort(key=archive_order)
        else:
            names.sort()
        for name in names:
            if name == ".git" and not prefix:
                continue
            relative = source_name(prefix + name)
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                fd = os.open(name, flags, dir_fd=directory)
                try:
                    if relative in gitlinks:
                        if os.listdir(fd):
                            raise ValueError("initialized or nonempty gitlink directory")
                        seen_links.add(relative)
                        header = SourceTarInfo(relative)
                        header.type = tarfile.DIRTYPE
                        header.mode = 0o755
                        archive.addfile(header)
                    else:
                        walk(fd, relative + "/", archive)
                finally:
                    os.close(fd)
                continue
            if relative in gitlinks or not stat.S_ISREG(info.st_mode):
                raise ValueError("worker source contains nonregular entries")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("worker source contains unsupported links")
                if output is not None and info.st_size + 1024 > available_storage(output.fileno()):
                    raise ValueError("insufficient disk space for Worker source evidence")
                header = SourceTarInfo(relative)
                header.mode = 0o755 if info.st_mode & 0o111 else 0o644
                header.size = info.st_size
                archive.addfile(header, stream)
                if stream.read(1) or os.fstat(stream.fileno()).st_mtime_ns != info.st_mtime_ns:
                    raise ValueError("Worker file changed during export")

    # Traversal-only ACLs on the private parents permit O_PATH, not a
    # directory listing. Resolve each component without following a link.
    parts = os.path.abspath(root).strip("/").split("/")
    root_fd = os.open("/", os.O_PATH | flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_PATH | flags, dir_fd=root_fd)
            os.close(root_fd)
            root_fd = child
        child = os.open(parts[-1], flags, dir_fd=root_fd)
        os.close(root_fd)
        root_fd = child
        info = os.fstat(root_fd)
        if expected is not None and (info.st_dev, info.st_ino) != expected:
            raise ValueError("Worker repository was replaced during task")
        if git_dir is not None or has_gitlink_support:
            _verify_repository(root_fd, git_dir, base_sha, gitlinks if has_gitlink_support else None,
                               advance, clean)
        with tarfile.open(fileobj=archive_output, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            walk(root_fd, "", archive)
    finally:
        os.close(root_fd)
    if seen_links != set(gitlinks):
        raise ValueError("missing gitlink placeholder")
    archive_output.seek(0)
    return archive_output.getvalue() if output is None else archive_output


def stable_capture(root, *, output=None, **scope):
    if output is not None:
        capture(root, **scope, output=output)
        first_digest = hashlib.file_digest(output, "sha256").digest()
        capture(root, **scope, output=output)
        if first_digest != hashlib.file_digest(output, "sha256").digest():
            raise ValueError("worker source changed during export")
        output.seek(0)
        return output
    first_digest = hashlib.sha256(capture(root, **scope)).digest()
    second = capture(root, **scope)
    if first_digest != hashlib.sha256(second).digest():
        raise ValueError("worker source changed during export")
    return second
