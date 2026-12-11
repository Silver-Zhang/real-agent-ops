"""Claude Code's non-interactive CLI adapter for a system Worker."""

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from .agent_backend import (GITLAB_READ_TOOLS, GITLAB_WRITE_TOOLS, HUB_DELEGATES, IncompleteReply, PROGRESS_PREFIX, SHARED,
                            strip_leading_progress_codes)


UPSTREAM_STREAM_ERROR = re.compile(
    r"(?:API Error:\s*)?upstream stream (?:idle for [0-9][0-9.hmsµ]*s|disconnected: [^\r\n]+)"
)
PROVIDER_HTTP_ERROR = re.compile(
    r"(?:Failed to authenticate\. )?API Error: (?:Request rejected \((?P<rejected>\d{3})\) · |(?P<status>\d{3})\s+)"
    r"(?P<detail>.+)", re.DOTALL
)
QUOTA_ERRORS = (
    "enforced_spend_limit_reached", "insufficient_quota", "insufficient_balance",
    "quota exhausted", "insufficient balance",
    "monthly api usage threshold", "you have reached your api usage limits",
    "you have reached your specified api usage limits",
    "you have reached your specified workspace api usage limits",
)
READ_TOOLS = ("Read", "Glob", "Grep")
RETRY_READ_TOOLS = {*READ_TOOLS, *(f"mcp__gitlab__{tool}" for tool in GITLAB_READ_TOOLS)}


def provider_failure(message):
    if UPSTREAM_STREAM_ERROR.fullmatch(message):
        return "stream"
    match = PROVIDER_HTTP_ERROR.fullmatch(message)
    if not match:
        return None
    status = match["status"] or match["rejected"]
    if status in ("401", "403"):
        return "auth"
    detail = match["detail"].casefold()
    if status == "402" or (status in ("400", "429") and any(reason in detail for reason in QUOTA_ERRORS)):
        return "quota"
    if status == "429":
        return "rate_limit"
    return None


def worker_guidance(workspace):
    shared = SHARED / "AGENTS.md"
    parts = [shared.read_text(encoding="utf-8")] if shared.is_file() else []
    # Let Claude read the project's guidance in its checkout. This avoids
    # promoting untrusted repository text into Worker system instructions.
    for name in ("AGENTS.md", "CLAUDE.md"):
        path = workspace / name
        if path.is_file() and not path.is_symlink():
            parts.append(f"Read {path} for project guidance, subject to the Worker instructions.")
            break

    # Bare mode does not expose Claude's Skill tool. Keep both existing and
    # native skill directories available as instructions via Claude's Read tool.
    skills = []
    for scope, directory in ((SHARED, SHARED / "skills"),
                             (workspace, workspace / ".opencode" / "skills"),
                             (workspace, workspace / ".claude" / "skills")):
        if not directory.is_dir() or not directory.resolve().is_relative_to(scope.resolve()):
            continue
        for child in sorted(directory.iterdir()):
            path = child / "SKILL.md"
            if (re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", child.name)
                    and not child.is_symlink() and path.is_file() and not path.is_symlink()):
                skills.append(f"- {path}")
    if skills:
        parts.append("Read the relevant SKILL.md before using a skill.\n" + "\n".join(skills))
    return "\n\n".join(parts)


def read_credential(path):
    value = path.read_text(encoding="utf-8").strip()
    if not value or any(character.isspace() for character in value) or "\0" in value:
        raise ValueError("invalid Worker credential")
    return value


def visible_text(reply):
    return "".join(line for line in reply.splitlines(keepends=True)
                   if not line.startswith(PROGRESS_PREFIX)).strip("\n")


def reply_body(texts, terminal):
    if terminal.strip():
        # The terminal may repeat one streamed block or aggregate the last message.
        for separator in ("", "\n", "\n\n"):
            end = len(terminal)
            for index in range(len(texts) - 1, -1, -1):
                block = texts[index]
                if not terminal.endswith(block, 0, end):
                    break
                end -= len(block)
                if end == 0:
                    return "\n\n".join([*texts[:index], terminal])
                if not terminal.endswith(separator, 0, end):
                    break
                end -= len(separator)
        texts = [*texts, terminal]
    return "\n\n".join(texts)


