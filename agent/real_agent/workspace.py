"""Per-merge-request workspaces on disk.

The service owns exactly one authoritative copy of the code. Every merge
request gets its own directory under ``workspace_root``; every comment is still
its own task, but tasks for the same MR share the directory (spec R12/R13).

Layout::

    <repo_cache_root>/<project_id>.git          bare mirror, objects shared
    <workspace_root>/<project_id>/<mr_iid>/
        src/     git worktree on branch agent/mr-<iid>
        logs/
        meta.json

Why a bare mirror plus worktrees instead of one clone per MR:

* **objects are stored once.** RMC's ``.git`` is ~466 MB; ten MRs would be
  4.6 GB of duplicate packs. A worktree shares the object database, so the
  cost of a new workspace is one index plus a checkout.
* **file isolation is real, ref isolation is not.** Each worktree has its own
  working directory, index and ``HEAD``, so two agents editing two MRs cannot
  see each other's files. But branches and refs live in the shared bare repo,
  which is why every worktree gets a *distinct* branch (``agent/mr-<iid>``)
  and why ``archive()`` must delete that branch.

What this is **not**: two directories are not an operating-system isolation
boundary. Both worktrees are owned by the same uid and either process can
``open()`` the other's files. Process-level isolation is the executor's job
(bwrap/cgroup, spec §7); this module only guarantees that the *tooling* cannot
confuse two workspaces or delete the wrong directory.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import time
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence
import re

from .store import Store, WorkspaceRecord

LOGGER = logging.getLogger(__name__)

NOTEABLE_TYPES = ("MergeRequest", "Issue")

#: Refuse to treat anything above this many levels as a workspace root.
_MIN_ROOT_DEPTH = 2

#: Upper bound on the diff we hash for a snapshot. A patch larger than this is
#: recorded as truncated rather than silently hashed in full.
MAX_PATCH_BYTES = 1_048_576

#: Upper bounds on untracked file hashing. Beyond these the snapshot is marked
#: incomplete; an incomplete hash is never presented as a full code identity.
MAX_UNTRACKED_FILES = 2000
MAX_UNTRACKED_BYTES = 16 * 1024 * 1024

#: The control service's private state root. Workspaces must never live inside
#: it: doing so would force the execution identity to be granted read/write on
#: the service's own state just to compile code.
CONTROL_STATE_ROOT = "/srv/real-agent"

_BRANCH_RE = re.compile(r"^(?!-)(?!.*\.\.)(?!.*@\{)[A-Za-z0-9._/-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")


class WorkspaceError(RuntimeError):
    """Base class for everything this module raises."""


class WorkspaceIdentityError(WorkspaceError, ValueError):
    """The (project, noteable, iid) triple is not a usable identity."""


class WorkspaceUnsafeError(WorkspaceError):
    """A path escaped its root, or something that must not be deleted was found."""


class WorkspaceDirtyError(WorkspaceError):
    """The working tree has uncommitted changes and the operation would lose them."""


class WorkspaceBaselineError(WorkspaceError):
    """The merge request's source branch / head is missing or not trustworthy.

    This is raised instead of silently checking out ``main``: a workspace on the
    wrong branch produces confidently wrong reviews, which is worse than a
    failed task.
    """


class WorkspaceConfigError(WorkspaceError):
    """The service is not configured well enough to create a workspace."""


class WorkspaceGitError(WorkspaceError):
    """A git command failed. ``stderr`` is truncated to keep logs sane."""

    def __init__(self, args: Sequence[str], returncode: int, stderr: str):
        self.args_list = list(args)
        self.returncode = returncode
        self.stderr = stderr[-2000:]
        super().__init__(
            f"git {' '.join(self.args_list)} failed with {returncode}: {self.stderr.strip()}"
        )


# ---------------------------------------------------------------------------
# identity
# ---------------------------------------------------------------------------


@dataclass(frozen=True, order=True)
class WorkspaceIdentity:
    """What a workspace belongs to. Same triple as ``session_key`` (spec §5)."""

    project_id: int
    noteable_type: str
    iid: int

    def __post_init__(self) -> None:
        # ``bool`` is an ``int`` in Python and would silently become 0/1.
        for name, value in (("project_id", self.project_id), ("iid", self.iid)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise WorkspaceIdentityError(f"{name} must be an integer, got {value!r}")
            if value <= 0:
                raise WorkspaceIdentityError(f"{name} must be positive, got {value!r}")
        if self.noteable_type not in NOTEABLE_TYPES:
            raise WorkspaceIdentityError(
                f"noteable_type must be one of {NOTEABLE_TYPES}, got {self.noteable_type!r}"
            )

    @property
    def key(self) -> str:
        """Exactly the format ingress already uses for ``workspace_key``."""
        return f"{self.project_id}:{self.noteable_type}:{self.iid}"

    @property
    def directory(self) -> str:
        """Directory name under ``<workspace_root>/<project_id>/``.

        Merge requests use the bare IID (the layout the architecture review
        asked for). Issues are prefixed because ``Issue #5`` and ``MR !5``
        would otherwise collide inside one project.
        """
        if self.noteable_type == "MergeRequest":
            return str(self.iid)
        return f"issue-{self.iid}"

    @property
    def branch(self) -> str:
        return f"agent/mr-{self.iid}" if self.noteable_type == "MergeRequest" \
            else f"agent/issue-{self.iid}"

    @classmethod
    def from_key(cls, key: str) -> "WorkspaceIdentity":
        parts = key.split(":")
        if len(parts) != 3:
            raise WorkspaceIdentityError(f"malformed workspace key: {key!r}")
        project, noteable, iid = parts
        try:
            return cls(int(project), noteable, int(iid))
        except ValueError as exc:
            raise WorkspaceIdentityError(f"malformed workspace key: {key!r}") from exc


# ---------------------------------------------------------------------------
# paths and status
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# baseline: what the merge request actually points at
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MergeRequestBaseline:
    """The source commit and diff version confirmed by GitLab for a target MR."""

    project_id: int
    iid: int
    source_project_id: int
    source_branch: str
    head_sha: str
    target_branch: str = ""
    base_sha: str = ""
    start_sha: str = ""
    source_path: str = ""
    source_remote: str = ""
    use_target_mr_ref: bool = False

    def __post_init__(self) -> None:
        for name, value in (("project_id", self.project_id), ("iid", self.iid),
                            ("source_project_id", self.source_project_id)):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise WorkspaceBaselineError(f"{name} must be a positive integer, got {value!r}")
        if not _BRANCH_RE.match(self.source_branch or ""):
            raise WorkspaceBaselineError(
                f"source_branch is not a usable branch name: {self.source_branch!r}")
        if self.source_branch.endswith("/") or self.source_branch.endswith(".lock"):
            raise WorkspaceBaselineError(
                f"source_branch is not a usable branch name: {self.source_branch!r}")
        if not _SHA_RE.match(self.head_sha or ""):
            raise WorkspaceBaselineError(
                f"head_sha must be a full lowercase object id, got {self.head_sha!r}")
        if self.target_branch and not _BRANCH_RE.match(self.target_branch):
            raise WorkspaceBaselineError(
                f"target_branch is not a usable branch name: {self.target_branch!r}")
        if bool(self.base_sha) != bool(self.start_sha) or any(
                value and not _SHA_RE.fullmatch(value) for value in (self.base_sha, self.start_sha)):
            raise WorkspaceBaselineError("invalid MR diff references")
        if type(self.use_target_mr_ref) is not bool or (self.use_target_mr_ref and (
                self.source_project_id == self.project_id or self.source_path or self.source_remote)):
            raise WorkspaceBaselineError("invalid target MR reference checkout")
        if self.source_project_id != self.project_id and not (
                self.base_sha and (self.use_target_mr_ref or self.source_path and self.source_remote)):
            raise WorkspaceBaselineError(
                "cross-fork merge request lacks verified source and diff metadata")

    def request_fields(self):
        data = dict(vars(self))
        for name in ("source_path", "source_remote", "base_sha", "start_sha", "use_target_mr_ref"):
            if not data[name]:
                del data[name]
        return data

    @property
    def cache_project_id(self) -> int:
        return self.project_id if self.use_target_mr_ref else self.source_project_id

    @property
    def checkouts_branch(self) -> str:
        """The source branch the workspace tracks."""
        return self.source_branch


class BaselineResolver:
    """Protocol: ``(identity) -> MergeRequestBaseline | None``."""

    def __call__(self, identity: WorkspaceIdentity) -> MergeRequestBaseline | None:
        raise NotImplementedError


class StaticBaselineResolver:
    """Test/offline resolver backed by a mapping."""

    def __init__(self, baselines: dict[str, MergeRequestBaseline] | None = None):
        self._baselines = dict(baselines or {})

    def add(self, baseline: MergeRequestBaseline) -> None:
        self._baselines[f"{baseline.project_id}:MergeRequest:{baseline.iid}"] = baseline

    def __call__(self, identity: WorkspaceIdentity) -> MergeRequestBaseline | None:
        return self._baselines.get(identity.key)


class NullBaselineResolver:
    """Default: no trusted source, therefore no workspace."""

    def __call__(self, identity: WorkspaceIdentity) -> MergeRequestBaseline | None:
        return None


@dataclass(frozen=True)
class WorkspacePaths:
    root: Path      # <workspace_root>/<project_id>/<dir>
    src: Path       # <root>/src  (the git worktree)
    logs: Path      # <root>/logs
    meta: Path      # <root>/meta.json

    def as_dict(self) -> dict[str, str]:
        return {"root": str(self.root), "src": str(self.src),
                "logs": str(self.logs), "meta": str(self.meta)}


@dataclass(frozen=True)
class WorkspaceStatus:
    """Observed state of one workspace, as of the last call that produced it."""

    exists: bool = False
    branch: str = ""
    head_sha: str = ""
    base_sha: str = ""
    source_branch: str = ""
    dirty: bool = False
    changed_paths: tuple[str, ...] = ()
    ahead: int = 0
    behind: int = 0
    state: str = "missing"

    @property
    def clean(self) -> bool:
        return self.exists and not self.dirty

    @property
    def diverged(self) -> bool:
        """Local commits exist that are not on the recorded upstream."""
        return self.ahead > 0

    def as_dict(self) -> dict[str, object]:
        return {
            "exists": self.exists,
            "branch": self.branch,
            "head_sha": self.head_sha,
            "base_sha": self.base_sha,
            "source_branch": self.source_branch,
            "dirty": self.dirty,
            "changed_paths": list(self.changed_paths),
            "ahead": self.ahead,
            "behind": self.behind,
            "state": self.state,
        }


@dataclass(frozen=True)
class SnapshotRef:
    """A reproducible pointer at the code a run was planned against.

    ``complete`` is the honest bit: when the diff or the untracked-file set
    exceeds the hashing budget, the digest still identifies *something*, but it
    is not the whole tree. Downstream code must refuse to treat an incomplete
    snapshot as a full code identity.
    """

    head_sha: str
    dirty: bool
    patch_sha256: str | None = None
    patch_bytes: int = 0
    truncated: bool = False
    complete: bool = True

    def as_dict(self) -> dict[str, object]:
        return {
            "head_sha": self.head_sha,
            "dirty": self.dirty,
            "patch_sha256": self.patch_sha256,
            "patch_bytes": self.patch_bytes,
            "truncated": self.truncated,
            "complete": self.complete,
        }


@dataclass(frozen=True)
class SyncOutcome:
    """Result of comparing a workspace against its upstream."""

    status: str            # unchanged | updated | diverged | blocked
    previous_base: str = ""
    new_base: str = ""
    head_sha: str = ""
    dirty: bool = False
    conflict_risk: bool = False
    detail: str = ""

    @property
    def changed(self) -> bool:
        return self.status in ("updated", "diverged")


@dataclass(frozen=True)
class Workspace:
    """Handle returned by :meth:`WorkspaceManager.ensure`."""

    identity: WorkspaceIdentity
    paths: WorkspacePaths
    record: WorkspaceRecord
    created: bool = False

    @property
    def key(self) -> str:
        return self.identity.key


# ---------------------------------------------------------------------------
# manager
# ---------------------------------------------------------------------------


class GitRepositoryCache:
    """Control-owned Git object cache without an expanded workspace."""

    def __init__(self, repo_cache_root, *, git="git", git_timeout=60,
                 user_name="real-agent", user_email="real-agent@localhost"):
        self.repo_cache_root = _checked_root(repo_cache_root, "repo_cache_root")
        _reject_control_state_root(self.repo_cache_root, "repo_cache_root")
        self.git, self.git_timeout = git, git_timeout
        self.user_name, self.user_email = user_name, user_email

    def repo_path(self, project_id: int) -> Path:
        if isinstance(project_id, bool) or not isinstance(project_id, int) or project_id <= 0:
            raise WorkspaceIdentityError(f"project_id must be a positive integer, got {project_id!r}")
        path = self.repo_cache_root / f"{project_id}.git"
        _assert_within(path, self.repo_cache_root, "repo cache")
        return path

    def _ensure_repo(self, repo: Path, remote_url: str | None, *, credential_remote=None, empty=False) -> None:
        if (repo / "HEAD").exists():
            return
        if not remote_url:
            raise WorkspaceError(
                f"repo cache {repo} is missing and no remote_url was supplied")
        if remote_url.startswith("-"):
            raise WorkspaceUnsafeError(f"refusing a remote URL that looks like a flag: {remote_url!r}")
        _reject_credentials(remote_url)
        repo.parent.mkdir(parents=True, exist_ok=True)
        if empty:
            with tempfile.TemporaryDirectory(dir=repo.parent, prefix=".mr-cache-") as directory:
                staging = Path(directory) / "repo.git"
                self._git(["init", "--bare", "--template=", str(staging)], cwd=repo.parent)
                self._git(["remote", "add", "origin", remote_url], cwd=staging)
                staging.rename(repo)
            return
        # A bare clone keeps refs under refs/remotes/origin/* exactly like a
        # normal clone, which is what the worktrees below expect.
        self._git(["clone", "--bare", "--no-single-branch", remote_url, str(repo)],
                  cwd=repo.parent, credential_remote=credential_remote)
        LOGGER.info("initialised object cache %s from %s", repo, _redact_url(remote_url))

    def _fetch(self, repo: Path, *, credential_remote=None) -> None:
        self._git(["fetch", "--prune", "--tags", "--force", "origin",
                   "+refs/heads/*:refs/remotes/origin/*"], cwd=repo, credential_remote=credential_remote)

    def _rev_parse(self, cwd: Path, *args: str) -> str:
        result = self._git(["rev-parse", *args], cwd=cwd, check=False)
        return result.stdout.strip() if result.returncode == 0 else ""

    def _git(self, args: Sequence[str], *, cwd: Path, check: bool = True,
             timeout: float | None = None,
             stdin_text: str | None = None, credential_remote=None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env.pop("RA_CONFIRMED_SOURCE_REMOTE", None)
        if credential_remote:
            env["RA_CONFIRMED_SOURCE_REMOTE"] = credential_remote
        env.update({
            "GIT_OPTIONAL_LOCKS": "0",  # read-only observations must not refresh the real index
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "/bin/false",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": self.user_name,
            "GIT_AUTHOR_EMAIL": self.user_email,
            "GIT_COMMITTER_NAME": self.user_name,
            "GIT_COMMITTER_EMAIL": self.user_email,
            "LC_ALL": "C",
        })
        for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                     "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
            env.pop(name, None)
        command = [self.git, *args]
        try:
            result = subprocess.run(
                command, cwd=str(cwd), env=env, capture_output=True, text=True,
                timeout=timeout or self.git_timeout, check=False, input=stdin_text,
            )
        except subprocess.TimeoutExpired as exc:
            raise WorkspaceGitError(args, -1, f"timed out after {exc.timeout}s") from exc
        except FileNotFoundError as exc:  # pragma: no cover - deployment error
            raise WorkspaceError(f"git executable not found: {self.git}") from exc
        if check and result.returncode != 0:
            raise WorkspaceGitError(args, result.returncode, result.stderr or result.stdout)
        return result


class WorkspaceManager(GitRepositoryCache):
    """Creates, tracks, syncs and retires per-MR git workspaces."""

    def __init__(
        self,
        store: Store,
        *,
        workspace_root: str | Path,
        repo_cache_root: str | Path,
        git: str = "git",
        user_name: str = "real-agent",
        user_email: str = "real-agent@localhost",
        archive_root: str | Path | None = None,
        git_timeout: float = 300.0,
        max_workspaces: int | None = None,
        remote_url_for: Callable[[str, int], str] | None = None,
    ):
        self.store = store
        super().__init__(repo_cache_root, git=git, git_timeout=git_timeout,
                         user_name=user_name, user_email=user_email)
        self.max_workspaces = max_workspaces
        #: ``(project_path, project_id) -> url``. Kept injectable because the
        #: service account holds the credentials and the URL must never be
        #: assembled from webhook text without going through this hook.
        self.remote_url_for = remote_url_for

        self.workspace_root = _checked_root(workspace_root, "workspace_root")
        # Archived trees live beside the roots, never inside a workspace, so a
        # later purge can never walk into a live workspace by accident.
        self.archive_root = _checked_root(
            archive_root if archive_root is not None
            else self.workspace_root.parent / "archived",
            "archive_root",
        )

        # The execution identity must not need access to the control service's
        # private state, and the control service must not write user code into
        # it. Keeping the roots separate is what makes that possible without
        # widening /srv/real-agent.
        for name, root in (("workspace_root", self.workspace_root),
                           ("archive_root", self.archive_root)):
            _reject_control_state_root(root, name)

    # -- paths ------------------------------------------------------------

    def paths_for(self, identity: WorkspaceIdentity) -> WorkspacePaths:
        """Derive every path from integers, then verify nothing escaped."""
        project_dir = self.workspace_root / str(identity.project_id)
        root = project_dir / identity.directory
        _assert_within(root, self.workspace_root, "workspace root")
        return WorkspacePaths(root=root, src=root / "src",
                              logs=root / "logs", meta=root / "meta.json")

    # -- create / reuse ---------------------------------------------------

    def ensure(
        self,
        identity: WorkspaceIdentity,
        *,
        baseline: MergeRequestBaseline | None = None,
        remote_url: str | None = None,
        project_path: str = "",
        refresh: bool = True,
        allow_dirty: bool = False,
    ) -> Workspace:
        """Open the workspace for ``identity``, creating it when absent.

        **Creation requires a baseline.** ``baseline`` (source branch + reviewed
        head) must come from a trusted source; without it this method refuses
        rather than guessing ``main``/``develop``, because a checkout on the
        wrong branch produces a confident, wrong review.

        Reuse is the normal path: a second comment on the same MR must find the
        same checkout, the same branch and the same ``build/`` directory.

        ``allow_dirty`` never discards local edits; it only permits opening a
        workspace that already has them. Nothing here resets a working tree.
        """
        paths = self.paths_for(identity)
        _guard_symlinks(paths)

        if baseline is not None and baseline.source_project_id != identity.project_id:
            raise WorkspaceBaselineError("cross-fork requires the system Worker executor")

        repo = self.repo_path(identity.project_id)
        if remote_url is None and self.remote_url_for is not None:
            remote_url = self.remote_url_for(project_path, identity.project_id)
        self._ensure_repo(repo, remote_url)
        if refresh:
            self._fetch(repo)

        if self._worktree_registered(repo, paths.src):
            if paths.src.is_dir() and (paths.src / ".git").exists():
                return self._existing(identity, paths, repo, baseline, allow_dirty)
            # Registered but gone from disk: a stale entry, not a live workspace.
            self._git(["worktree", "prune"], cwd=repo)

        if paths.src.exists() or paths.src.is_symlink():
            # A directory that is not a registered worktree is somebody else's
            # data (or a half-finished manual operation). Never delete it.
            raise WorkspaceUnsafeError(
                f"{paths.src} exists but is not a git worktree of {repo}; "
                "refusing to overwrite it"
            )
        if baseline is None:
            raise WorkspaceBaselineError(
                f"refusing to create a workspace for {identity.key} without a trusted "
                "baseline (source branch and head SHA); guessing the default branch "
                "would review the wrong code")
        return self._create(identity, paths, repo, baseline)

    def _create(self, identity: WorkspaceIdentity, paths: WorkspacePaths,
                repo: Path, baseline: MergeRequestBaseline) -> Workspace:
        if (baseline.project_id, baseline.iid) != (identity.project_id, identity.iid):
            raise WorkspaceBaselineError("baseline belongs to another workspace")
        branch_ref = f"refs/remotes/origin/{baseline.checkouts_branch}"
        if not self._rev_parse(repo, branch_ref):
            raise WorkspaceBaselineError(
                f"source branch {baseline.checkouts_branch!r} of {identity.key} is not in "
                f"the mirror; the merge request may be closed or the branch deleted")

        # The reviewed commit must be present and equal to the source tip.
        # An older webhook is a race requiring fresh confirmation, not consent
        # to silently review a newer revision.
        if not self._object_exists(repo, f"{baseline.head_sha}^{{commit}}"):
            raise WorkspaceBaselineError(
                f"head {baseline.head_sha[:12]} of {identity.key} is not in the mirror "
                "after fetch; refusing to guess what to check out")
        tip = self._rev_parse(repo, branch_ref)
        if not self._is_ancestor(repo, baseline.head_sha, tip):
            raise WorkspaceBaselineError(
                f"head {baseline.head_sha[:12]} is not reachable from "
                f"{baseline.checkouts_branch} (tip {tip[:12]}); the source branch was "
                "rewritten and the merge request baseline is no longer trustworthy")
        if tip != baseline.head_sha:
            raise WorkspaceBaselineError(
                "source branch HEAD differs from the confirmed MR baseline; refresh metadata")
        start_sha = baseline.head_sha

        paths.root.mkdir(parents=True, exist_ok=True)
        paths.logs.mkdir(mode=0o700, exist_ok=True)

        branch = identity.branch
        if self._branch_exists(repo, branch):
            raise WorkspaceUnsafeError(
                f"orphan branch {branch} exists; preserve and inspect it before recreating")

        self._git(["worktree", "prune"], cwd=repo)
        self._git(["worktree", "add", "-b", branch, str(paths.src), start_sha], cwd=repo)

        now = _now()
        record = self.store.upsert_workspace(
            key=identity.key,
            project_id=identity.project_id,
            noteable_type=identity.noteable_type,
            noteable_iid=identity.iid,
            path=str(paths.root),
            repo_path=str(repo),
            branch=branch,
            source_branch=baseline.checkouts_branch,
            base_sha=start_sha,
            commit_sha=start_sha,
            state="active",
            dirty=False,
        )
        self._write_meta(paths, identity, record, created_at=now)
        LOGGER.info("created workspace %s at %s (%s @ %s)",
                    identity.key, paths.src, baseline.checkouts_branch, start_sha[:12])
        return Workspace(identity=identity, paths=paths, record=record, created=True)

    def _existing(self, identity: WorkspaceIdentity, paths: WorkspacePaths,
                  repo: Path, baseline: MergeRequestBaseline | None,
                  allow_dirty: bool) -> Workspace:
        status = self.status(identity)
        if status.dirty and not allow_dirty:
            raise WorkspaceDirtyError(
                f"workspace {identity.key} has {len(status.changed_paths)} uncommitted "
                f"change(s); pass allow_dirty=True to open it anyway"
            )
        recorded_branch = self.store.get_workspace(identity.key)
        source_branch = (recorded_branch.source_branch if recorded_branch else "") or ""
        if baseline is not None:
            if (baseline.project_id, baseline.iid) != (identity.project_id, identity.iid):
                raise WorkspaceBaselineError("baseline belongs to another workspace")
            tip = self._rev_parse(repo, f"refs/remotes/origin/{baseline.source_branch}")
            if tip != baseline.head_sha:
                raise WorkspaceBaselineError("source branch HEAD differs from confirmed MR baseline")
            if recorded_branch and recorded_branch.base_sha != baseline.head_sha:
                raise WorkspaceBaselineError("workspace base differs from confirmed MR baseline; sync explicitly")
        if baseline is not None and source_branch and baseline.checkouts_branch != source_branch:
            # Silently switching branches under an existing workspace would mix
            # two histories; require an explicit archive first.
            raise WorkspaceBaselineError(
                f"workspace {identity.key} tracks {source_branch!r} but the merge request "
                f"now says {baseline.checkouts_branch!r}; archive it before re-creating")
        record = self.store.upsert_workspace(
            key=identity.key,
            project_id=identity.project_id,
            noteable_type=identity.noteable_type,
            noteable_iid=identity.iid,
            path=str(paths.root),
            repo_path=str(repo),
            branch=status.branch or identity.branch,
            source_branch=source_branch or (baseline.checkouts_branch if baseline else ""),
            base_sha=self._recorded_base(identity, repo, source_branch),
            commit_sha=status.head_sha,
            state="active",
            dirty=status.dirty,
        )
        self._write_meta(paths, identity, record)
        return Workspace(identity=identity, paths=paths, record=record, created=False)

    # -- observation ------------------------------------------------------

    def status(self, identity: WorkspaceIdentity) -> WorkspaceStatus:
        paths = self.paths_for(identity)
        record = self.store.get_workspace(identity.key)
        if not paths.src.is_dir() or not (paths.src / ".git").exists():
            return WorkspaceStatus(exists=False, state=(record.state if record else "missing"))

        head_sha = self._rev_parse(paths.src, "HEAD")
        branch = self._current_branch(paths.src)
        dirty, changed = self._dirty(paths.src)

        source_branch = (record.source_branch if record and record.source_branch else "") or ""
        ahead = behind = 0
        if source_branch:
            counts = self._rev_parse(paths.src,
                                     f"--left-right", "--count",
                                     f"refs/remotes/origin/{source_branch}...HEAD")
            if counts:
                parts = counts.split()
                if len(parts) == 2 and all(p.isdigit() for p in parts):
                    behind, ahead = int(parts[0]), int(parts[1])
        return WorkspaceStatus(
            exists=True,
            branch=branch,
            head_sha=head_sha,
            base_sha=(record.base_sha if record and record.base_sha else ""),
            source_branch=source_branch,
            dirty=dirty,
            changed_paths=changed,
            ahead=ahead,
            behind=behind,
            state=(record.state if record else "unknown"),
        )

    def snapshot(self, identity: WorkspaceIdentity) -> SnapshotRef:
        """Identify the exact code a run would see, including local edits.

        The digest covers three things: the porcelain listing (which names every
        changed and untracked path), the binary diff of tracked changes, and the
        **content** of untracked files — a file that only changes its bytes must
        change the identity, and hashing names alone would silently miss it.

        Limits, and what they mean:

        * a diff larger than ``MAX_PATCH_BYTES`` is hashed up to the limit and
          reported ``truncated`` → ``complete=False``;
        * more than ``MAX_UNTRACKED_FILES`` untracked files, or more than
          ``MAX_UNTRACKED_BYTES`` of them, are named but not hashed →
          ``complete=False``;
        * binary files are hashed by ``git hash-object``, so identical bytes
          give identical digests regardless of content type.

        An incomplete snapshot is never presented as a full tree identity.
        """
        paths = self.paths_for(identity)
        head_sha = self._rev_parse(paths.src, "HEAD")
        if not head_sha:
            raise WorkspaceError(f"workspace {identity.key} has no HEAD")
        dirty, _ = self._dirty(paths.src)
        if not dirty:
            return SnapshotRef(head_sha=head_sha, dirty=False)

        listing = self._git(["status", "--porcelain=v1", "--untracked-files=normal"],
                            cwd=paths.src).stdout
        patch = self._git(["diff", "HEAD", "--binary"], cwd=paths.src).stdout
        truncated = len(patch) > MAX_PATCH_BYTES
        complete = not truncated

        manifest: list[str] = []
        untracked = list(self._untracked_files(paths.src))
        if len(untracked) > MAX_UNTRACKED_FILES:
            complete = False
            hashed_names = untracked[:MAX_UNTRACKED_FILES]
            for name in untracked[MAX_UNTRACKED_FILES:]:
                manifest.append(f"{name}\0unhashed\0{self._size(paths.src, name)}")
        else:
            hashed_names = untracked

        budget = MAX_UNTRACKED_BYTES
        within_budget: list[str] = []
        for name in hashed_names:
            size = self._size(paths.src, name)
            if size is not None and size <= budget:
                within_budget.append(name)
                budget -= size
            else:
                complete = False
                manifest.append(f"{name}\0size-only\0{size}")

        digests = self._content_digests(paths.src, within_budget)
        for name in within_budget:
            size = self._size(paths.src, name)
            digest = digests.get(name)
            if digest is None:
                complete = False
                manifest.append(f"{name}\0hash-failed\0{size}")
            else:
                manifest.append(f"{name}\0{digest}\0{size}")

        material = "\n".join([
            listing,
            patch[:MAX_PATCH_BYTES],
            *manifest,
        ])
        body = material.encode("utf-8", "replace")
        return SnapshotRef(
            head_sha=head_sha,
            dirty=True,
            patch_sha256=hashlib.sha256(body).hexdigest(),
            patch_bytes=len(body),
            truncated=truncated,
            complete=complete,
        )

    # -- sync -------------------------------------------------------------

    def sync(self, identity: WorkspaceIdentity, *, allow_dirty: bool = False,
             take_updates: bool = True) -> SyncOutcome:
        """Compare with the source branch and optionally fast-forward.

        A workspace that only sits at its recorded base is moved forward
        automatically (that is what "the source branch changed" means). A
        workspace with local commits is **never** rewritten: the caller gets
        ``diverged`` and decides. A dirty workspace blocks the operation
        unless ``allow_dirty`` is set.
        """
        paths = self.paths_for(identity)
        record = self.store.get_workspace(identity.key)
        if record is None or not paths.src.is_dir():
            raise WorkspaceError(f"workspace {identity.key} does not exist")

        repo = self.repo_path(identity.project_id)
        self._fetch(repo)
        source_branch = record.source_branch or self._default_branch(repo)
        new_base = self._rev_parse(repo, f"refs/remotes/origin/{source_branch}")
        previous_base = record.base_sha or ""
        status = self.status(identity)

        if status.dirty and not allow_dirty:
            return SyncOutcome(status="blocked", previous_base=previous_base,
                               new_base=new_base, head_sha=status.head_sha,
                               dirty=True,
                               detail="uncommitted changes present")

        if not new_base or new_base == previous_base:
            return SyncOutcome(status="unchanged", previous_base=previous_base,
                               new_base=new_base, head_sha=status.head_sha,
                               dirty=status.dirty)

        if not take_updates:
            return SyncOutcome(status="diverged", previous_base=previous_base,
                               new_base=new_base, head_sha=status.head_sha,
                               dirty=status.dirty, conflict_risk=True,
                               detail="source branch moved; update not applied")

        # No local commits since the recorded base => a fast-forward is safe.
        if previous_base and status.head_sha == previous_base:
            try:
                self._git(["merge", "--ff-only", f"refs/remotes/origin/{source_branch}"],
                          cwd=paths.src)
            except WorkspaceGitError as exc:
                # Usually "local changes would be overwritten". Report it as a
                # blocked sync instead of failing the task: the tree is intact.
                return SyncOutcome(status="blocked", previous_base=previous_base,
                                   new_base=new_base, head_sha=status.head_sha,
                                   dirty=status.dirty, conflict_risk=True,
                                   detail=str(exc))
            head_sha = self._rev_parse(paths.src, "HEAD")
            # A merge does not clean the tree: uncommitted edits that the merge
            # did not touch survive it. Re-observe instead of assuming False,
            # otherwise the record would claim "clean" for a dirty workspace.
            still_dirty, _ = self._dirty(paths.src)
            self.store.upsert_workspace(
                key=identity.key, project_id=identity.project_id,
                noteable_type=identity.noteable_type, noteable_iid=identity.iid,
                base_sha=new_base, commit_sha=head_sha, dirty=still_dirty,
                state="active",
            )
            LOGGER.info("workspace %s fast-forwarded %s -> %s (dirty=%s)", identity.key,
                        previous_base[:12], new_base[:12], still_dirty)
            return SyncOutcome(status="updated", previous_base=previous_base,
                               new_base=new_base, head_sha=head_sha, dirty=still_dirty)

        # Local commits exist on top of the old base: the two histories diverged.
        self.store.upsert_workspace(
            key=identity.key, project_id=identity.project_id,
            noteable_type=identity.noteable_type, noteable_iid=identity.iid,
            state="diverged",
        )
        return SyncOutcome(status="diverged", previous_base=previous_base,
                           new_base=new_base, head_sha=status.head_sha,
                           dirty=status.dirty, conflict_risk=True,
                           detail="local commits are not on the new base")

    # -- archive / purge --------------------------------------------------

    def unsaved_work(self, identity: WorkspaceIdentity) -> tuple[bool, int]:
        """Is there anything in this workspace that only exists here?

        Returns ``(dirty, unpushed_commits)``. "Unpushed" means commits not
        reachable from any remote-tracking branch: deleting the branch would
        make them unreachable.
        """
        paths = self.paths_for(identity)
        if not paths.src.is_dir():
            repo = self.repo_path(identity.project_id)
            if not self._branch_exists(repo, identity.branch):
                return False, 0
            counted = self._git(["rev-list", "--count", f"refs/heads/{identity.branch}",
                                 "--not", "--remotes"], cwd=repo)
            return False, int(counted.stdout.strip())
        if not (paths.src / ".git").exists():
            # Not a worktree at all: there is no git state to lose. Deleting such
            # a directory is refused elsewhere, so this is not a silent pass.
            return False, 0
        dirty, _ = self._dirty(paths.src)
        counted = self._git(["rev-list", "--count", "HEAD", "--not", "--remotes"],
                            cwd=paths.src)
        commits = int(counted.stdout.strip())
        return dirty, commits

    def rescue(self, identity: WorkspaceIdentity) -> Path | None:
        """Write everything that is not in the mirror into the archive root.

        Produces, under ``archived/<pid>/<dir>.rescued-<utc>/rescue/``:

        * ``uncommitted.patch`` — ``git diff HEAD --binary`` (tracked edits);
        * ``untracked/`` — copies of files git does not track yet;
        * ``commits.bundle`` — commits not reachable from any remote ref;
        * ``RESTORE.md`` — the exact commands to put it all back.

        Returns the rescue directory, or ``None`` when there is nothing to save.
        """
        paths = self.paths_for(identity)
        repo = self.repo_path(identity.project_id)
        dirty, commits = self.unsaved_work(identity)
        if not dirty and commits == 0:
            return None
        before = self.snapshot(identity).as_dict() if paths.src.is_dir() else None

        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        parent = self.archive_root / str(identity.project_id)
        parent.mkdir(parents=True, exist_ok=True)
        target = Path(tempfile.mkdtemp(prefix=f"{identity.directory}.rescued-{stamp}-", dir=parent))
        _assert_within(target, self.archive_root, "rescue root")
        rescue_dir = target / "rescue"
        rescue_dir.mkdir(parents=True, exist_ok=True)

        notes: list[str] = [f"# Rescue of {identity.key}", ""]

        if dirty:
            patch = self._git(["diff", "HEAD", "--binary"], cwd=paths.src).stdout
            (rescue_dir / "uncommitted.patch").write_text(patch, encoding="utf-8")
            if (rescue_dir / "uncommitted.patch").read_text(encoding="utf-8") != patch:
                raise WorkspaceUnsafeError("patch readback failed")
            notes.append(f"- `uncommitted.patch`: {len(patch)} bytes of tracked changes")
            staged = self._git(["diff", "--cached", "HEAD", "--binary"], cwd=paths.src).stdout
            (rescue_dir / "staged.patch").write_text(staged, encoding="utf-8")
            if (rescue_dir / "staged.patch").read_text(encoding="utf-8") != staged:
                raise WorkspaceUnsafeError("staged patch readback failed")

            untracked = list(self._untracked_files(paths.src))
            for relative in untracked:
                destination = rescue_dir / "untracked" / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                source = paths.src / relative
                if source.is_symlink() or not source.is_file():
                    raise WorkspaceUnsafeError(f"cannot safely rescue {relative!r}")
                shutil.copy2(source, destination)
                if hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(destination.read_bytes()).digest():
                    raise WorkspaceUnsafeError(f"rescue verification failed for {relative!r}")
            if untracked:
                notes.append(f"- `untracked/`: {len(untracked)} file(s) git did not track")

        if commits:
            bundle = rescue_dir / "commits.bundle"
            revision = f"refs/heads/{identity.branch}"
            bundle_cwd = paths.src if paths.src.is_dir() else repo
            if paths.src.is_dir() and self._rev_parse(repo, revision) != self._rev_parse(paths.src, "HEAD"):
                revision = "HEAD"
            self._git(["bundle", "create", str(bundle), revision, "--not", "--remotes"], cwd=bundle_cwd)
            self._git(["bundle", "verify", str(bundle)], cwd=repo)
            # verify checks the header/prerequisites; unbundle also checks the
            # pack stream/checksum. Importing existing objects is non-destructive.
            self._git(["bundle", "unbundle", str(bundle)], cwd=repo)
            heads = self._git(["bundle", "list-heads", str(bundle)], cwd=repo).stdout
            expected = self._rev_parse(bundle_cwd, revision)
            if not any(line.split()[0] == expected for line in heads.splitlines()):
                raise WorkspaceUnsafeError("rescue bundle does not contain expected HEAD")
            notes.append(f"- `commits.bundle`: {commits} commit(s) not on any remote")

        notes.extend([
            "",
            "## Restore",
            "",
            "```bash",
            f"git clone --bare {repo} /tmp/restore.git",
            "cd /tmp/restore.git",
            "git worktree add /tmp/restore-work HEAD",
            "cd /tmp/restore-work",
            f"git apply {rescue_dir / 'uncommitted.patch'}   # if the patch exists",
            f"git apply --cached {rescue_dir / 'staged.patch'}   # restores index separately",
            "```",
            "",
            "If `commits.bundle` exists, fetch it into a scratch clone before applying "
            "the patch (it holds the commits that only lived on the agent branch).",
            "",
        ])
        (rescue_dir / "RESTORE.md").write_text("\n".join(notes), encoding="utf-8")
        manifest = {str(p.relative_to(rescue_dir)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in rescue_dir.rglob("*") if p.is_file()}
        after = self.snapshot(identity).as_dict() if paths.src.is_dir() else None
        if before != after:
            raise WorkspaceUnsafeError("workspace changed during rescue; refusing destruction")
        (rescue_dir / "VERIFIED.json").write_text(json.dumps({
            "identity": identity.key, "snapshot": before, "files": manifest,
            "branch_head": self._rev_parse(repo, f"refs/heads/{identity.branch}"),
        }), encoding="utf-8")
        # Readback catches logical/copy failures; fsync also makes the rescue
        # durable before archive is allowed to remove the only live checkout.
        for artifact in rescue_dir.rglob("*"):
            if artifact.is_file():
                with artifact.open("rb") as stream:
                    os.fsync(stream.fileno())
        directories = [p for p in rescue_dir.rglob("*") if p.is_dir()]
        directories.extend([rescue_dir, target, target.parent, self.archive_root,
                            self.archive_root.parent])
        for directory in sorted(set(directories), key=lambda p: len(p.parts), reverse=True):
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        LOGGER.warning("rescued unsaved work of %s into %s (dirty=%s, commits=%d)",
                       identity.key, rescue_dir, dirty, commits)
        return rescue_dir

    def archive(self, identity: WorkspaceIdentity, *, force: bool = False,
                keep_branch: bool = False, rescue: bool = True) -> Path | None:
        """Retire a workspace **without losing work**.

        Default behaviour is conservative: when the tree is dirty or the branch
        holds commits that exist nowhere else, ``archive`` refuses and says so.
        ``force=True`` is the separate, explicit destructive path: it writes a
        rescue copy first (unless ``rescue=False``), then removes the worktree
        with ``--force`` because git itself considers that unsafe.

        The bare mirror is left alone — another MR of the same project may
        still need it.
        """
        paths = self.paths_for(identity)
        _guard_symlinks(paths)
        repo = self.repo_path(identity.project_id)

        dirty, commits = self.unsaved_work(identity)
        rescue_dir: Path | None = None
        if dirty or commits:
            if not force:
                raise WorkspaceUnsafeError(
                    f"workspace {identity.key} holds unsaved work "
                    f"(dirty={dirty}, commits not on any remote={commits}); "
                    "call rescue() first, or archive(force=True) to save and discard")
            if rescue:
                rescue_dir = self.rescue(identity)
                if rescue_dir is None:
                    raise WorkspaceUnsafeError("rescue did not produce a verified artifact")
                self._verify_rescue(identity, rescue_dir)

        if self._worktree_registered(repo, paths.src):
            self._git(["worktree", "remove", "--force", str(paths.src)], cwd=repo)
            self._git(["worktree", "prune"], cwd=repo)
        elif paths.src.exists():
            # Not ours to delete.
            raise WorkspaceUnsafeError(
                f"{paths.src} is not a registered worktree; refusing to delete it")

        if not keep_branch:
            self._delete_branch(repo, identity.branch)

        archived: Path | None = None
        if paths.root.exists():
            archived = self.archive_root / str(identity.project_id) / \
                f"{identity.directory}.{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
            archived.parent.mkdir(parents=True, exist_ok=True)
            _assert_within(archived, self.archive_root, "archive root")
            if paths.root.is_symlink():
                raise WorkspaceUnsafeError(f"{paths.root} is a symlink; refusing to move it")
            os.replace(paths.root, archived)
            # Keep the rescue next to the archive so the two are never separated.
            if rescue_dir is not None and rescue_dir.parent.exists():
                sibling = archived / "rescue"
                if not sibling.exists():
                    os.replace(rescue_dir, sibling)
                    try:
                        rescue_dir.parent.rmdir()
                    except OSError:
                        pass

        self.store.upsert_workspace(
            key=identity.key, project_id=identity.project_id,
            noteable_type=identity.noteable_type, noteable_iid=identity.iid,
            path=None, state="archived",
        )
        LOGGER.info("archived workspace %s -> %s (rescued=%s)",
                    identity.key, archived, rescue_dir is not None)
        return archived

    def _verify_rescue(self, identity: WorkspaceIdentity, rescue_dir: Path) -> None:
        try:
            manifest = json.loads((rescue_dir / "VERIFIED.json").read_text())
            if manifest["identity"] != identity.key or not manifest["files"]:
                raise ValueError("rescue identity or manifest missing")
            for name, digest in manifest["files"].items():
                artifact = rescue_dir / name
                _assert_within(artifact, rescue_dir, "rescue artifact")
                if artifact.is_symlink() or hashlib.sha256(artifact.read_bytes()).hexdigest() != digest:
                    raise ValueError("rescue hash mismatch")
            paths = self.paths_for(identity)
            current = self.snapshot(identity).as_dict() if paths.src.is_dir() else None
            if current != manifest["snapshot"]:
                raise ValueError("workspace changed after rescue")
            repo = self.repo_path(identity.project_id)
            if self._rev_parse(repo, f"refs/heads/{identity.branch}") != manifest["branch_head"]:
                raise ValueError("branch changed after rescue")
            if (rescue_dir / "commits.bundle").exists():
                self._git(["bundle", "verify", str(rescue_dir / "commits.bundle")], cwd=repo)
                self._git(["bundle", "unbundle", str(rescue_dir / "commits.bundle")], cwd=repo)
        except (OSError, ValueError, KeyError) as exc:
            raise WorkspaceUnsafeError("rescue verification failed; workspace preserved") from exc

    def purge(self, identity: WorkspaceIdentity, *, force: bool = False) -> bool:
        """Delete every trace of a workspace. Requires ``force``.

        Deletion is done entry by entry with symlinks *unlinked*, never
        followed, and the target must resolve inside one of this manager's
        roots.
        """
        if not force:
            raise WorkspaceUnsafeError("purge requires force=True")
        paths = self.paths_for(identity)
        repo = self.repo_path(identity.project_id)

        if self._worktree_registered(repo, paths.src):
            self._git(["worktree", "remove", "--force", str(paths.src)], cwd=repo)
        self._git(["worktree", "prune"], cwd=repo)
        self._delete_branch(repo, identity.branch)

        removed = False
        if paths.root.exists():
            if paths.root.is_symlink():
                raise WorkspaceUnsafeError(f"{paths.root} is a symlink; refusing to delete")
            _assert_within(paths.root, self.workspace_root, "workspace root")
            _safe_rmtree(paths.root)
            removed = True

        # Only the archived copies that belong to *this* identity. Deleting the
        # whole project directory would take other MRs' archives with it.
        project_archive = self.archive_root / str(identity.project_id)
        if project_archive.is_dir():
            prefix = identity.directory + "."
            for entry in sorted(project_archive.iterdir()):
                if not entry.name.startswith(prefix):
                    continue
                _assert_within(entry, self.archive_root, "archive root")
                if entry.is_symlink():
                    raise WorkspaceUnsafeError(f"{entry} is a symlink; refusing to delete")
                _safe_rmtree(entry)
                removed = True
            try:
                project_archive.rmdir()
            except OSError:
                pass  # other MRs still have archives here

        self.store.upsert_workspace(
            key=identity.key, project_id=identity.project_id,
            noteable_type=identity.noteable_type, noteable_iid=identity.iid,
            path=None, state="purged",
        )
        return removed

    def list_workspaces(self, state: str | None = None) -> list[WorkspaceRecord]:
        return self.store.list_workspaces(state=state)

    # -- git plumbing -----------------------------------------------------

    def _default_branch(self, repo: Path) -> str:
        head = self._git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
                         cwd=repo, check=False)
        if head.returncode == 0 and head.stdout.strip():
            return head.stdout.strip().split("/", 1)[-1]
        for candidate in ("develop", "main", "master"):
            probe = self._git(["rev-parse", "--verify", f"refs/remotes/origin/{candidate}"],
                              cwd=repo, check=False)
            if probe.returncode == 0:
                return candidate
        return ""

    def _worktree_registered(self, repo: Path, src: Path) -> bool:
        listing = self._git(["worktree", "list", "--porcelain"], cwd=repo, check=False)
        if listing.returncode != 0:
            return False
        target = str(src)
        for line in listing.stdout.splitlines():
            if line.startswith("worktree ") and line[len("worktree "):] == target:
                return True
        return False

    def _branch_exists(self, repo: Path, branch: str) -> bool:
        probe = self._git(["rev-parse", "--verify", f"refs/heads/{branch}"],
                          cwd=repo, check=False)
        return probe.returncode == 0

    def _delete_branch(self, repo: Path, branch: str) -> None:
        if self._branch_exists(repo, branch):
            self._git(["branch", "-D", branch], cwd=repo, check=False)

    def _current_branch(self, src: Path) -> str:
        result = self._git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=src, check=False)
        return result.stdout.strip() if result.returncode == 0 else ""

    def _dirty(self, src: Path) -> tuple[bool, tuple[str, ...]]:
        result = self._git(["status", "--porcelain=v1", "-z", "--untracked-files=normal"],
                           cwd=src)
        entries = [entry for entry in result.stdout.split("\0") if entry]
        paths: list[str] = []
        index = 0
        while index < len(entries):
            entry = entries[index]
            if len(entry) > 3:
                paths.append(entry[3:])
            # A rename/copy entry is followed by the *old* path in its own
            # NUL-separated field; skip it so it is not reported as a change.
            if entry[:1] in ("R", "C"):
                index += 1
            index += 1
        return bool(entries), tuple(paths)

    def _recorded_base(self, identity: WorkspaceIdentity, repo: Path,
                       source_branch: str) -> str:
        record = self.store.get_workspace(identity.key)
        if record is not None and record.base_sha:
            return record.base_sha
        if not source_branch:
            return ""
        return self._rev_parse(repo, f"refs/remotes/origin/{source_branch}")

    def _object_exists(self, repo: Path, rev: str) -> bool:
        probe = self._git(["cat-file", "-e", rev], cwd=repo, check=False)
        return probe.returncode == 0

    def _is_ancestor(self, repo: Path, ancestor: str, descendant: str) -> bool:
        probe = self._git(["merge-base", "--is-ancestor", ancestor, descendant],
                          cwd=repo, check=False)
        return probe.returncode == 0

    def _untracked_files(self, src: Path) -> tuple[str, ...]:
        """Files git does not track yet, repo-relative.

        ``--exclude-standard`` honours ``.gitignore`` so build output never
        bloats the snapshot.
        """
        result = self._git(["ls-files", "--others", "--exclude-standard", "-z"], cwd=src)
        return tuple(name for name in result.stdout.split("\0") if name)

    def _size(self, src: Path, relative: str) -> int | None:
        try:
            if (src / relative).is_symlink() or not (src / relative).is_file():
                return None
            return (src / relative).stat().st_size
        except OSError:
            return None

    def _content_digests(self, src: Path, names: Sequence[str]) -> dict[str, str]:
        """Blob hashes for untracked files, in one git invocation.

        ``git hash-object`` without ``-w`` computes the object id **without**
        writing anything into the repository, which is exactly what a read-only
        identity check needs. It also handles binary content natively.
        """
        if not names:
            return {}
        # stdin-paths cannot represent these names unambiguously. Keep them in
        # the listing and mark the snapshot incomplete instead of skipping them.
        if any("\n" in name or "\r" in name or name.startswith('"') for name in names):
            return {}
        result = self._git(["hash-object", "--stdin-paths"], cwd=src, check=False,
                           stdin_text="\n".join(names) + "\n")
        if result.returncode != 0:
            return {}
        digests = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if len(digests) != len(names):
            return {}
        return dict(zip(names, digests))

    # -- bookkeeping ------------------------------------------------------

    def _write_meta(self, paths: WorkspacePaths, identity: WorkspaceIdentity,
                    record: WorkspaceRecord, *, created_at: str | None = None) -> None:
        """A human-readable copy so a workspace is understandable without SQLite."""
        payload = {
            "identity": identity.key,
            "project_id": identity.project_id,
            "noteable_type": identity.noteable_type,
            "iid": identity.iid,
            "branch": record.branch,
            "source_branch": record.source_branch,
            "base_sha": record.base_sha,
            "head_sha": record.commit_sha,
            "path": record.path,
            "created_at": created_at or record.created_at or "",
            "updated_at": record.updated_at or "",
        }
        paths.root.mkdir(parents=True, exist_ok=True)
        tmp = paths.meta.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(tmp, paths.meta)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _checked_root(root: str | Path, name: str) -> Path:
    """Roots must be absolute, deep enough, and not a symlink themselves."""
    path = Path(root)
    if not path.is_absolute():
        raise WorkspaceUnsafeError(f"{name} must be absolute, got {path}")
    path = path.resolve()
    if len(path.parts) - 1 < _MIN_ROOT_DEPTH:
        raise WorkspaceUnsafeError(f"{name} is too shallow to be a safe root: {path}")
    return path


def _reject_control_state_root(root: Path, name: str) -> None:
    """Workspaces must not live inside the control service's state root.

    The tempting shortcut when the execution identity cannot read
    ``/srv/real-agent`` is to widen its permissions. That collapses the
    separation between "service state" (SQLite, sessions, logs) and "user code",
    so the code that runs the model would sit next to the database it feeds.
    Root the workspaces somewhere else instead — S4.3 owns any cross-account
    hand-off.
    """
    control = Path(CONTROL_STATE_ROOT)
    try:
        resolved_control = control.resolve()
    except OSError:  # pragma: no cover - the path does not exist on dev machines
        resolved_control = control
    if root == resolved_control or resolved_control in root.parents:
        raise WorkspaceUnsafeError(
            f"{name} may not live inside {CONTROL_STATE_ROOT}; workspaces belong to the "
            "execution identity, not to the control service's private state")


def _assert_within(path: Path, root: Path, what: str) -> None:
    """Reject anything that resolves outside ``root`` (symlinks included)."""
    resolved_root = Path(root).resolve()
    resolved = Path(path).resolve()
    if resolved == resolved_root:
        raise WorkspaceUnsafeError(f"{what} may not be the root itself: {resolved}")
    try:
        resolved.relative_to(resolved_root)
    except ValueError as exc:
        raise WorkspaceUnsafeError(
            f"{what} escapes its root: {path} -> {resolved} (root {resolved_root})") from exc


def _guard_symlinks(paths: WorkspacePaths) -> None:
    """A workspace root or its ``src`` must never be a symlink.

    A symlinked workspace would let any code that writes through it reach a
    directory outside the root while every path check still passes.
    """
    for name, candidate in (("workspace", paths.root), ("src", paths.src),
                            ("project dir", paths.root.parent)):
        if candidate.is_symlink():
            raise WorkspaceUnsafeError(f"{name} path is a symlink: {candidate}")


def _reject_credentials(url: str) -> None:
    """Refuse a URL that embeds a password.

    ``git clone <url>`` writes the URL verbatim into ``.git/config``. The audit
    found exactly that pattern in the Runner checkouts (a ``glcbt-`` job token
    sitting in ``origin``), so the object cache must never be initialised from
    a credential-bearing URL. Credentials belong in a helper the service account
    owns, not in a string that ends up on disk.
    """
    if "://" not in url:
        return
    authority = url.split("://", 1)[1].split("/", 1)[0]
    if "@" not in authority:
        return
    userinfo = authority.rsplit("@", 1)[0]
    if "" == userinfo or ":" not in userinfo:
        return
    _, password = userinfo.split(":", 1)
    if password:
        raise WorkspaceUnsafeError(
            "remote URL contains an embedded credential; use a git credential "
            "helper instead so the secret never reaches .git/config")


def _safe_rmtree(path: Path) -> None:
    """Remove a tree without ever following a symlink."""
    shutil.rmtree(path, onerror=_raise_on_error)


def _raise_on_error(func, target, exc_info):  # pragma: no cover - defensive
    raise WorkspaceUnsafeError(f"failed to remove {target}: {exc_info[1]}")


def _redact_url(url: str) -> str:
    """Keep credentials out of logs even if a caller passes them in the URL."""
    if "@" not in url or "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    _, host = rest.rsplit("@", 1)
    return f"{scheme}://<redacted>@{host}"
