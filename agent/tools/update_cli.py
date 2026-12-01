#!/usr/bin/env python3
"""Propose verified CLI lock updates from the protected scheduled pipeline."""

import argparse
import base64
import json
import os
from pathlib import Path
import re
import sys
from tarfile import TarError
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, build_opener

if __package__:
    from .cli_assets import NoRedirect, discover_lock
else:
    from cli_assets import NoRedirect, discover_lock


ROOT = Path(__file__).resolve().parents[2]
LOCKS = {
    "opencode": ("OpenCode", "agent/real_agent/opencode.lock.json"),
    "claude": ("Claude Code", "agent/real_agent/claude.lock.json"),
}


class GitLab:
    def __init__(self, api, project, token):
        parts = urlsplit(api)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                or parts.query or parts.fragment or not api.endswith("/api/v4")
                or not re.fullmatch(r"[1-9][0-9]*", project)):
            raise ValueError("invalid GitLab project API address")
        if not token or any(char.isspace() for char in token):
            raise ValueError("configure RA_CLI_UPDATE_TOKEN for the cli-updates environment")
        self.project = f"{api}/projects/{project}"
        self.token = token
        self.http = build_opener(NoRedirect())  # Keep the credential on the configured GitLab origin.

    def request(self, action, path, data=None, *, missing=False):
        headers = {"PRIVATE-TOKEN": self.token}
        payload = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(data).encode("utf-8")
        request = Request(self.project + path, data=payload, headers=headers, method=action)
        try:
            with self.http.open(request, timeout=30) as response:
                return json.load(response)
        except HTTPError as exc:
            if missing and exc.code == 404:
                return None
            raise ValueError(f"GitLab {action} {path.split('?')[0]} returned HTTP {exc.code}") from None


def scheduled_project(env):
    branch = env.get("CI_DEFAULT_BRANCH", "")
    commit = env.get("CI_COMMIT_SHA", "")
    if (env.get("CI_PIPELINE_SOURCE") != "schedule" or env.get("CI_COMMIT_REF_PROTECTED") != "true"
            or not branch or env.get("CI_COMMIT_BRANCH") != branch or not re.fullmatch(r"[0-9a-f]{40}", commit)):
        raise ValueError("CLI proposals require a schedule on the protected default branch")
    gitlab = GitLab(env["CI_API_V4_URL"], env["CI_PROJECT_ID"], env.get("RA_CLI_UPDATE_TOKEN", ""))
    tip = gitlab.request("GET", "/repository/branches/" + quote(branch, safe=""))
    if tip["commit"]["id"] != commit:
        raise ValueError("default branch moved after the schedule was queued")
    return gitlab, branch, commit


def propose(gitlab, target, base, tool, name, path, lock):
    version = lock["version"]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("invalid stable CLI update version")
    branch = f"automation/cli/{tool}-{version}"
    title = f"Update {name} to {version}"
    listing = "/merge_requests?" + urlencode({"state": "all", "source_branch": branch, "target_branch": target})
    if existing := gitlab.request("GET", listing):
        return existing[0]

    content = json.dumps(lock, indent=2, ensure_ascii=False) + "\n"
    file_api = "/repository/files/" + quote(path, safe="") + "?" + urlencode({"ref": branch})
    if file := gitlab.request("GET", file_api, missing=True):
        # Recover when the commit succeeded but the job stopped before opening the MR.
        if json.loads(base64.b64decode(file["content"], validate=True)) != lock:
            raise ValueError(f"existing upgrade branch {branch} has a different lock")
    else:
        gitlab.request("POST", "/repository/commits", {
            "branch": branch,
            "start_sha": base,
            "commit_message": title,
            "actions": [{"action": "update", "file_path": path, "content": content}],
        })
    return gitlab.request("POST", "/merge_requests", {
        "source_branch": branch,
        "target_branch": target,
        "title": title,
        "description": (
            f"{name} `{version}` was discovered on its official npm release channel. "
            "The native package integrity and executable SHA-256 were verified.\n\n"
            "Review the lock change and the MR's native tests and deployment rehearsal."
        ),
        "remove_source_branch": True,
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="check releases without using the GitLab API")
    parser.add_argument("--cache", type=Path, default=Path.home() / ".cache/real-agent-cli")
    args = parser.parse_args()
    if not args.dry_run:
        gitlab, target, base = scheduled_project(os.environ)
    errors = []
    for tool, (name, path) in LOCKS.items():
        try:
            current = json.loads((ROOT / path).read_text(encoding="utf-8"))
            lock = discover_lock(tool, current, args.cache)
            if lock is None:
                print(f"{name}: keep {current['version']}", flush=True)
                continue
            print(f"{name}: {current['version']} -> {lock['version']}", flush=True)
            if not args.dry_run:
                mr = propose(gitlab, target, base, tool, name, path, lock)
                print(f"Upgrade MR !{mr['iid']} ({mr['state']})", flush=True)
        except (OSError, KeyError, TypeError, ValueError, TarError) as error:
            errors.append(f"{name}: {error}")
    if errors:
        raise ValueError("\n".join(errors))


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, TypeError, ValueError) as error:
        sys.exit(f"CLI update check failed: {error}")
