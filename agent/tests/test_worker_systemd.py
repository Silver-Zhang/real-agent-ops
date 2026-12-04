"""Opt-in systemd 255 sandbox test in a disposable rootless OCI guest."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from textwrap import indent
import time
import unittest
import uuid

from real_agent.opencode import OPENCODE_VERSION
from real_agent.worker_launch import unit_name
from real_agent.site_settings import render
from tests.test_service_layout import SETTINGS, RELEASE, render_unit

AGENT = Path(__file__).resolve().parents[1]

SLOT = SETTINGS["WORKER_WORKSPACES"] + "/496/mr-1"
CHANNEL = SETTINGS["CONTROL_STATE"] + "/channels/496/mr-1"
BUILD = SETTINGS["RUNTIME_ENVIRONMENTS"] + "/496/mr-1/build"
UNIT = unit_name("496-mr-1")


@unittest.skipUnless(os.getenv("RA_TEST_OCI_ROOT") and os.getenv("RA_TEST_OPENCODE_BIN"),
                     "requires the local OCI fixture and verified OpenCode binary")
class WorkerSystemdSandboxTests(unittest.TestCase):
    def test_worker_mounts_and_launch_lifecycle(self):
        store = Path(os.environ["RA_TEST_OCI_ROOT"])
        cli = ["podman", "--root", str(store / "store"), "--runroot", str(store / "run")]
        self.assertEqual(subprocess.check_output(
            [*cli, "info", "--format", "{{.Host.Security.Rootless}}"], text=True).strip(), "true")
        with tempfile.TemporaryDirectory(prefix="worker-systemd-") as temporary:
            fixture = Path(temporary)
            shutil.copyfile(os.environ["RA_SITE_PROFILE"], fixture / "deployment.toml")
            worker = render_unit(AGENT / "deploy/worker/real-agent-worker@.service")
            template = fixture / "units"
            template.mkdir()
            template.joinpath("real-agent-worker@.service").write_text(worker)
            for name in ("real-agent-workers.slice", "real-agent-worker-launch.socket",
                         "real-agent-worker-launch@.service"):
                (template / name).write_text(render_unit(AGENT / "deploy/worker" / name))
            pilot = render_unit(AGENT / "deploy/control/real-agent-control.service").splitlines()
            pilot = [line for line in pilot if not line.startswith(("EnvironmentFile=", "ExecStart="))]
            pilot[pilot.index("Type=simple")] = (
                f"Type=oneshot\nRemainAfterExit=yes\nExecStart=/usr/bin/python3 {RELEASE}/pilot-probe.py")
            (template / "real-agent-control.service").write_text("\n".join(pilot) + "\n")
            runtime = render_unit(AGENT / "deploy/runtime/real-agent-runtime.service").splitlines()
            runtime = [line if not line.startswith("ExecStart=")
                       else f"ExecStart=/usr/bin/python3 {RELEASE}/runtime-probe.py" for line in runtime]
            (template / "real-agent-runtime.service").write_text("\n".join(runtime) + "\n")
            (template / "worker-fixture.target").write_text("[Unit]\nDescription=Local sandbox fixture\n")
            (fixture / "probe.py").write_text(
                "from real_agent.worker_runner import run_as_init\n"
                "def probe():\n" + indent(render(PROBE, SETTINGS), "    ") + "\nraise SystemExit(run_as_init(probe))\n")
            (fixture / "listener.py").write_text(render(LISTENER, SETTINGS))
            (fixture / "setup.py").write_text(render(SETUP, SETTINGS))
            (fixture / "launcher.py").write_text(render(LAUNCHER, SETTINGS))
            (fixture / "pilot-probe.py").write_text(render(PILOT_PROBE, SETTINGS))
            (fixture / "runtime-probe.py").write_text(render(RUNTIME_PROBE, SETTINGS))
            name = "ra-worker-systemd-" + uuid.uuid4().hex[:12]
            # SYS_ADMIN is confined to the disposable rootless user namespace.
            # No host service endpoints are available to the guest.
            self.run_checked([
                *cli, "run", "--rm", "-d", "--name", name, "--systemd=always", "--pull=never",
                "--network=none", "--cap-add=SYS_ADMIN", "--security-opt=unmask=ALL", "-v", "/usr:/usr:ro",
                "-v", f"/usr:{RELEASE}/worker-root/usr:ro", "-v", "/usr:/staged/usr:ro",
                "-v", f"{fixture}:/fixture:ro", "-v", f"{template}:/etc/systemd/system:ro",
                "-v", f"{AGENT}:/agent:ro", "-v", f"{os.environ['RA_TEST_OPENCODE_BIN']}:/fixture-opencode:ro",
                "-v", f"{shutil.which('rg') or '/usr/bin/rg'}:/fixture-rg:ro",
                "ra-worker-synthetic:local", "/usr/lib/systemd/systemd", "--unit=worker-fixture.target",
            ])
            try:
                def guest(*args, timeout=30):
                    return self.run_checked([*cli, "exec", name, *args], timeout=timeout)
                for _ in range(30):
                    ready = subprocess.run([*cli, "exec", name, "systemctl", "show", "-p", "Version"],
                                           capture_output=True, text=True, timeout=5)
                    if ready.returncode == 0:
                        break
                    time.sleep(.1)
                else:
                    self.fail("disposable systemd did not start")
                guest("/usr/bin/python3", "/fixture/setup.py")
                share = "/staged/opt/real-agent/share"
                self.assertEqual(guest("cat", share + "/AGENTS.md").rstrip("\n"),
                                 (AGENT / "deploy/worker/Agent.md").read_text().rstrip("\n"))
                skill = "/skills/gitlab-job-diagnosis/SKILL.md"
                self.assertEqual(guest("cat", share + skill).rstrip("\n"),
                                 (AGENT / f"deploy/worker{skill}").read_text().rstrip("\n"))
                self.assertEqual(guest("stat", "-c", "%u:%g:%a", share + skill).strip(), "0:0:444")
                worker_root = RELEASE + "/worker-root"
                layout_command = ("find", worker_root, "-xdev", "-printf", "%y %m %U:%G %P %l\\n")
                staged_layout = sorted(guest(*layout_command).splitlines())
                for directory, mode in (("run", 555), ("sys", 555), ("root", 750), ("var", 755)):
                    self.assertIn(f"d {mode} 0:0 {directory} ", staged_layout)
                try:
                    guest("systemctl", "start", "real-agent-control.service")
                except AssertionError as exc:
                    diagnostics = subprocess.run(
                        [*cli, "exec", name, "/bin/sh", "-c",
                         "journalctl -b -u real-agent-runtime.service -u real-agent-control.service --no-pager; "
                         f"cat {SETTINGS['CONTROL_STATE']}/logs/service.log {SETTINGS['RUNTIME_STATE']}/service.log"],
                        capture_output=True, text=True, timeout=10)
                    self.fail(str(exc) + diagnostics.stdout + diagnostics.stderr)
                try:
                    # This probe performs a series of real systemd operations.
                    guest("/usr/bin/python3", "/fixture/launcher.py", timeout=90)
                except AssertionError as exc:
                    diagnostics = subprocess.run([*cli, "exec", name, "journalctl", "-u", "real-agent-worker@*.service",
                                                  "--no-pager", "-n", "30"],
                                                 capture_output=True, text=True, timeout=10)
                    self.fail(str(exc) + diagnostics.stdout + diagnostics.stderr)
                self.assertEqual(guest("stat", "-c", "%u:%g", f"{SLOT}/repo/written").strip(), f"{SETTINGS['WORKER_UID']}:{SETTINGS['WORKER_GID']}")
                for role in ("CONTROL", "RUNTIME"):
                    uid, gid = SETTINGS[f"{role}_UID"], SETTINGS[f"{role}_GID"]
                    guest("setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "/bin/sh", "-ec",
                          'test -x "$2"; test ! -r "$2"; test -r "$1"; test ! -w "$1"',
                          "probe", f"{SLOT}/repo/written", SETTINGS["WORKER_HOME"])
                guest("systemctl", "stop", "real-agent-control.service")
                self.assertEqual(guest("systemctl", "show", "-p", "ActiveState", "--value",
                                       UNIT).strip(), "inactive")
                guest("/usr/bin/test", "!", "-e", "/sys/fs/cgroup/real.slice/real-agent.slice/"
                      "real-agent-workers.slice/" + UNIT + "/cgroup.events")
                self.assertEqual(guest("stat", "-c", "%u:%g:%a", SETTINGS["WORKER_HOME"]).strip(), f"{SETTINGS['WORKER_UID']}:{SETTINGS['WORKER_GID']}:710")
                self.assertEqual(sorted(guest(*layout_command).splitlines()), staged_layout)
            finally:
                subprocess.run([*cli, "stop", "--time", "3", name], capture_output=True, timeout=15)

    def run_checked(self, argv, *, timeout=30):
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout


PROBE = """
import errno
import os
from pathlib import Path
import signal
import subprocess
import time
from real_agent.sandbox_client import call
from real_agent.worker_runner import terminate_worker

