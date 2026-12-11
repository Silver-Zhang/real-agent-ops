"""Control admission and construction of the trusted Worker executor."""
import hashlib
import json
import math
from pathlib import Path
import re
import stat
import threading

from .broker import TaskManager, decode_result, trusted_path
from .config import ConfigError, issue_tasks_enabled
from .dependencies import DependencyCache, check_package_sources, check_remotes
from .executor import (ExecutionResult, ExecutionStatus, ExecutorCanceled, ExecutorNeedsReview,
                       ExecutorPreflightError, MockExecutor)
from .gitlab import GitLabAssignmentDenied, GitLabClient, GitLabIssueAssignmentDenied, GitLabPreflightTransient, GitLabSourceAccessError
from .local_docker import ComputeLimits, STANDARD_IMAGE
from .site_settings import COMPUTE_MINIMUMS, automatic_profile, model_profiles, opencode_profiles
from .task_routing import TaskRouter, model_efforts
from .opencode import OPENCODE_SHA256
from .retention import Retention
from .deployment import SETTINGS, SITE, RUNTIME_UID, RUNTIME_SOCKET, WORKER_UID, WORKER_WORKSPACES, worker_uid
from .runtime_socket import RuntimeClient
from .source_limits import check_source_profile
from .worker_execution import SystemWorker, WorkerExecutor
from .workspace import MergeRequestBaseline, WorkspaceIdentity


# Both Control and the immutable Worker root are installed from one release.
WORKER_ROOT = Path(__file__).resolve().parents[1] / "worker-root"


def compute_overrides(compute):
    return {key: compute[key] for key in COMPUTE_MINIMUMS if key in compute}


def verify_backend(name, entry):
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name):
        raise ConfigError("invalid Worker backend name")
    if name == "opencode":
        guest = Path("opt/real-agent/opencode")
        digest = OPENCODE_SHA256
    elif name == "claude-code" and entry.get("type") == "claude-code":
        guest = Path("opt/real-agent/claude")
        digest = json.loads(Path(__file__).with_name("claude.lock.json").read_text())["binary_sha256"]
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


