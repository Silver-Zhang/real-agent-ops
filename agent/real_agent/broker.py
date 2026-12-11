"""Trusted Worker task execution, durable journals and recovery."""
from __future__ import annotations

import base64
from contextlib import nullcontext
import fcntl
import hashlib
import json
import logging
import math
import os
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace

from .config import issue_tasks_enabled
from .deployment import SITE
from .executor import ExecutionArtifacts, ExecutionContext, ExecutionResult, ExecutionStatus
from . import evidence
from .gitlab import GitLabError
from .hub_gitlab import HubGitLab
from .issue_development import draft_allowed, issue_intent, publish_development, resolve_source
from .task_routing import RouteError
from .job_tools import recover_edits
from .local_runtime import TERMINAL, _write_json
from .publication import Publication, PublicationRefused, confirm_interrupted, confirms_publication, publish
from .storage import TASK_START_RESERVE_BYTES, StorageBudget, StorageExceeded, available_storage
from .store import HUB_NOTE_ID_BASE, Store, Task
from .worker_baseline import WorkerBaseline, retire_review_objects
from .workspace import (GitRepositoryCache, MergeRequestBaseline, WorkspaceBaselineError,
                        WorkspaceGitError, WorkspaceIdentity, WorkspaceManager)

EVIDENCE_FREEZE_FAILED = "evidence freeze unavailable or unconfirmed"


