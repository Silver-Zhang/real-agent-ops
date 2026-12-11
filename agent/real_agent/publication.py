"""Publish a verified Worker patch using a pinned Git lease."""
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from .gitlab import GitLabError
from .handoff import source_name
from .local_runtime import _write_json


class PublicationRefused(ValueError):
    """A reason safe to include in a GitLab reply."""


@dataclass(frozen=True)
class Publication:
    message: str
    files: tuple[str, ...]
    title: str | None
    description: str

    @classmethod
    def parse(cls, *, mode, message, files, title=None, description=""):
        if mode not in ("source", "draft"):
            raise PublicationRefused("choose source branch publication or a Draft MR")
        if not isinstance(message, str) or not message.strip() or "\0" in message:
            raise PublicationRefused("provide a commit message")
        if not isinstance(files, list) or not files:
            raise PublicationRefused("select the changed repository files")
        try:
            paths = tuple(sorted({source_name(path) for path in files}))
        except (TypeError, ValueError):
            raise PublicationRefused("invalid repository file path") from None
        if mode == "draft":
            if not isinstance(title, str) or not title.strip() or "\n" in title or "\r" in title:
                raise PublicationRefused("provide a one-line Draft MR title")
            if not isinstance(description, str):
                raise PublicationRefused("provide a Draft MR description")
        elif title is not None or description != "":
            raise PublicationRefused("Draft MR fields require Draft publication mode")
        return cls(message, paths, title, description)


def confirms_publication(body, bot_username):
    """Recognize an unambiguous standalone approval, never a quoted instruction."""
    body = re.sub(r"(?<![\w@])@" + re.escape(bot_username) + r"(?![\w.-])", "", body,
                  flags=re.IGNORECASE)
    body = body.strip()
    if "\n" in body:
        return False
    text = re.sub(r"\s+", " ", body.strip(" \t,，:：.!。！")).casefold()
    return bool(re.fullmatch(
        r"(?:我)?(?:同意|确认|批准)[，, ]*(?:请)?(?:发布|提交|推送)(?:这(?:些|份|次)(?:改动|修改|提案|文件))?"
        r"|可以[，, ]*(?:直接)?(?:发布|提交|推送)"
        r"|(?:i )?(?:approve|confirm) (?:this )?(?:publication|push)"
        r"|yes[, ]+(?:please )?(?:publish|push)(?: these changes)?",
        text))


def _api(client, path, data=None):
    headers = {"PRIVATE-TOKEN": client.token, "Content-Type": "application/json"}
    status, raw = client.metadata_request("GET" if data is None else "POST",
                                   client.base_url.rstrip("/") + "/api/v4" + path,
                                   headers, json.dumps(data).encode() if data is not None else b"",
                                   client.timeout)
    if not 200 <= status < 300:
        raise GitLabError("GitLab publication request failed", status=status)
    return json.loads(raw)


def _git_commit(source, directory, proposal, branch, note, patch_directory=None, *, destination=None):
    """Stage only selected, frozen bytes outside the Worker and shared index."""
    with tempfile.TemporaryDirectory(prefix="publish-", dir=directory) as temporary:
        area = Path(temporary)
        objects = area / "objects"
        (objects / "info").mkdir(parents=True)
        (objects / "info" / "alternates").write_text(str(source.repo / "objects") + "\n")
        env = os.environ.copy()
        for name in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                     "RA_CONFIRMED_SOURCE_REMOTE"):
            env.pop(name, None)
        env.update(GIT_OBJECT_DIRECTORY=str(objects), GIT_INDEX_FILE=str(area / "index"),
                   GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false",
                   GIT_CONFIG_NOSYSTEM="1", LC_ALL="C",
                   GIT_AUTHOR_NAME=source.cache.user_name, GIT_COMMITTER_NAME=source.cache.user_name,
                   GIT_AUTHOR_EMAIL=source.cache.user_email, GIT_COMMITTER_EMAIL=source.cache.user_email)

        def git(*args, stdin=None, input=None, check=True):
            process = subprocess.run(
                [source.cache.git, "--no-replace-objects", "-C", str(source.repo),
                 "-c", "core.hooksPath=/dev/null", "-c", "push.followTags=false",
                 "-c", "pack.threads=1", *args], env=env, stdin=stdin, input=input,
                capture_output=True, timeout=source.cache.git_timeout)
            if check and process.returncode:
                raise PublicationRefused("Git refused the selected changes or branch update")
            return process.stdout if check else process

        remote = "origin"
        if destination:
            remote = destination["remote"]
            env["RA_CONFIRMED_SOURCE_REMOTE"] = remote
        base = source.mr.head_sha
        if destination:
            # Reconstruct the exact same commit when a crash occurred before push.
            stamp = git("show", "-s", "--format=%cI", base).decode().strip()
            env.update(GIT_AUTHOR_DATE=stamp, GIT_COMMITTER_DATE=stamp)
        git("read-tree", base)
        includes = ["--include=" + re.sub(r"([\\*?\[\]])", r"\\\1", name) for name in proposal.files]
        with ((patch_directory or directory) / "changes.patch").open("rb") as patch:
            git("apply", "--cached", "--binary", "--whitespace=nowarn", *includes, "-", stdin=patch)
        changed = set(git("diff", "--cached", "--name-only", "--no-renames", "-z", base).split(b"\0")) - {b""}
        if changed != {os.fsencode(name) for name in proposal.files}:
            raise PublicationRefused("the selected files do not match the changes to publish")
        tree = git("write-tree").decode().strip()
        commit = git("commit-tree", tree, "-p", base, "-F", "-",
                     input=(proposal.message.rstrip() + "\n").encode()).decode().strip()
        ref = "refs/heads/" + branch
        git("check-ref-format", ref)
        source_ref = "refs/heads/" + source.mr.source_branch
        if source.mr.use_target_mr_ref:
            source_ref = f"refs/merge-requests/{source.mr.iid}/head"
        if git("ls-remote", "--refs", "origin", source_ref).decode().split() != [base, source_ref]:
            raise PublicationRefused("the source branch moved before publication")
        expected = destination["expected"] if destination else (base if ref == source_ref else "")
        if git("ls-remote", "--refs", remote, ref).decode().split() != ([expected, ref] if expected else []):
            raise PublicationRefused("the Draft MR branch already exists or has changed")
        # The generated commit has the verified head as its sole parent. The
        # lease also guards against a concurrent rewind or branch creation.
        _write_json(directory / "PUBLICATION-REVIEW.json", {"note": note, "project": source.mr.project_id, "mr": source.mr.iid,
                                                         "branch": branch, "expected": expected, "commit": commit,
                                                         **({key: destination[key] for key in ("issue", "hub", "fork")
                                                             if key in destination} if destination else {})})
        try:
            pushed = git("push", "--porcelain", "--no-follow-tags", "--no-recurse-submodules",
                         f"--force-with-lease={ref}:{expected}", remote, f"{commit}:{ref}", check=False)
        except (OSError, subprocess.SubprocessError):
            pass
        else:
            if b"\t[rejected] (stale info)" in pushed.stdout:
                (directory / "PUBLICATION-REVIEW.json").unlink()
                raise PublicationRefused("the source or publication branch moved during push")
        try:
            observed = git("ls-remote", "--refs", remote, ref).decode().split()
        except (PublicationRefused, OSError, subprocess.SubprocessError):
            if destination:
                raise GitLabError("fork push receipt pending") from None
            raise PublicationRefused("push result is unconfirmed; inspect the branch before retrying") from None
        if observed == [commit, ref]:
            return commit
        if observed == ([expected, ref] if expected else []):
            (directory / "PUBLICATION-REVIEW.json").unlink()
            raise PublicationRefused("GitLab refused the branch update")
        raise PublicationRefused("branch moved during the push; inspect before retrying")


