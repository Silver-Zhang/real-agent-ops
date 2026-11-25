"""Verified MR objects and seed handoff for the Worker path."""
from dataclasses import dataclass
import fcntl
from pathlib import Path

from .workspace import GitRepositoryCache, MergeRequestBaseline, WorkspaceBaselineError


@dataclass(frozen=True)
class WorkerBaseline:
    cache: GitRepositoryCache
    repo: Path
    mr: MergeRequestBaseline

    @classmethod
    def prepare(cls, cache, identity, mr, remote_url):
        if (identity.noteable_type != "MergeRequest"
                or (mr.project_id, mr.iid) != (identity.project_id, identity.iid)):
            raise WorkspaceBaselineError("baseline belongs to another workspace")
        if mr.source_project_id != identity.project_id and not mr.use_target_mr_ref:
            remote_url = mr.source_remote
        repo = cache.repo_path(mr.cache_project_id)
        if repo.is_symlink() or any(c in str(repo) for c in "\r\n"):
            raise WorkspaceBaselineError("invalid bare object cache")
        repo.parent.mkdir(parents=True, exist_ok=True)
        with repo.with_suffix(".lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            cls._fetch_confirmed(cache, repo, mr, remote_url)
        return cls(cache, repo, mr)

    @staticmethod
    def _fetch_confirmed(cache, repo, mr, remote_url):
        # Only the Control resolver can supply the exact, approved fork URL.
        credential_remote = mr.source_remote or None
        cache._ensure_repo(repo, remote_url, credential_remote=credential_remote, empty=mr.use_target_mr_ref)
        if cache._rev_parse(repo, "--is-bare-repository") != "true":
            raise WorkspaceBaselineError("invalid bare object cache")
        origin = cache._git(["config", "--local", "--get-all", "remote.origin.url"], cwd=repo)
        if origin.stdout.splitlines() != [remote_url]:
            raise WorkspaceBaselineError("bare object cache origin disagrees with project mapping")
        if mr.use_target_mr_ref:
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