assert (os.getuid(), os.getgid()) == (@WORKER_UID@, @WORKER_GID@)
signal.signal(signal.SIGTERM, terminate_worker)
assert os.getgroups() == []
status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines() if ":" in line)
assert all(int(status[key].strip(), 16) == 0 for key in ("CapEff", "CapPrm", "CapBnd", "CapInh", "CapAmb"))
assert status["NoNewPrivs"].strip() == "1"
assert not Path("/proc/sys").exists()
if Path("/workspace/fixture-failed-exit").exists():
    import json
    import tempfile
    from real_agent.review_evidence import pinned_repo

    objects = Path("/control/review-objects-note-42")
    assert {p.name for p in objects.iterdir()} == {"refs.json", "pack"}
    refs = json.loads((objects / "refs.json").read_text())
    with tempfile.TemporaryDirectory() as scratch:
        repo = pinned_repo(Path(scratch), refs, None, objects=objects)
        assert subprocess.check_output(["git", "-C", str(repo), "show", "HEAD:review.txt"]) == b"pinned"
    raise SystemExit(231)
if Path("/workspace/second-project-marker").exists():
    print("second Worker running", flush=True)
    while True:
        time.sleep(1)
assert Path("/proc/self/exe").exists()
assert os.statvfs("/proc").f_flag & os.ST_RDONLY
orphan = int(subprocess.check_output(["/bin/sh", "-c", 'sleep .5 & echo "$!"']))
for _ in range(40):
    if not Path(f"/proc/{orphan}").exists():
        break
    time.sleep(.05)
