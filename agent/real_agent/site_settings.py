"""Read the site profile and expose the values used by release templates."""
import ipaddress
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tarfile
import tomllib
from urllib.parse import urlsplit

DEFAULT_PROFILE = Path("/etc/real-agent-platform/deployment.toml")
GITLAB_MCP_CREDENTIAL = Path("credentials/gitlab-mcp-token")
GITLAB_MCP_DRY_RUN_CREDENTIAL = Path("credentials/gitlab-mcp-dry-run-token")


def default_profile():
    package = Path(__file__).resolve().parent
    release = package.parent
    if (release / "RELEASE_COMMIT").is_file():
        return release / "deployment.toml"
    if package.name == "real_agent" and release.name == "agent" and (release / "deploy").is_dir():
        return release.parent / "deployment.toml"
    return DEFAULT_PROFILE


PROFILE = Path(os.environ.get("RA_SITE_PROFILE") or default_profile())
MARKER = re.compile(r"@([A-Z][A-Z0-9_]+)@")
PATH_KEYS = (
    "config_dir", "control_home", "worker_home", "runtime_home", "release_home",
    "runtime_run", "launcher_socket", "gitlab_socket", "gitlab_ca",
    "gitlab_header", "legacy_control_home",
)
BACKEND_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
SITE_HOSTNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")
CREDENTIAL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
CREDENTIAL_NAME_MAX_BYTES = 255
DECISION_CREDENTIAL_ID = "task-decision-key"
OPENCODE_EFFORTS = {
    "openai-compatible": ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
    "openai": ("none", "minimal", "low", "medium", "high", "xhigh"),
    "anthropic": ("low", "medium", "high", "max"),
}
OPENCODE_MODEL_FIELDS = ("endpoint", "model", "context_tokens", "output_tokens")
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODEL_OPTIONS = ("credential", "effort", "allowed_efforts", "vendor")
OPENCODE_OPTIONS = (*MODEL_OPTIONS, "provider")
CLAUDE_MODEL_FIELDS = ("endpoint", "model", "output_tokens")
VENDOR_NAME = re.compile(r"[a-zA-Z0-9\u3400-\u9fff][a-zA-Z0-9_. \u3400-\u9fff-]{0,63}")


def check_keys(section, data, required, optional=()):
    if not isinstance(data, dict) or not set(required) <= data.keys() <= set(required) | set(optional):
        raise ValueError(f"invalid fields in {section}")


def check_profile_path(path):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("deployment profile path must be canonical")
    for part in (path, *path.parents):
        info = part.lstat()
        if part.is_symlink() or info.st_uid or info.st_mode & 0o022:
            raise ValueError("deployment profile must have root-controlled ancestry")
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("expected a regular deployment profile")


def agent_profile_path(hostname):
    if not SITE_HOSTNAME.fullmatch(hostname):
        raise ValueError("invalid deployment hostname")
    return Path("deploy", "sites", hostname, "agent.toml")


def archived_agent_profile(archive, hostname):
    name = str(Path("agent") / agent_profile_path(hostname))
    with tarfile.open(archive, "r:") as artifact:
        try:
            member = artifact.getmember(name)
        except KeyError:
            return None
        if not member.isfile():
            raise ValueError("managed agent profile must be a regular archive file")
        with artifact.extractfile(member) as stream:
            return stream.read()


def read_profile(path=PROFILE, *, trusted=False, archive=None):
    path = Path(path)
    if trusted:
        check_profile_path(path)
    with path.open("rb") as source:
        site = tomllib.load(source)
    payload = None
    if "managed_agent" in site:
        if site["managed_agent"] is not True or archive is not None:
            raise ValueError("managed_agent belongs to a staged deployment snapshot")
        agent_path = path.parent / agent_profile_path(site["hostname"])
        if trusted:
            check_profile_path(agent_path)
        payload = agent_path.read_bytes()
    elif archive is not None:
        payload = archived_agent_profile(archive, site["hostname"])
    if payload is not None:
        managed = tomllib.loads(payload.decode("utf-8"))
        check_keys("managed agent profile", managed, ("agent",))
        site.update(managed_agent=True, agent=managed["agent"])
    origin = site["control_url"].rstrip("/")
    parsed = urlsplit(origin)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.path or parsed.query or parsed.fragment or parsed.port == 0):
        raise ValueError("control_url must be an HTTP(S) origin")
    if any(c.isspace() for c in origin):
        raise ValueError("control_url must not contain whitespace")
    if "health_url" in site or "webhook_url" in site:
        raise ValueError("configure control_url once for both Control endpoints")
    return {**site, "health_url": origin + "/healthz", "webhook_url": origin + "/webhook/gitlab"}


