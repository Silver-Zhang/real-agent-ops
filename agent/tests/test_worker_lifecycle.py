"""Defensive checks around Worker admission and trusted source evidence."""
import base64
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import threading
import time
from unittest import mock

from real_agent import evidence, worker_launch
from real_agent.agent_backend import IncompleteReply, OpenCodeBackend
from real_agent.broker import MaterialsExpired, TaskManager
from real_agent.control_worker import ControlWorkerExecutor, build_worker_executor
from real_agent.deployment import mr_path, worker_path
from real_agent.worker_baseline import WorkerBaseline
from real_agent.environments import Environments
from real_agent.local_docker import ComputeLimits
from real_agent.task_routing import runner_start_events
from real_agent.retention import CLEANED, RETIRING, Retention
from real_agent.retention_files import slot_files
from real_agent.ingress import Ingress
from real_agent.gitlab import GitLabClient, GitLabError, RecordingTransport
from real_agent.worker import Worker
from real_agent.worker_execution import SystemWorker, WorkerChannel, WorkerExecutor
from real_agent.worker_source import stable_capture
from real_agent.workspace import WorkspaceBaselineError, WorkspaceGitError, WorkspaceIdentity
from tests.test_service_layout import RELEASE, SETTINGS, render_unit
from tests.gitsupport import Origin, git
from tests.support import encoded, headers, make_config, note_payload
from tests.test_opencode import PipelineFixture
from tests.test_compute_environments import FakeEnvironment
from tests.test_workspace import WorkspaceTestCase


class WorkerCaptureTests(WorkspaceTestCase):
    def test_opencode_keeps_reply_text_across_tool_calls_and_completed_steps(self):
        log = self.tmp / "cli.log"

        def event(kind, **part):
            return json.dumps({"type": kind, "part": part, "sessionID": "ses_parent"}) + "\n"

        events = (event("step_start") + event("text", text="<!-- ra-progress --> Reading the diff.")
                  + event("text", text="inspect_diff\n\nFirst finding")
                  + event("tool_use", state={"output": "raw tool output"})
                  + event("step_finish", reason="tool-calls")
                  + event("step_start") + event("text", text="Second")
                  + event("text", text=" finding") + event("step_finish", reason="stop")
                  + event("step_start") + event("text", text="Recommendation")
                  + event("step_finish", reason="stop"))
        expected = "First finding\n\nSecond finding\n\nRecommendation"
        log.write_text(events)
        self.assertEqual(OpenCodeBackend.response(log, "ses_parent"), (expected, "ses_parent"))
        summary = (
            "## Objective\nInternal summary.\n## Important Details\n## Work State\n"
            "### Completed\n### Active\n### Blocked\n## Next Move\n## Relevant Files"
        )
        unmarked_summary = event("step_start") + event("text", text=summary) + event("step_finish", reason="stop")
        followup = event("step_start") + event("text", text="Final note.") + event("step_finish", reason="stop")
        log.write_text(events + unmarked_summary + followup)
        self.assertEqual(OpenCodeBackend.response(log, "ses_parent"), (expected + "\n\nFinal note.", "ses_parent"))
        for tail in (unmarked_summary, event("step_start") + event("text", text="incomplete")):
            log.write_text(events + tail)
            with self.assertRaises(IncompleteReply) as failure:
                OpenCodeBackend.response(log, "ses_parent")
            self.assertEqual(failure.exception.body, expected)

    def gitlink_checkout(self):
        path, pin = "deps/empty", "1" * 40
        git("update-index", "--add", "--cacheinfo", f"160000,{pin},{path}", cwd=self.origin.work)
        git("commit", "-qm", "pinned foreign repo", cwd=self.origin.work)
        self.origin.push()
        checkout = self.tmp / "worker"
        git("clone", "-q", "--no-hardlinks", self.origin.url, str(checkout), cwd=self.tmp)
        base = git("rev-parse", "HEAD", cwd=checkout).stdout.strip()
        scope = dict(source_profile="large-review", gitlinks={path: pin}, git_dir=self.origin.bare, base_sha=base)
        return checkout, path, scope

    def test_gitlink_capture_checks_index_pins_and_worker_head(self):
        repo, path, scope = self.gitlink_checkout()
        git("pack-refs", "--all", cwd=repo)
        git("config", "core.fsmonitor", str(self.tmp / "worker-helper"), cwd=repo)
        # A Worker-controlled Git hook must not run in Control.
        marker = self.tmp / "hook-ran"
        helper = self.tmp / "worker-helper"
        helper.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        helper.chmod(0o700)
        stable_capture(repo, **scope)
        self.assertFalse(marker.exists())
        git("config", "--unset", "core.fsmonitor", cwd=repo)
        index = repo / ".git/index"
        original = index.read_bytes()
        git("update-index", "--cacheinfo", f"160000,{'2'*40},{path}", cwd=repo)
        with self.assertRaisesRegex(ValueError, "index disagrees"):
            stable_capture(repo, **scope)
        index.write_bytes(original)
        git("update-index", "--force-remove", path, cwd=repo)
        with self.assertRaisesRegex(ValueError, "index disagrees"):
            stable_capture(repo, **scope)
        subprocess.run(["git", "update-index", "--index-info"], cwd=repo, check=True,
                       input=f"160000 {scope['gitlinks'][path]} 2\t{path}\n".encode())
        with self.assertRaisesRegex(ValueError, "unsupported staged"):
            stable_capture(repo, **scope)
        index.write_bytes(original)
        git("update-index", "--add", "--cacheinfo", f"160000,{'3'*40},extra", cwd=repo)
        with self.assertRaisesRegex(ValueError, "index disagrees"):
            stable_capture(repo, **scope)
        index.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, "invalid Worker Git index"):
            stable_capture(repo, **scope)
        index.write_bytes(original)
        git("commit", "--allow-empty", "-qm", "valid local HEAD", cwd=repo)
        stable_capture(repo, **scope)
        git("gc", "--prune=now", cwd=repo)
        stable_capture(repo, **scope)
        foreign = git("commit-tree", "HEAD^{tree}", "-m", "unrelated root", cwd=repo).stdout.strip()
        git("update-ref", "HEAD", foreign, cwd=repo)
        with self.assertRaisesRegex(ValueError, "Worker HEAD does not descend"):
            stable_capture(repo, **scope)

    def test_gitlink_capture_requires_real_empty_directory_and_private_metadata(self):
        repo, path, scope = self.gitlink_checkout()
        slot = repo / path
        slot.rmdir()
        with self.assertRaisesRegex(ValueError, "missing gitlink"):
            stable_capture(repo, **scope)
        slot.write_text("not a directory")
        with self.assertRaises(ValueError):
            stable_capture(repo, **scope)
        slot.unlink()
        slot.symlink_to(self.tmp, target_is_directory=True)
        with self.assertRaises(ValueError):
            stable_capture(repo, **scope)
        slot.unlink()
        slot.mkdir()
        git("init", "-q", cwd=slot)
        with self.assertRaisesRegex(ValueError, "nonempty gitlink"):
            stable_capture(repo, **scope)
        index = repo / ".git/index"
        outside = self.tmp / "external-index"
        index.rename(outside)
        index.symlink_to(outside)
        with self.assertRaises(OSError):
            stable_capture(repo, **scope)

    def test_worker_seed_uses_available_disk_instead_of_fixed_file_budget(self):
        bundle = self.tmp / "fixture.bundle"
        control = self.tmp / "channel"
        control.mkdir()
        with bundle.open("wb") as stream:
            stream.seek(128 * 1024**2)
            stream.write(b"x")
        baseline = mock.Mock()
        baseline.seed_bundle.return_value = bundle
        normal = WorkerExecutor(baseline, None, self.tmp, None, None)
        with mock.patch("real_agent.worker_execution.available_storage", return_value=0):
            with self.assertRaisesRegex(ValueError, "insufficient disk space"):
                normal.publish_seed(control, self.tmp)
        target = control / "seed.bundle"
        self.assertFalse(target.exists())
        normal.publish_seed(control, self.tmp)
        self.assertEqual((target.stat().st_size, target.stat().st_mode & 0o777), (128 * 1024**2 + 1, 0o640))
        with target.open("rb") as stream:
            stream.seek(-1, os.SEEK_END)
            self.assertEqual(stream.read(), b"x")
        with self.assertRaises(FileExistsError):
            normal.publish_seed(control, self.tmp)

    def test_capture_never_executes_worker_git_configuration(self):
        self.ensure()
        worker = self.tmp / "worker"
        worker.mkdir()
        (worker / ".git").mkdir()
        (worker / ".git/config").write_text("[core]\n\tfilemode = false\n")
        (worker / "README.md").write_bytes(b"worker bytes\r\n")
        (worker / "raw.bin").write_bytes(b"\0\xff")
        (worker / ".gitattributes").write_text("README.md text eol=lf\n")
        record = self.tmp / "note-9"
        record.mkdir()
        evidence.freeze(self.manager, self.identity(), record, captured=stable_capture(worker))
        with tarfile.open(record / "source.tar") as archive:
            self.assertEqual(archive.extractfile("README.md").read(), b"worker bytes\r\n")
            self.assertEqual(archive.extractfile("raw.bin").read(), b"\0\xff")
            self.assertNotIn(".git/config", archive.getnames())
        self.assertIn(b"+worker bytes\r\n", (record / "changes.patch").read_bytes())
        self.assertEqual(git("status", "--porcelain", cwd=self.manager.paths_for(self.identity()).src).stdout, "")

    def test_symlinks_and_hardlinks_are_not_exported(self):
        source = self.tmp / "src"
        source.mkdir()
        outside = self.tmp / "private"
        outside.write_text("synthetic")
        link = source / "link"
        link.symlink_to(outside)
        with self.assertRaises(ValueError): stable_capture(source)
        link.unlink()
        os.link(outside, link)
        with self.assertRaises(ValueError): stable_capture(source)

    def test_privileged_launcher_only_accepts_control_uid_and_fixed_verbs(self):
        control_uid = int(SETTINGS["CONTROL_UID"])
        with mock.patch.object(worker_launch.subprocess, "run") as launch:
            launch.return_value.returncode = 0
            for uid, request in (
                (control_uid + 1, {"op": "start", "key": "98-mr-1"}),
                (control_uid, {"op": "start", "key": "../other"}),
                (control_uid, {"op": "start", "key": "98-mr-1", "User": "root"}),
                (control_uid, {"op": "set-property", "key": "98-mr-1"}),
            ):
                with self.assertRaises(ValueError): worker_launch.activate(uid, request, control_uid=control_uid)
            launch.assert_not_called()
            worker_launch.activate(control_uid, {"op": "start", "key": "98-mr-1"}, control_uid=control_uid)
            self.assertEqual(launch.call_args.args[0][-2:], ["start", worker_launch.unit_name("98-mr-1")])


class NegativeWorkerTests(PipelineFixture):
    def test_no_implicit_handoff_or_unverified_prior_evidence(self):
        control = self.tmp / "control"
        src = self.tmp / "src"
        control.mkdir(); src.mkdir()
        (src / "existing").write_text("preserve")
        launcher = mock.Mock()
        launcher.paths.return_value = control, src
        backend = self.broker(lambda manager, jobs: WorkerExecutor(manager, self.client, jobs, launcher, mock.Mock()),
                              worker_workspace=True)
        rejected = backend.execute(self.request())
        self.assertEqual(rejected["status"], "failed")
        launcher.start.assert_not_called()
        state = {"base": self.origin.head, "note": 1, "adapter": "opencode"}
        (control / "workspace.json").write_text(json.dumps(state))
        request = self.request(2)
        request["prior"] = {"workspace_note": 999, "discussion_notes": []}
        request["task"]["body"] = "Continue the previous task"
        self.assertEqual(backend.execute(request)["status"], "failed")
        request = self.request(3)
        request["prior"] = {"workspace_note": 1, "discussion_notes": []}
        request["task"]["body"] = "Continue the previous task"
        self.assertEqual(backend.execute(request)["metadata"]["admission_reason"], "prior_evidence_unverified")
        launcher.start.assert_not_called()
        self.assertEqual((src / "existing").read_text(), "preserve")

    def test_refusal_uses_confirmed_baseline_without_advancing_worker(self):
        control, src = self.tmp / "control", self.tmp / "src"
        control.mkdir()
        src.mkdir()
        (src / "README.md").write_bytes(b"independent Worker edits")
        pointer = control / "workspace.json"
        pointer.write_text(json.dumps({"base": self.origin.head, "note": 42, "adapter": "opencode"}))
        original_pointer = pointer.read_bytes()
        launcher = mock.Mock()
        launcher.paths.return_value = control, src
        runtime = mock.Mock()
        backend = self.broker(lambda baseline, jobs: WorkerExecutor(baseline, runtime, jobs, launcher, None),
                              worker_workspace=True)

        rejected = backend.execute(self.request())
        self.assertEqual(rejected["metadata"]["admission_reason"], "prior_evidence_unverified")
        with tarfile.open(backend.directory(1) / "source.tar") as archive:
            self.assertEqual(archive.extractfile("README.md").read(), b"seed\n")

        self.origin.commit({"main.c": "new trusted baseline\n", ".gitattributes": "main.c export-ignore\n"})
        self.origin.push()
        request = self.request(2)
        request["prior"] = {"workspace_note": 42, "discussion_notes": []}
        request["task"]["body"] = "Continue the previous task"
        rejected = backend.execute(request)
        self.assertEqual(rejected["metadata"]["admission_reason"], "prior_evidence_unverified")
        self.assertEqual(backend.status(2)["snapshot"]["head_sha"], self.origin.head)
        with tarfile.open(backend.directory(2) / "source.tar") as archive:
            self.assertEqual(archive.extractfile("main.c").read(), b"new trusted baseline\n")

        for note in (1, 2):
            self.assertEqual(backend.status(note)["evidence_source"], "mr-baseline")
            self.assertEqual(backend.artifact(note)["scope"], "confirmed MR baseline; no Worker source captured")
            self.assertEqual(backend.artifact(note)["patch"], "")
        launcher.start.assert_not_called()
        runtime.call.assert_not_called()
        self.assertEqual(pointer.read_bytes(), original_pointer)
        self.assertEqual((src / "README.md").read_bytes(), b"independent Worker edits")
        self.assertFalse((backend.root / "workspaces").exists())

    def test_unverified_fetched_tip_cannot_seed_or_supply_baseline_evidence(self):
        request = self.request()
        self.origin.commit({"main.c": "advanced before admission\n"})
        self.origin.push()
        factory = mock.Mock()
        backend = self.broker(factory, worker_workspace=True)
        result = backend.execute(request)
        factory.assert_not_called()
        self.assertEqual(result["metadata"]["admission_reason"], "baseline_unverified")
        self.assertFalse(result["metadata"].get("review_required"))
        self.assertNotIn(self.identity().key, backend.blocked_workspaces)
        self.assertFalse((backend.directory(1) / "EVIDENCE-REVIEW.json").exists())
        self.assertFalse((backend.directory(1) / "source.tar").exists())

    def test_cancel_during_baseline_preparation_never_starts_worker(self):
        launcher = mock.Mock()
        runtime = mock.Mock()
        backend = self.broker(lambda baseline, jobs: WorkerExecutor(baseline, runtime, jobs, launcher, None),
                              worker_workspace=True)
        prepare = WorkerBaseline.prepare

        def cancel_then_prepare(*args):
            self.assertTrue(backend.cancel(1))
            return prepare(*args)

        with mock.patch.object(WorkerBaseline, "prepare", side_effect=cancel_then_prepare):
            result = backend.execute(self.request())
        self.assertEqual(result["status"], "canceled")
        self.assertEqual(backend.status(1)["evidence_source"], "mr-baseline")
        launcher.paths.assert_not_called()
        runtime.call.assert_not_called()


    def test_worker_startup_leaves_legacy_worktree_and_commits_in_place(self):
        legacy = self.broker(mock.Mock())
        identity = self.identity()
        tree = legacy.manager.ensure(identity, baseline=self.baseline(), remote_url=self.origin.url).paths.src
        (tree / "committed.txt").write_text("unique legacy commit")
        git("add", "committed.txt", cwd=tree)
        git("commit", "-m", "preserve", cwd=tree)
        old_head = git("rev-parse", "HEAD", cwd=tree).stdout
        (tree / "README.md").write_bytes(b"uncommitted legacy edit")
        legacy.close()

        launcher = mock.Mock()
        launcher.paths.side_effect = ValueError("fixture refusal")
        backend = self.broker(lambda baseline, jobs: WorkerExecutor(baseline, None, jobs, launcher, None),
                              worker_workspace=True)
        result = backend.execute(self.request())
        self.assertEqual(result["metadata"]["admission_reason"], "slot_or_policy_invalid")
        self.assertEqual(backend.status(1)["evidence_source"], "mr-baseline")
        self.assertEqual(git("rev-parse", "HEAD", cwd=tree).stdout, old_head)
        self.assertEqual((tree / "README.md").read_bytes(), b"uncommitted legacy edit")
        self.assertEqual((tree / "committed.txt").read_text(), "unique legacy commit")
        with tarfile.open(backend.directory(1) / "source.tar") as archive:
            self.assertNotIn("committed.txt", archive.getnames())
            self.assertEqual(archive.extractfile("README.md").read(), b"seed\n")
        launcher.start.assert_not_called()


class TemplateTests(WorkspaceTestCase):
    def test_worker_and_runtime_socket_boundaries(self):
        deploy = Path(__file__).parents[1] / "deploy/worker"
        worker = render_unit(deploy / "real-agent-worker@.service")
        self.assertIn(f"User={SETTINGS['WORKER_USER']}", worker)
        self.assertNotIn("PrivateNetwork=yes", worker)
        self.assertIn(f"RootDirectory={RELEASE}/worker-root", worker)
        self.assertIn("KillMode=control-group", worker)
        self.assertIn("\nLimitFSIZE=infinity\n", worker)
        self.assertNotIn(SETTINGS["DOCKER_SOCKET"], worker)
        self.assertNotIn(f"BindPaths={SETTINGS['CONTROL_HOME']}", worker)
        self.assertIn(f"BindPaths={SETTINGS['WORKER_WORKSPACES']}/%I/repo:/workspace", worker)
        listener = render_unit(deploy / "real-agent-worker-launch.socket")
        self.assertIn("SocketMode=0660", listener)
        self.assertIn(f"SocketGroup={SETTINGS['CONTROL_GROUP']}\n", listener)


