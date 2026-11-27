#!/usr/bin/env python3
"""Publish selected file updates from a verified REAL Agent task to a Draft MR."""

import argparse
import base64
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import tarfile
from urllib.parse import quote

if __package__:
    from .onboard_projects import Config, GitLab, control_environment
else:
    from onboard_projects import Config, GitLab, control_environment

from real_agent.gitlab import GitLabClient, GitLabError
from real_agent.workspace import MergeRequestBaseline, WorkspaceIdentity


def approved_paths(paths):
    unique = sorted(set(paths))
    for path in unique:
        relative = PurePosixPath(path)
        if (relative.is_absolute() or path != relative.as_posix() or not relative.parts
                or any(p in {"..", ".git"} for p in relative.parts) or "\n" in path or "\0" in path):
            raise ValueError("supply exact repository-relative file paths")
    if not unique:
        raise ValueError("at least one approved file is required")
    return unique


def task_evidence(cfg, project, iid, note, paths):
    uri = Path(cfg.db_path).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        record = db.execute("""SELECT project_path, author_id, discussion_id, reply_note_id FROM tasks
                                WHERE note_id=? AND project_id=? AND noteable_iid=?
                                AND noteable_type='MergeRequest' AND mode='live' AND state='replied'""",
                            (note, project, iid)).fetchone()
    if not record or type(record[3]) is not int or not cfg.project_allowed(record[0], project):
        raise ValueError("a confirmed live reply in the configured project is required")
    directory = Path(cfg.task_root) / "jobs" / f"note-{note}"
    state = json.loads((directory / "state.json").read_bytes())
    meta = state["result"]["metadata"]
    baseline = MergeRequestBaseline(**state["request"]["baseline"])
    identity = WorkspaceIdentity(project, "MergeRequest", iid)
    request = state["request"]["task"]
    if (state["status"] != "completed" or state.get("evidence_source") != "worker"
            or state["result"]["status"] != "succeeded" or not meta.get("evidence_verified")
            or not meta.get("workspace_verified") or request["note_id"] != note
            or request["project_id"] != project or request["noteable_iid"] != iid
            or (baseline.project_id, baseline.iid, baseline.source_project_id) != (project, iid, project)):
        raise ValueError("require successful verified Worker evidence for a same-project MR")
    encoded = (directory / "evidence.json").read_bytes()
    binding = state["evidence"]
    if hashlib.sha256(encoded).hexdigest() != binding["manifest_sha256"]:
        raise ValueError("frozen manifest digest mismatch")
    manifest = json.loads(encoded)
    if (manifest["workspace"] != identity.key or manifest["note"] != directory.name
            or manifest["snapshot"] != state["snapshot"] or not manifest["snapshot"]["complete"]
            or manifest["snapshot"]["head_sha"] != baseline.head_sha):
        raise ValueError("frozen evidence does not match the task and base commit")
    table = {item["path"]: item for item in manifest["files"]}
    updates = {}
    with (directory / "source.tar").open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != binding["source_sha256"]:
            raise ValueError("frozen source digest mismatch")
        stream.seek(0)
        with tarfile.open(fileobj=stream, mode="r:") as archive:
            for path in paths:
                member = archive.getmember(path)
                row = table[path]
                if not member.isfile() or member.size != row["size"] or member.mode != row["mode"]:
                    raise ValueError(f"unverified file metadata: {path}")
                with archive.extractfile(member) as content:
                    raw = content.read()
                if hashlib.sha256(raw).hexdigest() != row["sha256"]:
                    raise ValueError(f"unverified file content: {path}")
                updates[path] = (raw, bool(member.mode & 0o111))
    return baseline, record[1], record[3], updates