def values(site, path=PROFILE, commit=None):
    path = Path(path).absolute()
    check_keys("deployment profile", site, (
        "hostname", "control_url", "listen_host", "accounts", "paths", "gitlab",
        "control", "compute", "agent", "resources", "mock",
    ), ("health_url", "webhook_url", "managed_agent"))
    mock = site["mock"]
    check_keys("mock", mock, ("listen_host", "listen_port", "max_attempts", "executor_timeout_seconds"))
    if not isinstance(mock["listen_host"], str):
        raise ValueError("mock.listen_host must be an IPv4 address")
    ipaddress.IPv4Address(mock["listen_host"])
    if type(mock["listen_port"]) is not int or not 0 < mock["listen_port"] <= 65535:
        raise ValueError("invalid mock Control port")
    if any(type(mock[key]) is not int or mock[key] <= 0 for key in ("max_attempts", "executor_timeout_seconds")):
        raise ValueError("mock Control attempts and executor timeout must be positive integers")
    accounts, paths, gitlab = (site[key] for key in ("accounts", "paths", "gitlab"))
    result = {"PROFILE": str(path), "SITE_HOSTNAME": site["hostname"]}
    if not SITE_HOSTNAME.fullmatch(site["hostname"]):
        raise ValueError("invalid deployment hostname")
    check_keys("accounts", accounts, ("control", "worker", "runtime", "rpc", "workspace"))
    for role in ("control", "worker", "runtime"):
        account = accounts[role]
        check_keys(role, account, ("user", "group", "uid", "gid"))
        for key in ("user", "group"):
            value = account[key]
            if not re.fullmatch(r"[a-z_][a-z0-9_-]*", value):
                raise ValueError(f"invalid {role} {key}")
            result[f"{role.upper()}_{key.upper()}"] = value
        for key in ("uid", "gid"):
            value = account[key]
            if type(value) is not int or not 0 < value < 2**31:
                raise ValueError(f"invalid {role} {key}")
            result[f"{role.upper()}_{key.upper()}"] = str(value)
    for key in ("UID", "GID"):
        if len({result[f"{role}_{key}"] for role in ("CONTROL", "WORKER", "RUNTIME")}) != 3:
            raise ValueError(f"service {key}s must be distinct")
    for kind in ("rpc", "workspace"):
        item = accounts[kind]
        check_keys(kind, item, ("group", "gid"))
        if not re.fullmatch(r"[a-z_][a-z0-9_-]*", item["group"]):
            raise ValueError(f"invalid {kind} group")
        if type(item["gid"]) is not int or not 0 < item["gid"] < 2**31:
            raise ValueError(f"invalid {kind} gid")
        result[f"{kind.upper()}_GROUP"] = item["group"]
        result[f"{kind.upper()}_GID"] = str(item["gid"])
    check_keys("paths", paths, PATH_KEYS, ("docker_socket",))
    for key in paths:
        value = paths[key]
        if not re.fullmatch(r"(?:/[A-Za-z0-9_.-]+)+", value) or {"..", "."}.intersection(value.split("/")):
            raise ValueError(f"invalid absolute path: {key}")
        result[key.upper()] = value
    result.setdefault("DOCKER_SOCKET", f"/run/user/{result['RUNTIME_UID']}/docker.sock")
    result["LEGACY_MOCK_DB"] = str(Path(result["LEGACY_CONTROL_HOME"]) / "db/agent.sqlite3")
    gids = [value for key, value in result.items() if key.endswith("_GID")]
    if len(gids) != len(set(gids)):
        raise ValueError("service and shared group IDs must be distinct")
    homes = [Path(result[key]) for key in ("CONTROL_HOME", "WORKER_HOME", "RUNTIME_HOME", "RELEASE_HOME")]
    if any(left == right or left in right.parents or right in left.parents
           for index, left in enumerate(homes) for right in homes[index + 1:]):
        raise ValueError("service and release directories must be separate")
    # ProtectHome hides these host paths from the services. The Docker socket
    # has a dedicated bind mount and may legitimately live under /run/user.
    protected = (Path("/home"), Path("/root"), Path("/run/user"))
    for key in ("CONFIG_DIR", "CONTROL_HOME", "WORKER_HOME", "RUNTIME_HOME", "RELEASE_HOME",
                "GITLAB_CA", "GITLAB_HEADER", "GITLAB_SOCKET", "LAUNCHER_SOCKET"):
        if any(Path(result[key]).is_relative_to(base) for base in protected):
            raise ValueError(f"{key} is hidden by systemd ProtectHome")
    if len({account["user"] for account in (accounts["control"], accounts["worker"], accounts["runtime"])}) != 3:
        raise ValueError("service usernames must be distinct")
    if len({accounts[role]["group"] for role in ("control", "worker", "runtime", "workspace", "rpc")}) != 5:
        raise ValueError("service and shared group names must be distinct")
    if Path(result["RUNTIME_RUN"]).parent != Path("/run"):
        raise ValueError("runtime_run must name a directory directly under /run")
    for key, value in {
        "RUNTIME_DIRECTORY": Path(result["RUNTIME_RUN"]).name,
        "CONTROL_STATE": Path(result["CONTROL_HOME"]) / "state",
        "CONTROL_TASK_ROOT": Path(result["CONTROL_HOME"]) / "state/tasks",
        "WORKER_WORKSPACES": Path(result["WORKER_HOME"]) / "workspaces",
        "RUNTIME_STATE": Path(result["RUNTIME_HOME"]) / "runtime-state",
        "RUNTIME_RESULTS": Path(result["RUNTIME_HOME"]) / "results",
        "RUNTIME_ENVIRONMENTS": Path(result["RUNTIME_HOME"]) / "environments",
        "RUNTIME_SOCKET": Path(result["RUNTIME_RUN"]) / "runtime.sock",
        "RELEASES": Path(result["RELEASE_HOME"]) / "releases",
        "WORKER_REPOS": Path(result["WORKER_HOME"]) / "cache/repos",
        "DEPENDENCIES": Path(result["RELEASE_HOME"]) / "dependencies",
        "RETENTION_SOCKET": Path(result["CONTROL_HOME"]) / "state/tasks/retention.sock",
    }.items():
        result[key] = str(value)
    check_keys("gitlab", gitlab, ("url", "proxy_ip", "allowed_sources", "bot_username",
                              "git_author_name", "git_author_email"),
               ("bot_user_id", "mcp_enabled", "mcp_dry_run_enabled"))
    url = gitlab["url"].rstrip("/")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.port == 0 or parsed.path or parsed.query or parsed.fragment or not re.fullmatch(r"https://[A-Za-z0-9.:-]+", url)):
        raise ValueError("GitLab URL must be an HTTPS origin")
    ip = ipaddress.IPv4Address(gitlab["proxy_ip"])
    sources = gitlab["allowed_sources"]
    if not isinstance(sources, list) or not sources or not all(isinstance(net, str) for net in sources):
        raise ValueError("configure the allowed GitLab webhook sources")
    author = gitlab["git_author_name"]
    email = gitlab["git_author_email"]
    if (not author.strip() or author != author.strip() or not author.isprintable()
            or "<" in author or ">" in author or not re.fullmatch(r"[^@<>\s]+@[^@<>\s]+", email)):
        raise ValueError("invalid public Git author name or email")
    username = gitlab["bot_username"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", username):
        raise ValueError("invalid GitLab bot username")
    if "bot_user_id" in gitlab and (type(gitlab["bot_user_id"]) is not int or gitlab["bot_user_id"] <= 0):
        raise ValueError("gitlab.bot_user_id must be a positive integer")
    result["GITLAB_BOT_USERNAME"] = username
    result["GITLAB_URL"] = url
    mcp_enabled = gitlab.get("mcp_enabled", False)
    if type(mcp_enabled) is not bool:
        raise ValueError("gitlab.mcp_enabled must be a boolean")
    dry_run_mcp = gitlab.get("mcp_dry_run_enabled", False)
    if type(dry_run_mcp) is not bool or (dry_run_mcp and not mcp_enabled):
        raise ValueError("gitlab.mcp_dry_run_enabled requires MCP to be enabled")
    result["GITLAB_MCP_UNIT"] = ""
    result["GITLAB_MCP_DRY_RUN_UNIT"] = ""
    result["GITLAB_MCP_REPLY_SOCKET"] = result["LAUNCHER_SOCKET"] + ".reply"
    result["GITLAB_MCP_REPLY_DEPENDENCY"] = ""
    if mcp_enabled:
        token = Path(result["CONFIG_DIR"]) / GITLAB_MCP_CREDENTIAL
        result["GITLAB_MCP_UNIT"] = f"LoadCredential=gitlab-mcp-token:{token}"
        result["GITLAB_MCP_REPLY_DEPENDENCY"] = (
            "Requires=real-agent-worker-reply.socket\nAfter=real-agent-worker-reply.socket"
        )
    if dry_run_mcp:
        token = Path(result["CONFIG_DIR"]) / GITLAB_MCP_DRY_RUN_CREDENTIAL
        result["GITLAB_MCP_DRY_RUN_UNIT"] = f"LoadCredential=gitlab-mcp-dry-run-token:{token}"
    result["GITLAB_UPSTREAM"] = f"{ip}:{parsed.port or 443}"
    result["GITLAB_NETWORK"] = f"{ip}/32"
    result["ALLOWED_SOURCES"] = ",".join(str(ipaddress.ip_network(net)) for net in sources)
    compute = site["compute"]
    check_keys("compute", compute, ("image",), ("allowed_images",))
    image = compute["image"]
    additional_images = compute.get("allowed_images", [])
    if not isinstance(additional_images, list):
        raise ValueError("allowed_images must be a list")
    for ref in [image, *additional_images]:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9./:_-]+@sha256:[0-9a-f]{64}", ref):
            raise ValueError("compute image must be pinned by digest")
    validate_control(site["control"])
    result["GITLAB_HTTP_TIMEOUT"] = str(site["control"]["http_timeout_seconds"])
    result["GITLAB_MCP_REPLY_TIMEOUT"] = str(4 * site["control"]["http_timeout_seconds"] + 15)
    validate_agent(site["agent"])
    credentials = Path(result["CONFIG_DIR"]) / "credentials"
    model_credentials = model_credential_names(site["agent"])
    result["MODEL_CREDENTIAL"] = str(credentials / model_credentials["model-api-key"])
    _, decision_file = decision_connection(site["agent"])
    result["DECISION_CREDENTIAL"] = str(credentials / decision_file)
    result["MODEL_CREDENTIAL_UNITS"] = "\n".join(
        f"LoadCredential={alias}:{credentials / filename}"
        for alias, filename in model_credentials.items() if alias != "model-api-key"
    )
    result["CLAUDE_BINARY"] = site["agent"].get("claude_code", {}).get("binary", "")
    result["RETENTION_CALENDAR"] = site["control"]["retention_calendar"]
    budgets = resource_values(site["resources"])
    if result.keys() & budgets.keys():
        raise ValueError("resource marker conflicts with a site setting")
    result.update(budgets)
    result["IMAGE"] = image
    origin = site["control_url"].rstrip("/")
    result["HEALTH_URL"] = origin + "/healthz"
    result["WEBHOOK_URL"] = origin + "/webhook/gitlab"
    result["LISTEN_HOST"] = str(ipaddress.ip_address(site["listen_host"]))
    port = urlsplit(site["control_url"]).port
    result["LISTEN_PORT"] = str(port or (443 if site["control_url"].startswith("https:") else 80))
    if commit is not None:
        if not re.fullmatch(r"[a-f0-9]{40}", commit):
            raise ValueError("expected full release commit")
        release = Path(result["RELEASES"]) / commit
        result["RELEASE"] = str(release)
        result["ACTIVE_PROFILE"] = str(release / "deployment.toml")
    return result