class WorkerLifecycleTests(PipelineFixture):
    key = "98-mr-1"

    def setUp(self):
        super().setUp()
        self.control, self.source = self.tmp / "channel", self.tmp / "source"
        self.control.mkdir(mode=0o700)
        (self.tmp / "model-api-key").write_text("fixture-model-key")
        self.source.mkdir(mode=0o700)
        self.cgroups = self.tmp / "cgroups"
        self.cgroups.mkdir()
        (self.cgroups / "cgroup.controllers").touch()
        cgroup_patch = mock.patch("real_agent.worker_execution.CGROUP_ROOT", self.cgroups)
        cgroup_patch.start()
        self.addCleanup(cgroup_patch.stop)
        self.events = (self.cgroups / "real.slice/real-agent.slice/real-agent-workers.slice"
                       / worker_launch.unit_name(self.key) / "cgroup.events")
        self.unit = SystemWorker(self.tmp, os.getuid() + 1000)
        self.unit.uid = os.getuid()  # The synthetic Worker runs as the test user.
        self.unit.activation = mock.Mock()
        self.unit.paths = mock.Mock(return_value=(self.control, self.source))
        self.unit.start = mock.Mock(side_effect=self.start_worker)
        self.observed = {"Job": "0", "ActiveState": "inactive", "SubState": "dead", "MainPID": "0",
                         "ControlGroup": "", "Result": "success", "ExecMainCode": "0", "ExecMainStatus": "0"}
        self.unit.status = mock.Mock(side_effect=lambda _key: self.observed.copy())
        self.child = "import sys\nprint('fixture stdout')\nprint('fixture stderr', file=sys.stderr)\nsys.exit(231)\n"
        self.preexec_failure = False
        self.short_deadline = False
        self.fail_stderr = False
        self.file_limit = None
        self.compute = FakeEnvironment()
        self.runtime.environments = Environments(self.runtime, self.compute, watch=False, max_lease_seconds=300)
        self.addCleanup(self.runtime.environments.close)
        model = {"endpoint": "https://model.invalid", "model": "fixture", "context_tokens": 8192,
                 "output_tokens": 1024, "timeout": 0}
        self.backend = self.broker(lambda manager, jobs: WorkerExecutor(
            manager, self.client, jobs, self.unit, model), worker_workspace=True)

    def start_worker(self, key):
        self.assertEqual(key, self.key)
        if self.preexec_failure:
            worker_exit = 231
        else:
            program = self.tmp / "synthetic-opencode"
            program.write_text("#!" + sys.executable + "\n"
                               "import sys\n"
                               "if sys.argv[1:3] == ['session', 'list']:\n"
                               "    import json, os\n"
                               "    from pathlib import Path\n"
                               "    spec = json.loads((Path(os.environ['RA_CONTROL']) / 'request.json').read_text())\n"
                               "    print(json.dumps([{'id': spec['continuation']['session']}]))\n"
                               "    sys.exit(0)\n"
                               "if sys.argv[1:2] == ['db']:\n"
                               "    import json, os\n"
                               "    from pathlib import Path\n"
                               "    spec = json.loads((Path(os.environ['RA_CONTROL']) / 'request.json').read_text())\n"
                               "    assert spec['continuation']['session'] in sys.argv[2]\n"
                               "    print('[{\"present\":1}]')\n"
                               "    sys.exit(0)\n" + self.child)
            program.chmod(0o700)
            if self.short_deadline:
                request = self.control / "request.json"
                data = json.loads(request.read_text())
                data["deadline_monotonic"] = time.monotonic() + 1.5
                request.write_text(json.dumps(data))
            env = dict(os.environ, RA_CONTROL=str(self.control), RA_OPENCODE=str(program), RA_CLAUDE=str(program),
                       RA_JOB_SOCKET=str(self.control / "job.sock"), CREDENTIALS_DIRECTORY=str(self.tmp),
                       PYTHONPATH=str(Path(__file__).resolve().parents[1]))
            runner = "from real_agent import worker_runner\n"
            if self.file_limit is not None:
                runner += (f"import resource\nresource.setrlimit(resource.RLIMIT_FSIZE, "
                           f"{(self.file_limit, self.file_limit)})\n")
            if self.fail_stderr:
                runner += """import errno
write = worker_runner.os.write
def fixture_write(fd, data):
    if fd == 2:
        raise OSError(errno.EFBIG, "fixture stderr limit")
    return write(fd, data)
worker_runner.os.write = fixture_write
"""
            runner += "raise SystemExit(worker_runner.main())\n"
            with (self.control / "worker.stdout").open("ab") as out, (self.control / "worker.stderr").open("ab") as err:
                worker_exit = subprocess.run([sys.executable, "-B", "-c", runner], cwd=self.source,
                                             env=env, stdout=out, stderr=err, timeout=10).returncode
        if worker_exit == 0:
            self.observed.update(ActiveState="active", SubState="exited", Result="success")
        else:
            self.observed.update(ActiveState="failed", SubState="failed", Result="exit-code")
        self.observed.update(ExecMainCode="1", ExecMainStatus=str(worker_exit))

    def execute(self):
        config = make_config(allowed_projects=("lab/synthetic",), dry_run=True)
        payload = note_payload(note_id=1, project_id=98, project_path="lab/synthetic", iid=1,
                               body="@real-agent SYNTHETIC_PROMPT")
        self.assertEqual(Ingress(config, self.store).handle_payload(payload)[1]["status"], "queued")
        executor = ControlWorkerExecutor(self.backend, lambda _: self.baseline())
        self.assertTrue(Worker(store=self.store, executor=executor, gitlab=None, dry_run=True,
                               timeout_seconds=self.backend.max_timeout).process_one())
        return self.store.get_task(1), self.backend.status(1)

    def test_issue_webhook_reads_related_mr_resumes_and_replies_in_original_discussion(self):
        self.key = "98-issue-1"
        self.control = self.tmp / "channels" / worker_path(self.key)
        self.source = self.tmp / "workspaces" / worker_path(self.key) / "repo"
        self.control.mkdir(mode=0o700, parents=True)
        self.source.mkdir(parents=True)
        mr_source = self.tmp / "workspaces" / worker_path("98-mr-1") / "repo"
        mr_source.mkdir(parents=True)
        (mr_source / "main.c").write_text("unpublished MR edit")
        self.unit.paths.side_effect = {self.key: (self.control, self.source)}.__getitem__
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        project = self.backend.projects["98"]
        project.update(allow_issue_tasks=True, allow_developer_members=True)
        prefix = "/api/v4/projects/98"
        thread = prefix + "/issues/1/discussions/thread"
        responses = {
            prefix: {"id": 98, "visibility": "internal", "issues_access_level": "enabled",
                     "merge_requests_access_level": "enabled", "repository_access_level": "enabled"},
            prefix + "/members/all/7": {"id": 7, "access_level": 30, "state": "active"},
            prefix + "/issues/1": {"project_id": 98, "iid": 1, "title": "Issue title", "state": "opened"},
            prefix + "/issues/1/related_merge_requests?per_page=8": [
                {"target_project_id": 98, "iid": 8, "title": "Related MR"},
                {"target_project_id": 77, "iid": 8, "title": "Outside the target project"},
            ],
        }
        replies = []

        def transport(method, url, _headers, body, _timeout):
            path = url.removeprefix("https://gitlab.invalid")
            if method == "POST":
                self.assertEqual(path, thread + "/notes")
                replies.append(json.loads(body)["body"])
                return 201, json.dumps({"id": len(replies) + 100}).encode()
            return 200, json.dumps(responses[path]).encode()

        gitlab = GitLabClient("https://gitlab.invalid", "fixture-token", transport=transport)
        (self.tmp / "gitlab-mcp-token").write_text("unused fixture token")
        model = {"endpoint": "https://model.invalid", "model": "fixture", "context_tokens": 8192,
                 "output_tokens": 1024, "timeout": 0}
        config = make_config(executor_name="worker", allowed_projects=("98",), task_root=str(self.tmp / "issue-broker"), worker_settings={
            "projects": {"98": project},
            "backend": "opencode",
            "backends": {"opencode": {"type": "opencode", "model": model,
                                      "model_profiles": {"default": model, "alternate": {
                                          **model, "model": "alternate", "profile": "alternate"}}}},
        })
        release = self.tmp / ("a" * 40)
        release.mkdir()
        (release / "RELEASE_COMMIT").write_text(release.name)
        with mock.patch.multiple("real_agent.control_worker", WORKER_ROOT=release / "worker-root",
                                 trusted_path=mock.Mock(), verify_backend=mock.Mock(),
                                 worker_uid=mock.Mock(return_value=int(SETTINGS["WORKER_UID"])),
                                 SystemWorker=mock.Mock(return_value=self.unit),
                                 RuntimeClient=mock.Mock(return_value=self.client),
                                 GitLabClient=mock.Mock(return_value=gitlab),
                                 SETTINGS={**SETTINGS, "WORKER_REPOS": self.tmp / "issue-repos"}):
            executor = build_worker_executor(config, task_store=self.store)
        broker = executor.manager
        self.addCleanup(executor.close)

        def select(_selector, state, _questions, _timeout):
            self.assertFalse(state["merge_request"])
            return dict(base="discussion", cli="keep", model="alternate" if not state["has_discussion_history"] else "keep",
                        effort="keep", auto_effort="low",
                        action="gitlab", review_mode="inline")

        broker.task_router.decide = select
        ingress = Ingress(config, self.store, gitlab=gitlab)
        consumer = Worker(store=self.store, executor=executor, gitlab=gitlab, reconcile=False)
        self.child = (
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "prompt = json.load(sys.stdin)\n"
            "assert prompt['issue_context']['issue']['title'] == 'Issue title'\n"
            "mrs = prompt['issue_context']['related_merge_requests']\n"
            "assert mrs == [{'reference': '!8'}]\n"
            "assert not any(Path.cwd().iterdir())\n"
            "config = json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])\n"
            "assert 'mcp' not in config and config['permission'] == {'*': 'deny'}\n"
            "assert config['provider']['ra-alternate']['models']['model']['id'] == 'alternate'\n"
            "if prompt['current_goal'].endswith('follow up with new policy'):\n"
            "    assert '--session' not in sys.argv\n"
            "    assert [note['note_id'] for note in prompt['previous_notes']] == [1]\n"
            "elif prompt['current_goal'].endswith('follow up'):\n"
            "    assert sys.argv[sys.argv.index('--session') + 1] == 'ses_issue'\n"
            "    assert prompt['previous_notes'][0]['note_id'] == 1\n"
            "else:\n"
            "    assert '--session' not in sys.argv and not prompt['previous_notes']\n"
            "print(json.dumps(dict(type='text', sessionID='ses_issue', part=dict(text='Answer about !8\\n/close'))))\n"
            "print(json.dumps(dict(type='step_finish', part=dict(reason='stop'))))\n"
        )
        for note, body in ((1, "@real-agent use alternate and read the related MR"), (2, "@real-agent follow up"),
                           (3, "@real-agent follow up with new policy")):
            if note == 3:
                path = broker.directory(2) / "state.json"
                previous = broker.status(2)
                del previous["issue_references_only"]
                path.write_text(json.dumps(previous))
            event = note_payload(note_id=note, noteable_type="Issue", iid=1, project_path="lab/synthetic",
                                 discussion_id="thread", body=body)
            self.assertEqual(ingress.handle(headers(delivery=f"first-{note}"), encoded(event),
                                            "192.0.2.42")[1]["status"], "queued")
            self.assertEqual(ingress.handle(headers(delivery=f"retry-{note}"), encoded(event),
                                            "192.0.2.42")[1]["status"], "duplicate")
            self.assertTrue(consumer.process_one())
            task = self.store.get_task(note)
            self.assertEqual((task.state, task.reply_note_id), ("replied", note + 100), broker.status(note))
            self.assertEqual(broker.status(note)["result"]["executor_session_id"], "ses_issue")
            self.assertEqual(task.workspace_key, "98:Issue:1")
            self.assertIn("> /close", replies[-1])
        self.assertFalse(consumer.process_one())
        self.assertEqual(self.unit.start.call_args_list, [mock.call(self.key)] * 3)
        self.assertEqual(str(worker_path(self.key)), "98/issue-1")
        self.assertEqual(str(worker_path("98-mr-1")), "98/mr-1")
        self.assertNotEqual(worker_launch.unit_name(self.key), worker_launch.unit_name("98-mr-1"))
        with self.assertRaises(ValueError):
            mr_path(self.key)
        self.assertFalse((self.control / "workspace.json").exists())
        self.assertFalse((self.source / ".git").exists())
        self.assertEqual((mr_source / "main.c").read_text(), "unpublished MR edit")
        request = broker.status(2)["request"]
        replies_before_cleanup = replies[:]
        responses[prefix + "/issues/1"]["state"] = "closed"
        self.unit.activation.call.side_effect = [{"slots": ["issue-1"]}, {"bytes": 0}, {}]
        retention = Retention(self.store, broker, self.unit, gitlab, control_state=self.tmp)
        self.assertTrue(retention.run(project=98, issue=1, apply=True)["items"][0]["applied"])
        for call in (broker.artifact, broker.logs):
            with self.assertRaisesRegex(MaterialsExpired, "Issue ended"):
                call(2)
        self.assertEqual(broker.execute(request), broker.status(2)["result"])
        self.assertEqual(broker.status(2)["result"]["status"], "succeeded")
        self.assertEqual(replies, replies_before_cleanup)

    def test_issue_retention_protects_outbox_and_resumes_partial_cleanup_in_its_own_slot(self):
        identity = WorkspaceIdentity(98, "Issue", 1)
        worker_slot = self.tmp / "workspaces" / worker_path(identity.worker_key)
        runtime_slot = self.tmp / "environments" / worker_path(identity.worker_key)
        control_state = self.tmp / "control-state"
        channel = control_state / "channels" / worker_path(identity.worker_key)
        mr_slot = worker_slot.with_name("mr-1")
        for path in (worker_slot, runtime_slot, channel, mr_slot):
            path.mkdir(parents=True, mode=0o700)
            (path / "fixture").write_text("material")
        api = mock.Mock()
        api.issue_state.return_value = "opened"
        retention = Retention(self.store, self.backend, self.unit, api, control_state=control_state)
        project = self.backend.projects["98"]
        project["allow_issue_tasks"] = True
        config = make_config(executor_name="worker", allowed_projects=("98",),
                             worker_settings={"projects": self.backend.projects})
        event = note_payload(note_id=1, noteable_type="Issue", iid=1, project_path="lab/synthetic")
        self.assertEqual(Ingress(config, self.store).handle_payload(event)[1]["status"], "queued")
        task = self.store.get_task(1)
        retention.settled(task)
        self.assertEqual(retention.pending, {identity})

        self.unit.activation.call.side_effect = lambda operation, **_: {"slots": ["issue-1"]}

        def clean(apply=False):
            return retention.run(project=98, issue=1, apply=apply)["items"][0]

        self.assertIn("Issue is open", clean(True)["skip"])
        api.issue_state.return_value = "closed"
        self.assertIn("queued", clean(True)["skip"])
        self.assertEqual(self.store.claim_next(3).note_id, 1)
        self.assertIn("running", clean(True)["skip"])
        self.assertEqual(self.store.get_task(1).state, "running")
        self.assertTrue(self.store.begin_send(1, "prepared original reply", target="replied"))
        self.assertIn("sending", clean(True)["skip"])
        self.assertEqual(self.store.get_task(1).state, "sending")
        self.store.park_delivery(1, rejected=False)
        self.assertIn("unconfirmed reply", clean(True)["skip"])
        self.assertEqual(self.store.get_task(1).reply_body, "prepared original reply")
        self.store.complete_replied(1, 101, "ses_issue", reconciled=True)
        self.assertEqual(self.store.get_task(1).reply_note_id, 101)
        journal = self.backend.directory(1)
        journal.mkdir()
        (journal / "agent.stdout.log").write_text("fixture log")
        interrupt = True

        def activation(operation, *, key):
            nonlocal interrupt
            if operation == "inventory":
                self.assertEqual(key, "98")
                return {"slots": ["issue-1"]}
            self.assertEqual(key, identity.worker_key)
            if operation == "measure":
                return {"bytes": slot_files(worker_slot) + slot_files(runtime_slot)}
            self.assertEqual(operation, "retire")
            slot_files(worker_slot, apply=True)
            if interrupt:
                interrupt = False
                raise OSError("interrupted between slot owners")
            slot_files(runtime_slot, apply=True)

        self.unit.activation.call.side_effect = activation
        self.assertEqual(clean()["kind"], "Issue data")
        self.assertTrue(worker_slot.exists())
        self.assertIn("retry", clean(True)["skip"])
        self.assertFalse(worker_slot.exists())
        self.assertTrue(runtime_slot.exists())
        self.assertIsNotNone(self.store.get_session(task.session_key))
        self.assertEqual(retention.phase(identity.key), RETIRING)
        api.issue_state.side_effect = OSError("state unavailable")
        self.assertIn("could not be confirmed", clean(True)["skip"])
        self.assertEqual(retention.phase(identity.key), RETIRING)
        for settings in ({"allow_issue_tasks": False}, {"allow_issue_tasks": True, "merge_requests": [1]}):
            project.update(settings)
            api.reset_mock()
            with mock.patch.object(retention, "runtime", return_value={"keys": []}):
                self.assertEqual(retention.run(project=98, apply=True)["items"], [])
            with self.assertRaisesRegex(ValueError, "outside the enrolled scope"):
                clean(True)
            api.issue_state.assert_not_called()
            self.assertTrue(runtime_slot.exists())
        del project["merge_requests"]
        recheck = mock.Mock()
        self.assertEqual(Ingress(config, self.store, issue_recheck=recheck).handle_payload(
            note_payload(note_id=2, noteable_type="Issue", iid=1, project_path="lab/synthetic"))[1]["status"], "queued")
        recheck.assert_called_once_with(98, 1)
        self.assertIsNone(self.store.claim_next(3))
        api.issue_state.side_effect = ["closed", "opened"]
        self.assertIn("repaired slot", clean(True)["reason"])
        self.assertEqual(retention.phase(identity.key), CLEANED)
        self.assertFalse(runtime_slot.exists())
        self.assertFalse(channel.exists())
        self.assertTrue((journal / "agent.stdout.log").exists())
        self.assertIsNone(self.store.get_session(task.session_key))
        next_task = self.store.claim_next(3)
        self.assertEqual(next_task.note_id, 2)
        self.store.fail(2, "settled fixture")
        api.issue_state.side_effect = None
        api.issue_state.return_value = "closed"
        self.assertTrue(clean(True)["applied"])
        self.assertFalse(runtime_slot.exists())
        self.assertFalse(channel.exists())
        self.assertEqual((mr_slot / "fixture").read_text(), "material")
        self.assertEqual(self.store.get_task(1).reply_note_id, 101)
        self.assertIsNone(self.store.get_session(task.session_key))
        self.assertEqual({path.name for path in journal.iterdir()}, {"state.json"})
        self.assertEqual(retention.phase(identity.key), CLEANED)
        api.merge_request_state.assert_not_called()

    def test_orphan_issue_discovery_requires_targeted_recovery_and_idle_runtime(self):
        project = self.backend.projects["98"]
        project["allow_issue_tasks"] = True
        prefix = self.tmp / "control-state" / "channels" / "98"
        for name in ("issue-1-note-55", "mr-1", "issue-2"):
            (prefix / name).mkdir(parents=True, mode=0o700)
            (prefix / name / "fixture").touch()
        api = mock.Mock()
        api.issue_state.return_value = "closed"
        retention = Retention(self.store, self.backend, self.unit, api, control_state=prefix.parents[1])
        def activation(op, *, key):
            if op == "inventory":
                return {"slots": [p.name for p in prefix.iterdir() if p.name.startswith("issue-")]}
            return {"bytes": 0}
        self.unit.activation.call.side_effect = activation
        def clean(**flags):
            return retention.run(project=98, issue=1, apply=True, **flags)["items"][0]
        retention.runtime = mock.Mock(return_value={"keys": []})
        self.assertEqual([r["issue"] for r in retention.run(project=98, apply=True)["items"]], [1, 2])
        self.assertIn("orphan", clean()["skip"])
        api.issue_state.assert_not_called()
        with self.assertRaisesRegex(ValueError, "one project and Issue"):
            retention.run(project=98, apply=True, recover_orphan=True)
        retention.runtime.return_value = {"skip": "active Runtime lease"}
        self.assertIn("lease", clean(recover_orphan=True)["skip"])
        self.assertTrue((prefix / "issue-1-note-55").is_dir())
        self.unit.activation.call.assert_any_call("inventory", key="98")
        retention.runtime.return_value = {"bytes": 5}
        api.issue_state.side_effect = ["closed", "opened"]
        result = clean(recover_orphan=True)
        self.assertTrue(result["applied"], result)
        self.assertEqual(result["tasks"], 0)
        self.assertIn("repaired", result["reason"])
        self.assertFalse((prefix / "issue-1-note-55").exists())
        for name in ("issue-2", "mr-1"):
            self.assertTrue((prefix / name / "fixture").exists())

    def test_cross_fork_uses_source_objects_with_same_named_target_branch(self):
        self.retention_fixture()
        fork = Origin(self.tmp / "fork")
        shared = self.origin.head
        git("fetch", self.origin.url, self.origin.branch, cwd=fork.work)
        git("reset", "--hard", shared, cwd=fork.work)
        fork.commit({"fork-only": "from the fork"})
        git("push", "--force", fork.url, fork.branch, cwd=fork.work)
        mr = self.baseline(head_sha=fork.head, source_project_id=77, source_path="lab/fork",
                           source_remote=fork.url, base_sha=shared, start_sha=shared)
        source = WorkerBaseline.prepare(self.backend.repo_cache, self.identity(), mr, self.origin.url)
        self.assertEqual(source.repo.name, "77.git")
        self.assertIn("fork-only", git("diff", "--name-only", mr.base_sha, mr.head_sha, cwd=source.repo).stdout)
        bundle_dir = self.tmp / "verified-bundle"
        bundle_dir.mkdir()
        bundle = source.seed_bundle(bundle_dir)
        self.assertEqual(git("bundle", "list-heads", bundle, cwd=bundle_dir).stdout,
                         fork.head + " HEAD\n")
        self.backend.projects["98"].update(allow_forks=True, allow_developer_members=True, source_profile="large-review")
        membership = mock.Mock(return_value=True)
        self.backend.gitlab = mock.Mock(project_member_has_role=membership)
        self.child = ("import json,sys\nfrom pathlib import Path\n"
                      "assert Path('fork-only').read_text()=='from the fork'\n"
                      "assert json.load(sys.stdin)['merge_request']['source_project_id']==77\n"
                      "print(json.dumps(dict(type='text', sessionID='ses_source', part=dict(text='fork reviewed'))))\n"
                      "print(json.dumps(dict(type='step_finish', part=dict(reason='stop'))))\n")
        transport = RecordingTransport()
        gitlab = GitLabClient("https://gitlab.example.invalid", "fixture", transport=transport)
        config = make_config(allowed_projects=("98",), worker_settings={"projects": self.backend.projects})
        ingress = Ingress(config, self.store, gitlab=self.backend.gitlab)
        task = note_payload(note_id=1, project_id=98, project_path="lab/synthetic", iid=1,
                            discussion_id="target-thread", body="@real-agent what does fork-only contain in the source checkout?")
        self.assertEqual(ingress.handle_payload(task)[1]["status"], "queued")
        worker = Worker(store=self.store, executor=ControlWorkerExecutor(self.backend, lambda _: mr), gitlab=gitlab)
        self.assertTrue(worker.process_one())
        self.assertEqual(self.store.get_task(1).state, "replied")
        self.assertEqual([call.args for call in membership.call_args_list], [(98, 7), (98, 7)])
        self.assertIn("/projects/98/merge_requests/1/discussions/target-thread/notes", transport.requests[0]["url"])
        self.assertEqual(self.backend.artifact(1)["snapshot"]["head_sha"], fork.head)
        self.metadata.merge_request_state.return_value = "merged"
        self.assertEqual(self.mr_hook("merge")[1]["status"], "queued")
        self.assertTrue(self.retention.run(project=98, mr=1, apply=True)["items"][0]["applied"])
        self.assertFalse(self.source.exists())
        self.assertTrue(source.repo.is_dir())
        self.metadata.merge_request_state.assert_called_with(98, 1)

    def test_cross_fork_reads_only_the_target_mr_ref_and_checks_its_commit(self):
        self.retention_fixture()
        target_head = self.origin.head
        fork = Origin(self.tmp / "fork")
        git("fetch", self.origin.url, self.origin.branch, cwd=fork.work)
        git("reset", "--hard", target_head, cwd=fork.work)
        fork.commit({"fork-only": "published for review"})
        ref = "refs/merge-requests/1/head"
        mr = self.baseline(head_sha=fork.head, source_project_id=77, use_target_mr_ref=True,
                           base_sha=target_head, start_sha=target_head)
        git("push", self.origin.url, f"{target_head}:{ref}", cwd=fork.work)
        with self.assertRaisesRegex(WorkspaceBaselineError, "fetched ref disagrees"):
            WorkerBaseline.prepare(self.backend.repo_cache, self.identity(), mr, self.origin.url)
        git("push", self.origin.url, f"HEAD:{ref}", cwd=fork.work)
        self.backend.projects["98"].update(allow_forks=True, allow_developer_members=True, source_profile="large-review")

        def response(body):
            return 200, json.dumps(body).encode()

        member = response({"id": 7, "state": "active", "access_level": 30})
        transport = RecordingTransport([member, member, response({
            "target_project_id": 98, "source_project_id": 77, "iid": 1, "source_branch": self.origin.branch,
            "sha": fork.head, "diff_refs": {"head_sha": fork.head, "base_sha": target_head, "start_sha": target_head},
        })])
        self.backend.gitlab = GitLabClient("https://gitlab.example.invalid", "fixture", transport=transport)
        config = make_config(allowed_projects=("98",), worker_settings={"projects": self.backend.projects})
        ingress = Ingress(config, self.store, gitlab=self.backend.gitlab)
        task = note_payload(note_id=1, project_id=98, project_path="lab/synthetic", iid=1,
                            discussion_id="target-thread", body="@real-agent what does fork-only contain in the source checkout?")
        self.child = ("import json,sys\nfrom pathlib import Path\n"
                      "assert Path('fork-only').read_text()=='published for review'\n"
                      "assert json.load(sys.stdin)['merge_request']['source_project_id']==77\n"
                      "print(json.dumps(dict(type='text', sessionID='ses_target', part=dict(text='fork reviewed'))))\n"
                      "print(json.dumps(dict(type='step_finish', part=dict(reason='stop'))))\n")
        self.assertEqual(ingress.handle_payload(task)[1]["status"], "queued")
        self.consumer.executor = ControlWorkerExecutor(self.backend)
        self.assertTrue(self.consumer.process_one())
        self.assertEqual(self.store.get_task(1).state, "replied")
        self.assertEqual([req["url"].split("/api/v4/")[1] for req in transport.requests],
                         ["projects/98/members/all/7"] * 2 + ["projects/98/merge_requests/1"])
        self.assertEqual(self.backend.artifact(1)["snapshot"]["head_sha"], fork.head)
        self.assertFalse(self.backend.repo_cache.repo_path(77).exists())
        repo = self.backend.repo_cache.repo_path(98)
        self.assertEqual(git("for-each-ref", "--format=%(refname)", "refs/heads", cwd=repo).stdout, "")
        self.assertEqual(len(self.transport.requests), 1)
        self.assertTrue(self.transport.requests[0]["url"].endswith("/projects/98/merge_requests/1/discussions/target-thread/notes"))
        self.metadata.merge_request_state.return_value = "merged"
        cleaned = self.retention.run(project=98, mr=1, apply=True)["items"][0]
        self.assertTrue(cleaned.get("applied"), cleaned)
        self.assertFalse(self.source.exists())
        self.assertTrue(repo.is_dir())

    def test_cross_fork_review_artifact_returns_verified_logs_and_no_source_checkout(self):
        self.route_as(self.backend, "review")
        base = self.origin.head
        head = self.origin.commit({"fork-only": "from the target MR ref"})
        git("push", self.origin.url, "HEAD:refs/merge-requests/1/head", cwd=self.origin.work)
        self.assertEqual(self.origin.branch_head(self.origin.branch), base)
        self.backend.projects["98"]["allow_forks"] = True
        mr = self.baseline(head_sha=head, source_project_id=77, use_target_mr_ref=True,
                           base_sha=base, start_sha=base)
        request = self.request()
        request["baseline"] = asdict(mr)
        request["task"]["body"] = "Please review this MR"
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        self.child = (
            "import json, sys\nfrom pathlib import Path\n"
            "assert Path('source/fork-only').read_text() == 'from the target MR ref'\n"
            "role = json.load(sys.stdin)['role']\n"
            "answer = {'decisions' if role == 'adjudicator' else 'findings': [], 'limitations': []}\n"
            "print(json.dumps(dict(type='text', sessionID='ses_role', part=dict(text=json.dumps(answer)))))\n"
            "print(json.dumps(dict(type='step_finish', part=dict(reason='stop'))))\n")
        result = self.backend.execute(request)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(result["metadata"]["mr_review"]["status"], "complete", result)
        self.assertEqual(result["metadata"]["mr_review"]["diff_refs"]["head_sha"], head)
        self.assertFalse(self.backend.repo_cache.repo_path(77).exists())
        self.assertFalse(any(self.source.iterdir()))
        preview = self.backend.artifact(1)
        for key in ("snapshot", "patch", "manifest", "evidence"):
            self.assertIsNone(preview[key])
        self.assertEqual(set(preview["query_logs"]), {"agent.stdout.log", "agent.stderr.log"})
        with self.assertRaisesRegex(ValueError, "no source artifact"):
            self.backend.artifact(1, member="source.tar")
        (self.backend.directory(1) / "agent.stdout.log").write_text("changed")
        with self.assertRaisesRegex(ValueError, "evidence verification failed"):
            self.backend.artifact(1)

    def test_developer_access_revoked_in_queue_never_prepares_source(self):
        self.backend.projects["98"]["allow_developer_members"] = True
        membership = mock.Mock(side_effect=[True, False])
        self.backend.gitlab = mock.Mock(project_member_has_role=membership)
        config = make_config(allowed_projects=("98",), worker_settings={"projects": self.backend.projects})
        ingress = Ingress(config, self.store, gitlab=self.backend.gitlab)
        payload = note_payload(note_id=1, project_id=98, project_path="lab/synthetic", iid=1)
        self.assertEqual(ingress.handle_payload(payload)[1]["status"], "queued")
        baseline = mock.Mock()
        transport = RecordingTransport()
        gitlab = GitLabClient("https://git.invalid", "fixture", transport=transport)

        worker = Worker(store=self.store, executor=ControlWorkerExecutor(self.backend, baseline), gitlab=gitlab)
        self.assertTrue(worker.process_one())
        self.assertEqual(self.store.get_task(1).state, "failed")
        self.assertEqual([call.args for call in membership.call_args_list], [(98, 7), (98, 7)])
        self.assertIn("Developer", json.loads(transport.requests[0]["body"])["body"])
        baseline.assert_not_called()
        self.unit.start.assert_not_called()
        self.assertFalse(self.backend.directory(1).exists())

    def diagnostics(self, note=1):
        directory = self.backend.directory(note)
        return [json.loads(line.removeprefix("RA_WORKER ")) for line in
                (directory / "agent.stderr.log").read_text().splitlines() if line.startswith("RA_WORKER ")]

    def test_noisy_git_and_session_probe_preserve_native_restart_event(self):
        wrappers = self.tmp / "commands"
        wrappers.mkdir()
        real_git = shutil.which("git")
        git("bundle", "create", str(self.control / "seed.bundle"), "HEAD", cwd=self.origin.work)
        # Simulate commands that warn on thousands of paths before the CLI starts.
        noisy = "import os, sys\nos.write(2, b'fixture warning' * 8000 + b'\\n')\n"
        shim = wrappers / "git"
        shim.write_text(f"#!{sys.executable}\n" + noisy + f"os.execv({real_git!r}, ['git', *sys.argv[1:]])\n")
        shim.chmod(0o700)
        cli = wrappers / "opencode"
        cli.write_text(f"#!{sys.executable}\nimport sys\nif sys.argv[1] == 'session':\n"
                       "    sys.stderr.write('session warning' * 8000)\n    print('[]')\n"
                       "else:\n    assert '--session' not in sys.argv\n    sys.stdin.read()\n")
        cli.chmod(0o700)
        log = self.control / "worker.stderr"
        env = {**os.environ, "PATH": str(wrappers) + os.pathsep + os.environ["PATH"],
               "RA_CONTROL": str(self.control), "RA_OPENCODE": str(cli),
               "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
        for initialize in (True, False):
            with self.subTest(initialize=initialize):
                spec = {"initialize": initialize, "base": self.origin.head, "adapter": "opencode", "goal": "fixture",
                        "model": {"endpoint": "https://model.invalid", "model": "fixture", "context_tokens": 1024,
                                  "output_tokens": 128, "timeout": 0},
                        "continuation": {"previous_adapter": "opencode", "session": "ses_missing"}}
                (self.control / "request.json").write_text(json.dumps(spec))
                with log.open("wb") as stream:
                    subprocess.run([sys.executable, "-B", "-m", "real_agent.worker_runner"],
                                   cwd=self.source, env=env, stderr=stream, check=True, timeout=10)
                start = runner_start_events(log)[-1]
                self.assertEqual((start["stage"], start["backend"], start["resumed"]),
                                 ("AGENT_STARTED", "opencode", False))
                self.assertLess(log.stat().st_size, 65536)

    def test_runner_refuses_unrelated_history_before_cli(self):
        source = self.origin.work
        orphan = git("commit-tree", "HEAD^{tree}", "-m", "unrelated history", cwd=source).stdout.strip()
        base = self.origin.head
        git("update-ref", "HEAD", orphan, base, cwd=source)
        (self.control / "request.json").write_text(json.dumps(
            {"initialize": False, "base": base, "adapter": "opencode", "goal": "fixture"}))
        result = subprocess.run([sys.executable, "-B", "-m", "real_agent.worker_runner"],
                                cwd=source, env={**os.environ, "RA_CONTROL": str(self.control),
                                                 "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        records = [json.loads(line.removeprefix("RA_WORKER ")) for line in result.stderr.splitlines()
                   if line.startswith("RA_WORKER ")]
        self.assertEqual(records[-1]["failed_stage"], "baseline")
        self.assertNotIn("AGENT_STARTED", [entry["stage"] for entry in records])
        self.assertEqual(git("rev-parse", "HEAD", cwd=source).stdout.strip(), orphan)

    def test_worker_uses_mr_seed_and_preserves_v1_evidence_without_control_worktree(self):
        head = self.origin.new_branch("mr-source", {"deleted.txt": "removed later\n", ".gitignore": "ignored.bin\n"})
        baseline = self.baseline(branch="mr-source", head_sha=head)
        self.child = r"""
from pathlib import Path
Path("main.c").write_bytes(b"without newline\r")
Path("deleted.txt").unlink()
Path("README.md").chmod(0o755)
Path("untracked.txt").write_bytes(b"new source")
Path("ignored.bin").write_bytes(b"\x00\xff")
print('{"type":"text","part":{"text":"first reply"}}')
print('{"type":"step_finish","part":{"reason":"stop"}}')
"""
        def stop(operation, **_):
            self.assertEqual(operation, "stop")
            self.observed.update(ActiveState="inactive", SubState="dead")

        self.unit.activation.call.side_effect = stop
        request = self.request()
        request["baseline"] = asdict(baseline)
        trace = self.tmp / "seed-git-trace.jsonl"
        with mock.patch.dict(os.environ, {"GIT_TRACE2_EVENT": str(trace), "GIT_TRACE2_CONFIG_PARAMS": "pack.threads",
                                          "GIT_CONFIG_GLOBAL": "/dev/null"}):
            result = self.backend.execute(request)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(self.backend.status(1)["evidence_source"], "worker")
        events = [json.loads(line) for line in trace.read_text().splitlines()]
        limited = {event["sid"] for event in events if event["event"] == "def_param"
                   and event["param"] == "pack.threads" and event["value"] == "1"}
        commands = {event["hierarchy"] for event in events if event["event"] == "cmd_name" and event["sid"] in limited}
        self.assertTrue({"bundle/pack-objects", "fetch/index-pack"}.issubset(commands), commands)

        cache = self.backend.root / "repos/98.git"
        self.assertEqual(git("symbolic-ref", "HEAD", cwd=cache).stdout.strip(), "refs/heads/main")
        self.assertNotEqual(git("rev-parse", "HEAD", cwd=cache).stdout.strip(), head)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.source).stdout.strip(), head)
        self.assertEqual(git("rev-parse", "HEAD^", cwd=self.source).stdout, git("rev-parse", head + "^", cwd=cache).stdout)
        git("fsck", "--strict", "--no-reflogs", head, cwd=self.source)
        tree = git("rev-parse", "HEAD^{tree}", cwd=self.source).stdout
        self.assertEqual(tree, git("rev-parse", head + "^{tree}", cwd=cache).stdout)
        self.assertFalse((cache / "worktrees").exists())
        self.assertFalse((self.backend.root / "workspaces").exists())
        self.assertFalse((self.backend.root / "workspaces.sqlite3").exists())
        self.assertFalse((self.control / "seed.bundle").exists())
        self.assertEqual(git("rev-parse", "refs/real-agent/baselines/" + head, cwd=cache).stdout.strip(), head)
        self.assertEqual(self.compute.created, 0)

        archive_path = self.backend.directory(1)
        before_index = (self.source / ".git/index").read_bytes()
        artifact = self.backend.artifact(1)
        self.assertIn("deleted file mode 100644", artifact["patch"])
        self.assertIn("new mode 100755", artifact["patch"])
        self.assertIn("GIT binary patch", artifact["patch"])
        self.assertEqual(artifact["manifest"]["deleted"],
                         [{"path": "deleted.txt", "size": 14, "sha256": evidence.sha(b"removed later\n")}])
        with tarfile.open(archive_path / "source.tar") as tar:
            self.assertEqual(tar.extractfile("main.c").read(), b"without newline\r")
            self.assertEqual(tar.extractfile("untracked.txt").read(), b"new source")
            self.assertEqual(tar.extractfile("ignored.bin").read(), b"\x00\xff")
            self.assertEqual(tar.getmember("README.md").mode, 0o755)

        # Compare the expanded-worktree v1 writer for the same captured bytes.
        comparison_tree = self.ensure(baseline=baseline).paths.src
        legacy = self.tmp / "legacy" / "note-1"
        legacy.mkdir(parents=True)
        snapshot, binding = evidence.freeze(self.manager, self.identity(), legacy, captured=stable_capture(self.source))
        for name in ("source.tar", "changes.patch", "evidence.json"):
            self.assertEqual((archive_path / name).read_bytes(), (legacy / name).read_bytes(), name)
        self.assertEqual((self.source / ".git/index").read_bytes(), before_index)
        git("apply", "--binary", str(archive_path / "changes.patch"), cwd=comparison_tree)
        self.assertEqual(stable_capture(comparison_tree), (archive_path / "source.tar").read_bytes())

        old = self.backend.status(1)
        old.pop("evidence_source")
        old.update(snapshot=snapshot, evidence=binding)
        (archive_path / "state.json").write_text(json.dumps(old))
        interrupted = self.backend.directory(3)
        interrupted.mkdir()
        (interrupted / "state.json").write_text(json.dumps({
            "status": "preparing", "request": self.request(3)
        }))
        factory = self.backend.factory
        self.backend.close()
        self.backend = self.broker(factory, worker_workspace=True)
        self.unit.start.reset_mock()
        self.assertEqual(self.backend.status(3)["status"], "interrupted")
        self.assertEqual(self.backend.execute(request), result)
        self.unit.start.assert_not_called()
        self.assertEqual(self.backend.artifact(1)["manifest"], artifact["manifest"])
        self.assertEqual(self.backend.artifact(1)["scope"], "frozen MR evidence; source provenance not recorded")
        raw_member = self.backend.artifact(1, member="source.tar")["data_base64"]
        self.assertEqual(raw_member, base64.b64encode((legacy / "source.tar").read_bytes()).decode())

        self.child = r"""
from pathlib import Path
assert Path("untracked.txt").read_bytes() == b"new source"
assert Path("ignored.bin").read_bytes() == b"\x00\xff"
Path("untracked.txt").write_bytes(b"newer content")
print('{"type":"text","part":{"text":"second reply"}}')
print('{"type":"step_finish","part":{"reason":"stop"}}')
"""
        followup = self.request(2)
        followup["baseline"] = request["baseline"]
        followup["prior"] = {"workspace_note": 1, "discussion_notes": []}
        followup["task"]["body"] = "Continue the previous task"
        result = self.backend.execute(followup)
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(self.backend.artifact(1)["manifest"], artifact["manifest"])
        self.assertIn("+newer content", self.backend.artifact(2)["patch"])
        self.assertFalse((self.backend.root / "workspaces").exists())

    def test_plain_comments_use_verified_shared_files_and_only_confirmed_discussion_turns(self):
        config = make_config(allowed_projects=("lab/synthetic",))
        ingress = Ingress(config, self.store)
        gitlab = GitLabClient("https://gitlab.example.invalid", "fixture", transport=RecordingTransport())
        worker = Worker(store=self.store, executor=ControlWorkerExecutor(self.backend, lambda _: self.baseline()),
                        gitlab=gitlab)
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        def note(number, thread, goal):
            payload = note_payload(note_id=number, project_path="lab/synthetic", iid=1,
                                   discussion_id=thread, body="@real-agent " + goal)
            self.assertEqual(ingress.handle_payload(payload)[1]["status"], "queued")
            self.assertTrue(worker.process_one())
            return self.store.get_task(number)

        def respond(session, python):
            self.child = ("import json,sys\nfrom pathlib import Path\nprompt=sys.stdin.read()\n" + python +
                          f"\nprint(json.dumps(dict(type='text',sessionID='{session}',part=dict(text='reply-{session}'))))" +
                          "\nprint(json.dumps(dict(type='step_finish',part=dict(reason='stop'))))\n")

        respond("ses_A", "Path('shared').write_text('first')")
        self.assertEqual(note(1, "thread-a", "goal-A").state, "replied")
        respond("ses_B", "assert Path('shared').read_text()=='first'; assert 'goal-A' not in prompt; "
                "assert '--session' not in sys.argv; Path('shared').write_text('second')")
        self.assertEqual(note(2, "thread-b", "goal-B").state, "replied")
        respond("ses_A", "assert Path('shared').read_text()=='second'; assert 'goal-A' in prompt "
                "and 'reply-ses_A' in prompt and 'goal-C' in prompt and 'goal-B' not in prompt; "
                "assert sys.argv[sys.argv.index('--session')+1]=='ses_A'")
        self.assertEqual(note(3, "thread-a", "goal-C").state, "replied")
        self.assertEqual(self.backend.status(3)["context_note_ids"], [1])
        self.assertEqual(self.backend.status(3)["request"]["prior"]["workspace_note"], 2)

        old_patch = (self.backend.directory(3) / "changes.patch").read_bytes()
        (self.backend.directory(1) / "changes.patch").unlink()
        with self.assertRaisesRegex(ValueError, "frozen evidence verification failed"):
            self.backend.artifact(1)
        (self.backend.directory(1) / "state.json").write_text("{bad journal")
        self.backend.recover()
        (self.source / "shared").write_text("unexpected change")
        respond("ses_A", "assert Path('shared').read_text()=='unexpected change'; "
                "assert json.loads(prompt)['workspace_update']['preexisting_source_changes']; "
                "assert 'goal-C' in prompt and 'goal-A' not in prompt")
        self.assertEqual(note(4, "thread-a", "goal-D").state, "replied")
        self.assertEqual(self.backend.status(4)["evidence_source"], "worker")
        self.assertEqual(json.loads((self.control / "workspace.json").read_text())["note"], 4)
        self.assertEqual((self.backend.directory(3) / "changes.patch").read_bytes(), old_patch)
        self.assertEqual(self.unit.start.call_count, 4)
        self.assertEqual(self.compute.created, 0)

    def test_verified_worker_workspace_advances_with_commits_staging_and_untracked_files(self):
        config = make_config(allowed_projects=("lab/synthetic",))
        ingress = Ingress(config, self.store)
        gitlab = GitLabClient("https://gitlab.example.invalid", "fixture", transport=RecordingTransport())
        worker = Worker(store=self.store, executor=ControlWorkerExecutor(self.backend, lambda _: self.baseline()),
                        gitlab=gitlab)
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        answer = ("\nimport json\n"
                  "print(json.dumps(dict(type='text',sessionID='ses_A',part=dict(text='done'))))\n"
                  "print(json.dumps(dict(type='step_finish',part=dict(reason='stop'))))\n")
        previous = self.origin.head
        self.child = ("import os,subprocess\nfrom pathlib import Path\n"
                      "Path('local').write_text('committed')\n"
                      "subprocess.run(['git','add','local'],check=True)\n"
                      "subprocess.run(['git','-c','user.name=Fixture','-c','user.email=a@b','commit','-qm','local'],check=True)\n"
                      "Path('staged').write_text('staged')\n"
                      "subprocess.run(['git','add','staged'],check=True)\n"
                      "Path('untracked').write_text('untracked')\n") + answer
        def note(number, state="replied"):
            payload = note_payload(note_id=number, project_path="lab/synthetic", iid=1, discussion_id="thread",
                                   body="@real-agent continue working")
            self.assertEqual(ingress.handle_payload(payload)[1]["status"], "queued")
            self.assertTrue(worker.process_one())
            self.assertEqual(self.store.get_task(number).state, state, self.backend.status(number))
        note(1)
        local_head = git("rev-parse", "HEAD", cwd=self.source).stdout.strip()
        self.assertNotEqual(local_head, previous)
        self.origin.commit({"upstream": "new version"})
        self.origin.push()
        self.child = ("from pathlib import Path\n"
                      "assert [Path(p).read_text() for p in ('upstream','local','staged','untracked')]"
                      "==['new version','committed','staged','untracked']\n") + answer
        note(2)
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.source).stdout.strip(), self.origin.head)
        rescue = "refs/real-agent/advance/note-2/head"
        self.assertEqual(git("rev-parse", rescue, cwd=self.source).stdout.strip(), local_head)
        self.assertEqual(json.loads((self.control / "workspace.json").read_text())["base"], self.origin.head)
        self.assertFalse((self.backend.directory(2) / "WORKSPACE-REVIEW.json").exists())
        self.assertIn("untracked", self.backend.artifact(2)["patch"])
        self.assertNotIn("new version", self.backend.artifact(2)["patch"])
        self.assertEqual(self.backend.artifact(1)["snapshot"]["head_sha"], previous)

        self.origin.commit({"upstream": "next version"})
        self.origin.push()
        self.child = "raise SystemExit(1)\n"
        note(3, "failed")
        result = self.backend.status(3)["result"]
        self.assertEqual(result["status"], "failed")
        self.assertTrue(result["metadata"]["workspace_verified"])
        self.assertEqual(json.loads((self.control / "workspace.json").read_text())["note"], 3)
        self.assertFalse((self.backend.directory(3) / "WORKSPACE-REVIEW.json").exists())

        self.origin.commit({"upstream": "latest version"})
        self.origin.push()
        self.child = ("import subprocess\n"
                      "subprocess.run(['git','-c','user.name=Fixture','-c','user.email=a@b',"
                      "'commit','-qm','local after update'],check=True)\n") + answer
        note(4)
        self.assertNotEqual(git("rev-parse", "HEAD", cwd=self.source).stdout.strip(), self.origin.head)
        self.assertEqual(json.loads((self.control / "workspace.json").read_text())["base"], self.origin.head)
        self.assertFalse((self.backend.directory(4) / "WORKSPACE-REVIEW.json").exists())
        self.child = answer
        note(5)

    def test_open_reviews_leave_first_slot_empty_and_preserve_conflicting_work_and_session(self):
        base = self.origin.head
        self.origin.commit({"main.c": "old source\n"})
        self.origin.push()
        self.backend.projects["98"]["source_profile"] = "large-review"
        factory = self.backend.factory

        def review_project(manager, jobs):
            executor = factory(manager, jobs)
            executor.source_profile = "large-review"
            return executor

        self.backend.factory = review_project
        self.route_as(self.backend, lambda body: "review" if body == "@real-agent 请审查这个 MR" else "task")
        self.unit.paths.side_effect = [FileNotFoundError(), (self.control, self.source)]
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        ingress = Ingress(make_config(allowed_projects=("lab/synthetic",), dry_run=True), self.store)
        consumer = Worker(store=self.store, executor=ControlWorkerExecutor(
            self.backend, lambda _: self.baseline(base_sha=base, start_sha=base)), gitlab=None, dry_run=True)

        def note(number, body):
            event = note_payload(note_id=number, project_path="lab/synthetic", iid=1, discussion_id="thread", body=body)
            self.assertEqual(ingress.handle_payload(event)[1]["status"], "queued")
            self.assertTrue(consumer.process_one())
            self.assertEqual(self.store.get_task(number).state, "simulated", self.backend.status(number))

        def review_cli(expected):
            return ("import json, os, sys\nfrom pathlib import Path\n"
                    "request = json.loads((Path(os.environ['RA_CONTROL']) / 'request.json').read_text())\n"
                    "assert request['query_only'] and not request['initialize'] and 'advance' not in request\n"
                    "assert '--session' not in sys.argv\n"
                    f"assert Path('source/main.c').read_text() == {expected!r}\n"
                    "role = json.load(sys.stdin)['role']\n"
                    "answer = {'decisions' if role == 'adjudicator' else 'findings':[], 'limitations':[]}\n"
                    "print(json.dumps(dict(type='text',sessionID='ses_role',part=dict(text=json.dumps(answer)))))\n"
                    "print(json.dumps(dict(type='step_finish',part=dict(reason='stop'))))\n")

        self.child = review_cli("old source\n")
        with mock.patch.object(self.backend, "reinitialize_missing_workspace", side_effect=AssertionError):
            note(1, "@real-agent 请审查这个 MR")
        self.unit.paths.side_effect = None
        self.unit.activation.call.assert_any_call("prepare", key=self.key)
        self.assertFalse(any(self.source.iterdir()))
        self.assertFalse((self.control / "workspace.json").exists())

        ordinary = ("print('{\"type\":\"text\",\"sessionID\":\"ses_native\",\"part\":{\"text\":\"done\"}}')\n"
                    "print('{\"type\":\"step_finish\",\"part\":{\"reason\":\"stop\"}}')\n")
        self.child = ("import subprocess\nfrom pathlib import Path\nPath('main.c').write_text('local edit\\n')\n"
                      "subprocess.run(['git','add','main.c'],check=True)\n" + ordinary)
        note(2, "@real-agent make our local change")
        pointer = (self.control / "workspace.json").read_bytes()
        original = git("rev-parse", "HEAD", cwd=self.source).stdout.strip()
        before_index = (self.source / ".git/index").read_bytes()
        self.origin.commit({"main.c": "conflicting upstream change\n", "generated.txt": "a" * (2 * 1024**2 + 1)})
        self.origin.push()
        self.child = review_cli("conflicting upstream change\n")
        with mock.patch.object(self.backend, "reinitialize_missing_workspace", side_effect=AssertionError):
            for n in (3, 4):
                note(n, "@real-agent 请审查这个 MR")
                journal = self.backend.status(n)
                self.assertTrue(journal["result"]["metadata"]["review_baseline_verified"])
                self.assertEqual(journal["result"]["metadata"]["mr_review"]["status"], "partial")
                self.assertFalse(journal["result"]["metadata"]["workspace_verified"])
                self.assertTrue(journal["query_logs"])
                self.assertNotIn("workspace_reinitialized", journal)
                self.assertFalse((self.backend.directory(n) / "source.tar").exists())
                self.assertFalse((self.backend.directory(n) / "WORKSPACE-REVIEW.json").exists())
        self.assertEqual((self.control / "workspace.json").read_bytes(), pointer)
        self.assertEqual((self.source / ".git/index").read_bytes(), before_index)
        self.assertEqual((self.source / "main.c").read_text(), "local edit\n")
        self.assertEqual(git("rev-parse", "HEAD", cwd=self.source).stdout.strip(), original)
        self.assertEqual(git("for-each-ref", "refs/real-agent/advance", cwd=self.source).stdout, "")
        # A subsequent change against the new baseline retains the native session
        # and resolves the conflict through the normal workspace-advance path.
        self.child = ("import json, subprocess, sys\nfrom pathlib import Path\n"
                      "assert sys.argv[sys.argv.index('--session')+1] == 'ses_native'\n"
                      "task=json.load(sys.stdin)\nassert task['workspace_update']['apply_conflict']\n"
                      "assert [p['note_id'] for p in task['previous_notes']] == [3,4]\n"
                      "Path('main.c').write_text('resolved\\n')\n"
                      "subprocess.run(['git','add','main.c'],check=True)\n" + ordinary)
        note(5, "@real-agent continue making the change")
        self.assertEqual(json.loads((self.control / "workspace.json").read_text())["note"], 5)

    def test_insufficient_review_pack_space_does_not_block_workspace(self):
        self.route_as(self.backend, "review")
        request = self.request()
        request["task"]["body"] = "@real-agent 请审查这个 MR"
        request["baseline"].update(base_sha=self.origin.head, start_sha=self.origin.head)
        with mock.patch("real_agent.worker_baseline.available_storage", return_value=0):
            result = self.backend.execute(request)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["metadata"]["admission_reason"], "review_object_storage")
        self.assertFalse(result["metadata"].get("cleanup_blocked"))
        self.assertFalse(self.backend.blocked_workspaces)
        self.assertFalse(any(self.control.iterdir()))
        self.unit.start.assert_not_called()

    def test_review_pack_timeout_releases_only_confirmed_clean_workspace(self):
        self.route_as(self.backend, "review")
        request = self.request()
        request["task"]["body"] = "@real-agent 请审查这个 MR"
        request["baseline"].update(base_sha=self.origin.head, start_sha=self.origin.head)
        real_git = self.backend.repo_cache._git

        def timeout(command, **kwargs):
            if "pack-objects" in command:
                raise WorkspaceGitError(command, -1, "timed out after 60s")
            return real_git(command, **kwargs)

        with mock.patch.object(self.backend.repo_cache, "_git", side_effect=timeout):
            clean = self.backend.execute(request)
            self.assertEqual(clean["metadata"]["admission_reason"], "review_objects_unavailable")
            self.assertFalse(clean["metadata"].get("cleanup_blocked"))
            self.assertFalse(self.backend.blocked_workspaces)
            self.assertFalse(any(self.control.iterdir()))
            self.assertFalse((self.backend.directory(1) / "EXECUTION-REVIEW.json").exists())
            request["task"]["note_id"] = 2
            with mock.patch("real_agent.worker_baseline.retire_review_objects", side_effect=OSError("busy")):
                uncertain = self.backend.execute(request)
            self.assertTrue(uncertain["metadata"]["cleanup_blocked"])
            self.assertIn(self.identity().key, self.backend.blocked_workspaces)
            self.assertTrue((self.control / "review-objects-note-2").exists())
            self.assertTrue((self.backend.directory(2) / "EXECUTION-REVIEW.json").exists())
        self.unit.start.assert_not_called()

    def test_advance_preserves_conflicting_both_versions_for_the_agent(self):
        ingress = Ingress(make_config(allowed_projects=("lab/synthetic",), dry_run=True), self.store)
        worker = Worker(store=self.store, executor=ControlWorkerExecutor(self.backend, lambda _: self.baseline()),
                        gitlab=None, dry_run=True)
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        answer = ("\nimport json\n"
                  "print(json.dumps(dict(type='text',sessionID='ses_root',part=dict(text='resolved'))))\n"
                  "print(json.dumps(dict(type='step_finish',part=dict(reason='stop'))))\n")

        def note(number):
            payload = note_payload(note_id=number, project_path="lab/synthetic", iid=1, discussion_id="thread",
                                   body="@real-agent reconcile the conflicting change")
            self.assertEqual(ingress.handle_payload(payload)[1]["status"], "queued")
            self.assertTrue(worker.process_one())
            self.assertEqual(self.store.get_task(number).state, "simulated", self.backend.status(number))

        self.child = ("import subprocess\nfrom pathlib import Path\nPath('main.c').write_text('agent change\\n')\n"
                      "subprocess.run(['git','add','main.c'],check=True)\n") + answer
        note(1)
        self.origin.commit({"main.c": "upstream change\n"})
        self.origin.push()
        self.child = ("import json,subprocess,sys\nfrom pathlib import Path\n"
                      "update=json.load(sys.stdin)['workspace_update']\n"
                      "assert update['apply_conflict'] and not update['staging_preserved']\n"
                      "path=Path('main.c')\n"
                      "assert 'upstream change' in path.read_text() and 'agent change' in path.read_text()\n"
                      "path.write_text('resolved source\\n')\n"
                      "subprocess.run(['git','add','main.c'],check=True)\n") + answer
        note(2)
        self.assertIn("resolved source", self.backend.artifact(2)["patch"])
        saved = "refs/real-agent/advance/note-2/changes:main.c"
        self.assertEqual(git("show", saved, cwd=self.source).stdout, "agent change\n")
        self.assertEqual(git("show", saved.replace(":", "^2:"), cwd=self.source).stdout, "agent change\n")

    def test_unresolved_conflict_never_publishes_success_or_advances_pointer(self):
        answer = """print('{"type":"text","part":{"text":"conflict observed"}}')
print('{"type":"step_finish","part":{"reason":"stop"}}')
"""
        self.child = "from pathlib import Path\nPath('main.c').write_text('local change\\n')\n" + answer
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        self.assertEqual(self.backend.execute(self.request())["status"], "succeeded")
        pointer = (self.control / "workspace.json").read_bytes()
        self.origin.commit({"main.c": "upstream change\n"})
        self.origin.push()
        self.child = answer
        start = self.unit.start.side_effect

        def misreports_success(key):
            start(key)
            self.assertEqual(self.observed["ExecMainStatus"], "1")
            self.observed.update(ActiveState="active", SubState="exited", Result="success", ExecMainStatus="0")

        self.unit.start.side_effect = misreports_success
        request = self.request()
        request["task"]["note_id"] = 2
        outcome = self.backend.execute(request)
        self.assertEqual(outcome["status"], "failed")
        self.assertTrue(outcome["metadata"]["review_required"])
        stages = {event["stage"]: event for event in self.diagnostics(2)}
        self.assertEqual(stages["AGENT_EXITED"]["returncode"], 0)
        self.assertEqual(stages["WORKER_EXITED"]["exit_code"], 1)
        self.assertTrue(git("ls-files", "--unmerged", cwd=self.source).stdout)
        self.assertEqual((self.control / "workspace.json").read_bytes(), pointer)
        self.assertTrue((self.backend.directory(2) / "WORKSPACE-REVIEW.json").exists())

    def retention_fixture(self):
        control_state = self.tmp / "control-state"
        self.control = control_state / "channels/98/mr-1"
        self.source = self.tmp / "worker-slot/repo"
        self.build = self.tmp / "runtime-data/98/mr-1/build"
        for path in (self.control, self.source, self.build):
            path.mkdir(parents=True, mode=0o700)
        self.runtime.environments.close()
        self.runtime.environments = Environments(self.runtime, self.compute, watch=False,
                                                shared_workspaces=self.tmp, data_root=self.tmp / "runtime-data")
        self.addCleanup(self.runtime.environments.close)

        def paths(_):
            self.source.stat()
            return self.control, self.source

        def activation(operation, *, key):
            self.assertEqual(key, self.key)
            if operation == "prepare":
                for path in (self.control, self.source, self.build):
                    path.mkdir(parents=True, mode=0o700, exist_ok=True)
            elif operation in ("measure", "retire"):
                return {"bytes": slot_files(self.source.parent, apply=operation == "retire")}
            elif operation == "check-absent":
                if any(path.exists() for path in (self.source.parent, self.control, self.build.parent)):
                    raise ValueError("fixture slot is partially present")
            elif operation == "stop":
                self.observed.update(ActiveState="inactive", SubState="dead")

        self.unit.paths.side_effect = paths
        self.unit.needs_repo = mock.Mock(return_value=False)
        self.unit.activation.call.side_effect = activation
        self.metadata = mock.Mock()
        self.metadata.merge_request_state.return_value = "opened"
        self.when = datetime.now(timezone.utc)
        self.retention = Retention(self.store, self.backend, self.unit, self.metadata, control_state=control_state)
        self.ingress = Ingress(make_config(allowed_projects=("lab/synthetic",)), self.store,
                               mr_recheck=self.retention.notify)
        self.transport = RecordingTransport()
        self.consumer = Worker(store=self.store, gitlab=GitLabClient("https://git.invalid", "fixture",
                               transport=self.transport),
                               executor=ControlWorkerExecutor(self.backend, lambda _: self.baseline()),
                               on_task_settled=self.retention.settled)

    def retained_note(self, number, discussion, *, age=0, fail=False):
        payload = note_payload(note_id=number, project_id=98, project_path="lab/synthetic", iid=1,
                               discussion_id=discussion, body="@real-agent fixture task")
        self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")
        self.child = ("import sys\nsys.exit(1)\n" if fail else
                      "import json,sys\nsys.stdin.read()\n"
                      f"session = sys.argv[sys.argv.index('--session')+1] if '--session' in sys.argv else 'ses_{number}'\n"
                      "print(json.dumps(dict(type='text',sessionID=session,part=dict(text='done'))))\n"
                      "print(json.dumps(dict(type='step_finish',part=dict(reason='stop'))))\n")
        self.assertTrue(self.consumer.process_one())
        self.assertEqual(self.store.get_task(number).state, "failed" if fail else "replied")
        with closing(self.store._connect()) as db:
            db.execute("UPDATE tasks SET finished_at=? WHERE note_id=?",
                       ((self.when - timedelta(days=age)).isoformat(), number))
        return payload

    def mr_hook(self, action):
        payload = {"object_kind": "merge_request", "project": {"id": 98, "path_with_namespace": "lab/synthetic"},
                   "object_attributes": {"iid": 1, "target_project_id": 98, "source_project_id": 200, "action": action}}
        return self.ingress.handle(headers(event="Merge Request Hook"), encoded(payload), "192.0.2.42")

    def test_opencode_replies_with_current_draft_after_compaction(self):
        self.retention_fixture()
        self.retained_note(1, "thread")
        draft = "## MR review\nThe build needs a regression test."
        closing_text = "The draft is ready to paste."

        def event(kind, message, **part):
            return json.dumps({"type": kind, "sessionID": "ses_1", "part": {"messageID": message, **part}})

        events = [
            event("step_start", "tools"),
            event("text", "tools", text="<!-- ra-progress --> I will inspect the build."),
            event("tool_use", "tools"),
            event("step_finish", "tools", reason="tool-calls"),
            event("step_start", "draft"),
            event("text", "draft", text=draft),
            event("step_finish", "draft", reason="stop"),
            event("step_start", "compaction"),
            event("text", "compaction", text="## Objective\nInternal summary of the session."),
            event("step_finish", "compaction", reason="stop"),
            event("text", "resume", text="Continue if you have next steps.", synthetic=True,
                  metadata={"compaction_continue": True}),
            event("step_start", "closing"),
            event("text", "closing", text=closing_text),
            event("step_finish", "closing", reason="stop"),
        ]
        stream = "\n".join(events)
        self.child = f"assert sys.argv[sys.argv.index('--session')+1] == 'ses_1'\nprint({stream!r})\n"
        followup = note_payload(note_id=2, project_id=98, project_path="lab/synthetic", iid=1,
                                discussion_id="thread", body="@real-agent Format the review as a draft")
        self.assertEqual(self.ingress.handle_payload(followup)[1]["status"], "queued")
        self.assertTrue(self.consumer.process_one())
        self.assertEqual(self.store.get_task(2).state, "replied")
        self.assertEqual(len(self.transport.requests), 2)
        reply = self.transport.requests[1]
        self.assertEqual(reply["url"], "https://git.invalid/api/v4/projects/98/merge_requests/1/discussions/thread/notes")
        self.assertEqual(json.loads(reply["body"])["body"],
                         f"{draft}\n\n{closing_text}\n\n本次 MR 基线提交 `{self.origin.head}`\n\n"
                         "<!-- real-agent:note-2 -->")

    def test_reply_names_the_executed_mr_baseline_when_the_gitlab_head_changes(self):
        self.retention_fixture()
        baseline = self.origin.head
        start_worker = self.unit.start.side_effect

        def finish_then_advance_gitlab(key):
            start_worker(key)
            self.origin.commit({"upstream.txt": "new GitLab head\n"})
            self.origin.push()

        self.unit.start.side_effect = finish_then_advance_gitlab
        self.retained_note(1, "thread")
        self.assertNotEqual(self.origin.head, baseline)
        reply = json.loads(self.transport.requests[0]["body"])["body"]
        self.assertEqual(reply, f"done\n\n本次 MR 基线提交 `{baseline}`\n\n<!-- real-agent:note-1 -->")
        self.assertEqual(self.store.get_task(1).reply_body, reply)

        self.unit.start.side_effect = start_worker
        self.consumer.executor.baseline_resolver = lambda _: replace(self.baseline(), closed=True)
        payload = note_payload(note_id=2, project_id=98, project_path="lab/synthetic", iid=1,
                               discussion_id="thread", body="@real-agent Check the merged discussion")
        self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")
        self.assertTrue(self.consumer.process_one())
        self.assertEqual(self.store.get_task(2).state, "replied")
        query_reply = json.loads(self.transport.requests[1]["body"])["body"]
        self.assertEqual(query_reply, "done\n\n<!-- real-agent:note-2 -->")

    def test_native_mcp_write_tools_are_available_for_live_tasks_only(self):
        self.retention_fixture()
        self.enterContext(mock.patch.dict(os.environ, RA_GITLAB_BASE_URL="https://git.invalid"))
        (self.tmp / "gitlab-mcp-token").write_text("fixture-mcp")
        self.child = """import json, os
config = json.loads(os.environ['OPENCODE_CONFIG_CONTENT'])
action = config['permission'].get('gitlab_save_work_item', 'deny')
print(json.dumps(dict(type='text', part=dict(text='fixture ' + action))))
print(json.dumps(dict(type='step_finish', part=dict(reason='stop'))))
"""
        query_request = "@real-agent Create the fixture issue without a source checkout"
        self.route_as(self.backend, lambda body: "gitlab" if body == query_request else "task")
        cases = (
            ("@real-agent Read the work items", False, "allow"),
            (query_request, False, "allow"),
            ("@real-agent Create the fixture issue", True, "deny"),
        )
        for note_id, (body, dry_run, expected) in enumerate(cases, 1):
            with self.subTest(note_id=note_id):
                self.consumer.dry_run = dry_run
                payload = note_payload(note_id=note_id, project_id=98, project_path="lab/synthetic",
                                       iid=1, discussion_id=f"write-thread-{note_id}", body=body)
                self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")
                self.assertTrue(self.consumer.process_one())
                task = self.store.get_task(note_id)
                self.assertEqual(task.state, "simulated" if dry_run else "replied")
                self.assertTrue(task.reply_body.startswith(f"fixture {expected}"), task.reply_body)

    def test_claude_shares_retry_budget_for_stream_and_rate_limit_without_repeating_writes(self):
        self.retention_fixture()
        self.enterContext(mock.patch.dict(os.environ, RA_GITLAB_BASE_URL="https://git.invalid"))
        (self.tmp / "gitlab-mcp-token").write_text("fixture-mcp")
        (self.tmp / "claude-api-key").touch()
        self.enterContext(mock.patch("real_agent.worker_execution.RATE_LIMIT_BACKOFF_SECONDS", (.03, .06)))
        model = {"endpoint": "https://relay.invalid", "model": "fixture", "output_tokens": 1024, "timeout": 0,
                 "effort": "xhigh"}
        self.backend.task_store = self.store
        self.backend.factory = lambda source, jobs: WorkerExecutor(
            source, self.client, jobs, self.unit, model, adapters=("claude-code",), default_adapter="claude-code",
            progress_store=self.store)
        self.child = """import json, os, re, sys
from pathlib import Path

request = json.load(sys.stdin)
number = request["gitlab_context"]["note_id"]
base = Path(os.environ["CREDENTIALS_DIRECTORY"])
attempts = base / f"attempts-{number}"
attempt = len(attempts.read_text().splitlines()) + 1 if attempts.exists() else 1
session = "12345678-abcd-4def-8000-0123456789ab"
state = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / re.sub(r"[^A-Za-z0-9]", "-", os.getcwd())
state.mkdir(parents=True, exist_ok=True)
path = state / (session + ".jsonl")
writes_allowed = "mcp__gitlab__save_note" in sys.argv[sys.argv.index("--allowedTools") + 1].split(",")
assert sys.argv[sys.argv.index("--model") + 1] == "fixture"
assert sys.argv[sys.argv.index("--effort") + 1] == "xhigh"
with attempts.open("a") as log:
    print("resume" if "--resume" in sys.argv else "start", file=log)
if attempt == 1:
    assert "--resume" not in sys.argv
    assert writes_allowed
    path.write_text("{}\\n")
    tool = "mcp__gitlab__get_merge_request"
    if number == 2:
        tool = "mcp__gitlab__save_note"
        with (base / "published-comments").open("a") as notes:
            print("comment 42", file=notes)
    print(json.dumps(dict(type="assistant", session_id=session, message=dict(content=[
        dict(type="tool_use", name=tool)]))))
else:
    assert Path(sys.argv[sys.argv.index("--resume") + 1]) == path
    assert "upstream_recovery" in request
    assert writes_allowed == (number != 2)
    if number == 2:
        assert sys.argv[sys.argv.index("--tools") + 1] == "Read,Glob,Grep"
        assert (base / "published-comments").read_text() == "comment 42\\n"
    if attempt == 3 and number in (1, 2):
        print(json.dumps(dict(type="result", session_id=session, is_error=False,
                              subtype="success", result="Recovered", stop_reason="end_turn")))
        sys.exit(0)
error = "API Error: upstream stream idle for 5m0s"
if number == 1 and attempt == 2:
    error = "API Error: upstream stream disconnected: unexpected EOF"
if number == 2 and attempt == 2 or number == 6:
    error = "API Error: Request rejected (429) · Fixture temporary throttling."
if number == 4:
    error = "Failed to authenticate. API Error: 401 Fixture invalid credentials."
if number == 5:
    error = "API Error: Request rejected (429) · You have reached your API usage limits."
print(json.dumps(dict(type="result", session_id=session, is_error=True, errors=[error])))
sys.exit(1)
"""
        for number, (state, attempts) in enumerate(
                (("replied", 3), ("replied", 3), ("failed", 3), ("failed", 1), ("failed", 1), ("failed", 3)), 1):
            with self.subTest(note=number):
                payload = note_payload(note_id=number, project_id=98, project_path="lab/synthetic", iid=1,
                                       discussion_id=f"retry-thread-{number}", body="@real-agent fixture task")
                self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")
                self.assertTrue(self.consumer.process_one())
                task = self.store.get_task(number)
                self.assertEqual((task.state, task.attempts, task.reply_note_id), (state, 1, 1000 + number))
                self.assertEqual((self.tmp / f"attempts-{number}").read_text().splitlines(),
                                 ["start"] + ["resume"] * (attempts - 1))
                self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "duplicate")
                self.assertFalse(self.consumer.process_one())
        for number, delays in ((2, [0, .06]), (6, [.03, .06])):
            stderr = (self.backend.directory(number) / "agent.stderr.log").read_text()
            retry_events = [json.loads(line.removeprefix("RA_WORKER ")) for line in stderr.splitlines()
                            if line.startswith("RA_WORKER ") and '"AGENT_RETRY"' in line]
            self.assertEqual([event["delay_seconds"] for event in retry_events], delays)
        by_note = {row["note_id"]: row for row in self.store.mr_progress(98, 1)}
        progress = by_note[2]["events"]
        self.assertEqual([event["stage"] for event in progress[:2]], ["checking_mr", "preparing_worker"])
        waits = [event for event in progress if event["stage"] == "waiting_retry"]
        self.assertEqual([(event["retry"], event["reason"]) for event in waits], [(1, "stream"), (2, "rate_limit")])
        self.assertGreaterEqual(waits[1]["retry_at"], waits[0]["retry_at"])
        self.assertEqual(by_note[2]["reply_note_id"], 1002)
        self.assertEqual((self.tmp / "published-comments").read_text().splitlines(), ["comment 42"])
        replies = [json.loads(request["body"])["body"] for request in self.transport.requests]
        self.assertEqual(len(replies), 6)
        self.assertTrue(all(reply.startswith("Recovered") for reply in replies[:2]))
        self.assertIn("上游响应流中断。已自动续跑 2 次。", replies[2])
        self.assertIn("拒绝认证", replies[3])
        self.assertIn("额度或余额已耗尽", replies[4])
        self.assertIn("上游模型服务暂时限流。已自动续跑 2 次。", replies[5])

    def test_opencode_incomplete_reply_posts_verified_excerpt_as_failure(self):
        self.retention_fixture()
        self.child = """import json
events = [
    {"type": "text", "part": {"text": "A verified finding."}},
    {"type": "tool_use", "part": {"state": {"output": "raw tool output"}}},
    {"type": "step_finish", "part": {"reason": "tool-calls"}},
    {"type": "step_start", "part": {}},
    {"type": "text", "part": {"text": "A second finding that"}},
    {"type": "step_finish", "part": {"reason": "length"}},
]
for event in events:
    print(json.dumps(event))
"""
        payload = note_payload(note_id=1, project_id=98, project_path="lab/synthetic", iid=1, discussion_id="thread",
                               body="@real-agent Explain what this change does")
        self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")
        self.assertTrue(self.consumer.process_one())
        task = self.store.get_task(1)
        self.assertEqual((task.state, task.reply_note_id), ("failed", 1001))
        reply, = self.transport.requests
        self.assertTrue(reply["url"].endswith("/projects/98/merge_requests/1/discussions/thread/notes"))
        self.assertEqual(json.loads(reply["body"])["body"],
                         "REAL Agent 任务 1 未完成。Agent 未生成完整回复。\n\n以下是已生成的正文片段。\n\n"
                         f"A verified finding.\n\nA second finding that\n\n本次 MR 基线提交 `{self.origin.head}`\n\n"
                         "<!-- real-agent:note-1 -->")

    def test_open_mr_retains_old_materials_and_can_resume(self):
        self.retention_fixture()
        self.retained_note(1, "thread", age=400)
        self.build.joinpath("marker").write_text("reuse")
        archive = self.backend.directory(1) / "source.tar"
        original = archive.read_bytes()
        self.assertEqual(self.mr_hook("close")[1]["status"], "queued")  # delayed close on an open MR
        self.assertIsNone(self.store.claim_next(3))
        report = self.retention.run(project=98, mr=1, apply=True)
        self.assertEqual(report["estimated_bytes"], 0)
        self.assertIn("MR is open", report["items"][0]["skip"])
        self.backend.recover()
        self.assertFalse(self.backend.blocked_workspaces)
        self.assertEqual(archive.read_bytes(), original)
        self.assertTrue(self.store.get_task(1).body)
        self.metadata.merge_request_state.side_effect = GitLabError("not visible", status=404)
        self.assertEqual(self.mr_hook("merge")[1]["status"], "queued")
        self.assertIn("could not be confirmed", self.retention.run(project=98, mr=1, apply=True)["items"][0]["skip"])
        self.assertTrue(archive.exists())
        self.metadata.merge_request_state.side_effect = None
        self.retained_note(2, "thread")
        self.assertEqual(self.backend.status(2)["context_note_ids"], [1])
        self.assertEqual(self.backend.status(2)["result"]["executor_session_id"], "ses_1")
        self.assertEqual(self.build.joinpath("marker").read_text(), "reuse")
        self.metadata.merge_request_state.side_effect = ["closed", "opened"]
        self.assertIn("MR is open", self.retention.run(project=98, mr=1, apply=True)["items"][0]["skip"])
        self.assertTrue(archive.exists())

    def test_missing_whole_slot_rebuilds_but_preserves_prior_evidence_and_receipt(self):
        self.retention_fixture()
        self.backend.launcher = self.unit
        self.backend.gitlab = self.metadata
        self.consumer.executor.bind_task_store(self.store)
        old_payload = self.retained_note(1, "thread")
        old_receipt = self.store.get_task(1).reply_note_id
        old_archive = self.backend.artifact(1)["evidence"]["source_sha256"]
        old_review = note_payload(note_id=99, project_id=98, project_path="lab/synthetic", iid=1,
                                  discussion_id="thread", body="@real-agent old task")
        self.assertEqual(self.ingress.handle_payload(old_review)[1]["status"], "queued")
        self.store.mark_needs_review(99, "historic Worker stop unconfirmed")

        slot_files(self.source.parent, apply=True)
        self.retained_note(2, "thread", fail=True)
        self.assertFalse(self.source.exists())
        self.assertEqual(self.backend.status(2)["result"]["metadata"]["admission_reason"], "unknown_workspace_ancestry")
        self.assertEqual(self.unit.start.call_count, 1)

        slot_files(self.control, apply=True)
        slot_files(self.build.parent, apply=True)
        self.origin.commit({"main.c": "new GitLab version\n"})
        self.origin.push()
        self.retained_note(3, "thread")
        state = self.backend.status(3)
        self.assertTrue(state["workspace_reinitialized"])
        self.assertEqual(state["context_note_ids"], [])
        self.assertEqual(state["result"]["executor_session_id"], "ses_3")
        self.assertEqual((self.source / "main.c").read_text(), "new GitLab version\n")
        self.assertTrue(self.build.exists())
        self.assertEqual(self.store.get_task(1).reply_note_id, old_receipt)
        self.assertEqual(self.store.get_task(99).state, "needs_review")
        self.assertEqual(self.store.get_task(99).last_error, "historic Worker stop unconfirmed")
        self.assertEqual(self.backend.artifact(1)["evidence"]["source_sha256"], old_archive)
        self.assertEqual(self.ingress.handle_payload(old_payload)[1]["status"], "duplicate")
        self.backend.recover()
        self.retained_note(4, "thread")
        self.assertEqual(self.backend.status(4)["context_note_ids"], [3])

    def test_legacy_checkout_is_reused_only_if_it_matches_gitlab(self):
        self.retention_fixture()
        self.retained_note(1, "thread")
        pointer = self.control / "workspace.json"
        old_pointer = json.loads(pointer.read_text())
        del old_pointer["baseline"]
        pointer.write_text(json.dumps(old_pointer))
        journal = self.backend.directory(1) / "state.json"
        old_job = json.loads(journal.read_text())
        del old_job["result"]["metadata"]["workspace_verified"]
        journal.write_text(json.dumps(old_job))

        changed = self.source / "private-untracked"
        changed.write_text("preserve my edits")
        self.retained_note(2, "thread", fail=True)
        self.assertEqual(self.backend.status(2)["result"]["metadata"]["admission_reason"], "prior_evidence_unverified")
        self.assertEqual(changed.read_text(), "preserve my edits")
        self.unit.start.assert_called_once_with(self.key)
        changed.unlink()

        original_checkout = self.source.stat().st_ino
        self.retained_note(3, "thread")
        self.assertEqual(self.source.stat().st_ino, original_checkout)
        self.assertEqual(json.loads(pointer.read_text())["note"], 3)
        self.assertEqual(json.loads(pointer.read_text())["baseline"]["head_sha"], self.origin.head)
        self.assertEqual(self.backend.status(3)["result"]["executor_session_id"], "ses_3")
        self.assertEqual(json.loads(journal.read_text()), old_job)

    def test_lost_reply_receipt_does_not_block_the_next_task_or_rewind_its_workspace(self):
        self.retention_fixture()
        send = self.consumer._post_reply
        self.consumer._post_reply = mock.Mock(side_effect=[TimeoutError("lost receipt"), 1002])
        pending = note_payload(note_id=1, project_id=98, project_path="lab/synthetic", iid=1,
                               discussion_id="thread", body="@real-agent await receipt")
        self.assertEqual(self.ingress.handle_payload(pending)[1]["status"], "queued")
        self.child = """print('{"type":"text","sessionID":"ses_1","part":{"text":"first"}}')
print('{"type":"step_finish","part":{"reason":"stop"}}')
"""
        self.assertTrue(self.consumer.process_one())
        self.assertEqual(self.store.get_task(1).state, "needs_review")
        pending_reply = self.store.get_task(1)
        self.assertTrue(pending_reply.send_target)
        self.assertIn(f"本次 MR 基线提交 `{self.origin.head}`", pending_reply.reply_body)
        self.retained_note(2, "thread")
        self.assertEqual(json.loads((self.control / "workspace.json").read_text())["note"], 2)

        with mock.patch.object(self.consumer.gitlab, "confirmed_reply", return_value=1001) as confirmed:
            self.consumer.reconcile_deliveries()
        confirmed.assert_called_once_with(pending_reply, pending_reply.reply_body)
        self.assertEqual(self.store.get_task(1).reply_note_id, 1001)
        session = self.store.get_session(self.store.get_task(2).session_key)
        self.assertEqual((session.executor_session_id, session.turns), ("ses_2", 2))
        self.assertEqual(self.consumer._post_reply.call_count, 2)
        self.consumer._post_reply = send
        self.retained_note(3, "thread")
        self.assertEqual(self.backend.status(3)["context_note_ids"], [1, 2])
        self.assertEqual(self.backend.status(3)["result"]["executor_session_id"], "ses_2")

    def test_missing_repo_rebuild_keeps_build_and_prior_receipt(self):
        self.retention_fixture()
        self.backend.launcher = self.unit
        self.backend.gitlab = self.metadata
        self.consumer.executor.bind_task_store(self.store)
        old_payload = self.retained_note(1, "thread")
        receipt = self.store.get_task(1).reply_note_id
        (self.build / "marker").write_text("retained")
        slot_files(self.source, apply=True)
        self.unit.needs_repo = mock.Mock(return_value=True)
        self.unit.prepare_repo = mock.Mock(side_effect=lambda _: self.source.mkdir(mode=0o700))
        self.origin.commit({"main.c": "current GitLab revision\n"})
        self.origin.push()
        self.retained_note(2, "thread")
        self.unit.prepare_repo.assert_called_once_with(self.key)
        self.assertEqual((self.source / "main.c").read_text(), "current GitLab revision\n")
        self.assertEqual((self.build / "marker").read_text(), "retained")
        self.assertEqual(self.backend.status(2)["result"]["executor_session_id"], "ses_2")
        self.assertEqual(self.store.get_task(1).reply_note_id, receipt)
        self.assertEqual(self.ingress.handle_payload(old_payload)[1]["status"], "duplicate")

    def test_merge_cleanup_discards_local_branches_and_stashes(self):
        self.retention_fixture()
        self.retained_note(1, "thread")
        (self.source / "main.c").write_text("published C source\n")
        git("add", "main.c", cwd=self.source)
        (self.source / "new.txt").write_text("published untracked file\n")
        git("stash", "push", "--all", "-m", "REAL Agent note-2", cwd=self.source)
        git("update-ref", "refs/real-agent/advance/note-2/changes", "refs/stash", cwd=self.source)
        self.origin.commit({"main.c": "published C source\n", "new.txt": "published untracked file\n",
                            "upstream.txt": "unrelated upstream file\n"})
        self.origin.push()
        self.retained_note(2, "thread")
        self.metadata.merge_request_state.return_value = "merged"
        git("branch", "private", "refs/stash", cwd=self.source)
        self.assertEqual(self.retention.run(project=98, mr=1)["items"][0]["kind"], "MR data")
        self.assertTrue(self.source.exists())
        (self.backend.directory(2) / "source.tar").unlink()
        report = self.retention.run(project=98, mr=1, apply=True)["items"][0]
        self.assertTrue(report.get("applied"), report)
        self.assertFalse(self.source.exists())

    def test_lost_artifact_uses_only_confirmed_gitlab_discussion_turn(self):
        self.retention_fixture()
        self.consumer.executor.bind_task_store(self.store)
        self.retained_note(1, "thread")
        old_receipt = self.store.get_task(1).reply_note_id
        (self.backend.directory(1) / "source.tar").unlink()
        transport = RecordingTransport([(200, json.dumps({"id": "thread", "notes": [
            {"id": 1, "body": "Original recorded question"},
            {"id": old_receipt, "body": "Prior response from GitLab"},
            {"id": 999, "body": "Unrelated text"},
        ]}).encode())])
        self.backend.gitlab = GitLabClient("https://git.invalid", "fixture", transport=transport)
        self.retained_note(2, "thread")
        self.assertEqual(self.backend.status(2)["context_note_ids"], [1])
        self.assertEqual(self.backend.status(2)["result"]["executor_session_id"], "ses_2")
        self.assertTrue(transport.requests[0]["url"].endswith("/projects/98/merge_requests/1/discussions/thread"))

    def test_worker_requests_source_publication_and_replies_once_with_remote_sha(self):
        self.retention_fixture()
        # Even when the classifier labels the approval as an ordinary task,
        # the original standalone authorization and frozen proposal still apply.
        self.route_as(self.backend, "task")
        self.unit.uid = os.getuid()
        before = self.origin.branch_head(self.origin.branch)
        self.backend.task_store = self.store
        transport = RecordingTransport()
        mr = {"iid": 1, "state": "opened", "source_project_id": 98, "target_project_id": 98,
              "sha": before, "source_branch": self.origin.branch}
        self.backend.gitlab = GitLabClient("https://gitlab.example.invalid", "fixture", transport=RecordingTransport([
            (200, b'{"id":7,"state":"active","access_level":30}'), (200, json.dumps(mr).encode())]))
        self.consumer.gitlab = GitLabClient("https://gitlab.example.invalid", "fixture", transport=transport)
        tool = Path(__file__).resolve().parents[1] / "tools" / "ra-publish"
        self.child = f"tool = {str(tool)!r}\n" + r"""
import json, os, subprocess, sys
from pathlib import Path

os.environ["RA_JOB_SOCKET"] = os.environ["RA_CONTROL"] + "/job.sock"
prompt = sys.stdin.read()
goal = json.loads(prompt)["current_goal"] if prompt.startswith("{") else prompt
command = [tool, "-m", "Fix the fixture return value", "--file", "main.c"]
reply = "Checked the fixture."
if "先问我" in goal:
    Path("main.c").write_text("int main(void) { return 0; }\n")
    reply = "Verified changes."
    for _ in range(2):
        receipt = json.loads(subprocess.check_output(command, text=True))
        assert receipt == {"status": "pending_publication_proposal", "mode": "source"}
    assert Path("main.c").read_text() == "int main(void) { return 0; }\n"
elif "disabled fixture" in goal:
    refused = subprocess.run(command, capture_output=True, text=True)
    assert refused.returncode == 1 and "publication is disabled" in refused.stderr
session = sys.argv[sys.argv.index("--session")+1] if "--session" in sys.argv else "ses_publish"
print(json.dumps(dict(type="text", sessionID=session, part=dict(text=reply))))
print('{"type":"step_finish","part":{"reason":"stop"}}')
"""
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        def note(number, body, state="replied"):
            payload = note_payload(note_id=number, project_id=98, project_path="lab/synthetic", iid=1,
                                   discussion_id="thread", body="@real-agent " + body)
            self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")
            self.assertTrue(self.consumer.process_one())
            self.assertEqual(self.store.get_task(number).state, state)
            return payload

        note(1, "修复后先问我能否推送")
        self.assertEqual(self.origin.branch_head(self.origin.branch), before)
        self.assertIn("待确认源码发布", json.loads(transport.requests[0]["body"])["body"])
        approval = self.store.get_task(1).reply_note_id + 1
        proposal_task = self.store.get_task(1)
        with mock.patch.object(self.backend.gitlab, "discussion", return_value=[
                {"id": proposal_task.reply_note_id, "body": proposal_task.reply_body}]):
            marker = f"<!-- real-agent-followup:{proposal_task.note_id}:d43a761a-cf25-4254-9ad4-595bd9153ad2 -->"
            confirmation = note(approval, "我同意发布。\n\n" + marker)
        sha = self.origin.branch_head(self.origin.branch)
        self.assertNotEqual(sha, before)
        result = self.backend.status(approval)["result"]
        self.assertEqual(result["metadata"]["publication"]["commit"], sha)
        self.assertIn(sha, json.loads(transport.requests[1]["body"])["body"])
        self.assertTrue(transport.requests[1]["url"].endswith("/merge_requests/1/discussions/thread/notes"))
        self.assertEqual(self.ingress.handle_payload(confirmation)[1]["status"], "duplicate")
        self.assertFalse(self.consumer.process_one())
        self.assertEqual(len(transport.requests), 2)
        self.assertFalse((self.backend.directory(approval) / "PUBLICATION-REVIEW.json").exists())
        # A push succeeded immediately before its receipt was durably committed.
        # Recovery must observe the branch once and release the source-write fence.
        intent = self.backend.directory(approval) / "PUBLICATION-REVIEW.json"
        intent.write_text(json.dumps({"project": 98, "mr": 1, "note": approval, "branch": self.origin.branch,
                                      "expected": before, "commit": sha}))
        self.backend.task_store = self.store
        reply_id = self.store.get_task(approval).reply_note_id
        self.backend.recover()
        self.assertFalse(intent.exists())
        self.assertEqual(self.backend.status(approval)["publication_receipt"]["commit"], sha)
        self.assertEqual(json.loads(self.store.get_task(approval).result_json)["publication"]["expected"], before)
        self.assertEqual(self.store.get_task(approval).reply_note_id, reply_id)
        self.assertEqual(len(transport.requests), 2)
        note(approval + 1, "Check the new version.")
        self.assertEqual(self.backend.status(approval + 1)["request"]["baseline"]["head_sha"], sha)
        self.consumer.dry_run = True
        note(approval + 2, "dry run disabled fixture", "simulated")
        self.assertEqual(self.origin.branch_head(self.origin.branch), sha)
        self.assertEqual(len(transport.requests), 3)

    def test_worker_receives_original_discussion_identity_for_mcp(self):
        self.retention_fixture()
        self.retained_note(30, "thread")
        self.child = """
import json, sys

prompt = json.load(sys.stdin)
assert prompt["current_goal"] == "@real-agent 请结合评审意见回答。"
assert prompt["gitlab_context"] == {
    "project_id": "98", "merge_request_iid": 1, "discussion_id": "thread", "note_id": 32,
}
assert sys.argv[sys.argv.index("--session") + 1] == "ses_30"
print('{"type":"text","sessionID":"ses_30","part":{"text":"reviewed the existing discussions"}}')
print('{"type":"step_finish","part":{"reason":"stop"}}')
"""
        payload = note_payload(note_id=32, project_id=98, project_path="lab/synthetic", iid=1,
                               discussion_id="thread", body="@real-agent 请结合评审意见回答。")
        self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")
        self.assertTrue(self.consumer.process_one())
        self.assertEqual(self.store.get_task(32).state, "replied",
                         (self.backend.directory(32) / "agent.stderr.log").read_text())
        self.assertEqual([req["url"] for req in self.transport.requests],
                         ["https://git.invalid/api/v4/projects/98/merge_requests/1/discussions/thread/notes"] * 2)
        self.assertEqual(self.compute.created, 0)

    def test_closed_workspace_interruption_blocks_claim_then_reinitializes(self):
        self.retention_fixture()
        payload = self.retained_note(1, "thread")
        receipt = self.store.get_task(1).reply_note_id
        digest = self.backend.status(1)["evidence"]["source_sha256"]
        shared_archive = self.backend.jobs / ".source-archives" / digest
        self.assertTrue(shared_archive.exists())
        self.metadata.merge_request_state.return_value = "closed"
        self.assertGreater(self.retention.run(project=98, mr=1)["estimated_bytes"], 0)
        self.assertTrue(self.source.exists())
        outside = self.tmp / "keep"
        outside.write_text("do not touch")
        (self.build / "link").symlink_to(outside)
        (self.build / "CMakeCache.txt").write_text("ordinary build state")
        (self.runtime.root / "legacy-builds.json").write_text('["98-mr-1"]')
        activation = self.unit.activation.call.side_effect
        queued = note_payload(note_id=2, project_id=98, project_path="lab/synthetic", iid=1, discussion_id="thread",
                              body="@real-agent fixture follow-up")

        def interrupt(operation, *, key):
            if operation == "retire":
                self.assertEqual(self.ingress.handle_payload(queued)[1]["status"], "queued")
                self.assertIsNone(self.store.claim_next(3))
                raise OSError("synthetic interruption after Runtime removal")
            return activation(operation, key=key)

        self.unit.activation.call.side_effect = interrupt
        first = self.retention.run(project=98, mr=1, apply=True)
        self.assertFalse(self.build.exists(), first)
        self.assertTrue(self.source.exists())
        self.assertIsNone(self.store.claim_next(3))
        self.unit.activation.call.side_effect = activation
        self.metadata.merge_request_state.return_value = "opened"
        self.backend.recover()
        self.retention = Retention(self.store, self.backend, self.unit, self.metadata,
                                   control_state=self.retention.control_state)
        self.retention.run(project=98, mr=1, apply=True)
        self.assertFalse(self.source.exists())
        self.assertFalse(self.control.exists())
        self.assertFalse(shared_archive.exists())
        self.assertEqual(outside.read_text(), "do not touch")
        self.backend.recover()
        self.assertFalse(self.backend.blocked_workspaces)
        with self.assertRaisesRegex(ValueError, "removed when MR ended"):
            self.backend.artifact(1)
        state = self.backend.status(1)
        state["materials_expired_at"] = state.pop("mr_cleaned_at")
        (self.backend.directory(1) / "state.json").write_text(json.dumps(state))
        self.backend.recover()
        with self.assertRaisesRegex(ValueError, "materials expired"):
            self.backend.artifact(1)
        self.assertFalse(self.backend.blocked_workspaces)
        self.assertEqual(self.store.get_task(1).reply_note_id, receipt)
        self.assertEqual(self.store.get_task(1).body, "")
        self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "duplicate")
        self.assertFalse(self.store.mr_cleanup_pending(self.identity().key))
        self.retention.run(project=98, mr=1, apply=True)
        self.origin.commit({"main.c": "new baseline after reopening\n"})
        self.origin.push()
        self.assertTrue(self.consumer.process_one())
        self.assertEqual(self.store.get_task(2).state, "replied")
        self.assertEqual((self.source / "main.c").read_text(), "new baseline after reopening\n")
        self.assertEqual(self.backend.status(2)["context_note_ids"], [])
        self.assertEqual(self.mr_hook("close")[1]["status"], "queued")
        self.assertIn("MR is open", self.retention.run(project=98, mr=1, apply=True)["items"][0]["skip"])
        self.assertTrue(self.backend.artifact(2))

    def test_periodic_cleanup_preserves_post_merge_tasks_and_can_run_again(self):
        self.retention_fixture()
        self.retained_note(1, "thread")
        receipt = self.store.get_task(1).reply_note_id
        self.metadata.merge_request_state.return_value = "merged"
        first = self.retention.run(project=98, mr=1, apply=True)["items"][0]
        self.assertTrue(first["applied"], first)
        self.assertFalse(self.source.exists())

        payload = note_payload(note_id=2, project_id=98, project_path="lab/synthetic", iid=1,
                               discussion_id="thread", body="@real-agent summarize the merged MR")
        self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")
        during = self.retention.run(project=98, mr=1, apply=True)["items"][0]
        self.assertIn("queued", during["skip"])
        self.assertEqual(self.store.get_task(2).state, "queued")
        self.assertTrue(self.consumer.process_one())
        self.assertEqual(self.store.get_task(2).state, "replied")
        self.assertTrue(self.source.exists())

        second = self.retention.run(project=98, mr=1, apply=True)["items"][0]
        self.assertTrue(second["applied"], second)
        self.assertFalse(self.source.exists())
        self.assertEqual(self.store.get_task(1).reply_note_id, receipt)
        self.assertIsNotNone(self.store.get_task(2).reply_note_id)

    def test_close_clears_pending_review_and_uncommitted_files_and_keeps_receipts(self):
        self.retention_fixture()
        self.retained_note(1, "thread")
        self.retained_note(2, "thread")
        confirmed_reply = self.store.get_task(1).reply_note_id
        git("commit", "--allow-empty", "-qm", "unpublished", cwd=self.source)
        (self.source / "main.c").write_text("uncommitted edits")
        (self.build / "CMakeCache.txt").write_text("ordinary build state")
        journal = self.backend.directory(2)
        (journal / "WORKSPACE-REVIEW.json").write_text('{}')
        (journal / "state.json").write_text('{')
        (self.control / "worker.stderr").write_text("stale handoff log")
        workspace = self.identity().key
        self.backend.blocked_workspaces.add(workspace)
        self.metadata.merge_request_state.return_value = "closed"
        with closing(self.store._connect()) as db:
            db.execute("UPDATE tasks SET state='needs_review' WHERE note_id=1")
            db.execute("UPDATE tasks SET state='needs_review', send_target='replied', send_rejected=1, "
                       "reply_note_id=NULL WHERE note_id=2")
        self.assertEqual(self.mr_hook("close")[1]["status"], "queued")
        self.assertFalse(self.store.claim_refused_delivery(2))
        cleanup = self.retention.run(project=98, mr=1, apply=True)["items"][0]
        self.assertTrue(cleanup.get("applied"), cleanup)
        self.assertFalse(self.source.exists() or self.build.exists() or self.control.exists())
        self.assertEqual({p.name for p in journal.iterdir()}, {"state.json"})
        self.assertEqual(self.store.get_task(1).reply_note_id, confirmed_reply)
        with closing(self.store._connect()) as db:
            rows = db.execute("SELECT workspace_retired, send_target FROM tasks ORDER BY note_id")
            self.assertEqual([tuple(row) for row in rows], [(1, None), (1, None)])
        self.assertNotIn(workspace, self.backend.blocked_workspaces)
        self.metadata.merge_request_state.return_value = "opened"
        self.retention.run(project=98, mr=1, apply=True)
        self.retained_note(3, "thread")
        self.assertEqual(self.store.get_task(3).state, "replied")

    def test_panel_pause_at_preflight_does_not_launch_or_consume_an_attempt(self):
        self.retention_fixture()
        self.backend.task_store = self.store
        payload = note_payload(note_id=1, project_id=98, project_path="lab/synthetic", iid=1,
                               discussion_id="thread", body="@real-agent hold before execution")
        self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")

        def pause_before_admission(*args):
            self.assertEqual(self.backend.request_pause(98, 1, 1, 7), "pausing")
            return self.baseline()

        with mock.patch.object(self.consumer.executor, "resolve_baseline", side_effect=pause_before_admission):
            self.assertTrue(self.consumer.process_one())
        self.unit.start.assert_not_called()
        self.assertFalse(self.backend.directory(1).exists())
        paused = self.store.get_task(1)
        self.assertEqual((paused.state, paused.attempts), ("paused", 0))
        self.assertIsNone(self.store.mr_progress(98, 1)[0]["started_at"])
        self.assertEqual(self.backend.request_resume(98, 1, 1, 7), "queued")
        self.child = (
            'print(\'{"type":"text","sessionID":"ses_1","part":{"text":"resumed once"}}\')\n'
            'print(\'{"type":"step_finish","part":{"reason":"stop"}}\')\n'
        )
        self.assertTrue(self.consumer.process_one())
        self.unit.start.assert_called_once()
        self.assertEqual(self.store.get_task(1).state, "replied")
        self.assertIn("resumed once", self.store.get_task(1).reply_body)

    def test_mr_close_retires_paused_work_without_sending(self):
        self.retention_fixture()
        self.backend.task_store = self.store
        payload = note_payload(note_id=1, project_id=98, project_path="lab/synthetic", iid=1,
                               discussion_id="thread", body="@real-agent park this task")
        self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")
        self.assertEqual(self.store.claim_next(3).note_id, 1)
        self.assertEqual(self.backend.request_pause(98, 1, 1, 7), "pausing")
        self.assertFalse(self.store.begin_send(1, "stored result", target="replied"))
        self.assertEqual(self.store.get_task(1).state, "paused")
        self.metadata.merge_request_state.return_value = "closed"
        self.assertEqual(self.mr_hook("close")[1]["status"], "queued")
        cleanup = self.retention.run(project=98, mr=1, apply=True)["items"][0]
        self.assertTrue(cleanup["applied"])
        self.assertEqual(self.backend.request_resume(98, 1, 1, 7), "cannot_resume")
        self.assertEqual(self.store.get_task(1).state, "failed")
        self.assertFalse(self.consumer.process_one())
        self.unit.start.assert_not_called()
        self.assertEqual(self.transport.requests, [])

    def test_manual_retry_rechecks_preflight_and_writes_one_new_receipt(self):
        self.retention_fixture()
        self.backend.task_store = self.store
        payload = note_payload(note_id=1, project_id=98, project_path="lab/synthetic", iid=1,
                               discussion_id="thread", body="@real-agent verify the current baseline")
        self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")
        with mock.patch.object(self.consumer.executor, "resolve_baseline", side_effect=TimeoutError):
            self.assertTrue(self.consumer.process_one())
        self.unit.start.assert_not_called()
        self.assertFalse(self.backend.directory(1).exists())
        failed = self.store.get_task(1)
        self.assertEqual((failed.state, failed.reply_note_id, failed.attempts), ("failed", 1001, 1))
        self.assertEqual(self.backend.request_retry(98, 1, 1, 7, failed.attempts), "queued")
        self.assertEqual(self.backend.request_retry(98, 1, 1, 7, failed.attempts), "cannot_retry")
        self.child = (
            'print(\'{"type":"text","sessionID":"ses_1","part":{"text":"verified baseline"}}\')\n'
            'print(\'{"type":"step_finish","part":{"reason":"stop"}}\')\n'
        )
        self.assertTrue(self.consumer.process_one())
        self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "duplicate")
        self.assertFalse(self.consumer.process_one())
        self.unit.start.assert_called_once()
        self.assertEqual(self.store.get_task(1).reply_note_id, 1002)
        self.assertEqual(self.store.get_session(failed.session_key).turns, 1)
        messages = [json.loads(req["body"])["body"] for req in self.transport.requests]
        self.assertEqual(len(messages), 2)
        self.assertIn("<!-- real-agent:note-1 -->", messages[0])
        self.assertIn("<!-- real-agent:note-1-retry-1 -->", messages[1])
        with closing(self.store._connect()) as db:
            receipt = db.execute("SELECT previous_reply_note_id FROM task_retries WHERE note_id=1").fetchone()[0]
        self.assertEqual(receipt, failed.reply_note_id)

    def test_live_native_cli_launch_message_and_context_are_projected(self):
        self.retention_fixture()
        self.backend.task_store = self.store
        factory = self.backend.factory

        def executor_with_progress(source, jobs):
            executor = factory(source, jobs)
            executor.progress_store = self.store
            policy = executor.policy

            def requested_route(context, control):
                request, mode = policy(context, control)
                request["task_route"] = {"backend": "opencode", "model": "requested-model",
                                         "provider": "requested-provider", "selector": "jev-latest",
                                         "selector_protocol": "jev"}
                return request, mode

            executor.policy = requested_route
            return executor

        self.backend.factory = executor_with_progress
        payload = note_payload(note_id=1, project_id=98, project_path="lab/synthetic", iid=1,
                               discussion_id="thread", body="@real-agent check progress")
        self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")
        self.child = r"""import json
print(json.dumps(dict(type='text', sessionID='ses_1',
    part=dict(text='<!-- ra-progress --> message Finished inspecting the fixture.\nFinal reply text.'))))
print(json.dumps(dict(type='step_finish', part=dict(reason='stop',
    tokens={'input': 11, 'cache': {'read': 50, 'write': 5}}))))
"""
        self.assertTrue(self.consumer.process_one())
        task, = self.store.mr_progress(98, 1)
        self.assertEqual(task["state"], "replied")
        route, = [event for event in task["events"] if event["stage"] == "execution_route"]
        self.assertEqual((route["backend"], route["model"], route["context"]), ("opencode", "fixture", "new"))
        self.assertEqual((route["provider"], route["selector"], route["selector_protocol"]),
                         ("openai-compatible", "jev-latest", "jev"))
        message, = [event for event in task["events"] if event["stage"] == "agent_message"]
        self.assertEqual(message["message"], "Finished inspecting the fixture.")
        usage, = [event for event in task["events"] if event["stage"] == "context_usage"]
        self.assertEqual((usage["input_tokens"], usage["context_window"], usage["window_source"]),
                         (66, 8192, "configured"))
        self.assertNotIn("Final reply text", json.dumps(task))
        self.assertIn("Final reply text", self.store.get_task(1).reply_body)
        self.assertNotIn("Finished inspecting", self.store.get_task(1).reply_body)

    def test_panel_stop_drains_the_worker_and_preserves_a_queued_followup(self):
        self.retention_fixture()
        self.backend.task_store = self.store
        self.retained_note(1, "thread")
        running = note_payload(note_id=2, project_id=98, project_path="lab/synthetic", iid=1,
                               discussion_id="thread", body="@real-agent start the earlier check")
        queued = note_payload(note_id=3, project_id=98, project_path="lab/synthetic", iid=1,
                              discussion_id="thread", body="@real-agent check the serial case instead")
        for payload in (running, queued):
            self.assertEqual(self.ingress.handle_payload(payload)[1]["status"], "queued")
        ready = threading.Event()

        def start(key):
            self.start_worker(key)
            executor = self.backend.active_tasks[2].executor
            response = executor.channel_request({"kind": "compute", "action": "open", "session": "build",
                                                 "tty": False, "argv": ["/bin/true"]})
            self.assertEqual(response, {"session": "build"})
            self.observed.update(ActiveState="active", SubState="running")
            ready.set()

        self.unit.start.side_effect = start
        worker = threading.Thread(target=self.consumer.process_one, daemon=True)
        with mock.patch.object(self.runtime.environments, "shared_source", return_value=self.source):
            worker.start()
            try:
                self.assertTrue(ready.wait(5))
                self.assertEqual(self.backend.request_stop(98, 2, 2, 7), "not_found")
                self.assertEqual(self.backend.request_stop(98, 1, 2, 7), "stopping")
            finally:
                worker.join(8)
        self.assertFalse(worker.is_alive())
        self.assertFalse(self.compute.containers)
        self.assertTrue(self.build.is_dir())
        self.assertEqual(self.store.get_task(2).state, "canceled")
        self.assertIsNone(self.store.get_task(2).reply_note_id)
        self.assertEqual(len(self.transport.requests), 1)
        self.assertEqual(self.store.get_task(3).state, "queued")
        self.assertEqual(self.ingress.handle_payload(running)[1]["status"], "duplicate")

        self.unit.start.side_effect = self.start_worker
        self.child = """import json, sys
prompt = json.load(sys.stdin)
assert '--session' in sys.argv and sys.argv[sys.argv.index('--session') + 1] == 'ses_1'
assert prompt['current_goal'] == '@real-agent check the serial case instead'
assert prompt['previous_notes'][-1]['note_id'] == 2
assert 'read-only verification' in prompt['previous_notes'][-1]['response']
print(json.dumps(dict(type='text', sessionID='ses_1', part=dict(text='serial case checked'))))
print(json.dumps(dict(type='step_finish', part=dict(reason='stop'))))
"""
        self.assertTrue(self.consumer.process_one())
        self.assertEqual(self.store.get_task(3).state, "replied")
        self.assertIn("serial case checked", self.store.get_task(3).reply_body)
        self.assertEqual(len(self.transport.requests), 2)

        self.metadata.merge_request_state.return_value = "closed"
        self.assertTrue(self.retention.run(project=98, mr=1, apply=True)["items"][0]["applied"])
        self.assertEqual(self.retention.run(project=98, mr=1, apply=True)["items"][0]["skip"], "MR already cleaned")
        self.assertEqual(self.store.get_task(2).body, "")
        retired = {row["note_id"]: row for row in self.store.mr_progress(98, 1)}
        self.assertEqual((retired[2]["state"], retired[3]["reply_note_id"]), ("canceled", 1002))
        self.assertEqual(retired[3]["events"], [])
        self.metadata.merge_request_state.return_value = "opened"
        self.retention.run(project=98, mr=1, apply=True)
        self.retained_note(4, "thread")
        self.assertIsNone(self.backend.status(4)["request"]["prior"]["workspace_note"])

    def test_close_webhook_cancels_active_task_and_finishes_queued_work(self):
        self.retention_fixture()
        self.retained_note(1, "thread")
        other = self.tmp / "runtime-data/98/mr-2/build"
        other.mkdir(parents=True)
        (other / "keep").write_text("separate MR")
        queued = note_payload(note_id=3, project_id=98, project_path="lab/synthetic", iid=1,
                              discussion_id="thread", body="@real-agent must not start")
        running = note_payload(note_id=2, project_id=98, project_path="lab/synthetic", iid=1,
                               discussion_id="thread", body="@real-agent active work")
        self.assertEqual(self.ingress.handle_payload(running)[1]["status"], "queued")
        self.assertEqual(self.ingress.handle_payload(queued)[1]["status"], "queued")
        ready = threading.Event()

        def start(key):
            self.start_worker(key)
            executor = self.backend.active_tasks[2].executor
            self.assertEqual(executor.channel_request({"kind": "compute", "action": "open", "session": "build",
                                                      "tty": False, "argv": ["/bin/true"]}), {"session": "build"})
            self.observed.update(ActiveState="active", SubState="running", MainPID="99")
            ready.set()

        def stop(operation, *, key):
            result = activation(operation, key=key)
            if operation == "stop":
                self.observed["MainPID"] = "0"
            if operation == "retire":
                self.assertFalse(self.compute.containers)
                self.assertEqual(self.observed["MainPID"], "0")
            return result

        activation = self.unit.activation.call.side_effect
        self.unit.activation.call.side_effect = stop
        self.unit.start.side_effect = start
        self.metadata.merge_request_state.return_value = "closed"
        watcher = threading.Thread(target=self.retention.watch, daemon=True)
        worker = threading.Thread(target=self.consumer.process_one, daemon=True)
        with mock.patch.object(self.runtime.environments, "shared_source", return_value=self.source):
            watcher.start()
            worker.start()
            try:
                self.assertTrue(ready.wait(5))
                self.assertTrue(self.compute.containers)
                for _ in range(2):
                    self.assertEqual(self.mr_hook("close")[1]["status"], "queued")
                worker.join(8)
                self.assertFalse(worker.is_alive())
                for _ in range(100):
                    if self.retention.phase("98:MergeRequest:1") == CLEANED:
                        break
                    time.sleep(.05)
                else:
                    self.fail(self.retention.run(project=98, mr=1))
            finally:
                with self.retention.events:
                    self.retention.stopping = True
                    self.retention.events.notify()
                watcher.join(8)
        self.assertEqual(self.backend.status(2)["result"]["status"], "canceled")
        self.assertEqual(self.store.get_task(3).state, "failed")
        self.assertIsNone(self.store.get_task(3).reply_note_id)
        self.assertEqual(self.unit.start.call_count, 2)
        self.assertFalse(self.compute.containers)
        self.assertFalse(self.build.exists())
        self.assertEqual((other / "keep").read_text(), "separate MR")
        self.assertTrue(self.backend.repo_cache.repo_path(98).is_dir())

    def test_child_231_and_failed_unit_are_retained_without_cleanup_block(self):
        task, state = self.execute()
        self.assertEqual((task.state, state["status"], state["result"]["status"]), ("failed", "completed", "failed"))
        self.assertEqual(state["result"]["metadata"]["worker_unit_exit"]["ExecMainStatus"], "1")
        self.assertTrue(state["result"]["metadata"]["evidence_verified"])
        directory = self.backend.directory(1)
        self.assertTrue((directory / "source.tar").is_file())
        self.assertEqual(list(directory.glob("*REVIEW.json")), [])
        self.assertEqual((directory / "agent.stdout.log").read_text(), "fixture stdout\n")
        stderr = (directory / "agent.stderr.log").read_text()
        self.assertIn("fixture stderr", stderr)
        self.assertNotIn("SYNTHETIC_PROMPT", stderr)
        events = {event["stage"]: event for event in self.diagnostics()}
        self.assertEqual(list(events), ["REQUEST_LOADED", "GIT_INITIALIZED", "BASELINE_VERIFIED",
                                       "AGENT_STARTED", "AGENT_EXITED", "WORKER_EXITED"])
        self.assertTrue(all(event["time"].endswith("+00:00") for event in events.values()))
        self.assertEqual(events["AGENT_EXITED"]["returncode"], 231)
        self.assertEqual(events["WORKER_EXITED"]["exit_code"], 1)
        self.assertFalse(events["WORKER_EXITED"]["timed_out"])
        self.unit.activation.call.assert_not_called()
        self.unit.require_quiescent(self.key)  # the failed unit remains eligible for quiescence checks
        self.assertFalse(self.compute.containers)

    def test_failed_before_python_preserves_original_unit_exit_and_empty_logs(self):
        self.preexec_failure = True
        task, state = self.execute()
        self.assertEqual((task.state, state["status"]), ("failed", "completed"))
        self.assertEqual(state["result"]["metadata"]["worker_unit_exit"]["ExecMainStatus"], "231")
        self.assertEqual(self.diagnostics(), [])
        self.assertEqual(state["evidence_source"], "mr-baseline")
        self.assertFalse((self.control / "workspace.json").exists())
        self.assertFalse(self.compute.containers)

    def test_failed_unit_remains_failed_even_if_its_exit_fields_look_successful(self):
        self.child = """print('{"type":"text","part":{"text":"fixture output"}}')
print('{"type":"step_finish","part":{"reason":"stop"}}')
"""

        def failed(key):
            self.start_worker(key)
            self.observed.update(ActiveState="failed", SubState="failed")

        self.unit.start.side_effect = failed
        task, state = self.execute()
        self.assertEqual((task.state, state["result"]["status"], state["result"]["body"]), ("failed", "failed", ""))

    def test_worker_deadline_records_child_signal_and_worker_timeout_separately(self):
        self.short_deadline = True
        self.child = "import time\ntime.sleep(5)\n"
        task, state = self.execute()
        self.assertEqual((task.state, state["status"], state["result"]["status"]), ("failed", "completed", "timed_out"))
        self.assertEqual(state["result"]["metadata"]["worker_unit_exit"]["ExecMainStatus"], "124")
        events = {event["stage"]: event for event in self.diagnostics()}
        self.assertEqual(events["AGENT_EXITED"]["returncode"], -9)
        self.assertTrue(events["AGENT_EXITED"]["timed_out"])
        self.assertEqual(events["WORKER_EXITED"]["exit_code"], 124)

    def test_stderr_write_failure_preserves_timeout_and_child_status(self):
        self.short_deadline = True
        self.fail_stderr = True
        self.child = "import time\ntime.sleep(5)\n"
        task, state = self.execute()
        self.assertEqual((task.state, state["result"]["status"]), ("failed", "timed_out"))
        self.assertEqual(state["result"]["metadata"]["worker_unit_exit"]["ExecMainStatus"], "124")
        stdout = (self.backend.directory(1) / "agent.stdout.log").read_text()
        stages = {entry["stage"]: entry for entry in
                  (json.loads(line.removeprefix("RA_WORKER ")) for line in stdout.splitlines()
                   if line.startswith("RA_WORKER "))}
        self.assertEqual(stages["AGENT_EXITED"]["returncode"], -9)
        self.assertTrue(stages["WORKER_EXITED"]["timed_out"])

    def assert_cleanup_requires_review(self, stage):
        task, state = self.execute()
        self.assertEqual((task.state, state["status"]), ("needs_review", "cleanup_blocked"))
        self.assertIn(stage, state["result"]["metadata"]["cleanup_failures"])
        self.assertEqual(state["result"]["body"], "")
        directory = self.backend.directory(1)
        for marker in ("EXECUTION-REVIEW.json", "BROKER-REVIEW.json", "EVIDENCE-REVIEW.json"):
            self.assertTrue((directory / marker).is_file(), marker)
        self.assertFalse((directory / "source.tar").exists())
        self.assertIn(self.identity().key, self.backend.blocked_workspaces)

    def test_live_descendants_still_require_review_and_leave_logs_in_place(self):
        def started(key):
            self.start_worker(key)
            self.events.parent.mkdir(parents=True)
            self.events.write_text("populated 1\n")

        self.unit.start.side_effect = started
        self.assert_cleanup_requires_review("worker-stop")
        self.assertIn("fixture stdout", (self.control / "worker.stdout").read_text())
        self.assertTrue((self.source / ".git").is_dir())
        self.assertFalse(self.compute.containers)

    def test_control_restart_releases_interrupted_worker_lease_and_keeps_build(self):
        self.assert_restart_releases_lease("running")

    def test_control_restart_releases_lease_when_worker_stop_is_unconfirmed(self):
        self.unit.status.side_effect = OSError("Worker status unavailable")
        self.assert_restart_releases_lease("running")

    def test_control_restart_releases_lease_after_task_cleanup_was_blocked(self):
        self.assert_restart_releases_lease("cleanup_blocked")

    def test_control_restart_only_retires_quiescent_notes_review_objects(self):
        self.assert_restart_releases_lease("running", review_stopped=True)

    def test_control_restart_preserves_review_objects_of_unconfirmed_worker(self):
        self.unit.status.side_effect = OSError("Worker status unavailable")
        self.assert_restart_releases_lease("running", review_stopped=False)

    def assert_restart_releases_lease(self, status, review_stopped=None):
        self.runtime.environments.close()
        env = Environments(self.runtime, self.compute, shared_workspaces=self.source,
                           max_environments=1, max_lease_seconds=0, watch=False)
        self.runtime.environments = env
        self.addCleanup(env.close)
        for key in (self.key, "98-mr-2"):
            (env.directory(key) / "build").mkdir(parents=True, mode=0o700)
        result = env.directory(self.key) / "build" / "cached-result"
        with mock.patch.object(env, "shared_source", return_value=self.source):
            self.assertEqual(env.call(self.key, "note-1", "acquire")["deadline"], 0)
            result.write_text("finished before interruption")
            self.assertEqual(env.call("98-mr-2", "note-2", "acquire")["status"], "waiting")

            job = self.backend.directory(1)
            job.mkdir()
            (job / "state.json").write_text(json.dumps({"status": status, "request": self.request()}))
            marker = job / "EXECUTION-REVIEW.json"
            info = {"reason": "Worker and compute lease not finalized", "slot": self.key}
            if review_stopped is not None:
                info["review_objects"] = "note-1"
                for name in ("review-objects-note-1", "review-objects-note-2"):
                    (self.control / name).mkdir(mode=0o750)
            marker.write_text(json.dumps(info))
            self.backend.close()
            restarted = TaskManager(self.backend.root, self.backend.projects, self.client,
                                    self.backend.factory, launcher=self.unit)
            self.addCleanup(restarted.close)

            state = env.call(self.key, "note-1", "status")
            self.assertEqual((state["status"], state["lease"]), ("destroyed", None))
            self.assertEqual(result.read_text(), "finished before interruption")
            if review_stopped is not None:
                self.assertEqual((self.control / "review-objects-note-1").exists(), not review_stopped)
                self.assertTrue((self.control / "review-objects-note-2").is_dir())
            self.assertTrue(marker.is_file())
            self.assertIn(self.identity().key, restarted.blocked_workspaces)
            with self.assertRaisesRegex(ValueError, "environment lease fenced"):
                env.call(self.key, "note-1", "acquire")
            self.assertEqual(env.call("98-mr-2", "note-2", "acquire")["status"], "running")

    def test_channel_close_failure_preserves_worker_logs(self):
        close = WorkerChannel.server_close

        def fail_after_close(channel):
            close(channel)
            raise OSError("synthetic channel failure")

        with mock.patch.object(WorkerChannel, "server_close", fail_after_close):
            self.assert_cleanup_requires_review("channel-close")
        self.assertTrue(self.diagnostics())

    def test_first_admission_prepares_only_after_continuation_policy_accepts(self):
        self.unit.paths.side_effect = FileNotFoundError
        self.unit.prepare_first = mock.Mock()
        request = self.request()
        request["prior"] = {"workspace_note": 42, "discussion_notes": []}
        request["task"]["body"] = "Continue the previous task"
        refused = self.backend.execute(request)
        self.assertEqual(refused["metadata"]["admission_reason"], "unknown_workspace_ancestry")
        self.unit.prepare_first.assert_not_called()
        self.unit.start.assert_not_called()
        self.unit.paths.side_effect = [FileNotFoundError(), (self.control, self.source)]
        self.backend.execute(self.request(2))
        self.unit.prepare_first.assert_called_once_with(self.key)
        self.unit.start.assert_called_once_with(self.key)
        self.assertTrue((self.source / ".git").is_dir())

    def test_list_does_not_allocate_and_concurrent_first_commands_share_one_lease(self):
        from concurrent.futures import ThreadPoolExecutor
        start_worker = self.unit.start.side_effect
        self.compute.compute_limits = ComputeLimits(4, 4096, 256)
        self.runtime.environments.max_lease_seconds = 600
        self.backend.max_timeout = 600
        self.backend.projects["98"]["timeout_seconds"] = 500
        self.backend.projects["99"] = {}

        def run(key):
            executor = self.backend.active_tasks[1].executor
            executor.compute_limits = {"limits": {"cpus": 3, "memory_mib": 3072, "pids": 192}}
            channel = executor.channel_request
            info = channel({"kind": "compute", "action": "info"})
            self.assertEqual((info["cpus"], info["memory_bytes"], info["pids"], info["max_lease_seconds"]),
                             (3, 3072 * 1024**2, 192, 600))
            self.assertEqual(channel({"kind": "compute", "action": "sessions"}), {"sessions": []})
            self.assertEqual(self.compute.created, 0)
            def open_session(name):
                return channel({"kind": "compute", "action": "open", "session": name,
                                "argv": ["/bin/true"], "tty": False})
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(list(pool.map(open_session, ("first", "second"))),
                                 [{"session": "first"}, {"session": "second"}])
                # An existing terminal can be drained while another tool call
                # holds the acquisition lock to prepare software/dependencies.
                with executor.lease_lock:
                    read = pool.submit(channel, {"kind": "compute", "action": "read", "session": "first"})
                    self.assertIn("active", read.result(timeout=2))
            envs = self.runtime.environments
            self.assertGreater(envs.load(envs.directory(self.key))["deadline"] - envs.clock(), 300)
            self.assertEqual(next(iter(self.compute.containers.values()))["limits"], ComputeLimits(3, 3072, 192))
            start_worker(key)

        self.unit.start.side_effect = run
        request = self.request()
        request["timeout"] = 501
        with self.assertRaisesRegex(ValueError, "invalid AI deadline"):
            self.backend.execute(request)
        self.assertEqual(self.backend.task_budget(99), self.backend.max_timeout)
        _, state = self.execute()
        self.assertEqual(state["request"]["timeout"], 500)
        self.assertEqual(state["evidence_source"], "worker")
        self.assertEqual(self.compute.created, 1)
        self.assertEqual(state["status"], "completed")
        self.assertFalse(self.compute.containers)
        self.assertEqual(len(state["result"]["metadata"]["compute_results"]), 2)

    def test_unlimited_worker_passes_an_unlimited_compute_lease(self):
        self.check_unlimited_task_lease(0)

    def test_compute_lease_caps_an_unlimited_worker(self):
        self.check_unlimited_task_lease(45)

    def check_unlimited_task_lease(self, lease_limit):
        request = self.request()
        request["timeout"] = 0
        with self.assertRaisesRegex(ValueError, "invalid AI deadline"):
            self.backend.execute(request)
        self.backend.max_timeout = 0
        self.runtime.environments.max_lease_seconds = lease_limit
        start_worker = self.unit.start.side_effect
        self.child = ("import json, os\n"
                      "assert os.environ['RA_JOB_DEADLINE'] == 'unlimited'\n"
                      "print(json.dumps(dict(type='text', part=dict(text='reviewed'))))\n"
                      "print(json.dumps(dict(type='step_finish', part=dict(reason='stop'))))\n")

        def run(key):
            executor = self.backend.active_tasks[1].executor
            info = executor.channel_request({"kind": "compute", "action": "info"})
            self.assertIsNone(info["seconds_remaining"])
            with mock.patch.object(executor, "environment", wraps=executor.environment) as runtime:
                self.assertEqual(executor.channel_request({"kind": "compute", "action": "open", "session": "fixture",
                                                          "argv": ["/bin/true"], "tty": False}), {"session": "fixture"})
                self.assertEqual(next(call.kwargs["seconds"] for call in runtime.call_args_list
                                      if call.args == ("acquire",)), lease_limit)
            start_worker(key)

        self.unit.start.side_effect = run
        envs = self.runtime.environments
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        from real_agent.worker_execution import SITE
        with (mock.patch.dict(SITE["resources"]["compute"], max_lease_seconds=lease_limit),
              mock.patch.object(envs, "shared_workspaces", self.tmp),
              mock.patch.object(envs, "shared_source", return_value=self.source)):
            (envs.directory(self.key) / "build").mkdir(parents=True, mode=0o700)
            _, state = self.execute()
        self.assertEqual(state["request"]["timeout"], 0)
        self.assertEqual(state["result"]["status"], "succeeded")
        self.assertFalse(self.compute.containers)

    def test_compute_cleanup_failure_preserves_worker_logs(self):
        start_worker = self.unit.start.side_effect

        def compute_then_exit(key):
            # Exercise the task socket callback and the real Runtime transport.
            self.backend.active_tasks[1].executor.channel_request({"kind": "compute", "action": "open", "session": "cmd",
                                                  "argv": ["/bin/true"], "tty": False})
            start_worker(key)

        self.unit.start.side_effect = compute_then_exit
        self.compute.fail_stop = True
        self.assert_cleanup_requires_review("compute-release")
        self.assertTrue(self.diagnostics())
        self.compute.fail_stop = False

    def test_confirmed_unavailable_compute_preserves_useful_reply(self):
        start_worker = self.unit.start.side_effect
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        self.child = ("print('{\"type\":\"text\",\"part\":{\"text\":\"Verified by reading\"}}')\n"
                      "print('{\"type\":\"step_finish\",\"part\":{\"reason\":\"stop\"}}')\n")

        def run(key):
            executor = self.backend.active_tasks[1].executor
            with mock.patch.object(self.compute, "preflight", side_effect=ValueError("fixture refused")):
                with self.assertRaises(ValueError):
                    executor.channel_request({"kind": "compute", "action": "open", "session": "cmd",
                                              "argv": ["/bin/true"], "tty": False})
            start_worker(key)

        self.unit.start.side_effect = run
        _, state = self.execute()
        result = state["result"]
        self.assertEqual(result["status"], "succeeded", state)
        self.assertTrue(result["metadata"]["compute_unavailable"])
        self.assertIn("Verified by reading", result["body"])
        self.assertIn("尚未执行", result["body"])
        self.assertFalse(self.compute.containers)

    def test_worker_uses_configured_file_limit(self):
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        self.file_limit = 128 * 1024**2
        self.child = ("import resource\n"
                      "assert resource.getrlimit(resource.RLIMIT_FSIZE) == (128 * 1024**2,) * 2\n"
                      "print('x' * 16384, file=sys.stderr)\n"
                      "print('{\"type\":\"text\",\"part\":{\"text\":\"limit inherited\"}}')\n"
                      "print('{\"type\":\"step_finish\",\"part\":{\"reason\":\"stop\"}}')\n")
        with mock.patch("real_agent.worker_execution.WORKER_LOG_LIMIT", 8192):
            task, state = self.execute()
        self.assertEqual(task.state, "simulated", state)
        self.assertEqual(state["result"]["metadata"]["truncated_worker_logs"], ["agent.stderr.log"])

    def test_log_write_failure_retains_original_log(self):
        durable_bytes = evidence.durable_bytes

        def fail_only_retention(path, data):
            if path.name == "agent.stderr.log":
                raise OSError("synthetic log failure")
            return durable_bytes(path, data)

        with mock.patch.object(evidence, "durable_bytes", side_effect=fail_only_retention):
            self.assert_cleanup_requires_review("worker-log")
        self.assertIn("AGENT_EXITED", (self.control / "worker.stderr").read_text())

    def test_large_reply_survives_diagnostic_log_truncation(self):
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        self.child = ("import json\n"
                      "print(json.dumps({'type':'text','part':{'text':'x'*70000}}))\n"
                      "print(json.dumps({'type':'step_finish','part':{'reason':'stop'}}))\n")
        with mock.patch("real_agent.worker_execution.WORKER_LOG_LIMIT", 8192):
            task, state = self.execute()
        self.assertEqual(task.state, "simulated", state)
        self.assertEqual(state["result"]["body"], "x" * 70000 + "\n\n部分 Worker 日志已截断。")
        self.assertEqual(state["result"]["metadata"]["truncated_worker_logs"], ["agent.stdout.log"])

    def test_evidence_failure_after_confirmed_cleanup_retains_source_and_logs(self):
        with mock.patch("real_agent.worker_execution.stable_capture", side_effect=OSError):
            task, state = self.execute()
        self.assertEqual((task.state, state["status"]), ("needs_review", "completed"))
        self.assertTrue(state["result"]["metadata"]["review_required"])
        self.assertFalse(state["result"]["metadata"]["cleanup_blocked"])
        directory = self.backend.directory(1)
        self.assertTrue((directory / "EVIDENCE-REVIEW.json").is_file())
        self.assertFalse((directory / "EXECUTION-REVIEW.json").exists())
        self.assertTrue(self.diagnostics())
        self.assertTrue((self.source / ".git").is_dir())
        self.assertFalse(self.backend.blocked_workspaces)
        self.backend.recover()
        self.assertFalse(self.backend.blocked_workspaces)
        self.unit.activation.call.side_effect = lambda *_args, **_kwargs: self.observed.update(
            ActiveState="inactive", SubState="dead")
        self.child = """print('{"type":"text","part":{"text":"next task"}}')
print('{"type":"step_finish","part":{"reason":"stop"}}')
"""
        next_result = self.backend.execute(self.request(2))
        self.assertEqual(next_result["status"], "succeeded", next_result)
        self.assertTrue((directory / "EVIDENCE-REVIEW.json").is_file())
