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
TLS_UNITS = (HTTPS, PROXY, "real-agent-worker@.service.d/60-gitlab-https.conf")
REPLY_UNITS = ("real-agent-worker-reply.socket", "real-agent-worker-reply@.service")
REPLY_WORKER = "real-agent-worker-reply@deployment-probe.service"
# Ordered as in the last installer with split site files. Old rollback snapshots
# without a destination list use that order to identify the numbered copies.
LEGACY_CONTROL_DROPIN = "real-agent-control.service.d/90-rmc-validation-time.conf"
LEGACY_RUNTIME_TIME_DROPIN = "real-agent-runtime.service.d/90-rmc-validation-time.conf"
LEGACY_RUNTIME_DROPIN = "real-agent-runtime.service.d/95-validation-compute.conf"
LEGACY_WORKER_DROPIN = "real-agent-worker@.service.d/90-validation-time.conf"
LEGACY_CONTROL_ENV = "rmc-validation-time.env"
POLICY_FIELDS = (
    ("max_workers",), ("compute", "cpus"), ("compute", "memory_mib"), ("compute", "pids"),
    ("backends", "opencode", "provider", "max_calls"), ("backends", "opencode", "provider", "timeout"),
)
CHECKOUT = "agent/tools/stage_release.sh"
FULL_SHA = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
PROC = Path("/proc")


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


def check_credential(path, label):
    info = trusted(path).stat()
    require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size > 0,
            f"{label} must be a nonempty root-owned file with mode 0600")


def mount_paths(path):
    def decode(value):
        return Path(re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), value))

    with path.open(errors="surrogateescape") as source:
        for line in source:
            fields, _, details = line.partition(" - ")
            _, _, device, root, target, *_ = fields.split()
            _, origin, *_ = details.split()
            yield device, decode(root), decode(target), decode(origin)


def process_release_references(releases):
    """Include bind-mount sources even when they are outside a process's root."""
    filesystem = releases.stat().st_dev
    filesystem_id = f"{os.major(filesystem)}:{os.minor(filesystem)}"
    device, root, target, _ = max(
        (mount for mount in mount_paths(PROC / "self/mountinfo")
         if mount[0] == filesystem_id and releases.is_relative_to(mount[2])),
        key=lambda mount: len(mount[2].parts),
    )
    filesystem_releases = root / releases.relative_to(target)
    references = set()
    namespaces = set()

    def remember(value):
        path = Path(value.removesuffix(" (deleted)"))
        if path != releases and path.is_relative_to(releases):
            references.add(releases / path.relative_to(releases).parts[0])

    for process in PROC.iterdir():
        if not process.name.isdecimal():
            continue
        try:
            process_root = os.readlink(process / "root")
            remember(process_root)
            namespace = (os.readlink(process / "ns/mnt"), process_root)
            if namespace not in namespaces:
                for mounted_device, mounted_root, mounted_at, mounted_from in mount_paths(process / "mountinfo"):
                    remember(str(mounted_at))
                    remember(str(mounted_from))
                    if mounted_device == device and mounted_root.is_relative_to(filesystem_releases):
                        remember(str(releases / mounted_root.relative_to(filesystem_releases)))
                namespaces.add(namespace)
            for ref in (process / "cwd", process / "exe", *(process / "fd").iterdir()):
                try:
                    remember(os.readlink(ref))
                except (FileNotFoundError, ProcessLookupError):
                    continue
            with (process / "maps").open(errors="surrogateescape") as mappings:
                for line in mappings:
                    fields = line.rstrip("\n").split(maxsplit=5)
                    if len(fields) == 6:
                        remember(fields[5])
        except (FileNotFoundError, ProcessLookupError):
            # Process exited or it is a kernel thread without a root.
            continue
    return references


# The installed -I launcher can load its companion only from a trusted path.
# Source-tree tools and tests import the same implementation as a package.
if __name__ == "__main__":
    helper = Path(__file__).resolve().with_name("site_settings.py")
    if not helper.is_file():
        helper = Path(__file__).resolve().parents[1] / "real_agent/site_settings.py"
    trusted(helper)
    sys.path.insert(0, str(helper.parent))
    from site_settings import (GITLAB_MCP_CREDENTIAL, GITLAB_MCP_DRY_RUN_CREDENTIAL, PROFILE as SITE_PROFILE,
                               agent_profile_path, archived_agent_profile, decision_connection,
                               model_credential_names, read_profile, values)
else:
    from real_agent.site_settings import (GITLAB_MCP_CREDENTIAL, GITLAB_MCP_DRY_RUN_CREDENTIAL,
                                          PROFILE as SITE_PROFILE, agent_profile_path, archived_agent_profile,
                                          decision_connection, model_credential_names, read_profile, values)


