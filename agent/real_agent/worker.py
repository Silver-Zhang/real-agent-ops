"""Serial task execution and GitLab discussion delivery.

SQLite records the outgoing note and intended terminal state before posting.
After an uncertain delivery, only an exact receipt from the bot's own account
can complete the task. Explicit HTTP refusals can be retried after readback.
Terminal execution errors get a separate, sanitized status notice.
"""

from __future__ import annotations

from dataclasses import replace
import json
import logging
import threading
import time
from typing import Callable

from .config import Config
from .executor import (
    ExecutionContext,
    ExecutionResult,
    Executor,
    ExecutorCanceled,
    ExecutorError,
    ExecutorNeedsReview,
    ExecutorPreflightError,
    ExecutionStatus,
    SupportsCancel,
)
from .gitlab import GitLabClient, GitLabError, GitLabReplyRefused, literal_quick_actions, reply_rejected
from .publication import confirms_publication
from .review_delivery import ReviewDelivery, review_summary
from .store import STATE_SENDING, Store, Task
from .task_presentation import route_footer, strip_route_footer
from .workspace import (
    WorkspaceBaselineError,
    WorkspaceConfigError,
    WorkspaceIdentity,
    WorkspaceManager,
)

LOGGER = logging.getLogger(__name__)


class Worker(threading.Thread):
    def __init__(
        self,
        *,
        store: Store,
        executor: Executor,
        gitlab: GitLabClient | None,
        poll_interval: float = Config.poll_interval,
        max_attempts: int = Config.max_attempts,
        dry_run: bool = False,
        timeout_seconds: float = Config.executor_timeout_seconds,
        workspace_manager: WorkspaceManager | None = None,
        baseline_resolver=None,
        stop_event: threading.Event | None = None,
        dispatch_file=None,
        reconcile=True,
        reply_worker=None,
        on_task_done: Callable[[Task, ExecutionResult | None], None] | None = None,
        on_task_settled: Callable[[Task], None] | None = None,
        bot_username: str = Config.bot_username,
    ):
        super().__init__(name="real-agent-worker", daemon=True)
        self.store = store
        self.executor = executor
        self.gitlab = gitlab
        self.reply_worker = reply_worker
        self.bot_username = bot_username
        self.poll_interval = poll_interval
        self.max_attempts = max_attempts
        self.dry_run = dry_run
        self.timeout_seconds = timeout_seconds
        #: ``None`` keeps the Stage 3 behaviour: the workspace row is a record
        #: of "a task touched this MR", with no checkout on disk.
        self.workspace_manager = workspace_manager
        #: ``identity -> MergeRequestBaseline | None``. Required as soon as a
        #: manager is configured: the source branch and reviewed head must come
        #: from GitLab, never from a guess.
        self.baseline_resolver = baseline_resolver
        self.stop_event = stop_event or threading.Event()
        self.on_task_done = on_task_done
        self.on_task_settled = on_task_settled
        self.processed = 0
        self.next_delivery_check = 0.0
        self.reconcile = reconcile
        self.dispatch_file = dispatch_file

    # -- loop -------------------------------------------------------------

    def run(self) -> None:  # pragma: no cover - exercised via process_one
        LOGGER.info("worker started (executor=%s, dry_run=%s)", self.executor.name, self.dry_run)
        while not self.stop_event.is_set():
            try:
                if not self.process_one():
                    self.stop_event.wait(self.poll_interval)
            except Exception:  # keep the thread alive; state is in SQLite
                LOGGER.exception("unexpected worker error")
                self.stop_event.wait(self.poll_interval)
        LOGGER.info("worker stopped after %d task(s)", self.processed)

    def stop(self) -> None:
        self.stop_event.set()
        # Ask a cooperative executor to abandon its current run. Executors that
        # cannot are simply left to finish; the state machine stays consistent.
        if isinstance(self.executor, SupportsCancel):
            try:
                self.executor.cancel()
            except Exception:  # pragma: no cover - cancel must never raise here
                LOGGER.exception("executor.cancel() failed")

    # -- one unit of work -------------------------------------------------

    def process_one(self) -> bool:
        """Claim and process a single task. Returns False when the queue is empty."""
        if self.reconcile and not self.dry_run and self.gitlab and time.monotonic() >= self.next_delivery_check:
            self.next_delivery_check = time.monotonic() + 300
            self.reconcile_deliveries()
        project = None
        if self.dispatch_file is not None:
            try:
                selection = self.dispatch_file.read_text().strip()
            except FileNotFoundError:
                pass  # Normal operation serves every registered project.
            else:
                if selection == "pause":
                    return False
                if not selection.isascii() or not selection.isdigit() or int(selection) < 1:
                    raise ValueError("invalid deployment dispatch selection")
                project = int(selection)
        task = self.store.claim_next(self.max_attempts, project, allow_prepared_delivery=not self.dry_run)
        if task is None:
            return False
        pause_before_execution = False
        try:
            if task.state == STATE_SENDING:
                # Resume an immutable delivery checkpoint without another CLI
                # turn or rebuilding the outgoing note.
                self._send_prepared(task)
            elif self.store.finish_stopped(task.note_id):
                return True
            elif task.attempt_limit_reached:
                self._finish_failure(task, "attempt limit reached", target="failed")
            elif self.store.pause_requested(task.note_id):
                pause_before_execution = True
            else:
                pause_before_execution = self._execute(task)
        except Exception:
            self.store.hold_if_interrupted(task.note_id, "task interrupted during processing")
            raise
        finally:
            if pause_before_execution:
                self.store.finish_pause_before_execution(task.note_id)
            else:
                self.store.finish_stopped(task.note_id)
            self.processed += 1
            if self.on_task_settled:
                self.on_task_settled(task)
        return True

    def _execute(self, task: Task) -> bool | None:
        session = self.store.get_session(task.session_key)
        turn = (session.turns + 1) if session else 1

        if self.workspace_manager is None:
            workspace = self.store.touch_workspace(
                key=task.workspace_key,
                project_id=task.project_id,
                noteable_type=task.noteable_type,
                noteable_iid=task.noteable_iid,
                path=None,
            )
        else:
            try:
                workspace = self._prepare_workspace(task)
            except WorkspaceConfigError as exc:
                # A configuration gap will not fix itself between attempts.
                LOGGER.error("workspace not configured for note %s: %s", task.note_id, exc)
                self._handle_failure(task, f"workspace: {exc}",
                                     retryable=False)
                return
            except Exception as exc:
                LOGGER.exception("workspace preparation failed for note %s", task.note_id)
                # A checkout failure is usually environmental (network, disk,
                # a stale mirror), so it is retried within max_attempts.
                self._handle_failure(task, f"workspace: {exc}",
                                     retryable=True)
                return

        discussion_notes, predecessor = self.store.prior_notes(task)
        context = ExecutionContext(
            discussion_notes=discussion_notes, workspace_predecessor=predecessor,
            task=replace(task, mode="dry_run") if self.dry_run and task.mode == "live" else task,
            session=session,
            workspace=workspace,
            turn=turn,
            timeout_seconds=self.timeout_seconds,
        )

        started = time.monotonic()
        try:
            if context.task.mode == "live":
                self.store.record_progress(task.note_id, "checking_issue" if task.noteable_type == "Issue" else "checking_mr")
            result = self.executor.execute(context)
        except ExecutorNeedsReview as exc:
            self._finish_failure(task, str(exc), target="needs_review")
            LOGGER.warning("note %s needs broker review", task.note_id)
            return
        except ExecutorPreflightError as exc:
            self._finish_failure(task, str(exc), target="failed", result=ExecutionResult(
                status=ExecutionStatus.FAILED, metadata={"preflight_failure": "baseline_unavailable"}))
            return
        except ExecutorCanceled as exc:
            LOGGER.warning("executor canceled on note %s: %s", task.note_id, exc)
            self._handle_failure(task, f"executor canceled: {exc}",
                                 retryable=False, uncertain=True)
            return
        except ExecutorError as exc:
            # The executor classified this itself, so a full traceback adds
            # noise without information; the message is stored on the task.
            LOGGER.warning("executor error on note %s (retryable=%s): %s",
                           task.note_id, exc.retryable, exc)
            self._handle_failure(task, f"executor: {exc}",
                                 retryable=exc.retryable, uncertain=True)
            return
        except Exception as exc:
            LOGGER.exception("executor failed on note %s", task.note_id)
            self._handle_failure(task, f"executor: {exc}",
                                 retryable=True, uncertain=True)
            return

        if result.metadata.get("issue_publication_pending"):
            self.store.issue_publication_checkpoint(task.note_id, defer=True)
            return
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if result.metadata.get("pause_before_execution") is True:
            return True
        if result.duration_ms is None:
            result = _with_duration(result, elapsed_ms)
        if result.deliverable or result.status is ExecutionStatus.CANCELED:
            if self.store.finish_stopped(task.note_id, json.dumps(_result_fields(result), ensure_ascii=False)):
                return
        if context.expired() and result.deliverable:
            LOGGER.warning("note %s finished after its %.0fs deadline (%d ms); "
                           "result still accepted", task.note_id,
                           self.timeout_seconds, elapsed_ms)

        if not result.deliverable:
            reason = result.error or result.summary or "executor returned no deliverable content"
            LOGGER.error("note %s produced a non-deliverable result (%s): %s",
                         task.note_id, result.status.value, reason)
            self._handle_failure(task, f"executor {result.status.value}: {reason}",
                                 retryable=result.retryable, uncertain=not result.metadata.get("preflight_failure"),
                                 result=result)
            return

        if self.dry_run or task.mode == "dry_run":
            footer = route_footer(result.metadata.get("task_route"))
            body = strip_route_footer(result.body, footer)
            self.store.begin_send(task.note_id, body + ("\n\n" + footer if footer else ""))
            self.store.mark_simulated(task.note_id, result_json=json.dumps(_result_fields(result), ensure_ascii=False))
        else:
            self._deliver(task, result.body, "replied", result)
        if self.on_task_done and (self.store.get_task(task.note_id).state in ("replied", "simulated")):
            self.on_task_done(task, result)

    def _deliver(self, task, body, target, result, error=None, *, uncertain=False):
        metadata = result.metadata if result else {}
        verified = metadata.get("workspace_verified") is True or metadata.get("review_baseline_verified") is True
        payload = _result_fields(result) if result else None
        report = metadata.get("mr_review")
        if (task.noteable_type == "MergeRequest" and target == "replied" and isinstance(report, dict)
                and report.get("workflow") == "mr_review" and report.get("version") == 1
                and report.get("status") in ("complete", "partial")):
            refs = report.get("diff_refs") or {}
            if (verified and isinstance(refs, dict) and result.artifacts.commit_sha
                    and result.artifacts.commit_sha == refs.get("head_sha")):
                payload["review_delivery"] = {"stage": "inline", "attempted": False, "receipts": [],
                                              "summary_only": metadata.get("review_summary_only", True)}
            else:
                target = "needs_review"
                body += "\n\n行内投递未完成。审查记录与已核实的 MR 提交不一致。"
        if task.noteable_type == "Issue" and metadata.get("issue_development"):
            if target == "replied":
                receipt = metadata.get("publication") or {}
                link = receipt.get("draft_mr")
                if len(body) > 12000 and link:
                    ending = f"\n\n交付 MR !{receipt['mr_iid']}，提交 {receipt['commit']}。 {link}"
                    body = body[:max(0, 11998 - len(ending))] + "…" + ending
                payload["issue_report"] = {"text": body[:12000],
                                           "source_mr": metadata["issue_development"].get("source_mr"),
                                           "source_project": metadata["issue_development"].get("source_project")}
                notice = metadata.get("issue_delivery_notice") or (
                    "已向上游交付 MR。" if metadata.get("publication") else "源码委托已完成。")
                if metadata.get("issue_publication_refused"):
                    target = "failed"
                body = notice + "可读取仓库的成员可以在本讨论的 REAL Agent 侧栏查看定位与验证结果。"
            else:
                body = f"REAL Agent 源码委托 {task.note_id} 未完成。"
        footer = route_footer(metadata.get("task_route"))
        body = strip_route_footer(body, footer)
        guard_quick_actions = task.noteable_type == "Issue" or (
            self.reply_worker is not None and task.api_noteable == "merge_requests"
        )
        if guard_quick_actions:
            body = literal_quick_actions(body)
        if footer:
            body += "\n\n" + footer
        if task.noteable_type == "MergeRequest" and verified and result.artifacts.commit_sha:
            body += f"\n\n本次 MR 基线提交 `{result.artifacts.commit_sha}`"
        # The marker is part of the persisted POST. It distinguishes repeated
        # identical answers in the same GitLab discussion after a lost receipt.
        run = f"-retry-{task.manual_retry_of}" if task.manual_retry_of is not None else ""
        outgoing = f"{body}\n\n<!-- real-agent:note-{task.note_id}{run} -->"
        if payload and payload.get("issue_report"):
            payload["issue_fallback"] = outgoing
        if isinstance(report, dict) and "review_delivery" not in payload:
            # Summary-only reviews also need their original-thread receipt after MR cleanup.
            payload["review_delivery"] = {"stage": "summary", "receipts": []}
            outgoing = review_summary(outgoing, payload)
        if self.store.begin_send(task.note_id, outgoing, target=target,
                                 result_json=json.dumps(payload, ensure_ascii=False) if payload else None,
                                 error=error, uncertain=uncertain):
            self._send_prepared(self.store.get_task(task.note_id))

    def _send_prepared(self, task):
        if task.noteable_type == "Hub":
            self._save_hub_reply(task)
            return
        if task.noteable_type == "Issue":
            result = json.loads(task.result_json or "{}")
            if fallback := result.get("issue_fallback"):
                outgoing = fallback
                try:
                    visible = self.gitlab.public_issue_source(task.project_id, task.noteable_iid,
                                                              result["issue_report"].get("source_project"))
                except (GitLabError, OSError, TimeoutError, ValueError):
                    visible = False
                if visible:
                    text = result["issue_report"]["text"]
                    text = literal_quick_actions(text)
                    outgoing = text + "\n\n" + fallback
                if outgoing != task.reply_body:
                    if not self.store.project_issue_reply(task, outgoing):
                        return
                    task = replace(task, reply_body=outgoing)
        if _inline_pending(task):
            delivery = ReviewDelivery(self.store, self.gitlab, self.reply_worker, self.stop_event)
            task = delivery.prepare_summary(task)
            if task is None:
                return
        try:
            reply_id = self._post_reply(task, task.reply_body)
            if type(reply_id) is not int or reply_id <= 0:
                raise GitLabError("missing delivery receipt")
        except GitLabReplyRefused as exc:
            self.store.finish_refused_delivery(task.note_id, str(exc))
            LOGGER.warning("note %s: %s", task.note_id, exc)
            return
        except Exception as exc:
            # A gateway failure or disconnect can occur *after* GitLab wrote the
            # note. Only explicit refusal before acceptance permits a new POST.
            rejected = reply_rejected(exc)
            self.store.park_delivery(task.note_id, rejected=rejected)
            LOGGER.warning("note %s has no delivery receipt (rejected=%s)", task.note_id, rejected)
            return
        session = json.loads(task.result_json or "{}").get("executor_session_id")
        self.store.complete_replied(task.note_id, reply_id, session)
        LOGGER.info("note %s posted reply %s (outcome=%s)", task.note_id, reply_id, task.send_target)

    def reconcile_deliveries(self):
        for task in self.store.pending_deliveries():
            if task.noteable_type == "Hub":
                self._save_hub_reply(task, reconciled=True)
                continue
            if _inline_pending(task):
                if self.store.claim_review_delivery(task.note_id):
                    self._send_prepared(self.store.get_task(task.note_id))
                continue
            try:
                receipt = self.gitlab.confirmed_reply(task, task.reply_body)
            except Exception:
                LOGGER.warning("note %s delivery lookup inconclusive", task.note_id)
                continue
            if receipt is not None:
                session = json.loads(task.result_json or "{}").get("executor_session_id")
                self.store.complete_replied(task.note_id, receipt, session, reconciled=True)
            elif task.send_rejected and self.store.claim_refused_delivery(task.note_id):
                self._send_prepared(self.store.get_task(task.note_id))

    def _save_hub_reply(self, task, *, reconciled=False):
        session = json.loads(task.result_json or "{}").get("executor_session_id")
        self.store.complete_replied(task.note_id, task.note_id, session, reconciled=reconciled)

    def _prepare_workspace(self, task: Task):
        """Open (or create) the checkout this task will work in.

        ``allow_dirty=True`` on purpose: the workspace belongs to the MR, and a
        previous task may have left uncommitted edits that the next comment is
        asking about. Refusing here would deadlock the MR; the destructive
        operations (sync/archive/purge) still refuse dirty trees.
        """
        identity = WorkspaceIdentity(task.project_id, task.noteable_type,
                                     task.noteable_iid)
        if self.baseline_resolver is None:
            raise WorkspaceConfigError(
                "workspace management is enabled but no baseline resolver is configured; "
                "the merge request source branch cannot be guessed")
        baseline = self.baseline_resolver(identity)
        if baseline is None:
            raise WorkspaceBaselineError(
                f"no trusted baseline for {identity.key}; refusing to create a "
                "workspace on a guessed branch")
        handle = self.workspace_manager.ensure(
            identity, baseline=baseline, project_path=task.project_path,
            allow_dirty=True)
        if handle.created:
            LOGGER.info("workspace %s created at %s", identity.key, handle.paths.src)
        return handle.record

    def _post_reply(self, task: Task, body: str) -> int | None:
        if self.gitlab is None:
            raise GitLabError("no GitLab client configured")
        if self.reply_worker is not None and task.api_noteable == "merge_requests":
            return self.reply_worker.send(task, body)
        return self.gitlab.reply_to_discussion(
            project_id=task.project_id,
            noteable=task.api_noteable,
            iid=task.noteable_iid,
            discussion_id=task.discussion_id,
            body=body,
        )

    def _handle_failure(self, task: Task, error: str, *, retryable: bool = True,
                        result: ExecutionResult | None = None, uncertain=False) -> None:
        if retryable and task.manual_retry_of is None and task.attempts < self.max_attempts:
            self.store.requeue(task.note_id, error, uncertain=uncertain,
                               result_json=json.dumps(_result_fields(result), ensure_ascii=False) if result else None)
        else:
            self._finish_failure(task, error, target="failed", result=result, uncertain=uncertain)

    def _finish_failure(self, task, error, *, target, result=None, uncertain=False):
        if result and result.metadata.get("preflight_failure") and confirms_publication(task.body, self.bot_username):
            metadata = dict(result.metadata)
            metadata["admission_reason"] = metadata.pop("preflight_failure")
            result = replace(result, metadata=metadata)
        if self.dry_run or task.mode == "dry_run":
            save = self.store.mark_needs_review if target == "needs_review" else self.store.fail
            result_json = json.dumps(_result_fields(result), ensure_ascii=False) if result else None
            if (uncertain or target == "needs_review") and self.store.hold_if_interrupted(task.note_id, error, result_json):
                return
            save(task.note_id, error, result_json=result_json)
            return
        # Only publish reply text explicitly recovered and verified by the Worker.
        preflight = "Issue 派单条件" if task.noteable_type == "Issue" else "MR 基线"
        reasons = {
            "baseline_unavailable": f"暂时无法核实 GitLab 上的 {preflight}。",
            "preflight_timeout": f"读取 GitLab {preflight}超时，尚未启动 Worker。",
            "issue_context_unavailable": "暂时无法从 GitLab 核实 Issue 和关联 MR 的上下文。",
            "issue_assignment_not_allowed": "项目当前的派单配置未开放 Issue。",
            "issue_executor_unavailable": "当前执行后端未启用 Issue 任务。",
            "keep_pending": "计算结果尚未保存完成，原构建文件已保留，等待重试。",
            "backend_not_authorized": "所选执行后端未在本项目启用。",
            "baseline_changed": "MR 基线已变化，已保留原工作区。",
            "baseline_unverified": "当前 MR 源提交未经确认。",
            "review_objects_unavailable": "未能准备已核实版本的审查材料，Worker 尚未启动。",
            "review_object_storage": "Control 可用存储不足，未能准备本次审查的 Git 对象。",
            "workspace_changed": "当前源码与上次核实的记录不同，已保留现场。",
            "workspace_predecessor_mismatch": "工作区与上次确认的任务不一致。",
            "prior_evidence_unverified": "前序任务的证据无法核实。",
            "unknown_workspace_ancestry": "工作区来源无法确认。",
            "slot_or_policy_invalid": "工作区授权或后端配置不符合要求。",
            "developer_access_required": "请核实发起人在目标项目具有 Developer 或以上权限。",
        }
        reason = reasons.get(result.metadata.get("preflight_failure") or result.metadata.get("admission_reason")) if result else None
        if result and result.metadata.get("admission_reason") == "source_access":
            source_project = result.metadata.get("source_project_id")
            if type(source_project) is int and source_project > 0:
                reason = f"Agent 账户无法读取 GitLab 源项目 {source_project}，请核实仓库读取权限和项目是否仍存在。"
        if result and result.metadata.get("route_error"):
            reason = result.metadata["route_error"]
        if reason is None and result:
            reason = {
                "stream": "上游响应流中断。",
                "rate_limit": "上游模型服务暂时限流。",
                "quota": "上游模型额度或余额已耗尽。",
                "auth": "上游模型服务拒绝认证或模型访问权限。",
            }.get(result.metadata.get("provider_failure"))
            if reason and (retried := result.metadata.get("provider_retries")):
                reason += f"已自动续跑 {retried} 次。"
        partial = ""
        if target == "failed" and result and result.metadata.get("reply_incomplete"):
            reason = "Agent 未生成完整回复。"
            if result.metadata.get("evidence_verified") and result.body.strip():
                partial = f"\n\n以下是已生成的正文片段。\n\n{result.body}"
        if reason is None:
            if target == "needs_review":
                reason = "执行或收尾状态需要维护者核对，已保留现场。"
            elif task.attempt_limit_reached:
                reason = "执行次数已达上限。"
            elif result and result.status.value == "timed_out":
                reason = "执行超过时间限制。"
            elif result and result.status.value == "canceled":
                reason = "任务已取消。"
            else:
                reason = "执行未能完成，请维护者检查该任务记录。"
        self._deliver(task, f"REAL Agent 任务 {task.note_id} 未完成。{reason}{partial}", target, result, error,
                      uncertain=uncertain)


