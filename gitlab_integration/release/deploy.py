#!/usr/bin/env python3
"""Receive an accepted image over the dedicated GitLab web deployment connection."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

REPOSITORY = "localhost/real-gitlab-web"
REVISION = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
MAX_ARCHIVE_SIZE = 6 * 1024**3


def docker(*args):
    return subprocess.run(
        ["docker", *args], check=True, text=True, stdout=subprocess.PIPE, timeout=300
    ).stdout.strip()


def inspect_image(ref):
    return json.loads(docker("image", "inspect", ref))[0]


def write_json(path, data):
    pending = path.with_suffix(".tmp")
    with pending.open("w") as file:
        json.dump(data, file)
        file.flush()
        os.fsync(file.fileno())
    pending.replace(path)
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def request_line(pattern):
    line = sys.stdin.buffer.readline(100).decode("ascii").removesuffix("\n")
    if not pattern.fullmatch(line):
        raise ValueError("invalid release request")
    return line


def receive(path, expected_digest):
    digest = hashlib.sha256()
    size = 0
    with path.open("xb") as file:
        while block := sys.stdin.buffer.read(1024**2):
            size += len(block)
            if size > MAX_ARCHIVE_SIZE:
                raise ValueError("image archive exceeds the transfer limit")
            digest.update(block)
            file.write(block)
    if digest.hexdigest() != expected_digest:
        raise ValueError("image archive digest mismatch")


def check_archive(path, ref, config_id, revision, base_layers):
    # Check the tag and immutable configuration before Docker can change any local tag.
    with tarfile.open(path, "r:gz") as archive:
        members = [member for member in archive.getmembers() if member.isfile()]

        def read_member(name):
            matches = [member for member in members if member.name.removeprefix("./") == name]
            if len(matches) != 1 or matches[0].size > 1024**2:
                raise ValueError("missing or invalid image archive metadata")
            return archive.extractfile(matches[0]).read()

        manifest = json.loads(read_member("manifest.json"))
        if len(manifest) != 1 or manifest[0]["RepoTags"] != [ref]:
            raise ValueError("archive must contain exactly the requested image tag")
        image_config = read_member(manifest[0]["Config"].removeprefix("./"))
    if "sha256:" + hashlib.sha256(image_config).hexdigest() != config_id:
        raise ValueError("image configuration ID does not match")
    config = json.loads(image_config)
    layers = config["rootfs"]["diff_ids"]
    if (
        (config["config"].get("Labels") or {}).get("org.opencontainers.image.revision") != revision
        or layers[:len(base_layers)] != base_layers
    ):
        raise ValueError("image revision or GitLab base does not match")
    return layers


class Deployment:
    def __init__(self, config):
        base = json.loads(Path(__file__).with_name("base.json").read_text())
        manifest = base["image_manifest_digest"]
        if not isinstance(manifest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", manifest):
            raise ValueError("invalid GitLab base manifest digest")
        self.base_ref = f"gitlab/gitlab-ee@{manifest}"
        self.config = config
        self.root = Path(config["state_dir"])
        self.state_path = self.root / "state.json"
        self.override = self.root / "release.compose.json"
        self.service = config["service"]
        self.compose = ["compose", "--project-directory", config["project_dir"],
                        "--project-name", config["project"]]
        for file in config["compose_files"]:
            self.compose.extend(["--file", file])

    def compose_command(self, *args):
        options = ["--file", str(self.override)] if self.override.is_file() else []
        return docker(*self.compose, *options, *args)

    def running(self):
        container = self.compose_command("ps", "--status", "running", "-q", self.service)
        if not container:
            return None
        return json.loads(docker("inspect", container))[0]

    def baseline(self):
        container = self.running()
        if container is None:
            raise ValueError("GitLab service must be running before first release")
        active = {"ref": container["Config"]["Image"], "id": container["Image"]}
        if inspect_image(active["ref"])["Id"] != active["id"] or inspect_image(self.base_ref)["Id"] != active["id"]:
            raise ValueError("running baseline does not match the pinned GitLab image")
        return {"active": active, "previous": None}

    def state(self):
        if self.state_path.is_file():
            return json.loads(self.state_path.read_text())
        return self.baseline()

    def is_ready(self, container):
        url = self.config["readiness_url"]
        if self.config.get("readiness_in_container"):
            response = docker("exec", container["Id"], "/opt/gitlab/embedded/bin/curl", "-fs", "--max-time", "3", url)
            return json.loads(response).get("status") == "ok"
        with urlopen(url, timeout=3) as response:
            return response.status == 200 and json.load(response).get("status") == "ok"

    def wait_ready(self, expected):
        deadline = time.monotonic() + self.config["health_timeout_seconds"]
        while time.monotonic() < deadline:
            container = self.running()
            if container and container["Image"] == expected["id"]:
                details = container["State"].get("Health")
                if details and details["Status"] == "unhealthy":
                    raise RuntimeError("GitLab container reported unhealthy")
                if not details or details["Status"] == "healthy":
                    try:
                        if self.is_ready(container):
                            with urlopen(self.config["web_url"], timeout=5) as response:
                                if response.status == 200 and response.headers.get_content_type() == "text/html":
                                    return
                    except (URLError, TimeoutError, ValueError, subprocess.CalledProcessError):
                        pass
            time.sleep(2)
        raise RuntimeError("GitLab readiness check timed out")

    def activate(self, release):
        if inspect_image(release["ref"])["Id"] != release["id"]:
            raise RuntimeError("local image reference changed")
        write_json(self.override, {"services": {self.service: {"image": release["ref"]}}})
        self.compose_command("up", "-d", "--no-deps", "--no-build", "--pull", "never", self.service)
        self.wait_ready(release)

    def clean(self, state):
        keep = {release["ref"] for release in (state["active"], state["previous"]) if release}
        tags = docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}}", REPOSITORY)
        failures = []
        for ref in tags.splitlines():
            repo, _, tag = ref.rpartition(":")
            if repo == REPOSITORY and REVISION.fullmatch(tag) and ref not in keep:
                try:
                    docker("image", "rm", ref)
                except subprocess.SubprocessError:
                    failures.append(tag)
                else:
                    print(f"Removed superseded image {tag}", flush=True)
        if failures:
            raise RuntimeError(f"Unable to remove superseded GitLab images: {', '.join(failures)}")

    def recover(self, state):
        if "pending" in state:
            self.activate(state["active"])
            del state["pending"]
            write_json(self.state_path, state)
            print("Restored previous GitLab image", flush=True)
        else:
            self.wait_ready(state["active"])
        self.clean(state)

    def deploy(self, revision, digest, config_digest):
        state = self.state()
        self.recover(state)
        ref = f"{REPOSITORY}:{revision}"
        config_id = f"sha256:{config_digest}"
        expected = next(
            (release for release in (state["active"], state["previous"]) if release and release["ref"] == ref),
            None,
        )
        if expected and expected.get("config_id", expected["id"]) != config_id:
            raise ValueError("refusing to replace a retained release tag")
        with tempfile.TemporaryDirectory(prefix="receive-", dir=self.root) as scratch:
            archive = Path(scratch) / "image.tar.gz"
            receive(archive, digest)
            base_layers = inspect_image(self.base_ref)["RootFS"]["Layers"]
            layers = check_archive(archive, ref, config_id, revision, base_layers)
            if expected is None:
                docker("image", "load", "--input", str(archive))
        image = inspect_image(ref)
        if (
            (expected and image["Id"] != expected["id"])
            or (image["Config"].get("Labels") or {}).get("org.opencontainers.image.revision") != revision
            or image["RootFS"]["Layers"] != layers
        ):
            self.clean(state)
            raise ValueError("received image does not match the accepted release")
        if expected is None:
            # The Docker store uses its own image ID for activation and rollback.
            expected = {"ref": ref, "id": image["Id"], "config_id": config_id}
        if expected == state["active"]:
            print(f"GitLab already running {revision}", flush=True)
            return
        state["pending"] = expected
        write_json(self.state_path, state)
        accepted = {"active": expected, "previous": state["active"]}
        try:
            self.activate(expected)
            write_json(self.state_path, accepted)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError, KeyboardInterrupt):
            self.recover(state)
            raise
        self.clean(accepted)
        print(f"GitLab running {revision}, rollback image {accepted['previous']['ref']}", flush=True)


def interrupt(_number, _frame):
    raise KeyboardInterrupt


def main():
    deployment = Deployment(json.loads(Path(sys.argv[1]).read_text()))
    deployment.root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (deployment.root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, interrupt)
        if sys.argv[2:] == ["check"]:
            state = deployment.state()
            if "pending" in state:
                raise ValueError("an interrupted deployment requires recovery")
            deployment.wait_ready(state["active"])
            print(json.dumps(state), flush=True)
            return
        for pending in deployment.root.glob("receive-*"):
            if pending.is_dir():
                shutil.rmtree(pending)
        for path in (deployment.state_path, deployment.override):
            path.with_suffix(".tmp").unlink(missing_ok=True)
        if sys.argv[2:] == ["recover"]:
            deployment.recover(deployment.state())
            return
        if sys.argv[2:]:
            raise ValueError("unexpected deployment arguments")
        deployment.deploy(request_line(REVISION), request_line(DIGEST), request_line(DIGEST))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, tarfile.TarError,
            subprocess.SubprocessError, KeyboardInterrupt) as exc:
        sys.exit(f"GitLab release failed: {exc}")
