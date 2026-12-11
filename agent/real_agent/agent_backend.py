"""Backend-specific CLI invocation and result decoding for a system Worker."""
import json
import os
from pathlib import Path
import re
import subprocess

SHARED = Path("/opt/real-agent/share")
GITLAB_READ_TOOLS = (
    "get_artifact_file", "get_commit", "get_job", "get_mcp_server_version", "get_merge_request",
    "get_pipeline", "get_project", "get_repository_file", "get_saved_view_work_items", "get_user",
    "get_work_item", "get_work_item_types", "list_branches", "list_commits", "list_groups",
    "list_merge_requests", "list_pipelines", "list_project_members", "list_projects", "list_releases",
    "list_repository_tree", "list_tags", "list_wiki_pages", "list_work_items", "search", "search_labels",
    "semantic_search",
)
GITLAB_WRITE_TOOLS = (
    "accept_merge_request", "add_branch", "add_commit", "fork_repository", "link_work_items",
    "save_merge_request", "save_merge_request_review", "save_note", "save_pipeline", "save_work_item",
)
PROGRESS_PREFIX = "<!-- ra-progress -->"
PROGRESS_ACTIVITIES = frozenset({
    "inspect_diff", "inspect_ci", "compare_versions", "verify_finding", "prepare_check",
    "confirmed_finding", "unconfirmed_finding", "build_passed", "build_failed", "writing_summary",
})
PROGRESS_TEST_COUNTS = re.compile(r"tests_result ([0-9]{1,5}) ([0-9]{1,5})")
CREDENTIAL_PREFIX = (
    r"(?<![A-Za-z0-9_])(?:sk-|gl(?:pat|rt|ft|dt|so)-|gh[pousr]_|github_pat_|"
    r"xox[baprs]-|apikey_|ya29\.|akia|asia)[\w.-]+"
)
ROUTE_CREDENTIAL = re.compile(CREDENTIAL_PREFIX, re.IGNORECASE)
LAUNCH_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
LAUNCH_LABELS = {
    "vendor": re.compile(r"[A-Za-z0-9\u3400-\u9fff][A-Za-z0-9_. \u3400-\u9fff-]{0,63}"),
    "model": re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*(?::[A-Za-z0-9][A-Za-z0-9_.-]*)?"),
}
TEXT_STEP_REASONS = ("stop", "tool-calls", "length")
COMPACTION_HEADINGS = (
    "## Objective", "## Important Details", "## Work State", "### Completed", "### Active",
    "### Blocked", "## Next Move", "## Relevant Files",
)
HUB_DELEGATES = {
    "real-sub": ("Coordinate a complex project task or independently check its evidence.",
                 "Review the authorized task within this checkout. Identify dependencies, evidence, and missing checks."),
    "real-agent": ("Inspect project code or assess a proposed project change.",
                   "Inspect the authorized files in this checkout and report concrete findings to the caller."),
}


def strip_leading_progress_codes(reply):
    """Discard bare activity codes mistakenly emitted before the reply body."""
    lines = reply.splitlines(keepends=True)
    removed = False
    for index, line in enumerate(lines):
        code = line.rstrip()
        if not code:
            continue
        if code not in PROGRESS_ACTIVITIES and not PROGRESS_TEST_COUNTS.fullmatch(code):
            return "".join(lines[index:]) if removed else reply
        removed = True
    return "" if removed else reply


class IncompleteReply(ValueError):
    def __init__(self, body):
        super().__init__("CLI did not record a complete response")
        self.body = body


