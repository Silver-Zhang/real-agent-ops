"""Job-scoped capability channel. Never expose the Compute Socket to a model.

The sandbox gets a read-only plain view. Only these serialized tools can write
the authoritative Workspace; export takes the same lock. Preimages and audit are
retained outside the sandbox. No model-provided host path or credentials exist.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import socketserver
import struct
import tempfile
import threading
from pathlib import Path

from .handoff import export_source, source_name, unpack_source
from .local_docker import STANDARD_IMAGE
from .local_runtime import LOCAL_NODE_POLICY, _publish_source, _write_json
from .remote import BuildSpec, ImageRef, ResourceLimits, SourceSnapshot, plan_remote_task
from .runtime_socket import RuntimeServer, receive, send
from .storage import StorageExceeded, tree_bytes

TOOLS = [
    {"name": "write_file", "description": "Create/replace one source file, preserving its previous version. Paths are workspace relative.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    {"name": "edit_file", "description": "Replace exactly one matching text in a source file. No change if the match is missing or ambiguous.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}}, "required": ["path", "old", "new"]}},
    {"name": "compute", "description": "Run any build/test/debug argv in the approved container. Source is /src readonly; persistent working directory is /build. Choose tools/commands freely. Use a new request_id when inputs change.",
     "inputSchema": {"type": "object", "properties": {"request_id": {"type": "string"}, "argv": {"type": "array", "items": {"type": "string"}},
        "cpus": {"type": "number"}, "memory_mb": {"type": "integer"}, "pids": {"type": "integer"}, "timeout_seconds": {"type": "number"}, "cache_epoch": {"type": "string"}}, "required": ["request_id", "argv"]}},
]


class JobTools:
    def __init__(self, manager, identity, directory, client, job_id, *, max_bytes=128 * 1024**2, max_actions=128):
        self.manager, self.identity = manager, identity
        self.directory, self.client, self.job_id = Path(directory), client, job_id
        self.source = manager.paths_for(identity).src
        self.view = self.directory / "view"
        self.lock = threading.RLock()
        self.actions, self.max_actions, self.max_bytes = 0, max_actions, max_bytes
        self.closed = False
        self.poisoned = False
        self.runs = []
        self.compute_evidence = []
        self.refresh()

    def publish_edit(self, target, old, data, mode, rescue, path):
        try:
            self.refresh()
        except Exception:
            # Keep the proposed edit as evidence, then restore the prior source
            # and view. A tool error must not silently leave a half-applied edit.
            self.poisoned = True
            try:
                proposed = rescue / ("proposed-" + str(self.actions))
                with proposed.open("xb") as output:
                    output.write(data); output.flush(); os.fsync(output.fileno())
                self.sync_directory(rescue)
                if old is None:
                    target.unlink()
                else:
                    fd, rollback = tempfile.mkstemp(prefix=".agent-rollback-", dir=target.parent)
                    with os.fdopen(fd, "wb") as output:
                        output.write(old); output.flush(); os.fsync(output.fileno())
                    os.chmod(rollback, mode)
                    os.replace(rollback, target)
                self.sync_directory(target.parent)
                self.refresh()
                self.audit("edit-rejected-restored", path=path, transaction=self.transaction)
                self.poisoned = False
            except Exception:
                self.poisoned = True
                _write_json(self.directory / "WORKSPACE-REVIEW.json", {"path": path, "reason": "rollback uncertain"})
            raise

    def refresh(self):
        snapshot = self.manager.snapshot(self.identity)
        data = export_source(self.manager, self.identity, snapshot.as_dict())
        with tempfile.TemporaryDirectory(prefix="export-", dir=self.directory) as folder:
            unpack_source(base64.b64decode(data["archive"]), Path(folder))
            _publish_source(Path(folder), self.view)
        return snapshot

    def audit(self, action, **metadata):
        with (self.directory / "audit.jsonl").open("a") as output:
            output.write(json.dumps({"action": action, **metadata}, sort_keys=True) + "\n")
            output.flush()
            os.fsync(output.fileno())
        self.sync_directory(self.directory)

    @staticmethod
    def sync_directory(path):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def target(self, path):
        source_name(path)
        target = self.source / path
        for part in (target, *target.parents):
            if part == self.source.parent:
                break
            if part.is_symlink():
                raise ValueError("source links are forbidden")
        if target.exists() and (not target.is_file() or target.stat().st_nlink != 1):
            raise ValueError("only regular source files may be edited")
        if self.manager._git(["check-ignore", "--quiet", "--", path], cwd=self.source, check=False).returncode == 0:
            raise ValueError("ignored paths are not exported source")
        return target

    def write(self, path, content):
        target = self.target(path)
        data = content.encode("utf-8")
        if len(data) > 1024 * 1024:
            raise ValueError("file edit limit is 1 MiB")
        old = target.read_bytes() if target.exists() else None
        mode = 0o755 if target.exists() and target.stat().st_mode & 0o111 else 0o644
        reserve = len(data) + (len(old) if old else 0)
        if tree_bytes(self.directory, 100000) + reserve > self.max_bytes:
            raise StorageExceeded("job evidence budget exceeded; no data deleted")
        rescue = self.directory / "rescue"
        rescue.mkdir(mode=0o700, exist_ok=True)
        if old is not None:
            backup = rescue / (str(self.actions) + "-" + hashlib.sha256(path.encode()).hexdigest())
            with backup.open("xb") as stream:
                stream.write(old)
                stream.flush()
                os.fsync(stream.fileno())
            self.sync_directory(rescue)
            self.sync_directory(self.directory)
        self.transaction = "edit-" + str(self.actions)
        # From durable intent until durable completion, any exception leaves an
        # unresolved transaction. Recovery compares bytes; it never resets code.
        try:
            self.audit("edit-intent", transaction=self.transaction, path=path,
                       preimage=backup.relative_to(self.directory).as_posix() if old is not None else None,
                       before=hashlib.sha256(old).hexdigest() if old is not None else None,
                       after=hashlib.sha256(data).hexdigest())
            return self.apply_edit(target, old, data, mode, rescue, path)
        except BaseException:
            if not self.transaction_resolved():
                self.poisoned = True
            raise

    def transaction_resolved(self):
        try:
            records = [json.loads(line) for line in (self.directory / "audit.jsonl").read_text().splitlines()]
            return not self.poisoned and any(r.get("transaction") == self.transaction and
                       r["action"] == "edit-rejected-restored" for r in records)
        except Exception:
            return False

    def apply_edit(self, target, old, data, mode, rescue, path):
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".agent-edit-", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(name, mode)
            os.replace(name, target)
            self.sync_directory(target.parent)
        finally:
            Path(name).unlink(missing_ok=True)
        self.publish_edit(target, old, data, mode, rescue, path)
        self.audit("edit-complete", transaction=self.transaction, path=path, sha256=hashlib.sha256(data).hexdigest())
        return {"path": path, "sha256": hashlib.sha256(data).hexdigest()}

    def invoke(self, name, arguments):
        with self.lock:
            if self.closed or self.poisoned or self.actions >= self.max_actions:
                raise ValueError("job closed or action budget exhausted")
            self.actions += 1
            if name == "write_file":
                return self.write(**arguments)
            if name == "edit_file":
                target = self.target(arguments["path"])
                content = target.read_text()
                old = arguments["old"]
                if not old or content.count(old) != 1:
                    raise ValueError("edit requires exactly one match")
                return self.write(arguments["path"], content.replace(old, arguments["new"], 1))
            if name != "compute":
                raise ValueError("unknown job tool")
            request_id = arguments["request_id"]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", request_id):
                raise ValueError("invalid compute request id")
            snapshot = self.manager.snapshot(self.identity)
            task = plan_remote_task(
                run_id=self.job_id + "-" + request_id, identity=self.identity, policy=LOCAL_NODE_POLICY,
                image=ImageRef.from_spec(STANDARD_IMAGE), build=BuildSpec(),
                limits=ResourceLimits(cpus=arguments.get("cpus", 1), memory_mb=arguments.get("memory_mb", 512),
                                      pids=arguments.get("pids", 64), timeout_seconds=arguments.get("timeout_seconds", 60)),
                snapshot=SourceSnapshot(**snapshot.as_dict()))
            # Same lock as writes. Runtime gets immutable bytes before editing
            # may resume; it never reads this live Workspace during execution.
            payload = export_source(self.manager, self.identity, snapshot.as_dict())
            from .local_runtime import request_for
            request = request_for(task, arguments["argv"], payload, cache_epoch=arguments.get("cache_epoch", "v1"))
            if task.run_id not in self.runs:
                self.runs.append(task.run_id)
                _write_json(self.directory / "compute-runs.json", {"runs": self.runs})
            self.audit("compute-export", run_id=task.run_id, snapshot=snapshot.as_dict(), source_sha256=payload["source_sha256"])
        result = self.client.submit(request)
        return {"result": result, "stdout": self.client.logs(task.run_id),
                "stderr": self.client.logs(task.run_id, stream="stderr")}

    def close(self):
        with self.lock:
            self.closed = True
            runs = tuple(self.runs)
        failed = False
        for run in runs:
            try:
                getattr(self.client, "fence", self.client.cancel)(run)
            except Exception:
                failed = True
        if failed:
            self.poisoned = True
            raise ValueError("compute fence uncertain")

    def confirm_closed(self):
        from .local_runtime import TERMINAL
        if self.poisoned:
            return False
        self.compute_evidence = []
        for run in self.runs:
            try:
                state = self.client.fence(run)
                self.compute_evidence.append({key: state.get(key) for key in ("run_id", "status", "exit_code", "source_sha256")})
                if state["status"] not in TERMINAL:
                    return False
            except Exception:
                return False
        return True

    def mcp(self, message):
        result = {}
        method = message.get("method")
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "real-job", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                value = self.invoke(message["params"]["name"], message["params"].get("arguments", {}))
                result = {"content": [{"type": "text", "text": json.dumps(value)}]}
            except Exception as exc:
                result = {"isError": True, "content": [{"type": "text", "text": type(exc).__name__ + ": job tool rejected; inspect task audit"}]}
        elif method not in ("notifications/initialized", "ping"):
            return {"jsonrpc": "2.0", "id": message.get("id"), "error": {"code": -32601, "message": "unsupported method"}}
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}


class _JobHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            _, uid, _ = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid not in self.server.allowed_uids:
                raise ValueError("peer denied")
            data = receive(self.request, max_frame=8 * 1024**2, allow_model_frame=True)
            if data["kind"] == "mcp":
                result = self.server.runtime.mcp(data["message"])
            elif data["kind"] == "provider":
                result = self.server.provider(data["body"])
            else:
                raise ValueError("unsupported job operation")
            if data["kind"] == "provider":
                send(self.request, result, max_frame=None)
            else:
                send(self.request, result)
        except Exception:
            try:
                send(self.request, {"error": "job channel rejected request"})
            except OSError:
                pass


class JobServer(RuntimeServer):
    def __init__(self, path, tools, provider):
        self.provider = provider
        super().__init__(path, tools, allowed_uids=(os.getuid(),))
        self.RequestHandlerClass = _JobHandler


def recover_edits(manager, identity, directory):
    """Resolve interrupted edits by observation only. Never overwrite source.

    Legacy intents lacking preimage identity can only be accepted if already
    completed. A malformed/truncated audit is evidence, not permission to retry.
    """
    directory = Path(directory)
    audit = directory / "audit.jsonl"
    if not audit.exists(): return
    try:
        pending = {}
        contents = audit.read_text()
        if contents and not contents.endswith("\n"): raise ValueError("incomplete audit frame")
        for line in contents.splitlines():
            record = json.loads(line)
            action = record["action"]
            key = record.get("transaction", record.get("path"))
            if action == "edit-intent":
                if key in pending: raise ValueError("ambiguous edit transaction")
                pending[key] = record
            elif action in ("edit-complete", "edit-rejected-restored", "edit-recovered-before", "edit-recovered-applied"):
                pending.pop(key, None)
        if pending and manager is None:
            raise ValueError("pending legacy edits require their original workspace and operator review")
        for key, record in pending.items():
            source_name(record["path"])
            target = manager.paths_for(identity).src / record["path"]
            source = manager.paths_for(identity).src
            if any(source.rglob(".agent-edit-*")) or any(source.rglob(".agent-rollback-*")):
                raise ValueError("unconfirmed source staging files retained")
            for part in (target, *target.parents):
                if part == source.parent: break
                if part.is_symlink(): raise ValueError("source link during recovery")
            if target.exists() and (not target.is_file() or target.stat().st_nlink != 1):
                raise ValueError("nonregular edit target")
            before, after = record["before"], record["after"]
            if "preimage" not in record: raise ValueError("legacy unresolved edit")
            if before is not None:
                name = source_name(record["preimage"])
                preimage = directory / name
                if (not name.startswith("rescue/") or preimage.is_symlink()
                        or preimage.stat().st_size > 1024**2
                        or hashlib.sha256(preimage.read_bytes()).hexdigest() != before):
                    raise ValueError("unverified preimage")
            current = None
            if target.exists():
                if target.stat().st_size > 1024**2: raise ValueError("unbounded edit target")
                current = hashlib.sha256(target.read_bytes()).hexdigest()
            if current != before and current != after:
                raise ValueError("edit source outcome uncertain")
            # The inactive view is never reused. A new note exports afresh.
            result = {"action": "edit-recovered-before" if current == before else "edit-recovered-applied",
                      "transaction": key, "path": record["path"], "sha256": current}
            with audit.open("a") as output:
                output.write(json.dumps(result, sort_keys=True) + "\n");output.flush();os.fsync(output.fileno())
            JobTools.sync_directory(directory)
    except Exception:
        _write_json(directory / "WORKSPACE-REVIEW.json", {"reason": "edit transaction outcome uncertain"})
        raise ValueError("source transaction requires operator review") from None
