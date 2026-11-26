#!/usr/bin/env python3
"""Preview or apply REAL Agent enrollment for explicit GitLab project links."""

import argparse
from contextlib import closing, nullcontext
from copy import deepcopy
from dataclasses import dataclass
import fcntl
from getpass import getpass
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, unquote, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from real_agent.config import Config, ConfigError
from real_agent.control_worker import read_settings
from real_agent.gitlab import GitLabClient, GitLabError, urllib_transport
from real_agent.httpd import HEALTH_PATH
if __package__:
    from .deploy_agent import DeploymentError, SITE_PROFILE, read_site
else:
    from deploy_agent import DeploymentError, SITE_PROFILE, read_site


CONTROL = "real-agent-control.service"
DEVELOPER = 30


def project_path(link, gitlab):
    url, base = urlsplit(link), urlsplit(gitlab)
    path = unquote(url.path).strip("/").removesuffix(".git")
    if ((url.scheme, url.netloc.casefold()) != (base.scheme, base.netloc.casefold())
            or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", path)
            or {".", "..", "-"}.intersection(path.split("/"))):
        raise ValueError("provide a project link on the configured GitLab instance")
    return path


class GitLab:
    def __init__(self, base, token, transport=urllib_transport):
        self.base = base
        self.token = token
        self.transport = transport

    def request(self, route, *, method="GET", data=None, missing=False, query=None):
        url = self.base + "/api/v4" + route
        if query:
            url += "?" + urlencode(query)
        headers = {"PRIVATE-TOKEN": self.token, "Content-Type": "application/json"}
        status, body = self.transport(method, url, headers, json.dumps(data).encode() if data else b"", 10)
        if missing and status == 404:
            return None
        if status not in (200, 201, 204):
            raise ValueError(f"GitLab {method} {route} returned HTTP {status}")
        return json.loads(body) if body else True

    def hooks(self, project, callback):
        route = f"/projects/{project}/hooks"
        matches = []
        for page in range(1, 101):
            rows = self.request(route, query={"page": page, "per_page": 100})
            matches.extend(hook for hook in rows if hook["url"] == callback)
            if len(rows) < 100:
                break
        else:
            raise ValueError(f"project {project} hook pagination did not finish")
        if not matches:
            return None
        if (len(matches) != 1 or matches[0].get("note_events") is not True
                or matches[0].get("alert_status", "executable") != "executable"):
            raise ValueError(f"project {project} has duplicate or inactive Agent comment hooks")
        return matches[0]["id"]

    def has_developer(self, project, bot):
        return GitLabClient(self.base, self.token, transport=self.transport).project_member_has_role(
            project, bot, minimum=DEVELOPER)


@dataclass(frozen=True)
class Enrollment:
    project: int
    path: str
    category: str
    hook: int | None
    developer_needed: bool


def plan_projects(links, settings, operator, bot, callback, allowed_projects):
    candidate = deepcopy(settings)
    entries = candidate["projects"]
    plans = {}
    for link in links:
        requested = project_path(link, operator.base)
        project = operator.request("/projects/" + quote(requested, safe=""))
        project_id = project["id"]
        path = project["path_with_namespace"]
        namespace = project["namespace"]
        category = namespace["kind"]
        if (path.casefold() != requested.casefold() or namespace["full_path"] != path.rpartition("/")[0]
                or category not in {"user", "group"} or project["archived"]
                or project.get("merge_requests_access_level") == "disabled"):
            raise ValueError(f"project link is redirected, archived, or has no MR access: {requested}")
        if project_id in plans:
            continue
        key = str(project_id)
        if allowed_projects and key not in allowed_projects and path not in allowed_projects:
            raise ValueError(f"add {path} ({key}) to the existing RA_ALLOWED_PROJECTS before enrollment")
        remote = operator.base + "/" + path + ".git"
        if project["http_url_to_repo"] != remote:
            raise ValueError(f"unexpected clone URL for {path}")
        entry = entries.get(key)
        if entry is None:
            entry = entries[key] = {"path": path, "remote": remote, "allow_forks": True}
            if project.get("default_branch") and operator.request(
                    f"/projects/{key}/repository/files/.gitmodules", method="HEAD",
                    missing=True, query={"ref": project["default_branch"]}):
                entry["source_profile"] = "large-review"
        elif (entry["path"], entry["remote"]) != (path, remote):
            raise ValueError(f"registered project identity differs for {path} ({key})")
        entry["allow_developer_members"] = True
        entry.pop("merge_requests", None)
        hook = operator.hooks(project_id, callback)
        plans[project_id] = Enrollment(project_id, path, category, hook,
                                       not operator.has_developer(project_id, bot))
    return list(plans.values()), candidate


