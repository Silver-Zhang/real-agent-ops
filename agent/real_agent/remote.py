"""Contract for running a build on a remote execution node (Server 21 first).

This module is **data and validation only**: it describes a remote run, checks
that the description cannot point at the wrong directory or an unpinned image,
and offers a mock runner. Nothing here opens a socket, spawns ssh, or calls
Docker — that is a separate, deliberately unimplemented step.

Facts this contract is built on (see
``docs/REAL-Agent-Remote-Workspace-Debug-Audit.md``):

* the standard image is ``registry.reallab.org.cn/thu-real/rmc`` and its digest
  is not yet verified, so **a tag alone is never enough** for a recorded run;
* the audit found CI job tokens inside ``/tmp/builds/**/.git/config``, so the
  runner build directories are forbidden paths for the Agent;
* Server 21's ``/`` has ~79 GB free while ``/home/workspace`` has ~1.6 TB, so
  build output must never land on the root filesystem.
"""

from __future__ import annotations

import enum
import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable

from .executor import ExecutionArtifacts
from .workspace import WorkspaceIdentity

#: Digest syntax accepted by the Docker registry: ``sha256:<64 hex>``.
_DIGEST_RE = re.compile(r"^sha256:[0-9a-fA-F]{64}$")
#: ``registry[:port]/path`` with lowercase components, per the Docker spec.
_REPO_RE = re.compile(
    r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?::[0-9]{1,5})?(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*$")
_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")

#: The filter is a regex destined for ``ctest -R``. It must reach the container
#: as a single argv element, so the only characters rejected are the ones that
#: could break out of a quoted element or split a line.
_FORBIDDEN_FILTER_CHARS = set("'\n\r\x00")

#: Long enough for any realistic case list, short enough to never be a payload.
MAX_FILTER_LENGTH = 200


class RemoteError(RuntimeError):
    """Base class for remote-execution contract errors."""


class RemotePolicyError(RemoteError):
    """A task description violates the node's safety policy."""

    def __init__(self, violations: list[str]):
        self.violations = list(violations)
        super().__init__("; ".join(self.violations))


class ImageRefError(RemoteError, ValueError):
    """The image reference is not usable (unpinned, malformed, floating tag)."""


class BuildSpecError(RemoteError, ValueError):
    """The build/test selection is inconsistent."""


# ---------------------------------------------------------------------------
# image identity
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ImageRef:
    """An image reference that is pinned by digest, or by an explicit non-float tag.

    ``latest`` is rejected unless the caller passes ``allow_latest=True``, and
    even then :attr:`pinned` stays ``False`` so the caller has to record why.
    A run that cannot say which bytes it used is not reproducible.
    """

    repository: str
    tag: str | None = None
    digest: str | None = None
    allow_latest: bool = False

    def __post_init__(self) -> None:
        if not self.repository or not isinstance(self.repository, str):
            raise ImageRefError("image repository is required")
        if self.repository.startswith("-") or " " in self.repository:
            raise ImageRefError(f"invalid image repository: {self.repository!r}")
        if not _REPO_RE.match(self.repository):
            raise ImageRefError(
                f"image repository must be lowercase path-like, got {self.repository!r}")
        if self.tag and self.digest:
            raise ImageRefError(
                "give either a tag or a digest, not both: a digest makes the tag meaningless")
        if not self.tag and not self.digest:
            raise ImageRefError("image reference needs a tag or a digest")
        if self.digest is not None:
            if not _DIGEST_RE.match(self.digest):
                raise ImageRefError(f"digest must look like sha256:<64 hex>, got {self.digest!r}")
        if self.tag is not None:
            if not _TAG_RE.match(self.tag):
                raise ImageRefError(f"invalid image tag: {self.tag!r}")
            if self.tag == "latest" and not self.allow_latest:
                raise ImageRefError(
                    "refusing the floating tag 'latest'; pin a digest or set allow_latest=True")

    @property
    def pinned(self) -> bool:
        return self.digest is not None

    @property
    def reference(self) -> str:
        """What would be handed to Docker."""
        if self.digest:
            return f"{self.repository}@{self.digest}"
        return f"{self.repository}:{self.tag}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "repository": self.repository,
            "tag": self.tag,
            "digest": self.digest,
            "pinned": self.pinned,
            "reference": self.reference,
        }

    @classmethod
    def pinned_ref(cls, repository: str, digest: str) -> "ImageRef":
        return cls(repository=repository, digest=digest)

    @classmethod
    def from_spec(cls, spec: str, *, allow_latest: bool = False) -> "ImageRef":
        """Parse ``repo:tag`` or ``repo@sha256:...``."""
        if "@" in spec:
            repository, digest = spec.split("@", 1)
            return cls(repository=repository, digest=digest, allow_latest=allow_latest)
        # A colon after the last slash means a tag, not a registry port.
        head, sep, tail = spec.rpartition(":")
        if sep and "/" not in tail:
            return cls(repository=head, tag=tail, allow_latest=allow_latest)
        raise ImageRefError(f"image spec needs a tag or a digest: {spec!r}")


