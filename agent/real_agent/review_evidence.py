"""Build a review view from immutable commit objects, independent of the mutable checkout."""
import errno
import json
import os
import selectors
from pathlib import Path
import re
import subprocess
import tempfile
import time

MAX_FILES = 240
MAX_PATCH_BYTES = 4 * 1024**2
MAX_BLOB_BYTES = 2 * 1024**2
MAX_SOURCE_BYTES = 48 * 1024**2
MAX_HEAD_FILES = 5000
MAX_ANCHORS = 80_000
SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
HUNK = re.compile(rb"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def checked_refs(refs, head):
    if not isinstance(refs, dict):
        raise ValueError("missing MR diff references")
    values = {key: refs.get(key) for key in ("base_sha", "start_sha", "head_sha")}
    if (not all(isinstance(value, str) and SHA.fullmatch(value) for value in values.values())
            or len({len(value) for value in values.values()}) != 1 or values["head_sha"] != head):
        raise ValueError("invalid original MR diff references")
    return values


def git_bytes(repo, args, deadline, limit, *, input_data=b""):
    command = ["git", "--no-replace-objects", "--literal-pathspecs", "-c", "core.fsmonitor=false",
               "-c", "core.quotePath=false", "-C", str(repo), *args]
    # Bound the producer while it is running, including unusually large Git patches.
    with tempfile.TemporaryFile() as stream:
        stream.write(input_data)
        stream.seek(0)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_NOSYSTEM": "1"}
        with subprocess.Popen(command, stdin=stream, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              env=env) as child:
            try:
                data = bytearray()
                with selectors.DefaultSelector() as events:
                    events.register(child.stdout, selectors.EVENT_READ)
                    while True:
                        timeout = None if deadline is None else max(0, deadline - time.monotonic())
                        if not events.select(timeout) or (deadline is not None and time.monotonic() >= deadline):
                            raise subprocess.TimeoutExpired("review evidence", timeout)
                        chunk = os.read(child.stdout.fileno(), min(limit + 1 - len(data), 65536))
                        if not chunk:
                            break
                        data.extend(chunk)
                        if len(data) > limit:
                            return None
                timeout = None if deadline is None else max(0, deadline - time.monotonic())
                if child.wait(timeout):
                    raise subprocess.CalledProcessError(child.returncode, command)
                return bytes(data)
            finally:
                if child.poll() is None:
                    child.kill()


def pinned_repo(root, refs, deadline, *, objects):
    # Borrow only the object database. A fresh Git directory and pinned index keep
    # mutable workspace attributes/configuration out of the review diff.
    head = refs["head_sha"]
    repo = root / "objects.git"
    object_format = "sha256" if len(head) == 64 else "sha1"
    git_bytes(root, ["init", "--quiet", "--bare", "--template=", f"--object-format={object_format}",
                     str(repo)], deadline, 0)
    if not objects.is_dir() or "\n" in str(objects):
        raise ValueError("missing Worker object database")
    (repo / "objects/info/alternates").write_text(str(objects) + "\n")
    # Control already verified ancestry. Only the two endpoint commits and
    # snapshots are present here, so their parents are explicitly shallow.
    endpoints = list(dict.fromkeys([refs["base_sha"], head]))
    (repo / "shallow").write_text("\n".join(endpoints) + "\n", encoding="ascii")
    for commit in endpoints:
        if git_bytes(repo, ["cat-file", "-t", commit], deadline, 16) != b"commit\n":
            raise ValueError("review endpoint is not a commit")
    git_bytes(repo, ["update-ref", "--no-deref", "HEAD", head], deadline, 0)
    git_bytes(repo, ["read-tree", head], deadline, 0)
    return repo


def safe_path(raw):
    path = raw.decode("utf-8", "surrogateescape")
    if (any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in path)
            or any(part in ("", ".", "..", ".git") for part in path.split("/"))):
        return None
    return path


