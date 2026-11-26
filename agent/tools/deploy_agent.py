#!/usr/bin/python3 -I
"""Stage and switch an approved REAL Agent release at the configured site."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit

CONTROL = "real-agent-control.service"
RUNTIME = "real-agent-runtime.service"
LAUNCH = "real-agent-worker-launch.socket"
HTTPS = "real-agent-gitlab-https.socket"
PROXY = "real-agent-gitlab-https.service"
TIMER = "real-agent-retention.timer"
WORKER = "real-agent-worker@deployment-probe.service"
UNITS = (CONTROL, RUNTIME, LAUNCH, "real-agent-worker-launch@.service",
         "real-agent-worker@.service", "real-agent-workers.slice",
         "real-agent-retention.service", TIMER)
SITE_PROFILE = Path("/etc/real-agent-platform/deployment.json")
POLICY_FIELDS = (
    ("max_workers",), ("compute", "cpus"), ("compute", "memory_mib"), ("compute", "pids"),
    ("backends", "opencode", "provider", "max_calls"), ("backends", "opencode", "provider", "timeout"),
)
CHECKOUT = "agent/tools/stage_release.sh"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")


class DeploymentError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise DeploymentError(message)


def trusted(path):
    require(path.is_absolute() and path.resolve(strict=True) == path, f"noncanonical input: {path}")
    for item in (path, *path.parents):
        info = item.stat()
        require(info.st_uid == 0 and not info.st_mode & 0o022, f"untrusted input: {item}")
    return path


def read_site(path):
    site = json.loads(trusted(path).read_text())
    require(isinstance(site, dict) and set(site) == {
        "site", "hostname", "health_url", "webhook_url", "systemd", "environment"
    }, "invalid deployment profile keys")
    require(isinstance(site["site"], str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", site["site"]),
            "invalid deployment site")
    require(site["hostname"] == socket.gethostname().split(".")[0],
            "deployment profile does not match this host")
    for key, route in (("health_url", "/healthz"), ("webhook_url", "/webhook/gitlab")):
        value = site[key]
        require(isinstance(value, str), f"invalid deployment profile {key}")
        url = urlsplit(value)
        require(url.scheme in ("http", "https") and url.hostname and url.username is None
                and not url.query and not url.fragment and url.path == route,
                f"invalid deployment profile {key}")
    unit = r"[A-Za-z0-9][A-Za-z0-9_.@-]*\.(?:service|socket|slice|timer)"
    for key, pattern in (
        ("systemd", rf"{unit}(?:\.d/[A-Za-z0-9][A-Za-z0-9_.-]*\.conf)?"),
        ("environment", r"[A-Za-z0-9][A-Za-z0-9_.-]*\.env"),
    ):
        entries = site[key]
        require(isinstance(entries, list)
                and all(isinstance(name, str) and re.fullmatch(pattern, name) for name in entries)
                and len(entries) == len(set(entries)), f"invalid deployment profile {key}")
    require(not set(UNITS).intersection(site["systemd"]), "site cannot replace a base unit")
    return site


def read_policy(path):
    value = json.loads(path.read_text())
    require(isinstance(value, dict) and set(value) == {"max_workers", "compute", "opencode_provider"},
            "invalid Worker policy keys")
    compute = value["compute"]
    provider = value["opencode_provider"]
    require(isinstance(compute, dict) and set(compute) == {"cpus", "memory_mib", "pids"}
            and isinstance(provider, dict) and set(provider) == {"max_calls", "timeout"},
            "invalid Worker compute or provider policy")
    seq = [value["max_workers"], compute["cpus"], compute["memory_mib"], compute["pids"],
           provider["max_calls"], provider["timeout"]]
    require(all(type(n) is int and n > 0 for n in seq[:4])
            and all(type(n) in (int, float) and 0 <= n < float("inf") for n in seq[4:])
            and type(seq[4]) is int, "invalid Worker policy value")
    return seq


def policy_value(settings, keys):
    for key in keys:
        if key not in settings:
            return None
        settings = settings[key]
    return settings


def update_policy(settings, values):
    require(len(values) == len(POLICY_FIELDS), "unexpected Worker policy layout")
    for keys, value in zip(POLICY_FIELDS, values):
        leaf = settings
        for key in keys[:-1]:
            leaf = leaf.setdefault(key, {})
        if value is None:
            leaf.pop(keys[-1], None)
        else:
            require(type(value) in (int, float), "unexpected prior Worker policy value")
            leaf[keys[-1]] = value
    return settings


def atomic_write(path, data, mode, uid=0, gid=0):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


class Deployment:
    def __init__(self, site):
        self.site = site
        self.releases = Path("/data/real-agent-compute/releases")
        self.systemd = Path("/etc/systemd/system")
        self.config = Path("/etc/real-agent-platform")
        self.state = Path("/data/real-agent-compute/deployment")
        self.database = Path("/data/real-agent-control/state/database/agent.sqlite3")
        self.runtime_environments = Path("/data/real-agent-runtime/runtime-state/environments")

    def ctl(self, *args):
        return subprocess.check_output(["systemctl", "--no-pager", *args], text=True).strip()

    def active(self, unit):
        return self.ctl("show", "-p", "ActiveState", "--value", unit) == "active"

    def installed(self):
        return self.ctl("show", "-p", "LoadState", "--value", CONTROL) != "not-found"

    def current(self):
        release = Path(self.ctl("show", "-p", "WorkingDirectory", "--value", CONTROL))
        require(release.parent == self.releases and FULL_SHA.fullmatch(release.name) is not None,
                "Control does not reference a versioned release")
        require(Path(self.ctl("show", "-p", "WorkingDirectory", "--value", RUNTIME)) == release,
                "Control and Runtime point at different releases")
        require(Path(self.ctl("show", "-p", "RootDirectory", "--value", WORKER)) == release / "worker-root",
                "Worker points at a different release")
        require((release / "RELEASE_COMMIT").read_text().strip() == release.name, "wrong release identity")
        return release

    def rows(self, query):
        with sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True, timeout=5) as db:
            return db.execute(query).fetchall()

    def quiescent(self):
        busy = self.rows("SELECT state, COUNT(*) FROM tasks WHERE state IN ('queued','running','sending') "
                         "OR (send_target IS NOT NULL AND reply_note_id IS NULL) "
                         "GROUP BY state")
        require(not busy, f"drain the queue and confirm pending sends first: {busy}")
        active_workers = self.ctl("list-units", "real-agent-worker@*.service",
                                  "--state=active,activating,deactivating", "--no-legend")
        require(not active_workers and not self.active("real-agent-retention.service"),
                "a Worker or retention process is still active")
        for record in self.runtime_environments.glob("*/environment.json"):
            saved = json.loads(record.read_text())
            require(saved["lease"] is None and saved["status"] not in ("creating", "running", "stopping", "cleanup_blocked"),
                    f"active or unconfirmed Runtime lease: {record.parent.name}")

    def receipts(self):
        return set(self.rows("SELECT note_id, reply_note_id FROM tasks WHERE reply_note_id IS NOT NULL"))

    @property
    def worker_settings(self):
        return self.config / "worker.json"

    def settings(self):
        return json.loads(self.worker_settings.read_text())

    def release_site(self, release):
        return release / "deploy/sites" / self.site["site"]

    def files(self, release):
        site = self.release_site(release)
        sources = {self.systemd / name: release / "units" / name for name in UNITS}
        sources.update({self.systemd / name: site / "systemd" / name for name in self.site["systemd"]})
        sources.update({self.config / name: site / name for name in self.site["environment"]})
        sources[self.config / "gitconfig"] = release / "deploy/gitconfig.example"
        return sources

    def checkpoint(self, path, release):
        destinations = self.files(release)
        present = []
        for index, destination in enumerate(destinations):
            require(not destination.is_symlink(), f"managed destination is a symlink: {destination}")
            entry = None
            if destination.exists():
                info = destination.stat()
                require(stat.S_ISREG(info.st_mode), f"unexpected managed destination: {destination}")
                shutil.copyfile(destination, path / str(index))
                entry = [stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid]
            present.append(entry)
        settings = self.settings()
        metadata = {"release": release.name if self.installed() else None,
                    "timer_active": self.active(TIMER), "files": present,
                    "destinations": [str(dest) for dest in destinations],
                    "worker_policy": [policy_value(settings, key) for key in POLICY_FIELDS]}
        metadata["backend_paths"] = {name: entry["binary"] for name, entry in settings["backends"].items()}
        (path / "state.json").write_text(json.dumps(metadata))
        return metadata

    def install_policy(self, values, paths):
        info = self.worker_settings.stat()
        updated = update_policy(self.settings(), values)
        for name, path in paths.items():
            updated["backends"][name]["binary"] = path
        atomic_write(self.worker_settings, (json.dumps(updated, ensure_ascii=False, indent=2) + "\n").encode(),
                     stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid)

    def rollback_layout(self, metadata):
        commit = metadata["release"]
        require(commit is None or FULL_SHA.fullmatch(commit) is not None, "invalid rollback release")
        release = self.releases / commit if commit else None
        destinations = self.files(release or self.releases)
        require(len(destinations) == len(metadata["files"]), "rollback snapshot layout mismatch")
        require("destinations" not in metadata or metadata["destinations"] == list(map(str, destinations)),
                "rollback snapshot destinations differ from the deployment profile")
        return release, destinations

    def restore(self, snapshot, metadata):
        release, destinations = self.rollback_layout(metadata)
        for index, (dest, entry) in enumerate(zip(destinations, metadata["files"])):
            if entry is None:
                dest.unlink(missing_ok=True)
            else:
                atomic_write(dest, (snapshot / str(index)).read_bytes(), *entry)
        self.install_policy(metadata["worker_policy"], metadata["backend_paths"])
        return release

    def install_release(self, release):
        site = self.release_site(release)
        policy = read_policy(site / "worker-policy.json")
        sources = self.files(release)
        require(all(source.is_file() and not source.is_symlink() for source in sources.values()),
                "release lacks required unit or site files")
        paths = self.backend_paths(release)
        for destination, source in sources.items():
            data = source.read_bytes()
            if destination == self.config / "gitconfig":
                data = data.replace(b"RELEASE_COMMIT", release.name.encode("ascii"))
            atomic_write(destination, data, 0o644)
        self.install_policy(policy, paths)

    def backend_paths(self, release):
        root = release / "worker-root/opt/real-agent"
        paths = {name: root / ("opencode" if name == "opencode" else f"adapters/{name}")
                 for name in self.settings()["backends"]}
        require(all(path.is_file() for path in paths.values()), "release lacks a configured Agent backend")
        return {name: str(path) for name, path in paths.items()}

    def stop(self):
        self.ctl("stop", TIMER, CONTROL)
        self.quiescent()
        site_services = [unit for unit in (HTTPS, PROXY) if (self.systemd / unit).is_file()]
        self.ctl("stop", RUNTIME, LAUNCH, *site_services)

    def start(self, release, timer_active, receipts):
        self.ctl("daemon-reload")
        try:
            self.ctl("start", RUNTIME)
        except subprocess.CalledProcessError:
            # Upgrades and rollback can use up the Runtime start quota.
            if self.ctl("show", "-p", "Result", "--value", RUNTIME) != "start-limit-hit":
                raise
            self.ctl("reset-failed", RUNTIME)
            self.ctl("start", RUNTIME)
        if (self.systemd / HTTPS).is_file():
            self.ctl("start", HTTPS)
        self.ctl("start", CONTROL)
        for _ in range(20):
            try:
                with urllib.request.urlopen(self.site["health_url"], timeout=2) as response:
                    if response.status == 200:
                        break
            except OSError:
                pass
            time.sleep(1)
        else:
            raise DeploymentError("Control health check did not return 200")
        require(self.current() == release and all(self.active(unit) for unit in (CONTROL, RUNTIME, LAUNCH)),
                "live service or release verification failed")
        require(not (self.systemd / HTTPS).is_file() or self.active(HTTPS),
                "GitLab HTTPS listener did not start")
        require(receipts <= self.receipts(), "a confirmed reply receipt changed")
        if timer_active:
            self.ctl("start", TIMER)

    @contextmanager
    def lock(self):
        self.state.mkdir(mode=0o700, exist_ok=True)
        trusted(self.state)
        with (self.state / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def bootstrap(self, target, pending):
        require(not any(path.exists() or path.is_symlink()
                        for path in self.files(target) if path.parent == self.systemd),
                "existing Agent unit files require a running baseline or operator review")
        if self.database.exists():
            self.quiescent()
        receipts = self.receipts() if self.database.exists() else set()
        prep = target / "tools/prepare.sh"
        subprocess.run(["/bin/bash", prep, "dependency-cache"], check=True)
        for project in self.settings()["projects"]:
            subprocess.run(["/bin/bash", prep, "project", project, "--traversal-acl"], check=True)
        with tempfile.TemporaryDirectory(dir=self.state, prefix="bootstrap-") as temp:
            snapshot = Path(temp) / "original"
            snapshot.mkdir(mode=0o700)
            meta = self.checkpoint(snapshot, target)
            snapshot.rename(pending)
            try:
                self.install_release(target)
                self.start(target, False, receipts)
                self.ctl("enable", CONTROL, RUNTIME, LAUNCH)
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, DeploymentError, KeyboardInterrupt):
                self.undo_bootstrap(pending, meta)
                raise
            shutil.rmtree(pending)
        print(f"Initial release active: {target.name}")

    def undo_bootstrap(self, pending, meta):
        units = [unit for unit in (CONTROL, RUNTIME, LAUNCH, HTTPS, PROXY)
                 if self.ctl("show", "-p", "LoadState", "--value", unit) == "loaded"]
        if units:
            self.ctl("stop", *units)
        enabled = [unit for unit in (CONTROL, RUNTIME, LAUNCH)
                   if self.ctl("show", "-p", "UnitFileState", "--value", unit) == "enabled"]
        if enabled:
            self.ctl("disable", *enabled)
        self.restore(pending, meta)
        self.ctl("daemon-reload")
        shutil.rmtree(pending)

    def switch(self, target=None):
        previous = self.state / "previous"
        pending = self.state / "pending"
        with self.lock():
            if pending.exists():
                require(target is None, "unfinished switch; run rollback first")
                meta = json.loads((pending / "state.json").read_text())
                wanted, _ = self.rollback_layout(meta)
                if wanted is None:
                    self.undo_bootstrap(pending, meta)
                    print("Restored configuration before interrupted initial deployment")
                    return
                verify_release(wanted)
                self.quiescent()
                receipts = self.receipts()
                self.stop()
                self.restore(pending, meta)
                self.start(wanted, meta["timer_active"], receipts)
                shutil.rmtree(pending)
                print(f"Restored interrupted switch to {wanted.name}")
                return
            prior = None
            if target is None:
                require((previous / "state.json").is_file(), "no recorded rollback point")
                prior = json.loads((previous / "state.json").read_text())
            wanted = target if target is not None else self.rollback_layout(prior)[0]
            require(wanted is not None and wanted.parent == self.releases and FULL_SHA.fullmatch(wanted.name) is not None,
                    "invalid requested release")
            verify_release(wanted)
            if not self.installed():
                require(target is not None, "no active installation to roll back")
                self.bootstrap(target, pending)
                return
            current = self.current()
            if current != wanted:
                verify_release(current)
            self.quiescent()
            if wanted == current:
                print(f"Already running {current.name}")
                return
            receipts = self.receipts()
            with tempfile.TemporaryDirectory(dir=self.state, prefix="switch-") as temp:
                tmp = Path(temp)
                snapshot = tmp / "original"
                snapshot.mkdir(mode=0o700)
                meta = self.checkpoint(snapshot, current)
                snapshot.rename(pending)
                changed = False
                try:
                    self.stop()
                    changed = True
                    if target is None:
                        self.restore(previous, prior)
                    else:
                        self.install_release(target)
                    self.start(wanted, prior["timer_active"] if prior else meta["timer_active"], receipts)
                except (OSError, subprocess.SubprocessError, ValueError, KeyError, DeploymentError, KeyboardInterrupt) as error:
                    try:
                        if changed:
                            self.stop()
                            self.restore(pending, meta)
                        self.start(current, meta["timer_active"], receipts)
                    except (OSError, subprocess.SubprocessError, ValueError, KeyError, DeploymentError) as recovery:
                        raise DeploymentError(f"switch and recovery failed; checkpoint retained at {pending}") from recovery
                    shutil.rmtree(pending)
                    raise DeploymentError(f"switch failed; restored {current.name}: {error}") from error
                if previous.exists():
                    previous.rename(tmp / "older")
                pending.rename(previous)
                print(f"Active release {wanted.name}; rollback point {current.name}")


def verify_archive(path, digest, commit):
    require(FULL_SHA.fullmatch(commit) is not None and SHA256.fullmatch(digest) is not None,
            "full SHA and archive SHA256 required")
    with trusted(path).open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == digest, "archive checksum mismatch")
        stream.seek(0)
        recorded = subprocess.check_output(["git", "get-tar-commit-id"], stdin=stream, text=True).strip()
    require(recorded == commit, "archive commit mismatch")


def verify_release(release):
    trusted(release)
    require((release / "RELEASE_COMMIT").read_text().strip() == release.name, "release marker mismatch")
    subprocess.run(["sha256sum", "--quiet", "-c", "SHA256SUMS"], cwd=release, check=True)


def stage(host, archive, digest, commit, base, binary):
    release = host.releases / commit
    if not release.exists():
        with tarfile.open(archive, mode="r:") as artifact:
            source = artifact.getmember(CHECKOUT)
            require(source.isfile(), "staging tool is not a regular file")
            contents = artifact.extractfile(source).read()
        with tempfile.TemporaryDirectory(dir=host.releases.parent, prefix="trusted-stage-") as temporary:
            script = Path(temporary) / "stage_release.sh"
            script.write_bytes(contents)
            subprocess.run(["/bin/bash", script, archive, digest, commit, base, binary],
                           env={**os.environ, "RA_DEPLOY_SITE": host.site["site"]}, check=True)
    verify_release(release)
    require(all(source.is_file() and not source.is_symlink() for source in host.files(release).values()),
            "release lacks required unit or site files")
    site = host.release_site(release)
    read_policy(site / "worker-policy.json")
    site_units = [site / "systemd" / name for name in host.site["systemd"] if "/" not in name]
    subprocess.run(["systemd-analyze", "verify", "--man=no", "--recursive-errors=no",
                    *(release / "units" / unit for unit in (CONTROL, RUNTIME, LAUNCH, TIMER)),
                    *site_units], check=True)
    return release


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("plan", "apply"):
        action = actions.add_parser(name)
        action.add_argument("archive", type=Path)
        action.add_argument("sha256")
        action.add_argument("commit")
        action.add_argument("worker_base", type=Path)
        action.add_argument("opencode", type=Path)
    actions.add_parser("rollback")
    return parser.parse_args()


def main():
    args = parse_args()
    require(os.geteuid() == 0, "run as root on the configured deployment host")
    trusted(Path(__file__).absolute())
    host = Deployment(read_site(SITE_PROFILE))
    if args.action == "rollback":
        host.switch()
        return
    verify_archive(args.archive, args.sha256, args.commit)
    trusted(args.worker_base)
    trusted(args.opencode)
    current = host.current().name if host.installed() else "fresh installation"
    print(f"Current {current}; requested {args.commit}")
    for destination in host.files(host.releases / args.commit):
        print(destination)
    print(f"{host.worker_settings} (managed numeric values and backend paths)")
    if args.action == "apply":
        trusted(host.releases.parent.parent)
        host.releases.mkdir(mode=0o755, parents=True, exist_ok=True)
        host.switch(stage(host, args.archive, args.sha256, args.commit, args.worker_base, args.opencode))


if __name__ == "__main__":
    try:
        main()
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, tarfile.TarError, DeploymentError) as exc:
        sys.exit(f"Deployment failed: {exc}")
