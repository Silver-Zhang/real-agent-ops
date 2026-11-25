"""Backend-specific CLI invocation and result decoding for a system Worker."""
from contextlib import contextmanager
import http.server
import itertools
import json
import os
from pathlib import Path
import re
import subprocess
import threading

SHARED = Path("/opt/real-agent/share")
PROGRESS_PREFIX = "<!-- ra-progress -->"
TEXT_STEP_REASONS = ("stop", "tool-calls", "length")
COMPACTION_HEADINGS = (
    "## Objective", "## Important Details", "## Work State", "### Completed", "### Active",
    "### Blocked", "## Next Move", "## Relevant Files",
)


class IncompleteReply(ValueError):
    def __init__(self, body):
        super().__init__("CLI did not record a complete response")
        self.body = body


def is_compaction_summary(text):
    # OpenCode 1.19.5 can replay the user's request without a continuation
    # marker. Recognize its full ordered summary template in that case.
    if not text.startswith("## Objective\n"):
        return False
    headings = tuple(line for line in text.splitlines() if line.startswith(("## ", "### ")))
    return headings == COMPACTION_HEADINGS


class OpenCodeBackend:
    uses_provider = True

    def __init__(self, limits=None):
        self.limits = limits

    @contextmanager
    def launch(self, session, report):
        from .sandbox_client import Provider

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        requests = itertools.count(1)
        server.provider_diagnostics = report, requests
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
        try:
            thread.start()
            report("PROVIDER_STARTED")
            model = {"name": "model"}
            if self.limits:
                model["limit"] = self.limits
            config = {
                "model": "broker/model", "small_model": "broker/model", "autoupdate": False,
                "share": "disabled", "snapshot": False,
                "permission": {"*": "allow", "external_directory": "deny"},
                "provider": {"broker": {"npm": "@ai-sdk/openai-compatible", "name": "Scoped gateway",
                                        "options": {"baseURL": f"http://127.0.0.1:{server.server_port}/v1",
                                                    "apiKey": "local-job", "timeout": False,
                                                    "headerTimeout": False, "chunkTimeout": False},
                                        "models": {"model": model}}},
            }
            # Keep project executable config/plugins disabled. Select only the
            # documented rule file and skill directories in this MR explicitly.
            workspace = Path.cwd()
            instructions = [str(path) for path in (SHARED / "AGENTS.md", workspace / "AGENTS.md") if path.is_file()]
            skills = [str(path) for path in (SHARED / "skills", workspace / ".opencode/skills") if path.is_dir()]
            config.update(instructions=instructions, skills={"paths": skills})
            argv = [os.environ.get("RA_OPENCODE", "/opt/real-agent/opencode"), "run", "--pure",
                    "--format", "json", "--model", "broker/model"]
            if session is not None:
                if not self.valid_session(session):
                    raise ValueError("invalid native session identity")
                argv.extend(["--session", session])
            # A per-note CLI reads the workspace on demand. In 1.19.5 the
            # background Git directory watcher can stall before the model request.
            env = {**os.environ, "OPENCODE_CONFIG_CONTENT": json.dumps(config),
                   "OPENCODE_EXPERIMENTAL_DISABLE_FILEWATCHER": "true",
                   "OPENCODE_DISABLE_MODELS_FETCH": "true", "OPENCODE_DISABLE_AUTOUPDATE": "true",
                   "OPENCODE_DISABLE_PROJECT_CONFIG": "true"}
            if self.limits:
                env["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"] = str(self.limits["output"])
            yield argv, env
        finally:
            if thread.ident is not None:
                server.shutdown()
                thread.join()
            server.server_close()
            report("PROVIDER_STOPPED", requests=next(requests) - 1)

    @staticmethod
    def valid_session(value):
        return isinstance(value, str) and re.fullmatch(r"ses_[A-Za-z0-9]{1,96}", value) is not None

    @staticmethod
    def session_exists(binary, session, env, timeout):
        listing = subprocess.check_output([binary, "session", "list", "--format=json", "--pure"],
                                          env=env, timeout=timeout)
        return any(item["id"] == session for item in json.loads(listing or b"[]"))

    @classmethod
    def response(cls, path, expected_session=None):
        texts, replies = [], []
        session = reason = None
        with path.open(encoding="utf-8") as lines:
            for line in lines:
                try:
                    event = json.loads(line)
                except ValueError:
                    if line.lstrip().startswith("{"):
                        return "", None
                    continue
                if not isinstance(event, dict):
                    continue
                current = event.get("sessionID")
                if current is not None:
                    if not cls.valid_session(current) or session not in (None, current):
                        return "", None
                    session = current
                kind, part = event.get("type"), event.get("part", {})
                if kind == "error":
                    return "", None
                if kind == "step_start":
                    texts, reason = [], None
                elif kind == "tool_use":
                    reason = None
                elif kind == "text":
                    if part.get("synthetic") is True:
                        # The preceding step belongs to the compactor.
                        if (part.get("metadata") or {}).get("compaction_continue") is True:
                            if reason in TEXT_STEP_REASONS:
                                replies.pop()
                            reason = None
                        continue
                    texts.append("".join(line for line in part["text"].splitlines(keepends=True)
                                         if not line.startswith(PROGRESS_PREFIX)))
                    reason = None
                elif kind == "step_finish":
                    reason = part.get("reason")
                    if reason in TEXT_STEP_REASONS:
                        replies.append("".join(texts).strip("\n"))
                    texts = []
        if expected_session and expected_session != session:
            return "", None
        body = "\n\n".join(reply for reply in replies if reply.strip() and not is_compaction_summary(reply))
        if reason != "stop" or is_compaction_summary(replies[-1]):
            raise IncompleteReply(body)
        return body, session


class TextCommandBackend:
    """An explicitly provisioned executable receives the prompt on stdin and returns plain text."""

    uses_provider = False

    def __init__(self, name):
        self.executable = Path("/opt/real-agent/adapters") / name

    @contextmanager
    def launch(self, session, report):
        if self.executable.is_symlink() or not self.executable.is_file() or not os.access(self.executable, os.X_OK):
            raise FileNotFoundError("configured backend executable missing")
        home = Path.home() / "backends" / self.executable.name
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        env = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
               "XDG_DATA_HOME": str(home / ".local/share"), "XDG_STATE_HOME": str(home / ".local/state"),
               "XDG_CACHE_HOME": str(home / ".cache")}
        yield [str(self.executable)], env

    @staticmethod
    def response(path, expected_session=None):
        return path.read_bytes().decode().rstrip("\r\n"), None


def backend_for(name, model_limits=None):
    if name == "opencode":
        return OpenCodeBackend(model_limits)
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name):
        raise ValueError("invalid backend name")
    return TextCommandBackend(name)