class ControlWorkerExecutor:
    name = "worker"

    def __init__(self, manager, baseline_resolver=None, *, projects=None, gitlab=None):
        self.manager = manager
        self.projects = manager.projects if projects is None else projects
        self.gitlab = manager.gitlab if gitlab is None else gitlab
        self.baseline_resolver = baseline_resolver
        self.active = None
        self.stopping = threading.Event()

    def close(self):
        self.manager.close()

    def bind_task_store(self, store):
        self.manager.task_store = store

    def new_consumer(self):
        return ControlWorkerExecutor(self.manager, self.baseline_resolver, projects=self.projects, gitlab=self.gitlab)

    def resolve_baseline(self, identity, context):
        project = self.projects.get(str(identity.project_id), {})
        developer_members = project.get("allow_developer_members", False)
        gitlab = self.gitlab
        deadline = context.deadline_monotonic
        if identity.noteable_type == "Issue" and not issue_tasks_enabled(project):
            raise GitLabIssueAssignmentDenied("issue tasks are outside the project scope")
        if identity.noteable_type == "Hub" and project.get("allow_hub_tasks") is not True:
            raise GitLabAssignmentDenied("Real Hub is outside the project scope")
        if (developer_members or identity.noteable_type == "Hub") and not gitlab.project_member_has_role(
            identity.project_id, context.task.author_id, deadline=deadline
        ):
            raise GitLabAssignmentDenied("target project Developer access required")
        if identity.noteable_type == "Issue":
            return None
        if identity.noteable_type == "Hub":
            try:
                journal = self.manager.status(context.task.note_id)
            except FileNotFoundError:
                pass
            else:
                pinned = (journal.get("request") or {}).get("baseline")
                if pinned and journal.get("issue_publication_plan"):
                    return MergeRequestBaseline(**pinned)
            return gitlab.project_baseline(identity, project["path"], deadline=deadline)
        if self.baseline_resolver is not None:
            return self.baseline_resolver(identity)
        allow_forks = project.get("allow_forks", False)
        return gitlab.baseline(identity, allow_forks=allow_forks,
                               require_diff=True, use_target_mr_ref=True, deadline=deadline)

    def execute(self, context):
        if self.stopping.is_set():
            raise ExecutorCanceled("control stopped before task admission")
        task = context.task
        identity = WorkspaceIdentity(task.project_id, task.noteable_type, task.noteable_iid)
        try:
            for delay in (.25, .5, None):
                try:
                    baseline = self.resolve_baseline(identity, context)
                    break
                except GitLabPreflightTransient:
                    remaining = context.remaining_seconds()
                    if remaining is not None and remaining <= (delay or 0):
                        raise TimeoutError from None
                    if delay is None:
                        raise
                    if self.stopping.wait(delay):
                        raise ExecutorCanceled("control stopped before task admission")
        except ExecutorCanceled:
            raise
        except TimeoutError:
            return ExecutionResult(status=ExecutionStatus.TIMED_OUT, error="task expired while waiting for GitLab baseline",
                                   metadata={"preflight_failure": "preflight_timeout"})
        except GitLabIssueAssignmentDenied:
            return ExecutionResult(status=ExecutionStatus.FAILED, error="Issue task outside project scope",
                                   metadata={"admission_reason": "issue_assignment_not_allowed"})
        except GitLabAssignmentDenied:
            return ExecutionResult(status=ExecutionStatus.FAILED, error="GitLab assignment access denied",
                                   metadata={"admission_reason": "developer_access_required"})
        except GitLabSourceAccessError as exc:
            return ExecutionResult(status=ExecutionStatus.FAILED, error="GitLab source access unavailable",
                                   metadata={"admission_reason": "source_access", "source_project_id": exc.project_id})
        except Exception:
            raise ExecutorPreflightError("trusted GitLab baseline unavailable or invalid") from None
        fields = ("note_id", "project_id", "project_path", "noteable_type", "noteable_iid", "discussion_id",
                  "author_id", "author_username", "body", "mode")
        remaining = context.remaining_seconds()
        if remaining == 0:
            return ExecutionResult(status=ExecutionStatus.TIMED_OUT, error="task expired before source preparation",
                                   metadata={"preflight_failure": "preflight_timeout"})
        budget = self.manager.task_budget(task.project_id)
        if remaining is not None:
            budget = min(remaining, budget) if budget else remaining
        request = {"version": 1, "task": {k: getattr(task, k) for k in fields},
                   "baseline": baseline.request_fields() if baseline is not None else None,
                   "timeout": budget,
                   "prior": {"discussion_notes": list(context.discussion_notes),
                             "workspace_note": context.workspace_predecessor}}
        self.active = task.note_id
        try:
            if self.stopping.is_set():
                self.manager.fence(note_id=task.note_id)
                raise ExecutorCanceled("control stopped before task admission")
            data = self.manager.execute(request)
            if data.get("pending"):
                raise ExecutorNeedsReview("task already running; inspect durable journal")
            result = decode_result(data)
            if result.metadata.get("review_required") or result.metadata.get("cleanup_blocked"):
                raise ExecutorNeedsReview("task evidence/cleanup requires operator review")
            if result.deliverable and not result.metadata.get("evidence_verified"):
                raise ExecutorNeedsReview("Worker success lacks verified frozen evidence")
            return result
        except (ExecutorNeedsReview, ExecutorCanceled):
            raise
        except Exception:
            raise ExecutorNeedsReview("task outcome unknown; inspect note journal before retry") from None
        finally:
            self.active = None

    def cancel(self):
        self.stopping.set()
        if self.active is not None:
            self.manager.fence(note_id=self.active)


def validate_project_compute(pid, compute, site):
    field = f"projects.{pid}.compute"
    if not isinstance(compute, dict):
        raise ConfigError(f"{field} must be an object")
    allowed = (*COMPUTE_MINIMUMS, "image")
    for key, value in compute.items():
        if key not in allowed:
            raise ConfigError(f"{field}: unknown field {key!r}; expected {', '.join(allowed)}")
        if key == "image":
            images = site["compute"]
            if value not in (images["image"], *images.get("allowed_images", [])):
                raise ConfigError(f"{field}.image must match a digest in compute.image or compute.allowed_images")
            continue
        maximum = site["resources"]["compute"][key]
        minimum = COMPUTE_MINIMUMS[key]
        if type(value) is not int:
            raise ConfigError(f"{field}.{key} must be an integer from {minimum} to {maximum}")
        if not minimum <= value <= maximum:
            raise ConfigError(f"{field}.{key} is {value}; expected {minimum} to {maximum} "
                              f"(site limit resources.compute.{key})")


def read_settings(filename, site=SITE):
    try:
        path = Path(filename)
        if not path.is_absolute():
            raise ValueError
        trusted_path(path)
        return parse_settings(path.read_bytes(), site)
    except (ValueError, TypeError, OSError):
        raise ConfigError("invalid root-managed Worker settings path") from None


