"""In-process Control integration for an isolated system Worker."""
import hashlib
import json
import math
from pathlib import Path
import re
import stat

from .broker import BrokerExecutor, TaskManager, trusted_path
from .config import ConfigError
from .dependencies import DependencyCache, check_package_sources, check_remotes
from .executor import MockExecutor
from .gitlab import GitLabAssignmentDenied, GitLabClient
from .local_docker import ComputeLimits, STANDARD_IMAGE
from .opencode import OPENCODE_SHA256, worker_provider
from .retention import Retention
from .deployment import RUNTIME_SOCKET, WORKER_WORKSPACES, worker_uid
from .runtime_socket import RuntimeClient
from .source_limits import check_source_profile
from .worker_execution import SystemWorker, WorkerExecutor


# Both Control and the immutable Worker root are installed from one release.
WORKER_ROOT = Path(__file__).resolve().parents[1] / "worker-root"
COMPUTE_FIELDS = ("cpus", "memory_mib", "pids")


def compute_overrides(compute):
    return {key: compute[key] for key in COMPUTE_FIELDS if key in compute}


def configured_provider(name, entry):
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name):
        raise ConfigError("invalid Worker backend name")
    if name == "opencode":
        guest = Path("opt/real-agent/opencode")
        digest = OPENCODE_SHA256
    elif entry.get("type") == "text-command":
        guest = Path("opt/real-agent/adapters") / name
        digest = entry.get("sha256")
    else:
        raise ConfigError("configured Worker backend has no installed adapter")
    binary = WORKER_ROOT / guest
    if Path(entry["binary"]) != binary:
        raise ConfigError("configured binary does not match the Worker release")
    try:
        trusted_path(binary)
    except FileNotFoundError:
        raise ConfigError("configured Worker binary is not installed") from None
    mode = binary.stat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o6000 or mode & 0o005 != 0o005:
        raise ConfigError("Worker binary must be a readable executable in the immutable RootFS")
    with binary.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise ConfigError("Worker binary digest mismatch")
    if name == "opencode":
        try:
            return worker_provider(entry["provider"])
        except (AttributeError, ValueError, TypeError, KeyError):
            raise ConfigError("invalid OpenCode provider settings") from None
    return None


class LocalTaskClient:
    def __init__(self, manager):
        self.manager = manager

    def call(self, operation, **parameters):
        if operation == "execute":
            return self.manager.execute(**parameters)
        if operation == "fence":
            return self.manager.fence(**parameters)
        raise ValueError("unsupported task manager operation")


class ControlWorkerExecutor(BrokerExecutor):
    use_store_lineage = True
    name = "worker"

    def __init__(self, manager, baseline_resolver=None):
        super().__init__(LocalTaskClient(manager), baseline_resolver, reply_footer=False)
        self.manager = manager

    def close(self):
        self.manager.close()

    def bind_task_store(self, store):
        self.manager.task_store = store

    def new_consumer(self):
        return ControlWorkerExecutor(self.manager, self.baseline_resolver)

    def task_budget(self, project):
        return self.manager.task_budget(project)

    def resolve_baseline(self, identity, context):
        project = self.manager.projects.get(str(identity.project_id), {})
        developer_members = project.get("allow_developer_members", False)
        gitlab = self.manager.gitlab
        deadline = context.deadline_monotonic
        if developer_members and (
            identity.noteable_type != "MergeRequest"
            or not gitlab.project_member_has_role(identity.project_id, context.task.author_id, deadline=deadline)
        ):
            raise GitLabAssignmentDenied("target project Developer access required")
        if self.baseline_resolver is not None:
            return super().resolve_baseline(identity, context)
        allow_forks = self.manager.projects[str(identity.project_id)].get("allow_forks", False)
        return gitlab.baseline(identity, allow_forks=allow_forks,
                               require_diff=True, use_target_mr_ref=True, deadline=deadline)