# ---------------------------------------------------------------------------
# node policy
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NodePolicy:
    """What a given execution node will and will not accept.

    The forbidden prefixes are not paranoia: they hold CI job tokens and GitLab
    backups, and an Agent that can read them has escalated itself without any
    container escape.
    """

    name: str
    address: str
    workspace_root: str
    forbidden_prefixes: tuple[str, ...] = ()
    max_concurrent: int = 1
    max_cpus: float = 16.0
    max_memory_mb: int = 32768
    max_timeout_seconds: float = 3600.0

    def check_path(self, path: str) -> str | None:
        """Return a violation string, or ``None`` when the path is acceptable."""
        if not path:
            return "path is empty"
        if not path.startswith("/"):
            return f"path must be absolute: {path!r}"
        if ".." in path.split("/"):
            return f"path must not contain '..': {path}"
        if path.rstrip("/") == "/":
            return "path may not be the filesystem root"
        for prefix in self.forbidden_prefixes:
            if path == prefix or path.startswith(prefix.rstrip("/") + "/"):
                return f"path {path} is under a forbidden prefix ({prefix})"
        root = self.workspace_root.rstrip("/")
        if path != root and not path.startswith(root + "/"):
            return f"path {path} is outside the node workspace root ({root})"
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "address": self.address,
            "workspace_root": self.workspace_root,
            "forbidden_prefixes": list(self.forbidden_prefixes),
            "max_concurrent": self.max_concurrent,
            "max_cpus": self.max_cpus,
            "max_memory_mb": self.max_memory_mb,
            "max_timeout_seconds": self.max_timeout_seconds,
        }


#: Server 21 as audited on 2026-11-15. ``/`` had ~79 GB free, so everything the
#: Agent writes lives under ``/home/workspace`` (~1.6 TB free).
SERVER_21 = NodePolicy(
    name="server21",
    address="192.168.9.21",
    workspace_root="/home/workspace/real-agent",
    forbidden_prefixes=(
        "/tmp/builds",                 # Docker Runner build dirs (contain glcbt- tokens)
        "/home/gitlab-runner",         # Runner home: builds, RMC_DATA, keys
        "/home/workspace/databackup",  # GitLab backups
        "/home/workspace_bak",
    ),
    max_concurrent=1,
    max_cpus=16.0,
    max_memory_mb=32768,
    max_timeout_seconds=3600.0,
)


