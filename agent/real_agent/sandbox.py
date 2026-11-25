"""Linux x86_64 bubblewrap boundary. No host Home, sockets or broker code.

Only a read-only plain source view, pinned CLI and unprivileged protocol client
are mounted. All mutation/export authority stays outside this PID/net/user/mount
namespace. Production callers must verify an enclosing bounded cgroup first.
"""
from __future__ import annotations

import hashlib
import os
import platform
import signal
import struct
import subprocess
import threading
from pathlib import Path


class SandboxError(RuntimeError):
    pass


def seccomp_program():
    if platform.machine() != "x86_64":
        raise SandboxError("only audited Linux x86_64 syscall ABI supported")
    def ins(code, jt=0, jf=0, k=0):
        return struct.pack("HBBI", code, jt, jf, k)
    deny = 0x50000 | 1  # SECCOMP_RET_ERRNO | EPERM
    code = [ins(0x20, k=4), ins(0x15, jf=1, k=0xc000003e), ins(0x05, k=1), ins(0x06, k=deny),
            ins(0x20, k=0), ins(0x45, jf=1, k=0x40000000), ins(0x06, k=deny)]
    # mount, namespace, ptrace/process_vm, kernel attack surfaces, io_uring.
    for number in (101, 165, 166, 203, 248, 249, 250, 272, 298, 303, 304, 308, 310, 311, 321, 425, 426, 427):
        code.extend([ins(0x15, jf=1, k=number), ins(0x06, k=deny)])
    code.extend([ins(0x15, jf=1, k=435), ins(0x06, k=0x50000 | 38)])  # clone3 -> ENOSYS fallback
    code.extend([ins(0x15, jf=3, k=56), ins(0x20, k=16), ins(0x45, jf=1, k=0x7e020000),
                 ins(0x06, k=deny), ins(0x06, k=0x7fff0000)])
    return b"".join(code)


def verify_cgroup(max_cpus=2, max_memory=2 * 1024**3, max_pids=128):
    """Read actual current cgroup v2 limits; a configuration claim isn't proof."""
    relative = next(line.split(":", 2)[2] for line in Path("/proc/self/cgroup").read_text().splitlines()
                    if line.startswith("0::"))
    path = Path("/sys/fs/cgroup") / relative.lstrip("/")
    memory, pids = (path / "memory.max").read_text().strip(), (path / "pids.max").read_text().strip()
    cpu, period = (path / "cpu.max").read_text().split()
    if (memory == "max" or pids == "max" or cpu == "max"
            or int(memory) > max_memory or int(pids) > max_pids or int(cpu) / int(period) > max_cpus):
        raise SandboxError("bounded CPU/memory/PID cgroup required")


class Sandbox:
    def __init__(self, binary, binary_sha256, *, bwrap="/usr/bin/bwrap"):
        self.binary = Path(binary).resolve(strict=True)
        if hashlib.sha256(self.binary.read_bytes()).hexdigest() != binary_sha256:
            raise SandboxError("OpenCode binary identity mismatch")
        self.bwrap = bwrap
        self.child = None
        self.stop_lock = threading.Lock()

    def command(self, source, channel=None):
        command = [self.bwrap, "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
                   "--ro-bind", "/usr/bin", "/usr/bin", "--ro-bind", "/usr/lib", "/usr/lib",
                   "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                   "--symlink", "usr/lib64", "/lib64", "--ro-bind-try", "/usr/lib64", "/usr/lib64",
                   "--proc", "/proc", "--remount-ro", "/proc", "--dir", "/dev"]
        for name in ("null", "zero", "random", "urandom"):
            command.extend(["--ro-bind", "/dev/" + name, "/dev/" + name])
        command.extend(["--size", "16777216", "--tmpfs", "/dev/shm",
                        "--size", "67108864", "--tmpfs", "/tmp",
                        "--size", "67108864", "--tmpfs", "/home/agent",
                        "--ro-bind", str(Path(source).resolve(strict=True)), "/workspace",
                        "--ro-bind", str(self.binary), "/opencode",
                        "--ro-bind", str(Path(__file__).with_name("sandbox_client.py")), "/channel.py",
                        "--chdir", "/workspace", "--clearenv"])
        if channel:
            command.extend(["--ro-bind", str(channel), "/run/job.sock"])
        for name, value in {"HOME": "/home/agent", "PATH": "/usr/bin:/bin",
                            "XDG_CONFIG_HOME": "/home/agent/config", "XDG_DATA_HOME": "/home/agent/data",
                            "XDG_CACHE_HOME": "/home/agent/cache", "XDG_STATE_HOME": "/home/agent/state",
                            "TMPDIR": "/tmp", "LANG": "C.UTF-8",
                            "OPENCODE_DISABLE_MODELS_FETCH": "true", "OPENCODE_DISABLE_AUTOUPDATE": "true",
                            "OPENCODE_DISABLE_PROJECT_CONFIG": "true"}.items():
            command.extend(["--setenv", name, value])
        command.extend(["--remount-ro", "/"])
        return command

    def start(self, source, argv, channel=None, *, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE):
        fd = os.memfd_create("agent-seccomp", os.MFD_CLOEXEC)
        try:
            os.write(fd, seccomp_program())
            os.lseek(fd, 0, os.SEEK_SET)
            command = self.command(source, channel) + ["--seccomp", str(fd), "--", *argv]
            cpus = ",".join(str(cpu) for cpu in sorted(os.sched_getaffinity(0))[:2])
            command = ["/usr/bin/taskset", "-c", cpus, "/usr/bin/prlimit", "--core=0", "--nofile=256",
                       "--fsize=16777216", "--cpu=120", "--", *command]
            self.child = subprocess.Popen(command, stdin=stdin, stdout=stdout, stderr=stderr,
                                          env={"PATH": "/usr/bin:/bin"}, pass_fds=(fd,), start_new_session=True)
        finally:
            os.close(fd)
        return self.child

    def stop(self):
        with self.stop_lock:
            self._stop()

    def _stop(self):
        child = self.child
        if child is None:
            return
        # Kill namespace leader even if the model has forked/setsid'd children.
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait(timeout=5)
