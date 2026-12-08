"""Execution engine boundary.

The service never talks to a model directly. It hands a task plus its context
to an :class:`Executor` and posts whatever comes back.

The contract has three jobs:

1. **Never mistake a failure for a success.** Every result carries an explicit
   :class:`ExecutionStatus`; only ``SUCCEEDED`` with a non-empty body is
   delivered. Anything else is routed through the worker's failure path.
2. **Describe what happened**, not just what to say: changed files, branch,
   commit, draft merge request. Those are what later stages need to keep the
   work traceable to the ``note_id`` that asked for it.
3. **Stay small.** No orchestration framework, no multi-agent graph. One task
   in, one result out.
"""

from __future__ import annotations

import enum
import time
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .store import SessionRecord, Task, WorkspaceRecord


class ExecutionStatus(str, enum.Enum):
    """Outcome of one execution. Only ``SUCCEEDED`` may be delivered."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELED = "canceled"


class ExecutorError(RuntimeError):
    """Raised by an executor instead of returning a result.

    ``retryable`` tells the worker whether another attempt can plausibly help.
    The default is conservative in the "do not lose work" direction: retry,
    but only up to ``max_attempts``.
    """

    retryable: bool = True

    def __init__(self, message: str, *, retryable: bool | None = None):
        super().__init__(message)
        if retryable is not None:
            self.retryable = retryable


class ExecutorPermanentError(ExecutorError):
    """A failure that will repeat identically; do not burn attempts on it."""

    retryable = False


class ExecutorPreflightError(ExecutorPermanentError):
    """The trusted GitLab baseline failed before Worker admission."""


class ExecutorNeedsReview(ExecutorPermanentError):
    """A remote model task may have acted; don't replay or claim completion."""


class ExecutorTimeout(ExecutorError):
    """The executor hit its deadline."""

    retryable = True


class ExecutorCanceled(ExecutorError):
    """The executor was asked to stop (service shutdown)."""

    retryable = False


@dataclass(frozen=True)
class ExecutionArtifacts:
    """Everything a reviewer needs to find the work the agent did."""

    files_changed: tuple[str, ...] = ()
    branch: str = ""
    commit_sha: str = ""
    merge_request_url: str = ""
    merge_request_iid: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "files_changed": list(self.files_changed),
            "branch": self.branch,
            "commit_sha": self.commit_sha,
            "merge_request_url": self.merge_request_url,
            "merge_request_iid": self.merge_request_iid,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "ExecutionArtifacts":
        if not data:
            return cls()
        files = data.get("files_changed") or ()
        if isinstance(files, str):  # defensive: never iterate a bare string
            files = (files,)
        iid = data.get("merge_request_iid")
        return cls(
            files_changed=tuple(str(name) for name in files),
            branch=str(data.get("branch") or ""),
            commit_sha=str(data.get("commit_sha") or ""),
            merge_request_url=str(data.get("merge_request_url") or ""),
            merge_request_iid=iid if isinstance(iid, int) else None,
        )


@dataclass(frozen=True)
class ExecutionResult:
    """Structured outcome of one execution.

    ``body`` is the comment to post when the run succeeds. For an incomplete
    reply, the Worker may append verified text to a failure notice.
    """

    body: str = ""
    status: ExecutionStatus = ExecutionStatus.SUCCEEDED
    summary: str = ""
    artifacts: ExecutionArtifacts = field(default_factory=ExecutionArtifacts)
    exit_code: int | None = None
    duration_ms: int | None = None
    executor_session_id: str | None = None
    error: str = ""
    retryable: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def succeeded(self) -> bool:
        return self.status is ExecutionStatus.SUCCEEDED and bool(self.body.strip())

    @property
    def deliverable(self) -> bool:
        """True only when the worker may post ``body`` to GitLab."""
        return self.succeeded

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "summary": self.summary,
            "artifacts": self.artifacts.as_dict(),
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "executor_session_id": self.executor_session_id,
            "error": self.error[:500],
            "retryable": self.retryable,
        }

    def require_deliverable(self) -> None:
        """Raise when the caller tries to deliver a non-success result."""
        if not self.deliverable:
            detail = self.error or self.summary or "empty body"
            raise ExecutorPermanentError(
                f"execution not deliverable ({self.status.value}): {detail}")


@dataclass(frozen=True)
class ExecutionContext:
    task: Task
    session: SessionRecord | None
    workspace: WorkspaceRecord | None
    turn: int
    # Wall-clock budget for this run. Executors must stop themselves at the
    # deadline and report TIMED_OUT; the worker does not kill threads.
    timeout_seconds: float = 0.0
    started_monotonic: float = field(default_factory=time.monotonic)
    discussion_notes: tuple[int, ...] = ()
    workspace_predecessor: int | None = None

    @property
    def deadline_monotonic(self) -> float | None:
        if self.timeout_seconds <= 0:
            return None
        return self.started_monotonic + self.timeout_seconds

    def remaining_seconds(self) -> float | None:
        deadline = self.deadline_monotonic
        if deadline is None:
            return None
        return max(0.0, deadline - time.monotonic())

    def expired(self) -> bool:
        deadline = self.deadline_monotonic
        return deadline is not None and time.monotonic() > deadline


@runtime_checkable
class Executor(Protocol):
    """Everything the worker needs from an execution engine."""

    name: str

    def execute(self, context: ExecutionContext) -> ExecutionResult:
        ...


@runtime_checkable
class SupportsCancel(Protocol):
    """Optional: executors that can stop an in-flight run gracefully."""

    def cancel(self) -> None:
        ...


class MockExecutor:
    """Deterministic placeholder used until a real engine is selected (R5)."""

    name = "mock"

    def execute(self, context: ExecutionContext) -> ExecutionResult:
        task = context.task
        kind = task.note_type or "普通评论"
        lines = [
            "**REAL Agent（占位执行器）**",
            "",
            f"- 已认领交办：note `{task.note_id}`",
            f"- 位置：`{task.project_path}` {task.noteable_type} "
            f"{'!' if task.noteable_type == 'MergeRequest' else '#'}{task.noteable_iid}",
            f"- 评论类型：{kind}",
            f"- 会话回合：{context.turn}",
            "",
            "这是 Step 2 的模拟响应，未调用任何模型。接入真实执行引擎后会替换此内容。",
        ]
        return ExecutionResult(
            body="\n".join(lines),
            status=ExecutionStatus.SUCCEEDED,
            summary=f"mock reply for note {task.note_id}",
            executor_session_id=context.session.executor_session_id if context.session else None,
            metadata={"executor": self.name},
        )