def _with_duration(result: ExecutionResult, elapsed_ms: int) -> ExecutionResult:
    """Attach the measured duration without mutating the frozen result."""
    return ExecutionResult(
        body=result.body,
        status=result.status,
        summary=result.summary,
        artifacts=result.artifacts,
        exit_code=result.exit_code,
        duration_ms=elapsed_ms,
        executor_session_id=result.executor_session_id,
        error=result.error,
        retryable=result.retryable,
        metadata=result.metadata,
    )


def _inline_pending(task):
    return (json.loads(task.result_json or "{}").get("review_delivery") or {}).get("stage") == "inline"


def _result_fields(result: ExecutionResult) -> dict:
    value = result.as_dict()
    for key in ("task_route", "route_error", "mr_review", "review_baseline_verified", "provider_failure", "provider_retries",
                "hub_issue", "compute_results"):
        if key in result.metadata:
            value[key] = result.metadata[key]
    if preflight := result.metadata.get("preflight_failure"):
        value["preflight_failure"] = preflight
    if admission := result.metadata.get("admission_reason"):
        value["admission_reason"] = admission
    if result.metadata.get("history_source") in ("gitlab-query", "publication"):
        value["history_source"] = result.metadata["history_source"]
    if result.metadata.get("publication_proposal"):
        value["publication_proposal"] = result.metadata["publication_proposal"]
    if result.metadata.get("kept_results"):
        value["kept_results"] = result.metadata["kept_results"]
    if "publication" in result.metadata:
        value["publication"] = result.metadata["publication"]
    if result.metadata.get("workspace_verified"):
        value["workspace_verified"] = True
    return value
