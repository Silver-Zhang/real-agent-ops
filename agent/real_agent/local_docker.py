"""Runtime-only Docker CLI adapter. No host shell or inherited credentials."""
from __future__ import annotations

import json
import re
import os
import pwd
import subprocess
import selectors
import stat
import time
from dataclasses import dataclass
from pathlib import Path

STANDARD_IMAGE = ("registry.reallab.org.cn/thu-real/rmc/ci@sha256:"
                  "8320e5859a150f13cb22d1495ccea02d9d1819aa95728c5042e52dec5e274544")


@dataclass(frozen=True)
class ComputeLimits:
    cpus: int = 2
    memory_mib: int = 2048
    pids: int = 128

    def __post_init__(self):
        if any(type(value) is not int or value < minimum for value, minimum in
               ((self.cpus, 1), (self.memory_mib, 256), (self.pids, 16))):
            raise ValueError("invalid container budgets")

    @property
    def memory_bytes(self):
        return self.memory_mib * 1024**2


DEFAULT_COMPUTE_LIMITS = ComputeLimits()


class DockerError(RuntimeError):
    def __init__(self, message, *, operation="control", kind="operation_failed", returncode=None, errno=None):
        super().__init__(message)
        # Deliberately omit argv, stdout/stderr and host paths. Even an error
        # from create may echo the user command or daemon credentials.
        self.diagnostic = {"operation": operation, "kind": kind,
                           "returncode": returncode, "errno": errno}


def _failed(operation, result):
    reason = "permission_denied" if b"permission denied" in result.stderr.lower() else "exit_nonzero"
    return DockerError("Docker control command failed", operation=operation,
                       kind=reason, returncode=result.returncode)


