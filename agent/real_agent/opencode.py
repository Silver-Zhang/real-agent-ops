"""Scoped model gateway for the OpenCode Worker backend."""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from .model_http import model_gateway_failure

_lock = json.loads(Path(__file__).with_name("opencode.lock.json").read_text())
OPENCODE_VERSION = _lock["version"]
OPENCODE_SHA256 = _lock["binary_sha256"]


class ModelGatewayRefused(ValueError):
    def __init__(self, category):
        super().__init__("model gateway refused request")
        self.category = category


# DNS and TLS can block before http.client exposes a socket to shut down.
# Keep the same HTTP client in a killable child. Its credentials and request
# travel only over stdin, and stdout carries the filtered reply.
_MODEL_HTTP_CHILD = """
import json
import sys
sys.path.insert(0, sys.argv[1])
from real_agent.model_http import request
json.dump(request(**json.load(sys.stdin)), sys.stdout)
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