def query_logs(directory):
    digests = {}
    for name in ("agent.stdout.log", "agent.stderr.log"):
        with (directory / name).open("rb") as stream:
            digests[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return digests


def materials_removed(state):
    return state.get("mr_cleaned_at") or state.get("issue_cleaned_at") or state.get("materials_expired_at")


class MaterialsExpired(ValueError):
    def __init__(self, state):
        if state.get("mr_cleaned_at"):
            message = "task materials removed when MR ended"
        elif state.get("issue_cleaned_at"):
            message = "task materials removed when Issue ended"
        else:
            message = "task materials expired"
        super().__init__(message)


def encode_result(result):
    return {**result.as_dict(), "body": result.body, "metadata": result.metadata}


def decode_result(data):
    return ExecutionResult(body=data.get("body", ""), status=ExecutionStatus(data["status"]),
                           summary=data.get("summary", ""), artifacts=ExecutionArtifacts.from_dict(data.get("artifacts")),
                           exit_code=data.get("exit_code"), duration_ms=data.get("duration_ms"),
                           executor_session_id=data.get("executor_session_id"), error=data.get("error", ""),
                           retryable=False, metadata=data.get("metadata", {}))


@dataclass
class ActiveTask:
    workspace: str
    canceling: threading.Event = field(default_factory=threading.Event)
    executor: object = None
    cleanup_uncertain: bool = False
    publishing: bool = False


class TaskManager:
    def __init__(self, root, projects, runtime_client, executor_factory, *, worker_workspace=True, agent_commit=None,
                 max_workers=SITE["resources"]["worker_policy"]["max_workers"],
                 max_timeout=SITE["resources"]["worker_policy"]["executor_timeout_seconds"], launcher=None, gitlab=None,
                 repo_cache_root=None, task_store=None, bot_username=SITE["gitlab"]["bot_username"], task_router=None):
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
        self.task_store = task_store
        self.task_router = task_router
        self.bot_username = bot_username
        self.blocked_workspaces = set()
        self.poisoned = False
        try:
            self.jobs = self.root / "jobs"
            self.jobs.mkdir(exist_ok=True)
            # Keep these journals opaque to a pre-Hub release during rollback.
            self.hub_jobs = self.root / "hub-jobs"
            self.hub_jobs.mkdir(mode=0o700, exist_ok=True)
            for entry in self.jobs.glob("note-*"):
                number = entry.name.removeprefix("note-")
                if number.isascii() and number.isdigit() and int(number) >= HUB_NOTE_ID_BASE:
                    destination = self.hub_jobs / entry.name
                    if not entry.is_dir() or entry.is_symlink() or os.path.lexists(destination):
                        raise ValueError("conflicting Real Hub journal during migration")
                    entry.rename(destination)
                    evidence.sync_directory(self.jobs)
                    evidence.sync_directory(self.hub_jobs)
            self.storage = None if worker_workspace else StorageBudget(self.root)
            self.repo_cache = self.manager = None
            if worker_workspace:
                self.repo_cache = GitRepositoryCache(repo_cache_root or self.root / "repos")
            else:
                self.manager = WorkspaceManager(Store(str(self.root / "workspaces.sqlite3")),
                                                workspace_root=self.root / "workspaces",
                                                repo_cache_root=self.root / "repos",
                                                git_timeout=SITE["resources"]["git"]["cache_command_seconds"])
            self.recover()
        except Exception:
            self.owner.close(); raise

    def recover(self):
        if self.repo_cache is None and list(self.jobs.glob("*/WORKSPACE-REVIEW.json")):
            raise ValueError("uncertain source rollback requires operator review")
        for path in (*self.jobs.glob("*/state.json"), *self.hub_jobs.glob("*/state.json")):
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
                if (identity.noteable_type == "Hub" and self.gitlab and self.task_store
                        and (path.parent / "hub-issue-write.json").is_file()):
                    request = self.task_store.hub_request(task["note_id"], task["author_id"])
                    if request:
                        receipt = HubGitLab(self.gitlab, SimpleNamespace(**task), path.parent, request["grants"],
                                            goal=task["body"]).receipt()
                        if receipt:
                            self.task_store.record_hub_issue(task["note_id"], receipt)
                            if state.get("result"):
                                state["result"].setdefault("metadata", {})["hub_issue"] = receipt
                                _write_json(path, state)
            intent = path.parent / "PUBLICATION-REVIEW.json"
            if task and state.get("issue_publication_plan"):
                if state["status"] == "publishing":
                    # Only a live queue claim may resume the frozen proposal. Startup
                    # never creates a remote write behind an already delivered reply.
                    if self.task_store:
                        self.task_store.issue_publication_checkpoint(task["note_id"])
                    continue
                if state.get("publication_receipt") and intent.is_file():
                    intent.unlink()
                    evidence.sync_directory(path.parent)
            elif task and self.repo_cache is not None and intent.is_file():
                try:
                    mr = MergeRequestBaseline(**state["request"]["baseline"])
                    receipt = confirm_interrupted(self.repo_cache, self.projects[str(task["project_id"])]["remote"],
                                                  json.loads(intent.read_text()), task, mr)
                    if receipt:
                        if receipt["branch"] != mr.source_branch:
                            receipt["status"] = "partial"  # The branch alone cannot prove Draft MR creation.
                        state["publication_receipt"] = receipt
                        if state.get("result"):
                            state["result"].setdefault("metadata", {})["publication"] = receipt
                        _write_json(path, state)
                        if self.task_store is not None:
                            self.task_store.record_publication(task["note_id"], receipt)
                        if receipt["status"] == "published":
                            intent.unlink()
                            evidence.sync_directory(path.parent)
                except (OSError, ValueError, RuntimeError, KeyError):
                    pass  # Unconfirmed effects remain fenced for review.
            if state["status"] == "cleanup_blocked" or self.requires_review(
                    path.parent, completed=state["status"] == "completed"):
                if self.repo_cache is not None and task:
                    self.blocked_workspaces.add(identity.key)
                    issue_task = identity.noteable_type == "Issue"
                    if (state["status"] in ("running", "cleanup_blocked") and self.launcher is not None
                            and (path.parent / "EXECUTION-REVIEW.json").is_file()
                            and (not issue_task or state["request"].get("baseline") is None or state.get("issue_development"))):
                        key = identity.worker_key
                        if issue_task and state.get("issue_development"):
                            key += f"-note-{task['note_id']}"
                        try:
                            self.launcher.stop(key)
                            marker = json.loads((path.parent / "EXECUTION-REVIEW.json").read_text())
                            if isinstance(marker, dict) and marker.get("review_objects") == path.parent.name:
                                control = self.launcher.paths(key)[0]
                                retire_review_objects(control, path.parent.name)
                        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                            logging.getLogger(__name__).warning("Could not confirm interrupted Worker stop for %s: %s",
                                                                key, exc)
                        if not issue_task or state.get("issue_development"):
                            try:
                                # Fence only this interrupted note; Runtime retains the build.
                                self.client.call("environment", key=key, lease=path.parent.name, action="abort")
                            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                                logging.getLogger(__name__).warning("Could not release interrupted lease for %s: %s",
                                                                    path.parent.name, exc)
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
                status=ExecutionStatus.FAILED, error="broker restarted; source/rescue retained, note not replayed",
                metadata={"publication": state["publication_receipt"]} if state.get("publication_receipt") else {})))
            _write_json(path, state)

    def requires_review(self, directory, *, completed=False):
        for marker in directory.glob("*-REVIEW.json"):
            if self.repo_cache is not None and marker.name == "EVIDENCE-REVIEW.json":
                try:
                    reason = json.loads(marker.read_text()).get("reason")
                    if reason == "frozen evidence verification failed" or (completed and reason == EVIDENCE_FREEZE_FAILED):
                        continue  # A missing historical artifact does not occupy the Worker.
                except (OSError, ValueError, AttributeError):
                    pass
            return True
        return False

    def directory(self, note_id):
        if type(note_id) is not int or note_id <= 0:
            raise ValueError("invalid note id")
        return (self.hub_jobs if note_id >= HUB_NOTE_ID_BASE else self.jobs) / f"note-{note_id}"

    def status(self, note_id):
        with self.lock:
            return json.loads((self.directory(note_id) / "state.json").read_text())

    def hub_baseline(self, note_id):
        if type(note_id) is not int or note_id < HUB_NOTE_ID_BASE:
            raise ValueError("invalid Real Hub note id")
        try:
            journal = self.status(note_id)
        except FileNotFoundError:
            return None
        request = journal.get("request") or {}
        if request.get("task", {}).get("noteable_type") == "Hub":
            return request.get("baseline")
        return None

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

    def request_stop(self, project_id, iid, note_id, actor_id, *, noteable_type="MergeRequest"):
        # The same lock protects admission, publication and finalization.
        with self.lock:
            active = self.active_tasks.get(note_id)
            running_allowed = not active.publishing if active else not (self.directory(note_id) / "state.json").exists()
            status = self.task_store.request_stop(project_id, iid, note_id, actor_id,
                                                  running_allowed=running_allowed, noteable_type=noteable_type)
            if status == "stopping" and active is not None and not active.canceling.is_set():
                self.cancel(note_id)
            return status

    def request_pause(self, project_id, iid, note_id, actor_id, *, noteable_type="MergeRequest"):
        with self.lock:
            active = self.active_tasks.get(note_id)
            task = self.task_store.get_task(note_id)
            # A separately authorized publication may already have crossed its
            # write boundary. Let that operation and its receipt settle normally.
            running_allowed = not (
                (active and active.publishing) or (task and confirms_publication(task.body, self.bot_username))
            )
            return self.task_store.request_pause(project_id, iid, note_id, actor_id,
                                                 running_allowed=running_allowed, noteable_type=noteable_type)

    def request_resume(self, project_id, iid, note_id, actor_id, *, noteable_type="MergeRequest"):
        return self.task_store.resume_paused(project_id, iid, note_id, noteable_type=noteable_type)

    def request_retry(self, project_id, iid, note_id, actor_id, expected_attempt, *, noteable_type="MergeRequest"):
        with self.lock:
            task = self.task_store.get_task(note_id)
            if task is None or (task.project_id, task.noteable_iid, task.noteable_type, task.mode) != (
                project_id, iid, noteable_type, "live"
            ):
                return "not_found"
            if self.directory(note_id).exists() or confirms_publication(task.body, self.bot_username):
                return "cannot_retry"
            return self.task_store.retry_failed(project_id, iid, note_id, actor_id, expected_attempt, noteable_type=noteable_type)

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
            if state.get("publication_approval"):
                return {}, b""
            if state.get("query_logs"):
                if state["query_logs"] != query_logs(directory):
                    raise ValueError("query logs changed")
                return {}, b""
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

    def propose_publication(self, state, active, baseline, result, context):
        request = getattr(active.executor, "publication", None)
        if request is None or active.canceling.is_set():
            return result
        if self.gitlab is None or context.expired() or not result.metadata.get("workspace_verified"):
            return replace(result, body=result.body + "\n\n源码发布提案未能核验，请重新提出发布请求。")
        mode, plan = request
        state["publication_proposal"] = {"mode": mode, **asdict(plan)}
        destination = (f"更新当前 MR 的源分支 `{baseline.source_branch}`" if mode == "source"
                       else f"创建指向 `{baseline.source_branch}` 的独立 Draft MR（{plan.title}）")
        files = "\n".join(f"    {json.dumps(name, ensure_ascii=False)}" for name in plan.files)
        header = (f"**待确认源码发布**\n\n将{destination}，基线 `{baseline.head_sha}`。\n\n{files}"
                  f"\n\n核对后，请原发起人在本讨论 @{self.bot_username} 回复同意发布。")
        return replace(result, body=header + "\n\n" + result.body,
                       metadata={**result.metadata, "publication_proposal": True})

    def finish_issue_publication(self, directory, state):
        task = state["request"]["task"]
        project = self.projects[str(task["project_id"])]
        result = decode_result(state["issue_result"])
        try:
            self.verify_artifact(directory, state)
            if task.get("noteable_type") == "Hub":
                saved = self.task_store.get_task(task["note_id"]) if self.task_store is not None else None
                grant = self.task_store.hub_request(task["note_id"], task["author_id"]) if saved else None
                if (project.get("allow_hub_tasks") is not True or grant is None or "draft" not in grant["grants"]
                        or saved.body != task["body"] or saved.mode != "live" or saved.project_id != task["project_id"]
                        or saved.noteable_iid != task["noteable_iid"]):
                    raise PublicationRefused("本次 Real Hub 委托未获远端发布授权。")
            elif not issue_tasks_enabled(project) or project.get("allow_issue_development") is not True:
                raise PublicationRefused("项目当前未授权 Issue 源码发布。")
            baseline = MergeRequestBaseline(**state["request"]["baseline"])
            source = WorkerBaseline(self.repo_cache, self.repo_cache.repo_path(baseline.cache_project_id), baseline)
            timeout = time.monotonic() + 45
            receipt = publish_development(self.gitlab, source, directory, task, project,
                                          state["issue_development"], state["issue_publication_plan"], timeout)
            state["publication_receipt"] = receipt
            delivery = f"交付 MR !{receipt['mr_iid']}，提交 {receipt['commit']}。"
            result = replace(result, body=result.body + "\n\n" + delivery + " " + receipt["draft_mr"],
                             metadata={**result.metadata, "publication": receipt})
        except (GitLabError, OSError, ValueError, RuntimeError, KeyError) as exc:
            if isinstance(exc, OSError) or isinstance(exc, GitLabError) and exc.status not in (400, 401, 403, 404, 413, 422):
                # Retry through the queue, releasing the Worker. No final reply until
                # a remote receipt or a definitive refusal can be delivered.
                return ExecutionResult(status=ExecutionStatus.FAILED, error="awaiting publication receipt",
                                       metadata={"issue_publication_pending": True})
            reason = str(exc) if isinstance(exc, PublicationRefused) else "GitLab 发布条件或本地交付材料未通过核验。"
            failure = {"issue_delivery_notice": reason, "issue_publication_refused": True}
            try:
                intent = issue_intent(directory, task, state["issue_development"], state["request"]["baseline"]["iid"])
            except (OSError, ValueError, KeyError):
                # Keep a malformed or foreign marker fenced for inspection.
                result = replace(result, body=result.body + "\n\n" + reason, metadata={**result.metadata, **failure})
                state.update(status="completed", result=encode_result(result))
                _write_json(directory / "state.json", state)
                return result
            if intent:
                # This is the attempted commit. A refusal cannot attest either the branch or the MR.
                failure["publication"] = state["publication_receipt"] = {**intent, "status": "unconfirmed"}
            result = replace(result, body=result.body + "\n\n" + reason, metadata={**result.metadata, **failure})
        # Persist the terminal result and its receipt before releasing the write fence.
        state.update(status="completed", result=encode_result(result))
        _write_json(directory / "state.json", state)
        (directory / "PUBLICATION-REVIEW.json").unlink(missing_ok=True)
        evidence.sync_directory(directory)
        return result

    def approve_publication(self, active, baseline, directory, task, state):
        """Publish only the frozen files disclosed in the last delivered proposal."""
        status = "failed"
        receipt = {}
        try:
            pending = self.task_store.latest_discussion_reply(task)
            if (pending is None or pending.author_id != task["author_id"] or pending.state != "replied"
                    or not json.loads(pending.result_json or "{}").get("publication_proposal")):
                raise PublicationRefused("本讨论没有由你发起、可确认的最新发布提案。")
            if not any(note.get("id") == pending.reply_note_id and note.get("body") == pending.reply_body
                       for note in self.gitlab.discussion(pending)):
                raise PublicationRefused("原讨论里的发布提案已变化，请重新生成。")
            original = self.status(pending.note_id)
            if (baseline.closed or original["request"]["baseline"] != state["request"]["baseline"]
                    or original.get("evidence_source") != "worker"):
                raise PublicationRefused("MR 已结束或源分支已变化，请重新生成发布提案。")
            original_directory = self.directory(pending.note_id)
            self.verify_artifact(original_directory, original)
            payload = original["publication_proposal"]
            mode = payload["mode"]
            plan = Publication.parse(**{**payload, "files": list(payload["files"])})
            with self.lock:
                if active.canceling.is_set():
                    raise PublicationRefused("本次发布已取消。")
                if original.get("publication_consumed_by"):
                    raise PublicationRefused("这份发布提案已经处理，请核对原讨论中的结果。")
                active.publishing = True
                original["publication_consumed_by"] = task["note_id"]
                _write_json(original_directory / "state.json", original)
                state["publication_approval"] = pending.note_id
                _write_json(directory / "state.json", state)
            source = WorkerBaseline(self.repo_cache, self.repo_cache.repo_path(baseline.cache_project_id), baseline)
            receipt = publish(self.gitlab, source, directory, task, mode, plan, patch_directory=original_directory)
            status = receipt["status"]
            body = f"已推送 `{receipt['branch']}`，提交 `{receipt['commit']}`。"
            if "draft_mr" in receipt:
                body += f" [Draft MR]({receipt['draft_mr']})"
            elif status == "partial":
                body += " Draft MR 创建结果待核对。"
        except PublicationRefused as exc:
            body = "发布未完成。 " + str(exc)
        except (GitLabError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            body = "发布未完成。请核对已保存的发布提案和任务记录。"
        with self.lock:
            result = ExecutionResult(body=body, metadata={
                "history_source": "publication", "evidence_verified": True,
                "publication": receipt or {"status": status},
            })
            # No source checkout was opened for the approval itself.
            state.update(status="completed", result=encode_result(result))
            state.setdefault("publication_approval", True)
            _write_json(directory / "state.json", state)
            if status in ("published", "partial"):
                (directory / "PUBLICATION-REVIEW.json").unlink()
                evidence.sync_directory(directory)
            elif self.requires_review(directory, completed=True):
                self.restrict_workspace(active.workspace)
            del self.active_tasks[task["note_id"]]
        return state["result"]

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
        if state.get("query_logs") or state.get("publication_approval"):
            if member is not None:
                raise ValueError("task has no source artifact")
            return {"workspace": identity.key, "snapshot": None, "patch": None, "manifest": None, "evidence": None,
                    "query_logs": state.get("query_logs"), "scope": "task without a source checkout"}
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
        return min(settings.get("timeout_seconds", self.max_timeout), self.max_timeout)

    def reinitialize_missing_workspace(self, identity, task, previous_note):
        if (self.task_store is None or self.launcher is None or self.gitlab is None
                or identity.noteable_type != "MergeRequest"):
            return False
        key = identity.worker_key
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
        if current.noteable_type == "Hub":
            return [{"note_id": row.note_id, "goal": row.body[:4096], "response": row.reply_body[:4096]}
                    for row in sent if row.reply_body]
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
        if "prior" in request:
            fields.add("prior")
        if set(request) != fields or type(request["version"]) is not int or request["version"] != 1:
            raise ValueError("invalid broker request")
        task = dict(request["task"])
        identity = WorkspaceIdentity(task["project_id"], task["noteable_type"], task["noteable_iid"])
        project = self.projects[str(identity.project_id)]
        issue_task = identity.noteable_type == "Issue"
        hub_task = identity.noteable_type == "Hub"
        if hub_task:
            registered = self.task_store.get_task(task["note_id"]) if self.task_store is not None else None
            if (project.get("allow_hub_tasks") is not True or self.repo_cache is None or registered is None
                    or registered.workspace_key != identity.key or registered.author_id != task["author_id"]
                    or registered.discussion_id != task["discussion_id"] or registered.body != task["body"]):
                raise ValueError("Real Hub task is outside the registered scope")
            hub_request = self.task_store.hub_request(task["note_id"], task["author_id"])
            if hub_request is None or registered.mode != task["mode"]:
                raise ValueError("Real Hub request authorization is unavailable")
        if issue_task and self.repo_cache is None:
            return encode_result(ExecutionResult(status=ExecutionStatus.FAILED,
                error="Issue queries require the repository-backed Worker broker",
                metadata={"admission_reason": "issue_executor_unavailable"}))
        if self.repo_cache is None and "prior" in request:
            raise ValueError("invalid legacy broker request")
        allowed_mrs = project.get("merge_requests")
        if issue_task:
            if not issue_tasks_enabled(project):
                return encode_result(ExecutionResult(status=ExecutionStatus.FAILED,
                    error="Issue task outside project scope",
                    metadata={"admission_reason": "issue_assignment_not_allowed"}))
            if request["baseline"] is not None or self.gitlab is None:
                raise ValueError("invalid Issue broker request")
        elif not hub_task and allowed_mrs is not None and identity.iid not in allowed_mrs:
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
        baseline = None if issue_task else MergeRequestBaseline(**request["baseline"])
        if baseline is not None:
            if (baseline.project_id, baseline.iid) != (identity.project_id, identity.iid):
                raise ValueError("baseline identity mismatch")
            if baseline.source_project_id != identity.project_id and (
                    self.repo_cache is None or not project.get("allow_forks")):
                raise ValueError("cross-fork source is not authorized for this target")
        directory = self.directory(task["note_id"])
        fingerprint = hashlib.sha256(json.dumps({"task": task, "baseline": request["baseline"]}, sort_keys=True).encode()).hexdigest()
        interrupted = self.task_store.stopped_predecessor(task) if self.task_store else None
        with self.lock:
            if self.task_store and self.task_store.stop_requested(task["note_id"]):
                return encode_result(ExecutionResult(status=ExecutionStatus.CANCELED, error="stopped before admission"))
            if (directory / "state.json").exists():
                previous = self.status(task["note_id"])
                if previous["fingerprint"] is None:
                    return previous["result"]  # cancellation tombstone, never replay
                if previous["fingerprint"] != fingerprint:
                    raise ValueError("note id bound to other inputs")
                if materials_removed(previous):
                    return previous["result"]
                if previous["status"] == "publishing" and previous.get("issue_publication_plan"):
                    if task["note_id"] in self.active_tasks:
                        return {"pending": True}
                    self.active_tasks[task["note_id"]] = ActiveTask(identity.key, publishing=True)
                else:
                    if previous.get("result", {}).get("status") == "succeeded":
                        self.verify_artifact(directory, previous)
                    return previous.get("result") or {"pending": True}
            else:
                previous = None
        if previous is not None:
            # Git and GitLab may be slow. Keep the note fenced without holding
            # the global admission lock while reconciling the publication.
            try:
                return encode_result(self.finish_issue_publication(directory, previous))
            finally:
                with self.lock:
                    del self.active_tasks[task["note_id"]]
        with self.lock:
            if (directory / "state.json").exists():
                return {"pending": True}
            if self.task_store and self.task_store.stop_requested(task["note_id"]):
                return encode_result(ExecutionResult(status=ExecutionStatus.CANCELED, error="stopped before admission"))
            if self.task_store and self.task_store.pause_requested(task["note_id"]):
                # No route, sandbox or GitLab write has been started. The
                # consumer settles this checkpoint after the broker returns.
                return encode_result(ExecutionResult(status=ExecutionStatus.CANCELED,
                                                      metadata={"pause_before_execution": True}))
            if self.poisoned:
                raise ValueError("broker admission blocked")
            if identity.key in self.blocked_workspaces:
                return encode_result(ExecutionResult(status=ExecutionStatus.FAILED,
                    error="workspace requires operator review", metadata={"review_required": True}))
            if len(self.active_tasks) >= self.max_workers or any(
                    active.workspace == identity.key for active in self.active_tasks.values()):
                raise ValueError("workspace already in use or task limit reached")
            self.check_storage(reserve=TASK_START_RESERVE_BYTES)
            directory.mkdir(mode=0o700)
            state = {"status": "preparing", "fingerprint": fingerprint, "request": request, "agent_commit": self.agent_commit}
            if profile != "default":
                state["source_profile"] = profile
            _write_json(directory / "state.json", state)
            active = self.active_tasks[task["note_id"]] = ActiveTask(identity.key)
        admitted = time.monotonic()
        route = None
        if self.task_router is not None:
            try:
                if self.task_store and task["mode"] == "live":
                    self.task_store.record_progress(task["note_id"], "selecting_route")
                previous_route = self.task_store.discussion_route(task) if self.task_store else None
                route = self.task_router.select(
                    project, task["body"], previous_route,
                    merge_request=identity.noteable_type == "MergeRequest", closed=bool(baseline and baseline.closed),
                    has_history=bool(interrupted or request.get("prior", {}).get("discussion_notes")),
                    timeout=min(10, (timeout - 1) / 4) if timeout else 10,
                )
                if active.canceling.is_set():
                    raise RouteError("任务在分流期间已取消。")
                authorization = (identity.noteable_type == "MergeRequest" and self.repo_cache is not None and self.task_store is not None
                                 and self.gitlab is not None and task["mode"] == "live"
                                 and confirms_publication(task["body"], self.bot_username))
                if route.action == "confirm_publication" and not authorization:
                    raise RouteError("请原发起人在原讨论单独点名 Agent 并回复同意发布。")
                state["task_action"] = "confirm_publication" if authorization else route.action
            except Exception as exc:
                message = str(exc) if isinstance(exc, RouteError) else "任务分流初始化失败。请重新发起任务。"
                if not isinstance(exc, RouteError):
                    logging.getLogger(__name__).warning("Task routing could not start: %s", type(exc).__name__)
                result = encode_result(ExecutionResult(
                    status=ExecutionStatus.CANCELED if active.canceling.is_set() else ExecutionStatus.FAILED,
                    error="task route unavailable",
                    metadata={"admission_reason": "task_route_unavailable", "route_error": message}))
                with self.lock:
                    _write_json(directory / "state.json", {**state, "status": "completed", "result": result})
                    del self.active_tasks[task["note_id"]]
                return result
        if state.get("task_action") == "confirm_publication":
            return self.approve_publication(active, baseline, directory, task, state)
        if self.task_store and task["mode"] == "live":
            self.task_store.record_progress(task["note_id"], "preparing_worker")
        result = ExecutionResult(status=ExecutionStatus.FAILED, error="broker preparation failed")
        workflow = route.workflow if route and self.repo_cache is not None else None
        query_only = self.repo_cache is not None and (issue_task or workflow is not None or baseline.closed
                                                      or bool(route and route.action in ("gitlab", "catalog")))
        source = self.manager
        workspace = None
        try:
            if issue_task:
                source = None
                deadline = min(admitted + timeout, time.monotonic() + 12) if timeout else time.monotonic() + 12
                issue_context = self.gitlab.issue_context(identity.project_id, identity.iid, deadline=deadline)
                state["issue_context_sha256"] = hashlib.sha256(
                    json.dumps(issue_context, sort_keys=True).encode()
                ).hexdigest()
                resolved = None
                if project.get("allow_issue_development") is True:
                    binding = self.task_store.issue_publication(task) if self.task_store else None
                    try:
                        resolved = resolve_source(self.gitlab, task, project, issue_context, deadline, binding=binding)
                    except RouteError as exc:
                        state["issue_checkout_reason"] = str(exc)
                if resolved:
                    origin, baseline, development = resolved
                    state["issue_development"] = development
                    state["request"] = {**request, "baseline": asdict(baseline)}
                    source = WorkerBaseline.prepare(self.repo_cache, origin, baseline, project["remote"])
                    query_only = False
                else:
                    state["issue_references_only"] = True
            elif hub_task:
                source = WorkerBaseline.prepare(self.repo_cache, identity, baseline, project["remote"])
                state["hub_context"] = {"contact": registered.note_type, "project": task["project_path"],
                                        "project_id": task["project_id"], "conversation_id": identity.iid,
                                        "attachments": hub_request["attachments"],
                                        "grants": hub_request["grants"] if task["mode"] == "live" else []}
                if "draft" in state["hub_context"]["grants"]:
                    state["issue_development"] = {"allow_draft": True, "fork": project.get("issue_fork_project_id"),
                                                  "target_branch": baseline.target_branch, "target_sha": baseline.head_sha}
            elif workflow:
                # Verify open MRs against the usual source. A closed MR may only
                # retain the target project's MR head ref after source deletion.
                source = WorkerBaseline.prepare(self.repo_cache, identity, baseline, project["remote"],
                                                review_mr_ref=baseline.closed)
            elif query_only:
                source = WorkerBaseline(self.repo_cache, self.repo_cache.repo_path(baseline.cache_project_id), baseline)
            elif self.repo_cache is not None:
                source = WorkerBaseline.prepare(self.repo_cache, identity, baseline, project["remote"])
            else:
                workspace = self._prepare_legacy_workspace(identity, baseline, project["remote"])
            self.check_storage()
            if timeout and time.monotonic() - admitted >= timeout:
                raise TimeoutError("preparation deadline exceeded")
            history = []
            session = None
            prior = request.get("prior", {})
            reinitialized = not query_only and self.reinitialize_missing_workspace(identity, task, prior.get("workspace_note"))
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
                    if not issue_task:
                        unavailable.append(int(previous_path.parent.name.removeprefix("note-")))
                    continue
                if issue_task and previous.get("issue_references_only") is not True:
                    current = state.get("issue_development") or {}
                    past = previous.get("issue_development") or {}
                    origin = previous.get("request", {}).get("task", {})
                    bound = current.get("binding")
                    previous_receipt = previous.get("publication_receipt")
                    same_delivery = bound and previous_receipt and bound == previous_receipt
                    if (origin.get("author_id") != task["author_id"] or not current or not past
                            or not same_delivery and (past.get("source_project"), past.get("source_mr")) !=
                                                       (current.get("source_project"), current.get("source_mr"))):
                        session = None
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
                    if previous.get("query_logs") and outcome.get("metadata", {}).get("review_baseline_verified"):
                        continue  # Fresh review role sessions never replace the ordinary discussion CLI.
                    session = {"note": original["note_id"], "previous_adapter": outcome.get("metadata", {}).get("adapter"),
                               "session": outcome.get("executor_session_id")}
                    if route and outcome.get("metadata", {}).get("session_binding") != route.first["binding"]:
                        session = None
                    if issue_task and previous.get("issue_context_sha256") != state["issue_context_sha256"]:
                        session = None
            if unavailable:
                history_budget = timeout - (time.monotonic() - admitted) if timeout else 3
                published = self.published_history(task, unavailable, history_budget)
                by_note = {item["note_id"]: item for item in history + published}
                history = [by_note[note] for note in prior["discussion_notes"] if note in by_note]
            if interrupted:
                history.append(interrupted)
            envelope = {"previous_notes": history[-2:], "current_goal": task["body"], "discussion_session": session}
            if hub_task:
                envelope["hub_context"] = state["hub_context"]
            if query_only:
                envelope["query_only"] = True
            if issue_task:
                envelope["issue_context"] = issue_context
                if development := state.get("issue_development"):
                    envelope["issue_development"] = development
                if reason := state.get("issue_checkout_reason"):
                    envelope["issue_checkout_reason"] = reason
            if workflow:
                envelope["workflow"] = workflow
            if unavailable and any(note not in by_note for note in unavailable):
                envelope["discussion_history_incomplete"] = True
            if reinitialized:
                envelope["workspace_reinitialized"] = reinitialized
            if "prior" in request:
                envelope["workspace_predecessor"] = None if issue_task and state.get("issue_development") else prior["workspace_note"]
            goal = json.dumps(envelope, ensure_ascii=False)
            state["context_note_ids"] = [item["note_id"] for item in history[-2:]]
            state["context_sha256"] = hashlib.sha256(goal.encode()).hexdigest()
            context_task = Task(**{**task, "body": goal}, note_type=None, state="running", attempts=1, session_key=identity.key,
                                workspace_key=identity.key, created_at="", updated_at="")
            context = ExecutionContext(task=context_task, session=None, workspace=workspace,
                                       turn=1, timeout_seconds=request["timeout"], started_monotonic=admitted)
            with self.lock:
                active.executor = (self.factory(source, directory.parent, route) if route else
                                   self.factory(source, directory.parent))
                if active.canceling.is_set():
                    raise ValueError("canceled before sandbox admission")
                state["status"] = "running"
                _write_json(directory / "state.json", state)
            _write_json(directory / "BROKER-REVIEW.json", {"reason": "executor outcome/cleanup not confirmed"})
            result = active.executor.execute(context)
            if workflow:
                result = replace(result, metadata={**result.metadata, "review_summary_only": route.action == "review_summary"})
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
            if isinstance(exc, RouteError):
                result.metadata["route_error"] = str(exc)
            if issue_task and "issue_context_sha256" not in state:
                result.metadata["admission_reason"] = "issue_context_unavailable"
        finally:
            # A slot is released only after recording a durable terminal result.
            # The legacy broker still shuts admission globally until then.
            if self.repo_cache is None:
                self.poisoned = True
            blocked = bool(result.metadata.get("cleanup_blocked")) or any((directory / name).exists() for name in
                         ("EXECUTION-REVIEW.json", "BROKER-REVIEW.json", "CLEANUP-REVIEW.json"))
            had_review = result.metadata.get("review_required")
            try:
                if blocked: raise ValueError("executor not quiescent")
                if query_only:
                    if result.status is ExecutionStatus.SUCCEEDED:
                        state["query_logs"] = query_logs(directory)
                        if workflow and result.metadata.get("mr_review"):
                            result.metadata["review_baseline_verified"] = True
                    result = replace(result, executor_session_id=result.executor_session_id if issue_task else None,
                                     metadata={**result.metadata, "history_source": "gitlab-query"})
                elif self.repo_cache is not None and source is None:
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
                                                   "evidence_verified": bool(state.get("query_logs")) or state.get("evidence") is not None,
                                                   "workspace_verified": state.get("evidence_source") == "worker"})
            except Exception:
                state["artifact_error"] = EVIDENCE_FREEZE_FAILED
                result = replace(result, body="", status=ExecutionStatus.FAILED,
                                 error="evidence/cleanup unconfirmed; source and logs retained for review",
                                 metadata={**result.metadata, "evidence_verified": False, "review_required": True,
                                           "cleanup_blocked": blocked})
                _write_json(directory / "EVIDENCE-REVIEW.json", {"reason": state["artifact_error"]})
            if issue_task and state.get("issue_development"):
                result = replace(result, metadata={**result.metadata, "issue_development": state["issue_development"]})
            development = state.get("issue_development") or {}
            if hub_task and development and (linked_issue := result.metadata.get("hub_issue")):
                development["linked_issue"] = linked_issue["iid"]
            if (development and task["mode"] == "live" and not blocked and result.deliverable
                    and draft_allowed(development)):
                proposal = getattr(active.executor, "publication", None)
                if result.metadata.get("workspace_verified") and proposal and not context.expired():
                    with self.lock:
                        if not active.canceling.is_set():
                            active.publishing = True
                    if active.publishing:
                        if getattr(active.executor, "pending_pointer", None):
                            active.executor.publish_workspace()
                            (directory / "WORKSPACE-REVIEW.json").unlink(missing_ok=True)
                        mode, plan = proposal
                        state.update(issue_publication_plan={**asdict(plan), "files": list(plan.files), "mode": mode},
                                     status="publishing", issue_result=encode_result(result))
                        _write_json(directory / "state.json", state)
                        if self.task_store:
                            self.task_store.issue_publication_checkpoint(task["note_id"])
                        result = self.finish_issue_publication(directory, state)
                else:
                    reason = "未得到可核验的提交文件清单或本次执行已到期，已保留本地成果。"
                    result = replace(result, body=result.body + "\n\n" + reason,
                                     metadata={**result.metadata, "issue_delivery_notice": reason, "issue_publication_refused": True})
            if result.metadata.get("issue_publication_pending"):
                with self.lock:
                    del self.active_tasks[task["note_id"]]
                return encode_result(result)
            if identity.noteable_type == "MergeRequest" and self.repo_cache is not None and not blocked and result.status is ExecutionStatus.SUCCEEDED:
                result = self.propose_publication(state, active, baseline, result, context)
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
                if workspace_confirmed and (directory / "WORKSPACE-REVIEW.json").exists():
                    (directory / "WORKSPACE-REVIEW.json").unlink()
                    evidence.sync_directory(directory)
                if blocked or had_review or self.requires_review(directory, completed=True) or (
                        self.repo_cache is None and poisoned):
                    self.restrict_workspace(identity.key)
                elif self.repo_cache is None:
                    self.poisoned = any(self.jobs.glob("*/*-REVIEW.json")) or any(self.hub_jobs.glob("*/*-REVIEW.json"))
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


def trusted_path(path):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        info = part.lstat()
        if part.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("root-owned, non-writable program/config ancestry required")