# ---------------------------------------------------------------------------
# remote workspace layout
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RemoteWorkspace:
    """Where the remote copy lives on the node.

    ``source_dir`` is disposable (rebuildable by sync); ``cache_dir`` holds
    ``build/`` so a re-run is incremental; ``log_dir`` holds stdout/stderr.
    """

    root: str
    source_dir: str
    build_dir: str
    cache_dir: str
    log_dir: str

    @classmethod
    def for_identity(cls, policy: NodePolicy, identity: WorkspaceIdentity) -> "RemoteWorkspace":
        base = f"{policy.workspace_root.rstrip('/')}/ws/{identity.project_id}/{identity.directory}"
        return cls(root=base, source_dir=f"{base}/src", build_dir=f"{base}/build",
                   cache_dir=f"{policy.workspace_root.rstrip('/')}/build-cache/"
                             f"{identity.project_id}/{identity.directory}",
                   log_dir=f"{policy.workspace_root.rstrip('/')}/logs/"
                           f"{identity.project_id}/{identity.directory}")

    def as_dict(self) -> dict[str, str]:
        return {
            "root": self.root,
            "source_dir": self.source_dir,
            "build_dir": self.build_dir,
            "cache_dir": self.cache_dir,
            "log_dir": self.log_dir,
        }


# ---------------------------------------------------------------------------
# build selection (mirrors the existing RMC CI variables, see audit §4.1)
# ---------------------------------------------------------------------------

PARALLEL_MODES = ("serial", "mpi", "omp", "mpi_omp")
BUILD_MODES = ("release", "debug")


@dataclass(frozen=True)
class BuildSpec:
    """The subset of RMC's CI variables an interactive run needs.

    The four modes are kept distinct on purpose — ``serial``, ``mpi``, ``omp``
    and ``mpi_omp``:

    | parallel   | mpi | openmp | RMC_MPI_TEST | RMC_OMP_TEST |
    |------------|-----|--------|--------------|--------------|
    | serial     | off | off    | 1            | 1            |
    | mpi        | on  | off    | N            | 1            |
    | omp        | off | on     | 1            | N            |
    | mpi_omp    | on  | on     | N            | M            |

    RMC upstream warns that OpenMP without MPI is not a supported configuration
    (``scripts/ci/util.py`` turns ``openmp`` back off in that case). ``omp`` is
    therefore offered as *OpenMP only* so the combination is visible in the
    matrix; a run that wants the CI-equivalent behaviour asks for ``mpi_omp``.
    """

    mode: str = "debug"
    parallel: str = "serial"
    mpi_processes: int = 1
    omp_threads: int = 1
    test_filter: str = ""
    make_procs: int = 8
    test_procs: int = 1
    def __post_init__(self) -> None:
        if self.mode not in BUILD_MODES:
            raise BuildSpecError(f"mode must be one of {BUILD_MODES}, got {self.mode!r}")
        if self.parallel not in PARALLEL_MODES:
            raise BuildSpecError(
                f"parallel must be one of {PARALLEL_MODES}, got {self.parallel!r}")
        for name, value, low in (("mpi_processes", self.mpi_processes, 1),
                                 ("omp_threads", self.omp_threads, 1),
                                 ("make_procs", self.make_procs, 1),
                                 ("test_procs", self.test_procs, 1)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise BuildSpecError(f"{name} must be an integer, got {value!r}")
            if value < low:
                raise BuildSpecError(f"{name} must be >= {low}, got {value}")
        bad = set(self.test_filter) & _FORBIDDEN_FILTER_CHARS
        if bad:
            raise BuildSpecError(
                f"test_filter contains characters that would break a quoted argument: "
                f"{''.join(sorted(bad))!r}")
        if len(self.test_filter) > MAX_FILTER_LENGTH:
            raise BuildSpecError(
                f"test_filter is longer than {MAX_FILTER_LENGTH} characters")
        if self.test_filter:
            try:
                re.compile(self.test_filter)
            except re.error as exc:
                raise BuildSpecError(
                    f"test_filter is not a valid regular expression: {exc}") from exc

    @property
    def uses_mpi(self) -> bool:
        return self.parallel in ("mpi", "mpi_omp")

    @property
    def uses_openmp(self) -> bool:
        return self.parallel in ("omp", "mpi_omp")

    def cmake_options(self) -> dict[str, str]:
        """The ``-D`` map RMC's ``util.py`` would have produced from CI env vars."""
        return {
            "CMAKE_BUILD_TYPE": self.mode,
            "mpi": "on" if self.uses_mpi else "off",
            "openmp": "on" if self.uses_openmp else "off",
            "mpiproc": str(self.mpi_processes if self.uses_mpi else 1),
            "ompthrd": str(self.omp_threads if self.uses_openmp else 1),
        }

    def environment(self) -> dict[str, str]:
        """The environment variables ``scripts/ci/{build,test}_rmc.py`` read."""
        env = {
            "MAKE_PROCS": str(self.make_procs),
            "TEST_PROCS": str(self.test_procs),
            "RMC_BUILD_DEBUG": "true" if self.mode == "debug" else "false",
            "RMC_MPI_TEST": str(self.mpi_processes) if self.uses_mpi else "1",
            "RMC_OMP_TEST": str(self.omp_threads) if self.uses_openmp else "1",
        }
        if self.test_filter:
            env["RMC_TEST_FILTER"] = self.test_filter
        return env

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "parallel": self.parallel,
            "mpi_processes": self.mpi_processes,
            "omp_threads": self.omp_threads,
            "test_filter": self.test_filter,
            "make_procs": self.make_procs,
            "test_procs": self.test_procs,
            "cmake_options": self.cmake_options(),
        }


