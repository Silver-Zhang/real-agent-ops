"""Manual local compute smoke client using synthetic code and retaining evidence.

Run as the trusted exec broker after independent review and manual setup.
Does not deploy, modify a service, access RMC, or invoke a model.
"""
import argparse
import json
import shlex
import subprocess
import tempfile
import uuid
from pathlib import Path

from real_agent.handoff import LocalComputeTool
from real_agent.local_docker import STANDARD_IMAGE
from real_agent.local_runtime import LOCAL_NODE_POLICY
from real_agent.remote import (BuildSpec, ImageRef, ResourceLimits, SourceSnapshot,
                               plan_remote_task)
from real_agent.runtime_socket import RuntimeClient
from real_agent.store import Store
from real_agent.workspace import MergeRequestBaseline, WorkspaceIdentity, WorkspaceManager


def build_command(source="/src", build="/build"):
    """CMake/CTest 3.12.4 compatible; parameters also permit local regression."""
    return ["/bin/sh", "-c",
            f"cd {shlex.quote(build)} && cmake {shlex.quote(source)} && "
            "cmake --build . --parallel 1 && ctest --output-on-failure && "
            "stat -c '%Y' smoke"]


def write_source(origin):
    (origin / "main.c").write_text('int main(void) { return 0; }\n')
    (origin / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.10)\nproject(smoke C)\n"
        "add_executable(smoke main.c)\nenable_testing()\nadd_test(NAME smoke COMMAND smoke)\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-root", required=True, type=Path,
                        help="existing exec-owned scratch parent; evidence is retained")
    parser.add_argument("--socket", default="/run/real-agent-compute/runtime.sock")
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix="s44-smoke-", dir=args.work_root))
    print("Retained local evidence:", root, flush=True)
    origin = root / "synthetic"
    origin.mkdir()

    def git(*argv):
        return subprocess.check_output(["git", *argv], cwd=origin, text=True).strip()

    git("init", "-b", "main")
    write_source(origin)
    git("add", ".")
    git("-c", "user.name=S44-smoke", "-c", "user.email=smoke@example.invalid", "commit", "-m", "synthetic fixture")
    head = git("rev-parse", "HEAD")
    store = Store(str(root / "state.sqlite3"))
    manager = WorkspaceManager(store, workspace_root=root / "workspaces", repo_cache_root=root / "repos")
    # Reserved synthetic identity; no GitLab API or production repository.
    identity = WorkspaceIdentity(2147483647, "MergeRequest", 2147483647)
    manager.ensure(identity, remote_url=str(origin), baseline=MergeRequestBaseline(
        project_id=identity.project_id, iid=identity.iid, source_project_id=identity.project_id,
        source_branch="main", head_sha=head))
    tool = LocalComputeTool(manager, RuntimeClient(args.socket))

    def run(argv):
        task = plan_remote_task(
            run_id="smoke-" + uuid.uuid4().hex, identity=identity, policy=LOCAL_NODE_POLICY,
            image=ImageRef.from_spec(STANDARD_IMAGE), build=BuildSpec(),
            limits=ResourceLimits(cpus=1, memory_mb=256, pids=32, timeout_seconds=30),
            snapshot=SourceSnapshot(**manager.snapshot(identity).as_dict()))
        result = tool.submit(task, argv, cache_epoch="manual-smoke")
        evidence = {"result": result, "stdout": tool.logs(task.run_id),
                    "stderr": tool.logs(task.run_id, stream="stderr")}
        (root / (task.run_id + ".json")).write_text(json.dumps(evidence, indent=2))
        print(json.dumps(evidence, indent=2))
        if result["status"] != "succeeded":
            raise SystemExit("Smoke failed; preserve evidence and inspect before continuing")

    command = build_command()
    run(command)
    run(command)  # same cache and unchanged source mtimes, new task ID
    run(["/bin/sh", "-c", "cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max /sys/fs/cgroup/pids.max"])
    print("Retained local evidence:", root)


if __name__ == "__main__":
    main()
