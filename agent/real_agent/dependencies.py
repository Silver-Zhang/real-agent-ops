"""Prepare pinned Git submodules on Control. Only immutable source trees reach Docker."""
from __future__ import annotations

import hashlib
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from urllib.parse import urljoin, urlsplit

from .deployment import mr_path
from .evidence import durable_bytes, sync_directory
from .storage import available_storage


from .deployment import SETTINGS

CACHE_ROOT = Path(SETTINGS["DEPENDENCIES"])
OID = re.compile(r"[0-9a-f]{40}")
KEY = re.compile(r"[0-9a-f]{64}")
# Docker --mount uses CSV. Keep destinations unambiguous across Git, Docker and OCI.
COMPONENT = re.compile(r"[A-Za-z0-9_.+-][A-Za-z0-9_.+ -]*")
PACKAGE_URL = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?/(?:[A-Za-z0-9_+.@~-]+/)*[A-Za-z0-9_+.@~-]*")


def check_package_url(url):
    if (not isinstance(url, str) or len(url) > 2048 or not PACKAGE_URL.fullmatch(url)
            or any(part in (".", "..") for part in urlsplit(url).path.split("/"))):
        raise ValueError("expected a canonical HTTPS software source")


def check_package_sources(sources):
    if not isinstance(sources, list) or not sources:
        raise ValueError("expected a list of approved software sources")
    for prefix in sources:
        check_package_url(prefix)
        if not prefix.endswith("/"):
            raise ValueError("software source must identify a directory")


def package_directory(key, policy, root=CACHE_ROOT):
    if not isinstance(policy, str) or not KEY.fullmatch(policy):
        raise ValueError("invalid software source policy")
    return root / mr_path(key) / "packages" / policy


def check_path(path):
    if (not isinstance(path, str) or len(path) > 1024 or any(
            not COMPONENT.fullmatch(part) or part.lower() in (".", "..", ".git")
            for part in path.split("/"))):
        raise ValueError("invalid submodule path")
    return path


def check_remotes(remotes, parent):
    if not isinstance(remotes, dict) or not remotes:
        raise ValueError("approved submodule repositories required")
    for source, mirror in remotes.items():
        for url in (source, mirror):
            if not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?/(?:[\w.+-]+/)*[\w.+-]+", url, re.ASCII):
                raise ValueError("invalid submodule repository")
            check_path(urlsplit(url).path[1:])
        if urlsplit(mirror).netloc != urlsplit(parent).netloc:
            raise ValueError("submodule mirror must use the project GitLab host")


