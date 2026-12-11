"""Control configuration from the site profile and private environment."""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
from dataclasses import dataclass, field, replace
from typing import Iterable, Mapping

from .deployment import SITE, SETTINGS
from .site_settings import PROFILE, decision_connection, model_profiles, opencode_profiles, read_profile, values

DEFAULT_ALLOWED_SOURCES = tuple(SETTINGS["ALLOWED_SOURCES"].split(","))


class ConfigError(RuntimeError):
    """Raised when the environment does not describe a usable configuration."""


def issue_tasks_enabled(project: Mapping) -> bool:
    return project.get("allow_issue_tasks") is True and project.get("merge_requests") is None


def _get(env: Mapping[str, str], name: str, default: str = "") -> str:
    value = env.get(name)
    return default if value is None else value.strip()


def _progress_key(env: Mapping[str, str]) -> str:
    key = _get(env, "RA_PROGRESS_KEY")
    if key and (not 32 <= len(key) <= 128 or not key.isascii() or not key.isalnum()):
        raise ConfigError("RA_PROGRESS_KEY must contain 32 to 128 ASCII letters or digits")
    return key


def _get_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = _get(env, name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:  # pragma: no cover - defensive
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _get_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _get(env, name).lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean, got {raw!r}")


def _get_tuple(env: Mapping[str, str], name: str) -> tuple[str, ...]:
    raw = _get(env, name)
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _get_int_set(env: Mapping[str, str], name: str) -> frozenset[int]:
    """Comma-separated integer ids. An invalid entry is a hard error: a typo in
    an allow-list must never silently widen or narrow the audience."""
    raw = _get(env, name)
    if not raw:
        return frozenset()
    values: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            values.add(int(part))
        except ValueError as exc:
            raise ConfigError(f"{name} must contain integers, got {part!r}") from exc
    return frozenset(values)


@dataclass(frozen=True)
class Config:
    """Immutable service configuration."""

    webhook_secret: str
    progress_key: str = field(default="", repr=False, compare=False)
    gitlab_base_url: str = SETTINGS["GITLAB_URL"]
    gitlab_token: str = ""
    bot_username: str = SETTINGS["GITLAB_BOT_USERNAME"]
    bot_user_id: int | None = None
    allowed_projects: tuple[str, ...] = ()
    enrollment_projects: tuple[str, ...] = ()
    # Who may open an assignment. Empty by default: nobody. GitLab user ids are
    # the only stable identifier here; usernames can be renamed.
    allowed_author_ids: frozenset[int] = field(default_factory=frozenset)
    task_root: str = SETTINGS["CONTROL_TASK_ROOT"]
    db_path: str = SETTINGS["LEGACY_MOCK_DB"]
    listen_host: str = SITE["mock"]["listen_host"]
    listen_port: int = SITE["mock"]["listen_port"]
    allowed_sources: tuple[str, ...] = DEFAULT_ALLOWED_SOURCES
    allow_any_source: bool = False
    max_attempts: int = SITE["mock"]["max_attempts"]
    poll_interval: float = SITE["control"]["poll_seconds"]
    http_timeout: float = SITE["control"]["http_timeout_seconds"]
    max_body_bytes: int = SITE["control"]["max_body_bytes"]
    dry_run: bool = False
    executor_name: str = "mock"
    worker_config: str = ""
    worker_settings: dict | None = field(default=None, repr=False, compare=False)
    # Workspaces are opt-in: an empty root means "no checkout management",
    # which is exactly the Stage 3 behaviour.
    workspace_root: str = ""
    repo_cache_root: str = ""
    git_remote_template: str = ""
    # Wall-clock budget handed to the executor for one task. The executor must
    # stop itself; the worker treats an overrun as a warning, not a failure,
    # because by then work has already been done.
    executor_timeout_seconds: float = SITE["mock"]["executor_timeout_seconds"]
    log_level: str = SITE["control"]["log_level"]
    _networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = field(
        default=(), repr=False, compare=False
    )

    # -- construction -----------------------------------------------------

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if environ is None else environ

        secret = _get(env, "RA_WEBHOOK_SECRET")
        if not secret:
            raise ConfigError("RA_WEBHOOK_SECRET is required")

        executor_name = _get(env, "RA_EXECUTOR", "mock")
        if executor_name == "worker":
            return cls.from_site(env, secret)

        if executor_name != "mock":
            raise ConfigError(f"unsupported executor {executor_name!r}; expected worker or mock")

        # The standalone mock uses its own local listener and database.
        base_url = _get(env, "RA_GITLAB_BASE_URL", SETTINGS["GITLAB_URL"])
        if not base_url.startswith(("http://", "https://")):
            raise ConfigError("RA_GITLAB_BASE_URL must start with http:// or https://")
        sources = _get_tuple(env, "RA_ALLOWED_SOURCES")
        allow_any = sources == ("*",)
        return cls(
            webhook_secret=secret,
            progress_key=_progress_key(env),
            gitlab_base_url=base_url.rstrip("/"),
            gitlab_token=_get(env, "RA_GITLAB_TOKEN"),
            bot_username=_get(env, "RA_BOT_USERNAME", SETTINGS["GITLAB_BOT_USERNAME"]),
            bot_user_id=_get_int(env, "RA_BOT_USER_ID", 0) or None,
            allowed_projects=_get_tuple(env, "RA_ALLOWED_PROJECTS"),
            allowed_author_ids=_get_int_set(env, "RA_ALLOWED_AUTHOR_IDS"),
            db_path=_get(env, "RA_DB_PATH", cls.db_path),
            listen_host=_get(env, "RA_LISTEN_HOST", cls.listen_host),
            listen_port=_get_int(env, "RA_LISTEN_PORT", cls.listen_port),
            allowed_sources=() if allow_any else sources or DEFAULT_ALLOWED_SOURCES,
            allow_any_source=allow_any,
            max_attempts=_get_int(env, "RA_MAX_ATTEMPTS", cls.max_attempts),
            poll_interval=float(_get(env, "RA_POLL_INTERVAL") or cls.poll_interval),
            http_timeout=float(_get(env, "RA_HTTP_TIMEOUT") or cls.http_timeout),
            max_body_bytes=_get_int(env, "RA_MAX_BODY_BYTES", cls.max_body_bytes),
            dry_run=_get_bool(env, "RA_DRY_RUN", False),
            executor_name=executor_name,
            worker_config=_get(env, "RA_WORKER_CONFIG"),
            workspace_root=_get(env, "RA_WORKSPACE_ROOT"),
            repo_cache_root=_get(env, "RA_REPO_CACHE_ROOT"),
            git_remote_template=_get(env, "RA_GIT_REMOTE_TEMPLATE"),
            executor_timeout_seconds=float(_get(env, "RA_EXECUTOR_TIMEOUT") or cls.executor_timeout_seconds),
            log_level=_get(env, "RA_LOG_LEVEL", cls.log_level).upper(),
        ).compile_networks()

    @classmethod
    def from_site(cls, env, secret):
        from .control_worker import WORKER_ROOT, read_settings

        profile = Path(env.get("RA_SITE_PROFILE", PROFILE))
        site = read_profile(profile) if profile != PROFILE else SITE
        layout = values(site, profile)
        control = site["control"]
        projects = tuple(control["allowed_projects"])
        authors = frozenset(control["allowed_author_ids"])
        old_projects = _get_tuple(env, "RA_ALLOWED_PROJECTS")
        old_authors = _get_int_set(env, "RA_ALLOWED_AUTHOR_IDS")
        if projects and old_projects and set(projects) != set(old_projects):
            raise ConfigError("migrate RA_ALLOWED_PROJECTS into control.allowed_projects")
        if authors and old_authors and authors != old_authors:
            raise ConfigError("migrate RA_ALLOWED_AUTHOR_IDS into control.allowed_author_ids")
        projects = projects or old_projects
        bot_id = site["gitlab"].get("bot_user_id")
        old_bot_id = _get_int(env, "RA_BOT_USER_ID", 0)
        if bot_id and old_bot_id and bot_id != old_bot_id:
            raise ConfigError("migrate RA_BOT_USER_ID into gitlab.bot_user_id")
        if _get_bool(env, "RA_DRY_RUN", False) and not control["dry_run"]:
            raise ConfigError("confirm control.dry_run before removing the legacy simulation setting")

        worker_path = str(Path(layout["CONFIG_DIR"]) / "worker.json")
        settings = read_settings(worker_path, site)
        mapped = settings["projects"]
        allowed = tuple(pid for pid, item in mapped.items()
                        if not projects or pid in projects or item["path"] in projects)
        policy = site["resources"]["worker_policy"]
        settings = {**settings, "backend": site["agent"]["backend"]}
        backends = dict(settings.get("backends", {}))
        if "opencode" in backends:
            profiles = opencode_profiles(site["agent"], policy["provider_timeout_seconds"])
            selected = site["agent"]["opencode"].get("default_profile", "default")
            backends["opencode"] = {
                **backends["opencode"], "model": profiles[selected], "model_profiles": profiles,
            }
        if "claude_code" in site["agent"]:
            profiles = model_profiles(site["agent"], "claude_code", policy["provider_timeout_seconds"])
            selected = site["agent"]["claude_code"].get("default_profile", "default")
            backends["claude-code"] = {"type": "claude-code", "binary": str(WORKER_ROOT / "opt/real-agent/claude"),
                                       "model": profiles[selected], "model_profiles": profiles}
        settings["backends"] = backends
        settings["decision_selector"], _ = decision_connection(site["agent"])

        return cls(
            webhook_secret=secret, gitlab_token=_get(env, "RA_GITLAB_TOKEN"),
            progress_key=_progress_key(env),
            gitlab_base_url=layout["GITLAB_URL"], bot_username=layout["GITLAB_BOT_USERNAME"],
            bot_user_id=bot_id or old_bot_id or None, allowed_projects=allowed,
            enrollment_projects=projects, allowed_author_ids=authors or old_authors,
            allowed_sources=tuple(layout["ALLOWED_SOURCES"].split(",")),
            db_path=str(Path(layout["CONTROL_STATE"]) / "database/agent.sqlite3"),
            task_root=layout["CONTROL_TASK_ROOT"], listen_host=layout["LISTEN_HOST"],
            listen_port=int(layout["LISTEN_PORT"]), max_attempts=control["max_attempts"],
            poll_interval=control["poll_seconds"], http_timeout=control["http_timeout_seconds"],
            max_body_bytes=control["max_body_bytes"], dry_run=control["dry_run"],
            executor_name="worker", worker_config=worker_path, worker_settings=settings,
            executor_timeout_seconds=policy["executor_timeout_seconds"], log_level=control["log_level"],
        ).compile_networks()

    def compile_networks(self) -> "Config":
        networks = []
        for entry in self.allowed_sources:
            try:
                networks.append(ipaddress.ip_network(entry, strict=False))
            except ValueError as exc:
                raise ConfigError(f"invalid RA_ALLOWED_SOURCES entry: {entry!r}") from exc
        return replace(self, _networks=tuple(networks))

    # -- queries ----------------------------------------------------------

    def source_allowed(self, remote_addr: str | None) -> bool:
        """Return True when ``remote_addr`` may deliver webhooks."""
        if self.allow_any_source:
            return True
        if not self._networks:
            return False
        if not remote_addr:
            return False
        try:
            address = ipaddress.ip_address(remote_addr)
        except ValueError:
            return False
        return any(address in network for network in self._networks)

    def project_allowed(self, project_path: str, project_id: int | None = None) -> bool:
        """An empty allow-list denies everything; the deployment sets it."""
        if self.worker_settings is not None:
            pid = str(project_id)
            item = self.worker_settings["projects"].get(pid)
            return bool(pid in self.allowed_projects and item and item["path"] == project_path)
        if not self.allowed_projects:
            return False
        for entry in self.allowed_projects:
            if entry == project_path:
                return True
            if project_id is not None and entry == str(project_id):
                return True
        return False

    def assignment_allowed(self, project_id: int, noteable_type: str, iid: int) -> bool:
        if noteable_type not in ("MergeRequest", "Issue"):
            return False
        if self.worker_settings is None:
            return noteable_type == "MergeRequest"
        project = self.worker_settings["projects"].get(str(project_id), {})
        scope = project.get("merge_requests")
        if noteable_type == "Issue":
            return self.executor_name == "worker" and issue_tasks_enabled(project)
        return scope is None or iid in scope

    def developer_members(self, project_id: int) -> bool:
        projects = self.worker_settings["projects"] if self.worker_settings else {}
        return projects.get(str(project_id), {}).get("allow_developer_members", False)

    def author_allowed(self, author_id: int) -> bool:
        """Default deny: only explicitly listed GitLab user ids may assign work."""
        return author_id in self.allowed_author_ids
    def projects_for_log(self) -> Iterable[str]:
        return self.allowed_projects
