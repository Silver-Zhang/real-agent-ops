#!/usr/bin/env python3
"""Resolve and maintain SHA-256 locked CLI assets and their rehearsal scratch."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import time
from urllib.parse import quote
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler


REGISTRY = "https://registry.npmjs.org/"
CLAUDE_RELEASES = "https://downloads.claude.ai/claude-code-releases"
PACKAGES = {
    "opencode": ("opencode-ai", "latest", "opencode-linux-x64-baseline", "package/bin/opencode"),
    "claude": ("@anthropic-ai/claude-code", "latest", "@anthropic-ai/claude-code-linux-x64", "package/claude"),
}
SCRATCH_NAMES = {
    "incoming": re.compile(r"ci-[a-z0-9_]{8}"),
    "release": re.compile(r"\.prepare\.[A-Za-z0-9]{8}|trusted-stage-[a-z0-9_]{8}"),
    "deployment": re.compile(r"(?:switch|bootstrap)-[a-z0-9_]{8}"),
    "cli": re.compile(r"tmp[a-z0-9_]{8}"),
    "runner": re.compile(r"ra-ci-(?:oci|smoke|cli)\.[0-9]+"),
}
STALE_SECONDS = 24 * 60 * 60


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def open_registry(path):
    # These public endpoints are canonical and need neither proxy credentials nor redirects.
    return build_opener(ProxyHandler({}), NoRedirect()).open(REGISTRY + path, timeout=30)


def read_package(package, selector):
    with open_registry(f"{quote(package, safe='@')}/{selector}") as response:
        data = json.load(response)
    if data["name"] != package:
        raise ValueError("npm metadata describes a different package")
    return data


def version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value):
        raise ValueError("expected a numeric CLI version")
    return tuple(map(int, value.split(".")))


def sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def download_platform(tool, version, directory):
    _, _, package, member = PACKAGES[tool]
    metadata = read_package(package, version)
    if metadata["version"] != version:
        raise ValueError("npm platform package version does not match")
    dist = metadata["dist"]
    path = f"{package}/-/{package.rsplit('/', 1)[-1]}-{version}.tgz"
    url = REGISTRY + path
    if dist["tarball"] != url:
        raise ValueError("npm platform archive does not use its canonical URL")
    algorithm, separator, digest = dist["integrity"].partition("-")
    if algorithm != "sha512" or not separator:
        raise ValueError("npm platform archive is missing SHA-512 integrity")
    expected = base64.b64decode(digest, validate=True)
    if len(expected) != hashlib.sha512().digest_size:
        raise ValueError("invalid npm platform SHA-512 integrity")

    archive = directory / "platform.tgz"
    with open_registry(path) as response, archive.open("wb") as output:
        shutil.copyfileobj(response, output)
    with archive.open("rb") as source:
        if hashlib.file_digest(source, "sha512").digest() != expected:
            raise ValueError("npm platform archive does not match its integrity digest")

    binary = directory / tool
    with tarfile.open(archive, "r|gz") as packed:
        for entry in packed:
            if entry.name != member:
                continue
            if binary.exists() or not entry.isreg():
                raise ValueError("npm platform archive does not contain one regular CLI binary")
            with packed.extractfile(entry) as source, binary.open("wb") as output:
                shutil.copyfileobj(source, output)
    if not binary.is_file():
        raise ValueError("npm platform archive does not contain one regular CLI binary")
    return binary, url, sha256(archive)


def publish_binary(binary, cache, tool, digest):
    target = cache / f"{tool}-{digest}"
    binary.chmod(0o555)
    binary.replace(target)
    return target


def matches_binary(path, digest):
    return (not path.is_symlink() and path.is_file()
            and os.access(path, os.X_OK) and sha256(path) == digest)


def ensure(tool, lock, cache, prefer=None):
    version = lock["version"]
    version_tuple(version)
    digest = lock["binary_sha256"]
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("invalid binary SHA-256 in CLI lock")
    if prefer:
        preferred = Path(prefer).resolve()
        if matches_binary(preferred, digest):
            return preferred
    cache = Path(cache).resolve()
    target = cache / f"{tool}-{digest}"
    if matches_binary(target, digest):
        return target

    cache.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=cache) as work:
        binary, archive_url, archive_digest = download_platform(tool, version, Path(work))
        if lock.get("archive_url") == archive_url and lock["archive_sha256"] != archive_digest:
            raise ValueError("npm platform archive does not match the CLI lock")
        if sha256(binary) != digest:
            raise ValueError("downloaded binary does not match the CLI lock")
        return publish_binary(binary, cache, tool, digest)


def discover_lock(tool, current, cache):
    package, channel, platform, _ = PACKAGES[tool]
    metadata = read_package(package, channel)
    version = metadata["version"]
    if version_tuple(version) <= version_tuple(current["version"]):
        return None
    if metadata["optionalDependencies"][platform] != version:
        raise ValueError("npm release does not declare the expected platform package")

    cache = Path(cache).resolve()
    cache.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=cache) as work:
        binary, archive_url, archive_digest = download_platform(tool, version, Path(work))
        digest = sha256(binary)
        publish_binary(binary, cache, tool, digest)

    lock = {"version": version}
    if tool == "claude":
        upstream = f"{CLAUDE_RELEASES}/{version}"
        lock.update(platform="linux-x64", manifest_url=f"{upstream}/manifest.json",
                    binary_url=f"{upstream}/linux-x64/claude")
    lock.update(archive_url=archive_url, archive_sha256=archive_digest, binary_sha256=digest)
    return lock


def prune_cache(cache, lock_dirs, keep_paths, *, apply=False):
    if not os.path.lexists(cache):
        return
    if cache.is_symlink() or not cache.is_dir():
        raise ValueError("CLI cache must be a directory, not a symlink")
    keep = {Path(path).resolve() for path in keep_paths}
    for folder in lock_dirs:
        for tool in PACKAGES:
            lock = folder / f"{tool}.lock.json"
            if tool == "claude" and not lock.exists():
                continue  # Releases before Claude Code shipped only the OpenCode lock.
            digest = json.loads(lock.read_text())["binary_sha256"]
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError(f"invalid cached CLI lock: {lock}")
            keep.add(cache.resolve() / f"{tool}-{digest}")
    candidates = []
    for path in sorted(cache.resolve().iterdir()):
        info = path.lstat()
        if (not re.fullmatch(r"(?:opencode|claude)-[0-9a-f]{64}", path.name)
                or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or any(path.is_relative_to(location) for location in keep)):
            continue
        candidates.append(path)
    if not candidates:
        return
    active = {Path(name) for name in scratch_references()}
    for path in candidates:
        if path in active:
            print(f"Retained active CLI cache entry: {path.name}")
            continue
        if apply:
            path.unlink()
        print(f"{'Removed' if apply else 'Can remove'} CLI cache entry: {path.name}")


def scratch_references():
    """Return mounts and open paths. A vanished or inaccessible process can be skipped."""
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        for path in fields[3:5]:
            yield re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), path)
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            entries = (proc / "cwd", proc / "root", proc / "exe", *(proc / "fd").iterdir())
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        for entry in entries:
            try:
                yield os.readlink(entry).removesuffix(" (deleted)")
            except (FileNotFoundError, PermissionError, ProcessLookupError):
                continue


def remove_scratch(path, kind):
    if kind == "runner" and path.name.startswith("ra-ci-oci."):
        # Rootless overlay files can be owned by the Runner's subordinate IDs.
        for store in sorted(path.glob("ra-oci.*")):
            if not (store / "store").is_dir():
                continue
            states = subprocess.check_output(
                ["podman", "--root", str(store / "store"), "--runroot", str(store / "run"),
                 "ps", "--all", "--format", "{{.State}}"], text=True,
            ).split()
            if set(states) - {"exited", "stopped"}:
                return False
        command = ["podman", "unshare", "rm"]
    else:
        command = ["rm"]
    subprocess.run([*command, "-rf", "--one-file-system", "--", str(path)], check=True)
    return not path.exists()


def prune_scratch(parent, kind, *, apply=False):
    if not os.path.lexists(parent):
        return
    if parent.is_symlink() or not parent.is_dir():
        raise ValueError("scratch parent must be a directory, not a symlink")
    parent = parent.resolve()
    cutoff = time.time() - STALE_SECONDS
    candidates = []
    for path in sorted(parent.iterdir()):
        if not SCRATCH_NAMES[kind].fullmatch(path.name):
            continue
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and info.st_mtime < cutoff:
            candidates.append(path)
    if not candidates:
        return
    protected = set()
    for name in scratch_references():
        mount = Path(name)
        if mount.is_absolute() and mount.is_relative_to(parent) and mount != parent:
            protected.add(parent / mount.relative_to(parent).parts[0])
    for path in candidates:
        if path in protected:
            print(f"Retained active scratch directory: {path}")
            continue
        if apply and not remove_scratch(path, kind):
            print(f"Retained active scratch directory: {path}")
            continue
        print(f"{'Removed' if apply else 'Can remove'} scratch directory: {path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    asset = commands.add_parser("ensure", help="print the path of the locked CLI binary")
    asset.add_argument("tool", choices=PACKAGES)
    asset.add_argument("lockfile", type=Path)
    asset.add_argument("cache", type=Path)
    asset.add_argument("--prefer", type=Path)
    prune = commands.add_parser("prune", help="remove unreferenced locked CLI binaries")
    prune.add_argument("cache", type=Path)
    prune.add_argument("--lock-dir", action="append", type=Path, required=True)
    prune.add_argument("--keep", action="append", type=Path, default=[])
    prune.add_argument("--apply", action="store_true")
    scratch = commands.add_parser("prune-scratch", help="remove abandoned managed directories older than a day")
    scratch.add_argument("parent", type=Path)
    scratch.add_argument("kind", choices=SCRATCH_NAMES)
    scratch.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "prune":
            prune_cache(args.cache, args.lock_dir, args.keep, apply=args.apply)
        elif args.command == "prune-scratch":
            prune_scratch(args.parent, args.kind, apply=args.apply)
        else:
            with args.lockfile.open(encoding="utf-8") as source:
                lock = json.load(source)
            print(ensure(args.tool, lock, args.cache, args.prefer))
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        parser.exit(1, f"CLI asset: {exc}\n")


if __name__ == "__main__":
    main()
