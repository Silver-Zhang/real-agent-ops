"""Own the shared Runtime state and recover previously recorded compute jobs."""
from __future__ import annotations

import fcntl
import json
import os
import re
import threading
from pathlib import Path

from .local_docker import LOG_BYTES, LOG_MIB, DockerError
from .storage import StorageBudget, StoragePolicy

TERMINAL = {"succeeded", "failed", "timed_out", "canceled", "interrupted"}
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z")


class RuntimeRejected(ValueError):
    pass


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
    """Hold the state lock for the lifetime of the Runtime."""

    def __init__(self, root: str | Path, docker, *, storage_policy: StoragePolicy | None = None):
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
        self.lock = threading.RLock()
        self.poisoned = False
        self.records = self.root / "tasks"
        try:
            self.records.mkdir(exist_ok=True)
            self.storage = StorageBudget(self.root, storage_policy)
            self._recover()
        except Exception:
            self.owner.close()
            raise

    def close(self):
        with self.lock:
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
            # Cursor indexes the saved bounded tail; the response says so.
            chunk = b""
            if path.is_file():
                with path.open("rb") as source:
                    if offset < os.fstat(source.fileno()).st_size:
                        source.seek(offset)
                        chunk = source.read(65536)
            return {"data": chunk.decode("utf-8", "replace"), "next_offset": offset + len(chunk),
                    "retention": f"tail, maximum {LOG_MIB} MiB per stream; refresh offset=0 during execution"}

    def fence(self, run_id):
        """Record the canceled outcome of an unconfirmed historical run."""
        with self.lock:
            directory = self._directory(run_id)
            if not (directory / "state.json").exists():
                self.storage.check(reserve=4096)
                directory.mkdir(mode=0o700, exist_ok=True)
                state = {"run_id": run_id, "status": "canceled", "fingerprint": None,
                         "exit_code": None, "error": "fenced before admission", "diagnostics": []}
                self._save(directory, state)
                return state
            return self.status(run_id)

    def _save(self, directory, state):
        with self.lock:
            _write_json(directory / "state.json", state)

    def _store_logs(self, directory, output):
        stdout, stderr = output
        with self.lock:
            for stream, data in (("stdout", stdout), ("stderr", stderr)):
                path = directory / (stream + ".log")
                data = data[-LOG_BYTES:]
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