def prepare_project(plan, operator, reader, bot, callback, secret, prepare):
    project = plan.project
    if not operator.has_developer(project, bot):
        route = f"/projects/{project}/members"
        direct = operator.request(f"{route}/{bot}", missing=True)
        if direct is None:
            operator.request(route, method="POST", data={"user_id": bot, "access_level": DEVELOPER})
        elif direct["access_level"] < DEVELOPER:
            operator.request(f"{route}/{bot}", method="PUT", data={"access_level": DEVELOPER})
    if not operator.has_developer(project, bot):
        raise ValueError(f"{plan.path}: bot does not have an active Developer or higher role")
    reader.request(f"/projects/{project}/repository/branches", query={"per_page": 1})
    reader.request(f"/projects/{project}/members/all", query={"per_page": 1})
    prepare(project)
    hook = operator.hooks(project, callback)
    if hook is None:
        created = operator.request(f"/projects/{project}/hooks", method="POST", data={
            "url": callback, "token": secret, "note_events": True, "push_events": False,
        })["id"]
        hook = operator.hooks(project, callback)
        if hook != created:
            raise ValueError(f"{plan.path}: comment hook readback differed from creation")
    return hook


def service(*args):
    return subprocess.check_output(["systemctl", *args, CONTROL], text=True).strip()


def control_environment():
    pid = int(service("show", "-p", "MainPID", "--value"))
    proc = Path(f"/proc/{pid}")
    if pid <= 1 or proc.stat().st_uid != 997:
        raise ValueError("the expected REAL Agent Control process is not running")
    return dict(field.decode().split("=", 1) for field in (proc / "environ").read_bytes().split(b"\0")
                if b"=" in field)


def require_idle(database):
    uri = Path(database).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        active = conn.execute("""SELECT 1 FROM tasks WHERE state IN ('queued','running','sending')
                               OR (state='needs_review' AND send_target IS NOT NULL
                                   AND reply_note_id IS NULL) LIMIT 1""").fetchone()
    if active:
        raise ValueError("wait for active tasks and unconfirmed sends before reloading Control")


def wait_for_control(host, port):
    host = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    authority = f"[{host}]" if ":" in host else host
    health = f"http://{authority}:{port}{HEALTH_PATH}"
    for _ in range(15):
        try:
            status, body = urllib_transport("GET", health, {}, b"", 2)
            if status == 200 and json.loads(body).get("status") == "ok":
                return
        except GitLabError:
            pass
        time.sleep(1)
    raise ValueError("Control health check failed after configuration activation")


def write_settings(target, data, info):
    with target.open("xb") as stream:
        os.fchown(stream.fileno(), info.st_uid, info.st_gid)
        os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def activate(config, path, original, stage):
    require_idle(config.db_path)
    if path.read_bytes() != original:
        raise ValueError("worker.json changed after planning; preview again")
    backup = Path(tempfile.mkdtemp(prefix=".enrollment-backup-", dir=path.parent)) / path.name
    write_settings(backup, original, path.stat())
    print(f"Previous worker settings: {backup}", flush=True)
    replaced = False
    try:
        service("stop")
        require_idle(config.db_path)
        if path.read_bytes() != original:
            raise ValueError("worker.json changed during cutover")
        stage.replace(path)
        replaced = True
        service("start")
        wait_for_control(config.listen_host, config.listen_port)
    except BaseException:
        if replaced:
            require_idle(config.db_path)
            service("stop")
            write_settings(stage, original, backup.stat())
            stage.replace(path)
        service("start")
        wait_for_control(config.listen_host, config.listen_port)
        raise