@dataclass(frozen=True)
class ResourceLimits:
    cpus: float = 8.0
    memory_mb: int = 16384
    pids: int = 512
    timeout_seconds: float = 900.0

    def __post_init__(self) -> None:
        if self.cpus <= 0:
            raise RemotePolicyError(["cpus must be positive"])
        if self.memory_mb <= 0 or self.pids <= 0 or self.timeout_seconds <= 0:
            raise RemotePolicyError(["memory_mb, pids and timeout_seconds must be positive"])

    def as_dict(self) -> dict[str, Any]:
        return {"cpus": self.cpus, "memory_mb": self.memory_mb, "pids": self.pids,
                "timeout_seconds": self.timeout_seconds}


# ---------------------------------------------------------------------------
# the task description
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceSnapshot:
    """Which bytes of the workspace this run was planned against.

    ``complete=False`` means the digest does not cover the whole tree (a
    truncated diff, or too many/large untracked files). Such a snapshot is
    refused as a run input rather than being passed off as a full identity.
    """

    head_sha: str
    dirty: bool = False
    patch_sha256: str | None = None
    patch_bytes: int = 0
    truncated: bool = False
    complete: bool = True

    def __post_init__(self) -> None:
        if not re.match(r"^[0-9a-f]{7,64}$", self.head_sha or ""):
            raise RemoteError(f"head_sha looks wrong: {self.head_sha!r}")
        if self.patch_sha256 is not None and not re.match(r"^[0-9a-f]{64}$", self.patch_sha256):
            raise RemoteError(f"patch_sha256 looks wrong: {self.patch_sha256!r}")

    def as_dict(self) -> dict[str, Any]:
        return {
            "head_sha": self.head_sha,
            "dirty": self.dirty,
            "patch_sha256": self.patch_sha256,
            "patch_bytes": self.patch_bytes,
            "truncated": self.truncated,
            "complete": self.complete,
        }