else:
    raise AssertionError("Worker PID 1 did not reap the background command")
version = subprocess.check_output(["/opt/real-agent/opencode", "--version"], text=True).strip()
assert version == "@LOCKED_VERSION@", version
for name in ("/workspace", "/home/agent"):
    Path(name, "written").write_text("worker")
for name in ("/control", "/build"):
    marker = Path(name, "readable")
    assert marker.read_text() == "visible"
    try:
        marker.write_text("must fail")
    except OSError as exc:
        assert exc.errno == errno.EROFS, exc
    else:
        raise AssertionError(f"{name} is writable")
for path in ("@RUNTIME_SOCKET@", "@LAUNCHER_SOCKET@",
             "@DOCKER_SOCKET@", "@CONTROL_HOME@/credential",
             "@WORKER_HOME@/workspaces/496/mr-2/repo/private",
             "@CONTROL_HOME@/state/channels/497/mr-1/job.sock",
             "@WORKER_HOME@/workspaces/497/mr-1/repo/second-project-marker"):
    assert not Path(path).exists(), path
other_pid = int(Path("/control/other-pid").read_text())
assert not Path(f"/proc/{other_pid}/cmdline").exists()
try:
    os.kill(other_pid, signal.SIGUSR1)
except ProcessLookupError:
    pass
else:
    raise AssertionError("sibling Worker accepted a signal")
assert call({"kind": "compute", "action": "sessions"}) == {"sessions": []}
subprocess.run(["ra-compute", "list"], check=True)
print("worker sandbox verified", flush=True)
for _ in range(80):
    if Path("/control/release").exists():
        break
    time.sleep(.1)
else:
    raise AssertionError("fixture did not finish sibling cancellation")
