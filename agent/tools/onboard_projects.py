#!/usr/bin/env python3
"""Enroll explicit GitLab projects or discover direct Developer invitations."""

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
from real_agent.control_worker import parse_settings, read_settings
from real_agent.deployment import CONTROL_UID
from real_agent.gitlab import DEVELOPER_ACCESS, GitLabClient, GitLabError, member_has_role, urllib_transport
from tools.deploy_agent import Deployment, DeploymentError, SITE_PROFILE, check_credential, read_site


CONTROL = "real-agent-control.service"
PER_PAGE = 100  # GitLab REST pagination maximum.
MAX_HOOK_PAGES = 100  # Bound work when a project has an unexpectedly large hook registry.
OPERATOR_CREDENTIAL = "gitlab-enrollment-token"
PROJECT_ERRORS = (ValueError, GitLabError, OSError, subprocess.CalledProcessError)


def project_path(link, gitlab):
    url, base = urlsplit(link), urlsplit(gitlab)
    path = unquote(url.path).strip("/").removesuffix(".git")
    if ((url.scheme, url.netloc.casefold()) != (base.scheme, base.netloc.casefold())
            or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", path)
            or {".", "..", "-"}.intersection(path.split("/"))):
        raise ValueError("provide a project link on the configured GitLab instance")
    return path


class GitLab:
    def __init__(self, base, token, transport=urllib_transport, *, timeout=GitLabClient.timeout):
        self.base = base
        self.token = token
        self.transport = transport
        self.timeout = timeout

    def request(self, route, *, method="GET", data=None, missing=False, query=None):
        url = self.base + "/api/v4" + route
        if query:
            url += "?" + urlencode(query)
        headers = {"PRIVATE-TOKEN": self.token, "Content-Type": "application/json"}
        status, body = self.transport(method, url, headers, json.dumps(data).encode() if data else b"", self.timeout)
        if missing and status == 404:
            return None
        if status not in (200, 201, 204):
            raise ValueError(f"GitLab {method} {route} returned HTTP {status}")
        return json.loads(body) if body else True

    def hooks(self, project, callback):
        route = f"/projects/{project}/hooks"
        matches = []
        for page in range(1, MAX_HOOK_PAGES + 1):
            rows = self.request(route, query={"page": page, "per_page": PER_PAGE})
            matches.extend(hook for hook in rows if hook["url"] == callback)
            if len(rows) < PER_PAGE:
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
        return GitLabClient(self.base, self.token, timeout=self.timeout, transport=self.transport).project_member_has_role(
            project, bot, minimum=DEVELOPER_ACCESS)

    def has_developer_invitation(self, project, bot):
        member = self.request(f"/projects/{project}/members/{bot}", missing=True)
        return bool(member and member.get("access_level") == DEVELOPER_ACCESS
                    and member_has_role(member, bot, DEVELOPER_ACCESS))

    def developer_projects(self):
        after = 0
        while True:
            rows = self.request("/projects", query={"membership": "true", "min_access_level": DEVELOPER_ACCESS,
                                "archived": "false", "pagination": "keyset", "order_by": "id", "sort": "asc",
                                "per_page": PER_PAGE, "id_after": after})
            yield from rows
            if len(rows) < PER_PAGE:
                return
            if rows[-1]["id"] <= after:
                raise ValueError("GitLab project pagination did not advance")
            after = rows[-1]["id"]


@dataclass(frozen=True)
class Enrollment:
    project: int
    path: str
    category: str
    hook: int | None
    developer_needed: bool


def project_entry(project, requested, existing, reader, allowed_projects, *, allow_forks):
    key = str(project["id"])
    path = project["path_with_namespace"]
    namespace = project["namespace"]
    if (path.casefold() != requested.casefold() or namespace["full_path"] != path.rpartition("/")[0]
            or namespace["kind"] not in {"user", "group"} or project["archived"]
            or project.get("merge_requests_access_level") == "disabled"):
        raise ValueError(f"project link is redirected, archived, or has no MR access: {requested}")
    if allowed_projects and key not in allowed_projects and path not in allowed_projects:
        raise ValueError(f"add {path} ({key}) to control.allowed_projects before enrollment")
    remote = reader.base + "/" + path + ".git"
    if project["http_url_to_repo"] != remote:
        raise ValueError(f"unexpected clone URL for {path}")

    if existing is None:
        entry = {"path": path, "remote": remote, "allow_forks": allow_forks}
        if project.get("default_branch") and reader.request(
                f"/projects/{key}/repository/files/.gitmodules", method="HEAD",
                missing=True, query={"ref": project["default_branch"]}):
            entry["source_profile"] = "large-review"
    else:
        if (existing["path"], existing["remote"]) != (path, remote):
            raise ValueError(f"registered project identity differs for {path} ({key})")
        entry = dict(existing)
    entry["allow_developer_members"] = True
    entry.pop("merge_requests", None)
    return entry