def read_site(path, *, archive=None):
    site = read_profile(trusted(path), archive=archive)
    values(site, path)
    require(site["hostname"] == socket.gethostname().split(".")[0],
            "deployment profile does not match this host")
    return site


def check_model_credentials(config, agent, *, direct_model):
    credentials = config / "credentials"
    if direct_model:
        for filename in dict.fromkeys(model_credential_names(agent).values()):
            check_credential(credentials / filename, "model credential")
    selector, filename = decision_connection(agent)
    if selector["protocol"] == "jev":
        check_credential(credentials / filename, "decision model credential")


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
            if value is None and key not in leaf:
                break
            leaf = leaf.setdefault(key, {})
        else:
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
        paths = site["paths"]
        release_home = Path(paths["release_home"])
        self.releases = release_home / "releases"
        self.systemd = Path("/etc/systemd/system")
        self.config = Path(paths["config_dir"])
        self.state = release_home / "deployment"
        self.database = Path(paths["control_home"]) / "state/database/agent.sqlite3"
        self.runtime_environments = Path(paths["runtime_home"]) / "runtime-state/environments"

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
        if (release / "units" / REPLY_UNITS[1]).is_file():
            root = self.ctl("show", "-p", "RootDirectory", "--value", REPLY_WORKER)
            require(Path(root) == release / "worker-root", "Reply Worker points at a different release")
        require((release / "RELEASE_COMMIT").read_text().strip() == release.name, "wrong release identity")
        return release

    def rows(self, query):
        with sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True, timeout=5) as db:
            return db.execute(query).fetchall()

    def dispatch(self, selection):
        gate = self.config / "dispatch-project"
        if selection == "all":
            gate.unlink(missing_ok=True)
        else:
            require(selection == "pause" or (selection.isascii() and selection.isdigit()
                    and selection in self.settings()["projects"]), "choose a registered project, pause or all")
            atomic_write(gate, (selection + "\n").encode(), 0o644)
        print(f"Candidate task dispatch: {selection}")

    def quiescent(self):
        # A staged dispatch gate deliberately keeps other assignments queued.
        states = "'running','sending'" if (self.config / "dispatch-project").is_file() else "'queued','running','sending'"
        busy = self.rows(f"SELECT state, COUNT(*) FROM tasks WHERE state IN ({states}) "
                         "OR (send_target IS NOT NULL AND reply_note_id IS NULL) "
                         "GROUP BY state")
        require(not busy, f"drain the queue and confirm pending sends first: {busy}")
        active_workers = self.ctl("list-units", "real-agent-worker@*.service", "real-agent-worker-reply@*.service",
                                  "--state=active,activating,deactivating", "--no-legend")
        require(not active_workers and not self.active("real-agent-retention.service"),
                "a Worker or retention process is still active")
        for record in self.runtime_environments.glob("*/environment.json"):
            saved = json.loads(record.read_text())
            require(not saved.get("keep_pending"), f"retry pending result delivery first: {record.parent.name}")
            require(saved["lease"] is None and saved["status"] not in ("creating", "running", "stopping", "cleanup_blocked"),
                    f"active or unconfirmed Runtime lease: {record.parent.name}")

    def receipts(self):
        return set(self.rows("SELECT note_id, reply_note_id FROM tasks WHERE reply_note_id IS NOT NULL"))

    def require_compatible_queue(self, release):
        if (release / "real_agent/hub.py").is_file():
            journals = self.database.parent.parent / "tasks/hub-jobs"
            if any(journals.glob("note-*")):
                marker = release / "real_agent/hub-journal-layout"
                broker = release / "real_agent/broker.py"
                # Development candidates already used this layout before the marker was added.
                compatible = (marker.is_file() and marker.read_text().strip() in ("1", "2")) or (
                    not marker.exists() and broker.is_file()
                    and 'self.hub_jobs if note_id >= HUB_NOTE_ID_BASE else self.jobs' in broker.read_text())
                require(compatible,
                        "the requested pre-release cannot read the current Real Hub journals")
            return
        if not self.rows(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hub_conversations'"
        ):
            return
        busy = self.rows("SELECT count(*) FROM tasks WHERE noteable_type='Hub' AND state IN "
                         "('queued','running','paused','sending')")
        require(not (busy and busy[0][0]), "settle active Real Hub tasks before switching to a release without Real Hub")

    @contextmanager
    def suspend_hub_admission(self):
        gate = self.config / "hub-admission.lock"
        atomic_write(gate, b"maintenance\n", 0o644)
        try:
            with gate.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                (self.config / "hub-admission-paused").unlink(missing_ok=True)
                yield
        finally:
            gate.unlink(missing_ok=True)

    def check_stopped_switch(self, wanted, timer_active, receipts, *, check_quiescence=False):
        try:
            self.require_compatible_queue(wanted)
            if check_quiescence:
                self.quiescent()
        except DeploymentError:
            installed = self.current()
            self.require_compatible_queue(installed)
            self.start(installed, timer_active, receipts)
            raise

    @property
    def worker_settings(self):
        return self.config / "worker.json"

    def settings(self):
        return json.loads(self.worker_settings.read_text())

    def files(self, release, *, unit_names=None):
        units = release / "units"
        if unit_names is None:
            unit_names = {name for name in (HTTPS, REPLY_UNITS[0]) if (units / name).is_file()}
        sources = {self.systemd / name: release / "units" / name for name in UNITS}
        for group in (TLS_UNITS, REPLY_UNITS):
            if group[0] in unit_names:
                sources.update({self.systemd / name: units / name for name in group})
        sources[self.config / "gitconfig"] = release / "deploy/gitconfig.example"
        return sources

    def retired_files(self):
        return (self.systemd / LEGACY_CONTROL_DROPIN, self.systemd / LEGACY_RUNTIME_DROPIN,
                self.systemd / LEGACY_WORKER_DROPIN, self.config / LEGACY_CONTROL_ENV,
                self.systemd / LEGACY_RUNTIME_TIME_DROPIN, *(self.systemd / name for name in (*TLS_UNITS, *REPLY_UNITS)))

    def check_retired_files(self, release, candidate=None):
        # Early releases kept site overrides on the host, outside the release manifest.
        # Only the reviewed candidate may supply their known hashes for that exact source release.
        hashes = {}
        if candidate is not None:
            manifest = candidate / "deploy/migrations" / (release.name + ".json")
            if manifest.is_file():
                hashes = json.loads(trusted(manifest).read_bytes())
                require(isinstance(hashes, dict), f"invalid migration manifest: {manifest}")
        for destination in self.retired_files():
            if not destination.exists() and not destination.is_symlink():
                continue
            require(destination.is_file() and not destination.is_symlink(),
                    f"unexpected retired site file: {destination}")
            relative = (Path("systemd") / destination.relative_to(self.systemd)
                        if destination.is_relative_to(self.systemd) else destination.relative_to(self.config))
            content = destination.read_bytes()
            if destination.is_relative_to(self.systemd):
                old_unit = release / "units" / destination.relative_to(self.systemd)
                if old_unit.is_file() and old_unit.read_bytes() == content:
                    continue
            matches = (release / "deploy/sites").glob(f"*/{relative}")
            if any(source.is_file() and source.read_bytes() == content for source in matches):
                continue
            require(hashes.get(str(relative)) == hashlib.sha256(content).hexdigest(),
                    f"unrecognized retired site file; compare with its archived version: {destination}")

    def checkpoint(self, path, release):
        destinations = list(dict.fromkeys((*self.files(release), *self.retired_files())))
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
        managed = set(self.files(release or self.releases))
        retired = set(self.retired_files())
        recorded = metadata.get("destinations")
        if recorded is None:
            # Original layout, before destination names were saved.
            destinations = [*(self.systemd / name for name in (*UNITS, HTTPS, PROXY, LEGACY_CONTROL_DROPIN,
                            LEGACY_RUNTIME_DROPIN, TLS_UNITS[-1], LEGACY_WORKER_DROPIN)),
                            self.config / LEGACY_CONTROL_ENV, self.config / "gitconfig"]
        else:
            require(isinstance(recorded, list) and all(isinstance(name, str) for name in recorded),
                    "invalid rollback snapshot destinations")
            destinations = list(map(Path, recorded))
        require(len(destinations) == len(metadata["files"]) == len(set(destinations)),
                "rollback snapshot layout mismatch")
        require(managed <= set(destinations) <= managed | retired,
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

    def check_rollback_backends(self, release, metadata):
        settings = self.settings()
        snapshot = release / "deployment.toml"
        site = read_site(snapshot) if snapshot.is_file() else {}
        agent = site.get("agent", {})
        if site.get("managed_agent"):
            check_model_credentials(self.config, agent, direct_model=True)
        backends = set(metadata["backend_paths"])
        require(backends <= settings["backends"].keys(),
                f"restore the recorded Worker backend registrations in {self.worker_settings} before rollback")
        if "claude_code" in agent and (release / "worker-root/opt/real-agent/claude").is_file():
            backends.add("claude-code")
        default = agent.get("backend", settings.get("backend", "opencode"))
        require(default in backends, f"rollback target {release.name} lacks its default Worker backend {default}")
        for project, registration in settings["projects"].items():
            backend = registration.get("backend", default)
            require(backend in backends,
                    f"rollback target {release.name} does not support backend {backend} for project {project}; "
                    f"restore that project's backend in {self.worker_settings} before rollback")

    def release_inputs(self, release):
        sources = self.files(release)
        require(all(source.is_file() and not source.is_symlink() for source in sources.values()),
                "release lacks required unit or site files")
        return sources, self.backend_paths(release)

    def install_release(self, release):
        # Re-read registration at installation; the initial preflight runs while Control is online.
        sources, paths = self.release_inputs(release)
        for destination, source in sources.items():
            data = source.read_bytes()
            if destination == self.config / "gitconfig":
                data = data.replace(b"RELEASE_COMMIT", release.name.encode("ascii"))
            atomic_write(destination, data, 0o644)
        for destination in set(self.retired_files()) - sources.keys():
            destination.unlink(missing_ok=True)
        # New releases read these budgets from their immutable profile. Restore
        # reinstates the checkpoint values if returning to a legacy release.
        self.install_policy([None] * len(POLICY_FIELDS), paths)

    def backend_paths(self, release):
        root = release / "worker-root/opt/real-agent"
        paths = {}
        for name, entry in self.settings()["backends"].items():
            require(re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name), "invalid registered backend name")
            path = root / ("opencode" if name == "opencode" else f"adapters/{name}")
            require(path.is_file(), f"release lacks configured Agent backend {name}")
            mode = trusted(path).stat().st_mode
            require(not mode & 0o6000 and mode & 0o005 == 0o005,
                    f"configured Agent backend {name} must be readable and executable by the Worker")
            if name != "opencode":
                # The release builder checks OpenCode against its lock. Other CLIs are pinned by registration.
                require(isinstance(entry, dict) and entry.get("type") == "text-command",
                        f"unsupported registered backend {name}")
                with path.open("rb") as binary:
                    require(hashlib.file_digest(binary, "sha256").hexdigest() == entry.get("sha256"),
                            f"configured Agent backend {name} digest mismatch")
            paths[name] = str(path)
        return paths

    def stop(self):
        self.ctl("stop", TIMER, CONTROL)
        self.quiescent()
        site_services = [unit for unit in (HTTPS, PROXY, REPLY_UNITS[0]) if (self.systemd / unit).is_file()]
        self.ctl("stop", RUNTIME, LAUNCH, *site_services)

    def locate_worker_cache(self, release, *, apply):
        """Carry the same pinned Git objects across switches in either direction."""
        old = Path(self.site["paths"]["control_home"]) / "state/tasks/repos"
        home = Path(self.site["paths"]["worker_home"])
        current = home / "cache/repos"
        # The rendered unit declares whether this release needs the execution-side cache.
        expects_cache = release is not None and f"ReadWritePaths={home}\n" in (release / "units" / CONTROL).read_text()
        source, target = (old, current) if expects_cache else (current, old)
        uid = self.site["accounts"]["control"]["uid"]
        gid = self.site["accounts"]["control"]["gid"]
        undo = self.state / "worker-home.acl"
        if not expects_cache and not undo.exists() and not os.path.lexists(current):
            return
        trusted(home.parent)
        require(home.is_dir() and not home.is_symlink(), "invalid Worker home")
        worker = self.site["accounts"]["worker"]
        if not undo.exists():
            require(home.stat().st_uid == worker["uid"] and not os.path.lexists(current.parent),
                    "unrecognized Worker home or cache")
            require(stat.S_IMODE(home.stat().st_mode) == 0o710 and home.stat().st_gid == worker["gid"],
                    "Worker home must be enrolled before relocation")
            acl = subprocess.check_output(["getfacl", "-cpn", "--", home], text=True).split()
            require(set(acl) == {"user::rwx", f"user:{uid}:--x", f"user:{self.site['accounts']['runtime']['uid']}:--x",
                                 "group::---", "mask::--x", "other::---"}, "unexpected Worker home grants")
            if apply:
                atomic_write(undo, subprocess.check_output(["getfacl", "-pn", "--", home]), 0o600)
        if os.path.lexists(current.parent):
            info = current.parent.lstat()
            require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o711,
                    "untrusted Worker cache parent")
        if expects_cache and apply:
            os.chown(home, 0, worker["gid"])
            home.chmod(0o1710)
            subprocess.run(["setfacl", "-m", f"u:{worker['uid']}:rwx", "--", home], check=True)
            if not os.path.lexists(current.parent):
                current.parent.mkdir(mode=0o700)
                current.parent.chmod(0o711)
            info = current.parent.lstat()
            require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o711,
                    "unexpected Worker cache parent after protection")
        for path in (source, target):
            if os.path.lexists(path):
                info = path.lstat()
                require(path.resolve(strict=True) == path and stat.S_ISDIR(info.st_mode)
                        and info.st_uid == uid and not info.st_mode & 0o077, f"unexpected Git cache: {path}")
        if release is None and source.exists() and not any(source.iterdir()):
            source.rmdir()  # Empty cache from an unsuccessful first installation.
        if source.exists():
            require(not target.exists(), "both Git cache layouts exist; reconcile before switching")
            parent = target.parent if target.parent.exists() else target.parent.parent
            require(parent.resolve(strict=True) == parent and source.stat().st_dev == parent.stat().st_dev, "Git cache relocation requires the same filesystem")
            if apply:
                source.rename(target)
                for parent in (source.parent, target.parent):
                    fd = os.open(parent, os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
        elif apply and expects_cache and not target.exists():
            target.mkdir(mode=0o700)
            os.chown(target, uid, gid)
        if apply and not expects_cache and undo.exists():
            if current.parent.exists():
                current.parent.rmdir()
            subprocess.run(["setfacl", "--restore", undo], check=True)
            undo.unlink()

    def start_unit(self, unit):
        try:
            self.ctl("start", unit)
        except subprocess.CalledProcessError:
            if self.ctl("show", "-p", "Result", "--value", unit) != "start-limit-hit":
                raise
            self.ctl("reset-failed", unit)
            self.ctl("start", unit)

    def start(self, release, timer_active, receipts):
        self.locate_worker_cache(release, apply=True)
        self.restore_legacy_hub_receipts(release)
        runtime_home = Path(self.site["paths"]["runtime_home"])
        account = self.site["accounts"]["runtime"]
        if (release / "real_agent/compute_results.py").is_file():
            subprocess.run(["/usr/bin/mkdir", "-m", "0700", "-p", "--", runtime_home / "results"],
                           user=account["uid"], group=account["gid"], extra_groups=[], check=True)
        self.ctl("daemon-reload")
        self.start_unit(RUNTIME)
        if (self.systemd / HTTPS).is_file():
            self.ctl("start", HTTPS)
        self.start_unit(CONTROL)
        # A rollback can restore an earlier listen address. Use this release's
        # endpoint whenever it has a deployment snapshot.
        snapshot = release / "deployment.toml"
        site = read_site(snapshot) if snapshot.is_file() else self.site
        health_url = site["health_url"]
        for _ in range(20):
            try:
                with urllib.request.urlopen(health_url, timeout=2) as response:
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
        if site["gitlab"].get("mcp_enabled") and (release / "units" / REPLY_UNITS[0]).is_file():
            require(self.active(REPLY_UNITS[0]), "GitLab MCP reply listener did not start")
        require(receipts <= self.receipts(), "a confirmed reply receipt changed")
        if timer_active:
            self.ctl("start", TIMER)

    def restore_legacy_hub_receipts(self, release):
        if not (release / "real_agent/hub.py").is_file() or not self.database.exists():
            return
        marker = release / "real_agent/hub-journal-layout"
        if marker.is_file() and marker.read_text().strip() == "2":
            return
        if not any(row[1] == "issue_receipt" for row in self.rows("PRAGMA table_info(hub_requests)")):
            return
        with sqlite3.connect(self.database, timeout=5) as db:
            db.execute("""UPDATE tasks
                SET result_json=json_set(coalesce(result_json,'{}'), '$.hub_issue', json(r.issue_receipt))
                FROM hub_requests r
                WHERE tasks.noteable_type='Hub' AND tasks.note_id=r.id+500000000000000 AND r.issue_receipt IS NOT NULL""")

    @contextmanager
    def lock(self):
        self.state.mkdir(mode=0o700, exist_ok=True)
        trusted(self.state)
        with (self.state / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def runtime_mount_sources(self):
        runtime = self.site["accounts"]["runtime"]
        paths = self.site["paths"]
        endpoint = paths.get("docker_socket", f"/run/user/{runtime['uid']}/docker.sock")
        docker = ["/usr/sbin/runuser", "-u", runtime["user"], "--", "/usr/bin/docker",
                  "--host", f"unix://{endpoint}", "--config", paths["runtime_home"] + "/empty-docker-config"]

        def query(*args):
            return subprocess.check_output([*docker, *args], text=True, timeout=20, stderr=subprocess.DEVNULL,
                                           env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}).splitlines()

        containers = query("ps", "--all", "--quiet", "--no-trunc")
        require(all(re.fullmatch(r"[0-9a-f]{64}", name) for name in containers), "invalid Runtime container ID")
        return query("inspect", "--type", "container", "--format", "{{range .Mounts}}{{println .Source}}{{end}}",
                     *containers) if containers else []

    def prune(self, keep_paths, *, apply=False):
        """Preview or remove older deployments with no confirmed reference."""
        require(not os.path.lexists(self.state / "pending"), "finish the pending deployment before release cleanup")
        require(self.active(CONTROL) and self.active(RUNTIME), "active Agent services are required for release cleanup")
        current = self.current()
        protected = {current}
        keep_paths = list(keep_paths)
        trusted(self.releases)

        def protect(paths):
            for value in paths:
                path = Path(value)
                if path.is_absolute():
                    for location in (path, path.resolve()):
                        if self.releases.is_relative_to(location):
                            protected.update(self.releases.iterdir())
                        elif location.is_relative_to(self.releases):
                            protected.add(self.releases / location.relative_to(self.releases).parts[0])

        protect(keep_paths)
        previous = self.state / "previous/state.json"
        if os.path.lexists(previous.parent):
            checkpoint = json.loads(trusted(previous).read_text())
            rollback, _ = self.rollback_layout(checkpoint)
            require(rollback is not None and trusted(rollback).is_dir(), "invalid recorded rollback release")
            protected.add(rollback)
            snapshot_paths = checkpoint.get("backend_paths", {})
            require(isinstance(snapshot_paths, dict), "invalid recorded rollback backend paths")
            protect(snapshot_paths.values())
            keep_paths.extend(snapshot_paths.values())
        backends = self.settings()["backends"]
        require(isinstance(backends, dict), "invalid configured Worker backend paths")
        backend_paths = [entry["binary"] for entry in backends.values()]
        protect(backend_paths)
        keep_paths.extend(backend_paths)
        claude = self.site["agent"].get("claude_code")
        if claude is not None:
            protect((claude["binary"],))
            keep_paths.append(claude["binary"])
        candidates = [path for path in sorted(self.releases.iterdir()) if path not in protected
                      and FULL_SHA.fullmatch(path.name) and not path.is_symlink() and path.is_dir()]
        for record in self.runtime_environments.glob("*/environment.json"):
            saved = json.loads(record.read_text())
            require(isinstance(saved, dict), "invalid Runtime environment record")
            dependencies = saved.get("dependencies", {})
            require(isinstance(dependencies, dict) and all(isinstance(path, str) for path in dependencies.values()),
                    "invalid recorded Runtime dependencies")
            protect(dependencies.values())
        protect(self.runtime_mount_sources())
        protected.update(process_release_references(self.releases))
        for candidate in candidates:
            if candidate in protected:
                print(f"Retained referenced release: {candidate.name}")
                continue
            try:
                verify_release(candidate)
                if apply:
                    subprocess.run(["/usr/bin/rm", "-rf", "--one-file-system", "--preserve-root=all", "--",
                                    str(candidate)], check=True)
                    require(not candidate.exists(), "release directory is still present")
                print(f"{'Removed' if apply else 'Can remove'} historical release: {candidate.name}")
            except (OSError, subprocess.SubprocessError, DeploymentError) as error:
                protected.add(candidate)
                print(f"Retained historical release {candidate.name}: {error}", file=sys.stderr)
        self.prune_assets(current, protected, keep_paths, apply=apply)

    def prune_assets(self, current, releases, keep_paths, *, apply):
        helper = current / "tools/cli_assets.py"
        if not helper.is_file():
            return
        command = [sys.executable, "-I", "-B", str(trusted(helper))]
        flag = ["--apply"] if apply else []
        home = self.releases.parent
        cache = home / "cli-cache"
        for parent, kind in ((home, "release"), (self.state, "deployment"), (cache, "cli")):
            if os.path.lexists(parent):
                subprocess.run([*command, "prune-scratch", trusted(parent), kind, *flag], check=True)
        if os.path.lexists(cache):
            locks = [item for release in sorted(releases) if FULL_SHA.fullmatch(release.name) and release.is_dir()
                     for item in ("--lock-dir", trusted(release / "real_agent"))]
            keep = [item for path in keep_paths for item in ("--keep", path)]
            subprocess.run([*command, "prune", trusted(cache), *locks, *keep, *flag], check=True)

    def prune_after_apply(self, keep_paths):
        if keep_paths:
            try:
                self.prune(keep_paths, apply=True)
            except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, DeploymentError) as error:
                print(f"Release cleanup skipped: {error}", file=sys.stderr)

    def bootstrap(self, target, pending):
        require(not any(path.exists() or path.is_symlink()
                        for path in self.files(target) if path.parent == self.systemd),
                "existing Agent unit files require a running baseline or operator review")
        self.check_retired_files(target)
        if self.database.exists():
            self.quiescent()
        receipts = self.receipts() if self.database.exists() else set()
        prep = target / "tools/prepare.sh"
        # stage() validated this public snapshot against the root-managed host profile.
        env = {**os.environ, "RA_SITE_PROFILE": str(target / "deployment.toml")}
        subprocess.run(["/bin/bash", prep, "dependency-cache"], env=env, check=True)
        for project in self.settings()["projects"]:
            subprocess.run(["/bin/bash", prep, "project", project, "--traversal-acl"], env=env, check=True)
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
        units = [unit for unit in (CONTROL, RUNTIME, LAUNCH, HTTPS, PROXY, REPLY_UNITS[0])
                 if self.ctl("show", "-p", "LoadState", "--value", unit) == "loaded"]
        if units:
            self.ctl("stop", *units)
        enabled = [unit for unit in (CONTROL, RUNTIME, LAUNCH)
                   if self.ctl("show", "-p", "UnitFileState", "--value", unit) == "enabled"]
        if enabled:
            self.ctl("disable", *enabled)
        if (self.state / "worker-home.acl").exists():
            self.locate_worker_cache(None, apply=True)
        self.restore(pending, meta)
        self.ctl("daemon-reload")
        shutil.rmtree(pending)

    def switch(self, target=None, *, staging=None, keep_paths=()):
        previous = self.state / "previous"
        pending = self.state / "pending"
        with self.lock(), self.suspend_hub_admission():
            if pending.exists():
                require(target is None and staging is None, "unfinished switch; run rollback first")
                meta = json.loads((pending / "state.json").read_text())
                wanted, _ = self.rollback_layout(meta)
                if wanted is None:
                    self.undo_bootstrap(pending, meta)
                    print("Restored configuration before interrupted initial deployment")
                    return
                verify_release(wanted)
                self.check_rollback_backends(wanted, meta)
                receipts = self.receipts()
                if not (self.active(CONTROL) and self.active(RUNTIME)):
                    self.check_stopped_switch(wanted, meta["timer_active"], receipts, check_quiescence=True)
                else:
                    self.quiescent()
                    self.require_compatible_queue(wanted)
                running_timer = self.active(TIMER)
                try:
                    self.stop()
                    self.require_compatible_queue(wanted)
                except (OSError, subprocess.SubprocessError, ValueError, KeyError, DeploymentError, KeyboardInterrupt):
                    # Older Control releases can still admit a turn before they stop.
                    # Reopen the installed release so the accepted turn can drain.
                    installed = self.current()
                    self.require_compatible_queue(installed)
                    self.start(installed, running_timer, receipts)
                    raise
                self.restore(pending, meta)
                self.start(wanted, meta["timer_active"], receipts)
                shutil.rmtree(pending)
                print(f"Restored interrupted switch to {wanted.name}")
                return
            if staging is not None:
                target = stage(self, *staging)
            prior = None
            if target is None:
                require((previous / "state.json").is_file(), "no recorded rollback point")
                prior = json.loads((previous / "state.json").read_text())
            wanted = target if target is not None else self.rollback_layout(prior)[0]
            require(wanted is not None and wanted.parent == self.releases and FULL_SHA.fullmatch(wanted.name) is not None,
                    "invalid requested release")
            verify_release(wanted)
            if target is not None:
                self.release_inputs(target)
            else:
                self.check_rollback_backends(wanted, prior)
            if not self.installed():
                require(target is not None, "no active installation to roll back")
                self.bootstrap(target, pending)
                self.prune_after_apply(keep_paths)
                return
            current = self.current()
            if target is not None and current != wanted:
                self.check_retired_files(current, target)
            if current != wanted:
                verify_release(current)
            self.quiescent()
            self.require_compatible_queue(wanted)
            self.locate_worker_cache(wanted, apply=False)
            if wanted == current:
                print(f"Already running {current.name}")
                self.prune_after_apply(keep_paths)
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
                    self.require_compatible_queue(wanted)
                    # Freeze a coherent recovery copy after the last Control writer exits.
                    # A normal rollback continues to use the live database and its new receipts.
                    with sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True) as source:
                        with sqlite3.connect(pending / "agent.sqlite3") as destination:
                            source.backup(destination)
                    (pending / "agent.sqlite3").chmod(0o600)
                    receipts = self.receipts()
                    if target is not None:
                        self.check_retired_files(current, target)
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
                            self.check_stopped_switch(current, meta["timer_active"], receipts)
                            self.restore(pending, meta)
                        self.require_compatible_queue(current)
                        self.start(current, meta["timer_active"], receipts)
                    except (OSError, subprocess.SubprocessError, ValueError, KeyError, DeploymentError) as recovery:
                        raise DeploymentError(f"switch and recovery failed; checkpoint retained at {pending}") from recovery
                    shutil.rmtree(pending)
                    raise DeploymentError(f"switch failed; restored {current.name}: {error}") from error
                if previous.exists():
                    previous.rename(tmp / "older")
                pending.rename(previous)
                print(f"Active release {wanted.name}; rollback point {current.name}")
            self.prune_after_apply(keep_paths)