""".replace("@LOCKED_VERSION@", OPENCODE_VERSION)

LISTENER = """
import json
import os
import socket
import struct
path = "@CONTROL_HOME@/state/channels/496/mr-1/job.sock"
with socket.socket(socket.AF_UNIX) as listener:
    listener.bind(path)
    endpoint = os.stat(path)
    assert (endpoint.st_uid, endpoint.st_gid) == (@CONTROL_UID@, @WORKER_GID@)
    os.chmod(path, 0o660)
    listener.listen()
    for _ in range(2):
        conn, _ = listener.accept()
        with conn:
            assert struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] == @WORKER_UID@
            with conn.makefile("rb") as frame:
                size = struct.unpack("!I", frame.read(4))[0]
                assert json.loads(frame.read(size)) == {"kind": "compute", "action": "sessions"}
                reply = b'{"sessions": []}'
                conn.sendall(struct.pack("!I", len(reply)) + reply)
"""

SETUP = f'''
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

root = Path("{RELEASE}")
profile = Path("/etc/real-agent-platform/deployment.toml")
profile.parent.mkdir(mode=0o755)
shutil.copyfile("/fixture/deployment.toml", profile)
profile.chmod(0o644)
os.environ["RA_SITE_PROFILE"] = str(profile)
shutil.copyfile(profile, root / "deployment.toml")
for name in ("@MODEL_CREDENTIAL@", "@GITLAB_HEADER@", "@GITLAB_CA@",
             "/etc/resolv.conf", "/etc/ssl/certs/ca-certificates.crt"):
    path = Path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
stage = Path("/staged")
for name, text in (
    ("passwd", "@WORKER_USER@:x:@WORKER_UID@:@WORKER_GID@::@WORKER_HOME@:/usr/sbin/nologin\\n"
               "@RUNTIME_USER@:x:@RUNTIME_UID@:@RUNTIME_GID@::@RUNTIME_HOME@:/usr/sbin/nologin\\n"
               "@CONTROL_USER@:x:@CONTROL_UID@:@CONTROL_GID@::@CONTROL_HOME@:/usr/sbin/nologin\\n"),
    ("group", "@WORKER_GROUP@:x:@WORKER_GID@:\\n@RUNTIME_GROUP@:x:@RUNTIME_GID@:\\n@CONTROL_GROUP@:x:@CONTROL_GID@:\\n"
              "@RPC_GROUP@:x:@RPC_GID@:\\n@WORKSPACE_GROUP@:x:@WORKSPACE_GID@:\\n"),
):
    with (Path("/etc") / name).open("a") as output:
        output.write(text)
(stage / "etc").mkdir()
for name in ("passwd", "group"):
    shutil.copyfile(Path("/etc") / name, stage / "etc" / name)
(stage / "opt").mkdir()
for name in ("sbin", "lib", "lib64"):
    (stage / name).symlink_to("usr/" + name)
# The host /usr is read-only and may carry rg outside /usr/bin. Give this
# synthetic RootFS the two /bin shell entry points and the actual search tool.
(stage / "bin").mkdir()
for name in ("sh", "bash"):
    (stage / "bin" / name).symlink_to("/usr/bin/" + name)
shutil.copy2("/fixture-rg", stage / "bin/rg")
for home, uid, gid in ((Path("@WORKER_HOME@"), @WORKER_UID@, @WORKER_GID@),
                       (Path("@RUNTIME_HOME@"), @RUNTIME_UID@, @RUNTIME_GID@)):
    home.mkdir(mode=0o700)
    os.chown(home, uid, gid)
    (home / "preserved").write_text("existing data")
    (home / "preserved").chmod(0o600)

prep = ["/bin/bash", "/agent/tools/prepare.sh"]
subprocess.run([*prep, "rootfs", str(stage), "/fixture-opencode"], check=True)
pinned = (stage / "opt/real-agent/opencode").stat()
assert subprocess.run([*prep, "rootfs", str(stage), "/fixture-opencode"]).returncode != 0
current = (stage / "opt/real-agent/opencode").stat()
assert (pinned.st_ino, pinned.st_mtime_ns) == (current.st_ino, current.st_mtime_ns)
worker = ["setpriv", "--reuid=@WORKER_UID@", "--regid=@WORKER_GID@", "--clear-groups", "env", "HOME=@WORKER_HOME@"]
runtime = ["setpriv", "--reuid=@RUNTIME_UID@", "--regid=@RUNTIME_GID@", "--clear-groups"]
control = ["setpriv", "--reuid=@CONTROL_UID@", "--regid=@CONTROL_GID@", "--clear-groups"]
for _ in range(2):
    subprocess.run([*prep, "dependency-cache"], check=True)
cache = "@RELEASE_HOME@/dependencies"
subprocess.run([*control, "/bin/sh", "-ec",
                'umask 077; mkdir -m 750 "$1/project"; echo header > "$1/project/header"; chmod 640 "$1/project/header"',
                "acl-probe", cache], check=True)
subprocess.run([*runtime, "/bin/sh", "-ec", 'test -r "$1"; test ! -w "$1"', "acl-probe",
                cache + "/project/header"], check=True)
assert subprocess.run([*worker, "test", "-r", cache + "/project/header"]).returncode != 0
assert subprocess.run([*prep, "project", "496", "--wrong-option"]).returncode != 0
assert Path("@WORKER_HOME@").stat().st_mode & 0o777 == 0o700
subprocess.run([*worker, "mkdir", "-pm", "0700", "@WORKER_HOME@/workspaces/496"], check=True)
os.chmod("@WORKER_HOME@/workspaces", 0o700)
legacy = Path("@WORKER_HOME@/workspaces/496/legacy-source")
legacy.write_text("existing source")
os.chown(legacy, @WORKER_UID@, @WORKER_GID@)
legacy.chmod(0o644)
assert subprocess.run([*prep, "project", "496", "--traversal-acl"]).returncode != 0
assert Path("@WORKER_HOME@").stat().st_mode & 0o777 == 0o700
assert legacy.read_text() == "existing source" and legacy.stat().st_mode & 0o777 == 0o644
legacy.chmod(0o600)
subprocess.run([*prep, "project", "496", "--traversal-acl"], check=True)
subprocess.run([*prep, "project", "496", "--traversal-acl"], check=True)
subprocess.run([*prep, "project", "497", "--traversal-acl"], check=True)
assert subprocess.run([*runtime, "test", "-r", str(legacy)]).returncode != 0
second = "@WORKER_HOME@/workspaces/496/mr-2/repo"
assert subprocess.run([*runtime, "test", "-r", second]).returncode != 0
subprocess.run([sys.executable, "-c", "from real_agent.worker_slots import create_slot; create_slot('496-mr-2')"],
               env=dict(os.environ, PYTHONPATH="/agent"), check=True)
assert Path("@WORKER_HOME@/preserved").read_text() == "existing data"
subprocess.run([*worker, "/bin/sh", "-ec", """
    git init -q "$HOME/seed"
    echo initial > "$HOME/seed/modified"
    echo remove > "$HOME/seed/deleted"
    git -C "$HOME/seed" add .
    git -C "$HOME/seed" -c user.name=Fixture -c user.email=fixture@example.invalid commit -qm initial
    git clone -q "$HOME/seed" "$1"
    printf 'edited\\n' > "$1/modified"
    unlink "$1/deleted"
    mkdir "$1/nested"
    printf 'new\\n' > "$1/nested/created"
    git -C "$1" diff -- modified | grep -q '^+edited'
    git -C "$1" diff -- deleted | grep -q '^deleted file'
    git -C "$1" worktree add -qb sample "$HOME/worktree"
    test -f "$HOME/worktree/modified"
    printf sentinel > "$1/private"
    touch "$1/fixture-failed-exit"
