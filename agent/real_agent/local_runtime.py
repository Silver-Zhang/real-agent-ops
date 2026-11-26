"""S4.4 local Runtime: validated structured jobs, single slot, durable results.

This is a compute tool, not an Executor or an AI workflow. Existing Executor,
WorkspaceManager and RemoteTask retain their responsibilities. No GitLab client,
SSH, model invocation or production service configuration is imported here.
"""
from __future__ import annotations

import base64
import copy
import fcntl
import hashlib
import json
import math
import os
import re
import threading
import time
from pathlib import Path

from .handoff import MAX_ARCHIVE_BYTES, unpack_source
from .local_docker import STANDARD_IMAGE, DockerError
from .remote import (BuildSpec, ImageRef, NodePolicy, RemoteError, RemoteTask, RemoteWorkspace,
                     ResourceLimits, SourceSnapshot)
from .workspace import WorkspaceIdentity
from .storage import StorageBudget, StoragePolicy

# Keep the existing node identifier in persisted legacy compute requests.
LOCAL_NODE_POLICY = NodePolicy(name="server29-local", address="127.0.0.1",
                       workspace_root="/data/real-agent-runtime/jobs",
                       max_concurrent=1, max_cpus=2, max_memory_mb=2048,
                       max_timeout_seconds=300)
TERMINAL = {"succeeded", "failed", "timed_out", "canceled", "interrupted"}
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")


class RuntimeRejected(ValueError):
    pass


def task_from_dict(data: dict) -> RemoteTask:
    """Reconstruct contracts at the trust boundary; derived fields aren't trusted."""
    return RemoteTask(
        run_id=data["run_id"], project_id=data["project_id"], mr_iid=data["mr_iid"],
        noteable_type=data["noteable_type"], node=data["node"],
        workspace=RemoteWorkspace(**data["workspace"]),
        image=ImageRef(repository=data["image"]["repository"], digest=data["image"]["digest"]),
        build=BuildSpec(**{k: v for k, v in data["build"].items() if k != "cmake_options"}),
        limits=ResourceLimits(**data["limits"]), snapshot=SourceSnapshot(**data["snapshot"]),
        task_id=data.get("task_id"), created_at=data.get("created_at", ""))


def request_for(task: RemoteTask, argv: list[str], source: dict, *, cache_epoch="v1") -> dict:
    """Trusted broker API. argv is free-form container tooling, never host argv."""
    return {"version": 1, "task": task.as_dict(), "argv": list(argv),
            "cache_epoch": cache_epoch, **source}