def verify_archive(path, digest, commit):
    require(FULL_SHA.fullmatch(commit) is not None and SHA256.fullmatch(digest) is not None,
            "full SHA and archive SHA256 required")
    with trusted(path).open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == digest, "archive checksum mismatch")
        stream.seek(0)
        recorded = subprocess.check_output(["git", "get-tar-commit-id"], stdin=stream, text=True).strip()
    require(recorded == commit, "archive commit mismatch")


def archive_worker_layout(path):
    worker = "agent/deploy/worker"
    with tarfile.open(path, mode="r:") as archive:
        names = set(archive.getnames())
        units = {name for name, member in ((HTTPS, f"{worker}/systemd/{HTTPS}"),
                                          (REPLY_UNITS[0], f"{worker}/{REPLY_UNITS[0]}"))
                 if member in names}
        with archive.extractfile(f"{worker}/real-agent-worker@.service") as template:
            direct_model = b"@MODEL_CREDENTIAL@" in template.read()
    return units, direct_model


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
                           env={**os.environ, "RA_SITE_PROFILE": str(SITE_PROFILE)}, check=True)
    verify_release(release)
    require(all(source.is_file() and not source.is_symlink() for source in host.files(release).values()),
            "release lacks required unit or site files")
    snapshot = release / "deployment.toml"
    require(read_site(snapshot) == host.site, "staged release uses a different site profile")
    if host.site.get("managed_agent"):
        hostname = host.site["hostname"]
        expected = archived_agent_profile(archive, hostname)
        installed = trusted(release / agent_profile_path(hostname)).read_bytes()
        require(installed == expected, "staged managed agent profile differs from the archive")
        print(f"Managed agent profile SHA256: {hashlib.sha256(installed).hexdigest()}")
    units = [CONTROL, RUNTIME, LAUNCH, TIMER]
    if (release / "units" / REPLY_UNITS[0]).is_file():
        units.extend(REPLY_UNITS)
    subprocess.run(["systemd-analyze", "verify", "--man=no", "--recursive-errors=no",
                    *(release / "units" / unit for unit in units)], check=True)
    return release


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("plan", "apply"):
        action = actions.add_parser(name)
        if name == "plan":
            action.add_argument("--locked-cli", action="store_true", help="preview a release that resolves locked CLI inputs")
        action.add_argument("archive", type=Path)
        action.add_argument("sha256")
        action.add_argument("commit")
        action.add_argument("worker_base", type=Path)
        action.add_argument("opencode", type=Path)
    actions.add_parser("rollback")
    prune = actions.add_parser("prune", help="preview or remove unreferenced historical releases")
    prune.add_argument("worker_base", type=Path)
    prune.add_argument("--keep", action="append", type=Path, default=[])
    prune.add_argument("--apply", action="store_true")
    actions.add_parser("dispatch", help="select candidate projects for acceptance").add_argument("selection")
    return parser.parse_args()