def launch_route(backend, argv, env, settings, context):
    """Summarize the process launch without returning argv or environment."""
    def argument(flag):
        try:
            return argv[argv.index(flag) + 1]
        except (IndexError, ValueError):
            return None

    fields = {"backend": backend, "context": context}
    selected = argument("--model")
    settings = settings or {}
    if backend == "claude-code" and selected:
        fields.update(model=selected, provider="anthropic", effort=argument("--effort"),
                      profile=settings.get("profile"), vendor=settings.get("vendor"))
    elif backend == "opencode" and selected:
        try:
            provider_key, model_key = selected.split("/", 1)
            provider = json.loads(env["OPENCODE_CONFIG_CONTENT"])["provider"][provider_key]
            model_id = provider["models"][model_key]["id"]
            driver = provider["npm"]
        except (KeyError, TypeError, ValueError):
            return fields
        profile = settings.get("profile")
        fields.update(model=model_id, effort=argument("--variant"),
                      vendor=settings.get("vendor"), profile=profile if provider_key == f"ra-{profile}" else None)
        if isinstance(driver, str) and driver.startswith("@ai-sdk/"):
            fields["provider"] = driver.removeprefix("@ai-sdk/")
    return {
        key: value for key, value in fields.items()
        if (isinstance(value, str) and len(value) <= 128
            and LAUNCH_LABELS.get(key, LAUNCH_SLUG).fullmatch(value) and not ROUTE_CREDENTIAL.search(value))
    }


def is_compaction_summary(text):
    # OpenCode 1.19.5 can replay the user's request without a continuation
    # marker. Recognize its full ordered summary template in that case.
    if not text.startswith("## Objective\n"):
        return False
    headings = tuple(line for line in text.splitlines() if line.startswith(("## ", "### ")))
    return headings == COMPACTION_HEADINGS


class OpenCodeBackend:
    def __init__(self, model=None, *, gitlab_write=False):
        self.model = model
        self.gitlab_write = gitlab_write

    def launch(self, session, *, review_dir=None, session_home=None, context_only=False, source_read_only=False,
               hub_contact=None):
        settings = self.model
        model = {"id": settings["model"], "name": settings["model"],
                 "limit": {"context": settings["context_tokens"], "output": settings["output_tokens"]}}
        driver = settings.get("provider", "openai-compatible")
        profile = settings.get("profile")
        provider = f"ra-{profile}" if profile else "broker"
        model_id = f"{provider}/model"
        credential_id = settings.get("credential_id", "model-api-key")
        options = {"baseURL": settings["endpoint"], "apiKey": "{file:{env:CREDENTIALS_DIRECTORY}/" + credential_id + "}",
                   "timeout": settings["timeout"] * 1000 or False, "headerTimeout": False, "chunkTimeout": False}
        effort = settings.get("effort")
        if effort is not None:
            variant = ({"effort": effort, "thinking": {"type": "adaptive", "display": "summarized"}}
                       if driver == "anthropic" else {"reasoningEffort": effort})
            model["variants"] = {effort: variant}
        # Keep the legacy alias for existing default sessions.
        config = {
            "model": model_id, "small_model": model_id, "autoupdate": False,
            "share": "disabled", "snapshot": False,
            "permission": {"*": "allow", "external_directory": {"*": "deny", "/tmp/ra-attachment-*/*": "allow"}},
            "provider": {provider: {"npm": f"@ai-sdk/{driver}", "name": "Site model",
                                    "options": options, "models": {"model": model}}},
        }
        credentials = os.environ.get("CREDENTIALS_DIRECTORY")
        if review_dir is None and not context_only and credentials and (Path(credentials) / "gitlab-mcp-token").is_file():
            tools = GITLAB_READ_TOOLS + GITLAB_WRITE_TOOLS if self.gitlab_write else GITLAB_READ_TOOLS
            config["mcp"] = {"gitlab": {
                "type": "remote", "url": os.environ["RA_GITLAB_BASE_URL"] + "/api/v4/mcp", "oauth": False,
                "headers": {
                    "Authorization": "Bearer {file:{env:CREDENTIALS_DIRECTORY}/gitlab-mcp-token}",
                    "X-Gitlab-Enabled-Mcp-Server-Tools": ",".join(tools),
                },
            }}
            config["permission"]["gitlab_*"] = "deny"
            config["permission"].update({f"gitlab_{tool}": "allow" for tool in tools})
        # Keep project executable config/plugins disabled. Select only the
        # documented rule file and skill directories in this MR explicitly.
        workspace = review_dir or Path.cwd()
        instructions = [str(path) for path in (SHARED / "AGENTS.md", workspace / "AGENTS.md") if path.is_file()]
        skills = [str(path) for path in (SHARED / "skills", workspace / ".opencode/skills") if path.is_dir()]
        config.update(instructions=instructions, skills={"paths": skills})
        if context_only:
            config.update(instructions=[], skills={"paths": []}, permission={"*": "deny"})
        elif review_dir is not None or source_read_only:
            config.update(instructions=[], skills={"paths": []},
                          permission={"*": "deny", "read": "allow", "glob": "allow", "grep": "allow",
                                      "external_directory": "deny"})
        elif hub_contact in ("hub", "sub"):
            read_only = {"*": "deny", "read": "allow", "glob": "allow", "grep": "allow", "list": "allow"}
            config["agent"] = {name: {"description": description, "prompt": prompt, "mode": "subagent",
                                      "permission": read_only}
                               for name, (description, prompt) in HUB_DELEGATES.items()
                               if hub_contact == "hub" or name == "real-agent"}
        argv = [os.environ.get("RA_OPENCODE", "/opt/real-agent/opencode"), "run", "--pure",
                "--format", "json", "--model", model_id]
        if review_dir is not None:
            argv.extend(["--dir", str(review_dir)])
        if effort is not None:
            argv.extend(["--variant", effort])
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
        env["OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"] = str(settings["output_tokens"])
        if session_home is not None:
            env.update(private_home(session_home))
        if profile:
            data_home = Path(env.get("XDG_DATA_HOME") or Path.home() / ".local/share")
            env["XDG_DATA_HOME"] = str(data_home / "real-agent/models" / profile)
        return argv, env

    @staticmethod
    def valid_session(value):
        return isinstance(value, str) and re.fullmatch(r"ses_[A-Za-z0-9]{1,96}", value) is not None

    @classmethod
    def session_exists(cls, binary, session, env, timeout, *, context_only=False):
        if not cls.valid_session(session):
            raise ValueError("invalid native session identity")
        if context_only:
            # OpenCode's project-scoped listing omits sessions created without
            # a Git checkout. Query the same profile's database by validated ID.
            query = f"SELECT 1 AS present FROM session WHERE id='{session}'"
            output = subprocess.check_output([binary, "db", query, "--format=json", "--pure"],
                                             env=env, stderr=subprocess.DEVNULL, timeout=timeout)
            return json.loads(output or b"[]") == [{"present": 1}]
        listing = subprocess.check_output([binary, "session", "list", "--format=json", "--pure"],
                                          env=env, stderr=subprocess.DEVNULL, timeout=timeout)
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
        body = strip_leading_progress_codes(
            "\n\n".join(reply for reply in replies if reply.strip() and not is_compaction_summary(reply)))
        if reason != "stop" or is_compaction_summary(replies[-1]):
            raise IncompleteReply(body)
        return body, session


