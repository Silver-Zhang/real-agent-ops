"""Pinned OpenCode CLI Executor. The model never receives service credentials.

An HTTP-compatible model gateway lives outside the sandbox. Both its model name
and credentials are operator configuration, never request parameters. CLI tests
use a deterministic loopback API fixture; they do not claim live model quality.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import selectors
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from .executor import ExecutionArtifacts, ExecutionResult, ExecutionStatus
from .evidence import durable_bytes, sync_directory
from .local_runtime import _write_json
from .job_tools import JobServer, JobTools
from .sandbox import Sandbox, verify_cgroup
from .workspace import WorkspaceIdentity

_lock = json.loads(Path(__file__).with_name("opencode.lock.json").read_text())
OPENCODE_VERSION = _lock["version"]
OPENCODE_SHA256 = _lock["binary_sha256"]


class ModelGatewayRefused(ValueError):
    def __init__(self, category):
        super().__init__("model gateway refused request")
        self.category = category


def model_gateway_failure(category, upstream_status=None):
    return {"status": 502, "content_type": "application/json",
            "body": '{"error":{"message":"model gateway failed"}}',
            "error_category": category, "upstream_status": upstream_status}


def _model_http_request(endpoint, headers, body, timeout):
    url = urllib.parse.urlsplit(endpoint)
    cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    connection = cls(url.hostname, url.port, timeout=timeout)
    upstream_status = None
    try:
        connection.request("POST", url.path, body=body.encode(), headers=headers)
        with connection.getresponse() as response:
            upstream_status = response.status
            if not 200 <= upstream_status < 300:
                return model_gateway_failure("upstream_http", upstream_status)
            expected = response.length  # http.client accounts for chunked framing and bodyless statuses
            output = bytearray()
            while chunk := response.read1(65536):
                output.extend(chunk)
            if expected is not None and len(output) != expected:
                return model_gateway_failure("upstream_truncated", upstream_status)
            return {"status": 200, "content_type": response.headers.get("Content-Type", "text/event-stream"),
                    "body": output.decode("utf-8"), "upstream_status": upstream_status}
    except http.client.IncompleteRead:
        return model_gateway_failure("upstream_truncated", upstream_status)
    except TimeoutError:
        return model_gateway_failure("upstream_timeout", upstream_status)
    except Exception:
        return model_gateway_failure("upstream_transport", upstream_status)
    finally:
        connection.close()


# DNS and TLS can block before http.client exposes a socket to shut down.
# Keep the same HTTP client in a killable child. Its credentials and request
# travel only over stdin, and stdout carries the filtered reply.
_MODEL_HTTP_CHILD = """
import json
import sys
sys.path.insert(0, sys.argv[1])
from real_agent.opencode import _model_http_request
json.dump(_model_http_request(**json.load(sys.stdin)), sys.stdout)
"""


def worker_provider(provider):
    """Configure the scoped gateway; the backend binary was verified at startup."""
    if not isinstance(provider.get("model"), str) or not provider["model"].strip():
        raise ValueError("OpenCode provider requires a model")
    settings = dict(provider)
    limits = settings.pop("limits", None)
    if limits is not None and (not isinstance(limits, dict) or set(limits) != {"context", "output"}
                               or any(type(value) is not int or value <= 0 for value in limits.values())
                               or limits["output"] > limits["context"]):
        raise ValueError("invalid model capability metadata")
    ModelGateway(**settings)
    return lambda: ModelGateway(**settings)


class ModelGateway:
    def __init__(self, endpoint, model, api_key="", *, max_calls=0, timeout=0, allow_loopback_http=False):
        url = urllib.parse.urlsplit(endpoint)
        if url.username or url.password or url.fragment or url.query:
            raise ValueError("model endpoint must not embed credentials/query")
        if url.scheme != "https" and not (allow_loopback_http and url.scheme == "http" and url.hostname == "127.0.0.1"):
            raise ValueError("HTTPS model endpoint required")
        if (type(max_calls) is not int or max_calls < 0
                or type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0):
            raise ValueError("invalid model gateway limits")
        self.endpoint, self.model, self.key = endpoint.rstrip("/") + "/chat/completions", model, api_key
        self.max_calls, self.timeout, self.calls = max_calls, timeout, 0
        self.lock = threading.Condition()
        self.children, self.closed = set(), False

    def close(self):
        with self.lock:
            self.closed = True
            for child in self.children:
                child.kill()
            self.lock.wait_for(lambda: not self.children)

    def __call__(self, body):
        deadline = time.monotonic() + self.timeout if self.timeout else None
        with self.lock:
            if self.closed:
                raise ModelGatewayRefused("gateway_closed")
            if self.max_calls and self.calls >= self.max_calls:
                raise ModelGatewayRefused("request_budget")
            self.calls += 1
        body = dict(body)
        body["model"] = self.model
        raw = json.dumps(body)
        headers = {"Content-Type": "application/json"}
        if self.key:
            headers["Authorization"] = "Bearer " + self.key
        payload = json.dumps({"endpoint": self.endpoint, "headers": headers, "body": raw,
                              "timeout": self.timeout or None}).encode()
        tls_env = {name: os.environ[name] for name in ("SSL_CERT_FILE", "SSL_CERT_DIR") if name in os.environ}
        try:
            with self.lock:
                if self.closed:
                    return model_gateway_failure("gateway_closed")
                if deadline is not None and time.monotonic() >= deadline:
                    return model_gateway_failure("upstream_timeout")
                child = subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", _MODEL_HTTP_CHILD, str(Path(__file__).resolve().parents[1])],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=tls_env,
                )
                self.children.add(child)
        except OSError:
            return model_gateway_failure("upstream_transport")

        try:
            wait = None if deadline is None else max(0, deadline - time.monotonic())
            output, _ = child.communicate(payload, timeout=wait)
            result = json.loads(output) if child.returncode == 0 else model_gateway_failure("upstream_transport")
        except subprocess.TimeoutExpired:
            result = model_gateway_failure("upstream_timeout")
        except (OSError, ValueError):
            result = model_gateway_failure("upstream_transport")
        finally:
            # Reap before telling close() that this request has finished.
            if child.poll() is None:
                child.kill()
            with child:
                pass
            with self.lock:
                closed = self.closed
                self.children.remove(child)
                self.lock.notify_all()
        if closed:
            return model_gateway_failure("gateway_closed")
        if deadline is not None and time.monotonic() >= deadline:
            return model_gateway_failure("upstream_timeout")
        return result


class OpenCodeExecutor:
    name = "opencode"

    def __init__(self, manager, runtime_client, root, binary, gateway_factory, *,
                 binary_sha256=OPENCODE_SHA256, budget_guard=verify_cgroup):
        self.manager, self.client, self.root = manager, runtime_client, Path(root)
        self.binary, self.binary_sha256 = binary, binary_sha256
        self.gateway_factory, self.budget_guard = gateway_factory, budget_guard
        self.cancel_event = threading.Event()
        self.sandbox = None
        self.tools = None
        self.cleanup_lock = threading.RLock()
        self.cleanup_failures = set()

    def cleanup_step(self, name, operation):
        try:
            operation()
        except Exception:
            # Keep phase names only, never exception strings/paths/provider data.
            with self.cleanup_lock:
                self.cleanup_failures.add(name)

    def cancel(self):
        self.cancel_event.set()
        if self.sandbox:
            self.cleanup_step("sandbox-stop", self.sandbox.stop)
        if self.tools:
            self.cleanup_step("compute-fence", self.tools.close)

    def execute(self, context):
        if self.cancel_event.is_set():
            return ExecutionResult(status=ExecutionStatus.CANCELED, error="canceled before admission")
        self.budget_guard()
        identity = WorkspaceIdentity(context.task.project_id, context.task.noteable_type, context.task.noteable_iid)
        job_id = "note-" + str(context.task.note_id)
        directory = self.root / job_id
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker = directory / "EXECUTION-REVIEW.json"
        _write_json(marker, {"reason": "execution cleanup not yet confirmed"})
        server = server_thread = provider = None
        started = time.monotonic()
        remaining = context.remaining_seconds()
        deadline = started + min(300, remaining if remaining is not None else 300)
        status, error = ExecutionStatus.FAILED, "CLI failed"
        output, errors = bytearray(), bytearray()
        child = None
        clean = False
        try:
            self.tools = JobTools(self.manager, identity, directory, self.client, job_id)
            self.sandbox = Sandbox(self.binary, self.binary_sha256)
            provider = self.gateway_factory()
            server = JobServer(directory / "channel.sock", self.tools, provider)
            server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            server_thread.start()
            if self.cancel_event.is_set():
                raise ValueError("canceled before CLI start")
            child = self.sandbox.start(self.tools.view, ["/usr/bin/python3", "-B", "/channel.py"], directory / "channel.sock")
            prompt = ("Work on this user's goal autonomously. /workspace is a read-only source view. "
                      "Use agent_write_file/agent_edit_file to change source and agent_compute to run any build/test command. "
                      "Choose your own analysis and tools; report what you actually verified.\n\n" + context.task.body)
            child.stdin.write(prompt.encode())
            child.stdin.close()
            with selectors.DefaultSelector() as selector:
                for pipe, target in ((child.stdout, output), (child.stderr, errors)):
                    os.set_blocking(pipe.fileno(), False)
                    selector.register(pipe, selectors.EVENT_READ, target)
                while selector.get_map():
                    if self.cancel_event.is_set():
                        status, error = ExecutionStatus.CANCELED, "operator canceled"
                        break
                    if time.monotonic() >= deadline:
                        status, error = ExecutionStatus.TIMED_OUT, "AI deadline exceeded"
                        break
                    for key, _ in selector.select(0.1):
                        data = os.read(key.fileobj.fileno(), 65536)
                        if not data:
                            selector.unregister(key.fileobj)
                            continue
                        if key.data is errors:
                            errors.extend(data[:8 * 1024**2 - len(errors)])
                        else:
                            output.extend(data)
                else:
                    code = child.wait(timeout=2)
                    status, error = (ExecutionStatus.SUCCEEDED, "") if code == 0 else (ExecutionStatus.FAILED, "CLI nonzero exit")
        except Exception as exc:
            if self.cancel_event.is_set():
                status = ExecutionStatus.CANCELED
            elif time.monotonic() >= deadline:
                status = ExecutionStatus.TIMED_OUT
            error = type(exc).__name__ + ": sandbox/CLI failed"
        finally:
            if self.sandbox:
                self.cleanup_step("sandbox-stop", self.sandbox.stop)
            if self.tools:
                self.cleanup_step("compute-fence", self.tools.close)
            if hasattr(provider, "close"):
                self.cleanup_step("provider-close", provider.close)
            if server_thread and server_thread.ident is not None:
                self.cleanup_step("job-server-shutdown", server.shutdown)
            if server:
                self.cleanup_step("job-server-close", server.server_close)
            if server_thread and server_thread.ident is not None:
                self.cleanup_step("job-server-join", lambda: server_thread.join(timeout=5))
                if server_thread.is_alive(): self.cleanup_failures.add("job-server-alive")
            if self.tools:
                def confirm():
                    if not self.tools.confirm_closed(): raise ValueError("unconfirmed compute/edit cleanup")
                self.cleanup_step("compute-confirm", confirm)
            if child:
                for pipe in (child.stdin, child.stdout, child.stderr):
                    self.cleanup_step("pipe-close", pipe.close)
            self.cleanup_step("stdout-persist", lambda: durable_bytes(directory / "opencode.stdout.jsonl", bytes(output[:8 * 1024**2])))
            self.cleanup_step("stderr-persist", lambda: durable_bytes(directory / "opencode.stderr.log", bytes(errors)))
            clean = not self.cleanup_failures
            if clean:
                self.cleanup_step("cleanup-marker", lambda: (marker.unlink(), sync_directory(directory)))
                clean = not self.cleanup_failures
        texts, events_error, finished = [], False, False
        session = None
        for line in output.decode("utf-8", "replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            session = event.get("sessionID", session)
            if event.get("type") == "text":
                texts.append(event.get("part", {}).get("text", ""))
            if event.get("type") == "error":
                events_error = True
            if event.get("type") == "step_finish" and event.get("part", {}).get("reason") == "stop":
                finished = True
        body = "\n".join(texts).strip()
        if self.cancel_event.is_set():
            status, error = ExecutionStatus.CANCELED, "operator canceled"
        if not clean:
            status, error = ExecutionStatus.FAILED, "compute cleanup uncertain; operator review required"
        if status is ExecutionStatus.SUCCEEDED and (not body or events_error or not finished):
            status, error = ExecutionStatus.FAILED, "CLI returned no completed response or emitted an error"
        observed = self.manager.status(identity)
        return ExecutionResult(body=body if status is ExecutionStatus.SUCCEEDED else "", status=status,
                               error=error, retryable=False, exit_code=child.returncode if child else None,
                               executor_session_id=session, duration_ms=round((time.monotonic() - started) * 1000),
                               artifacts=ExecutionArtifacts(files_changed=observed.changed_paths, branch=observed.branch,
                                                            commit_sha=observed.head_sha),
                               metadata={"executor": self.name, "job_id": job_id, "compute_runs": getattr(self.tools, "runs", []),
                                         "compute_results": getattr(self.tools, "compute_evidence", []), "working_tree_dirty": observed.dirty,
                                         "cleanup_blocked": not clean,
                                         "cleanup_failures": sorted(self.cleanup_failures)})