def validate_control(control):
    positive = ("max_attempts", "http_timeout_seconds", "max_body_bytes", "service_log_days")
    check_keys("control", control, (*positive, "poll_seconds", "dry_run", "allowed_author_ids",
                                   "allowed_projects", "log_level", "retention_calendar"))
    for key in positive:
        if type(control[key]) is not int or control[key] < 1:
            raise ValueError(f"control.{key} must be a positive integer")
    if type(control["poll_seconds"]) not in (int, float) or not 0 < control["poll_seconds"] < float("inf"):
        raise ValueError("invalid Control polling interval")
    if type(control["dry_run"]) is not bool or control["log_level"] not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ValueError("invalid Control execution or logging mode")
    ids, projects = control["allowed_author_ids"], control["allowed_projects"]
    if not isinstance(ids, list) or any(type(i) is not int or i <= 0 for i in ids):
        raise ValueError("invalid Control author IDs")
    if not isinstance(projects, list) or any(not isinstance(p, str) or not p.strip() for p in projects):
        raise ValueError("invalid Control project names or IDs")
    if not re.fullmatch(r"[a-zA-Z0-9*:.,/ ~+_-]+", control["retention_calendar"]):
        raise ValueError("invalid retention calendar")


def credential_binding(kind):
    return ("model-api-key", "opencode-") if kind == "opencode" else ("claude-api-key", "claude-profile-")