class ClaudeCodeBackend:
    def __init__(self, model=None, *, gitlab_write=False):
        self.model = model
        self.gitlab_write = gitlab_write

    @staticmethod
    def valid_session(value):
        return isinstance(value, str) and re.fullmatch(
            r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value
        ) is not None

    @classmethod
    def _session_path(cls, session, env):
        if not cls.valid_session(session):
            raise ValueError("invalid native session identity")
        # Claude stores /workspace under projects/-workspace. Its UUID-only
        # resume also searches other project directories in this config root.
        project = re.sub(r"[^A-Za-z0-9]", "-", str(Path.cwd()))
        return Path(env["CLAUDE_CONFIG_DIR"]) / "projects" / project / f"{session}.jsonl"

    @classmethod
    def session_exists(cls, binary, session, env, timeout):
        path = cls._session_path(session, env)
        if any(part.is_symlink() for part in (path, *list(path.parents)[:3])):
            raise ValueError("invalid native session path")
        return path.is_file()

    def launch(self, session, *, review_dir=None, session_home=None, recovery_read_only=False, context_only=False,
               source_read_only=False, hub_contact=None):
        settings = self.model
        credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
        credential_id = settings.get("credential_id", "claude-api-key")
        if not re.fullmatch(r"(?:claude-api-key|claude-profile-[A-Za-z0-9][A-Za-z0-9._-]*)", credential_id):
            raise ValueError("invalid Claude Code model credential name")
        if not (credentials / credential_id).is_file():
            raise FileNotFoundError("Claude Code model credential is missing")
        home = (session_home or Path.home()) / "claude"
        # Use a fresh native history when the configured model or service changes.
        connection = [settings["endpoint"], settings["model"]]
        if settings.get("profile"):
            connection.extend((settings["profile"], credential_id))
        identity = json.dumps(connection).encode()
        config = home / hashlib.sha256(identity).hexdigest()
        if home.is_symlink() or config.is_symlink():
            raise ValueError("invalid Claude Code configuration path")
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("ANTHROPIC_", "CLAUDE_"))}
        if session_home is not None:
            from .agent_backend import private_home
            env.update(private_home(session_home))
        env.pop("API_TIMEOUT_MS", None)
        env.pop("RA_CLAUDE_GITLAB_TOKEN", None)
        env.update(
            CLAUDE_CONFIG_DIR=str(config),
            ANTHROPIC_BASE_URL=settings["endpoint"],
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            CLAUDE_CODE_MAX_OUTPUT_TOKENS=str(settings["output_tokens"]),
            CLAUDE_CODE_MAX_RETRIES="0",
            ENABLE_TOOL_SEARCH="false",
            DISABLE_UPDATES="1",
        )
        if settings["timeout"]:
            env["API_TIMEOUT_MS"] = str(settings["timeout"] * 1000)

        argv = [os.environ.get("RA_CLAUDE", "/opt/real-agent/claude"),
                "--bare", "--print", "--output-format", "stream-json", "--verbose",
                "--setting-sources", "", "--strict-mcp-config",
                "--permission-mode", "dontAsk", "--permission-prompts", "none",
                "--model", settings["model"]]
        # Let the CLI read the systemd credential instead of putting the key
        # in an environment inherited by its Bash tool.
        argv.extend(["--settings", json.dumps({
            "apiKeyHelper": f'/bin/cat "$CREDENTIALS_DIRECTORY/{credential_id}"',
        })])
        if settings.get("effort"):
            argv.extend(["--effort", settings["effort"]])
        if review_dir is None and not context_only and SHARED.is_dir():
            argv.extend(["--add-dir", str(SHARED)])
        guidance = worker_guidance(Path.cwd()) if review_dir is None and not context_only else None
        if guidance:
            # The Worker owns a private /tmp for this task. Keep the prompt out of argv.
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False) as prompt:
                prompt.write(guidance)
            argv.extend(["--append-system-prompt-file", prompt.name])

        allowed = ["Bash", "Edit", "Write", *READ_TOOLS]
        token = credentials / "gitlab-mcp-token"
        if context_only:
            allowed = []
            argv.extend(["--tools", ""])
        elif review_dir is not None or recovery_read_only or source_read_only:
            allowed = list(READ_TOOLS)
            argv.extend(["--tools", ",".join(allowed)])
        elif hub_contact in ("hub", "sub"):
            delegates = {name: {"description": description, "prompt": prompt, "tools": ["Read", "Grep", "Glob"]}
                         for name, (description, prompt) in HUB_DELEGATES.items()
                         if hub_contact == "hub" or name == "real-agent"}
            argv.extend(["--agents", json.dumps(delegates)])
            allowed.extend(f"Agent({name})" for name in delegates)
        if review_dir is None and not context_only and not source_read_only and token.is_file():
            gitlab_write = self.gitlab_write and not recovery_read_only
            tools = GITLAB_READ_TOOLS + GITLAB_WRITE_TOOLS if gitlab_write else GITLAB_READ_TOOLS
            allowed.extend(f"mcp__gitlab__{tool}" for tool in tools)
            if not gitlab_write:
                argv.extend(["--disallowedTools", ",".join(f"mcp__gitlab__{tool}" for tool in GITLAB_WRITE_TOOLS)])
            server = {
                "type": "http", "url": os.environ["RA_GITLAB_BASE_URL"] + "/api/v4/mcp",
                "headers": {
                    "Authorization": "Bearer " + read_credential(token),
                    "X-Gitlab-Enabled-Mcp-Server-Tools": ",".join(tools),
                },
            }
            # The Worker reclaims its private /tmp at task exit. Keep the static
            # header in a mode-0600 file, outside argv and the Bash environment.
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir="/tmp", suffix=".json", delete=False
            ) as mcp:
                json.dump({"mcpServers": {"gitlab": server}}, mcp)
            argv.extend(["--mcp-config", mcp.name])
        if allowed:
            argv.extend(["--allowedTools", ",".join(allowed)])
        if session is not None:
            argv.extend(["--resume", str(self._session_path(session, env))])
        return argv, env

    @classmethod
    def failure(cls, path, limit, *, offset=0):
        """Recognize the last attempt's provider error and potential writes."""
        with path.open("rb") as stream:
            stream.seek(offset)
            output = stream.read(limit + 1)
        if len(output) > limit or not output.endswith(b"\n"):
            return None
        result = None
        read_only = False
        for line in output.split(b"\n"):
            if not line.lstrip().startswith(b"{"):
                continue
            try:
                event = json.loads(line)
            except (UnicodeError, ValueError):
                return None  # Output that cannot attest the preceding actions cannot safely be retried.
            if not isinstance(event, dict) or result is not None:
                return None
            if event.get("type") == "assistant":
                message = event.get("message")
                content = message.get("content") if isinstance(message, dict) else None
                if not isinstance(content, list) or not all(isinstance(block, dict) for block in content):
                    return None
                for block in content:
                    if block.get("type") in ("tool_use", "server_tool_use"):
                        name = block.get("name")
                        read_only |= not isinstance(name, str) or name not in RETRY_READ_TOOLS
            if event.get("type") == "result" and event.get("parent_tool_use_id") is None:
                result = event
        if not result or result.get("is_error") is not True or not cls.valid_session(result.get("session_id")):
            return None
        errors = result.get("errors")
        messages = [result.get("result"), *(errors if isinstance(errors, list) else ())]
        for message in messages:
            kind = provider_failure(message.strip()) if isinstance(message, str) else None
            if kind:
                return {"kind": kind, "session": result["session_id"], "read_only": read_only,
                        "output_offset": offset + len(output)}
        return None

    @classmethod
    def response(cls, path, expected_session=None, *, offset=0):
        texts, result = [], None
        session = expected_session
        with path.open(encoding="utf-8") as lines:
            lines.seek(offset)
            for line in lines:
                if not line.strip() or line.startswith("RA_WORKER "):
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    if line.lstrip().startswith("{"):
                        return "", None
                    continue
                if not isinstance(event, dict):
                    return "", None
                kind = event.get("type")
                current = event.get("session_id")
                if current is None and kind == "rate_limit_event":
                    continue
                if result is not None:
                    return "", None
                if event.get("parent_tool_use_id") is not None:
                    continue
                if not cls.valid_session(current) or session not in (None, current):
                    return "", None
                session = current
                if kind == "assistant":
                    content = event["message"]["content"]
                    if not isinstance(content, list):
                        return "", None
                    for block in content:
                        if block.get("type") == "text":
                            text = visible_text(block["text"])
                            if text.strip():
                                texts.append(text)
                elif kind == "result":
                    result = event
        if result is None:
            raise IncompleteReply("\n\n".join(texts))
        if result.get("subtype") != "success" or result.get("is_error") is not False:
            return "", None
        reply = result.get("result", "")
        if not isinstance(reply, str):
            return "", None
        body = strip_leading_progress_codes(reply_body(texts, visible_text(reply)))
        if result.get("stop_reason") not in ("end_turn", "stop_sequence"):
            raise IncompleteReply(body)
        return body, session