def draft(api, baseline, note, reply_note, updates, *, apply=False):
    project, iid, base = baseline.project_id, baseline.iid, baseline.head_sha
    route = f"/projects/{project}"
    origin = api.request(f"{route}/merge_requests/{iid}")
    target = baseline.source_branch
    if (origin["state"] != "opened" or origin["iid"] != iid or origin["source_branch"] != target
            or origin["source_project_id"] != project or origin["target_project_id"] != project
            or origin["sha"] != base):
        raise ValueError("the originating MR moved or is no longer open")
    target_ref = api.request(f"{route}/repository/branches/{quote(target, safe='')}")
    if target_ref["commit"]["id"] != base:
        raise ValueError("the originating source branch moved")
    actions = []
    for path, (data, executable) in sorted(updates.items()):
        endpoint = f"{route}/repository/files/{quote(path, safe='')}"
        previous = api.request(endpoint, query={"ref": base})
        if previous["execute_filemode"] != executable:
            raise ValueError(f"publishing file mode changes is unsupported: {path}")
        if base64.b64decode(previous["content"]) != data:
            actions.append({"action": "update", "file_path": path, "encoding": "base64",
                            "content": base64.b64encode(data).decode()})
    if not actions:
        raise ValueError("the approved files have no changes")
    branch = f"real-agent/note-{note}"
    title = f"Draft: REAL Agent changes for !{iid}"
    marker = f"REAL-Agent-Note: {note}"
    message = f"Apply REAL Agent changes for !{iid}\n\n{marker}"
    report = {"project": project, "from_mr": iid, "base": base, "branch": branch, "target": target,
              "paths": [action["file_path"] for action in actions]}
    if not apply:
        return report

    branch_route = f"{route}/repository/branches/{quote(branch, safe='')}"
    published = api.request(branch_route, missing=True)
    if published is None:
        api.request(f"{route}/repository/commits", method="POST", data={
            "branch": branch, "start_sha": base, "force": False, "commit_message": message, "actions": actions})
        published = api.request(branch_route)
    commit = published["commit"]
    sha = commit["id"]
    if commit["parent_ids"] != [base] or commit["message"].rstrip() != message:
        raise ValueError("the publication branch contains unrelated history")
    diff = api.request(f"{route}/repository/commits/{sha}/diff")
    if {(change["old_path"], change["new_path"]) for change in diff} != {(p, p) for p in report["paths"]}:
        raise ValueError("the publication commit contains unapproved paths")
    for action in actions:
        path = action["file_path"]
        observed = api.request(f"{route}/repository/files/{quote(path, safe='')}", query={"ref": sha})
        if base64.b64decode(observed["content"]) != updates[path][0] or observed["execute_filemode"] != updates[path][1]:
            raise ValueError(f"publication file readback differs: {path}")

    endpoint = f"{route}/merge_requests"
    matching = api.request(endpoint, query={"source_branch": branch, "target_branch": target, "scope": "all"})
    origin_link = f"{origin['web_url']}#note_{reply_note}"
    if not matching:
        opened = api.request(endpoint, method="POST", data={"source_branch": branch, "target_branch": target,
            "title": title, "description": f"Changes from [{marker}]({origin_link}).\n\nReviewer approval required."})
        matching = [api.request(f"{endpoint}/{opened['iid']}")]
    if len(matching) != 1:
        raise ValueError("duplicate publication merge requests")
    mr = matching[0]
    if (mr["source_project_id"] != project or mr["target_project_id"] != project
            or mr["source_branch"] != branch or mr["target_branch"] != target or mr["sha"] != sha
            or not mr["draft"] or marker not in mr["description"] or origin_link not in mr["description"]):
        raise ValueError("Draft MR readback disagrees with the approved publication")
    return {**report, "commit": sha, "draft_mr": mr["web_url"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=int)
    parser.add_argument("mr", type=int)
    parser.add_argument("note", type=int)
    parser.add_argument("paths", nargs="+")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if os.geteuid() != 0 or min(args.project, args.mr, args.note) <= 0:
        parser.error("root and positive project, MR, and note IDs required")
    try:
        cfg = Config.from_env(control_environment())
        api = GitLab(cfg.gitlab_base_url, cfg.gitlab_token, timeout=cfg.http_timeout)
        baseline, author, reply, updates = task_evidence(cfg, args.project, args.mr, args.note,
                                                       approved_paths(args.paths))
        if not GitLabClient(cfg.gitlab_base_url, cfg.gitlab_token, timeout=cfg.http_timeout).project_member_has_role(args.project, author):
            raise ValueError("the task author no longer has project Developer access")
        with (Path(cfg.worker_config).parent / ".publish.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            print(json.dumps(draft(api, baseline, args.note, reply, updates, apply=args.apply), ensure_ascii=False))
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, sqlite3.Error, tarfile.TarError) as exc:
        text = str(exc) if isinstance(exc, (ValueError, GitLabError)) else type(exc).__name__
        parser.exit(1, f"Publication stopped: {text}\n")


if __name__ == "__main__":
    main()
