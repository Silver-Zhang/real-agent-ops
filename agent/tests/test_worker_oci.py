"""Real pinned CLI and tools inside a local synthetic rootless OCI runtime.

The Docker adapter and system-level unit require their own manual acceptance.
"""
from __future__ import annotations

import base64
from dataclasses import replace
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
import time
import unittest
from real_agent.deployment import SETTINGS, WORKER_UID
from unittest import mock

from real_agent import control_worker
from real_agent.config import ConfigError
from real_agent.control_worker import ControlWorkerExecutor
from real_agent.environments import Environments
from real_agent.deployment import mr_path
from real_agent.gitlab import GitLabClient, RecordingTransport
from real_agent.ingress import Ingress
from real_agent.worker import Worker
from tests.support import make_config, make_store, headers, encoded, note_payload
from real_agent.local_docker import STANDARD_IMAGE, require_limits
from real_agent.worker_execution import WorkerExecutor
from tests.gitsupport import git
from tests.test_opencode import LocalProvider, PipelineFixture, ScriptedModel, event_stream
from tests.test_compute_environments import FakeEnvironment

PLATFORM_RULES = Path(__file__).resolve().parents[1] / "deploy/worker/Agent.md"


class PodmanFixture(FakeEnvironment):
    def __init__(self, prefix):
        super().__init__()
        self.prefix = prefix

    def call(self, *args):
        return subprocess.run([*self.prefix, *args], capture_output=True, check=True, timeout=20).stdout

    def flags(self, name, network="none"):
        return ["--name", name, "--pull=never", f"--network={network}", "--volume", "/usr:/usr:ro",
                "--cap-drop=all", "--security-opt=no-new-privileges", "--cpus=2", "--memory=2048m",
                "--pids-limit=128", "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m"]

    def create_environment(self, name, owner, source, build, *, shared=False, image=STANDARD_IMAGE):
        assert image == STANDARD_IMAGE
        destination = "/workspace" if shared else "/src"
        self.call("create", *self.flags(name), "--volume", f"{source}:{destination}:ro", "--volume", f"{build}:/build",
                  "--workdir=/build", "ra-worker-synthetic:local", "/bin/sleep", "infinity")
        return super().create_environment(name, owner, source, build, shared=shared, image=image)

    def start(self, container):
        self.call("start", container)
        super().start(container)

    def stop(self, container):
        if self.containers[container]["Running"]:
            self.call("kill", container)
        super().stop(container)

    def remove_environment(self, container):
        self.call("rm", container)
        super().remove_environment(container)

    def verify_environment_limits(self, container, limits=None):
        output = self.call("exec", container, "/bin/cat", "/sys/fs/cgroup/cpu.max",
                           "/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/pids.max")
        require_limits(output.decode().splitlines())

    def verify_shared_workspace(self, container, source, build):
        self.call("exec", container, "/bin/sh", "-c", "test -r /workspace && test -w /build")

    def terminal_command(self, container, argv, tty):
        return [*self.prefix, "exec", *(["-it"] if tty else []), container, *argv], os.environ.copy()


class SharedOCIFixture(Environments):
    def shared_source(self, directory):
        # The systemd guest tests the production ownership and named ACLs.
        # This fixture tests the CLI/PTY against real OCI mounts.
        return self.shared_workspaces / mr_path(directory.name) / "repo"