def plan_projects(links, settings, operator, bot, callback, allowed_projects):
    candidate = deepcopy(settings)
    entries = candidate["projects"]
    plans = {}
    for link in links:
        requested = project_path(link, operator.base)
        project = operator.request("/projects/" + quote(requested, safe=""))
        project_id = project["id"]
        key = str(project_id)
        entry = project_entry(project, requested, entries.get(key), operator,
                              allowed_projects, allow_forks=True)
        if project_id in plans:
            continue
        entries[key] = entry
        hook = operator.hooks(project_id, callback)
        plans[project_id] = Enrollment(project_id, project["path_with_namespace"], project["namespace"]["kind"], hook,
                                       not operator.has_developer(project_id, bot))
    return list(plans.values()), candidate


def plan_invitations(settings, operator, reader, bot, callback, allowed_projects):
    candidate = deepcopy(settings)
    entries = candidate["projects"]
    plans = []
    for project in reader.developer_projects():
        pid = project["id"]
        key = str(pid)
        path = project["path_with_namespace"]
        if (key in entries or project["namespace"]["kind"] != "user" or project["archived"]
                or project.get("merge_requests_access_level") == "disabled"
                or (allowed_projects and key not in allowed_projects and path not in allowed_projects)):
            continue
        try:
            if not reader.has_developer_invitation(pid, bot):
                continue
            requested = project_path(reader.base + "/" + path, reader.base)
            entry = project_entry(project, requested, None, reader, allowed_projects, allow_forks=False)
            hook = operator.hooks(pid, callback)
        except PROJECT_ERRORS as exc:
            print(f"Project {pid}: enrollment deferred: {exc}", file=sys.stderr)
            continue
        entries[key] = entry
        plans.append(Enrollment(pid, path, "user", hook, False))
    return plans, candidate


def prepare_project(plan, operator, reader, bot, callback, secret, prepare, *, invited=False):
    project = plan.project
    if invited:
        current = reader.request(f"/projects/{project}", missing=True)
        if (not current or current["path_with_namespace"] != plan.path or current["namespace"]["kind"] != "user"
                or current["archived"] or current.get("merge_requests_access_level") == "disabled"
                or not reader.has_developer_invitation(project, bot)):
            raise ValueError("a direct Developer invitation on the same personal project is required")
    elif not operator.has_developer(project, bot):
        route = f"/projects/{project}/members"
        direct = operator.request(f"{route}/{bot}", missing=True)
        if direct is None:
            operator.request(route, method="POST", data={"user_id": bot, "access_level": DEVELOPER_ACCESS})
        elif direct["access_level"] < DEVELOPER_ACCESS:
            operator.request(f"{route}/{bot}", method="PUT", data={"access_level": DEVELOPER_ACCESS})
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


def control_environment(*, release=None):
    pid = int(service("show", "-p", "MainPID", "--value"))
    proc = Path(f"/proc/{pid}")
    if pid <= 1 or proc.stat().st_uid != CONTROL_UID:
        raise ValueError("the expected REAL Agent Control process is not running")
    if release is not None and (proc / "cwd").resolve(strict=True) != release:
        raise ValueError("run the tool from the active Control release")
    return dict(field.decode().split("=", 1) for field in (proc / "environ").read_bytes().split(b"\0")
                if b"=" in field)


def require_idle(database):
    uri = Path(database).resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        active = conn.execute("SELECT 1 FROM tasks WHERE state IN ('queued','running','sending') LIMIT 1").fetchone()
    if active:
        raise ValueError("wait for queued, running or sending tasks before reloading Control")


def wait_for_control(health_url):
    for _ in range(15):
        try:
            status, body = urllib_transport("GET", health_url, {}, b"", 2)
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


def activate(config, path, original, stage, health_url, *, automatic=False):
    require_idle(config.db_path)
    if path.read_bytes() != original:
        raise ValueError("worker.json changed after planning; preview again")
    if automatic:
        backup = stage.with_name("previous-worker.json")
    else:
        backup = Path(tempfile.mkdtemp(prefix=".enrollment-backup-", dir=path.parent)) / path.name
    write_settings(backup, original, path.stat())
    if not automatic:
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
        wait_for_control(health_url)
    except BaseException:
        if replaced:
            require_idle(config.db_path)
            service("stop")
            write_settings(stage, original, backup.stat())
            stage.replace(path)
        service("start")
        wait_for_control(health_url)
        raise


def run(args):
    env = control_environment()
    config = Config.from_env(env)
    if config.executor_name != "worker" or config.dry_run or not config.gitlab_token:
        raise ValueError("a live Worker-based Control with a GitLab bot credential is required")
    path = Path(config.worker_config)
    with ((path.parent / ".enrollment.lock").open("a") if args.apply else nullcontext()) as lock:
        if lock is not None:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        enroll(args, env, config, path)