""", "git-fixture", second], check=True)
subprocess.run([*runtime, "/bin/sh", "-ec",
                'test "$(cat "$1/nested/created")" = new; test ! -w "$1/nested/created"; test ! -x "$2"',
                "acl-fixture", second, "@WORKER_HOME@/workspaces/496/mr-3"], check=True)
for child in stage.iterdir():
    if child.name != "usr":
        subprocess.run(["cp", "-a", str(child), str(root / "worker-root")], check=True)
bootstrap = root / "worker-root/opt/real-agent/bin/worker-namespace"
entry = bootstrap.read_text()
assert entry.count("-m real_agent.worker_runner") == 1
bootstrap.chmod(0o755)
bootstrap.write_text(entry.replace("-m real_agent.worker_runner", "/opt/real-agent/sandbox-probe.py"))
bootstrap.chmod(0o555)
shutil.copyfile("/fixture/probe.py", root / "worker-root/opt/real-agent/sandbox-probe.py")
for name in ("pilot-probe.py", "runtime-probe.py", "listener.py"):
    shutil.copyfile(Path("/fixture") / name, root / name)
for name in ("@RUNTIME_RESULTS@", "@RUNTIME_STATE@", "@RUNTIME_ENVIRONMENTS@"):
    directory = Path(name)
    directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    os.chown(directory, @RUNTIME_UID@, @RUNTIME_GID@)
# Inert stand-in used only to exercise Runtime's single-file bind.
fake_docker = Path("@DOCKER_SOCKET@")
fake_docker.parent.mkdir(parents=True)
with socket.socket(socket.AF_UNIX) as endpoint:
    endpoint.bind(str(fake_docker))
shutil.copytree("/agent/real_agent", root / "real_agent", ignore=shutil.ignore_patterns("__pycache__"))

'''

LAUNCHER = f"""
import os
from pathlib import Path
import stat
import subprocess
import sys
import time