class OCIWorker:
    def __init__(self, root, podman, binary):
        self.root, self.podman, self.binary = root, podman, binary
        self.build = None
        self.uid = os.getuid()
        self.process = None
        lib = root / "unprivileged" / "real_agent"
        lib.mkdir(parents=True)
        wrapper = Path(__file__).parents[1] / "tools" / "ra-compute"
        shutil.copyfile(wrapper, root / "unprivileged" / "ra-compute")
        (root / "unprivileged/model-api-key").write_text("oci-fixture")
        (root / "unprivileged" / "ra-compute").chmod(0o755)
        shutil.copy2(shutil.which("rg") or "/usr/bin/rg", root / "unprivileged/rg")
        share = root / "share"
        (share / "skills/platform-demo").mkdir(parents=True)
        shutil.copyfile(PLATFORM_RULES, share / "AGENTS.md")
        shutil.copytree(PLATFORM_RULES.parent / "skills", share / "skills", dirs_exist_ok=True)
        (share / "skills/platform-demo/SKILL.md").write_text(
            "---\nname: platform-demo\ndescription: PLATFORM_SKILL_93\n---\nShared test fixture.\n")
        self.adapters = root / "worker-root/opt/real-agent/adapters"
        self.adapters.mkdir(parents=True)
        fixture = self.adapters / "fixture-cli"
        fixture.write_text("""#!/bin/bash
set -eu
cat >/tmp/continuation-goal
grep -q 'Continue this synthetic workspace' /tmp/continuation-goal
test "$(git log -1 --format=%s)" = synthetic
test -f helper.c
printf 'second agent\n' > continued.txt
cat > main.c <<'SOURCE'
#include <stdio.h>
int helper(void);
int main(void) { puts("follow-up binary"); return helper(); }
SOURCE
python3 -B -m real_agent.compute_terminal run /bin/sh -ec '
    test -f /build/passed
    cmake --build /build
    ctest --output-on-failure
    /build/example
' >&2
echo 'Verified previous build cache'
""")
        fixture.chmod(0o755)
        for name in ("__init__.py", "agent_backend.py", "sandbox_client.py", "worker_runner.py",
                     "compute_terminal.py", "workflows.py", "review_workflow.py", "review_evidence.py",
                     "review_roles.py", "auto_selector.py"):
            source = Path(__file__).parents[1] / "real_agent" / name
            shutil.copyfile(source, lib / name)

    def paths(self, key):
        relative = mr_path(key)
        control = self.root / "channels" / relative
        source = self.root / "workspaces" / relative / "repo"
        for path in (control, source):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return control, source

    def status(self, key):
        code = self.process.poll() if self.process is not None else None
        return {"ActiveState": "inactive" if self.process is None else "active",
                "SubState": "running" if code is None else "exited",
                "Result": "success" if code == 0 else "failed", "ExecMainStatus": str(code), "ExecMainCode": "1"}

    def require_quiescent(self, key):
        if self.process is not None:
            raise ValueError("fixture Worker has not been stopped")

    def start(self, key):
        control, source = self.paths(key)
        home = source.parent / "home"
        home.mkdir(exist_ok=True)
        self.name = "ra-worker-worker-" + str(os.getpid())
        argv = [*self.podman.prefix, "run", *self.podman.flags(self.name, network="host"), "--workdir=/workspace",
                "--volume", f"{control}:/control:ro", "--volume", f"{source}:/workspace",
                "--volume", f"{self.root / 'unprivileged'}:/agent:ro",
                "--volume", f"{self.adapters}:/opt/real-agent/adapters:ro",
                "--volume", f"{self.root / 'share'}:/opt/real-agent/share:ro", "--volume", f"{home}:/home/agent",
                "--volume", f"{self.binary}:/opencode:ro",
                "--env", "CREDENTIALS_DIRECTORY=/agent", "--env", "PWD=/workspace",
                "--env", "PYTHONPATH=/agent", "--env", "RA_OPENCODE=/opencode",
                "--env", "PATH=/agent:/usr/bin:/bin",
                "--env", "RA_JOB_SOCKET=/control/job.sock", "--env", "HOME=/home/agent",
                "--env", "GIT_CONFIG_NOSYSTEM=1",
                "ra-worker-synthetic:local", "/usr/bin/python3", "-B", "-m", "real_agent.worker_runner"]
        if self.build:
            argv[argv.index("--workdir=/workspace"):argv.index("--workdir=/workspace")] = [
                "--volume", f"{self.build}:/build:ro"]
        with (control / "worker.stdout").open("ab") as stdout, (control / "worker.stderr").open("ab") as stderr:
            self.process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)

    def stop(self, key, *, cancel_pending_start=False):
        if self.process.poll() is None:
            self.podman.call("kill", self.name)
        self.process.wait(timeout=20)
        self.podman.call("rm", self.name)
        self.process = None


def bash(command):
    return ("bash", {"command": command, "description": "Run synthetic fixture operation",
                     "timeout": 120000, "workdir": "/workspace"})


@unittest.skipUnless(os.getenv("RA_TEST_OCI_ROOT") and os.getenv("RA_TEST_OPENCODE_BIN"),
                     "set verified OpenCode and isolated local OCI fixture store")
