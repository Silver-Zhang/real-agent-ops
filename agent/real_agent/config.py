"""Runtime configuration, read from the environment.

Nothing here may be secret-bearing by default: the only secret is the webhook
token, and it is read from the environment rather than from a config file so
that it never enters the repository.
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field, replace
from typing import Iterable, Mapping

DEFAULT_ALLOWED_SOURCES = ("127.0.0.1/32", "192.168.9.74/32")


class ConfigError(RuntimeError):
    """Raised when the environment does not describe a usable configuration."""


def _get(env: Mapping[str, str], name: str, default: str = "") -> str:
    value = env.get(name)
    return default if value is None else value.strip()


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
    gitlab_base_url: str = "https://gitlab.reallab.org.cn"
    gitlab_token: str = ""
    bot_username: str = "real-agent"
    bot_user_id: int | None = None
    allowed_projects: tuple[str, ...] = ()
    # Who may open an assignment. Empty by default: nobody. GitLab user ids are
    # the only stable identifier here; usernames can be renamed.
    allowed_author_ids: frozenset[int] = field(default_factory=frozenset)
    db_path: str = "/srv/real-agent/db/agent.sqlite3"
    listen_host: str = "127.0.0.1"
    listen_port: int = 18080
    allowed_sources: tuple[str, ...] = DEFAULT_ALLOWED_SOURCES
    allow_any_source: bool = False
    max_attempts: int = 3
    poll_interval: float = 1.0
    http_timeout: float = 30.0
    max_body_bytes: int = 1_000_000
    dry_run: bool = False
    executor_name: str = "mock"
    worker_config: str = ""
    worker_settings: dict | None = field(default=None, repr=False, compare=False)
    broker_socket: str = "/run/real-agent-broker/broker.sock"
    broker_uid: int = 995
    # Workspaces are opt-in: an empty root means "no checkout management",
    # which is exactly the Stage 3 behaviour.
    workspace_root: str = ""
    repo_cache_root: str = ""
    git_remote_template: str = ""
    # Wall-clock budget handed to the executor for one task. The executor must
    # stop itself; the worker treats an overrun as a warning, not a failure,
    # because by then work has already been done.
    executor_timeout_seconds: float = 900.0
    log_level: str = "INFO"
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

        base_url = _get(env, "RA_GITLAB_BASE_URL", "https://gitlab.reallab.org.cn")
        if not base_url.startswith(("http://", "https://")):
            raise ConfigError("RA_GITLAB_BASE_URL must start with http:// or https://")

        bot_user_id_raw = _get(env, "RA_BOT_USER_ID")
        bot_user_id = int(bot_user_id_raw) if bot_user_id_raw else None

        sources_raw = _get(env, "RA_ALLOWED_SOURCES")
        allow_any = sources_raw == "*"
        if allow_any:
            sources: tuple[str, ...] = ()
        elif sources_raw:
            sources = _get_tuple(env, "RA_ALLOWED_SOURCES")
        else:
            sources = DEFAULT_ALLOWED_SOURCES

        executor_name = _get(env, "RA_EXECUTOR", "mock")
        cfg = cls(
            webhook_secret=secret,
            gitlab_base_url=base_url.rstrip("/"),
            gitlab_token=_get(env, "RA_GITLAB_TOKEN"),
            bot_username=_get(env, "RA_BOT_USERNAME", "real-agent"),
            bot_user_id=bot_user_id,
            allowed_projects=_get_tuple(env, "RA_ALLOWED_PROJECTS"),
            allowed_author_ids=_get_int_set(env, "RA_ALLOWED_AUTHOR_IDS"),
            db_path=_get(env, "RA_DB_PATH", "/srv/real-agent/db/agent.sqlite3"),
            listen_host=_get(env, "RA_LISTEN_HOST", "127.0.0.1"),
            listen_port=_get_int(env, "RA_LISTEN_PORT", 18080),
            allowed_sources=sources,
            allow_any_source=allow_any,
            max_attempts=_get_int(env, "RA_MAX_ATTEMPTS", 3),
            poll_interval=float(_get(env, "RA_POLL_INTERVAL") or 1.0),
            http_timeout=float(_get(env, "RA_HTTP_TIMEOUT") or 30.0),
            max_body_bytes=_get_int(env, "RA_MAX_BODY_BYTES", 1_000_000),
            dry_run=_get_bool(env, "RA_DRY_RUN", False),
            executor_name=executor_name,
            worker_config=_get(env, "RA_WORKER_CONFIG", ""),
            broker_socket=_get(env, "RA_BROKER_SOCKET", "/run/real-agent-broker/broker.sock"),
            broker_uid=_get_int(env, "RA_BROKER_UID", 995),
            workspace_root=_get(env, "RA_WORKSPACE_ROOT"),
            repo_cache_root=_get(env, "RA_REPO_CACHE_ROOT"),
            git_remote_template=_get(env, "RA_GIT_REMOTE_TEMPLATE"),
            executor_timeout_seconds=float(_get(env, "RA_EXECUTOR_TIMEOUT") or (0 if executor_name == "worker" else 900)),
            log_level=_get(env, "RA_LOG_LEVEL", "INFO").upper(),
        )
        if cfg.executor_name == "worker":
            from .control_worker import read_settings
            settings = read_settings(cfg.worker_config)
            mapped = settings["projects"]
            # A previously configured ingress allow-list can only narrow access.
            allowed = tuple(pid for pid, item in mapped.items()
                            if not cfg.allowed_projects or pid in cfg.allowed_projects
                            or item["path"] in cfg.allowed_projects)
            cfg = replace(cfg, worker_settings=settings, allowed_projects=allowed)
        return cfg.compile_networks()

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
        if self.worker_settings is None:
            return True
        project = self.worker_settings["projects"].get(str(project_id), {})
        if project.get("allow_developer_members") and noteable_type != "MergeRequest":
            return False
        scope = project.get("merge_requests")
        return scope is None or noteable_type == "MergeRequest" and iid in scope

    def developer_members(self, project_id: int) -> bool:
        projects = self.worker_settings["projects"] if self.worker_settings else {}
        return projects.get(str(project_id), {}).get("allow_developer_members", False)

    def author_allowed(self, author_id: int) -> bool:
        """Default deny: only explicitly listed GitLab user ids may assign work."""
        return author_id in self.allowed_author_ids
    def projects_for_log(self) -> Iterable[str]:
        return self.allowed_projects