@dataclass(frozen=True)
class RemoteTask:
    """A single build/test run on a remote node. Immutable and self-describing."""

    run_id: str
    project_id: int
    mr_iid: int
    node: str
    workspace: RemoteWorkspace
    image: ImageRef
    build: BuildSpec
    limits: ResourceLimits
    snapshot: SourceSnapshot
    task_id: int | None = None       # GitLab note_id of the assignment
    noteable_type: str = "MergeRequest"
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc)
                            .replace(microsecond=0).isoformat())

    def violations(self, policy: NodePolicy) -> list[str]:
        """Everything about this task that the node's policy forbids."""
        problems: list[str] = []
        if self.node != policy.name:
            problems.append(f"task targets {self.node!r} but policy is for {policy.name!r}")
        for name, path in self.workspace.as_dict().items():
            violation = policy.check_path(path)
            if violation:
                problems.append(f"{name}: {violation}")
        if not self.image.pinned:
            problems.append(
                f"image {self.image.reference} is not pinned by digest "
                "(an unpinned run cannot be reproduced)")
        if not self.snapshot.complete:
            problems.append(
                "snapshot is incomplete (truncated diff or too many/large untracked "
                "files); an incomplete digest cannot stand for the reviewed tree")
        if self.limits.cpus > policy.max_cpus:
            problems.append(f"cpus {self.limits.cpus} exceeds node maximum {policy.max_cpus}")
        if self.limits.memory_mb > policy.max_memory_mb:
            problems.append(
                f"memory_mb {self.limits.memory_mb} exceeds node maximum {policy.max_memory_mb}")
        if self.limits.timeout_seconds > policy.max_timeout_seconds:
            problems.append(
                f"timeout {self.limits.timeout_seconds}s exceeds node maximum "
                f"{policy.max_timeout_seconds}s")
        if self.project_id <= 0 or self.mr_iid <= 0:
            problems.append("project_id and mr_iid must be positive")
        if not self.run_id:
            problems.append("run_id is required")
        return problems

    def require_valid(self, policy: NodePolicy) -> None:
        problems = self.violations(policy)
        if problems:
            raise RemotePolicyError(problems)

    @property
    def cache_key(self) -> str:
        """Identity of the *compiled artefact*: same code, same flags, same image.

        Deliberately excludes the test selection, so two runs that only differ by
        ``test_filter`` share a build cache.
        """
        material = "|".join([
            self.snapshot.head_sha,
            self.snapshot.patch_sha256 or "-",
            self.build.mode,
            self.build.parallel,
            str(self.build.mpi_processes if self.build.uses_mpi else 1),
            str(self.build.omp_threads if self.build.uses_openmp else 1),
            self.image.reference,
        ])
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]

    @property
    def run_key(self) -> str:
        """Identity of one *test run*: the build plus what was asked to run.

        Results are keyed by this, never by :attr:`cache_key`, so a cached build
        can be reused while a different ``test_filter`` still gets its own answer.
        """
        material = "|".join([
            self.cache_key,
            self.build.test_filter,
            str(self.build.test_procs),
        ])
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "task_id": self.task_id,
            "project_id": self.project_id,
            "mr_iid": self.mr_iid,
            "noteable_type": self.noteable_type,
            "node": self.node,
            "workspace": self.workspace.as_dict(),
            "image": self.image.as_dict(),
            "build": self.build.as_dict(),
            "limits": self.limits.as_dict(),
            "snapshot": self.snapshot.as_dict(),
            "cache_key": self.cache_key,
            "run_key": self.run_key,
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------


class RemoteStatus(str, enum.Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELED = "canceled"
    NOT_RUN = "not_run"


@dataclass(frozen=True)
class RemoteResult:
    """What a remote run returns. Logs are referenced, not embedded."""

    run_id: str
    status: RemoteStatus = RemoteStatus.NOT_RUN
    exit_code: int | None = None
    duration_ms: int | None = None
    stdout_ref: str = ""
    stderr_ref: str = ""
    artifacts: ExecutionArtifacts = field(default_factory=ExecutionArtifacts)
    error: str = ""
    retryable: bool = False
    #: Which run this answers (``RemoteTask.run_key``). Results are never matched
    #: by task id alone: one build can serve several different test selections.
    run_key: str = ""

    @property
    def succeeded(self) -> bool:
        return self.status is RemoteStatus.SUCCEEDED and self.exit_code == 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "run_key": self.run_key,
            "status": self.status.value,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "stdout_ref": self.stdout_ref,
            "stderr_ref": self.stderr_ref,
            "artifacts": self.artifacts.as_dict(),
            "error": self.error[:500],
            "retryable": self.retryable,
        }