def confirm_interrupted(cache, remote, intent, task, baseline):
    """Read the registered remote after a crash. Never replay a push or create an MR."""
    if (intent.get("note") != task["note_id"] or intent.get("project") != baseline.project_id
            or baseline.project_id != baseline.source_project_id or intent.get("mr") != baseline.iid
            or intent.get("branch") not in (baseline.source_branch, f"real-agent/note-{task['note_id']}")
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", intent.get("commit", ""))):
        return None
    repo = cache.repo_path(baseline.cache_project_id)
    ref = "refs/heads/" + intent["branch"]
    cache._git(["check-ref-format", ref], cwd=repo)
    if intent.get("expected") != (baseline.head_sha if intent["branch"] == baseline.source_branch else ""):
        return None
    with repo.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        observed = cache._git(["ls-remote", "--refs", remote, ref], cwd=repo).stdout.split()
        if len(observed) != 2 or observed[1] != ref:
            return None
        if observed[0] != intent["commit"]:
            cache._git(["fetch", "--no-tags", "--no-recurse-submodules", remote, ref], cwd=repo)
            if (cache._rev_parse(repo, "FETCH_HEAD") != observed[0] or
                    cache._git(["--no-replace-objects", "merge-base", "--is-ancestor", intent["commit"],
                                observed[0]], cwd=repo, check=False).returncode):
                return None
    return {"status": "published", "branch": intent["branch"], "commit": intent["commit"],
            "expected": intent["expected"]}


def publish(client, source, directory, task, mode, proposal, *, patch_directory=None):
    """Resolve the current MR and return only confirmed remote effects."""
    mr = source.mr
    if mr.source_project_id != mr.project_id:
        raise PublicationRefused("publication currently supports same-project MRs")
    if not client.project_member_has_role(mr.project_id, task["author_id"]):
        raise PublicationRefused("publishing requires current project Developer access")
    route = f"/projects/{mr.project_id}"
    current = _api(client, f"{route}/merge_requests/{mr.iid}")
    if (current.get("state") != "opened" or current.get("iid") != mr.iid
            or current.get("source_project_id") != mr.project_id or current.get("target_project_id") != mr.project_id
            or current.get("source_branch") != mr.source_branch or current.get("sha") != mr.head_sha):
        raise PublicationRefused("the MR was closed or its source branch changed")
    note = task["note_id"]
    branch = mr.source_branch if mode == "source" else f"real-agent/note-{note}"
    if mode == "draft" and branch == mr.source_branch:
        raise PublicationRefused("the draft publication branch is already the source branch")
    commit = _git_commit(source, directory, proposal, branch, note, patch_directory)
    result = {"status": "published", "branch": branch, "commit": commit}
    if mode == "draft":
        try:
            created = _api(client, f"{route}/merge_requests", {
                "title": "Draft: " + proposal.title, "description": proposal.description,
                "source_branch": branch, "target_branch": mr.source_branch})
            if (created.get("source_branch") != branch or created.get("target_branch") != mr.source_branch
                    or created.get("source_project_id") != mr.project_id
                    or created.get("target_project_id") != mr.project_id or not created.get("draft")
                    or type(created.get("iid")) is not int or created["iid"] <= 0):
                raise ValueError("Draft MR response unconfirmed")
        except (GitLabError, OSError, ValueError, KeyError):
            return {**result, "status": "partial", "reason": "branch pushed; Draft MR creation unconfirmed"}
        result["draft_mr"] = current["web_url"].rsplit("/", 1)[0] + "/" + str(created["iid"])
    return result