def main():
    args = parse_args()
    require(os.geteuid() == 0, "run as root on the configured deployment host")
    trusted(Path(__file__).absolute())
    publishing = args.action in ("plan", "apply")
    if publishing:
        verify_archive(args.archive, args.sha256, args.commit)
    host = Deployment(read_site(SITE_PROFILE, archive=args.archive if publishing else None))
    if args.action == "dispatch":
        host.dispatch(args.selection)
        return
    if args.action == "rollback":
        host.switch()
        return
    if args.action == "prune":
        with host.lock():
            host.prune(tuple(trusted(path) for path in (args.worker_base, *args.keep)), apply=args.apply)
        return
    unit_names, direct_model = archive_worker_layout(args.archive)
    check_model_credentials(host.config, host.site["agent"], direct_model=direct_model)
    if host.site["gitlab"].get("mcp_enabled"):
        check_credential(host.config / GITLAB_MCP_CREDENTIAL, "GitLab MCP credential")
    if host.site["gitlab"].get("mcp_dry_run_enabled"):
        check_credential(host.config / GITLAB_MCP_DRY_RUN_CREDENTIAL, "GitLab MCP dry-run credential")
    trusted(args.worker_base)
    locked_cli = args.locked_cli if args.action == "plan" else os.environ.get("RA_FETCH_LOCKED_CLI") == "1"
    binaries = [args.opencode]
    if "claude_code" in host.site["agent"]:
        binaries.append(Path(host.site["agent"]["claude_code"]["binary"]))
    for binary in binaries:
        if not locked_cli or binary.exists() or binary.is_symlink():
            require(trusted(binary).is_file(), "configured CLI input is not a file")
    current = host.current().name if host.installed() else "fresh installation"
    print(f"Current {current}; requested {args.commit}")
    for destination in host.files(host.releases / args.commit, unit_names=unit_names):
        print(destination)
    print(f"{host.worker_settings} (backend paths and migration of old resource settings)")
    if args.action == "apply":
        trusted(host.releases.parent.parent)
        host.releases.parent.mkdir(mode=0o755, exist_ok=True)
        trusted(host.releases.parent)
        host.releases.mkdir(mode=0o755, exist_ok=True)
        trusted(host.releases)
        host.switch(staging=(args.archive, args.sha256, args.commit, args.worker_base, args.opencode),
                    keep_paths=(args.worker_base, args.opencode))


if __name__ == "__main__":
    try:
        main()
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, tarfile.TarError, DeploymentError) as exc:
        sys.exit(f"Deployment failed: {exc}")