class DockerAdapter:
    """Synchronous control calls, bounded Docker logs, detached container jobs.

    Adapter methods form the mock seam. A failed remove is deliberately fatal:
    the Runtime must retain its execution slot while liveness is uncertain.
    """

    def __init__(self, *, socket="/run/user/994/docker.sock", docker="/usr/bin/docker",
                 home="/data/real-agent-runtime", debug_tools=None, compute_limits=DEFAULT_COMPUTE_LIMITS):
        self.prefix = [docker, "--host", "unix://" + socket, "--config", home + "/empty-docker-config"]
        self.env = {"PATH": "/usr/bin:/bin", "HOME": home, "LC_ALL": "C"}
        self.compute_limits = compute_limits
        self.debug_tools = None
        if debug_tools is not None:
            path = Path(debug_tools).absolute()
            releases = Path("/data/real-agent-compute/releases")
            if (path.name != "debug-tools" or path.parent.parent != releases
                    or not re.fullmatch(r"[0-9a-f]{40}", path.parent.name)):
                raise DockerError("debugger mount must use the fixed release directory", operation="preflight")
            for ancestor in (path, *path.parents):
                entry = ancestor.lstat()
                if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid != 0 or entry.st_mode & 0o022
                        or "," in str(ancestor)):
                    raise DockerError("debug tools require an immutable root-owned release", operation="preflight")
            self.debug_tools = path

    def call(self, *args, timeout=15):
        try:
            result = subprocess.run([*self.prefix, *args], env=self.env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            raise DockerError("Docker control deadline exceeded", operation=args[0], kind="timeout") from None
        except OSError as exc:
            raise DockerError("Docker control process unavailable", operation=args[0],
                              kind="os_error", errno=exc.errno) from None
        if result.returncode:
            raise _failed(args[0], result)
        return result.stdout.decode("utf-8", "replace")

    def preflight(self, image):
        info = json.loads(self.call("info", "--format", "{{json .}}"))
        if (str(info.get("CgroupVersion")) != "2" or info.get("CgroupDriver") != "systemd"
                or not any("rootless" in x for x in info.get("SecurityOptions", []))
                or any(info.get(x, False) for x in ("NoCpuCfsQuota", "NoCpuCfsPeriod", "NoMemoryLimit", "NoSwapLimit", "NoPidsLimit"))):
            raise DockerError("rootless cgroup v2 CPU/memory/PID controls required",
                              operation="preflight", kind="rootless_cgroup_required")
        controllers = Path(f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/"
                           f"user@{os.getuid()}.service/cgroup.controllers").read_text().split()
        if not {"cpu", "memory", "pids"}.issubset(controllers):
            raise DockerError("CPU/memory/PID controllers must be delegated",
                              operation="preflight", kind="controllers_missing")
        detail = json.loads(self.call("image", "inspect", image))[0]
        if image not in detail.get("RepoDigests", []):
            raise DockerError("local image digest not verified", operation="preflight", kind="image_digest_mismatch")
        if detail.get("Config", {}).get("Volumes"):
            raise DockerError("image-declared volumes are not allowed", operation="preflight", kind="image_volumes_forbidden")

    def create(self, name, request, source: Path, build: Path):
        limits = request["task"]["limits"]
        argv = request["argv"]
        args = ["create", "--name", name, "--pull=never", "--network=none",
                "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--user=0:0", "--init", "--no-healthcheck", "--restart=no",
                "--cpus", str(limits["cpus"]), "--memory", f'{limits["memory_mb"]}m',
                "--memory-swap", f'{limits["memory_mb"]}m', "--pids-limit", str(limits["pids"]),
                "--ulimit", "core=0",
                "--tmpfs", f'/tmp:rw,nosuid,nodev,size={limits["memory_mb"]}m',
                f'--shm-size={limits["memory_mb"]}m',
                "--log-driver=json-file", "--log-opt=max-size=1m", "--log-opt=max-file=1",
                "--mount", f"type=bind,src={source},dst=/src,readonly",
                "--mount", f"type=bind,src={build},dst=/build",
                "--workdir", "/build", "--env", "HOME=/tmp",
                "--env", "OMP_NUM_THREADS=1", "--env", "MAKEFLAGS=-j1",
                "--entrypoint", argv[0], request["task"]["image"]["reference"], *argv[1:]]
        self.call(*args)
        configured = json.loads(self.call("inspect", "--format", "{{json .HostConfig}}", name))
        expected = {"NanoCpus": round(limits["cpus"] * 1_000_000_000),
                    "Memory": limits["memory_mb"] * 1048576,
                    "MemorySwap": limits["memory_mb"] * 1048576,
                    "PidsLimit": limits["pids"], "NetworkMode": "none", "ReadonlyRootfs": True}
        if any(configured.get(key) != value for key, value in expected.items()):
            raise DockerError("daemon did not accept container constraints", operation="inspect", kind="constraint_mismatch")

    def start(self, name):
        self.call("start", name)

    def stop(self, name):
        if self.inspect(name)["Running"]:
            self.call("kill", name)
        if self.inspect(name)["Running"]:
            raise DockerError("container did not stop", operation="kill", kind="still_running")

    def inspect(self, name):
        return json.loads(self.call("inspect", "--format", "{{json .State}}", name))

    def logs(self, name):
        # json-file is capped on disk. Tail bounds individual records as well.
        try:
            process = subprocess.Popen([*self.prefix, "logs", "--tail", "1000", name], env=self.env,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as exc:
            raise DockerError("Docker log process unavailable", operation="logs",
                              kind="os_error", errno=exc.errno) from None
        tails = {"stdout": bytearray(), "stderr": bytearray()}
        deadline = time.monotonic() + 15
        try:
            with selectors.DefaultSelector() as selector:
                for stream in ("stdout", "stderr"):
                    pipe = getattr(process, stream)
                    os.set_blocking(pipe.fileno(), False)
                    selector.register(pipe, selectors.EVENT_READ, stream)
                while selector.get_map():
                    if time.monotonic() >= deadline:
                        raise DockerError("log read timed out", operation="logs", kind="timeout")
                    for key, _ in selector.select(0.1):
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        tail = tails[key.data]
                        tail.extend(chunk)
                        del tail[:-1048576]
            returncode = process.wait(timeout=max(0.01, deadline - time.monotonic()))
            if returncode:
                result = subprocess.CompletedProcess([], returncode, stderr=bytes(tails["stderr"]))
                raise _failed("logs", result)
            return bytes(tails["stdout"]), bytes(tails["stderr"])
        except subprocess.TimeoutExpired:
            raise DockerError("log read timed out", operation="logs", kind="timeout") from None
        except OSError as exc:
            raise DockerError("log read failed", operation="logs", kind="os_error", errno=exc.errno) from None
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            process.stdout.close()
            process.stderr.close()

    def remove(self, name):
        # Inspect first: don't interpret connectivity/permission errors as absence.
        names = self.call("ps", "--all", "--filter", f"name=^/{name}$", "--format", "{{.Names}}")
        if name in names.splitlines():
            self.call("rm", "--force", name)
        names = self.call("ps", "--all", "--filter", f"name=^/{name}$", "--format", "{{.Names}}")
        if name in names.splitlines():
            raise DockerError("container removal not verified", operation="rm", kind="residue_detected")

    def recover(self, name):
        names = self.call("ps", "--all", "--filter", f"name=^/{name}$", "--format", "{{.Names}}")
        output = None
        if name in names.splitlines():
            self.stop(name)
            output = self.logs(name)
        self.remove(name)
        return output

    def create_environment(self, name, owner, source, build, *, shared=False, image=STANDARD_IMAGE,
                           dependencies=None, limits=None):
        limits = limits or self.compute_limits
        mount_destination = "/workspace" if shared else "/src"
        debug_mount = []
        if self.debug_tools:
            debug_mount = ["--mount", f"type=bind,src={self.debug_tools},dst=/debug-tools,readonly"]
        dependency_mounts = []
        for dest, host in sorted((dependencies or {}).items()):
            dependency_mounts.extend(["--mount", f"type=bind,src={host},dst={dest},readonly"])
        args = ["create", "--name", name, "--label", "org.real-agent.environment=" + owner,
                "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "--user=0:0", "--init", "--no-healthcheck",
                "--restart=no", "--cgroupns=private", "--ipc=private", f"--cpus={limits.cpus}",
                f"--memory={limits.memory_mib}m", f"--memory-swap={limits.memory_mib}m", f"--pids-limit={limits.pids}",
                "--ulimit", "core=0",
                "--tmpfs", f"/tmp:rw,nosuid,nodev,size={limits.memory_mib}m", f"--shm-size={limits.memory_mib}m",
                "--log-driver=json-file", "--log-opt=max-size=1m", "--log-opt=max-file=1",
                "--mount", f"type=bind,src={source},dst={mount_destination},readonly",
                "--mount", f"type=bind,src={build},dst=/build",
                "--workdir", "/build", "--env", "HOME=/tmp", "--env", "TERM=xterm",
                "--env", "OMP_NUM_THREADS=1", "--env", "MAKEFLAGS=-j1",
                *debug_mount, *dependency_mounts, "--entrypoint", "/bin/sleep", image, "infinity"]
        self.call(*args)
        return self.find_environment(name, owner, image, dependencies=dependencies, limits=limits)

    def find_environment(self, name, owner, image=STANDARD_IMAGE, *, dependencies=None, limits=None):
        entries = self.call("ps", "--all", "--no-trunc", "--filter", f"name=^/{name}$",
                            "--format", "{{.Names}} {{.ID}}")
        for row in entries.splitlines():
            candidate, container = row.split()
            if candidate == name:
                self.check_environment(container, owner, image, dependencies=dependencies, limits=limits)
                return container
        return None

    def labeled_environments(self):
        return set(self.call("ps", "--all", "--filter", "label=org.real-agent.environment",
                             "--format", "{{.Names}}").splitlines())

    def check_environment(self, container, owner, image=STANDARD_IMAGE, *, dependencies=None, limits=None):
        detail = json.loads(self.call("inspect", "--type", "container", container))[0]
        config = detail["HostConfig"]
        limits = limits or self.compute_limits
        expected = {"NanoCpus": limits.cpus * 10**9, "Memory": limits.memory_bytes, "MemorySwap": limits.memory_bytes,
                    "PidsLimit": limits.pids, "NetworkMode": "none", "ReadonlyRootfs": True, "Privileged": False}
        mounts = {(m["Destination"], m["Type"], m["RW"]) for m in detail["Mounts"]}
        allowed_source = "/workspace" if ("/workspace", "bind", False) in mounts else "/src"
        expected_mounts = {(allowed_source, "bind", False), ("/build", "bind", True)}
        for dest, host in (dependencies or {}).items():
            expected_mounts.add((dest, "bind", False))
            if not any(m["Destination"] == dest and m.get("Source") == host for m in detail["Mounts"]):
                raise DockerError("dependency mount identity mismatch", operation="inspect")
        if self.debug_tools:
            expected_mounts.add(("/debug-tools", "bind", False))
        if (detail["Id"] != container or detail["Config"]["Image"] != image
                or detail["Config"]["Labels"].get("org.real-agent.environment") != owner
                or any(config.get(k) != v for k, v in expected.items())
                or set(config.get("CapDrop") or []) != {"ALL"} or config.get("CapAdd")
                or "no-new-privileges" not in (config.get("SecurityOpt") or [])
                or mounts - {("/tmp", "tmpfs", True)} != expected_mounts
                or config.get("PidMode") == "host" or config.get("IpcMode") == "host"
                or config.get("Devices") or config.get("Binds")):
            raise DockerError("persistent container identity or constraints mismatch", operation="inspect")

    def remove_environment(self, container):
        self.call("rm", container)
        remaining = self.call("ps", "--all", "--no-trunc", "--filter", f"id={container}", "--format", "{{.ID}}")
        if container in remaining.splitlines():
            raise DockerError("persistent container removal unconfirmed", operation="rm")

    def terminal_command(self, container, argv, tty):
        return ([*self.prefix, "exec", *(["--interactive", "--tty"] if tty else []),
                 "--workdir", "/build", container, *argv], self.env)

    def verify_shared_workspace(self, container, source, build):
        detail = json.loads(self.call("inspect", "--type", "container", container))[0]
        mounts = {item["Destination"]: item for item in detail["Mounts"]}
        if (mounts.get("/workspace", {}).get("Source") != str(source)
                or mounts.get("/workspace", {}).get("RW") is not False
                or mounts.get("/build", {}).get("Source") != str(build)
                or mounts.get("/build", {}).get("RW") is not True):
            raise DockerError("container ACL mount paths do not match the lease", operation="acl")
        # The numerical account used by /workspace ACLs must match the
        # namespace's mapped root, not a similarly named container account.
        uid_map = self.call("exec", container, "/bin/cat", "/proc/self/uid_map")
        gid_map = self.call("exec", container, "/bin/cat", "/proc/self/gid_map")
        for mapping, expected in ((uid_map, os.getuid()), (gid_map, pwd.getpwuid(os.getuid()).pw_gid)):
            rows = [row.split() for row in mapping.splitlines()]
            if not any(len(row) == 3 and row[0] == "0" and int(row[1]) == expected and int(row[2]) > 0
                       for row in rows):
                raise DockerError("container root does not map to Runtime UID/GID", operation="acl")
        self.call("exec", container, "/bin/sh", "-c",
                  "test -r /workspace && test -x /workspace && test -w /build")

    def prepare_dependency_view(self, container, dependencies):
        # The source is Worker-owned. Trust only this mount, in this container's tmpfs HOME.
        self.call("exec", container, "git", "config", "--global", "--add", "safe.directory", "/workspace")
        # Confirm the exact approved directories are visible even for nested mounts.
        destinations = sorted(dependencies)
        resolved = self.call("exec", container, "realpath", "-e", "--", *destinations).splitlines()
        if resolved != destinations:
            raise DockerError("dependency mount destination redirected", operation="inspect")
        seen = self.call("exec", container, "stat", "-Lc", "%d:%i", "--", *destinations).splitlines()
        expected = [Path(dependencies[dest]).stat() for dest in destinations]
        if seen != [f"{info.st_dev}:{info.st_ino}" for info in expected]:
            raise DockerError("dependency view identity mismatch", operation="inspect")

    def verify_environment_limits(self, container, limits=None):
        budget = limits or self.compute_limits
        limits = self.call("exec", container, "/bin/cat", "/sys/fs/cgroup/cpu.max",
                           "/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/pids.max").splitlines()
        require_limits(limits, budget)


def require_limits(limits, budget=DEFAULT_COMPUTE_LIMITS):
    try:
        quota, period = map(int, limits[0].split())
        memory, pids = int(limits[1]), int(limits[2])
    except (IndexError, ValueError):
        raise DockerError("container cgroup controls unavailable", operation="limits") from None
    if not (0 < quota <= budget.cpus * period and 0 < memory <= budget.memory_bytes and 0 < pids <= budget.pids):
        raise DockerError("container resource controls exceed budget", operation="limits")
