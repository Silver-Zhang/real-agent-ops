"""Persistent compute environments governed by the existing Runtime owner lock."""
from __future__ import annotations

import base64
import errno
import hashlib
import json
import logging
import os
import stat
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict
from datetime import date
from pathlib import Path

from . import compute_results
from .evidence import durable_bytes
from .handoff import MAX_ARCHIVE_BYTES, unpack_source
from .local_docker import COMPUTE_POLICY, ComputeLimits, DEFAULT_COMPUTE_LIMITS, DockerError, STANDARD_IMAGE
from .local_runtime import _publish_source, _write_json
from .terminal import Terminal, read_terminal
from .dependencies import mount_paths, package_directory
from .deployment import CONTROL_UID, ENV_KEY, checked_worker_directory, mr_path, worker_uid
from .remote import ImageRef
from .retention_files import open_directory, rotate_service_log, slot_files
from .storage import StorageBudget
from .worker_slots import acl

LEASE = re.compile(r"note-[1-9][0-9]{0,18}")
SESSION = re.compile(r"[a-zA-Z0-9_-]{1,32}")
RUNNING = {"creating", "running", "stopping"}
MODES = {"temporary", "paused", "persistent"}


class Environments:
    def __init__(self, runtime, docker, *, clock=time.monotonic, idle_seconds=COMPUTE_POLICY["idle_seconds"],
                 watch=True, shared_workspaces=None, data_root=None, allowed_images=(),
                 max_environments=COMPUTE_POLICY["max_environments"],
                 max_lease_seconds=COMPUTE_POLICY["max_lease_seconds"]):
        self.runtime, self.docker, self.clock = runtime, docker, clock
        self.allowed_images = frozenset((STANDARD_IMAGE, *allowed_images))
        if any(not ImageRef.from_spec(image).pinned for image in self.allowed_images):
            raise ValueError("compute image must be pinned by digest")
        self.idle_seconds = idle_seconds
        self.shared_workspaces = Path(shared_workspaces).absolute() if shared_workspaces else None
        self.data_root = Path(data_root).absolute() if data_root else None
        if self.data_root is not None:
            self.runtime.storage = StorageBudget(runtime.root, runtime.storage.policy, shared_environments=self.data_root)
        self.root = runtime.root / "environments"
        self.root.mkdir(mode=0o700, exist_ok=True)
        # A fence outlives RPC ordering and service restarts.
        self.fences = self.root / "fences"
        self.fences.mkdir(mode=0o700, exist_ok=True)
        self.lock = runtime.lock
        self.terminals = {}
        if type(max_environments) is not int or max_environments < 1:
            raise ValueError("invalid compute concurrency")
        self.max_environments = max_environments
        if (type(max_lease_seconds) is not int or max_lease_seconds < 0
                or (max_lease_seconds == 0 and not self.shared_workspaces)):
            raise ValueError("invalid compute lease ceiling")
        self.max_lease_seconds = max_lease_seconds
        self.waiting = {}
        self.quarantined = set()
        self.closed = threading.Event()
        for record in self.root.glob("*/environment.json"):
            state = self.load(record.parent)
            if state["status"] == "cleanup_blocked":
                if not self.shared_workspaces:
                    raise ValueError("persistent compute cleanup requires review")
                self.quarantined.add(record.parent)
                continue
            if state["status"] in RUNNING or state["lease"] is not None:
                try:
                    self.cleanup(record.parent, state, "temporary" if state["mode"] == "temporary" else "paused")
                except ValueError:
                    if record.parent not in self.quarantined:
                        raise
        self.legacy_file = runtime.root / "legacy-builds.json"
        if self.data_root is not None:
            if not self.legacy_file.exists():
                legacy = []
                for build in self.data_root.glob("*/mr-*/build"):
                    key = f"{build.parent.parent.name}-{build.parent.name}"
                    if ENV_KEY.fullmatch(key):
                        with open_directory(build) as fd:
                            if os.listdir(fd):
                                legacy.append(key)
                _write_json(self.legacy_file, sorted(legacy))
            for record in self.root.glob("*/environment.json"):
                state = self.load(record.parent)
                if state.get("keep_pending") and record.parent not in self.quarantined:
                    try:
                        self.finish_keep(record.parent, state)
                    except (OSError, RuntimeError, ValueError):
                        logging.getLogger(__name__).warning("Result delivery for %s needs retry", record.parent.name)
        self.watcher = None
        if watch:
            self.watcher = threading.Thread(target=self.watch, daemon=True)
            self.watcher.start()

    def watch(self):
        while not self.closed.wait(2):
            try:
                self.reap()
            except Exception:
                self.runtime.poisoned = True

    def capacity(self, directory):
        # Shared leases reuse the MR's build and terminal logs across tasks.
        task = self.data_directory(directory) if self.shared_workspaces else None
        self.runtime.storage.check(task)

    def reap(self):
        with self.lock:
            for record in self.root.glob("*/environment.json"):
                state = self.load(record.parent)
                if state["status"] != "running":
                    continue
                sessions = [terminal for (directory, _), terminal in self.terminals.items()
                            if directory == record.parent]
                if any(terminal.failed for terminal in sessions):
                    self.reap_environment(record.parent, state, "paused", incomplete=True)
                    continue
                try:
                    self.capacity(record.parent)
                except (OSError, ValueError, RuntimeError):
                    if self.reap_environment(record.parent, state, "paused"):
                        state["storage_limited"] = True
                        self.save(record.parent, state)
                    continue
                if state["deadline"] and self.clock() >= state["deadline"]:
                    self.reap_environment(record.parent, state, "temporary" if state["mode"] == "temporary" else "paused")

    def reap_environment(self, directory, state, mode, *, incomplete=False):
        try:
            self.cleanup(directory, state, mode)
        except ValueError:
            if directory not in self.quarantined:
                raise
            return False
        if incomplete:
            self.block(directory, state)
        return True

    def directory(self, key):
        if not isinstance(key, str) or not ENV_KEY.fullmatch(key):
            raise ValueError("invalid environment identity")
        return self.root / key

    def data_directory(self, directory):
        return self.data_root / mr_path(directory.name) if self.data_root else directory

    def session_directory(self, directory):
        return self.data_directory(directory) / ("logs" if self.data_root else "sessions")

    def load(self, directory):
        return json.loads((directory / "environment.json").read_text())

    def save(self, directory, state):
        _write_json(directory / "environment.json", state)

    def block(self, directory, state):
        if self.shared_workspaces:
            self.quarantined.add(directory)
        else:
            self.runtime.poisoned = True
        state.update(status="cleanup_blocked")
        self.save(directory, state)

    def identity(self, state):
        return state["id"] or state["name"]

    def dependency_args(self, directory, state):
        mounts = state.get("dependencies", {})
        if not isinstance(mounts, dict):
            raise ValueError("invalid dependency mounts")
        policy = state.get("package_policy")
        if not mounts and policy is None:
            return {}
        if not self.shared_workspaces or state["mode"] != "temporary":
            raise ValueError("submodules require a temporary shared workspace")
        paths = mount_paths(directory.name.split("-")[0], mounts)
        if policy is not None:
            paths["/ra-packages"] = str(package_directory(directory.name, policy))
        return {"dependencies": paths}

    def finish_keep(self, directory, state):
        pending = state["keep_pending"]
        if state["status"] not in ("paused", "destroyed") or state["lease"] is not None:
            raise ValueError("stop the computing environment before saving results")
        files = pending["files"]
        if "sources" not in pending:
            pending["sources"] = compute_results.source_identities(self.data_directory(directory) / "build", files)
            self.save(directory, state)
        paths = compute_results.publish(self.runtime.storage, directory.name, pending["note"], files, pending["sources"])
        state["kept_results"] = {"note": pending["note"], "files": files, "paths": paths}
        del state["keep_pending"]
        self.save(directory, state)
        return {"paths": paths}

    def keep(self, directory, state, lease, files):
        files = compute_results.selection(files)
        if self.data_root is None or state["last_lease"] != lease:
            raise ValueError("keep requires the current shared Runtime lease")
        request = {"note": lease, "files": files}
        saved = state.get("kept_results", {})
        if saved.get("note") == lease:
            if saved["files"] != files:
                raise ValueError("a different selection was already saved for this comment")
            return {"paths": saved["paths"]}
        pending = state.get("keep_pending")
        if pending and (pending["note"] != lease or pending["files"] != files):
            raise ValueError("retry the original selection first")
        if not state.get("keep_pending"):
            if state["lease"] != lease or state["status"] != "running":
                raise ValueError("keep requires an active compute task")
            if any(key[0] == directory and terminal.thread.is_alive() for key, terminal in self.terminals.items()):
                return {"error": "Wait for the running compute command to finish before keep."}
            for name in files:
                with compute_results.source_file(self.data_directory(directory) / "build", name):
                    pass  # An invalid selection must not fence later compute tasks.
            state["keep_pending"] = request
            self.save(directory, state)
        if state["lease"] == lease:
            self.cleanup(directory, state, "temporary" if state["mode"] == "temporary" else "paused")
        return self.finish_keep(directory, state)

    def compute_budget(self, overrides):
        ceiling = asdict(getattr(self.docker, "compute_limits", DEFAULT_COMPUTE_LIMITS))
        defaults = {key: min(COMPUTE_POLICY[key], maximum) for key, maximum in ceiling.items()}
        limits = ComputeLimits(**{**defaults, **overrides})
        if any(value > ceiling[key] for key, value in asdict(limits).items()):
            raise ValueError("project compute budget exceeds Runtime ceilings")
        return limits

    def docker_args(self, directory, state):
        options = self.dependency_args(directory, state)
        if state.get("limits") is not None:
            options["limits"] = ComputeLimits(**state["limits"])
        return options

    def cleanup(self, directory, state, mode):
        remove = mode == "temporary"
        try:
            state.update(status="stopping")
            self.save(directory, state)
            image = state.get("image", STANDARD_IMAGE)
            options = self.docker_args(directory, state)
            if state["id"] is None:
                # An interrupted create may have reached the daemon before its
                # immutable ID was written. Check the ownership labels first.
                state["id"] = self.docker.find_environment(
                    state["name"], state["owner"], image, **options)
            if state["id"] is not None:
                self.docker.check_environment(state["id"], state["owner"], image, **options)
                self.docker.stop(state["id"])
                if remove:
                    self.docker.remove_environment(state["id"])
            for key in list(self.terminals):
                if key[0] == directory:
                    self.terminals[key].finish()
                    del self.terminals[key]
            for record in self.session_directory(directory).glob("*/state.json"):
                previous = json.loads(record.read_text())
                if previous["status"] == "starting":
                    _write_json(record, {"status": "interrupted", "exit_code": None, "truncated": False})
            state.update(status="destroyed" if remove else "paused", lease=None, deadline=0)
            if remove:
                state["id"] = None
            self.save(directory, state)
        except Exception:
            self.block(directory, state)
            raise ValueError("persistent compute cleanup unconfirmed") from None

    def shared_source(self, directory):
        source = checked_worker_directory(self.shared_workspaces, directory.name, "repo", worker_uid())
        if not os.access(source, os.R_OK | os.X_OK) or os.access(source, os.W_OK):
            raise ValueError("exact read-only Workspace ACL grant required")
        return source

    def ensure_build(self, key):
        path = self.data_directory(self.directory(key)) / "build"
        try:
            with open_directory(path) as fd:
                info = os.fstat(fd)
                if info.st_uid != os.getuid() or info.st_mode & 0o027:
                    raise ValueError("shared build directory ownership or permissions invalid")
            return {}
        except FileNotFoundError:
            observed = self.retention("workspace", key=key)
            if observed.get("skip") or observed["container"]:
                raise ValueError("cannot replace a build directory while compute is active or unconfirmed")
        with open_directory(path.parent.parent) as fd:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError("unsafe build project directory")
            try:
                os.mkdir(path.parent.name, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
        with open_directory(path.parent) as fd:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError("unsafe build MR directory")
            uid = worker_uid()
            os.mkdir(path.name, 0o700, dir_fd=fd)
            try:
                with open_directory(path) as build:
                    acl(build, f"u:{uid}:rx,d:u:{uid}:rx,g::---,o::---,d:g::---,d:o::---")
            except (OSError, subprocess.SubprocessError):
                os.rmdir(path.name, dir_fd=fd)
                raise
        return {}

    def acquire(self, directory, lease, mode, seconds, image, dependencies=None, package_policy=None, *,
                limits=None, reopen=False):
        dependencies = {} if dependencies is None else dependencies
        budget = self.compute_budget(limits or {})
        if limits is not None or budget != getattr(self.docker, "compute_limits", DEFAULT_COMPUTE_LIMITS):
            limits = asdict(budget)
        options = self.docker_args(directory, {"mode": mode, "dependencies": dependencies,
                                              "package_policy": package_policy, "limits": limits})
        if image not in self.allowed_images:
            raise ValueError("compute image is not permitted")
        if (mode not in MODES or type(seconds) is not int or seconds < 0
                or (self.max_lease_seconds and (seconds == 0 or seconds > self.max_lease_seconds))
                or (seconds == 0 and (not self.shared_workspaces or mode != "temporary"))):
            raise ValueError("invalid environment lease")
        if not self.shared_workspaces:
            self.reap()
        if self.runtime.poisoned:
            raise ValueError("compute admission blocked")
        if directory in self.quarantined:
            raise ValueError("environment requires operator review")
        if (directory / "environment.json").exists() and self.load(directory).get("keep_pending"):
            raise ValueError("pending result delivery protects the build")
        used = len(self.quarantined) + sum(
            path.parent != directory and self.load(path.parent)["status"] in RUNNING
            for path in self.root.glob("*/environment.json"))
        if self.shared_workspaces and not reopen:
            birthday = self.clock()
            self.waiting = {key: end for key, end in self.waiting.items() if not end or end > birthday}
            waiting_key = (directory, lease)
            self.waiting.setdefault(waiting_key, birthday + seconds if seconds else 0)
            if used >= self.max_environments or next(iter(self.waiting)) != waiting_key:
                return {"status": "waiting"}
            del self.waiting[waiting_key]
        elif used >= self.max_environments:
            raise ValueError("global environment budget exhausted")
        build = self.data_directory(directory) / "build"
        if self.shared_workspaces:
            for path in (build, *build.parents):
                if path.is_symlink():
                    raise ValueError("unsafe shared build ancestry")
            info = build.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o027:
                raise ValueError("shared build directory must be provisioned with Worker read ACL")
        self.capacity(directory)
        directory.mkdir(mode=0o700, exist_ok=True)
        if not self.shared_workspaces:
            build.mkdir(mode=0o700, exist_ok=True)
        self.session_directory(directory).mkdir(mode=0o700, exist_ok=True)
        if not self.shared_workspaces:
            for name in ("workspace", "source-evidence"):
                (directory / name).mkdir(mode=0o700, exist_ok=True)
        record = directory / "environment.json"
        owner = hashlib.sha256(str(directory).encode()).hexdigest()
        state = self.load(directory) if record.exists() else {
            "name": "real-agent-env-" + owner[:24], "owner": owner, "status": "destroyed", "id": None,
            "lease": None, "mode": mode, "deadline": 0, "last_lease": None,
        }
        # The durable label/name identify this environment across an offline
        # state-root move. Newly created containers must use that same label.
        owner = state["owner"]
        if not re.fullmatch(r"[0-9a-f]{64}", owner) or state["name"] != "real-agent-env-" + owner[:24]:
            raise ValueError("invalid recorded environment identity")
        if state["status"] == "cleanup_blocked" or state["lease"] not in (None, lease):
            raise ValueError("environment already leased or blocked")
        if state["id"] is not None and state.get("image", STANDARD_IMAGE) != image:
            raise ValueError("existing environment uses a different image")
        if state["id"] is not None and (dependencies != state.get("dependencies", {})
                                        or package_policy != state.get("package_policy")
                                        or limits != state.get("limits")):
            raise ValueError("existing container uses different dependencies or budgets")
        if state["lease"] == lease:
            return self.summary(state)
        if state["last_lease"] == lease and not reopen:
            raise ValueError("expired lease is not replayed")
        source = self.shared_source(directory) if self.shared_workspaces else directory / "workspace"
        shared = self.shared_workspaces is not None
        if state["id"] is not None and state.get("shared", False) != shared:
            raise ValueError("existing container uses another source layout")
        mounts = options.get("dependencies", {})
        for dest, host in mounts.items():
            tree = Path(host)
            if (tree.resolve(strict=True) != tree or not tree.is_dir() or tree.stat().st_uid != CONTROL_UID
                    or tree.stat().st_mode & 0o027 or os.access(tree, os.W_OK)):
                raise ValueError("invalid read-only dependency cache")
            if dest == "/ra-packages":
                continue
            # A nested gitlink lives inside its parent's immutable tree.
            relative = Path(dest).relative_to("/workspace")
            if not any("/workspace/" + str(parent) in mounts for parent in relative.parents):
                target = source / relative
                if target.resolve(strict=True) != target or not target.is_dir() or any(target.iterdir()):
                    raise ValueError("invalid submodule mount point")
        state.pop("storage_limited", None)
        prior_status = state["status"]
        state.update(lease=lease, last_lease=lease, mode=mode, deadline=self.clock() + seconds if seconds else 0,
                     status="creating", shared=shared, image=image, dependencies=dependencies,
                     package_policy=package_policy, limits=limits)
        self.save(directory, state)
        try:
            if state["id"] is None:
                self.docker.preflight(image)
                state["id"] = self.docker.create_environment(state["name"], owner, source, build,
                                                            shared=shared, image=image, **options)
                self.save(directory, state)
            self.docker.check_environment(state["id"], owner, image, **options)
            if prior_status != "running" or not self.docker.inspect(state["id"])["Running"]:
                self.docker.start(state["id"])
            if not self.docker.inspect(state["id"])["Running"]:
                raise ValueError("container startup not confirmed")
            self.docker.verify_environment_limits(state["id"], limits=options.get("limits"))
            if shared:
                self.docker.verify_shared_workspace(state["id"], source, build)
                if mounts:
                    self.docker.prepare_dependency_view(state["id"], mounts)
            state["status"] = "running"
            self.save(directory, state)
        except Exception as exc:
            self.cleanup(directory, state, "temporary")
            if isinstance(exc, DockerError):
                logging.getLogger(__name__).warning("compute startup failed: %s", exc.diagnostic)
            raise ValueError("persistent environment startup failed") from None
        return self.summary(state)

    @staticmethod
    def summary(state):
        return {key: state[key] for key in ("status", "mode", "deadline", "lease")}

    def session(self, directory, state, action, params):
        session = params.get("session")
        if not isinstance(session, str) or not SESSION.fullmatch(session):
            raise ValueError("invalid terminal identity")
        path = self.session_directory(directory) / session
        terminal = self.terminals.get((directory, session))
        if action == "open":
            if path.exists():
                raise ValueError("terminal name already used; reconnect with its cursor")
            argv = params.get("argv", ["/bin/bash", "--noprofile", "--norc"])
            tty = params.get("tty", True)
            if (type(tty) is not bool or not isinstance(argv, list) or not argv
                    or not argv[0] or any(not isinstance(s, str) or "\x00" in s for s in argv)):
                raise ValueError("invalid terminal command")
            command, env = self.docker.terminal_command(state["id"], argv, tty)
            try:
                self.terminals[directory, session] = Terminal(
                    path, command, env, tty, min_free_bytes=self.runtime.storage.policy.min_free_bytes)
                _write_json(path / "binding.json", {"lease": state["lease"], "source_sha256": state.get("source_sha256")})
                self.save(directory, state)
            except Exception as error:
                if isinstance(error, OSError) and error.errno == errno.E2BIG and (directory, session) not in self.terminals:
                    (path / "state.json").unlink()
                    path.rmdir()
                    return {"error": "Command exceeds the operating system argument limit. Use a script or input file."}
                self.cleanup(directory, state, "paused")
                self.block(directory, state)
                raise ValueError("terminal startup unconfirmed") from None
            return {"session": session}
        if state["mode"] == "temporary" and json.loads((path / "binding.json").read_text())["lease"] != state["lease"]:
            raise ValueError("terminal belongs to a different task")
        if action == "read" and path.is_dir():
            if terminal:
                return terminal.read(params.get("stream", "stdout"), params.get("offset", 0))
            saved = json.loads((path / "state.json").read_text())
            return read_terminal(path, params.get("stream", "stdout"), params.get("offset", 0),
                                 exit_code=saved.get("exit_code"), truncated=saved.get("truncated", False))
        if terminal is not None:
            if action == "write":
                return {"written": terminal.write(params["data"])}
            if action == "resize":
                terminal.resize(params["rows"], params["cols"])
                return {}
        raise ValueError("terminal operation refused")

    def call(self, key, lease, action, **params):
        directory = self.directory(key)
        if not isinstance(lease, str) or not LEASE.fullmatch(lease):
            raise ValueError("invalid environment lease")
        with self.lock:
            if action == "ensure-build" and self.shared_workspaces and self.data_root:
                return self.ensure_build(key)
            fence = self.fences / f"{key}-{lease}.json"
            if action == "limits":
                limits = self.compute_budget(params.get("limits", {}))
                return {"cpus": limits.cpus, "memory_bytes": limits.memory_bytes, "pids": limits.pids,
                        "runtime_slots": self.max_environments, "max_lease_seconds": self.max_lease_seconds}
            if action == "acquire":
                if fence.exists():
                    raise ValueError("environment lease fenced")
                seconds = params.get("seconds", self.max_lease_seconds)
                return self.acquire(directory, lease, params.get("mode", "temporary"), seconds,
                                    params.get("image", STANDARD_IMAGE), params.get("dependencies"),
                                    params.get("package_policy"), limits=params.get("limits"))
            if action == "abort":
                self.waiting.pop((directory, lease), None)
                _write_json(fence, {"key": key, "lease": lease})
                if not (directory / "environment.json").exists():
                    return {"status": "absent", "lease": None}
            state = self.load(directory)
            if action == "keep":
                if directory in self.quarantined or fence.exists() or params.keys() != {"files"}:
                    raise ValueError("keep unavailable")
                try:
                    return self.keep(directory, state, lease, params["files"])
                except (OSError, ValueError, RuntimeError) as exc:
                    if state.get("keep_pending"):
                        return {"error": "Saving results is pending. Original build retained; retry keep with the same files."}
                    if isinstance(exc, (FileNotFoundError, NotADirectoryError, OSError)):
                        return {"error": "Select existing regular files under /build; links are refused."}
                    return {"error": str(exc)}
            if action == "status":
                return self.summary(state)
            if action == "report":
                if lease != state["last_lease"]:
                    raise ValueError("environment evidence lease mismatch")
                sessions = []
                for path in sorted(self.session_directory(directory).glob("*/binding.json")):
                    binding = json.loads(path.read_text())
                    if binding["lease"] != lease:
                        continue
                    observed = json.loads((path.parent / "state.json").read_text())
                    status = observed["status"]
                    terminal = self.terminals.get((directory, path.parent.name))
                    sessions.append({"run_id": path.parent.name, "status": status,
                                     "exit_code": observed.get("exit_code"), "source_sha256": binding["source_sha256"],
                                     "truncated": observed.get("truncated", False) or bool(terminal and terminal.truncated),
                                     "log_sha256": observed.get("log_sha256")})
                report = {"sessions": sessions}
                if state.get("keep_pending"):
                    report["keep_pending"] = True
                if state.get("kept_results", {}).get("note") == lease:
                    report["kept_results"] = state["kept_results"]["paths"]
                return report
            if action == "abort":
                if state["last_lease"] != lease:
                    # This lease is fenced even if admission never reached the
                    # daemon. Never operate on another note's container.
                    if state["lease"] == lease:
                        raise ValueError("inconsistent active lease")
                    return {"status": "absent", "lease": None}
                if state["lease"] not in (None, lease):
                    raise ValueError("abort lease mismatch")
                if state["status"] == "cleanup_blocked":
                    raise ValueError("environment requires operator review")
                if state["status"] in RUNNING:
                    self.cleanup(directory, state, "temporary" if state["mode"] == "temporary" else "paused")
                return self.summary(state)
            if action == "destroy":
                if state["lease"] not in (None, lease):
                    raise ValueError("active environment protected")
                self.cleanup(directory, state, "temporary")
                return self.summary(state)
            if action == "release" and state["lease"] is None and state["last_lease"] == lease and state["status"] in ("paused", "destroyed"):
                return self.summary(state)
            if (state["lease"] != lease or state["status"] != "running"
                    or (state["deadline"] and self.clock() >= state["deadline"])):
                raise ValueError("environment lease unavailable")
            if action == "reopen":
                if state["mode"] != "temporary" or not state.get("shared") or fence.exists():
                    raise ValueError("environment cannot reopen")
                if any(key[0] == directory and terminal.thread.is_alive() for key, terminal in self.terminals.items()):
                    return {"status": "busy"}
                dependencies = params["dependencies"]
                self.dependency_args(directory, {**state, "dependencies": dependencies})
                deadline = state["deadline"]
                self.cleanup(directory, state, "temporary")
                remaining = int(deadline - self.clock()) if deadline else 0
                if deadline and remaining < 1:
                    raise ValueError("compute deadline reached during reopen")
                return self.acquire(directory, lease, state["mode"], remaining, state["image"], dependencies,
                                    state.get("package_policy"), limits=state.get("limits"), reopen=True)
            if action == "release":
                if state["mode"] == "persistent" and self.docker.inspect(state["id"])["Running"]:
                    state.update(lease=None, deadline=self.clock() + self.idle_seconds)
                    self.save(directory, state)
                else:
                    self.cleanup(directory, state, "temporary" if state["mode"] == "temporary" else "paused")
                return self.summary(state)
            if action == "sessions":
                sessions = []
                for record in sorted(self.session_directory(directory).glob("*/state.json")):
                    if (state["mode"] == "temporary" and
                            json.loads((record.parent / "binding.json").read_text())["lease"] != lease):
                        continue
                    session = record.parent.name
                    observed = json.loads(record.read_text())
                    terminal = self.terminals.get((directory, session))
                    sessions.append({"session": session, "active": bool(terminal and terminal.thread.is_alive()),
                                     "status": observed["status"], "exit_code": observed.get("exit_code")})
                return {"sessions": sessions}
            if action == "sync":
                if state.get("shared"):
                    raise ValueError("shared Workspace is already mounted at /workspace")
                if any(key[0] == directory and terminal.thread.is_alive() for key, terminal in self.terminals.items()):
                    raise ValueError("close or exit active terminals before publishing source")
                # Stop kills surviving detached children before replacing /src.
                try:
                    encoded = params["archive"]
                    if len(encoded) > (MAX_ARCHIVE_BYTES + 2) // 3 * 4:
                        raise ValueError("source frame too large")
                    raw = base64.b64decode(encoded, validate=True)
                    digest = hashlib.sha256(raw).hexdigest()
                    archive = directory / "source-evidence" / (digest + ".tar")
                    self.runtime.storage.check(reserve=2 * len(raw))
                    if archive.exists():
                        if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
                            raise ValueError("prior compute source evidence corrupt")
                    else:
                        durable_bytes(archive, raw)
                    with tempfile.TemporaryDirectory(prefix="source-", dir=directory) as temp:
                        unpack_source(raw, Path(temp))
                        self.docker.check_environment(state["id"], state["owner"], state.get("image", STANDARD_IMAGE),
                                                      **self.docker_args(directory, state))
                        self.docker.stop(state["id"])
                        _publish_source(Path(temp), directory / "workspace")
                    state["source_sha256"] = digest
                    self.docker.start(state["id"])
                    if not self.docker.inspect(state["id"])["Running"]:
                        raise ValueError("source environment restart unconfirmed")
                    self.docker.verify_environment_limits(state["id"], limits=self.docker_args(directory, state).get("limits"))
                    self.save(directory, state)
                except Exception:
                    self.cleanup(directory, state, "paused")
                    raise ValueError("source publication failed") from None
                return {"source_sha256": state["source_sha256"]}
            if action == "open":
                self.docker.check_environment(state["id"], state["owner"], state.get("image", STANDARD_IMAGE),
                                              **self.docker_args(directory, state))
            return self.session(directory, state, action, params)

    def retention(self, action, *, key=None, apply=False, today=None, cutoff=None):
        if not self.shared_workspaces:
            raise ValueError("retention requires the shared Worker layout")
        with self.lock:
            if action == "logs":
                return rotate_service_log(self.runtime.root / "service.log", date.fromisoformat(today),
                                          date.fromisoformat(cutoff), apply=apply)
            if action == "inventory":
                paths = [path for path in self.root.iterdir() if ENV_KEY.fullmatch(path.name)]
                result = {"keys": [path.name for path in paths]}
                if hasattr(self.docker, "labeled_environments"):
                    try:
                        names = {self.load(path)["name"] for path in paths if (path / "environment.json").is_file()}
                        result["unconfirmed"] = len(self.docker.labeled_environments() - names)
                    except (DockerError, OSError, ValueError, KeyError):
                        result["inventory_unavailable"] = True
                return result
            if action == "legacy-builds":
                return {"builds": json.loads(self.legacy_file.read_text())}
            if action not in ("workspace", "review-build", "retry-keep"):
                raise ValueError("unknown Runtime retention action")
            directory = self.directory(key)
            record = directory / "environment.json"
            state = self.load(directory) if record.exists() else None
            if (directory in self.quarantined or state and state["status"] == "cleanup_blocked"
                    or any(path == directory and (not deadline or deadline > self.clock())
                           for (path, _), deadline in self.waiting.items())
                    or state and state["lease"] and (not state["deadline"] or state["deadline"] > self.clock())):
                return {"skip": "active or unconfirmed Runtime lease"}
            if action == "retry-keep":
                if not state or not state.get("keep_pending"):
                    return {"paths": (state or {}).get("kept_results", {}).get("paths", [])}
                return self.finish_keep(directory, state)
            if state and state.get("keep_pending"):
                return {"skip": "pending result delivery; retry keep before cleaning the build"}
            if self.data_root is not None and not self.legacy_file.is_file():
                return {"skip": "legacy build inventory unavailable; restart Runtime to inventory existing data"}
            legacy = json.loads(self.legacy_file.read_text()) if self.legacy_file.exists() else []
            if action == "review-build":
                if key in legacy:
                    legacy.remove(key)
                    _write_json(self.legacy_file, legacy)
                return {"reviewed": key}
            names = self.docker.labeled_environments() if hasattr(self.docker, "labeled_environments") else ()
            expected_name = "real-agent-env-" + hashlib.sha256(str(directory).encode()).hexdigest()[:24]
            if not state and expected_name in names:
                return {"skip": "container ownership has no matching Runtime journal"}
            data = self.data_directory(directory)
            build = data / "build"
            if os.path.lexists(build) and (build.is_symlink() or not build.is_dir()):
                return {"skip": "invalid build directory requires review"}
            retained = key in legacy and build.exists() and any(build.iterdir())
            if retained and apply:
                return {"skip": "legacy build requires review before cleanup"}
            orphan = bool(state and (state["id"] or state["status"] in RUNNING or state["lease"] or state["name"] in names))
            if orphan and apply:
                self.cleanup(directory, state, "temporary")
            if apply:
                self.waiting = {ticket: deadline for ticket, deadline in self.waiting.items() if ticket[0] != directory}
            size = slot_files(data, apply=apply)
            if data != directory:
                size += slot_files(directory, apply=apply)
            if apply and key in legacy:
                legacy.remove(key)
                _write_json(self.legacy_file, legacy)
            result = {"bytes": size, "container": orphan, "retained_outputs": retained}
            if apply and self.data_root is not None:
                root = self.runtime.storage.results_root
                location = root / mr_path(key)
                if location.exists():
                    result["kept_results"] = {batch.name: [str(p.relative_to(root.parent)) for p in sorted(batch.iterdir())]
                                              for batch in location.iterdir() if LEASE.fullmatch(batch.name)
                                              and batch.is_dir() and not batch.is_symlink()}
            return result

    def close(self):
        self.closed.set()
        if self.watcher:
            self.watcher.join(10)
        with self.lock:
            for record in self.root.glob("*/environment.json"):
                state = self.load(record.parent)
                if state["status"] in RUNNING:
                    self.reap_environment(record.parent, state, "temporary" if state["mode"] == "temporary" else "paused")
