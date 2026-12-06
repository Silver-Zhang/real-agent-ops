from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

from real_agent.gitlab import GitLabClient
from real_agent.ingress import Ingress
from tests.site_fixture import fixture_site, write_profile
from tests.support import encoded, headers, make_store, note_payload

from tools import onboard_projects as enroll


BASE = "https://gitlab.example.test"
HEALTH_URL = "http://agent.fixture.test:18081/healthz"
CALLBACK = "https://agent.example.test/webhook/gitlab"
BOT = 111


class GitLabFixture:
    def __init__(self):
        self.projects = {
            "developer/app": self.project(41, "developer/app", "user"),
            "team/sub/tools": self.project(42, "team/sub/tools", "group"),
        }
        self.roles = {42: 40}
        self.members = {}
        self.hooks = {42: [{"id": 7, "url": CALLBACK, "note_events": True}]}
        self.lost_hook_response = set()
        self.calls = []
        self.operator = enroll.GitLab(BASE, "operator-fixture", self.transport)
        self.reader = enroll.GitLab(BASE, "bot-fixture", self.transport)

    @staticmethod
    def project(pid, path, kind):
        return {"id": pid, "path_with_namespace": path, "http_url_to_repo": f"{BASE}/{path}.git",
                "namespace": {"kind": kind, "full_path": path.rsplit("/", 1)[0]},
                "archived": False, "default_branch": "develop"}

    def transport(self, method, url, headers, body, timeout):
        self.calls.append((method, url))
        parsed = urlsplit(url)
        endpoint = parsed.path.removeprefix("/api/v4/projects/")
        if endpoint == "/api/v4/user":
            return 200, json.dumps({"id": BOT, "username": "real-agent"}).encode()
        if endpoint == "/api/v4/projects":
            assert headers["PRIVATE-TOKEN"] == "bot-fixture"
            query = parse_qs(parsed.query)
            assert query["membership"] == ["true"] and query["min_access_level"] == ["30"]
            after, limit = int(query["id_after"][0]), int(query["per_page"][0])
            rows = sorted(self.projects.values(), key=lambda row: row["id"])
            return 200, json.dumps([row for row in rows if row["id"] > after][:limit]).encode()
        if "%2F" in endpoint:
            project = self.projects[unquote(endpoint)]
            return 200, json.dumps(project).encode()
        raw_id, _, route = endpoint.partition("/")
        project = int(raw_id)
        if not route and method == "GET":
            data = next(row for row in self.projects.values() if row["id"] == project)
            return 200, json.dumps(data).encode()
        if route == f"members/{BOT}" and method == "GET" and project in self.members:
            assert headers["PRIVATE-TOKEN"] == "bot-fixture"
            member = self.members[project]
            return (200, json.dumps(member).encode()) if member else (404, b"")
        if route == "members/all/77" and method == "GET":
            return 200, b'{"id":77,"access_level":30,"state":"active"}'
        if route.startswith("members/") and route != "members/all" and method == "GET":
            access = self.roles.get(project)
            return (200, json.dumps({"id": BOT, "access_level": access, "state": "active"}).encode()) if access else (404, b"")
        if route.startswith("members") and method in {"POST", "PUT"}:
            self.roles[project] = json.loads(body)["access_level"]
            return 201, b"{}"
        if route == "repository/files/.gitmodules" and method == "HEAD":
            return (200 if project == 41 else 404), b""
        if route in {"repository/branches", "members/all"} and method == "GET":
            if headers["PRIVATE-TOKEN"] != "bot-fixture":
                raise AssertionError("repository check must use the live bot identity")
            return 200, b"[]"
        if route == "hooks" and method == "GET":
            return 200, json.dumps(self.hooks.get(project, [])).encode()
        if route == "hooks" and method == "POST":
            assert headers["PRIVATE-TOKEN"] == "operator-fixture"
            hook = json.loads(body)
            assert hook.pop("token") == "site-fixture"
            assert hook.pop("push_events") is False
            hook["id"] = 55
            self.hooks.setdefault(project, []).append(hook)
            if project in self.lost_hook_response:
                self.lost_hook_response.remove(project)
                return 503, b""
            return 201, json.dumps(hook).encode()
        raise AssertionError(f"unexpected fixture request {method} {endpoint}")

    def plan(self, links, settings=None, allowed=()):
        return enroll.plan_projects(links, settings or {"projects": {}}, self.operator, BOT, CALLBACK, allowed)


