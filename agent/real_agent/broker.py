"""UID 995 trusted exec service; the GitLab control process is a socket client.

No model can reach this socket. Project mapping is operator-owned. Durable note
IDs prevent replay after control/broker restart; unknown remote effects are sent
to human review. GitLab credentials remain solely in the control process.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import nullcontext
import fcntl
import hashlib
import json
import math
import os
import signal
import socket
import socketserver
import struct
import subprocess
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from .executor import (ExecutionArtifacts, ExecutionContext, ExecutionResult, ExecutionStatus,
                       ExecutorNeedsReview, ExecutorPermanentError, ExecutorCanceled)
from . import evidence
from .gitlab import GitLabAssignmentDenied, GitLabError, GitLabPreflightTransient, GitLabSourceAccessError
from .job_tools import recover_edits
from .local_runtime import TERMINAL, _write_json
from .opencode import ModelGateway, OpenCodeExecutor
from .publication import PublicationRefused, publish
from .sandbox import verify_cgroup
from .runtime_socket import RuntimeClient, RuntimeServer, receive, send
from .storage import StorageBudget, StorageExceeded, available_storage
from .store import Store, Task
from .worker_baseline import WorkerBaseline
from .workspace import (GitRepositoryCache, MergeRequestBaseline, WorkspaceBaselineError,
                        WorkspaceGitError, WorkspaceIdentity, WorkspaceManager)


def materials_removed(state):
    return state.get("mr_cleaned_at") or state.get("materials_expired_at")


class MaterialsExpired(ValueError):
    def __init__(self, state):
        message = "task materials removed when MR ended" if state.get("mr_cleaned_at") else "task materials expired"
        super().__init__(message)


def encode_result(result):
    return {**result.as_dict(), "body": result.body, "metadata": result.metadata}


def decode_result(data):
    return ExecutionResult(body=data.get("body", ""), status=ExecutionStatus(data["status"]),
                           summary=data.get("summary", ""), artifacts=ExecutionArtifacts.from_dict(data.get("artifacts")),
                           exit_code=data.get("exit_code"), duration_ms=data.get("duration_ms"),
                           executor_session_id=data.get("executor_session_id"), error=data.get("error", ""),
                           retryable=False, metadata=data.get("metadata", {}))


class BrokerExecutor:
    """Control-side Executor. This object owns no Workspace or Docker access."""
    name = "opencode-broker"
    use_store_lineage = False

    def __init__(self, client, baseline_resolver, *, reply_footer=True):
        self.client, self.baseline_resolver, self.active = client, baseline_resolver, None
        self.stopping = threading.Event()
        self.reply_footer = reply_footer

    def task_budget(self, project):
        return 300

    def resolve_baseline(self, identity, context):
        return self.baseline_resolver(identity)

    def execute(self, context):
        if self.stopping.is_set():
            raise ExecutorCanceled("control stopped before broker admission")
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
                        raise ExecutorCanceled("control stopped before broker admission")
        except ExecutorCanceled:
            raise
        except TimeoutError:
            return ExecutionResult(status=ExecutionStatus.TIMED_OUT, error="task expired while waiting for GitLab baseline")
        except GitLabAssignmentDenied:
            return ExecutionResult(status=ExecutionStatus.FAILED, error="GitLab assignment access denied",
                                   metadata={"admission_reason": "developer_access_required"})
        except GitLabSourceAccessError as exc:
            return ExecutionResult(status=ExecutionStatus.FAILED, error="GitLab source access unavailable",
                                   metadata={"admission_reason": "source_access", "source_project_id": exc.project_id})
        except Exception:
            raise ExecutorPermanentError("trusted GitLab baseline unavailable or invalid") from None
        fields = ("note_id", "project_id", "project_path", "noteable_type", "noteable_iid", "discussion_id",
                  "author_id", "author_username", "body", "mode")
        remaining = context.remaining_seconds()
        if remaining == 0:
            return ExecutionResult(status=ExecutionStatus.TIMED_OUT, error="task expired before source preparation")
        budget = self.task_budget(task.project_id)
        if remaining is not None:
            budget = min(remaining, budget) if budget else remaining
        request = {"version": 1, "task": {k: getattr(task, k) for k in fields}, "baseline": baseline.request_fields(),
                   "timeout": budget}
        if self.use_store_lineage:
            request["prior"] = {"discussion_notes": list(context.discussion_notes),
                                "workspace_note": context.workspace_predecessor}
        self.active = task.note_id
        try:
            if self.stopping.is_set():
                self.client.call("fence", note_id=task.note_id)
                raise ExecutorCanceled("control stopped before broker admission")
            data = self.client.call("execute", request=request)
            if data.get("pending"):
                raise ExecutorNeedsReview("broker task already running; inspect durable journal")
            result = decode_result(data)
            if result.metadata.get("review_required") or result.metadata.get("cleanup_blocked"):
                raise ExecutorNeedsReview("broker evidence/cleanup requires operator review")
            if (result.deliverable and (self.use_store_lineage or result.metadata.get("executor") in ("opencode", "worker-opencode", "worker-cli"))
                    and not result.metadata.get("evidence_verified")):
                raise ExecutorNeedsReview("broker success lacks verified frozen evidence")
            if self.reply_footer and result.deliverable and result.metadata.get("executor") in ("opencode", "worker-opencode", "worker-cli"):
                records = result.metadata.get("compute_results", [])
                evidence = [f"`{item['run_id']}`: {item['status']} (exit={item['exit_code']})" for item in records[:16]]
                anchor = "检出 HEAD" if result.metadata["executor"] == "opencode" else "可信源码基线"
                footer = ("\n\n---\n受控执行记录：" + anchor + " `" + result.artifacts.commit_sha + "`；源项目未自动提交或推送。\n"
                          + ("\n".join(evidence) if evidence else "本次未调用计算工具。"))
                result = replace(result, body=result.body + footer)
            return result
        except (ExecutorNeedsReview, ExecutorCanceled):
            raise
        except Exception:
            raise ExecutorNeedsReview("broker delivery/outcome unknown; inspect note journal before retry") from None
        finally:
            self.active = None

    def cancel(self):
        self.stopping.set()
        if self.active is not None:
            self.client.call("fence", note_id=self.active)


@dataclass
class ActiveTask:
    workspace: str
    canceling: threading.Event = field(default_factory=threading.Event)
    executor: object = None
    cleanup_uncertain: bool = False
    publishing: bool = False


class TaskManager:
    def __init__(self, root, projects, runtime_client, executor_factory, *, worker_workspace=False, agent_commit=None,
                 max_workers=1, max_timeout=300, launcher=None, gitlab=None):
        self.root, self.projects, self.client, self.factory = Path(root), projects, runtime_client, executor_factory
        self.agent_commit = agent_commit
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (any(p.is_symlink() for p in (self.root, *self.root.parents))
                or self.root.stat().st_uid != os.getuid() or self.root.stat().st_mode & 0o077):
            raise ValueError("private broker root required")
        self.owner = (self.root / "owner.lock").open("a+")
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception:
            self.owner.close(); raise
        self.lock = threading.RLock()
        self.active_tasks = {}
        self.max_workers = max_workers
        self.max_timeout = max_timeout
        self.launcher, self.gitlab = launcher, gitlab
        self.task_store = None
        self.blocked_workspaces = set()
        self.poisoned = False
        try:
            self.jobs = self.root / "jobs"
            self.jobs.mkdir(exist_ok=True)
            self.storage = None if worker_workspace else StorageBudget(self.root)
            self.repo_cache = self.manager = None
            if worker_workspace:
                self.repo_cache = GitRepositoryCache(self.root / "repos")
            else:
                self.manager = WorkspaceManager(Store(str(self.root / "workspaces.sqlite3")),
                                                workspace_root=self.root / "workspaces",
                                                repo_cache_root=self.root / "repos", git_timeout=60)
            self.recover()
        except Exception:
            self.owner.close(); raise

    def recover(self):
        if self.repo_cache is None and list(self.jobs.glob("*/WORKSPACE-REVIEW.json")):
            raise ValueError("uncertain source rollback requires operator review")
        for path in self.jobs.glob("*/state.json"):
            try:
                state = json.loads(path.read_text())
                if not isinstance(state, dict) or "status" not in state:
                    raise ValueError("invalid task journal")
            except (OSError, ValueError):
                if self.repo_cache is None or self.requires_review(path.parent):
                    raise
                continue  # The original result remains in SQLite; no execution marker was left.
            if materials_removed(state):
                continue
            task = state.get("request", {}).get("task")
            if task:
                identity = WorkspaceIdentity(task["project_id"], task["noteable_type"], task["noteable_iid"])
                recover_edits(self.manager, identity, path.parent)
            if state["status"] == "cleanup_blocked" or self.requires_review(path.parent):
                if self.repo_cache is not None and task:
                    self.blocked_workspaces.add(identity.key)
                    continue
                raise ValueError("unconfirmed execution/evidence requires operator review")
            if self.repo_cache is None and state.get("result", {}).get("status") == "succeeded":
                self.verify_artifact(path.parent, state)
            if state["status"] in ("completed", "interrupted"):
                continue
            runs_file = path.parent / "compute-runs.json"
            for run in json.loads(runs_file.read_text())["runs"] if runs_file.exists() else []:
                observed = self.client.fence(run)
                deadline = time.monotonic() + 30
                while observed["status"] not in TERMINAL:
                    if observed["status"] == "cleanup_blocked" or time.monotonic() >= deadline:
                        raise ValueError("compute recovery requires operator review")
                    time.sleep(.1)
                    observed = self.client.call("status", run_id=run)
            state.update(status="interrupted", result=encode_result(ExecutionResult(
                status=ExecutionStatus.FAILED, error="broker restarted; source/rescue retained, note not replayed")))
            _write_json(path, state)

    def requires_review(self, directory):
        for marker in directory.glob("*-REVIEW.json"):
            if self.repo_cache is not None and marker.name == "EVIDENCE-REVIEW.json":
                try:
                    if json.loads(marker.read_text()).get("reason") == "frozen evidence verification failed":
                        continue  # Historic artifact read failure from earlier releases.
                except (OSError, ValueError, AttributeError):
                    pass
            return True
        return False

    def directory(self, note_id):
        if type(note_id) is not int or note_id <= 0:
            raise ValueError("invalid note id")
        return self.jobs / ("note-" + str(note_id))

    def status(self, note_id):
        with self.lock:
            return json.loads((self.directory(note_id) / "state.json").read_text())

    def logs(self, note_id, stream="stdout", offset=0):
        if stream not in ("stdout", "stderr") or type(offset) is not int or offset < 0:
            raise ValueError("invalid log cursor")
        state = self.status(note_id)
        if materials_removed(state):
            raise MaterialsExpired(state)
        directory = self.directory(note_id)
        path = directory / f"agent.{stream}.log"
        if not path.exists():
            path = directory / ("opencode.stdout.jsonl" if stream == "stdout" else "opencode.stderr.log")
        with path.open("rb") as output:
            output.seek(offset); data = output.read(65536)
        return {"data": data.decode("utf-8", "replace"), "next_offset": offset + len(data)}

    def cancel(self, note_id):
        with self.lock:
            active = self.active_tasks.get(note_id)
            if active is None or active.publishing:
                return False
            active.canceling.set()
            executor = active.executor
            if executor:
                uncertain = False
                try:
                    executor.cancel()
                except Exception:
                    uncertain = True
                if uncertain or getattr(executor, "cleanup_failures", None):
                    active.cleanup_uncertain = True
                    self.restrict_workspace(active.workspace)
                    _write_json(self.directory(note_id) / "CLEANUP-REVIEW.json", {"reason": "executor cancellation uncertain"})
        return True

    def check_storage(self, reserve=0):
        if self.storage is not None:
            self.storage.check(reserve=reserve)
        elif available_storage(self.root) <= reserve:
            raise StorageExceeded("insufficient free disk space for Worker tasks")

    def fence(self, note_id):
        with self.lock:
            directory = self.directory(note_id)
            if not (directory / "state.json").exists():
                self.check_storage(reserve=4096)
                directory.mkdir(mode=0o700, exist_ok=True)
                state = {"status": "completed", "fingerprint": None, "agent_commit": self.agent_commit,
                         "result": encode_result(ExecutionResult(status=ExecutionStatus.CANCELED, error="fenced before admission"))}
                _write_json(directory / "state.json", state)
                return state
        self.cancel(note_id)
        return self.status(note_id)

    def verify_artifact(self, directory, state):
        if materials_removed(state):
            raise MaterialsExpired(state)
        try:
            task = state["request"]["task"]
            identity = WorkspaceIdentity(task["project_id"], task["noteable_type"], task["noteable_iid"])
            profile = state.get("source_profile", "default") if self.repo_cache is not None else None
            gitlinks = None
            if profile == "large-review":
                baseline = MergeRequestBaseline(**state["request"]["baseline"])
                gitlinks = evidence.gitlinks_at(self.repo_cache,
                                                self.repo_cache.repo_path(baseline.cache_project_id),
                                                baseline.head_sha, source_profile=profile)
            manifest, patch = evidence.verify(directory, state["evidence"], source_profile=profile,
                                              expected_gitlinks=gitlinks)
            if (manifest["snapshot"] != state["snapshot"] or manifest["workspace"] != identity.key
                    or manifest["note"] != directory.name):
                raise ValueError("evidence scope mismatch")
            source = state.get("evidence_source")
            if source is not None:
                if (source not in ("worker", "mr-baseline")
                        or manifest["snapshot"]["head_sha"] != state["request"]["baseline"]["head_sha"]):
                    raise ValueError("evidence baseline mismatch")
                if source == "mr-baseline" and (patch != b"" or manifest["deleted"] or manifest["snapshot"]["dirty"]
                                                or state["result"]["status"] == "succeeded"):
                    raise ValueError("baseline evidence cannot attest Worker execution")
            return manifest, patch
        except Exception:
            if self.repo_cache is not None:
                raise ValueError("frozen evidence verification failed") from None
            with self.lock:
                self.restrict_workspace(identity.key if "identity" in locals() else None)
            state["artifact_error"] = "evidence verification failed"
            original = decode_result(state["result"])
            state["result"] = encode_result(replace(original, status=ExecutionStatus.FAILED, body="",
                error="frozen evidence unavailable; operator review required",
                metadata={**original.metadata, "review_required": True, "evidence_verified": False}))
            _write_json(directory / "EVIDENCE-REVIEW.json", {"reason": "frozen evidence verification failed"})
            _write_json(directory / "state.json", state)
            raise ValueError("frozen evidence verification failed") from None

    def finish_publication(self, active, source, directory, task, result, context):
        request = getattr(active.executor, "publication", None)
        if request is None or task["mode"] != "live" or result.status is not ExecutionStatus.SUCCEEDED:
            return result
        with self.lock:
            if active.canceling.is_set() or active.cleanup_uncertain:
                return result
            active.publishing = True
        try:
            if not result.metadata.get("workspace_verified") or self.gitlab is None:
                raise PublicationRefused("publication scope or Worker evidence could not be verified")
            if context.expired():
                raise PublicationRefused("task deadline reached before publication")
            receipt = publish(self.gitlab, source, directory, task, *request)
        except PublicationRefused as exc:
            receipt = {"status": "failed", "reason": str(exc)}
        except (GitLabError, OSError, ValueError, KeyError, subprocess.SubprocessError):
            receipt = {"status": "failed", "reason": "GitLab publication unavailable; check the task record"}
        if receipt["status"] == "published":
            header = f"已推送 `{receipt['branch']}`，提交 `{receipt['commit']}`。"
            if "draft_mr" in receipt:
                header += f" [Draft MR]({receipt['draft_mr']})"
        elif receipt["status"] == "partial":
            header = f"已推送 `{receipt['branch']}`，提交 `{receipt['commit']}`。Draft MR 创建结果待核对。"
        else:
            header = "发布未完成。 " + receipt["reason"]
        return replace(result, body=header + "\n\n" + result.body,
                       metadata={**result.metadata, "publication": receipt})

    def restrict_workspace(self, key):
        if self.repo_cache is None or key is None:
            self.poisoned = True
        else:
            self.blocked_workspaces.add(key)

    def artifact(self, note_id, member=None, offset=0):
        state = self.status(note_id)
        if materials_removed(state):
            raise MaterialsExpired(state)
        task = state["request"]["task"]
        identity = WorkspaceIdentity(task["project_id"], task["noteable_type"], task["noteable_iid"])
        if state["status"] not in ("completed", "interrupted", "cleanup_blocked"):
            raise ValueError("artifact not finalized")
        manifest, patch = self.verify_artifact(self.directory(note_id), state)
        if member is not None:
            if member not in ("source.tar", "changes.patch", "evidence.json") or type(offset) is not int or offset < 0:
                raise ValueError("invalid evidence cursor")
            with (self.directory(note_id) / member).open("rb") as stream:
                stream.seek(offset); raw = stream.read(65536)
            return {"data_base64": base64.b64encode(raw).decode(), "next_offset": offset + len(raw),
                    "evidence": state["evidence"]}
        scope = "frozen note-end MR working-tree patch; cumulative uncommitted edits; no project publication"
        source = state.get("evidence_source")
        if source == "mr-baseline":
            scope = "confirmed MR baseline; no Worker source captured"
        elif source is None and self.repo_cache is not None:
            scope = "frozen MR evidence; source provenance not recorded"
        return {"workspace": identity.key, "patch": patch.decode("utf-8", "replace") if patch is not None else None,
                **({"patch_member": "changes.patch"} if patch is None else {}), "manifest": manifest,
                "evidence": state["evidence"], "snapshot": state.get("snapshot"), "scope": scope}

    def task_budget(self, project):
        settings = self.projects[str(project)]
        if self.max_timeout == 0:
            return settings.get("timeout_seconds", 0)
        return min(settings.get("timeout_seconds", 300), self.max_timeout)

    def reinitialize_missing_workspace(self, identity, task, previous_note):
        if (self.task_store is None or self.launcher is None or self.gitlab is None
                or identity.noteable_type != "MergeRequest"
                or any(line.startswith("continue-note: ") for line in task["body"].splitlines())):
            return False
        key = f"{identity.project_id}-mr-{identity.iid}"
        try:
            if self.launcher.needs_repo(key, allow_empty=not previous_note):
                self.launcher.require_quiescent(key)
                scope = "repo"
            elif previous_note and self.launcher.slot_absent(key):
                scope = "slot"
            else:
                return False
            runtime = self.client.call("retention", action="workspace", key=key, apply=False)
            if runtime.get("skip") or runtime["container"]:
                return False
            if self.gitlab.merge_request_state(identity.project_id, identity.iid) != "opened":
                return False
        except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError):
            return False
        return scope if self.task_store.detach_missing_workspace(identity.key, task["note_id"]) else False

    def published_history(self, task, note_ids, timeout):
        if not note_ids or self.gitlab is None or self.task_store is None or timeout <= 0:
            return []
        current = self.task_store.get_task(task["note_id"])
        if current is None:
            return []
        sent = [row for note in note_ids if (row := self.task_store.get_task(note)) is not None
                and row.reply_note_id and row.workspace_key == current.workspace_key
                and row.discussion_id == current.discussion_id and row.state == "replied"]
        if not sent:
            return []
        try:
            bodies = {item["id"]: item["body"] for item in self.gitlab.discussion(current, timeout=min(3, timeout))
                      if isinstance(item.get("body"), str)}
            return [{"note_id": row.note_id, "goal": bodies[row.note_id].encode()[:4096].decode("utf-8", "ignore"),
                     "response": bodies[row.reply_note_id].encode()[:4096].decode("utf-8", "ignore"),
                     "source": "GitLab discussion; local execution evidence unavailable"}
                    for row in sent if row.note_id in bodies and row.reply_note_id in bodies]
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError):
            return []

    def execute(self, request):
        fields = {"version", "task", "baseline", "timeout"}
        if self.repo_cache is not None and "prior" in request:
            fields.add("prior")
        if set(request) != fields or type(request["version"]) is not int or request["version"] != 1:
            raise ValueError("invalid broker request")
        task = dict(request["task"])
        identity = WorkspaceIdentity(task["project_id"], task["noteable_type"], task["noteable_iid"])
        project = self.projects[str(identity.project_id)]
        allowed_mrs = project.get("merge_requests")
        if allowed_mrs is not None and (identity.noteable_type != "MergeRequest" or identity.iid not in allowed_mrs):
            raise ValueError("assignment outside registered project scope")
        profile = project.get("source_profile", "default") if self.repo_cache is not None else "default"
        if task["project_path"] != project["path"] or not isinstance(task["body"], str) or len(task["body"].encode()) > 100000:
            raise ValueError("project scope or prompt refused")
        timeout = request["timeout"]
        budget = self.task_budget(identity.project_id)
        if (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0
                or (budget and (timeout == 0 or timeout > budget))
                or (timeout == 0 and self.repo_cache is None)):
            raise ValueError("invalid AI deadline")
        baseline = MergeRequestBaseline(**request["baseline"])
        if (baseline.project_id, baseline.iid) != (identity.project_id, identity.iid):
            raise ValueError("baseline identity mismatch")
        if baseline.source_project_id != identity.project_id and (
                self.repo_cache is None or not project.get("allow_forks")):
            raise ValueError("cross-fork source is not authorized for this target")
        directory = self.directory(task["note_id"])
        fingerprint = hashlib.sha256(json.dumps({"task": task, "baseline": request["baseline"]}, sort_keys=True).encode()).hexdigest()
        with self.lock:
            if (directory / "state.json").exists():
                previous = self.status(task["note_id"])
                if previous["fingerprint"] is None:
                    return previous["result"]  # cancellation tombstone, never replay
                if previous["fingerprint"] != fingerprint:
                    raise ValueError("note id bound to other inputs")
                if materials_removed(previous):
                    return previous["result"]
                if previous.get("result", {}).get("status") == "succeeded":
                    self.verify_artifact(directory, previous)
                return previous.get("result") or {"pending": True}
            if self.poisoned:
                raise ValueError("broker admission blocked")
            if identity.key in self.blocked_workspaces:
                return encode_result(ExecutionResult(status=ExecutionStatus.FAILED,
                    error="workspace requires operator review", metadata={"review_required": True}))
            if len(self.active_tasks) >= self.max_workers or any(
                    active.workspace == identity.key for active in self.active_tasks.values()):
                raise ValueError("workspace already in use or task limit reached")
            self.check_storage(reserve=16 * 1024**2)
            directory.mkdir(mode=0o700)
            state = {"status": "preparing", "fingerprint": fingerprint, "request": request, "agent_commit": self.agent_commit}
            if profile != "default":
                state["source_profile"] = profile
            _write_json(directory / "state.json", state)
            active = self.active_tasks[task["note_id"]] = ActiveTask(identity.key)
        result = ExecutionResult(status=ExecutionStatus.FAILED, error="broker preparation failed")
        admitted = time.monotonic()
        source = self.manager
        workspace = None
        try:
            if self.repo_cache is not None:
                source = WorkerBaseline.prepare(self.repo_cache, identity, baseline, project["remote"])
            else:
                workspace = self._prepare_legacy_workspace(identity, baseline, project["remote"])
            self.check_storage()
            if timeout and time.monotonic() - admitted >= timeout:
                raise TimeoutError("preparation deadline exceeded")
            history = []
            session = None
            prior = request.get("prior", {})
            reinitialized = self.reinitialize_missing_workspace(identity, task, prior.get("workspace_note"))
            if reinitialized:
                prior = {"workspace_note": None, "discussion_notes": []}
                state["workspace_reinitialized"] = True
            if self.repo_cache is not None:
                paths = [self.directory(note) / "state.json" for note in prior.get("discussion_notes", ())]
            else:  # Historical Unix-broker callers have no SQLite context envelope.
                paths = sorted(self.jobs.glob("*/state.json"), key=lambda p: p.stat().st_mtime_ns)
            unavailable = []
            for previous_path in paths:
                try:
                    previous = json.loads(previous_path.read_text())
                    if not isinstance(previous, dict) or "status" not in previous:
                        raise ValueError("invalid task journal")
                except (OSError, ValueError):
                    if self.repo_cache is None:
                        raise
                    session = None
                    unavailable.append(int(previous_path.parent.name.removeprefix("note-")))
                    continue
                if materials_removed(previous) or previous.get("context_expired_at"):
                    continue
                original = previous.get("request", {}).get("task", {})
                outcome = previous.get("result") or {}
                if self.repo_cache is not None and outcome.get("status") != "succeeded":
                    # A failed run may have advanced the native conversation.
                    session = None
                    continue
                if (previous.get("status") == "completed" and outcome.get("status") == "succeeded"
                        and outcome.get("body") and original.get("discussion_id") == task["discussion_id"]
                        and (original.get("project_id"), original.get("noteable_type"), original.get("noteable_iid"))
                        == (identity.project_id, identity.noteable_type, identity.iid)):
                    if self.repo_cache is not None:
                        try:
                            self.verify_artifact(previous_path.parent, previous)
                        except ValueError:
                            session = None
                            unavailable.append(original["note_id"])
                            continue
                    history.append({"note_id": original["note_id"], "goal": original["body"].encode()[:4096].decode("utf-8", "ignore"),
                                    "response": outcome["body"].encode()[:4096].decode("utf-8", "ignore")})
                    session = {"note": original["note_id"], "previous_adapter": outcome.get("metadata", {}).get("adapter"),
                               "session": outcome.get("executor_session_id")}
            if unavailable:
                history_budget = timeout - (time.monotonic() - admitted) if timeout else 3
                published = self.published_history(task, unavailable, history_budget)
                by_note = {item["note_id"]: item for item in history + published}
                history = [by_note[note] for note in prior["discussion_notes"] if note in by_note]
            envelope = {"previous_notes": history[-2:], "current_goal": task["body"], "discussion_session": session}
            if unavailable and any(note not in by_note for note in unavailable):
                envelope["discussion_history_incomplete"] = True
            if reinitialized:
                envelope["workspace_reinitialized"] = reinitialized
            if "prior" in request:
                envelope["workspace_predecessor"] = prior["workspace_note"]
            goal = json.dumps(envelope, ensure_ascii=False)
            state["context_note_ids"] = [item["note_id"] for item in history[-2:]]
            state["context_sha256"] = hashlib.sha256(goal.encode()).hexdigest()
            context_task = Task(**{**task, "body": goal}, note_type=None, state="running", attempts=1, session_key=identity.key,
                                workspace_key=identity.key, created_at="", updated_at="")
            context = ExecutionContext(task=context_task, session=None, workspace=workspace,
                                       turn=1, timeout_seconds=request["timeout"], started_monotonic=admitted)
            with self.lock:
                active.executor = self.factory(source, self.jobs)
                if active.canceling.is_set():
                    raise ValueError("canceled before sandbox admission")
                state["status"] = "running"
                _write_json(directory / "state.json", state)
            _write_json(directory / "BROKER-REVIEW.json", {"reason": "executor outcome/cleanup not confirmed"})
            result = active.executor.execute(context)
            with self.lock:
                if not result.metadata.get("cleanup_blocked") and not active.cleanup_uncertain:
                    (directory / "BROKER-REVIEW.json").unlink()
                    evidence.sync_directory(directory)
        except Exception as exc:
            result = ExecutionResult(status=ExecutionStatus.CANCELED if active.canceling.is_set() else
                                     ExecutionStatus.TIMED_OUT if isinstance(exc, TimeoutError) else ExecutionStatus.FAILED,
                                     error=type(exc).__name__ + ": broker failed; inspect retained evidence", retryable=False,
                                     metadata={"cleanup_blocked": (directory / "BROKER-REVIEW.json").exists()})
            if self.repo_cache is not None and isinstance(exc, (WorkspaceBaselineError, WorkspaceGitError)):
                result.metadata["admission_reason"] = "baseline_unverified"
        finally:
            # A slot is released only after recording a durable terminal result.
            # The legacy broker still shuts admission globally until then.
            if self.repo_cache is None:
                self.poisoned = True
            blocked = bool(result.metadata.get("cleanup_blocked")) or any((directory / name).exists() for name in
                         ("EXECUTION-REVIEW.json", "BROKER-REVIEW.json", "CLEANUP-REVIEW.json"))
            try:
                if blocked: raise ValueError("executor not quiescent")
                if self.repo_cache is not None and source is None:
                    # Preparation ended before opening or changing a Worker slot.
                    # The task fails without evidence, but the next note can
                    # verify a fresh GitLab version after an ordinary fetch race.
                    state["artifact_error"] = "MR baseline unavailable before Worker admission"
                elif self.repo_cache is not None:
                    with evidence.capture_lock:
                        captured = active.executor.capture_source() if active.executor is not None else None
                        try:
                            if captured is None and result.status is ExecutionStatus.SUCCEEDED:
                                raise ValueError("successful Worker result requires captured source")
                            state["snapshot"], state["evidence"] = evidence.freeze_worker(
                                source, identity, directory, captured=captured, source_profile=profile)
                            state["evidence_source"] = "worker" if captured is not None else "mr-baseline"
                        finally:
                            if captured is not None and not isinstance(captured, bytes):
                                captured.close()
                else:
                    tools = getattr(active.executor, "tools", None)
                    with tools.lock if tools else nullcontext():
                        state["snapshot"], state["evidence"] = evidence.freeze(self.manager, identity, directory)
                result = replace(result, metadata={**result.metadata,
                                                   "evidence_verified": state.get("evidence") is not None,
                                                   "workspace_verified": state.get("evidence_source") == "worker"})
            except Exception:
                state["artifact_error"] = "evidence freeze unavailable or unconfirmed"
                result = replace(result, body="", status=ExecutionStatus.FAILED,
                                 error="evidence/cleanup unconfirmed; source and logs retained for review",
                                 metadata={**result.metadata, "evidence_verified": False, "review_required": True,
                                           "cleanup_blocked": blocked})
                _write_json(directory / "EVIDENCE-REVIEW.json", {"reason": state["artifact_error"]})
            if self.repo_cache is not None and not blocked and result.status is ExecutionStatus.SUCCEEDED:
                result = self.finish_publication(active, source, directory, task, result, context)
            with self.lock:
                # Cancellation may have failed after execute() returned but
                # before finalization acquired this lock. Never lose that latch.
                if active.cleanup_uncertain or (directory / "CLEANUP-REVIEW.json").exists():
                    blocked = True
                    result = replace(result, body="", status=ExecutionStatus.FAILED,
                        error="cancellation cleanup uncertain; operator review required",
                        metadata={**result.metadata, "cleanup_blocked": True, "review_required": True})
                if active.canceling.is_set() and result.status is ExecutionStatus.SUCCEEDED:
                    result = replace(result, body="", status=ExecutionStatus.CANCELED, error="operator canceled")
                poisoned = bool(result.metadata.get("cleanup_blocked") or result.metadata.get("review_required"))
                workspace_confirmed = (self.repo_cache is not None and not poisoned
                                       and state.get("evidence_source") == "worker"
                                       and getattr(active.executor, "pending_pointer", None))
                state.update(status="cleanup_blocked" if blocked else "completed", result=encode_result(result))
                if workspace_confirmed:
                    active.executor.publish_workspace()
                _write_json(directory / "state.json", state)
                if result.metadata.get("publication", {}).get("status") in ("published", "partial"):
                    (directory / "PUBLICATION-REVIEW.json").unlink()
                    evidence.sync_directory(directory)
                if workspace_confirmed and (directory / "WORKSPACE-REVIEW.json").exists():
                    (directory / "WORKSPACE-REVIEW.json").unlink()
                    evidence.sync_directory(directory)
                if poisoned or any(directory.glob("*-REVIEW.json")):
                    self.restrict_workspace(identity.key)
                elif self.repo_cache is None:
                    self.poisoned = any(self.jobs.glob("*/*-REVIEW.json"))
                del self.active_tasks[task["note_id"]]
        return state["result"]

    def _prepare_legacy_workspace(self, identity, baseline, remote):
        record = self.manager.store.get_workspace(identity.key)
        if record and record.base_sha != baseline.head_sha and record.source_branch == baseline.source_branch:
            observed = self.manager.status(identity)
            if observed.clean and observed.head_sha == record.base_sha:
                self.manager.sync(identity)
        self.manager.ensure(identity, baseline=baseline, remote_url=remote, allow_dirty=True)
        return self.manager.store.get_workspace(identity.key)

    def close(self):
        if self.active_tasks:
            raise ValueError("cannot close active broker")
        self.owner.close()


# r2 compatibility for the original Unix-socket deployment and its tests.
BrokerService = TaskManager


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            _, uid, _ = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid not in self.server.allowed_uids:
                raise ValueError("control peer denied")
            value = receive(self.request, max_frame=1024**2)
            operation = value.pop("op")
            if operation not in ("execute", "status", "logs", "cancel", "fence", "artifact"):
                raise ValueError("unsupported broker operation")
            send(self.request, {"result": getattr(self.server.runtime, operation)(**value)})
        except MaterialsExpired as exc:
            send(self.request, {"error": str(exc)})
        except Exception:
            try: send(self.request, {"error": "broker request failed; inspect note journal"})
            except OSError: pass


class BrokerServer(RuntimeServer):
    def __init__(self, path, backend, control_uid):
        super().__init__(path, backend, allowed_uids=(control_uid,))
        self.RequestHandlerClass = _Handler


def trusted_path(path):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        info = part.lstat()
        if part.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("root-owned, non-writable program/config ancestry required")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--socket", default="/run/real-agent-broker/broker.sock")
    parser.add_argument("--control-uid", type=int, default=997)
    args = parser.parse_args()
    if os.getuid() != 995:
        raise ValueError("broker must run as UID 995")
    os.umask(0o077)
    path = Path(args.config)
    trusted_path(path)
    for module in Path(__file__).parent.glob("*.py"):
        trusted_path(module)
    settings = json.loads(path.read_text())
    trusted_path(Path(settings["binary"]))
    verify_cgroup()
    client = RuntimeClient("/run/real-agent-compute/runtime.sock")
    def factory(manager, root):
        return OpenCodeExecutor(manager, client, root, settings["binary"], lambda: ModelGateway(**settings["provider"]))
    backend = BrokerService(settings["root"], settings["projects"], client, factory)
    try:
        server = BrokerServer(args.socket, backend, args.control_uid)
    except Exception:
        backend.close(); raise
    def stop(*_):
        for note_id in tuple(backend.active_tasks):
            backend.cancel(note_id)
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop);signal.signal(signal.SIGINT, stop)
    try: server.serve_forever(poll_interval=.2)
    finally: server.server_close();backend.close()


if __name__ == "__main__":
    main()
