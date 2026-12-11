"""Supervise a task-scoped Worker unit and its authorized capabilities."""
from __future__ import annotations

import errno
import json
import math
import logging
import os
import re
import shutil
import socket
import socketserver
import stat
import struct
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

from . import evidence, worker_objects
from .agent_backend import IncompleteReply, backend_for, native_backend
from .claude_backend import ClaudeCodeBackend
from .deployment import SITE, SETTINGS, CONTROL_STATE, checked_worker_directory, worker_path
from .executor import ExecutionArtifacts, ExecutionResult, ExecutionStatus
from .issue_development import draft_allowed
from .hub_gitlab import HubGitLab
from .local_docker import STANDARD_IMAGE
from .local_runtime import _write_json
from .progress_stream import ProgressReader
from .publication import Publication, PublicationRefused
from .workflows import REGISTERED
from .runtime_socket import RuntimeClient, RuntimeServer, receive, send
from .source_limits import check_source_profile
from .storage import available_storage
from .worker_source import stable_capture
from .task_routing import runner_start_events
from .worker_launch import unit_name
from .worker_baseline import ReviewObjectPreparationError, ReviewObjectStorageError, retire_review_objects
from .workspace import MergeRequestBaseline, WorkspaceIdentity

WORKER_LOG_LIMIT = SITE["resources"]["worker"]["retained_log_mib"] * 1024**2
RATE_LIMIT_BACKOFF_SECONDS = (30, 60)
# Bound a single read burst and the amount drained after the unit has exited.
PROGRESS_BATCH_EVENTS = 16
PROGRESS_EXIT_DRAIN_READS = 3
# Exit status contract with the independently deployed Worker runner.
WORKER_TIMEOUT_EXIT = 124
CGROUP_ROOT = Path("/sys/fs/cgroup")
TERMINAL_UNIT_STATES = ("inactive", "failed")


class SystemWorker:
    """Start/stop fixed template units through constrained system bus policy."""

    def __init__(self, workspaces, uid):
        self.workspaces = Path(workspaces).absolute()
        self.uid = uid
        self.activation = RuntimeClient(SETTINGS["LAUNCHER_SOCKET"], expected_uid=0)
        if type(uid) is not int or uid < 1 or uid == os.getuid():
            raise ValueError("a separate Worker UID is required")

    def paths(self, key):
        source = checked_worker_directory(self.workspaces, key, "repo", self.uid)
        return self.control_path(key), source

    def control_path(self, key):
        control = Path(CONTROL_STATE) / "channels" / worker_path(key)
        for path in (control, *control.parents):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
                raise ValueError("unsafe trusted control path")
        if control.stat().st_uid != os.getuid() or not control.stat().st_mode & stat.S_ISGID:
            raise ValueError("invalid Control channel ownership")
        return control

    def needs_repo(self, key, *, allow_empty=False):
        try:
            source = checked_worker_directory(self.workspaces, key, "repo", self.uid)
            if not allow_empty or any(source.iterdir()):
                return False
        except FileNotFoundError:
            pass
        try:
            control = self.control_path(key)
        except FileNotFoundError:
            return False
        return ((control / "workspace.json").is_file() and not any(control.glob("review-objects-note-*"))
                and not any(os.path.lexists(control / name) for name in
                            ("request.json", "seed.bundle", "job.sock", "worker.stdout", "worker.stderr")))

    def prepare_repo(self, key):
        try:
            source = checked_worker_directory(self.workspaces, key, "repo", self.uid)
        except FileNotFoundError:
            self.activation.call("ensure-repo", key=key)
        else:
            if any(source.iterdir()):
                raise ValueError("Worker source reappeared")

    def status(self, key):
        result = subprocess.run(["/usr/bin/systemctl", "--system", "--no-ask-password", "show", "--all", unit_name(key),
                                 "--property=Id,Job,ActiveState,SubState,Result,ExecMainCode,ExecMainStatus,MainPID,ControlGroup"],
                                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                                capture_output=True, timeout=24)
        if result.returncode:
            raise ValueError("Worker unit operation failed")
        output = result.stdout.decode()
        data = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        if (data.get("Id") != unit_name(key)
                or not {"Job", "ActiveState", "SubState", "MainPID", "ControlGroup"}.issubset(data)):
            raise ValueError("Worker unit status unavailable")
        # systemctl 255 prints an empty Job= for the D-Bus zero job ID.
        data["Job"] = data["Job"] or "0"
        if not re.fullmatch(r"[0-9]+", data["Job"]):
            raise ValueError("Worker job status unavailable")
        return data

    def prepare_first(self, key):
        self.require_quiescent(key)
        self.activation.call("prepare", key=key)

    def slot_absent(self, key):
        try:
            self.paths(key)
        except FileNotFoundError:
            self.require_quiescent(key)
            self.activation.call("check-absent", key=key)
            return True
        return False

    def start(self, key):
        # Control has the named traversal ACL; the root launcher keeps its
        # empty capability set and handles systemd RPC only.
        self.paths(key)
        try:
            checked_worker_directory(self.workspaces, key, "home", self.uid)
        except FileNotFoundError:
            self.activation.call("ensure-home", key=key)
            checked_worker_directory(self.workspaces, key, "home", self.uid)
        self.activation.call("start", key=key)

    def stop(self, key, *, cancel_pending_start=False):
        data = self.status(key)
        if cancel_pending_start or data["Job"] != "0" or data["ActiveState"] not in TERMINAL_UNIT_STATES:
            # StopUnit replaces a queued StartUnit for this instance, including
            # when ActiveState still reports a previous failed invocation.
            self.activation.call("stop", key=key)
            data = self.status(key)
        # Stopping an already failed unit can clear its original failure state.
        self.require_quiescent(key, data)
        return data

    def require_quiescent(self, key, data=None):
        if data is None:
            data = self.status(key)
        if data["Job"] != "0" or data["MainPID"] != "0" or data["ActiveState"] not in TERMINAL_UNIT_STATES:
            raise ValueError("Worker stop unconfirmed")
        # The template has a fixed slice. A unit may drop ControlGroup after
        # teardown; check the known cgroup path even then.
        # systemd expands each hyphen-separated slice component into an
        # ancestor. Check that same path even after ControlGroup is cleared.
        cgroup = "/real.slice/real-agent.slice/real-agent-workers.slice/" + unit_name(key)
        if data["ControlGroup"] not in ("", cgroup):
            raise ValueError("Worker cgroup placement unconfirmed")
        directory = CGROUP_ROOT / cgroup.lstrip("/")
        try:
            events = (directory / "cgroup.events").read_text()
        except FileNotFoundError:
            # A missing events file is only conclusive if the unit directory
            # is gone and we still have a cgroup v2 view.
            try:
                directory.stat()
            except FileNotFoundError:
                (CGROUP_ROOT / "cgroup.controllers").stat()
                return
            raise ValueError("Worker cgroup state unavailable") from None
        fields = [parts[1:] for line in events.splitlines()
                  if (parts := line.split()) and parts[0] == "populated"]
        if fields == [["1"]]:
            raise ValueError("Worker descendants still active")
        if fields != [["0"]]:
            raise ValueError("Worker cgroup state unavailable")



