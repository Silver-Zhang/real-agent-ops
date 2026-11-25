#!/usr/bin/env python3
"""Verify v1 archives offline. --apply coalesces identical source bytes under the Control owner lock."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tarfile
import tempfile

from real_agent import evidence
from real_agent.handoff import unpack_source
from real_agent.workspace import GitRepositoryCache, WorkspaceError, WorkspaceIdentity


def share(root, apply=False):
    root = Path(root).absolute()
    if (root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077
            or any(p.is_symlink() for p in (root, *root.parents))):
        raise ValueError("existing private Control task directory required")
    jobs = root / "jobs"
    if jobs.is_symlink() or not jobs.is_dir():
        raise ValueError("existing Control jobs directory required")
    cache = GitRepositoryCache(root / "repos")
    result = {"verified": 0, "linked": 0, "retained": 0, "unverified": []}
    with (root / "owner.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for job in sorted(jobs.glob("note-*")):
            if not re.fullmatch(r"note-[1-9][0-9]*", job.name) or job.is_symlink():
                raise ValueError("unexpected job directory")
            archive = job / "source.tar"
            try:
                state = json.loads((job / "state.json").read_text())
                binding = state.get("evidence")
                if (not binding or state["status"] != "completed" or state.get("artifact_error")
                        or any(job.glob("*REVIEW.json"))):
                    result["retained"] += 1
                    continue
                if not stat.S_ISREG(archive.lstat().st_mode):
                    raise ValueError("nonregular archive")
                task = state["request"]["task"]
                identity = WorkspaceIdentity(task["project_id"], task["noteable_type"], task["noteable_iid"])
                repo = cache.repo_path(task["project_id"])
                if repo.is_symlink() or cache._rev_parse(repo, "--is-bare-repository") != "true":
                    raise ValueError("unavailable historical bare cache")
                commits = {state["request"]["baseline"]["head_sha"], state["snapshot"]["head_sha"]}
                for oid in commits:
                    if (not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", oid) or
                            cache._git(["--no-replace-objects", "cat-file", "-t", oid], cwd=repo).stdout.strip() != "commit"):
                        raise ValueError("unavailable historical commit")
                profile = state.get("source_profile", "default")
                links = None
                if profile == "large-review":
                    if len(commits) != 1:
                        raise ValueError("historical MR baseline mismatch")
                    links = evidence.gitlinks_at(cache, repo, state["snapshot"]["head_sha"], source_profile=profile)
                manifest, _ = evidence.verify(job, binding, source_profile=profile, expected_gitlinks=links)
                if (manifest["workspace"] != identity.key or manifest["note"] != job.name
                        or job.name != "note-" + str(task["note_id"]) or manifest["snapshot"] != state["snapshot"]):
                    raise ValueError("archive scope mismatch")
                # Exercise the same bounded restoration used by the v1 writer.
                with archive.open("rb") as raw, tempfile.TemporaryDirectory() as restored:
                    unpack_source(raw, Path(restored), source_profile=profile, gitlinks=links)
                result["verified"] += 1
                if not apply:
                    continue
                for oid in commits:
                    cache._git(["update-ref", "--no-deref", "refs/real-agent/baselines/" + oid, oid], cwd=repo)
                with archive.open("rb") as raw:
                    shared = evidence._archive_object(jobs, raw)
                if shared.samefile(archive):
                    continue
                with tempfile.TemporaryDirectory(dir=job) as temp:
                    old, new = Path(temp) / "original", Path(temp) / "shared"
                    os.link(archive, old)
                    os.link(shared, new)
                    os.replace(new, archive)
                    try:
                        evidence.verify(job, binding, source_profile=profile, expected_gitlinks=links)
                        evidence.sync_directory(job)
                    except Exception:
                        os.replace(old, archive)
                        evidence.sync_directory(job)
                        raise
                result["linked"] += 1
            except (KeyError, ValueError, OSError, TypeError, tarfile.TarError, WorkspaceError):
                result["unverified"].append(job.name)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_root", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    result = share(args.task_root, args.apply)
    print(json.dumps(result, sort_keys=True))
    return int(bool(result["unverified"]))


if __name__ == "__main__":
    raise SystemExit(main())