class ViewBudget:
    """Reserve a third of the available blocks and inodes for the snapshot."""
    def __init__(self, root):
        fs = os.statvfs(root)
        self.block = fs.f_frsize or fs.f_bsize or 4096
        self.blocks = min(fs.f_bavail // 3, MAX_SOURCE_BYTES // self.block)
        self.inodes = fs.f_favail // 3 if fs.f_files else None
        self.root = root
        self.directories = {root}
        self.files = {}

    def reserve(self, path, size=0, *, directory=False):
        # One metadata block per new entry also covers empty files and hardlinks.
        # Account for each missing parent once, even across pending blob batches.
        if self.root not in path.parents:
            raise ValueError("material allocation outside snapshot")
        parent = path if directory else path.parent
        parents = []
        while parent not in self.directories:
            parents.append(parent)
            parent = parent.parent
        content = 0 if directory else (size + self.block - 1) // self.block
        entries = len(parents) + int(not directory and path not in self.files)
        blocks = entries + max(0, content - self.files.get(path, 0))
        if blocks > self.blocks or (self.inodes is not None and entries > self.inodes):
            return False
        self.blocks -= blocks
        if self.inodes is not None:
            self.inodes -= entries
        self.directories.update(parents)
        if not directory:
            self.files[path] = content
        return True


def write_blob_batch(repo, deadline, root, group):
    # The known size and object id from ls-tree bind each response to its requested path.
    data = git_bytes(repo, ["cat-file", "--batch"], deadline, sum(size + 128 for _, _, size in group),
                     input_data=b"".join(oid + b"\n" for _, oid, _ in group))
    if data is None:
        raise ValueError("Git object batch exceeded verified sizes")
    pos = 0
    for name, oid, size in group:
        line_end = data.index(b"\n", pos)
        if data[pos:line_end].split() != [oid, b"blob", str(size).encode()]:
            raise ValueError("Git object batch mismatch")
        pos = line_end + 1
        blob = data[pos:pos + size]
        pos += size
        if data[pos:pos+1] != b"\n":
            raise ValueError("truncated Git object")
        pos += 1
        if b"\0" not in blob:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(blob)


def head_sources(repo, head, deadline, root, changed, budget):
    if not budget.reserve(root, directory=True):
        return ["临时材料预算不足，未展开提交源码树。"]
    root.mkdir()
    raw = git_bytes(repo, ["ls-tree", "--full-tree", "-l", "-r", "-z", head], deadline, MAX_PATCH_BYTES)
    if raw is None:
        return ["提交的文件清单超过限制，未展开完整源码树。"]
    peers = {str(Path(name).parent) for name in changed}
    rows = []
    limited = False
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        info, raw_name = entry.split(b"\t", 1)
        mode, kind, oid, size = info.split()
        name = safe_path(raw_name)
        if not name or mode not in (b"100644", b"100755") or kind != b"blob":
            continue
        if name in changed:
            path = root / name
            if not budget.reserve(path):
                limited = True
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            os.link(changed[name], path)
            continue
        rows.append((name, oid, int(size)))
    # Under a budget prefer unchanged neighboring code (callers, headers, and tests).
    rows.sort(key=lambda row: (str(Path(row[0]).parent) not in peers, row[0]))
    group, group_size, count = [], 0, 0
    for name, oid, size in rows:
        if size > MAX_BLOB_BYTES or count >= MAX_HEAD_FILES or not budget.reserve(root / name, size):
            limited = True
            continue
        group.append((name, oid, size))
        count += 1
        group_size += size
        if group_size >= MAX_BLOB_BYTES or len(group) == 250:
            write_blob_batch(repo, deadline, root, group)
            group, group_size = [], 0
    if group:
        write_blob_batch(repo, deadline, root, group)
    return ["提交源码树受文件数或大小限制，部分未改动文件没有展开。"] if limited else []


def changed_lines(patch):
    """Index changed lines in one Git patch, retaining the actual committed text."""
    old = new = None
    for row in patch.split(b"\n"):
        match = HUNK.match(row)
        if match:
            old, new = (int(n) for n in match.groups())
        elif old is not None:
            kind = row[:1]
            if kind in (b"-", b"+"):
                side, line = ("old", old) if kind == b"-" else ("new", new)
                yield side, line, row[1:].decode("utf-8", "replace")[:1000]
            if kind in (b" ", b"-"):
                old += 1
            if kind in (b" ", b"+"):
                new += 1
            if kind not in (b" ", b"-", b"+", b"\\"):
                old = new = None


def make_view(root, refs, deadline, *, repo):
    before, head = refs["base_sha"], refs["head_sha"]
    between = [before, head]
    raw = git_bytes(repo, ["diff", "--raw", "-z", "--no-abbrev", "--find-renames", *between],
                    deadline, MAX_PATCH_BYTES)
    if raw is None:
        raise ValueError("change manifest exceeds review limit")
    entries = iter(raw.rstrip(b"\0").split(b"\0") if raw else [])
    manifest, anchors, limitations, changed = [], {}, set(), {}
    budget = ViewBudget(root)
    manifest_path = root / "manifest.json"
    manifest_size = 2  # Opening and closing brackets; use the same separators on write.
    if not budget.reserve(manifest_path, manifest_size):
        raise OSError(errno.ENOSPC, "insufficient snapshot space for review manifest")
    patch_budget = MAX_PATCH_BYTES
    for number, record in enumerate(entries, start=1):
        if number > MAX_FILES:
            limitations.add(f"变更文件超过 {MAX_FILES} 个，仅完成前 {MAX_FILES} 个文件的材料准备。")
            break
        old_mode, new_mode, old_blob, new_blob, status = record.decode("ascii").split()
        old_mode = old_mode.lstrip(":")
        old_path = safe_path(next(entries))
        new_path = safe_path(next(entries)) if status.startswith(("C", "R")) else old_path
        if not old_path or not new_path:
            limitations.add("部分路径无法安全表示，已跳过这些文件。")
            continue
        folder = root / str(number)
        entry = {"directory": str(number), "old_path": old_path, "new_path": new_path, "status": status}
        manifest_size += len(json.dumps(entry, ensure_ascii=False).encode()) + (2 if manifest else 0)
        if not budget.reserve(manifest_path, manifest_size) or not budget.reserve(folder, directory=True):
            limitations.add("临时材料预算不足，未能展开其余变更文件。")
            break
        folder.mkdir()
        manifest.append(entry)
        paths = list(dict.fromkeys([old_path, new_path]))
        patch = git_bytes(repo, ["diff", "--find-renames", "--no-ext-diff", "--no-textconv", "--no-color",
                           "--unified=3", *between, "--", *paths], deadline, patch_budget) if patch_budget else None
        if patch is None or patch.count(b"\ndiff --git ") > 0 or not budget.reserve(folder / "patch", len(patch)):
            limitations.add("部分文件的补丁超过容量限制或无法唯一定位，未纳入行内审查。")
        else:
            patch_budget -= len(patch)
            (folder / "patch").write_bytes(patch)
            for side, line, snippet in changed_lines(patch):
                if len(anchors) >= MAX_ANCHORS:
                    limitations.add("变更行数超过行内定位容量限制，部分行仅可查看补丁。")
                    break
                path = new_path if side == "new" else old_path
                anchors[path, side, line] = (old_path, new_path, snippet)
        for mode, blob, label in ((old_mode, old_blob, "before"), (new_mode, new_blob, "after")):
            if mode == "000000":
                continue
            if mode == "160000":
                limitations.add("子模块仅核对 Git 对象指针，未审查子模块内部源码。")
                continue
            size = int(git_bytes(repo, ["cat-file", "-s", blob], deadline, 32))
            if size > MAX_BLOB_BYTES or not budget.reserve(folder / label, size):
                limitations.add("部分文件超过源码材料容量限制，仅提供可保留的补丁。")
                continue
            data = git_bytes(repo, ["cat-file", "blob", blob], deadline, size)
            if b"\0" in data:
                limitations.add("二进制内容未作逐行审查。")
                continue
            # Store even symlinks as plain data, never as live filesystem links.
            (folder / label).write_bytes(data)
            if label == "after" and mode in ("100644", "100755"):
                changed[new_path] = folder / label
    limitations.update(head_sources(repo, head, deadline, root / "source", changed, budget))
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return anchors, sorted(limitations)