class DependencyCache:
    def __init__(self, baseline, remote, remotes, *, root=CACHE_ROOT, package_sources=()):
        self.baseline = baseline
        self.remote, self.remotes = remote, remotes
        self.project = root / str(baseline.mr.project_id)
        self.package_sources = tuple(sorted(set(package_sources)))
        self.package_policy = hashlib.sha256("\n".join(self.package_sources).encode()).hexdigest()

    def ensure_project(self):
        # Only Control writes here. A default ACL grants Runtime read/traverse.
        parent = self.project.parent
        if (parent.resolve(strict=True) != parent or not parent.is_dir()
                or parent.stat().st_uid != os.getuid() or parent.stat().st_mode & 0o027):
            raise ValueError("dependency cache is not provisioned")
        self.project.mkdir(mode=0o750, exist_ok=True)
        if (self.project.is_symlink() or self.project.stat().st_uid != os.getuid()
                or self.project.stat().st_mode & 0o027):
            raise ValueError("unsafe project dependency cache")

    def prepare(self, deadline, cancelled):
        """Fetch only missing (remote, commit) pairs."""
        self.deadline, self.cancelled = deadline, cancelled
        self.check_time()
        self.ensure_project()
        manifest = {}

        def visit(repo_url, links, prefix, ancestors):
            for path, (declared, oid) in sorted(links.items()):
                self.check_time()
                if not OID.fullmatch(oid):
                    raise ValueError("invalid cached gitlink")
                if declared.startswith(("./", "../")):
                    declared = urljoin(repo_url + "/", declared)
                mirror = self.remotes.get(declared)
                if mirror is None:
                    raise ValueError("submodule repository is not approved")
                key = hashlib.sha256(f"{mirror}\n{oid}".encode()).hexdigest()
                dest = check_path(prefix + path)
                if key in ancestors:
                    raise ValueError("unsupported recursive submodule graph")
                children = self.snapshot(key, mirror, oid)
                manifest[dest] = {"source": declared, "repository": mirror, "commit": oid, "key": key}
                visit(declared, children, dest + "/", ancestors | {key})

        visit(self.remote, self.links(self.baseline.repo, self.baseline.mr.head_sha), "", set())
        return manifest

    def check_time(self):
        if self.cancelled.is_set() or time.monotonic() >= self.deadline:
            raise ValueError("dependency preparation interrupted")

    def git(self, directory, *args):
        self.check_time()
        env = {**os.environ, "GIT_ALLOW_PROTOCOL": "https", "GIT_TERMINAL_PROMPT": "0",
               "GIT_ASKPASS": "/bin/false", "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}
        for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                     "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
            env.pop(name, None)
        cmd = [self.baseline.cache.git, "-c", "core.hooksPath=/dev/null", "-c", "pack.threads=1",
               "-c", "fetch.fsckObjects=true", "-c", "http.followRedirects=false", "-c", "fetch.recurseSubmodules=false", *args]
        return self.run(directory, cmd, env, "pinned submodule Git operation failed")

    def run(self, directory, cmd, env, error):
        with subprocess.Popen(cmd, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True) as proc:
            try:
                while True:
                    self.check_time()
                    try:
                        out, _ = proc.communicate(timeout=min(.5, max(.01, self.deadline - time.monotonic())))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except BaseException:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
            if proc.returncode:
                raise ValueError(error)
            return out

    def package_view(self, key):
        self.ensure_project()
        view = package_directory(key, self.package_policy, self.project.parent)
        if not self.package_sources or not view.is_relative_to(self.project):
            raise ValueError("software downloads are not enabled for this MR")
        for directory in [*reversed(view.parents), view]:
            if directory != self.project and directory.is_relative_to(self.project):
                directory.mkdir(mode=0o750, exist_ok=True)
                info = directory.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o027:
                    raise ValueError("unsafe software cache")
        return view

    def fetch_package(self, key, url, expected, deadline, cancelled):
        check_package_url(url)
        if url.endswith("/") or not any(url.startswith(prefix) for prefix in self.package_sources):
            raise ValueError("artifact outside approved software sources")
        if expected is not None and (not isinstance(expected, str) or not KEY.fullmatch(expected)):
            raise ValueError("invalid package SHA256")
        self.deadline, self.cancelled = deadline, cancelled
        self.check_time()
        view = self.package_view(key)
        origin = hashlib.sha256(url.encode()).hexdigest()
        filename = url.rsplit("/", 1)[-1]
        parent = view / origin
        first = parent / "first-version"
        if expected is None and first.is_symlink():
            expected = os.readlink(first)
            if not KEY.fullmatch(expected):
                raise ValueError("invalid cached software identity")

        def result(sha):
            return {"url": url, "sha256": sha, "path": f"/ra-packages/{origin}/{sha}/{filename}"}

        def digest(path):
            checksum = hashlib.sha256()
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    self.check_time()
                    checksum.update(chunk)
            return checksum.hexdigest()

        if expected and (cached := parent / expected / filename).exists():
            if digest(cached) != expected:
                raise ValueError("cached software checksum mismatch")
            return result(expected)
        with tempfile.TemporaryDirectory(dir=self.project, prefix=".download-") as temp:
            stage = Path(temp)
            file = stage / filename
            available = available_storage(stage)
            if not available:
                raise ValueError("insufficient disk space for a software download")
            # Read trust roots from the host. Never inherit credentials, proxy or curl configuration.
            env = {name: os.environ[name] for name in ("CURL_CA_BUNDLE",) if name in os.environ}
            timeout = ["--max-time", str(max(.01, deadline - time.monotonic()))] if math.isfinite(deadline) else []
            code = self.run(stage, ["/usr/bin/curl", "--disable", "--silent", "--fail", "--proto", "=https",
                                    "--noproxy", "*", *timeout,
                                    "--max-filesize", str(available), "--output", str(file), "--write-out", "%{http_code}",
                                    "--", url], env, "approved artifact download failed")
            if code != b"200":
                raise ValueError("expected direct artifact response")
            sha = digest(file)
            if expected and sha != expected:
                raise ValueError("downloaded software checksum mismatch")
            parent.mkdir(mode=0o750, exist_ok=True)
            target = parent / sha
            if target.exists():
                if digest(target / filename) != sha:
                    raise ValueError("cached software checksum mismatch")
            else:
                file.chmod(0o640)
                with file.open("rb") as stream:
                    os.fsync(stream.fileno())
                stage.chmod(0o750)
                sync_directory(stage)
                self.check_time()
                stage.rename(target)
                sync_directory(parent)
                sync_directory(view)
            if not first.is_symlink():
                first.symlink_to(sha)
                sync_directory(parent)
            return result(sha)

    def links(self, repo, oid):
        # ls-tree lists only the current repository, never expands gitlinks.
        listing = self.git(repo, "ls-tree", "-r", "-z", oid)
        pins = {}
        for record in listing.split(b"\0"):
            if record.startswith(b"160000 "):
                header, raw = record.split(b"\t", 1)
                pin = header.split()[2].decode("ascii")
                if not OID.fullmatch(pin):
                    raise ValueError("unsupported gitlink identity")
                pins[check_path(raw.decode())] = pin
        if not pins:
            return {}
        raw = self.git(repo, "config", "--no-includes", "--null", "--blob", oid + ":.gitmodules",
                       "--get-regexp", r"^submodule\..*\.(url|path)$")
        settings = {}
        for item in raw.rstrip(b"\0").split(b"\0"):
            field, value = item.decode().split("\n", 1)
            name, prop = field.rsplit(".", 1)
            section = settings.setdefault(name, {})
            if prop in section:
                raise ValueError("duplicate submodule property")
            section[prop] = value
        result = {}
        for entry in settings.values():
            path = check_path(entry["path"])
            if path in pins:
                if path in result:
                    raise ValueError("ambiguous submodule registration")
                result[path] = (entry["url"], pins[path])
        if result.keys() != pins.keys():
            raise ValueError("unregistered gitlink")
        return result

    def snapshot(self, key, url, oid):
        locks = self.project.parent / ".locks"
        locks.mkdir(mode=0o700, exist_ok=True)
        info = locks.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("unsafe dependency lock directory")
        with (locks / (self.project.name + "-" + key)).open("a+") as lock:
            while True:
                self.check_time()
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self.cancelled.wait(.1)
            return self._snapshot(key, url, oid)

    def _snapshot(self, key, url, oid):
        target = self.project / key
        if target.exists():
            if target.is_symlink() or not (target / "tree").is_dir():
                raise ValueError("incomplete dependency cache")
            record = json.loads((target / "manifest.json").read_bytes())
            if (record["repository"], record["commit"]) != (url, oid):
                raise ValueError("dependency cache identity mismatch")
            return record["children"]
        with tempfile.TemporaryDirectory(dir=self.project, prefix=".prepare-") as temp:
            stage = Path(temp)
            repo, tree = stage / "git", stage / "tree"
            repo.mkdir()
            self.git(repo, "init", "--bare", "--quiet")
            self.git(repo, "fetch", "--no-tags", "--depth=1", "--no-recurse-submodules", url, oid)
            if self.git(repo, "rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip() != oid:
                raise ValueError("submodule commit mismatch")
            children = self.links(repo, oid)
            tree.mkdir()
            # Keep Git metadata, credentials and hooks outside the published tree.
            self.git(repo, "--work-tree=" + str(tree), "read-tree", "--reset", "-u", oid)
            for directory, dirs, files in os.walk(tree, topdown=False):
                self.check_time()
                Path(directory).chmod(0o750)
                for name in dirs + files:
                    path = Path(directory, name)
                    mode = path.lstat().st_mode
                    if stat.S_ISLNK(mode):
                        if os.path.isabs(os.readlink(path)) or not path.resolve().is_relative_to(tree):
                            raise ValueError("external submodule symlink")
                    elif stat.S_ISREG(mode):
                        path.chmod(0o750 if mode & 0o100 else 0o640)
                        with path.open("rb") as stream:
                            os.fsync(stream.fileno())
                sync_directory(Path(directory))
            shutil.rmtree(repo)
            record = stage / "manifest.json"
            durable_bytes(record, json.dumps({"repository": url, "commit": oid, "children": children},
                                            sort_keys=True).encode())
            stage.chmod(0o750)
            self.check_time()
            sync_directory(stage)
            stage.rename(target)
            sync_directory(self.project)
            return children


def mount_paths(project, mounts, root=CACHE_ROOT):
    """The RPC carries project-local object keys, never arbitrary host paths."""
    if not isinstance(mounts, dict) or not re.fullmatch(r"[1-9][0-9]{0,14}", project):
        raise ValueError("invalid dependency mounts")
    result = {}
    for path, key in mounts.items():
        check_path(path)
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise ValueError("invalid dependency key")
        result["/workspace/" + path] = str(root / project / key / "tree")
    return result