class TextCommandBackend:
    """An explicitly provisioned executable receives the prompt on stdin and returns plain text."""

    def __init__(self, name):
        self.executable = Path("/opt/real-agent/adapters") / name

    def launch(self, session, *, review_dir=None, session_home=None):
        if self.executable.is_symlink() or not self.executable.is_file() or not os.access(self.executable, os.X_OK):
            raise FileNotFoundError("configured backend executable missing")
        home = session_home or (Path.home() / "backends" / self.executable.name)
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        env = {**os.environ, **private_home(home)}
        return [str(self.executable)], env

    @staticmethod
    def response(path, expected_session=None):
        return path.read_bytes().decode().rstrip("\r\n"), None


def private_home(home):
    return {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local/share"), "XDG_STATE_HOME": str(home / ".local/state"),
            "XDG_CACHE_HOME": str(home / ".cache")}


def native_backend(name, model=None):
    return name == "opencode" or (name == "claude-code" and model is not None)


def backend_for(name, model=None, *, gitlab_write=False):
    if name == "opencode":
        return OpenCodeBackend(model, gitlab_write=gitlab_write)
    if native_backend(name, model):
        from .claude_backend import ClaudeCodeBackend
        return ClaudeCodeBackend(model, gitlab_write=gitlab_write)
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name):
        raise ValueError("invalid backend name")
    return TextCommandBackend(name)