def enroll(args, env, config, path):
    profile_path = Path(env.get("RA_SITE_PROFILE", SITE_PROFILE))
    site = read_site(profile_path)
    callback = site["webhook_url"]
    original = path.read_bytes()
    previous_settings = parse_settings(original, site)
    if args.discover:
        credential = path.parent / "credentials" / OPERATOR_CREDENTIAL
        check_credential(credential, "GitLab enrollment credential")
        token = credential.read_text().strip()
    else:
        token = getpass("GitLab project operator API token: ")
    if not token:
        raise ValueError("GitLab operator authentication is required")
    operator = GitLab(config.gitlab_base_url, token, timeout=config.http_timeout)
    reader = GitLab(config.gitlab_base_url, config.gitlab_token, timeout=config.http_timeout)
    identity = reader.request("/user")
    bot = identity["id"]
    if identity["username"] != config.bot_username or config.bot_user_id not in (None, bot):
        raise ValueError("running Control's GitLab credential does not match the configured bot")
    if args.discover:
        plans, settings = plan_invitations(previous_settings, operator, reader, bot, callback,
                                           config.enrollment_projects)
    else:
        plans, settings = plan_projects(args.links, previous_settings, operator, bot, callback,
                                        config.enrollment_projects)
    if args.discover and args.apply and not plans:
        return
    for plan in plans:
        profile = settings["projects"][str(plan.project)].get("source_profile", "default")
        print(f"{plan.project} {plan.path} [{plan.category}] "
              f"bot={'set Developer' if plan.developer_needed else 'reuse'} "
              f"hook={plan.hook if plan.hook else 'create'} profile={profile}", flush=True)
    print(f"{len(plans)} project(s), Developer and above, all MRs", flush=True)
    if not args.apply or not plans:
        return

    with (Deployment(site).lock() if args.discover else nullcontext()):
        if args.discover:
            control_environment(release=Path(__file__).resolve().parents[1])
        prepared = apply_plans(plans, settings, previous_settings, original, path, site,
                               config, operator, reader, bot, automatic=args.discover)
        if not prepared:
            return
        active = Config.from_env(control_environment())
        if any(not active.project_allowed(plan.path, plan.project) or not active.developer_members(plan.project)
               or "merge_requests" in active.worker_settings["projects"][str(plan.project)] for plan in prepared):
            raise ValueError("Control readback does not match the expected project assignments")
        print("Control configuration active; verify a real MR comment for end-to-end acceptance.")


def apply_plans(plans, settings, previous_settings, original, path, site, config, operator, reader, bot, *, automatic):
    require_idle(config.db_path)
    if path.read_bytes() != original:
        raise ValueError("worker.json changed after planning; preview again")
    release = Path(service("show", "-p", "WorkingDirectory", "--value"))
    snapshot = release / "deployment.toml"
    if read_site(snapshot) != site:
        raise ValueError("the running Control configuration differs from its release snapshot")
    prepare = release / "tools" / "prepare.sh"
    with tempfile.TemporaryDirectory(prefix=".enrollment-", dir=path.parent) as temporary:
        stage = Path(temporary) / path.name
        stage_settings(stage, settings, path, site)
        prepared = []
        for plan in plans:
            try:
                hook = prepare_project(plan, operator, reader, bot, site["webhook_url"], config.webhook_secret,
                                       lambda pid: subprocess.run(
                                           [str(prepare), "project", str(pid), "--traversal-acl"], check=True,
                                           env={**os.environ, "RA_SITE_PROFILE": str(snapshot)}),
                                       invited=automatic)
            except PROJECT_ERRORS as exc:
                if not automatic:
                    raise
                print(f"Project {plan.project}: enrollment deferred: {exc}", file=sys.stderr)
                del settings["projects"][str(plan.project)]
                continue
            prepared.append(plan)
            print(f"{plan.path}: repository readable, comment hook {hook}, directories ready", flush=True)
        if settings != previous_settings:
            if len(prepared) != len(plans):
                stage.unlink()
                stage_settings(stage, settings, path, site)
            activate(config, path, original, stage, site["health_url"], automatic=automatic)
    return prepared


def stage_settings(stage, settings, path, site):
    write_settings(stage, (json.dumps(settings, indent=2, ensure_ascii=False) + "\n").encode(), path.stat())
    read_settings(str(stage), site)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("links", nargs="*", help="project URLs on the configured GitLab")
    parser.add_argument("--discover", action="store_true", help="discover personal project invitations")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="preview enrollment (default)")
    mode.add_argument("--apply", action="store_true", help="apply enrollment and reload Control if needed")
    args = parser.parse_args()
    if bool(args.links) == args.discover:
        parser.error("specify project links or --discover")
    if os.geteuid() != 0 or (not args.discover and not sys.stdin.isatty()):
        parser.exit(1, "Run as root on the REAL Agent host; explicit links require a terminal.\n")
    try:
        run(args)
    except (ConfigError, DeploymentError, GitLabError, OSError, ValueError, KeyError, TypeError, sqlite3.Error,
            subprocess.CalledProcessError) as exc:
        message = str(exc) if isinstance(exc, (ConfigError, DeploymentError, GitLabError, OSError, ValueError)) else type(exc).__name__
        parser.exit(1, f"Enrollment stopped: {message}\n")


if __name__ == "__main__":
    main()
