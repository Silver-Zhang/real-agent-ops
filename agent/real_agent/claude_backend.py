"""Claude Code's non-interactive CLI adapter for a system Worker."""

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from .agent_backend import GITLAB_READ_TOOLS, GITLAB_WRITE_TOOLS, IncompleteReply, PROGRESS_PREFIX, SHARED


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

    def launch(self, session):
        settings = self.model
        credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
        if not (credentials / "claude-api-key").is_file():
            raise FileNotFoundError("Claude Code model credential is missing")
        home = Path.home() / "claude"
        # Use a fresh native history when the configured model or service changes.
        identity = json.dumps([settings["endpoint"], settings["model"]]).encode()
        config = home / hashlib.sha256(identity).hexdigest()
        if home.is_symlink() or config.is_symlink():
            raise ValueError("invalid Claude Code configuration path")
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("ANTHROPIC_", "CLAUDE_"))}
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
            "apiKeyHelper": '/bin/cat "$CREDENTIALS_DIRECTORY/claude-api-key"',
        })])
        if settings.get("effort"):
            argv.extend(["--effort", settings["effort"]])
        if SHARED.is_dir():
            argv.extend(["--add-dir", str(SHARED)])
        guidance = worker_guidance(Path.cwd())
        if guidance:
            # The Worker owns a private /tmp for this task. Keep the prompt out of argv.
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False) as prompt:
                prompt.write(guidance)
            argv.extend(["--append-system-prompt-file", prompt.name])

        allowed = ["Bash", "Read", "Edit", "Write", "Glob", "Grep"]
        token = credentials / "gitlab-mcp-token"
        if token.is_file():
            env["RA_CLAUDE_GITLAB_TOKEN"] = read_credential(token)
            tools = GITLAB_READ_TOOLS + GITLAB_WRITE_TOOLS if self.gitlab_write else GITLAB_READ_TOOLS
            allowed.extend(f"mcp__gitlab__{tool}" for tool in tools)
            if not self.gitlab_write:
                argv.extend(["--disallowedTools", ",".join(f"mcp__gitlab__{tool}" for tool in GITLAB_WRITE_TOOLS)])
            argv.extend(["--mcp-config", json.dumps({"mcpServers": {"gitlab": {
                "type": "http", "url": os.environ["RA_GITLAB_BASE_URL"] + "/api/v4/mcp",
                "headers": {
                    "Authorization": "Bearer ${RA_CLAUDE_GITLAB_TOKEN}",
                    "X-Gitlab-Enabled-Mcp-Server-Tools": ",".join(tools),
                },
            }}})])
        argv.extend(["--allowedTools", ",".join(allowed)])
        if session is not None:
            argv.extend(["--resume", str(self._session_path(session, env))])
        return argv, env

    @classmethod
    def response(cls, path, expected_session=None):
        texts, result = [], None
        session = expected_session
        with path.open(encoding="utf-8") as lines:
            for line in lines:
                if not line.strip() or line.startswith("RA_WORKER "):
                    continue
                event = json.loads(line)
                if not isinstance(event, dict) or result is not None:
                    return "", None
                if event.get("parent_tool_use_id") is not None:
                    continue
                current = event.get("session_id")
                if not cls.valid_session(current) or session not in (None, current):
                    return "", None
                session = current
                if event.get("type") == "assistant":
                    for block in event["message"]["content"]:
                        if block.get("type") == "text":
                            text = visible_text(block["text"])
                            if text.strip():
                                texts.append(text)
                elif event.get("type") == "result":
                    result = event
        if result is None:
            raise IncompleteReply("\n\n".join(texts))
        if result.get("subtype") != "success" or result.get("is_error") is not False:
            return "", None
        reply = result.get("result", "")
        if not isinstance(reply, str):
            return "", None
        reply = visible_text(reply)
        # In stream-json the terminal result repeats the last text block.
        if reply.strip() and (not texts or reply != texts[-1]):
            texts.append(reply)
        body = "\n\n".join(texts)
        if result.get("stop_reason") not in ("end_turn", "stop_sequence"):
            raise IncompleteReply(body)
        return body, session