def decision_connection(agent):
    """Use one site-selected decision model regardless of the task's chosen CLI."""
    config = agent.get("jev")
    if config is not None and config.get("enabled", True):
        return ({"endpoint": config["endpoint"], "model": config["model"], "protocol": "jev",
                 "credential_id": DECISION_CREDENTIAL_ID}, config["credential"])
    config = agent["opencode"]
    name = config.get("auto_selector_profile", "default")
    model = model_profiles(agent, "opencode", 0)[name]
    filename = model_credential_names(agent)[model.get("credential_id", "model-api-key")]
    return ({"endpoint": model["endpoint"], "model": model["model"],
             "protocol": model.get("provider", "openai-compatible"), "credential_id": DECISION_CREDENTIAL_ID},
            filename)


def model_credential_names(agent):
    credentials = {}
    for kind in ("opencode", "claude_code"):
        if kind not in agent:
            continue
        config = agent[kind]
        alias, prefix = credential_binding(kind)
        base = config.get("credential", alias)
        credentials[alias] = base
        for profile in config.get("profiles", {}).values():
            filename = profile.get("credential", base)
            if filename != base:
                credentials[prefix + filename] = filename
    return credentials


def model_profiles(agent, kind, timeout):
    config = agent[kind]
    fields = (*OPENCODE_MODEL_FIELDS, "provider") if kind == "opencode" else CLAUDE_MODEL_FIELDS
    base = {key: config[key] for key in (*fields, "effort", "allowed_efforts", "vendor") if key in config}
    alias, prefix = credential_binding(kind)
    credential = config.get("credential", alias)
    result = {"default": {**base, "timeout": timeout}}
    for name, overrides in config.get("profiles", {}).items():
        model = {**{key: value for key, value in base.items() if key not in ("effort", "allowed_efforts")}, **overrides,
                 "profile": name, "timeout": timeout}
        # An endpoint override may switch vendors; never infer a vendor from its URL.
        if "endpoint" in overrides and overrides["endpoint"] != base["endpoint"] and "vendor" not in overrides:
            model.pop("vendor", None)
        filename = model.pop("credential", credential)
        if filename != credential:
            model["credential_id"] = prefix + filename
        result[name] = model
    return result