rpc = Path("@RUNTIME_SOCKET@").stat()
assert (rpc.st_uid, rpc.st_gid, stat.S_IMODE(rpc.st_mode)) == (@RUNTIME_UID@, @RPC_GID@, 0o660)
rpc_dir = Path("@RUNTIME_RUN@").stat()
assert (rpc_dir.st_uid, rpc_dir.st_gid, stat.S_IMODE(rpc_dir.st_mode)) == (@RUNTIME_UID@, @RPC_GID@, 0o2750)
socket = Path("@LAUNCHER_SOCKET@").stat()
assert (socket.st_uid, socket.st_gid, stat.S_IMODE(socket.st_mode)) == (0, @CONTROL_GID@, 0o660)
def prepare(key, *, ok=True, operation="prepare"):
    code = ("from real_agent.worker_execution import SystemWorker;"
            "from real_agent.deployment import WORKER_WORKSPACES;"
            f"SystemWorker(WORKER_WORKSPACES,@WORKER_UID@).activation.call({{operation!r}},key={{key!r}})")
    observed = subprocess.run(["setpriv", "--reuid=@CONTROL_UID@", "--regid=@CONTROL_GID@", "--clear-groups", sys.executable, "-c", code],
                              env=dict(os.environ, PYTHONPATH="{RELEASE}"), capture_output=True)
    assert (observed.returncode == 0) == ok, (key, observed.returncode, observed.stderr[-500:])

prepare("496-mr-1", operation="check-absent")
prepare("496-mr-1")
prepare("496-mr-1", operation="check-absent", ok=False)
prepare("496-mr-1", ok=False)
Path("{SLOT}/repo").rmdir()
prepare("496-mr-1", operation="ensure-repo")
prepare("496-mr-1", operation="ensure-repo", ok=False)
Path("{SLOT}/home").rmdir()  # SystemWorker.start recreates the missing private home.
prepare("497-mr-1")
other_repo = Path("@WORKER_HOME@/workspaces/497/mr-1/repo")
(other_repo / "second-project-marker").write_text("other authorized project")
assert not Path("{SLOT}/repo/second-project-marker").exists()
prepare("999-mr-1", ok=False)
# An existing dangling Worker link is never followed or replaced. The
# preflight must also leave the Control and Runtime siblings absent.
os.symlink("{SLOT}", "@WORKER_HOME@/workspaces/496/mr-8")
prepare("496-mr-8", ok=False)
assert not Path("@CONTROL_HOME@/state/channels/496/mr-8").exists()
assert not Path("@RUNTIME_HOME@/environments/496/mr-8").exists()
assert os.path.islink("@WORKER_HOME@/workspaces/496/mr-8")
assert stat.S_IMODE(Path("{CHANNEL}").stat().st_mode) == 0o2750
assert Path("{CHANNEL}").stat().st_gid == @WORKER_GID@
for parent in (Path("{CHANNEL}"), Path("{BUILD}")):
    marker = parent / "readable"
    marker.write_text("visible")
    os.chown(marker, @WORKER_UID@, @WORKER_GID@)
# Bootstrap reads the Control request before entering its PID namespace.
for mr in ("496/mr-1", "496/mr-2", "497/mr-1"):
    request = Path("@CONTROL_STATE@/channels") / mr / "request.json"
    request.write_text("{{}}")
    os.chown(request, @CONTROL_UID@, @WORKER_GID@)
    request.chmod(0o640)
