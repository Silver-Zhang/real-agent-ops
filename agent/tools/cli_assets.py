#!/usr/bin/env python3
"""Resolve SHA-256 locked Linux CLI binaries from official npm platform packages."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
from tempfile import TemporaryDirectory
from urllib.parse import quote
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler


REGISTRY = "https://registry.npmjs.org/"
CLAUDE_RELEASES = "https://downloads.claude.ai/claude-code-releases"
PACKAGES = {
    "opencode": ("opencode-ai", "latest", "opencode-linux-x64-baseline", "package/bin/opencode"),
    "claude": ("@anthropic-ai/claude-code", "latest", "@anthropic-ai/claude-code-linux-x64", "package/claude"),
}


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    asset = commands.add_parser("ensure", help="print the path of the locked CLI binary")
    asset.add_argument("tool", choices=PACKAGES)
    asset.add_argument("lockfile", type=Path)
    asset.add_argument("cache", type=Path)
    asset.add_argument("--prefer", type=Path)
    args = parser.parse_args()
    try:
        with args.lockfile.open(encoding="utf-8") as source:
            lock = json.load(source)
        print(ensure(args.tool, lock, args.cache, args.prefer))
    except (OSError, KeyError, TypeError, ValueError, tarfile.TarError) as exc:
        parser.exit(1, f"CLI asset: {exc}\n")


if __name__ == "__main__":
    main()
