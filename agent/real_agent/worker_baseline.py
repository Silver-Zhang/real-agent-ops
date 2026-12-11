"""Verified MR objects and seed handoff for the Worker path."""
from dataclasses import dataclass
import errno
import fcntl
import json
import os
import re
import shutil
import stat
import time
from pathlib import Path

from .storage import available_storage
from .workspace import GitRepositoryCache, MergeRequestBaseline, WorkspaceBaselineError, WorkspaceGitError


class ReviewObjectPreparationError(ValueError):
    """Preparation failed before launch and the task-scoped handoff was removed."""


class ReviewObjectStorageError(ReviewObjectPreparationError):
    """Insufficient space before a review starts; this note owns no outstanding handoff."""


def review_object_path(control, lease):
    if not re.fullmatch(r"note-[1-9][0-9]*", lease):
        raise ValueError("invalid review task identity")
    return control / ("review-objects-" + lease)


def retire_review_objects(control, lease):
    target = review_object_path(control, lease)
    try:
        info = target.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("unsafe transient review object directory")
    shutil.rmtree(target)


@dataclass(frozen=True)
class WorkerBaseline:
    cache: GitRepositoryCache
    repo: Path
    mr: MergeRequestBaseline

    @classmethod
    def prepare(cls, cache, identity, mr, remote_url, *, review_mr_ref=False):
        if ((mr.project_id, mr.iid) != (identity.project_id, identity.iid)
                or identity.noteable_type == "Issue" and (mr.source_project_id != identity.project_id or mr.use_target_mr_ref or review_mr_ref)):
            raise WorkspaceBaselineError("baseline belongs to another workspace")
        target_ref = mr.use_target_mr_ref or review_mr_ref
        if mr.source_project_id != identity.project_id and not target_ref:
            remote_url = mr.source_remote
        repo = cache.repo_path(identity.project_id if target_ref else mr.source_project_id)
        if repo.is_symlink() or any(c in str(repo) for c in "\r\n"):
            raise WorkspaceBaselineError("invalid bare object cache")
        repo.parent.mkdir(parents=True, exist_ok=True)
        with repo.with_suffix(".lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            cls._fetch_confirmed(cache, repo, mr, remote_url, target_ref)
        return cls(cache, repo, mr)

    @staticmethod
    def _fetch_confirmed(cache, repo, mr, remote_url, target_ref):
        # Only the Control resolver can supply the exact, approved fork URL.
        credential_remote = None if target_ref else mr.source_remote or None
        cache._ensure_repo(repo, remote_url, credential_remote=credential_remote, empty=target_ref)
        if cache._rev_parse(repo, "--is-bare-repository") != "true":
            raise WorkspaceBaselineError("invalid bare object cache")
        origin = cache._git(["config", "--local", "--get-all", "remote.origin.url"], cwd=repo)
        if origin.stdout.splitlines() != [remote_url]:
            raise WorkspaceBaselineError("bare object cache origin disagrees with project mapping")
        if target_ref:
            ref = f"refs/real-agent/mr-heads/{mr.iid}"
            cache._git(["fetch", "--no-tags", "--no-recurse-submodules", "origin",
                        f"+refs/merge-requests/{mr.iid}/head:{ref}"], cwd=repo)
        else:
            cache._fetch(repo, credential_remote=credential_remote)
            ref = f"refs/remotes/origin/{mr.source_branch}"
        tip = cache._rev_parse(repo, "--verify", ref)
        kind = cache._git(["--no-replace-objects", "cat-file", "-t", mr.head_sha],
                          cwd=repo, check=False)
        if tip != mr.head_sha or kind.returncode or kind.stdout.strip() != "commit":
            raise WorkspaceBaselineError("fetched ref disagrees with the confirmed MR baseline")
        if mr.base_sha and cache._git(["--no-replace-objects", "merge-base", "--is-ancestor",
                                      mr.base_sha, mr.head_sha], cwd=repo, check=False).returncode:
            raise WorkspaceBaselineError("confirmed MR diff base is not a source ancestor")
        # A force-push or branch deletion must not make a recorded baseline
        # unreachable to normal Git maintenance.
        cache._git(["update-ref", "--no-deref", "refs/real-agent/baselines/" + mr.head_sha, mr.head_sha], cwd=repo)

    def publish_review_objects(self, control, lease, *, deadline=None):
        """Pack only the two reviewed commits and their tree contents on the Control volume."""
        target = review_object_path(control, lease)
        refs = {key: getattr(self.mr, key) for key in ("base_sha", "start_sha", "head_sha")}
        commits = list(dict.fromkeys(value for value in (self.mr.base_sha, self.mr.head_sha) if value))
        trees = [sha + "^{tree}" for sha in commits]
        def git(command, *, input_text=None):
            timeout = self.cache.git_timeout
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0:
                    raise TimeoutError("review preparation deadline exceeded")
            return self.cache._git(["--no-replace-objects", *command], cwd=self.repo,
                                   stdin_text=input_text, timeout=timeout).stdout

        created = False
        try:
            # Starting at explicit trees visits their subtrees and blobs, never the
            # commit ancestry. Gitlinks identify foreign commits outside this package.
            estimate = git(["rev-list", "--disk-usage", "--objects", *trees])
            if int(estimate) >= available_storage(control):
                raise ReviewObjectStorageError("insufficient storage for review objects")
            objects = git(["rev-list", "--objects", "--no-object-names", *trees])
            target.mkdir(mode=0o2700)
            created = True
            # Git creates temporary packs in its object database, then renames
            # them. Place that database on the channel's mount and inherit its
            # Worker group. The source cache stays a private, read-only input.
            staging = target / "staging.git"
            object_format = git(["rev-parse", "--show-object-format"]).strip()
            git(["init", "--bare", "--template=", f"--object-format={object_format}", str(staging)])
            (staging / "objects/info/alternates").write_text(str(self.repo / "objects") + "\n")
            pack = target / "pack"
            pack.mkdir(mode=0o2750)
            # Without --revs, pack-objects takes this exact set of object IDs.
            digest = git([f"--git-dir={staging}", "-c", "pack.threads=1", "-c", "pack.writeReverseIndex=false",
                          "pack-objects", "--non-empty", str(pack / "pack")],
                         input_text="\n".join(commits) + "\n" + objects).strip()
            shutil.rmtree(staging)
            if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", digest):
                raise ValueError("invalid review object pack")
            for ext in ("idx", "pack"):
                (pack / f"pack-{digest}.{ext}").chmod(0o440)
            (target / "refs.json").write_text(json.dumps(refs), encoding="ascii")
            (target / "refs.json").chmod(0o440)
            if not available_storage(control):
                raise ReviewObjectStorageError("review pack exhausted reserved space")
            pack.chmod(0o2750)
            target.chmod(0o2750)
        except BaseException as exc:
            if created:
                retire_review_objects(control, lease)
            try:
                target.lstat()
            except FileNotFoundError:
                pass
            else:
                # A stale directory or incomplete removal cannot be admitted again.
                raise RuntimeError("review object cleanup is unconfirmed") from exc
            if isinstance(exc, ReviewObjectStorageError):
                raise
            if ((isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT))
                    or (isinstance(exc, WorkspaceGitError) and any(message in exc.stderr.lower()
                        for message in ("no space left on device", "disk quota exceeded")))):
                raise ReviewObjectStorageError("insufficient storage for review objects") from exc
            if isinstance(exc, Exception):
                raise ReviewObjectPreparationError("could not prepare the confirmed review objects") from exc
            raise

    def seed_bundle(self, directory):
        """Advertise the exact commit as HEAD from a disposable bare repository."""
        staging = directory / "seed.git"
        object_format = self.cache._rev_parse(self.repo, "--show-object-format")
        self.cache._git(["init", "--bare", "--template=", f"--object-format={object_format}",
                         str(staging)], cwd=directory)
        alternates = staging / "objects/info/alternates"
        alternates.parent.mkdir(exist_ok=True)
        alternates.write_text(str(self.repo / "objects") + "\n")
        head = self.mr.head_sha
        self.cache._git(["--no-replace-objects", "update-ref", "--no-deref", "HEAD", head], cwd=staging)
        bundle = directory / "seed.bundle"
        # pack-objects otherwise sizes its thread pool from the host CPU count.
        self.cache._git(["--no-replace-objects", "-c", "pack.threads=1",
                         "bundle", "create", str(bundle), "HEAD"], cwd=staging)
        advertised = self.cache._git(["bundle", "list-heads", str(bundle)], cwd=staging)
        if advertised.stdout.splitlines() != [f"{head} HEAD"]:
            raise WorkspaceBaselineError("seed failed to advertise the confirmed MR commit")
        return bundle