Path("@CONTROL_HOME@/credential").touch()
subprocess.Popen(["setpriv", "--reuid=@CONTROL_UID@", "--regid=@CONTROL_GID@", "--clear-groups",
                  sys.executable, "{RELEASE}/listener.py"], stdin=subprocess.DEVNULL,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
command = [sys.executable, "-c",
           "from real_agent.deployment import WORKER_WORKSPACES;"
           "from real_agent.worker_execution import SystemWorker;"
           "SystemWorker(WORKER_WORKSPACES, @WORKER_UID@).start('496-mr-1')"]
environment = dict(os.environ, PYTHONPATH="{RELEASE}")
second_command = [*command[:2], command[2].replace("496-mr-1", "497-mr-1")]
subprocess.run(["setpriv", "--reuid=@CONTROL_UID@", "--regid=@CONTROL_GID@", "--clear-groups", *second_command],
               env=environment, check=True)
second_unit = {unit_name("497-mr-1")!r}
second_log = Path("@CONTROL_HOME@/state/channels/497/mr-1/worker.stdout")
for _ in range(80):
    if second_log.exists() and "second Worker running" in second_log.read_text():
        break
    time.sleep(.1)
else:
    error = second_log.with_suffix(".stderr")
    raise AssertionError(error.read_text() if error.is_file() else "second Worker stderr missing")
second_group = subprocess.check_output(["systemctl", "show", "-p", "ControlGroup", "--value", second_unit], text=True).strip()
assert second_group.startswith("/")
second_pids = (Path("/sys/fs/cgroup") / second_group.lstrip("/") / "cgroup.procs").read_text().split()
task_pids = [pid for pid in second_pids if Path("/proc", pid).stat().st_uid == @WORKER_UID@]
assert len(task_pids) == 2  # namespace init and its Runner
(Path("{CHANNEL}") / "other-pid").write_text(task_pids[0])
subprocess.run(["setpriv", "--reuid=@CONTROL_UID@", "--regid=@CONTROL_GID@", "--clear-groups", *command],
               env=environment, check=True)
stdout = Path("{CHANNEL}/worker.stdout")
stderr = Path("{CHANNEL}/worker.stderr")
for _ in range(80):
    if stdout.exists() and "worker sandbox verified" in stdout.read_text():
        break
    time.sleep(.1)
else:
    subprocess.run(["systemctl", "status", {UNIT!r}])
    print(stderr.read_text() if stderr.exists() else "Worker stderr missing", file=sys.stderr)
    raise SystemExit(1)
stop_second = [*second_command[:2], second_command[2].replace(".start(", ".stop(")]
# Use the launcher request as Control and check both units from the operator.
stop_second[2] = stop_second[2].replace(".stop(", ".activation.call('stop', key=")
subprocess.run(["setpriv", "--reuid=@CONTROL_UID@", "--regid=@CONTROL_GID@", "--clear-groups", *stop_second],
               env=environment, check=True)
assert subprocess.check_output(["systemctl", "show", "-p", "MainPID", "--value", second_unit], text=True).strip() == "0"
assert int(subprocess.check_output(["systemctl", "show", "-p", "MainPID", "--value", {UNIT!r}], text=True)) > 0
(Path("{CHANNEL}") / "release").touch()

failed_start = [*command[:2], command[2].replace("496-mr-1", "496-mr-2")]
subprocess.run(["setpriv", "--reuid=@CONTROL_UID@", "--regid=@CONTROL_GID@", "--clear-groups", *failed_start],
               env=environment, check=True)
# The minimal guest boots without a system bus. Read PID 1's private socket
# as guest root, while activation above still authenticates as Control.
verify_failed = r'''
from pathlib import Path
import subprocess
import time
from real_agent.deployment import WORKER_WORKSPACES
from real_agent.worker_execution import SystemWorker
from real_agent.worker_launch import unit_name

worker = SystemWorker(WORKER_WORKSPACES, @WORKER_UID@)
key = "496-mr-2"
for _ in range(80):
    state = worker.status(key)
    if state["ActiveState"] == "failed" and state["MainPID"] == "0":
        break
    time.sleep(.1)
else:
    raise AssertionError("fixture Worker did not report failed")
assert (state["ExecMainCode"], state["ExecMainStatus"]) == ("1", "231"), state
assert worker.stop(key)["ActiveState"] == "failed"
retained = worker.status(key)
assert (retained["ActiveState"], retained["ExecMainCode"], retained["ExecMainStatus"]) == ("failed", "1", "231")

# Queue a new invocation behind a slow unit. Until the dependency finishes,
# systemd retains the previous invocation's failed state.
unit = unit_name(key)
units = Path("/run/systemd/system")
gate = "ra-worker-fixture-delay.service"
(units / gate).write_text("[Service]\\nType=oneshot\\nExecStart=/usr/bin/sleep 10\\n")
dropin = units / (unit + ".d")
dropin.mkdir()
(dropin / "fixture-delay.conf").write_text("[Unit]\\nAfter=" + gate + "\\n")
subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=5)
subprocess.run(["systemctl", "--no-block", "start", gate, unit], check=True, timeout=5)
pending = worker.status(key)
assert (pending["ActiveState"], pending["MainPID"], pending["ControlGroup"]) == ("failed", "0", ""), pending
assert int(pending["Job"]) > 0, pending
try:
    worker.require_quiescent(key)
except ValueError:
    pass
else:
    raise AssertionError("pending start was accepted for a new task")

class GuestActivation:
    def call(self, operation, key):
        assert (operation, unit_name(key)) == ("stop", unit)
        subprocess.run(["systemctl", operation, unit_name(key)], check=True, timeout=5)

worker.activation = GuestActivation()
stopped = worker.stop(key, cancel_pending_start=True)
assert (stopped["Job"], stopped["MainPID"]) == ("0", "0"), stopped
assert int(subprocess.check_output(["systemctl", "show", "-P", "Job", gate])) > 0
'''
subprocess.run([sys.executable, "-c", verify_failed], env=environment, check=True)
"""


PILOT_PROBE = """
import os
import stat
import tempfile
import time
from pathlib import Path
from real_agent.deployment import RUNTIME_SOCKET
from real_agent.runtime_socket import RuntimeClient
from real_agent.worker_baseline import WorkerBaseline
from real_agent.workspace import GitRepositoryCache, MergeRequestBaseline

assert (os.getuid(), os.getgid()) == (@CONTROL_UID@, @CONTROL_GID@)
assert @RPC_GID@ in os.getgroups()
for _ in range(80):
    path = Path(RUNTIME_SOCKET)
    try:
        ready = path.is_socket() and stat.S_IMODE(path.stat().st_mode) == 0o660
    except (PermissionError, FileNotFoundError):
        ready = False
    if ready:
        assert RuntimeClient(RUNTIME_SOCKET, expected_uid=@RUNTIME_UID@).call("environment", action="limits") == {"fixture": True}
        break
    time.sleep(.1)
else:
    raise AssertionError("runtime socket did not start")

# Control's private /tmp and the writable channel are separate mounts. The
# Worker later reads this pack from its read-only /control under its own UID.
with tempfile.TemporaryDirectory() as scratch:
    repo = Path(scratch)
    cache = GitRepositoryCache(repo / "cache")
    cache._git(["init", "-q"], cwd=repo)
    (repo / "review.txt").write_text("pinned")
    cache._git(["add", "review.txt"], cwd=repo)
    cache._git(["commit", "-qm", "review source"], cwd=repo)
    head = cache._rev_parse(repo, "HEAD")
    mr = MergeRequestBaseline(496, 2, 496, "main", head, base_sha=head, start_sha=head)
    WorkerBaseline(cache, repo / ".git", mr).publish_review_objects(
        Path("@CONTROL_STATE@/channels/496/mr-2"), "note-42")
"""

RUNTIME_PROBE = """
import os
from pathlib import Path
from real_agent.deployment import RUNTIME_SOCKET, control_uid
from types import SimpleNamespace
from real_agent.runtime_socket import RuntimeServer, prepare_control_endpoint

assert (os.getuid(), os.getgid()) == (@RUNTIME_UID@, @RUNTIME_GID@)
assert @WORKSPACE_GID@ in os.getgroups() and @RPC_GID@ in os.getgroups()
assert Path("@DOCKER_SOCKET@").is_socket()

class Fixture:
    def call(self, action):
        assert action == "limits"
        return {"fixture": True}

prepare_control_endpoint(RUNTIME_SOCKET)
with RuntimeServer(RUNTIME_SOCKET, SimpleNamespace(environments=Fixture()), allowed_uids=(control_uid(),)) as server:
    server.serve_forever()
"""