def parse_settings(data, site):
    try:
        settings = json.loads(data)
        if type(settings.get("max_workers", 1)) is not int or settings.get("max_workers", 1) < 1:
            raise ValueError
        ComputeLimits(**compute_overrides(settings.get("compute", {})))
        agent = site["agent"]
        profiles = opencode_profiles(agent, site["resources"]["worker_policy"]["provider_timeout_seconds"])
        for pid, item in settings["projects"].items():
            if (not re.fullmatch(r"[1-9][0-9]{0,14}", pid)
                    or not isinstance(item["path"], str) or "/" not in item["path"]
                    or not isinstance(item["remote"], str) or not item["remote"]):
                raise ValueError
            check_source_profile(item.get("source_profile", "default"))
            backend = item.get("backend", agent["backend"])
            if "model_profile" in item or "reasoning_effort" in item:
                if backend == "opencode":
                    models = profiles
                    default_name = agent["opencode"].get("default_profile", "default")
                elif backend == "claude-code" and "claude_code" in agent:
                    models = model_profiles(agent, "claude_code", site["resources"]["worker_policy"]["provider_timeout_seconds"])
                    default_name = agent["claude_code"].get("default_profile", "default")
                else:
                    raise ConfigError(f"projects.{pid} requires a model-aware backend")
                selected = item.get("model_profile", default_name)
                if not automatic_profile(selected, models) and selected not in models:
                    raise ConfigError(f"projects.{pid}.model_profile must name a configured profile or auto")
                if "reasoning_effort" in item and item["reasoning_effort"] != "auto":
                    candidates = models.values() if automatic_profile(selected, models) else [models[selected]]
                    if not any(item["reasoning_effort"] in model_efforts(backend, m) for m in candidates):
                        raise ConfigError(f"projects.{pid}.reasoning_effort is unsupported")
            if any(type(item.get(key, False)) is not bool
                   for key in ("allow_forks", "allow_developer_members", "allow_issue_tasks", "allow_issue_development", "allow_hub_tasks")):
                raise ValueError
            if item.get("allow_issue_development") and not issue_tasks_enabled(item):
                raise ValueError
            fork = item.get("issue_fork_project_id")
            if fork is not None and (type(fork) is not int or fork <= 0 or fork == int(pid)):
                raise ValueError
            branches = item.get("issue_target_branches", [])
            if not isinstance(branches, list) or not all(isinstance(b, str) and b for b in branches):
                raise ValueError
            if "timeout_seconds" in item and (type(item["timeout_seconds"]) is not int or item["timeout_seconds"] < 0):
                raise ValueError
            validate_project_compute(pid, item.get("compute", {}), site)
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


def build_worker_executor(config, *, check_only=False, task_store=None):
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
        verified = {}
        for name, entry in registered.items():
            try:
                verify_backend(name, entry)
            except (ConfigError, KeyError, OSError, TypeError, ValueError):
                if name in names:
                    raise
                # A stale optional registration cannot receive tasks or disable an unrelated default.
                continue
            verified[name] = entry
        task_root = config.task_root
        if settings.get("root", task_root) != task_root:
            raise ConfigError("legacy Worker task root differs from the deployment profile")
        worker = settings.get("worker", {"workspaces": WORKER_WORKSPACES, "uid": WORKER_UID})
        if worker["workspaces"] != WORKER_WORKSPACES:
            raise ValueError("Worker workspace root does not match the deployed layout")
        if worker["uid"] != worker_uid():
            raise ValueError("Worker configuration does not match the configured account")
        launcher = SystemWorker(**worker)
        runtime = RuntimeClient(RUNTIME_SOCKET, expected_uid=RUNTIME_UID)
        if check_only:
            return MockExecutor()  # --check only describes the config and exits
        client = GitLabClient(config.gitlab_base_url, config.gitlab_token, config.http_timeout)

        resources = SITE["resources"]
        default_compute = compute_overrides(resources["compute"])

        def factory(baseline, jobs, route):
            project = {} if baseline is None else settings["projects"][str(baseline.mr.project_id)]
            backend = route.first["public"]["backend"]
            model = route.first["model"]
            compute = {**default_compute, **project.get("compute", {})}
            dependencies = None
            if project.get("submodule_remotes") or project.get("package_sources"):
                dependencies = DependencyCache(baseline, baseline.mr.source_remote or project["remote"],
                                               project.get("submodule_remotes", {}),
                                               package_sources=project.get("package_sources", ()))
            return WorkerExecutor(baseline, runtime, jobs, launcher, model,
                                  default_adapter=backend, route=route,
                                  adapters=(backend,), compute_image=compute.get("image", STANDARD_IMAGE),
                                  compute_limits=compute_overrides(compute),
                                  dependencies=dependencies, repair_build=True,
                                  source_profile=project.get("source_profile", "default"),
                                  progress_store=task_store, hub_gitlab=client)

        manager = TaskManager(task_root, settings["projects"], runtime, factory, worker_workspace=True,
                              agent_commit=agent_commit, max_workers=resources["worker_policy"]["max_workers"], launcher=launcher,
                              gitlab=client,
                              repo_cache_root=SETTINGS["WORKER_REPOS"], max_timeout=timeout, task_store=task_store,
                              bot_username=config.bot_username, task_router=TaskRouter({**settings, "backends": verified}))
        executor = ControlWorkerExecutor(manager)
        executor.retention = lambda store: Retention(store, manager, launcher, client, projects=config.allowed_projects)
        return executor
    except ConfigError:
        raise
    except Exception:
        raise ConfigError("Worker configuration or task recovery unconfirmed; inspect private operator records") from None