class ProjectOnboardingTests(unittest.TestCase):
    def test_project_compute_checked_before_enrollment(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "worker.json")
            site = fixture_site()
            site["paths"]["config_dir"] = tmp
            site["resources"]["compute"].update(cpus=3, memory_mib=768, pids=48)
            extra_image = "registry.fixture.test/extra@sha256:" + "c" * 64
            site["compute"]["allowed_images"] = [extra_image]
            profile = Path(tmp, "deployment.toml")
            write_profile(profile, site)
            env = {"RA_SITE_PROFILE": str(profile), "RA_EXECUTOR": "worker",
                   "RA_WEBHOOK_SECRET": "fixture", "RA_GITLAB_TOKEN": "fixture"}
            project = {"path": "team/tool", "remote": BASE + "/team/tool.git"}

            def register(compute):
                path.write_text(json.dumps({"projects": {"41": {**project, "compute": compute}}}))

            with (patch.object(enroll, "control_environment", return_value=env),
                  patch("real_agent.control_worker.trusted_path"),
                  patch.object(enroll, "getpass") as credential_prompt):
                for key, bad, message in (("cpu", 2, "unknown field 'cpu'"),
                                          ("cpus", 4, "1 to 3"), ("cpus", True, "1 to 3"),
                                          ("memory_mib", 769, "256 to 768"), ("pids", 49, "16 to 48"),
                                          ("image", "unlisted", "allowed_images")):
                    register({key: bad})
                    for apply in (False, True):
                        with self.subTest(key=key, bad=bad, apply=apply), self.assertRaises(enroll.ConfigError) as error:
                            enroll.run(SimpleNamespace(links=[BASE + "/team/tool"], apply=apply, discover=False))
                        self.assertIn("projects.41.compute", str(error.exception))
                        self.assertIn(message, str(error.exception))
                credential_prompt.assert_not_called()
                for compute in ({}, {"cpus": 3, "memory_mib": 768, "pids": 48, "image": extra_image}):
                    register(compute)
                    self.assertEqual(enroll.Config.from_env(env).worker_settings["projects"]["41"]["compute"], compute)

    def test_preview_classifies_project_links_and_preserves_existing_settings(self):
        gitlab = GitLabFixture()
        existing = {"projects": {"42": {"path": "team/sub/tools", "remote": BASE + "/team/sub/tools.git",
                                        "allow_forks": False, "merge_requests": [2], "timeout_seconds": 900},
                                 "98": {"path": "team/main", "remote": BASE + "/team/main.git"}}}
        plans, candidate = gitlab.plan([BASE + "/developer/app", BASE + "/developer/app.git",
                                        BASE + "/team/sub/tools"], existing)
        self.assertEqual([(p.project, p.category, p.developer_needed, p.hook) for p in plans],
                         [(41, "user", True, None), (42, "group", False, 7)])
        self.assertTrue(all(method in {"GET", "HEAD"} for method, _ in gitlab.calls))
        self.assertNotIn("41", existing["projects"])
        self.assertEqual(candidate["projects"]["41"]["source_profile"], "large-review")
        self.assertTrue(candidate["projects"]["41"]["allow_forks"])
        self.assertTrue(candidate["projects"]["42"]["allow_developer_members"])
        self.assertEqual(candidate["projects"]["42"]["timeout_seconds"], 900)
        self.assertFalse(candidate["projects"]["42"]["allow_forks"])
        self.assertNotIn("merge_requests", candidate["projects"]["42"])
        self.assertEqual(existing["projects"]["98"], candidate["projects"]["98"])

    def test_rejects_foreign_or_moved_project_and_preserves_ingress_scope(self):
        gitlab = GitLabFixture()
        with self.assertRaisesRegex(ValueError, "configured GitLab"):
            gitlab.plan(["https://elsewhere.example.test/developer/app"])
        with self.assertRaisesRegex(ValueError, "project link"):
            gitlab.plan([BASE + "/developer/app/-/merge_requests/21"])
        with self.assertRaisesRegex(ValueError, r"control\.allowed_projects"):
            gitlab.plan([BASE + "/developer/app"], allowed={"42"})
        gitlab.projects["developer/app"] = gitlab.project(41, "other/app", "user")
        with self.assertRaisesRegex(ValueError, "redirected"):
            gitlab.plan([BASE + "/developer/app"])

    def test_apply_creates_only_missing_developer_and_hook_and_reuses_them(self):
        gitlab = GitLabFixture()
        plans, _ = gitlab.plan([BASE + "/developer/app", BASE + "/team/sub/tools"])
        prepared = []
        for _ in range(2):
            hook_ids = [enroll.prepare_project(plan, gitlab.operator, gitlab.reader, BOT, CALLBACK,
                                               "site-fixture", prepared.append) for plan in plans]
            self.assertEqual(hook_ids, [55, 7])
        writes = [(method, urlsplit(url).path) for method, url in gitlab.calls if method not in {"GET", "HEAD"}]
        self.assertEqual(writes, [("POST", "/api/v4/projects/41/members"), ("POST", "/api/v4/projects/41/hooks")])
        self.assertEqual(gitlab.roles, {41: 30, 42: 40})
        self.assertEqual(prepared, [41, 42, 41, 42])

    def test_existing_reporter_is_upgraded_and_duplicate_hooks_are_rejected(self):
        gitlab = GitLabFixture()
        gitlab.roles[41] = 20
        plans, _ = gitlab.plan([BASE + "/developer/app"])
        enroll.prepare_project(plans[0], gitlab.operator, gitlab.reader, BOT, CALLBACK, "site-fixture", lambda _: None)
        self.assertEqual(gitlab.roles[41], 30)
        self.assertIn(("PUT", BASE + f"/api/v4/projects/41/members/{BOT}"), gitlab.calls)
        gitlab.hooks[41].append({"id": 56, "url": CALLBACK, "note_events": True})
        with self.assertRaisesRegex(ValueError, "duplicate"):
            gitlab.plan([BASE + "/developer/app"])

    def test_activate_restores_original_settings_after_failed_health_check(self):
        with tempfile.TemporaryDirectory() as directory:
            config = SimpleNamespace(db_path="unused")
            path = Path(directory) / "worker.json"
            stage = path.with_name("candidate.json")
            path.write_bytes(b"original\n")
            stage.write_bytes(b"candidate\n")
            with patch.object(enroll, "service") as service, patch.object(enroll, "require_idle"), \
                    patch.object(enroll, "wait_for_control", side_effect=[ValueError("health failed"), None]), \
                    redirect_stdout(StringIO()):
                with self.assertRaisesRegex(ValueError, "health failed"):
                    enroll.activate(config, path, b"original\n", stage, HEALTH_URL)
            self.assertEqual(path.read_bytes(), b"original\n")
            self.assertEqual([c.args for c in service.call_args_list], [("stop",), ("start",), ("stop",), ("start",)])

    def test_health_check_uses_the_configured_endpoint(self):
        with patch.object(enroll, "urllib_transport", return_value=(200, b'{"status":"ok"}')) as request:
            enroll.wait_for_control(HEALTH_URL)
        request.assert_called_once_with("GET", HEALTH_URL, {}, b"", 2)

    def test_only_active_work_blocks_reload(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "tasks.sqlite3"
            with sqlite3.connect(database) as connection:
                connection.execute("CREATE TABLE tasks (state TEXT, send_target TEXT, reply_note_id INTEGER)")
                connection.execute("INSERT INTO tasks VALUES ('needs_review', 'failed', NULL)")
            enroll.require_idle(database)
            for state in ("queued", "running", "sending"):
                with self.subTest(state=state):
                    with sqlite3.connect(database) as connection:
                        connection.execute("UPDATE tasks SET state = ?", (state,))
                    with self.assertRaisesRegex(ValueError, "queued, running or sending"):
                        enroll.require_idle(database)

    def test_batch_apply_activates_once_and_repeated_apply_keeps_control_running(self):
        gitlab = GitLabFixture()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "worker.json"
            compute = {"cpus": 2, "memory_mib": 512}
            path.write_text(json.dumps({"projects": {"41": {"path": "developer/app",
                "remote": BASE + "/developer/app.git", "compute": compute}}}))
            database = path.parent / "control/state/database/agent.sqlite3"
            database.parent.mkdir(parents=True)
            with sqlite3.connect(database) as connection:
                connection.execute("CREATE TABLE tasks (state TEXT, send_target TEXT, reply_note_id INTEGER)")
            site = fixture_site()
            site["resources"]["compute"].update(cpus=2, memory_mib=512)
            site["gitlab"]["url"] = BASE
            site["paths"]["config_dir"] = str(path.parent)
            site["paths"]["control_home"] = str(path.parent / "control")
            profile = path.with_name("deployment.toml")
            write_profile(profile, site)
            env = {"RA_WEBHOOK_SECRET": "site-fixture", "RA_GITLAB_TOKEN": "bot-fixture",
                   "RA_EXECUTOR": "worker", "RA_SITE_PROFILE": str(profile)}
            args = SimpleNamespace(links=[BASE + "/developer/app", BASE + "/team/sub/tools"],
                                   apply=True, discover=False)
            with patch.object(enroll, "control_environment", return_value=env), \
                    patch.object(enroll, "read_site", return_value={**site, "webhook_url": CALLBACK, "health_url": HEALTH_URL}), \
                    patch.object(enroll, "getpass", return_value="operator-fixture"), \
                    patch.object(enroll, "GitLab", side_effect=[gitlab.operator, gitlab.reader] * 2), \
                    patch("real_agent.control_worker.trusted_path"), \
                    patch.object(enroll, "service", return_value=directory) as service, \
                    patch.object(enroll, "wait_for_control"), patch.object(enroll.subprocess, "run"), \
                    redirect_stdout(StringIO()):
                enroll.run(args)
                enroll.run(args)
            transitions = [c.args for c in service.call_args_list if c.args[0] in {"stop", "start"}]
            self.assertEqual(transitions, [("stop",), ("start",)])
            saved = json.loads(path.read_text())["projects"]
            self.assertEqual(set(saved), {"41", "42"})
            self.assertEqual(saved["41"]["compute"], compute)

    def test_discovery_only_plans_active_direct_developer_invitations_in_personal_projects(self):
        gitlab = GitLabFixture()
        developer = {"id": BOT, "access_level": 30, "state": "active"}
        gitlab.members.update({41: developer, 42: developer, 43: None,
                               44: {**developer, "expires_at": "2000-01-01"},
                               45: {**developer, "access_level": 20},
                               46: {**developer, "membership_state": "awaiting"},
                               47: developer, 48: developer})
        for pid in range(43, 49):
            path = f"developer/app-{pid}"
            gitlab.projects[path] = gitlab.project(pid, path, "user")
        gitlab.projects["developer/app-47"]["archived"] = True
        gitlab.projects["developer/app-48"]["merge_requests_access_level"] = "disabled"
        existing = {"42": {"path": "team/sub/tools", "merge_requests": [2]}}
        with patch.object(enroll, "PER_PAGE", 2):
            plans, settings = enroll.plan_invitations({"projects": existing}, gitlab.operator, gitlab.reader,
                                                      BOT, CALLBACK, ())
        self.assertEqual([plan.project for plan in plans], [41])
        self.assertEqual(settings["projects"]["42"], existing["42"])
        self.assertFalse(settings["projects"]["41"]["allow_forks"])
        self.assertEqual(settings["projects"]["41"]["source_profile"], "large-review")
        blocked, _ = enroll.plan_invitations({"projects": existing}, gitlab.operator, gitlab.reader,
                                             BOT, CALLBACK, ("42",))
        self.assertEqual(blocked, [])
        self.assertTrue(all(method in {"GET", "HEAD"} for method, _ in gitlab.calls))

    def test_invitation_removed_before_apply_creates_no_hook_or_member(self):
        gitlab = GitLabFixture()
        gitlab.roles[41] = 30
        plans, _ = enroll.plan_invitations({"projects": {}}, gitlab.operator, gitlab.reader, BOT, CALLBACK, ())
        self.assertEqual([plan.project for plan in plans], [41])
        gitlab.members[41] = None
        with self.assertRaisesRegex(ValueError, "direct Developer invitation"):
            enroll.prepare_project(plans[0], gitlab.operator, gitlab.reader, BOT, CALLBACK,
                                   "site-fixture", self.fail, invited=True)
        self.assertTrue(all(method in {"GET", "HEAD"} for method, _ in gitlab.calls))

    def test_unattended_enrollment_reconciles_lost_hook_response_and_accepts_mr_comment(self):
        gitlab = GitLabFixture()
        gitlab.projects["developer/other"] = gitlab.project(43, "developer/other", "user")
        gitlab.roles.update({41: 30, 43: 30})
        gitlab.lost_hook_response.add(41)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "worker.json"
            registered = {"path": "team/sub/tools", "remote": BASE + "/team/sub/tools.git", "merge_requests": [2]}
            path.write_text(json.dumps({"projects": {"42": registered}}))
            original = path.read_bytes()
            credential = root / "credentials" / enroll.OPERATOR_CREDENTIAL
            credential.parent.mkdir()
            credential.write_text("operator-fixture\n")
            database = root / "control/state/database/agent.sqlite3"
            database.parent.mkdir(parents=True)
            with sqlite3.connect(database) as connection:
                connection.execute("CREATE TABLE tasks (state TEXT)")
                connection.execute("INSERT INTO tasks VALUES ('running')")
            site = fixture_site()
            site["gitlab"]["url"] = BASE
            site["paths"].update(config_dir=directory, control_home=str(root / "control"))
            profile = root / "deployment.toml"
            write_profile(profile, site)
            env = {"RA_WEBHOOK_SECRET": "site-fixture", "RA_GITLAB_TOKEN": "bot-fixture",
                   "RA_EXECUTOR": "worker", "RA_SITE_PROFILE": str(profile)}
            args = SimpleNamespace(links=[], apply=False, discover=True)
            with (patch.object(enroll, "control_environment", return_value=env),
                  patch.object(enroll, "read_site", return_value={**site, "webhook_url": CALLBACK,
                                                                 "health_url": HEALTH_URL}),
                  patch.object(enroll, "check_credential") as check_credential,
                  patch.object(enroll, "getpass") as prompt,
                  patch.object(enroll, "GitLab", side_effect=[gitlab.operator, gitlab.reader] * 6),
                  patch.object(enroll.Deployment, "lock", side_effect=lambda: nullcontext()),
                  patch("real_agent.control_worker.trusted_path"),
                  patch.object(enroll, "service", return_value=directory) as service,
                  patch.object(enroll, "wait_for_control",
                               side_effect=[None, ValueError("health check failed"), None, None]),
                  patch.object(enroll.subprocess, "run") as prepare,
                  redirect_stderr(StringIO()) as errors, redirect_stdout(StringIO())):
                enroll.run(args)
                self.assertEqual(path.read_bytes(), original)
                args.apply = True
                with self.assertRaisesRegex(ValueError, "queued, running or sending"):
                    enroll.run(args)
                prepare.assert_not_called()
                self.assertNotIn(41, gitlab.hooks)
                with sqlite3.connect(database) as connection:
                    connection.execute("UPDATE tasks SET state = 'replied'")
                enroll.run(args)
                self.assertEqual(set(json.loads(path.read_text())["projects"]), {"42", "43"})
                self.assertIn("Project 41: enrollment deferred", errors.getvalue())
                before_retry = path.read_bytes()
                with self.assertRaisesRegex(ValueError, "health check failed"):
                    enroll.run(args)
                self.assertEqual(path.read_bytes(), before_retry)
                enroll.run(args)
                saved = path.read_bytes()
                enroll.run(args)
                self.assertEqual(path.read_bytes(), saved)
                active = enroll.Config.from_env(env)
                check_credential.assert_called_with(credential, "GitLab enrollment credential")
            prompt.assert_not_called()
            self.assertEqual([call.args for call in service.call_args_list if call.args[0] in {"stop", "start"}],
                             [("stop",), ("start",)] * 4)
            entries = json.loads(saved)["projects"]
            self.assertEqual(set(entries), {"41", "42", "43"})
            self.assertEqual(entries["42"], registered)
            self.assertEqual(list(root.glob(".enrollment-*")), [])
            self.assertEqual([(method, urlsplit(url).path) for method, url in gitlab.calls if method not in {"GET", "HEAD"}],
                             [("POST", "/api/v4/projects/41/hooks"), ("POST", "/api/v4/projects/43/hooks")])
            ingress = Ingress(active, make_store(), gitlab=GitLabClient(BASE, "bot-fixture", transport=gitlab.transport))
            body = encoded(note_payload(note_id=990, project_id=41, project_path="developer/app", author_id=77))
            hook = headers(token="site-fixture")
            for outcome in ("queued", "duplicate"):
                status, reply = ingress.handle(hook, body, "127.0.0.1")
                self.assertEqual((status, reply["status"]), (200, outcome))