def run(args):
    env = control_environment()
    config = Config.from_env(env)
    if config.executor_name != "worker" or config.dry_run or not config.gitlab_token:
        raise ValueError("a live Worker-based Control with a GitLab bot credential is required")
    callback = read_site(SITE_PROFILE)["webhook_url"]
    path = Path(config.worker_config)
    original = path.read_bytes()
    previous_settings = json.loads(original)
    token = getpass("GitLab project operator API token: ")
    if not token:
        raise ValueError("GitLab operator authentication is required")
    operator = GitLab(config.gitlab_base_url, token)
    reader = GitLab(config.gitlab_base_url, config.gitlab_token)
    identity = reader.request("/user")
    bot = identity["id"]
    if identity["username"] != config.bot_username or config.bot_user_id not in (None, bot):
        raise ValueError("running Control's GitLab credential does not match the configured bot")
    allowed = {value.strip() for value in env.get("RA_ALLOWED_PROJECTS", "").split(",") if value.strip()}
    plans, settings = plan_projects(args.links, previous_settings, operator, bot, callback, allowed)
    for plan in plans:
        profile = settings["projects"][str(plan.project)].get("source_profile", "default")
        print(f"{plan.project} {plan.path} [{plan.category}] "
              f"bot={'set Developer' if plan.developer_needed else 'reuse'} "
              f"hook={plan.hook if plan.hook else 'create'} profile={profile}", flush=True)
    print(f"{len(plans)} project(s), Developer and above, all MRs", flush=True)
    if not args.apply:
        return

    require_idle(config.db_path)
    release = Path(service("show", "-p", "WorkingDirectory", "--value"))
    prepare = release / "tools" / "prepare.sh"
    with tempfile.TemporaryDirectory(prefix=".enrollment-", dir=path.parent) as temporary:
        stage = Path(temporary) / path.name
        write_settings(stage, (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode(), path.stat())
        read_settings(str(stage))
        for plan in plans:
            hook = prepare_project(plan, operator, reader, bot, callback, config.webhook_secret,
                                   lambda pid: subprocess.run(
                                       [str(prepare), "project", str(pid), "--traversal-acl"], check=True))
            print(f"{plan.path}: repository readable, comment hook {hook}, directories ready", flush=True)
        if settings != previous_settings:
            activate(config, path, original, stage)
    active = Config.from_env(control_environment())
    if any(not active.project_allowed(plan.path, plan.project) or not active.developer_members(plan.project)
           or "merge_requests" in active.worker_settings["projects"][str(plan.project)] for plan in plans):
        raise ValueError("Control readback does not match the expected project assignments")
    print("Control configuration active; verify a real MR comment for end-to-end acceptance.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("links", nargs="+", help="project URLs on the configured GitLab")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="preview enrollment (default)")
    mode.add_argument("--apply", action="store_true", help="apply enrollment and reload Control if needed")
    args = parser.parse_args()
    if os.geteuid() != 0 or not sys.stdin.isatty():
        parser.exit(1, "Run from a root-authorized terminal on the REAL Agent host.\n")
    try:
        with (open("/run/lock/real-agent-onboarding.lock", "a") if args.apply else nullcontext()) as lock:
            if lock is not None:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(args)
    except (ConfigError, DeploymentError, GitLabError, OSError, ValueError, KeyError, TypeError, sqlite3.Error,
            subprocess.CalledProcessError) as exc:
        message = str(exc) if isinstance(exc, (ConfigError, DeploymentError, GitLabError, OSError, ValueError)) else type(exc).__name__
        parser.exit(1, f"Enrollment stopped: {message}\n")


if __name__ == "__main__":
    main()
