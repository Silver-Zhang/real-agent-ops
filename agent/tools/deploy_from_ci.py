#!/usr/bin/python3 -I
"""Server-side SSH entry for the protected REAL Agent deployment job."""
import base64
import fcntl
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time


DEPLOY = Path("/usr/local/sbin/real-agent-deploy")
SITE_SETTINGS = DEPLOY.with_name("site_settings.py")
RELEASE_PATHS = ("deployment.toml", "agent/real_agent", "agent/tools", "agent/deploy")
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
IDLE_TIMEOUT = 300
IDLE_POLL = 15
BUSY_REASONS = (
    "Deployment failed: drain the queue and confirm pending sends first",
    "Deployment failed: a Worker or retention process is still active",
    "Deployment failed: retry pending result delivery first",
    "Deployment failed: active or unconfirmed Runtime lease",
)


def request_line(stream, limit):
    line = stream.readline(limit + 1)
    if len(line) > limit or not line.endswith(b"\n"):
        raise ValueError("incomplete deployment request")
    return line[:-1].decode("ascii")


def receive(stream, archive):
    mode, commit, digest, token = (request_line(stream, limit) for limit in (8, 41, 65, 4096))
    if (mode not in ("plan", "apply") or not re.fullmatch(r"[0-9a-f]{40}", commit)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or (mode == "apply" and not re.fullmatch(r"[A-Za-z0-9_.-]+", token))
            or (mode == "plan" and token)):
        raise ValueError("invalid deployment request")
    size = 0
    checksum = hashlib.sha256()
    with archive.open("xb") as output:
        while data := stream.read(1024 * 1024):
            size += len(data)
            if size > MAX_ARCHIVE_BYTES:
                raise ValueError("release archive exceeds the size limit")
            checksum.update(data)
            output.write(data)
    if checksum.hexdigest() != digest:
        raise ValueError("received archive checksum mismatch")
    return mode, commit, digest, token


def git_environment(token):
    auth = base64.b64encode(f"gitlab-ci-token:{token}".encode("ascii")).decode("ascii")
    return {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {auth}",
        "GIT_CONFIG_KEY_1": "http.followRedirects",
        "GIT_CONFIG_VALUE_1": "false",
    }


def verify_main(repo, scratch, commit, digest, env):
    # Authenticate to the fixed repository and reproduce the verified archive.
    # A caller-supplied tar commit marker or checksum alone does not attest content.
    checkout = scratch / "source.git"
    subprocess.run(["git", "clone", "--quiet", "--bare", "--depth=1", "--single-branch",
                    "--branch", "main", "--no-tags", repo, checkout], env=env, check=True, timeout=60)
    tip = subprocess.check_output(["git", "-C", checkout, "rev-parse", "refs/heads/main"], text=True).strip()
    if tip != commit:
        raise ValueError("requested commit is no longer main")
    with (scratch / "expected.tar").open("w+b") as expected:
        subprocess.run(["git", "-C", checkout, "archive", "--format=tar", commit, *RELEASE_PATHS],
                       stdout=expected, check=True, timeout=30)
        expected.seek(0)
        if hashlib.file_digest(expected, "sha256").hexdigest() != digest:
            raise ValueError("received archive differs from the trusted main archive")


def check_host_tools(archive, mode):
    tools = [("agent/tools/deploy_agent.py", DEPLOY),
             ("agent/real_agent/site_settings.py", SITE_SETTINGS)]
    if mode == "apply":
        tools.append(("agent/tools/deploy_from_ci.py", Path(__file__)))
    with tarfile.open(archive, "r:") as released:
        for name, installed in tools:
            member = released.getmember(name)
            if not member.isfile() or released.extractfile(member).read() != installed.read_bytes():
                raise ValueError(f"administrator update required for {installed.name}")


def apply(repo, commit, git_env, args, deploy_env):
    deadline = time.monotonic() + IDLE_TIMEOUT
    while True:
        tip = subprocess.check_output(["git", "ls-remote", "--refs", repo, "refs/heads/main"],
                                      env=git_env, text=True, timeout=30).split()
        if tip != [commit, "refs/heads/main"]:
            raise ValueError("requested commit is no longer main")
        outcome = subprocess.run([DEPLOY, "apply", *args], env=deploy_env, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
        print(outcome.stdout, end="", flush=True)
        if outcome.returncode == 0:
            return
        if not any(line.startswith(BUSY_REASONS) for line in outcome.stdout.splitlines()):
            raise ValueError("host deployment failed")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("host remained busy through the deployment wait")
        time.sleep(min(IDLE_POLL, remaining))


def main(repo, worker_base, opencode):
    if os.geteuid() != 0 or not repo.startswith("https://"):
        raise ValueError("requires a root-configured HTTPS repository")
    os.umask(0o077)
    home = subprocess.check_output([sys.executable, "-I", SITE_SETTINGS, "", "get", "RELEASE_HOME"],
                                   text=True).strip()
    incoming = Path(home) / "incoming"
    with (incoming / ".receiver-lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        mode, commit = receive_and_apply(repo, worker_base, opencode, incoming)
        if mode == "apply":
            helper = Path(home) / "releases" / commit / "tools/cli_assets.py"
            try:
                subprocess.run([sys.executable, "-I", "-B", helper, "prune-scratch", incoming, "incoming", "--apply"],
                               check=True)
            except (OSError, subprocess.SubprocessError) as error:
                print(f"Incoming cleanup skipped: {error}", file=sys.stderr)


def receive_and_apply(repo, worker_base, opencode, incoming):
    with tempfile.TemporaryDirectory(prefix="ci-", dir=incoming) as area:
        scratch = Path(area)
        archive = scratch / "agent.tar"
        mode, commit, digest, token = receive(sys.stdin.buffer, archive)
        deploy_env = dict(os.environ)
        deploy_env.pop("RA_FETCH_LOCKED_CLI", None)
        if mode == "apply":
            git_env = git_environment(token)
            verify_main(repo, scratch, commit, digest, git_env)
        check_host_tools(archive, mode)
        args = [archive, digest, commit, worker_base, opencode]
        subprocess.run([DEPLOY, "plan", "--locked-cli", *args], env=deploy_env, check=True)
        if mode == "apply":
            deploy_env = {**deploy_env, "RA_FETCH_LOCKED_CLI": "1"}
            apply(repo, commit, git_env, args, deploy_env)
            print(f"RA_DEPLOYED_COMMIT={commit}")
        else:
            print(f"RA_DEPLOYMENT_PLAN={commit}")
        return mode, commit


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, tarfile.TarError) as error:
        sys.exit(f"CI deployment failed: {error}")