def public_model_name(value):
    """Expose registered model IDs, including vendor/model:variant, without exposing URLs or userinfo."""
    if not isinstance(value, str):
        return None
    name, colon, variant = value.partition(":")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", name):
        return None
    if colon and ("/" not in name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", variant)):
        return None
    return value


def automatic_profile(name, profiles):
    # Lowercase "auto" was a valid connection name before automatic routing existed.
    return name == "Auto" or (name == "auto" and name not in profiles)


def opencode_profiles(agent, timeout):
    return model_profiles(agent, "opencode", timeout)


def validate_model_connection(config, backend):
    if "vendor" in config and (not isinstance(config["vendor"], str) or not VENDOR_NAME.fullmatch(config["vendor"])
                               or config["vendor"] != config["vendor"].strip()):
        raise ValueError("invalid public model vendor name")
    endpoint, model = config["endpoint"], config["model"]
    if any(not isinstance(value, str) or not value or any(char.isspace() for char in value)
           for value in (endpoint, model)):
        raise ValueError(f"invalid {backend} endpoint or model")
    try:
        url = urlsplit(endpoint)
        valid = (url.scheme == "https" and url.hostname and url.username is None
                 and url.port != 0 and not url.query and not url.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f"invalid {backend} endpoint or model")
    if "credential" in config:
        credential = config["credential"]
        if not isinstance(credential, str) or not CREDENTIAL_NAME.fullmatch(credential):
            raise ValueError(f"invalid {backend} credential filename")


def validate_efforts(model, supported):
    allowed = model.get("allowed_efforts", supported)
    if ("allowed_efforts" in model and not isinstance(allowed, list)
            or any(e not in supported for e in allowed) or len(set(allowed)) != len(allowed)
            or "effort" in model and model["effort"] not in allowed):
        raise ValueError("unsupported model reasoning effort")


def validate_opencode_model(provider):
    validate_model_connection(provider, "OpenCode")
    if (any(type(provider[key]) is not int for key in ("output_tokens", "context_tokens"))
            or not 0 < provider["output_tokens"] <= provider["context_tokens"]):
        raise ValueError("invalid OpenCode model token limits")
    driver = provider.get("provider", "openai-compatible")
    if not isinstance(driver, str) or driver not in OPENCODE_EFFORTS:
        raise ValueError("unsupported OpenCode provider")
    validate_efforts(provider, OPENCODE_EFFORTS[driver])


def validate_claude_model(model):
    validate_model_connection(model, "Claude Code")
    if type(model["output_tokens"]) is not int or model["output_tokens"] <= 0:
        raise ValueError("invalid Claude Code output token limit")
    validate_efforts(model, CLAUDE_EFFORTS)


def validate_profiles(kind, config, fields, options, validate):
    validate(config)
    profiles = config.get("profiles", {})
    if not isinstance(profiles, dict):
        raise ValueError(f"agent.{kind}.profiles must be a table")
    for name, overrides in profiles.items():
        if name == "default" or not BACKEND_NAME.fullmatch(name):
            raise ValueError(f"invalid {kind} profile name")
        check_keys(f"agent.{kind}.profiles.{name}", overrides, (), (*fields, *options))
        validate({**{key: value for key, value in config.items() if key not in ("effort", "allowed_efforts")}, **overrides})
    if config.get("default_profile", "default") not in ("default", *profiles):
        raise ValueError(f"unknown {kind} default_profile")


def validate_agent(agent):
    check_keys("agent", agent, ("backend", "opencode"), ("claude_code", "jev"))
    if "jev" in agent:
        jev = agent["jev"]
        check_keys("agent.jev", jev, ("endpoint", "model", "credential"), ("enabled",))
        if type(jev.get("enabled", True)) is not bool:
            raise ValueError("agent.jev.enabled must be a boolean")
        validate_model_connection(jev, "Jev")
    if not BACKEND_NAME.fullmatch(agent["backend"]):
        raise ValueError("invalid default backend name")
    config = agent["opencode"]
    check_keys("agent.opencode", config, OPENCODE_MODEL_FIELDS,
               (*OPENCODE_OPTIONS, "profiles", "default_profile", "auto_selector_profile"))
    validate_profiles("opencode", config, OPENCODE_MODEL_FIELDS, OPENCODE_OPTIONS, validate_opencode_model)
    if config.get("auto_selector_profile", "default") not in ("default", *config.get("profiles", {})):
        raise ValueError("unknown OpenCode auto_selector_profile")
    if "claude_code" in agent:
        claude = agent["claude_code"]
        check_keys("agent.claude_code", claude, ("binary", *CLAUDE_MODEL_FIELDS), (*MODEL_OPTIONS, "profiles", "default_profile"))
        binary = claude["binary"]
        if (not isinstance(binary, str) or not re.fullmatch(r"(?:/[A-Za-z0-9_.-]+)+", binary)
                or {".", ".."}.intersection(binary.split("/"))):
            raise ValueError("invalid Claude Code binary path")
        validate_profiles("claude_code", claude, CLAUDE_MODEL_FIELDS, MODEL_OPTIONS, validate_claude_model)
    if any(max(len(name), len(filename)) > CREDENTIAL_NAME_MAX_BYTES
           for name, filename in model_credential_names(agent).items()):
        raise ValueError("model credential filename or identifier is too long")


# Resource names carry their unit through validation, Docker, and systemd.
COMPUTE_MINIMUMS = {"cpus": 1, "memory_mib": 256, "pids": 16}

RESOURCE_FIELDS = {
    "compute": ("cpus", "memory_mib", "pids", "max_environments", "max_lease_seconds",
                "default_threads", "log_mib", "idle_seconds"),
    "git": ("cache_command_seconds", "workspace_command_seconds"),
    "storage": ("task_start_reserve_mib", "min_free_mib", "task_mib", "cache_mib", "total_mib", "max_entries"),
    "worker_policy": ("max_workers", "executor_timeout_seconds", "provider_timeout_seconds"),
    "control": ("cpu_percent", "memory_mib", "tasks"),
    "runtime": ("cpu_percent", "memory_mib", "tasks", "rpc_timeout_seconds", "max_connections"),
    "worker": ("cpu_percent", "memory_mib", "tasks", "tmp_mib", "swap_mib", "file_mib", "run_seconds",
               "stop_seconds", "retained_log_mib"),
    "workers_slice": ("cpu_percent", "memory_mib", "tasks", "swap_mib"),
    "launcher": ("cpu_percent", "memory_mib", "tasks", "run_seconds", "max_connections"),
    "services": ("restart_seconds", "stop_seconds", "start_limit_seconds", "start_limit_burst"),
}


def resource_values(resources):
    check_keys("resources", resources, RESOURCE_FIELDS)
    allow_zero = {
        ("compute", "max_lease_seconds"), ("worker", "run_seconds"), ("worker", "file_mib"),
        ("worker", "swap_mib"), ("workers_slice", "swap_mib"),
        ("worker_policy", "executor_timeout_seconds"),
        ("worker_policy", "provider_timeout_seconds"), ("storage", "task_mib"),
        ("storage", "cache_mib"), ("storage", "total_mib"), ("storage", "max_entries"),
        ("storage", "task_start_reserve_mib"),
    }
    result = {}
    for section, fields in RESOURCE_FIELDS.items():
        row = resources[section]
        if section == "worker_policy" and "provider_max_calls" in row:
            row = dict(row)
            old_limit = row.pop("provider_max_calls")
            if type(old_limit) is not int or old_limit != 0:
                raise ValueError("provider_max_calls was removed; remove the previous call cap before upgrading")
        check_keys(f"resources.{section}", row, fields)
        for field in fields:
            value = row[field]
            minimum = 0 if (section, field) in allow_zero else 1
            if section == "compute":
                minimum = COMPUTE_MINIMUMS.get(field, minimum)
            if section == "runtime" and field == "max_connections":
                minimum = 2  # A synchronous job needs a separate status/cancel connection.
            if type(value) is not int or value < minimum:
                raise ValueError(f"resources.{section}.{field} must be an integer >= {minimum}")
            if section == "worker" and field == "run_seconds" and value == 0:
                value = "infinity"
            if section == "worker" and field == "file_mib":
                value = f"{value}M" if value else "infinity"
            result[f"RESOURCE_{section}_{field}".upper()] = str(value)
    return result


def render(source, mapping):
    return MARKER.sub(lambda match: mapping[match[1]], source)


def main():
    path, operation, *args = sys.argv[1:]
    path = path or PROFILE
    archive = args.pop() if operation == "shell" and len(args) == 1 else None
    site = read_profile(path, trusted=os.geteuid() == 0 and operation != "check", archive=archive)
    if operation == "check" and not args:
        values(site, path)
    elif operation == "get" and len(args) == 1:
        print(values(site, path)[args[0]])
    elif operation == "shell" and not args:
        for key, value in values(site, path).items():
            print(f"{key}={shlex.quote(value)}")
    elif operation == "render" and len(args) == 2:
        commit, source = args
        print(render(Path(source).read_text(), values(site, path, commit)), end="")
    else:
        raise ValueError("expected check, get KEY, shell [ARCHIVE], or render COMMIT TEMPLATE")


if __name__ == "__main__":
    try:
        main()
    except (KeyError, TypeError, ValueError, OSError, tarfile.TarError) as error:
        sys.exit(f"Invalid site configuration: {error}")