def validate_request(request: dict, policy: NodePolicy, allowed_images: tuple[str, ...]):
    try:
        if set(request) != {"version", "task", "argv", "cache_epoch", "archive", "source_sha256"}:
            raise ValueError("unknown or missing request fields")
        if type(request["version"]) is not int or request["version"] != 1:
            raise ValueError("unsupported request version")
        task = task_from_dict(request["task"])
        identity = WorkspaceIdentity(task.project_id, task.noteable_type, task.mr_iid)
        if not ID_RE.fullmatch(task.run_id):
            raise ValueError("invalid task id")
        if not ID_RE.fullmatch(request["cache_epoch"]):
            raise ValueError("invalid cache epoch")
        if task.workspace != RemoteWorkspace.for_identity(policy, identity):
            raise ValueError("workspace must be derived from the task identity")
        task.require_valid(policy)
        if task.image.reference not in allowed_images or task.snapshot.truncated:
            raise ValueError("image not allowed or snapshot truncated")
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", task.snapshot.head_sha):
            raise ValueError("full commit identity required")
        if task.snapshot.dirty and not task.snapshot.patch_sha256:
            raise ValueError("dirty snapshot needs patch identity")
        for name, ceiling in (("cpus", policy.max_cpus), ("memory_mb", policy.max_memory_mb),
                              ("pids", 128), ("timeout_seconds", policy.max_timeout_seconds)):
            value = getattr(task.limits, name)
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or not 0 < value <= ceiling
                    or (name in ("memory_mb", "pids") and type(value) is not int)):
                raise ValueError("invalid or excessive resource limits")
        argv = request["argv"]
        if (not isinstance(argv, list) or not 1 <= len(argv) <= 128
                or any(not isinstance(s, str) or "\0" in s for s in argv)
                or not argv[0].startswith("/") or sum(map(len, argv)) > 16384):
            raise ValueError("argv requires a bounded absolute container executable")
        if not isinstance(request["archive"], str) or len(request["archive"]) > (MAX_ARCHIVE_BYTES + 2) // 3 * 4:
            raise ValueError("archive too large")
        raw = base64.b64decode(request["archive"], validate=True)
        if hashlib.sha256(raw).hexdigest() != request["source_sha256"]:
            raise ValueError("source digest mismatch")
        # Created-at is descriptive, not an idempotency key. All execution
        # inputs (including command, limits and source digest) are bound here.
        canonical = {**request, "archive": None, "task": task.as_dict()}
        canonical["task"].pop("created_at")
        fingerprint = hashlib.sha256(json.dumps(canonical, sort_keys=True,
                                               allow_nan=False).encode()).hexdigest()
        return task, raw, fingerprint
    except (RemoteError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise RuntimeRejected("invalid compute request: " + str(exc)[:160]) from exc


def _write_json(path: Path, value: dict):
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _publish_source(staged: Path, stable: Path):
    """Preserve mtimes of unchanged sources for real incremental builds.

    This directory has only ever contained our validated regular files. It is
    mounted read-only; the container cannot plant host-side links here.
    """
    stable.mkdir(mode=0o700, parents=True, exist_ok=True)
    expected = {p.relative_to(staged) for p in staged.rglob("*") if p.is_file()}
    for path in sorted(stable.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_file() and path.relative_to(stable) not in expected:
            path.unlink()
        elif path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    for relative in sorted(expected):
        source = staged / relative
        target = stable / relative
        if target.is_dir():
            target.rmdir()  # old directory->file; children were removed above
        target.parent.mkdir(parents=True, exist_ok=True)
        content = source.read_bytes()
        mode = source.stat().st_mode & 0o777
        if (not target.exists() or target.read_bytes() != content
                or target.stat().st_mode & 0o777 != mode):
            temporary = target.with_name(target.name + ".publish-tmp")
            temporary.write_bytes(content)
            temporary.chmod(mode)
            os.replace(temporary, target)


class LocalRuntime:
    """One daemon owns the root; concurrent requests share exactly one slot.

    Failed cleanup poisons admission until an operator fixes the daemon and
    restarts Runtime. Persist before touching Docker so crash recovery knows
    every possible container name. IDs are permanent within this state root.
    """
    name = LOCAL_NODE_POLICY.name

    def __init__(self, root: str | Path, docker, *, policy=LOCAL_NODE_POLICY,
                 allowed_images=(STANDARD_IMAGE,), poll_seconds=1.0, log_seconds=5.0,
                 storage_policy: StoragePolicy | None = None):
        if any(not math.isfinite(value) or value <= 0 for value in (poll_seconds, log_seconds)):
            raise RuntimeRejected("polling intervals must be positive and finite")
        self.root = Path(root).absolute()
        if "," in str(self.root):
            raise RuntimeRejected("root may not contain mount delimiters")
        for part in (self.root, *self.root.parents):
            if part.is_symlink():
                raise RuntimeRejected("runtime root has a symlink component")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = self.root.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeRejected("Runtime state must be owner-only (0700)")
        self.owner = (self.root / "owner.lock").open("a+")
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.owner.close()
            raise RuntimeRejected("another Runtime owns this root")
        self.docker = docker
        self.policy = policy
        self.allowed_images = allowed_images
        self.poll_seconds = poll_seconds
        self.log_seconds = log_seconds
        self.lock = threading.RLock()
        self.active: str | None = None
        self.cancel_event = threading.Event()
        self.poisoned = False
        self.records = self.root / "tasks"
        self.records.mkdir(exist_ok=True)
        self.storage = StorageBudget(self.root, storage_policy)
        try:
            self._recover()
        except Exception:
            self.owner.close()
            raise

    def close(self):
        with self.lock:
            if self.active:
                raise RuntimeRejected("cannot close while a job is active")
            self.owner.close()

    def _recover(self):
        for record in self.records.glob("*/state.json"):
            data = json.loads(record.read_text())
            if data["status"] not in TERMINAL:
                name = data["container"]
                # Stop first, recover the bounded log tail, then verify absence.
                try:
                    output = self.docker.recover(name)
                except Exception as exc:
                    self._diagnostic(data, "recovery", exc)
                    _write_json(record, data)
                    raise
                if output is not None:
                    self._store_logs(record.parent, output)
                data.update(status="interrupted", error="Runtime restarted; job not replayed")
                _write_json(record, data)

    def _directory(self, run_id):
        if not isinstance(run_id, str) or not ID_RE.fullmatch(run_id):
            raise RuntimeRejected("invalid task id")
        return self.records / run_id

    def capacity(self):
        with self.lock:
            return self.storage.report()

    def status(self, run_id):
        with self.lock:
            path = self._directory(run_id) / "state.json"
            if not path.exists():
                raise RuntimeRejected("unknown task")
            return json.loads(path.read_text())

    def logs(self, run_id, *, offset=0, stream="stdout"):
        if stream not in ("stdout", "stderr") or type(offset) is not int or offset < 0:
            raise RuntimeRejected("invalid log cursor")
        with self.lock:
            self.status(run_id)
            path = self._directory(run_id) / (stream + ".log")
            data = path.read_bytes() if path.exists() else b""
            # Cursor indexes the saved bounded tail; the response says so.
            chunk = data[offset:offset + 65536]
            return {"data": chunk.decode("utf-8", "replace"), "next_offset": offset + len(chunk),
                    "retention": "tail, maximum 1 MiB per stream; refresh offset=0 during execution"}

    def cancel(self, run_id):
        with self.lock:
            current = self.status(run_id)
            if self.active != run_id or current["status"] in TERMINAL:
                return False
            self.cancel_event.set()
            return True

    def fence(self, run_id):
        """Cancel even an export whose submit RPC has not yet been admitted.

        A durable tombstone prevents a late submit from starting after the AI
        process or broker has stopped. Only the trusted exec peer can fence.
        """
        with self.lock:
            directory = self._directory(run_id)
            if not (directory / "state.json").exists():
                self.storage.check(reserve=4096)
                directory.mkdir(mode=0o700, exist_ok=True)
                state = {"run_id": run_id, "status": "canceled", "fingerprint": None,
                         "exit_code": None, "error": "fenced before admission", "diagnostics": []}
                self._save(directory, state)
                return state
            state = self.status(run_id)
            if self.active == run_id and state["status"] not in TERMINAL:
                self.cancel_event.set()
            return state

    def _save(self, directory, state):
        with self.lock:
            _write_json(directory / "state.json", state)

    def _logs(self, name, directory):
        self._store_logs(directory, self.docker.logs(name))

    def _store_logs(self, directory, output):
        stdout, stderr = output
        with self.lock:
            for stream, data in (("stdout", stdout), ("stderr", stderr)):
                path = directory / (stream + ".log")
                data = data[-1048576:]
                if path.exists() and path.read_bytes() == data:
                    continue
                temporary = path.with_suffix(".tmp")
                with temporary.open("wb") as output:
                    output.write(data)
                    output.flush()
                    os.fsync(output.fileno())
                os.replace(temporary, path)

    @staticmethod
    def _diagnostic(state, phase, exc):
        detail = {"phase": phase, "exception": type(exc).__name__[:80]}
        if isinstance(exc, DockerError):
            detail.update(exc.diagnostic)
        elif isinstance(exc, OSError):
            detail["errno"] = exc.errno
        state.setdefault("diagnostics", []).append(detail)
        state["diagnostics"] = state["diagnostics"][-16:]

    def submit(self, request: dict):
        request = copy.deepcopy(request)
        task, raw, fingerprint = validate_request(request, self.policy, self.allowed_images)
        # Reconstructed/validated values are authoritative, including derived
        # image.reference. Never hand a client-supplied derived field to Docker.
        request["task"] = task.as_dict()
        directory = self._directory(task.run_id)
        with self.lock:
            if (directory / "state.json").exists():
                old = self.status(task.run_id)
                if old["fingerprint"] != fingerprint:
                    raise RuntimeRejected("task id already bound to different execution inputs")
                return old
            if self.poisoned or self.active:
                raise RuntimeRejected("Runtime busy or cleanup unverified; global concurrency is 1")
            self.storage.check(reserve=len(raw) * 2 + 2 * 1048576)
            directory.mkdir(mode=0o700)
            name = "real-agent-" + task.run_id
            state = {"run_id": task.run_id, "status": "preparing", "exit_code": None,
                     "fingerprint": fingerprint, "container": name,
                     "run_key": task.run_key, "source_sha256": request["source_sha256"],
                     "error": "", "diagnostics": [], "oom_killed": False, "duration_ms": None}
            self._save(directory, state)
            self.active = task.run_id
            self.cancel_event.clear()

        started = time.monotonic()
        created = False
        stopped = False
        cleanup_ok = False
        phase = "source"
        try:
            staged = directory / "src"
            staged.mkdir()
            unpack_source(raw, staged)
            self.storage.check(directory)
            # Stable /src inside container; cache survives changed source HEAD.
            # Config/image/identity + explicit epoch separate incompatible builds.
            material = [task.project_id, task.noteable_type, task.mr_iid,
                        task.image.reference, task.build.mode, task.build.parallel,
                        task.build.mpi_processes, task.build.omp_threads, request["cache_epoch"]]
            cache_key = hashlib.sha256(json.dumps(material).encode()).hexdigest()
            build = self.root / "cache" / cache_key
            build.mkdir(mode=0o700, parents=True, exist_ok=True)
            source = self.root / "sources" / cache_key
            _publish_source(staged, source)
            state["cache_key"] = cache_key
            state["snapshot"] = task.snapshot.as_dict()
            phase = "preflight"
            self.docker.preflight(task.image.reference)
            if self.cancel_event.is_set():
                state["status"] = "canceled"
            elif time.monotonic() - started >= task.limits.timeout_seconds:
                state["status"] = "timed_out"
            else:
                # Preparing was already durable before create (incl. partial failure).
                created = True
                phase = "create"
                self.docker.create(name, request, source, build)
                if self.cancel_event.is_set():
                    state["status"] = "canceled"
                elif time.monotonic() - started >= task.limits.timeout_seconds:
                    state["status"] = "timed_out"
                else:
                    phase = "start"
                    self.docker.start(name)
                    state["status"] = "running"
                self._save(directory, state)
                next_logs = time.monotonic() + self.log_seconds
                next_storage = time.monotonic() + 5
                while state["status"] == "running":
                    phase = "inspect"
                    observed = self.docker.inspect(name)
                    stopped = not observed["Running"]
                    if stopped:
                        state.update(exit_code=observed["ExitCode"], oom_killed=observed.get("OOMKilled", False))
                    if (observed.get("Error") or observed.get("Dead")
                            or (stopped and observed.get("Status", "exited") != "exited")):
                        raise DockerError("Docker reported invalid container state", operation="inspect", kind="container_state_error")
                    if self.cancel_event.is_set():
                        state["status"] = "canceled"
                        break
                    if time.monotonic() - started >= task.limits.timeout_seconds:
                        state["status"] = "timed_out"
                        break
                    if stopped:
                        state["status"] = "succeeded" if state["exit_code"] == 0 and not state["oom_killed"] else "failed"
                        break
                    if time.monotonic() >= next_logs:
                        phase = "logs"
                        self._logs(name, directory)
                        next_logs = time.monotonic() + self.log_seconds
                    if time.monotonic() >= next_storage:
                        phase = "storage"
                        self.storage.check(directory)
                        next_storage = time.monotonic() + 5
                    remaining = task.limits.timeout_seconds - (time.monotonic() - started)
                    self.cancel_event.wait(min(self.poll_seconds, max(0, remaining)))
        except Exception as exc:
            self._diagnostic(state, phase, exc)
            outcome = ("canceled" if self.cancel_event.is_set() else
                       "timed_out" if time.monotonic() - started >= task.limits.timeout_seconds else "failed")
            state.update(status=outcome, error=f"{type(exc).__name__} during {phase}; see diagnostics")
        finally:
            if created:
                # A failed start/inspect/log request can leave a running job.
                # Diagnostics must never skip force-remove and absence verification.
                if not stopped:
                    try:
                        self.docker.stop(name)
                        observed = self.docker.inspect(name)
                        state.update(exit_code=observed["ExitCode"], oom_killed=observed.get("OOMKilled", False))
                    except Exception as exc:
                        self._diagnostic(state, "stop", exc)
                try:
                    self._logs(name, directory)
                except Exception as exc:
                    self._diagnostic(state, "final_logs", exc)
                    if state["status"] == "succeeded":
                        state.update(status="failed", error="final log recovery failed; see diagnostics")
            try:
                if created:
                    self.docker.remove(name)
                cleanup_ok = True
            except Exception as exc:
                self._diagnostic(state, "remove", exc)
                state["execution_status"] = "canceled" if self.cancel_event.is_set() else state["status"]
                state.update(status="cleanup_blocked", error="container absence unverified; admission blocked")
            if cleanup_ok:
                try:
                    self.storage.check(directory)
                except Exception as exc:
                    self._diagnostic(state, "storage", exc)
                    if state["status"] == "succeeded":
                        state.update(status="failed", error="storage budget exceeded; retained for review")
            state["duration_ms"] = round((time.monotonic() - started) * 1000)
            with self.lock:
                if self.cancel_event.is_set() and state["status"] in ("succeeded", "failed"):
                    state["status"] = "canceled"
                self._save(directory, state)
                self.poisoned = not cleanup_ok
                self.active = None
        return state