class _WorkerHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            _, uid, _ = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid not in self.server.allowed_uids:
                raise ValueError("Worker peer refused")
            message = receive(self.request, max_frame=4 * 1024**2)
            send(self.request, self.server.runtime(message))
        except Exception:
            try:
                send(self.request, {"error": "Worker task capability refused"})
            except OSError:
                pass


class WorkerChannel(RuntimeServer):
    def __init__(self, socket_path, callback, uid):
        super().__init__(socket_path, callback, allowed_uids=(uid,))
        self.RequestHandlerClass = _WorkerHandler


class WorkerAdmissionError(ValueError):
    """A safe reason for declining a note before acquiring resources."""


class WorkerExecutor:
    """A note owns a systemd Worker and acquires compute on its first command."""

    def __init__(self, baseline, runtime, jobs, launcher, model=None, *, adapters=("opencode",),
                 default_adapter="opencode", route=None, compute_image=STANDARD_IMAGE,
                 compute_limits=None, source_profile="default", dependencies=None, repair_build=False,
                 progress_store=None, hub_gitlab=None):
        self.baseline, self.runtime, self.jobs = baseline, runtime, Path(jobs)
        self.launcher, self.model = launcher, model
        self.adapters = frozenset(adapters)
        self.default_adapter = default_adapter
        self.route = route
        self.dependencies = dependencies
        self.repair_build = repair_build
        self.progress_store = progress_store
        self.hub_gitlab = hub_gitlab
        self.hub_tools = None
        self.dependency_manifest = {}
        self.packages = {}
        self.mounts_active = False
        self.compute_image = compute_image
        self.compute_limits = {"limits": compute_limits} if compute_limits else {}
        self.gitlinks = {}
        self.source_profile = source_profile
        check_source_profile(source_profile)
        if default_adapter not in self.adapters or any(not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", name) for name in self.adapters):
            raise ValueError("invalid Worker adapter allowlist")
        self.cancelled = threading.Event()
        self.src = None
        self.stopped = False
        self.lease_lock = threading.Lock()
        self.lease_attempted = self.lease_acquired = False
        self.publication = None
        self.issue_publication_modes = ()
        self.share_pending = False
        self.fallback_seed = False
        self.query_only = False
        self.claude_output = None
        self.provider_retry = None
        self.provider_failure = None

    def cancel(self):
        self.cancelled.set()

    def environment(self, action, **fields):
        return self.runtime.call("environment", key=self.key, lease=self.lease, action=action, **fields)

    def progress(self, task, stage, **fields):
        if self.progress_store and task and task.mode == "live":
            self.progress_store.record_progress(task.note_id, stage, **fields)

    def record_runner_start(self, task, spec, stderr, retry):
        events = runner_start_events(stderr, retry=retry)
        for event in reversed(events):
            stage = event.get("stage")
            if event.get("backend") != spec["adapter"] or type(event.get("resumed")) is not bool:
                continue
            if stage == "REVIEW_ROLE_STARTED":
                context = "isolated"
            elif stage == "AGENT_STARTED" and event.get("retry", 0) == retry:
                context = "resumed" if event["resumed"] else "new"
            else:
                continue
            launch = event.get("launch")
            if not isinstance(launch, dict) or launch.get("backend") != spec["adapter"]:
                launch = {}
            selection = spec.get("task_route") or {}
            if retry or not self.lease_attempted:
                self.progress(task, "running_agent")
            self.progress(task, "execution_route", route={
                **launch, "backend": spec["adapter"], "context": context,
                "selector": selection.get("selector"), "selector_protocol": selection.get("selector_protocol"),
            })
            return True
        return False

    def publish_cli_updates(self, task, updates):
        before = updates.offset
        for fields in deque(updates.read(), maxlen=PROGRESS_BATCH_EVENTS):
            self.progress(task, fields.pop("stage", "agent_update"), **fields)
        if usage := updates.take_usage():
            self.progress(task, "context_usage", usage=usage)
        return updates.offset > before

    def retry_provider(self, task):
        previous = self.provider_retry or {}
        count = previous.get("count", 0)
        failure = ClaudeCodeBackend.failure(self.claude_output, WORKER_LOG_LIMIT,
                                           offset=previous.get("output_offset", 0))
        self.provider_failure = failure["kind"] if failure else None
        if self.provider_failure not in ("stream", "rate_limit") or count >= len(RATE_LIMIT_BACKOFF_SECONDS):
            return {}
        delay = RATE_LIMIT_BACKOFF_SECONDS[count] if self.provider_failure == "rate_limit" else 0
        if self.task_deadline is not None and time.monotonic() + delay >= self.task_deadline:
            return {}
        read_only = failure["read_only"] or previous.get("read_only", False) or self.publication is not None
        self.provider_retry = {"count": count + 1, "output_offset": failure["output_offset"], "read_only": read_only}
        reason, self.provider_failure = self.provider_failure, None
        self.progress(task, "waiting_retry", retry=count + 1, retry_at=time.time() + delay, reason=reason)
        logging.getLogger(__name__).info("Provider retry %s for note %s (%s, read_only=%s, delay=%ss)",
                                         count + 1, task.note_id, reason, read_only, delay)
        return {"session": failure["session"], "read_only": read_only, "delay": delay, "reason": reason,
                "count": count + 1}

    def channel_request(self, message, task=None):
        if self.cancelled.is_set():
            raise ValueError("Worker canceled")
        kind = message.pop("kind")
        if kind == "retry-provider":
            with self.lease_lock:
                if message or self.claude_output is None:
                    return {}
                return self.retry_provider(task)
        if self.query_only:
            return {"error": "This task has no source checkout"}
        if kind == "hub-gitlab":
            if self.hub_tools is None:
                return {"error": "Real Hub GitLab tools are not enabled for this task"}
            with self.lease_lock:
                if self.cancelled.is_set():
                    return {"error": "Task canceled"}
                try:
                    return self.hub_tools.command(message)
                except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
                    return {"error": str(exc)[:240] if isinstance(exc, ValueError) else "GitLab operation not confirmed"}
        if kind == "install-objects":
            with self.lease_lock:
                if message or not self.share_pending:
                    raise ValueError("no object installation pending")
                self.share_pending = False
                try:
                    worker_objects.install(self.baseline, self.src, self.source_identity)
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                    # Separate bind mounts can have the same device number.
                    control = self.launcher.control_path(self.key)
                    self.publish_seed(control, self.jobs / self.lease)
                    self.fallback_seed = True
                    return {"bundle": True}
                except (ValueError, RuntimeError) as exc:
                    logging.getLogger(__name__).error("scoped object installation %s failed: %s (%s)", self.key,
                                                      type(exc).__name__, getattr(exc, "errno", None))
                    raise
            return {"installed": True}
        if kind == "publish":
            if not task or task.mode != "live":
                return {"error": "GitLab publication is disabled for this task"}
            if self.baseline.mr.source_project_id != task.project_id and task.noteable_type != "Issue":
                return {"error": "Publication currently supports same-project MRs"}
            mode = message.pop("mode", None)
            if task.noteable_type in ("Issue", "Hub") and mode not in self.issue_publication_modes:
                return {"error": "Publication mode is outside this task's delegation"}
            try:
                plan = Publication.parse(mode=mode, **message)
            except (PublicationRefused, TypeError) as exc:
                return {"error": str(exc) if isinstance(exc, PublicationRefused) else "Invalid publication request"}
            with self.lease_lock:
                if self.publication is not None and self.publication != (mode, plan):
                    return {"error": "A different publication is already registered for this task"}
                self.publication = (mode, plan)
            return {"status": "pending_publication_proposal", "mode": mode}
        if kind != "compute":
            raise ValueError("Worker capability kind refused")
        action = message.pop("action")
        plain = message.pop("plain", False)
        with_dependencies = message.pop("with_dependencies", False)
        if (type(plain) is not bool or type(with_dependencies) is not bool
                or (plain and with_dependencies) or ((plain or with_dependencies) and action != "open")):
            raise ValueError("invalid compute view")
        if action == "sources" and not message:
            return {"sources": list(self.dependencies.package_sources) if self.dependencies else []}
        if action == "info" and not message:
            seconds = max(0, int(self.compute_deadline - time.monotonic())) if math.isfinite(self.compute_deadline) else None
            return {"image": self.compute_image, **self.environment("limits", **self.compute_limits),
                    "seconds_remaining": seconds,
                    "can_prepare_dependencies": bool(self.dependencies and self.dependencies.remotes and self.gitlinks)}
        if (action not in ("open", "read", "write", "resize", "sessions", "fetch", "prepare", "keep")
                or set(message) & {"key", "lease", "archive", "image", "dependencies", "package_policy", "limits"}):
            raise ValueError("Worker operation refused")
        if action == "keep" and (set(message) != {"files"} or task is None or task.mode != "live"):
            raise ValueError("keep requires a live assignment and selected files")
        if action in ("read", "write", "resize", "sessions"):
            if time.monotonic() >= self.compute_deadline:
                raise ValueError("Worker compute deadline reached")
            if self.lease_acquired:
                return self.environment(action, **message)
            if action == "sessions":
                return {"sessions": []}
            raise ValueError("no compute session for this task")
        # The socket accepts concurrent requests. Admit a single acquire and
        # never replay one whose response could have been lost.
        with self.lease_lock:
            if self.cancelled.is_set() or time.monotonic() >= self.compute_deadline:
                raise ValueError("Worker compute deadline reached")
            if action == "fetch":
                if not self.dependencies or not self.dependencies.package_sources:
                    return {"error": "No software sources are enabled for this project"}
                try:
                    package = self.dependencies.fetch_package(self.key, message.get("url"), message.get("sha256"),
                                                              self.compute_deadline, self.cancelled)
                except ValueError as exc:
                    # All download errors shown to the Worker are fixed messages from trusted code.
                    if str(exc) in ("artifact outside approved software sources", "invalid package SHA256",
                                    "downloaded software checksum mismatch", "expected direct artifact response"):
                        return {"error": str(exc)}
                    return {"error": "Software download unavailable; check the approved source, URL and checksum"}
                self.packages[package["path"]] = package
                _write_json(self.jobs / self.lease / "compute-packages.json", list(self.packages.values()))
                return package
            if action == "prepare" or with_dependencies:
                try:
                    self.prepare_dependencies()
                except (OSError, ValueError, KeyError):
                    return {"error": "Pinned dependencies unavailable. Check approved repositories and the task budget."}
                if action == "prepare":
                    return {"prepared": len(self.dependency_manifest)}
            mounts = {path: item["key"] for path, item in self.dependency_manifest.items()} if with_dependencies else {}
            if self.lease_acquired and mounts and not self.mounts_active:
                response = self.environment("reopen", dependencies=mounts)
                if response["status"] == "busy":
                    return {"error": "Wait for this task's current compute commands to finish before adding dependencies."}
                self.mounts_active = True
            if not self.lease_acquired:
                if self.lease_attempted:
                    raise ValueError("compute acquisition unconfirmed")
                fields = {}
                if self.dependencies and self.dependencies.package_sources:
                    self.dependencies.package_view(self.key)
                    fields["package_policy"] = self.dependencies.package_policy
                if mounts:
                    fields["dependencies"] = mounts
                self.lease_attempted = True
                waiting = False
                while True:
                    now = time.monotonic()
                    remaining = self.compute_deadline - now
                    lease_limit = SITE["resources"]["compute"]["max_lease_seconds"]
                    duration = min(remaining, lease_limit) if lease_limit else remaining
                    if self.cancelled.is_set() or duration < 1:
                        return {"error": "This task's budget ended while waiting for a compute slot."}
                    seconds = int(duration) if math.isfinite(duration) else 0
                    response = self.environment("acquire", mode=self.compute_mode, seconds=seconds,
                                                image=self.compute_image, **self.compute_limits, **fields)
                    if response.get("status") != "waiting":
                        if lease_limit:
                            self.compute_deadline = min(self.compute_deadline, now + seconds)
                        break
                    if not waiting:
                        self.progress(task, "waiting_compute")
                        waiting = True
                    self.cancelled.wait(.25)
                self.lease_acquired = True
                self.mounts_active = bool(mounts)
            response = self.environment(action, **message)
            if action == "open" and response.get("session"):
                self.progress(task, "running_compute")
            return response

    def prepare_dependencies(self):
        if not self.dependency_manifest and self.dependencies and self.dependencies.remotes and self.gitlinks:
            manifest = self.dependencies.prepare(self.compute_deadline, self.cancelled)
            if self.cancelled.is_set() or time.monotonic() >= self.compute_deadline:
                raise ValueError("task expired")
            _write_json(self.jobs / self.lease / "compute-dependencies.json",
                        {"baseline": self.baseline.mr.head_sha, "image": self.compute_image, "submodules": manifest})
            self.dependency_manifest = manifest

    def policy(self, context, control):
        context_data = json.loads(context.task.body)
        goal = context_data["current_goal"]
        if self.query_only:
            spec = {"base": self.baseline.mr.head_sha if self.baseline else None, "goal": goal,
                    "adapter": self.default_adapter, "initialize": False, "query_only": True,
                    "previous_notes": context_data.get("previous_notes", [])}
            if self.identity.noteable_type == "Issue":
                spec.update(issue_context=context_data["issue_context"],
                            continuation=context_data.get("discussion_session"))
                if context_data.get("discussion_history_incomplete"):
                    spec["discussion_history_incomplete"] = True
            return spec, "temporary"
        predecessor = context_data.get("workspace_predecessor")
        state = control / "workspace.json" if control is not None else None
        rebuild_repo = context_data.get("workspace_reinitialized") == "repo"
        existing = json.loads(state.read_text()) if state is not None and state.exists() and not rebuild_repo else None
        base = self.baseline.mr.head_sha
        previous_base = None
        workspace_update = {}
        adopted = False
        if existing is not None:
            note = existing["note"]
            if type(note) is not int or note <= 0:
                raise WorkerAdmissionError("slot_or_policy_invalid")
            if predecessor is not None and note != predecessor:
                reason = "baseline_changed" if existing["base"] != base else "workspace_predecessor_mismatch"
                raise WorkerAdmissionError(reason)
            previous = self.jobs / f"note-{note}" / "state.json"
            try:
                current = self.baseline.mr
                try:
                    old = json.loads(previous.read_text())
                    if not isinstance(old, dict):
                        old = {}
                except (OSError, ValueError):
                    old = {}
                binding = existing.get("baseline")
                if (binding is None and old.get("status") == "completed"
                        and ((old.get("result") or {}).get("metadata") or {}).get("workspace_verified") is True
                        and old.get("evidence_source") in (None, "worker")):
                    binding = old["request"]["baseline"]
                prior = MergeRequestBaseline(**binding) if binding is not None else current
                if (prior.project_id, prior.iid, prior.head_sha) != (current.project_id, current.iid, existing["base"]):
                    raise ValueError("workspace baseline cannot be established")
                if (prior.source_project_id, prior.source_branch) != (current.source_project_id, current.source_branch):
                    raise WorkerAdmissionError("baseline_changed")
                if binding is None:
                    self.verify_current_checkout()
                    adopted = True
                else:
                    prior_profile = existing.get("source_profile", old.get("source_profile", self.source_profile))
                    pins = None if prior_profile == "default" else evidence.gitlinks_at(
                        self.baseline.cache, self.baseline.repo, prior.head_sha, source_profile=prior_profile)
                    with evidence.capture_lock, tempfile.TemporaryFile(dir=self.jobs) as archive:
                        source_digest = evidence.sha(self._capture(profile=prior_profile, gitlinks=pins,
                                                                 base=prior.head_sha, output=archive))
                    digest = existing.get("source_sha256") or (old.get("evidence") or {}).get("source_sha256")
                    if not digest or source_digest != digest:
                        workspace_update["preexisting_source_changes"] = (
                            "Treat the existing files as the starting state. Distinguish earlier changes from your own edits."
                            if digest else "The last source snapshot is unavailable. Inspect existing changes before editing.")
            except WorkerAdmissionError:
                raise
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                raise WorkerAdmissionError("prior_evidence_unverified") from None
            previous_base = prior.head_sha if prior.head_sha != base else None
        elif predecessor is not None:
            raise WorkerAdmissionError("unknown_workspace_ancestry")
        elif self.src is not None and any(self.src.iterdir()):
            try:
                self.verify_current_checkout()
                adopted = True
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                raise WorkerAdmissionError("unknown_workspace_ancestry") from None
        adapter = self.default_adapter
        session = context_data.get("discussion_session")
        if adopted or not session or session.get("previous_adapter") != adapter or not session.get("session"):
            session = None
        spec = {"base": base, "goal": goal, "adapter": adapter, "initialize": existing is None and not adopted,
                "previous_notes": context_data.get("previous_notes", []), "continuation": session}
        if context_data.get("discussion_history_incomplete"):
            spec["discussion_history_incomplete"] = True
        if context_data.get("workspace_reinitialized"):
            workspace_update["details"] = (
                "The previous local source was missing. This task starts from the current GitLab commit "
                "with a new session. Earlier local changes were not restored. Check any existing build "
                "products against the new source before relying on them.")
        if workspace_update:
            spec["workspace_update"] = workspace_update
        if previous_base:
            spec["advance"] = {"previous": previous_base, "note": self.lease}
        mr = self.baseline.mr
        if mr.base_sha:
            spec["merge_request"] = {"source_project_id": mr.source_project_id, "source_branch": mr.source_branch,
                                     "head_sha": base, "base_sha": mr.base_sha, "start_sha": mr.start_sha,
                                     "target_branch": mr.target_branch}
        return spec, "temporary"

    def verify_current_checkout(self):
        """Validate a quiet checkout against GitLab when older local evidence is incomplete."""
        base = self.baseline.mr.head_sha
        entries, gitlinks = evidence.baseline_tree(self.baseline.cache, self.baseline.repo, base, self.source_profile)
        with evidence.capture_lock, tempfile.TemporaryFile(dir=self.jobs) as archive:
            self._capture(clean=True, gitlinks=gitlinks, output=archive)
            if not evidence.matches_baseline(archive, entries, gitlinks, self.source_profile, base):
                raise ValueError("workspace differs from confirmed GitLab source")

    def _capture(self, *, profile=None, gitlinks=None, base=None, advance=None, clean=False, output=None):
        profile = profile or self.source_profile
        return stable_capture(self.src, expected=self.source_identity, source_profile=profile,
                              gitlinks=(self.gitlinks if gitlinks is None else gitlinks) if profile != "default" else None,
                              git_dir=self.baseline.repo, base_sha=base or self.baseline.mr.head_sha, advance=advance, clean=clean,
                              output=output)

    def capture_source(self):
        if self.src is None:
            return None
        if not self.stopped:
            raise ValueError("Worker still owns source")
        if self.initializing and not any(self.src.iterdir()):
            return None
        # Source advancement is independent of the Agent response. The journal
        # publishes the pointer only after this check and the evidence freeze.
        captured = tempfile.TemporaryFile(dir=self.jobs)
        try:
            self._capture(advance=self.advance, output=captured)
            if getattr(self, "pending_pointer", None):
                self.pending_pointer[1]["source_sha256"] = evidence.sha(captured)
            return captured
        except BaseException:
            captured.close()
            raise

    def publish_workspace(self):
        pending = getattr(self, "pending_pointer", None)
        if pending:
            path, pointer = pending
            _write_json(path, pointer)
            self.pending_pointer = None

    def publish_seed(self, control, directory):
        with tempfile.TemporaryDirectory(dir=directory) as temporary:
            bundle = self.baseline.seed_bundle(Path(temporary))
            with bundle.open("rb") as source:
                if os.fstat(source.fileno()).st_size > available_storage(control):
                    raise ValueError("insufficient disk space for the Worker seed")
                with (control / "seed.bundle").open("xb") as output:
                    shutil.copyfileobj(source, output, length=1024**2)
                    output.flush()
                    os.fchmod(output.fileno(), 0o640)
                    os.fsync(output.fileno())
            evidence.sync_directory(control)

    def execute(self, context):
        task = context.task
        envelope = json.loads(task.body)
        workflow_name = envelope.get("workflow")
        self.identity = WorkspaceIdentity(task.project_id, task.noteable_type, task.noteable_iid)
        issue_task = self.identity.noteable_type == "Issue"
        development = envelope.get("issue_development") if issue_task else None
        if issue_task and (bool(self.baseline) != bool(development) or workflow_name or
                           not isinstance(envelope.get("issue_context"), dict)):
            return ExecutionResult(status=ExecutionStatus.FAILED, error="Issue Worker requires verified query context")
        self.query_only = not development if issue_task else bool(workflow_name or envelope.get("query_only") or self.baseline.mr.closed)
        self.key = self.identity.worker_key
        self.lease = f"note-{task.note_id}"
        if development:
            if draft_allowed(development):
                self.issue_publication_modes = ("source", "draft") if development.get("binding") else ("draft",)
            self.key += "-" + self.lease
        directory = self.jobs / self.lease
        try:
            if not self.query_only and self.source_profile != "default":
                self.gitlinks = evidence.baseline_gitlinks(self.baseline, source_profile=self.source_profile)
            if not self.query_only and envelope.get("workspace_reinitialized") == "repo":
                self.policy(context, None)
                self.launcher.prepare_repo(self.key)
            try:
                control, source = self.launcher.paths(self.key)
            except FileNotFoundError:
                self.policy(context, None)  # reject stale ancestry or an invalid request before creating data
                self.launcher.prepare_first(self.key)
                control, source = self.launcher.paths(self.key)
            self.src = source
            try:
                self.launcher.require_quiescent(self.key)
            except Exception:
                return ExecutionResult(status=ExecutionStatus.FAILED, error="prior Worker stop unconfirmed",
                                       metadata={"cleanup_blocked": True, "cleanup_failures": ["worker-setup"]})
            info = source.stat()
            self.source_identity = (info.st_dev, info.st_ino)
            spec, mode = self.policy(context, control)
            if development:
                spec.update(issue_context=envelope["issue_context"],
                            issue_development={**development, "allow_draft": bool(self.issue_publication_modes)})
            if issue_task and envelope.get("issue_checkout_reason"):
                spec["issue_checkout_reason"] = envelope["issue_checkout_reason"]
            if workflow_name:
                workflow = REGISTERED[workflow_name]
                spec["workflow"] = workflow_name
                spec["continuation"] = None
                mr = self.baseline.mr
                spec["review_objects"] = self.lease
                spec["merge_request"] = {"base_sha": mr.base_sha, "start_sha": mr.start_sha,
                                         "head_sha": mr.head_sha}
            if self.route:
                spec.update(self.route.worker_fields())
            native = native_backend(spec["adapter"], self.model)
            spec["task_mode"] = task.mode
            if native:
                spec["model"] = self.model
                spec["gitlab_write"] = task.mode == "live" and task.noteable_type == "MergeRequest"
            if task.noteable_type == "Hub":
                spec["hub_context"] = envelope["hub_context"]
                if self.hub_gitlab is not None:
                    self.hub_tools = HubGitLab(self.hub_gitlab, task, directory, spec["hub_context"]["grants"],
                                               goal=envelope["current_goal"])
                if task.mode == "live" and "draft" in spec["hub_context"]["grants"]:
                    self.issue_publication_modes = ("draft",)
            if native and task.noteable_type == "MergeRequest":
                spec["gitlab_context"] = {
                    "project_id": str(task.project_id), "merge_request_iid": task.noteable_iid,
                    "discussion_id": task.discussion_id, "note_id": task.note_id,
                }
            if self.repair_build and not issue_task:
                self.environment("ensure-build")
            self.initializing = spec["initialize"]
            self.advance = self.lease if "advance" in spec else None
        except Exception as exc:
            self.src = None
            reason = str(exc) if isinstance(exc, WorkerAdmissionError) else "slot_or_policy_invalid"
            return ExecutionResult(status=ExecutionStatus.FAILED, error="Worker slot, baseline or continuation refused",
                                   metadata={"admission_reason": reason})
        marker = directory / "EXECUTION-REVIEW.json"
        _write_json(marker, {"reason": "Worker and compute lease not finalized", "slot": self.key,
                             **({"review_objects": self.lease} if spec.get("review_objects") else {})})
        cleanup = []
        server = thread = None
        start_attempted = False
        seed_written = False
        review_prepared = False
        start_confirmed = False
        start_events = []
        body, session, compute, truncated_logs = "", None, [], []
        kept_results = []
        keep_pending = False
        reply_incomplete = False
        workflow_result = None
        status = ExecutionStatus.FAILED
        error = "Worker execution failed"
        admission_reason = None
        unit_exit = None
        stdout_path, stderr_path = control / "worker.stdout", control / "worker.stderr"
        try:
            if stdout_path.exists() or stderr_path.exists() or any(control.glob("review-objects-note-*")):
                raise ValueError("pending Worker logs or review objects require review")
            if spec.get("review_objects"):
                self.baseline.publish_review_objects(control, self.lease, deadline=context.deadline_monotonic)
                review_prepared = True
            elif not self.query_only and (self.initializing or "advance" in spec):
                release_root = Path(__file__).resolve().parents[1] / "worker-root"
                shared = source / ".git/objects/shared"
                if ((self.initializing or shared.is_dir()) and isinstance(self.launcher, SystemWorker) and not development
                        and (release_root / "usr/bin/setfacl").is_file()
                        and source.stat().st_dev == self.baseline.repo.stat().st_dev):
                    spec["object_owner"] = os.getuid()
                    self.share_pending = True
                else:
                    self.publish_seed(control, directory)
                    seed_written = True
            if "advance" in spec:
                _write_json(directory / "WORKSPACE-REVIEW.json", {
                    "reason": "baseline advancement not finalized", "slot": self.key,
                    "previous": spec["advance"]["previous"], "next": spec["base"],
                })
            deadline = context.deadline_monotonic
            self.task_deadline = deadline
            self.compute_mode, self.compute_deadline = mode, deadline if deadline is not None else math.inf
            _write_json(control / "request.json", {**spec, "deadline_monotonic": deadline})
            (control / "request.json").chmod(0o640)
            for path in (stdout_path, stderr_path):
                evidence.durable_bytes(path, b"")
            backend = backend_for(spec["adapter"], spec.get("model"))
            if not workflow_name and isinstance(backend, ClaudeCodeBackend):
                self.claude_output = stdout_path
            server = WorkerChannel(control / "job.sock", lambda message: self.channel_request(message, task),
                                   self.launcher.uid)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .1})
            thread.start()
            # Control directory is setgid to the Worker group. The socket is
            # visible inside only this slot and also checks SO_PEERCRED.
            if self.cancelled.is_set() or context.expired():
                raise ValueError("Worker canceled before launch")
            if not self.query_only:
                pointer = {"base": spec["base"], "note": task.note_id, "adapter": spec["adapter"],
                           "baseline": self.baseline.mr.request_fields(), "source_profile": self.source_profile}
            current = self.src.lstat()
            if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != self.source_identity:
                raise ValueError("Worker repository was replaced before launch")
            start_attempted = True
            self.launcher.start(self.key)
            start_confirmed = True
            publish_progress = self.progress_store is not None and task.mode == "live"
            configured_window = (spec.get("model") or {}).get("context_tokens")
            updates = (ProgressReader(stdout_path, spec["adapter"], configured_window=configured_window)
                       if publish_progress and not workflow_name else None)
            route_attempt = None
            while not (self.cancelled.is_set() or context.expired()):
                observed = self.launcher.status(self.key)
                recovery = self.provider_retry or {}
                retry = recovery.get("count", 0)
                if publish_progress and route_attempt != retry and self.record_runner_start(task, spec, stderr_path, retry):
                    route_attempt = retry
                    if updates and retry:
                        updates.reset(recovery["output_offset"])
                if updates and route_attempt == retry:
                    self.publish_cli_updates(task, updates)
                if observed["SubState"] in ("exited", "dead", "failed"):
                    if updates and route_attempt == retry:
                        for _ in range(PROGRESS_EXIT_DRAIN_READS):
                            if not self.publish_cli_updates(task, updates):
                                break
                    unit_exit = observed
                    if (observed["ActiveState"] != "failed" and observed.get("Result") == "success"
                            and observed.get("ExecMainStatus") == "0"
                            and observed.get("ExecMainCode") == "1"):
                        status = ExecutionStatus.SUCCEEDED
                        error = ""
                    elif (observed.get("Result") == "timeout" or
                          observed.get("ExecMainCode") == "1" and
                          observed.get("ExecMainStatus") == str(WORKER_TIMEOUT_EXIT)):
                        status, error = ExecutionStatus.TIMED_OUT, "Worker deadline exceeded"
                    break
                self.cancelled.wait(.25)
            if self.cancelled.is_set():
                status, error = ExecutionStatus.CANCELED, "Worker canceled"
            elif context.expired():
                status, error = ExecutionStatus.TIMED_OUT, "Worker deadline exceeded"
        except ReviewObjectStorageError:
            admission_reason = "review_object_storage"
            error = "insufficient storage to prepare the verified review objects"
        except ReviewObjectPreparationError:
            admission_reason = "review_objects_unavailable"
            error = "could not prepare the confirmed review objects"
        except Exception:
            if not start_attempted:
                # Setup may have found an older active unit or pending logs.
                cleanup.append("worker-setup")
        finally:
            self.cancelled.set()  # close admission before waiting for in-flight preparation

            def attempt(name, operation):
                try:
                    return operation()
                except Exception:
                    cleanup.append(name)

            if start_attempted:
                stopped_status = attempt("worker-stop", lambda: self.launcher.stop(
                    self.key, cancel_pending_start=not start_confirmed))
                if unit_exit is None:
                    unit_exit = stopped_status
                self.stopped = "worker-stop" not in cleanup
            if thread is not None and thread.ident is not None:
                attempt("channel-shutdown", server.shutdown)
            if server is not None:
                attempt("channel-close", server.server_close)
            if thread is not None and thread.ident is not None:
                thread.join(5)
                if thread.is_alive():
                    cleanup.append("channel-join")
            if self.stopped and (self.route or spec.get("continuation")):
                start_events = runner_start_events(stderr_path)
            if self.stopped and status is ExecutionStatus.SUCCEEDED and not cleanup:
                previous = spec.get("continuation") or {}
                expected = previous.get("session") if previous.get("previous_adapter") == spec["adapter"] else None
                try:
                    if expected and native and any(e.get("stage") == "AGENT_STARTED" and e.get("resumed") is False
                                                   for e in start_events):
                        expected = None
                    if workflow_name:
                        workflow_result = workflow.read_result(
                            stdout_path, spec.get("merge_request", {"head_sha": spec["base"]}))
                        body = workflow.summary(workflow_result)
                    elif self.provider_retry:
                        body, session = backend.response(stdout_path, offset=self.provider_retry["output_offset"])
                    else:
                        body, session = backend.response(stdout_path, expected)
                except IncompleteReply as exc:
                    body, reply_incomplete = exc.body, True
                except (OSError, ValueError, AttributeError, KeyError, TypeError):
                    body, session = "", None
                if reply_incomplete or not body.strip():
                    reply_incomplete = native
                    status, error = ExecutionStatus.FAILED, "CLI did not record a complete response"
            if self.stopped:
                for path, target in ((stdout_path, "agent.stdout.log"), (stderr_path, "agent.stderr.log")):
                    def retain():
                        with path.open("rb") as stream:
                            data = stream.read(WORKER_LOG_LIMIT + 1)
                        if len(data) > WORKER_LOG_LIMIT:
                            truncated_logs.append(target)
                        evidence.durable_bytes(directory / target, data[:WORKER_LOG_LIMIT])
                        path.unlink()
                        evidence.sync_directory(control)
                    attempt("worker-log", retain)
            if self.stopped and not cleanup and not self.query_only:
                self.pending_pointer = control / "workspace.json", pointer
            if review_prepared and (self.stopped or not start_attempted):
                attempt("review-object-cleanup", lambda: retire_review_objects(control, self.lease))
            if self.stopped:
                def retire_handoff():
                    if seed_written or self.fallback_seed:
                        (control / "seed.bundle").unlink()
                    (control / "request.json").unlink()
                    evidence.sync_directory(control)
                attempt("handoff-cleanup", retire_handoff)
            if self.lease_attempted:
                def release():
                    nonlocal keep_pending
                    if status is not ExecutionStatus.SUCCEEDED or cleanup or not self.lease_acquired:
                        state = self.environment("abort")
                    else:
                        state = self.environment("release")
                    if self.lease_acquired:
                        report = self.environment("report")
                        compute.extend(report["sessions"])
                        kept_results.extend(report.get("kept_results", []))
                        keep_pending = report.get("keep_pending", False)
                    if state["lease"] is not None or state["status"] == "cleanup_blocked":
                        raise ValueError("compute lease release unconfirmed")
                attempt("compute-release", release)
            if keep_pending:
                status, error, body = ExecutionStatus.FAILED, "result delivery pending; build retained for retry", ""
            if body and not cleanup:
                if kept_results:
                    body += "\n\n已保存的计算结果\n\n" + "\n".join("    " + path for path in kept_results)
                if self.lease_attempted and not self.lease_acquired:
                    body += "\n\n本轮未能启动计算环境。请求的编译或测试尚未执行。"
                if any(item["truncated"] for item in compute):
                    body += "\n\n部分计算日志已截断，退出码以运行记录为准。"
                if truncated_logs:
                    body += "\n\n部分 Worker 日志已截断。"
            if not cleanup:
                marker.unlink()
                evidence.sync_directory(directory)
        unit_diagnostic = {"worker_unit_exit": {field: unit_exit[field] for field in
                            ("ActiveState", "SubState", "Result", "ExecMainCode", "ExecMainStatus")
                            if field in unit_exit}} if unit_exit else {}
        route_metadata = self.route.metadata(start_events) if self.route else {}
        if self.hub_tools and (receipt := self.hub_tools.receipt()):
            route_metadata["hub_issue"] = receipt
            if self.progress_store is not None:
                self.progress_store.record_hub_issue(task.note_id, receipt)
        if cleanup:
            return ExecutionResult(status=ExecutionStatus.FAILED, error="Worker cleanup requires review",
                                   metadata={"cleanup_blocked": True, "cleanup_failures": cleanup, **route_metadata, **unit_diagnostic})
        return ExecutionResult(body=body, status=status, error=error, executor_session_id=session,
                               artifacts=ExecutionArtifacts(commit_sha=spec["base"] or ""),
                               metadata={"executor": "worker-cli", **route_metadata,
                                         "adapter": spec["adapter"], "workspace": self.key, "mode": mode,
                                         **({"provider_retries": self.provider_retry["count"]} if self.provider_retry else {}),
                                         **({"provider_failure": self.provider_failure} if self.provider_failure else {}),
                                         "compute_unavailable": self.lease_attempted and not self.lease_acquired,
                                         "truncated_worker_logs": truncated_logs,
                                         **({"reply_incomplete": True} if reply_incomplete else {}),
                                         "compute_results": compute,
                                         **({workflow_name: workflow_result} if workflow_result is not None else {}),
                                         **({"admission_reason": admission_reason} if admission_reason else {}),
                                         **({"admission_reason": "keep_pending"} if keep_pending else {}),
                                         **({"kept_results": kept_results} if kept_results else {}), **({"compute_dependencies": self.dependency_manifest}
                                                                     if self.dependency_manifest else {}), **unit_diagnostic})