# ---------------------------------------------------------------------------
# transport (not implemented in this round)
# ---------------------------------------------------------------------------


@runtime_checkable
class RemoteRunner(Protocol):
    name: str

    def submit(self, task: RemoteTask) -> RemoteResult: ...

    def cancel(self, run_id: str) -> bool: ...


class RemoteNotConfigured(RemoteError):
    """Raised by the placeholder runner: remote execution is deliberately absent."""


class DisabledRemoteRunner:
    """Default runner. Records nothing and refuses to pretend a run happened."""

    name = "disabled"

    def submit(self, task: RemoteTask) -> RemoteResult:
        raise RemoteNotConfigured(
            "remote execution is not configured; use the separately authorized local compute tool")

    def cancel(self, run_id: str) -> bool:
        return False


class MockRemoteRunner:
    """Test double: keeps the task and returns a scripted result."""

    name = "mock"

    def __init__(self, result: RemoteResult | None = None):
        self.tasks: list[RemoteTask] = []
        self.canceled: list[str] = []
        self._result = result

    def submit(self, task: RemoteTask) -> RemoteResult:
        self.tasks.append(task)
        if self._result is not None:
            return self._result
        return RemoteResult(
            run_id=task.run_id,
            status=RemoteStatus.SUCCEEDED,
            exit_code=0,
            duration_ms=1234,
            stdout_ref=f"{task.workspace.log_dir}/{task.run_id}.stdout.log",
            stderr_ref=f"{task.workspace.log_dir}/{task.run_id}.stderr.log",
            run_key=task.run_key,
        )

    def cancel(self, run_id: str) -> bool:
        self.canceled.append(run_id)
        return True


# ---------------------------------------------------------------------------
# sync plan (describes, never executes)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SyncPlan:
    """How the 29-side source tree would be pushed to the node.

    Deliberately a description: the transport must carry credentials, and
    credentials belong to the service account, never to the sandbox that runs
    the model.
    """

    source_dir: str
    remote_source_dir: str
    excludes: tuple[str, ...] = ("build/", "logs/", ".git/", "*.o", "*.mod")
    delete: bool = True

    def command_hint(self) -> tuple[str, ...]:
        """Illustrative rsync argv. Not executed by this module."""
        args = ["rsync", "-a", "--delete" if self.delete else "--ignore-errors"]
        for pattern in self.excludes:
            args.extend(["--exclude", pattern])
        args.extend([self.source_dir.rstrip("/") + "/",
                     self.remote_source_dir.rstrip("/") + "/"])
        return tuple(args)

    def as_dict(self) -> dict[str, Any]:
        return {
            "transport": "rsync-over-ssh",
            "source_dir": self.source_dir,
            "remote_source_dir": self.remote_source_dir,
            "excludes": list(self.excludes),
            "delete": self.delete,
            "command_hint": list(self.command_hint()),
        }


def plan_remote_task(
    *,
    run_id: str,
    identity: WorkspaceIdentity,
    policy: NodePolicy,
    image: ImageRef,
    build: BuildSpec,
    limits: ResourceLimits,
    snapshot: SourceSnapshot,
    task_id: int | None = None,
) -> RemoteTask:
    """Assemble and validate a task; refuses to hand back a policy violation."""
    task = RemoteTask(
        run_id=run_id,
        project_id=identity.project_id,
        mr_iid=identity.iid,
        noteable_type=identity.noteable_type,
        node=policy.name,
        workspace=RemoteWorkspace.for_identity(policy, identity),
        image=image,
        build=build,
        limits=limits,
        snapshot=snapshot,
        task_id=task_id,
    )
    task.require_valid(policy)
    return task