def read_settings(filename):
    try:
        path = Path(filename)
        if not path.is_absolute():
            raise ValueError
        trusted_path(path)
        settings = json.loads(path.read_text())
        if type(settings.get("max_workers", 1)) is not int or settings.get("max_workers", 1) < 1:
            raise ValueError
        ComputeLimits(**compute_overrides(settings.get("compute", {})))
        for pid, item in settings["projects"].items():
            if (not re.fullmatch(r"[1-9][0-9]{0,14}", pid)
                    or not isinstance(item["path"], str) or "/" not in item["path"]
                    or not isinstance(item["remote"], str) or not item["remote"]):
                raise ValueError
            check_source_profile(item.get("source_profile", "default"))
            if any(type(item.get(key, False)) is not bool for key in ("allow_forks", "allow_developer_members")):
                raise ValueError
            if "timeout_seconds" in item and (type(item["timeout_seconds"]) is not int or item["timeout_seconds"] < 0):
                raise ValueError
            ComputeLimits(**compute_overrides(item.get("compute", {})))
            if "package_sources" in item:
                check_package_sources(item["package_sources"])
            if "submodule_remotes" in item:
                check_remotes(item["submodule_remotes"], item["remote"])
                if item.get("source_profile") != "large-review":
                    raise ValueError("submodule checkout requires gitlink evidence")
            if "merge_requests" in item:
                scope = item["merge_requests"]
                if not isinstance(scope, list) or not scope or any(type(i) is not int or i <= 0 for i in scope):
                    raise ValueError
        return settings
    except (KeyError, ValueError, TypeError, OSError, AttributeError):
        raise ConfigError("invalid root-managed Worker settings or project mapping") from None


def build_worker_executor(config, *, check_only=False):
    try:
        settings = config.worker_settings or read_settings(config.worker_config)
        timeout = config.executor_timeout_seconds
        if not math.isfinite(timeout) or timeout < 0:
            raise ConfigError("RA_EXECUTOR_TIMEOUT must be finite and nonnegative")
        if timeout and any(not 0 < item.get("timeout_seconds", timeout) <= timeout
                           for item in settings["projects"].values()):
            raise ConfigError("project timeout_seconds requires a matching RA_EXECUTOR_TIMEOUT")
        release = WORKER_ROOT.parent
        marker = release / "RELEASE_COMMIT"
        trusted_path(marker)
        agent_commit = marker.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{40}", agent_commit) or agent_commit != release.name:
            raise ConfigError("Agent release directory and commit do not match")
        selected = settings["backend"]
        names = {selected, *(item.get("backend", selected) for item in settings["projects"].values())}
        registered = settings["backends"]
        if not names.issubset(registered):
            raise ConfigError("configured Worker backend is not registered")
        providers = {name: configured_provider(name, registered[name]) for name in names}
        if settings["worker"]["workspaces"] != WORKER_WORKSPACES:
            raise ValueError("Worker workspace root does not match the deployed layout")
        if settings["worker"]["uid"] != worker_uid():
            raise ValueError("Worker configuration does not match the Server 29 account")
        launcher = SystemWorker(**settings["worker"])
        runtime = RuntimeClient(RUNTIME_SOCKET, expected_uid=994)
        if check_only:
            return MockExecutor()  # --check only describes the config and exits
        client = GitLabClient(config.gitlab_base_url, config.gitlab_token, config.http_timeout)

        def factory(baseline, jobs):
            project = settings["projects"][str(baseline.mr.project_id)]
            backend = project.get("backend", selected)
            compute = {**settings.get("compute", {}), **project.get("compute", {})}
            dependencies = None
            if project.get("submodule_remotes") or project.get("package_sources"):
                dependencies = DependencyCache(baseline, baseline.mr.source_remote or project["remote"],
                                               project.get("submodule_remotes", {}),
                                               package_sources=project.get("package_sources", ()))
            return WorkerExecutor(baseline, runtime, jobs, launcher, providers[backend], default_adapter=backend,
                                  adapters=(backend,), compute_image=compute.get("image", STANDARD_IMAGE),
                                  compute_limits=compute_overrides(compute),
                                  dependencies=dependencies, temporary_only=True, repair_build=True, gitlab=client,
                                  model_limits=registered[backend].get("provider", {}).get("limits"),
                                  source_profile=project.get("source_profile", "default"))

        manager = TaskManager(settings["root"], settings["projects"], runtime, factory, worker_workspace=True,
                              agent_commit=agent_commit, max_workers=settings.get("max_workers", 1), launcher=launcher,
                              gitlab=client,
                              max_timeout=timeout)
        executor = ControlWorkerExecutor(manager)
        executor.retention = lambda store: Retention(store, manager, launcher, client, projects=config.allowed_projects)
        return executor
    except ConfigError:
        raise
    except Exception:
        raise ConfigError("Worker configuration or task recovery unconfirmed; inspect private operator records") from None