class RealWorkerTests(PipelineFixture):
    def provider_settings(self, callback):
        upstream = LocalProvider(callback)
        self.addCleanup(upstream.close)
        return {"model": "model", "endpoint": upstream.endpoint, "context_tokens": 131072,
                "output_tokens": 8192, "timeout": 0}

    def test_review_uses_pinned_diff_and_only_reports_adjudicated_findings(self):
        root = Path(os.environ["RA_TEST_OCI_ROOT"])
        podman = PodmanFixture(["/usr/bin/podman", "--root", str(root / "store"), "--runroot", str(root / "run")])
        launcher = OCIWorker(self.tmp / "worker", podman, Path(os.environ["RA_TEST_OPENCODE_BIN"]))
        original = "def lookup(items, index):\n    if index < 0:\n        return None\n    if index < len(items):\n        return items[index]\n"
        base = self.origin.commit({"lookup.py": original})
        self.origin.commit({"lookup.py": original.replace("index < 0", "index <= -1").replace("< len", "<= len")})
        self.origin.push()
        correct = dict(title="Upper bound includes the first invalid index", body="index == len(items) raises IndexError.",
                       path="lookup.py", line=4, side="new", severity="high", evidence="index <= len(items)")
        decoy = dict(correct, title="Negative indices are accepted", line=2, evidence="index <= -1")
        observed = {}
        read_results = {}

        def verify_reads():
            self.assertEqual(set(read_results), {"correctness", "tests", "adjudicator"})
            for role in ("correctness", "tests"):
                self.assertIn('"new_path": "lookup.py"', read_results[role])
            self.assertIn("if index <= len(items):", read_results["adjudicator"])

        def model(body):
            if not body.get("tools"):
                return event_stream(text="Review fixture")
            user = next(message for message in body["messages"] if message["role"] == "user")
            task = json.loads(user["content"])
            role = task["role"]
            replies = [message["content"] for message in body["messages"] if message["role"] == "tool"]
            if not replies:
                path = "source/lookup.py" if role == "adjudicator" else "manifest.json"
                return event_stream(tool=("read", {"filePath": path}))
            read_results[role] = replies[-1]
            observed[role] = (body["model"], body.get("reasoning_effort"), task["diff_refs"]["head_sha"])
            if role == "adjudicator":
                decisions = []
                for item in task["candidates"]:
                    true_issue = item["line"] == 4 and "<= len(items)" in item["original_line"]
                    decisions.append({"id": item["id"], "verdict": "accept" if true_issue else "reject",
                                      "reason": "Compared with the committed condition.", **correct,
                                      "verification": {"path": item["path"], "side": item["side"],
                                                       "line": item["line"], "quote": item["original_line"]}})
                return event_stream(text=json.dumps({"decisions": decisions, "limitations": []}))
            findings = [correct] if role == "correctness" else [decoy]
            return event_stream(text=json.dumps({"findings": findings, "limitations": []}))

        settings = {**self.provider_settings(model), "model": "model-selected", "effort": "high"}
        backend = self.broker(lambda source, jobs: WorkerExecutor(source, self.client, jobs, launcher, settings),
                              worker_workspace=True)
        request = self.request()
        self.route_as(backend, "review")
        request["task"]["body"] = "@real-agent 请审核这个 MR，重点看边界条件。"
        request["baseline"].update(base_sha=base, start_sha=base)
        request["timeout"] = 90
        start = time.monotonic()
        result = backend.execute(request)
        open_seconds = time.monotonic() - start
        self.assertEqual(result["status"], "succeeded", result)
        report = result["metadata"]["mr_review"]
        self.assertEqual(report["status"], "complete", report)
        self.assertEqual([(item["path"], item["line"]) for item in report["findings"]], [("lookup.py", 4)])
        expected = ("model-selected", "high", self.origin.head)
        self.assertEqual(observed, dict.fromkeys(("correctness", "tests", "adjudicator"), expected))
        verify_reads()
        self.assertEqual(backend.execute(request), result)

        # GitLab retains the MR head ref when its source branch disappears.
        # Its review reads the task's object pack, independently of the checkout.
        git("update-ref", "refs/merge-requests/1/head", self.origin.head, cwd=self.origin.bare)
        git("update-ref", "-d", "refs/heads/" + self.origin.branch, cwd=self.origin.bare)
        _control, checkout = launcher.paths("98-mr-1")
        (checkout / "lookup.py").write_text("# unrelated local edits\n")
        request["task"]["note_id"] = 2
        request["baseline"]["closed"] = True
        read_results.clear()
        start = time.monotonic()
        historical = backend.execute(request)
        self.assertEqual(historical["status"], "succeeded", historical)
        self.assertTrue(historical["metadata"]["review_baseline_verified"])
        self.assertEqual(historical["metadata"]["mr_review"]["findings"], report["findings"])
        verify_reads()
        self.assertEqual((checkout / "lookup.py").read_text(), "# unrelated local edits\n")
        if os.getenv("RA_TEST_REVIEW_TIMINGS") == "1":
            print(f"OPENCODE_REVIEW open_seconds={open_seconds:.3f} closed_seconds={time.monotonic() - start:.3f}")

    def test_native_subagent_can_read_and_parent_replies_to_a_goal_only(self):
        root = Path(os.environ["RA_TEST_OCI_ROOT"])
        podman = PodmanFixture(["/usr/bin/podman", "--root", str(root / "store"), "--runroot", str(root / "run")])
        launcher = OCIWorker(self.tmp / "worker", podman, Path(os.environ["RA_TEST_OPENCODE_BIN"]))
        requests = []

        def model(body):
            if not body.get("tools"):
                return event_stream(text="Fixture title")
            messages = json.dumps(body["messages"])
            requests.append(body)
            if "call-task" in messages:
                self.assertIn("CHILD_RESULT_63", messages)
                return event_stream(text="The program returns 1.")
            if "CHILD_PROMPT_63" in messages:
                if "call-read" not in messages:
                    return event_stream(tool=("read", {"filePath": "/workspace/main.c"}))
                self.assertIn("return 1;", messages)
                return event_stream(text="CHILD_RESULT_63")
            self.assertIn("What does this program return?", messages)
            return event_stream(tool=("task", {"description": "Check return value", "prompt": "CHILD_PROMPT_63",
                                               "subagent_type": "explore"}))

        settings = self.provider_settings(model)
        backend = self.broker(lambda m, r: WorkerExecutor(m, self.client, r, launcher, settings),
                              worker_workspace=True)
        request = self.request()
        request["task"]["body"] = "What does this program return?"
        request["timeout"] = 45
        result = backend.execute(request)
        self.assertEqual(result["status"], "succeeded", backend.status(1))
        self.assertEqual(result["body"], "The program returns 1.")
        self.assertTrue(result["executor_session_id"].startswith("ses_"))
        self.assertGreaterEqual(len(requests), 4)
        self.assertEqual(podman.created, 0)

    def test_two_runtime_containers_overlap_and_waiter_uses_released_slot(self):
        root = Path(os.environ["RA_TEST_OCI_ROOT"])
        podman = PodmanFixture(["/usr/bin/podman", "--root", str(root / "store"), "--runroot", str(root / "run")])
        sources = self.tmp / "runtime-test-workspaces"
        env = SharedOCIFixture(self.runtime, podman, shared_workspaces=sources, max_environments=2, watch=False)
        self.addCleanup(env.close)
        keys = ["98-mr-1", "98-mr-2", "99-mr-1"]
        for key in keys:
            repo = sources / mr_path(key) / "repo"
            repo.mkdir(parents=True)
            (repo / "marker").write_text(key)
            (env.directory(key) / "build").mkdir(mode=0o700, parents=True)

        def call(number, action, **params):
            return env.call(keys[number - 1], f"note-{number}", action, **params)

        for number in (1, 2):
            self.assertEqual(call(number, "acquire")["status"], "running")
            call(number, "open", session="build", tty=False,
                 argv=["/bin/sh", "-ec", "cat /workspace/marker > received; sleep 120"])
        for number in (1, 2):
            directory = env.directory(keys[number - 1])
            output = directory / "build" / "received"
            for _ in range(40):
                if output.exists() and output.read_text() == keys[number - 1]:
                    break
                time.sleep(.05)
            else:
                self.fail("build marker not produced in its own OCI environment")
            self.assertTrue(call(number, "read", session="build")["active"])
        self.assertEqual(call(3, "acquire")["status"], "waiting")
        self.assertEqual(call(1, "abort")["status"], "destroyed")
        self.assertTrue(call(2, "read", session="build")["active"])
        env.retention("workspace", key=keys[0], apply=True)
        self.assertFalse(env.directory(keys[0]).exists())
        self.assertTrue(call(2, "read", session="build")["active"])
        self.assertEqual((env.directory(keys[1]) / "build" / "received").read_text(), keys[1])
        self.assertEqual(call(3, "acquire")["status"], "running")
        self.assertEqual(call(2, "release")["status"], "destroyed")
        self.assertEqual(call(3, "release")["status"], "destroyed")
        self.assertFalse(podman.containers)

    def test_real_container_pty_background_and_reconnect(self):
        root = Path(os.environ["RA_TEST_OCI_ROOT"])
        podman = PodmanFixture(["/usr/bin/podman", "--root", str(root / "store"), "--runroot", str(root / "run")])
        environments = Environments(self.runtime, podman, max_lease_seconds=300)
        self.addCleanup(environments.close)

        def call(verb, note=1, **params):
            return environments.call("98-mr-3", "note-" + str(note), verb, **params)

        def write(note, session, raw):
            call("write", note, session=session, data=base64.b64encode(raw).decode())

        def wait(note, session, marker, offset=0):
            output = bytearray()
            for _ in range(120):
                page = call("read", note, session=session, offset=offset)
                offset = page["offset"]
                output.extend(base64.b64decode(page["data"]))
                if marker in output:
                    return offset
                time.sleep(.05)
            self.fail(bytes(output))

        call("acquire", mode="persistent")
        call("open", session="first")
        call("open", session="second")
        write(1, "first", b"export HANDOFF=kept; (sleep 2; echo job > /build/background)& printf 'ready-%d\\n' 91\n")
        offset = wait(1, "first", b"ready-91")
        write(1, "second", b"gdb -q -nx /bin/true\n")
        debugger = wait(1, "second", b"(gdb)")
        write(1, "second", b"set disable-randomization off\nstarti\n")
        wait(1, "second", b"Program stopped.", debugger)
        write(1, "second", b"set confirm off\nquit\nexit\n")
        call("release")
        call("acquire", 2, mode="paused")
        self.assertEqual(podman.created, 1)
        write(2, "first", b"wait; cat /build/background; printf 'continued-%s\\n' \"$HANDOFF\"; exit\n")
        wait(2, "first", b"continued-kept", offset)
        call("release", 2)
        call("destroy", 2)
        self.assertFalse(podman.containers)
        self.assertEqual((environments.directory("98-mr-3") / "build/background").read_text(), "job\n")

    def test_control_webhook_shared_bind_real_cli_and_raw_reply(self):
        root = Path(os.environ["RA_TEST_OCI_ROOT"])
        podman = PodmanFixture(["/usr/bin/podman", "--root", str(root / "store"), "--runroot", str(root / "run")])
        launcher = OCIWorker(self.tmp / "worker", podman, Path(os.environ["RA_TEST_OPENCODE_BIN"]))
        control, source = launcher.paths("98-mr-1")
        other = launcher.paths("98-mr-2")[1]
        (other / "other-mr-sentinel").write_text("private")
        environments = SharedOCIFixture(self.runtime, podman, shared_workspaces=launcher.root / "workspaces",
                                            data_root=self.tmp / "runtime-environments")
        self.runtime.environments = environments
        self.addCleanup(environments.close)
        launcher.build = environments.data_directory(environments.directory("98-mr-1")) / "build"
        launcher.build.mkdir(mode=0o700, parents=True)
        self.origin.commit({"CMakeLists.txt": "cmake_minimum_required(VERSION 3.12)\nproject(synthetic C)\n"
                            "enable_testing()\nadd_executable(sample main.c helper.c)\nadd_test(NAME sample COMMAND sample)\n"})
        self.origin.push()

        model = ScriptedModel([
            bash(f"test ! -e /var/run/docker.sock && test ! -e {SETTINGS['CONTROL_HOME']} && "
                 "test ! -e /workspace/other-mr-sentinel && "
                 "printf 'int helper(void) {return 0;}\\n' > helper.c && "
                 "printf 'int helper(void); int main(void) {return helper();}\\n' > main.c"),
            bash("/agent/ra-compute run --tty /bin/sh -euc 'test -r /workspace/helper.c; test ! -w /workspace; "
                 "cmake /workspace; cmake --build .; ctest --output-on-failure; touch /build/passed' "
                 "&& test -r /build/passed"),
        ])
        settings = self.provider_settings(model)
        backend = self.broker(lambda m, r: WorkerExecutor(m, self.client, r, launcher, settings),
                              worker_workspace=True)
        transport = RecordingTransport([
            (200, json.dumps({"target_project_id": 98, "iid": 1, "source_project_id": 98, "source_branch": "main", "sha": self.origin.head}).encode()),
            (201, b'{"id":9123}')])
        gitlab = GitLabClient("https://gitlab.example.invalid", "SYNTHETIC_CONTROL_ONLY", transport=transport)
        store = make_store(str(self.tmp / "control"))
        config = make_config(allowed_projects=("lab/synthetic",))
        ingress = Ingress(config, store)
        comment = "@real-agent Implement the synthetic helper and decide how to verify it."
        payload = note_payload(note_id=123, project_path="lab/synthetic", iid=1, body=comment)
        accept = lambda: ingress.handle(headers(), encoded(payload), "127.0.0.1")
        worker = Worker(store=store, executor=ControlWorkerExecutor(backend, gitlab.baseline), gitlab=gitlab,
                        timeout_seconds=45)
        self.assertEqual(accept()[0], 200)
        self.assertTrue(worker.process_one())
        self.assertEqual(store.get_task(123).state, "replied", backend.status(123))
        self.assertEqual(backend.status(123)["request"]["task"]["body"], comment)
        self.assertFalse((control / "request.json").exists())
        state = backend.status(123)
        events = [json.loads(line) for line in (backend.directory(123) / "agent.stdout.log").read_text().splitlines()]
        raw = "".join(event.get("part", {}).get("text", "") for event in events if event.get("type") == "text")
        stderr = (backend.directory(123) / "agent.stderr.log").read_text()
        diagnostics = [json.loads(line.removeprefix("RA_WORKER ")) for line in stderr.splitlines()
                       if line.startswith("RA_WORKER ")]
        self.assertEqual(diagnostics[-1]["stage"], "WORKER_EXITED")
        self.assertEqual(diagnostics[-1]["exit_code"], 0)
        self.assertGreaterEqual(model.calls, 2)
        reply = transport.requests[-1]
        self.assertEqual(reply["method"], "POST")
        self.assertIn(payload["object_attributes"]["discussion_id"], reply["url"])
        self.assertEqual(json.loads(reply["body"])["body"],
                         f"{raw}\n\n本次 MR 基线提交 `{self.origin.head}`\n\n<!-- real-agent:note-123 -->")
        self.assertEqual(state["result"]["metadata"]["compute_results"][0]["exit_code"], 0, state)
        self.assertTrue((launcher.build / "passed").is_file())
        self.assertEqual(len(state["result"]["metadata"]["compute_results"][0]["log_sha256"]["stdout"]), 64)
        self.assertIn("helper.c", backend.artifact(123)["patch"])
        self.assertEqual((other / "other-mr-sentinel").read_text(), "private")
        self.assertEqual(environments.call("98-mr-1", "note-123", "status")["status"], "destroyed")
        self.assertEqual(accept()[0], 200)
        self.assertFalse(worker.process_one())
        self.assertEqual(len(transport.requests), 2)

    def test_configured_text_backend_uses_normal_control_worker_entry(self):
        root = Path(os.environ["RA_TEST_OCI_ROOT"])
        podman = PodmanFixture(["/usr/bin/podman", "--root", str(root / "store"), "--runroot", str(root / "run")])
        agent_commit = "f" * 40
        launcher = OCIWorker(self.tmp / agent_commit, podman, Path(os.environ["RA_TEST_OPENCODE_BIN"]))
        data_root = self.tmp / "runtime-data"
        (data_root / "98/mr-1/build").mkdir(parents=True, mode=0o700)
        self.runtime.environments = SharedOCIFixture(self.runtime, podman, watch=False,
                                                     shared_workspaces=launcher.root / "workspaces", data_root=data_root)
        self.addCleanup(self.runtime.environments.close)
        marker = launcher.root / "RELEASE_COMMIT"
        marker.write_text(agent_commit + "\n")
        binary = launcher.adapters / "fixture-cli"
        binary.write_text("""#!/bin/sh
set -eu
test "$HOME" = /home/agent/backends/fixture-cli
test -z "${OPENCODE_CONFIG_CONTENT-}"
grep -q 'TEXT_BACKEND_MARKER'
printf 'plain response from workspace %s' "$(pwd)"
""")
        entry = {"type": "text-command", "binary": str(binary),
                 "sha256": hashlib.sha256(binary.read_bytes()).hexdigest()}
        settings = {"root": str(self.tmp / "control-jobs"), "worker": {"uid": WORKER_UID, "workspaces": "/fixture"},
                    "projects": {"98": {"path": "lab/synthetic", "remote": self.origin.url}},
                    "backend": "fixture-cli", "backends": {"fixture-cli": entry}}
        config = replace(make_config(allowed_projects=("98",), dry_run=True), task_root=str(self.tmp / "control-jobs"), worker_settings=settings)
        # The test release is owned by the invoking developer. The real binary
        # path, mode and digest checks, Control factory, Git, Runner and OCI run.
        with (mock.patch.dict(control_worker.SETTINGS, WORKER_REPOS=str(self.tmp / "worker-repos")),
              mock.patch.object(control_worker, "WORKER_ROOT", launcher.root / "worker-root"),
              mock.patch.object(control_worker, "trusted_path"), mock.patch.object(control_worker, "worker_uid", return_value=WORKER_UID),
              mock.patch.object(control_worker, "WORKER_WORKSPACES", "/fixture"),
              mock.patch.object(control_worker, "SystemWorker", return_value=launcher),
              mock.patch.object(control_worker, "GitLabClient") as api,
              mock.patch.object(control_worker, "RuntimeClient", return_value=self.client)):
            api.return_value.baseline.side_effect = lambda task, **policy: self.baseline()
            marker.write_text("e" * 40 + "\n")
            with self.assertRaisesRegex(ConfigError, "commit"):
                control_worker.build_worker_executor(config)
            marker.write_text(agent_commit + "\n")
            with mock.patch.dict(entry, sha256="0" * 64), self.assertRaisesRegex(ConfigError, "digest"):
                control_worker.build_worker_executor(config)
            with mock.patch.dict(settings, backend="unregistered"), self.assertRaisesRegex(ConfigError, "not registered"):
                control_worker.build_worker_executor(config)
            executor = control_worker.build_worker_executor(config)
        executor.manager.task_router.decide = lambda *_: {"base": "discussion", "cli": "keep", "model": "keep", "effort": "keep",
                                                            "auto_effort": "low", "action": "task", "review_mode": "inline"}
        self.addCleanup(executor.close)
        store = make_store(str(self.tmp / "text-control"))
        payload = note_payload(note_id=99, project_id=98, project_path="lab/synthetic", iid=1,
                               body="@real-agent TEXT_BACKEND_MARKER")
        self.assertEqual(Ingress(config, store).handle_payload(payload)[1]["status"], "queued")
        self.assertTrue(Worker(store=store, executor=executor, gitlab=None, dry_run=True).process_one())
        state = executor.manager.status(99)
        self.assertEqual(state["agent_commit"], agent_commit)
        self.assertNotEqual(state["request"]["baseline"]["head_sha"], state["agent_commit"])
        result = state["result"]
        self.assertEqual(result["status"], "succeeded", result)
        self.assertEqual(result["body"], "plain response from workspace /workspace")
        self.assertEqual(result["metadata"]["adapter"], "fixture-cli")
        self.assertEqual(result["metadata"]["compute_results"], [])
        self.assertIsNone(result["executor_session_id"])

    def test_real_native_session_and_rules_follow_the_discussion(self):
        root = Path(os.environ["RA_TEST_OCI_ROOT"])
        podman = PodmanFixture(["/usr/bin/podman", "--root", str(root / "store"), "--runroot", str(root / "run")])
        launcher = OCIWorker(self.tmp / "worker", podman, Path(os.environ["RA_TEST_OPENCODE_BIN"]))
        self.origin.commit({"AGENTS.md": "Project rule PROJECT_RULE_94.\n",
                            ".opencode/skills/project-demo/SKILL.md":
                            "---\nname: project-demo\ndescription: PROJECT_SKILL_94\n---\nProject fixture.\n"})
        self.origin.push()
        model = ScriptedModel([
            ("glob", {"path": "/workspace", "pattern": "**/main.c"}),
            ("grep", {"path": "/workspace", "pattern": "int main", "include": "*.c"}),
            ("read", {"filePath": "/workspace/main.c"}),
        ])
        settings = self.provider_settings(model)
        backend = self.broker(lambda m, r: WorkerExecutor(m, self.client, r, launcher, settings),
                              worker_workspace=True)
        store = make_store(str(self.tmp / "conversation"))
        config = make_config(allowed_projects=("lab/synthetic",), dry_run=True)
        ingress = Ingress(config, store)
        worker = Worker(store=store, executor=ControlWorkerExecutor(backend, lambda task: self.baseline()),
                        gitlab=None, dry_run=True, timeout_seconds=45)
        sessions = []
        for note, discussion, goal in ((71, "thread-a", "FIRST_THREAD_MARKER"),
                                       (72, "thread-b", "OTHER_THREAD_MARKER"),
                                       (73, "thread-a", "FOLLOW_UP_MARKER"),
                                       (74, "thread-a", "RESTART_MARKER")):
            if note == 72:
                model.tools.append(bash("printf 'shared-edit' > fixture-edit.txt"))
            elif note == 73:
                model.tools.append(bash("cat fixture-edit.txt"))
            elif note == 74:
                shutil.rmtree(launcher.root / "workspaces/98/mr-1/home")
            payload = note_payload(note_id=note, project_id=98, project_path="lab/synthetic", iid=1,
                                   discussion_id=discussion, body="@real-agent " + goal)
            self.assertEqual(ingress.handle_payload(payload)[1]["status"], "queued")
            self.assertTrue(worker.process_one())
            state = backend.status(note)
            self.assertEqual(state["result"]["status"], "succeeded", state)
            sessions.append(state["result"]["executor_session_id"])
            self.assertTrue(sessions[-1])
            envelope = json.dumps(model.messages[-1])
            self.assertIn(goal, envelope)
            if note == 71:
                self.assertIn(json.dumps(PLATFORM_RULES.read_text().strip())[1:-1], envelope)
                results = {message["tool_call_id"]: message["content"]
                           for message in model.messages[-1]["messages"] if message["role"] == "tool"}
                self.assertIn("main.c", results["call-glob"])
                self.assertIn("int main(void) { return 1; }", results["call-grep"])
                self.assertIn("return 1;", results["call-read"])
                for marker in ("PROJECT_RULE_94", "PROJECT_SKILL_94", "PLATFORM_SKILL_93"):
                    self.assertTrue(marker in envelope, marker)
                self.assertIn("Inspect GitLab pipelines and job traces", envelope)
            if note == 72:
                self.assertNotIn("FIRST_THREAD_MARKER", envelope)
            if note == 73:
                self.assertIn("FIRST_THREAD_MARKER", envelope)
                self.assertNotIn("OTHER_THREAD_MARKER", envelope)
                self.assertIn("Synthetic task complete", envelope)
                self.assertIn("shared-edit", envelope)
                self.assertEqual(state["context_note_ids"], [71])
            if note == 74:
                self.assertIn("native session is missing", envelope)
                self.assertIn("FIRST_THREAD_MARKER", envelope)
                self.assertNotIn("OTHER_THREAD_MARKER", envelope)
                self.assertNotEqual(sessions[3], sessions[0])
                self.assertEqual((launcher.root / "workspaces/98/mr-1/repo/fixture-edit.txt").read_text(), "shared-edit")
        self.assertEqual(sessions[0], sessions[2])
        self.assertNotEqual(sessions[0], sessions[1])

    def test_opencode_direct_edit_git_compute_debug_and_continue(self):
        root = Path(os.environ["RA_TEST_OCI_ROOT"])
        podman = PodmanFixture(["/usr/bin/podman", "--root", str(root / "store"), "--runroot", str(root / "run")])
        launcher = OCIWorker(self.tmp / "worker", podman, Path(os.environ["RA_TEST_OPENCODE_BIN"]))
        other = self.tmp / "worker/workspaces/98/mr-2/repo"
        other.mkdir(parents=True)
        (other / "secret").write_text("other-MR sentinel")
        self.origin.commit({"mpi.c": "#include <mpi.h>\n#include <stdio.h>\nint main(int argc, char **argv) { int rank; MPI_Init(&argc, &argv); MPI_Comm_rank(MPI_COMM_WORLD, &rank); printf(\"rank=%d\\n\", rank); MPI_Barrier(MPI_COMM_WORLD); MPI_Finalize(); return 0; }\n",
                            "omp.c": "#include <omp.h>\n#include <stdio.h>\nint main(void) { int threads = 0;\n#pragma omp parallel reduction(+:threads)\nthreads += 1;\nprintf(\"threads=%d\\n\", threads); return threads != 2; }\n",
                            "stable.cpp": 'extern "C" int stable() {return 0;}\n',
                            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.12)\nproject(synthetic C CXX)\n"
                            "enable_testing()\nadd_executable(example main.c helper.c stable.cpp)\nadd_test(NAME synthetic COMMAND example)\n"})
        self.origin.push()
        launcher.paths("98-mr-1")
        environments = SharedOCIFixture(self.runtime, podman, shared_workspaces=launcher.root / "workspaces",
                                        data_root=self.tmp / "runtime-environments")
        launcher.build = environments.data_directory(environments.directory("98-mr-1")) / "build"
        launcher.build.mkdir(mode=0o700, parents=True)
        self.runtime.environments = environments
        self.addCleanup(environments.close)
        first = ScriptedModel([
            bash(f"test ! -e /var/run/docker.sock && test ! -e {SETTINGS['CONTROL_HOME']} && "
                 "test ! -e /workspace/../workspaces/98/mr-2/repo/secret && "
                 "printf 'int helper(void) {return 0;}\\n' > helper.c && "
                 "printf 'int helper(void); int main(void) {return helper();}\\n' > main.c && "
                 "git -c user.name=Fixture -c user.email=fixture@example.invalid add main.c helper.c && "
                 "git -c user.name=Fixture -c user.email=fixture@example.invalid commit -m synthetic"),
            bash("set -e; ra() { /agent/ra-compute \"$@\"; }; "
                 "ra run /bin/sh -c 'cmake -DCMAKE_BUILD_TYPE=Debug /workspace && "
                 "cmake --build /build && ctest --output-on-failure && "
                 "gdb -nx -batch -ex \"set disable-randomization off\" -ex \"break helper\" "
                 "-ex run -ex bt /build/example && /usr/bin/mpicc.openmpi /workspace/mpi.c -o /build/mpi && "
                 "/usr/bin/mpirun.openmpi --allow-run-as-root --mca btl self,vader -np 2 /build/mpi && "
                 "gcc -fopenmp /workspace/omp.c -o /build/omp && OMP_NUM_THREADS=2 /build/omp && touch /build/passed'"),
        ])
        settings = self.provider_settings(first)
        adapter = "opencode"
        backend = self.broker(lambda m, r: WorkerExecutor(m, self.client, r, launcher, settings,
                                                         default_adapter=adapter, adapters=(adapter,)),
                              worker_workspace=True)
        request = self.request()
        request["timeout"] = 90
        request["task"]["body"] = "Use native tools on this synthetic fixture."
        result = backend.execute(request)
        self.assertEqual(result["status"], "succeeded", (result, [
            path.read_text()[-10000:] for path in backend.directory(request["task"]["note_id"]).glob("agent.*")]))
        self.assertIn("helper.c", backend.artifact(1)["patch"])
        first_session = result["metadata"]["compute_results"][0]["run_id"]
        session_root = environments.session_directory(environments.directory("98-mr-1")) / first_session
        log = (session_root / "stdout").read_text()
        self.assertEqual(result["metadata"]["compute_results"][0]["exit_code"], 0,
                         (log, (session_root / "stderr").read_text()))
        self.assertIn("100% tests passed", log)
        self.assertIn("Breakpoint 1, helper", log)
        self.assertIn("rank=0", log)
        self.assertIn("rank=1", log)
        self.assertIn("threads=2", log)
        self.assertEqual(environments.call("98-mr-1", "note-1", "status")["status"], "destroyed")
        objects = launcher.build / "CMakeFiles/example.dir"
        stable = objects / "stable.cpp.o"
        changed = objects / "main.c.o"
        original_object = stable.stat()
        original_main = changed.read_bytes()
        request = self.request(2)
        request["timeout"] = 90
        adapter = "fixture-cli"
        request["task"]["body"] = "Continue this synthetic workspace."
        result = backend.execute(request)
        self.assertEqual(result["status"], "succeeded", (result, [
            path.read_text()[-10000:] for path in backend.directory(request["task"]["note_id"]).glob("agent.*")]))
        self.assertEqual(result["metadata"]["compute_results"][0]["exit_code"], 0)
        second_session = result["metadata"]["compute_results"][0]["run_id"]
        log = (session_root.parent / second_session / "stdout").read_text()
        self.assertIn("follow-up binary", log)
        self.assertIn("100% tests passed", log)
        after = stable.stat()
        self.assertEqual((after.st_ino, after.st_mtime_ns), (original_object.st_ino, original_object.st_mtime_ns))
        self.assertNotEqual(changed.read_bytes(), original_main)
        self.assertEqual(result["metadata"]["adapter"], "fixture-cli")
        self.assertEqual(result["body"], "Verified previous build cache")
        self.assertIsNone(result["executor_session_id"])
        self.assertIn("second agent", backend.artifact(2)["patch"])
        self.assertNotIn("second agent", backend.artifact(1)["patch"])
        self.assertEqual(environments.call("98-mr-1", "note-2", "status")["status"], "destroyed")
        self.assertTrue((launcher.build / "passed").is_file())
        self.assertEqual((other / "secret").read_text(), "other-MR sentinel")
        self.assertEqual(podman.created, 2)
