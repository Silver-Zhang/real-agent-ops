import hashlib
import json
import os
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from real_agent.sandbox import Sandbox, SandboxError, verify_cgroup
from real_agent.job_tools import JobTools
from real_agent.local_runtime import LocalRuntime
from tests.test_local_runtime import ComputeTestCase


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="s45-kernel-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.view = self.root / "view"
        self.view.mkdir()
        (self.view / "source").write_text("source")
        self.sandbox = Sandbox("/usr/bin/true", hashlib.sha256(Path("/usr/bin/true").read_bytes()).hexdigest())
        self.addCleanup(self.sandbox.stop)

    def run_code(self, code):
        child = self.sandbox.start(self.view, ["/usr/bin/python3", "-c", code])
        out, err = child.communicate(timeout=15)
        self.assertEqual(child.returncode, 0, err.decode())
        return json.loads(out)

    def test_real_namespace_readonly_and_hidden_credentials(self):
        secret = self.root / "sibling-mr-secret"
        secret.write_text("SYNTHETIC_SECRET")
        with mock.patch.dict(os.environ, {"RA_GITLAB_TOKEN": "SYNTHETIC_TOKEN"}):
            result = self.run_code('''import os,pathlib,json
result={"source":pathlib.Path("/workspace/source").read_text(),"token":os.getenv("RA_GITLAB_TOKEN")}
try: pathlib.Path("/workspace/source").write_text("bad");result["writable"]=True
except OSError: result["writable"]=False
result["outside"]=pathlib.Path(''' + repr(str(secret)) + ''').exists()
result["broker"]=pathlib.Path(''' + repr(str(Path(__file__).parents[1] / "real_agent")) + ''').exists()
result["hostroot"]=pathlib.Path("/proc/1/root"+''' + repr(str(secret)) + ''').exists()
print(json.dumps(result))''')
        self.assertEqual(result, {"source": "source", "token": None, "writable": False,
                                  "outside": False, "broker": False, "hostroot": False})
        self.assertEqual((self.view / "source").read_text(), "source")

    def test_real_socket_and_network_isolation(self):
        path = self.root / "docker.sock"
        with socket.socket(socket.AF_UNIX) as unix, socket.socket() as tcp:
            unix.bind(str(path))
            unix.listen()
            tcp.bind(("127.0.0.1", 0))
            tcp.listen()
            port = tcp.getsockname()[1]
            result = self.run_code('''import socket,json
result=[]
for family,address in [(socket.AF_UNIX,''' + repr(str(path)) + '''),(socket.AF_INET,("127.0.0.1",''' + str(port) + '''))]:
 s=socket.socket(family);s.settimeout(.2)
 try:s.connect(address);result.append(True)
 except OSError:result.append(False)
 s.close()
print(json.dumps(result))''')
        self.assertEqual(result, [False, False])

    def test_real_seccomp_process_and_namespace_guards(self):
        result = self.run_code('''import ctypes,os,pathlib,json
lib=ctypes.CDLL(None,use_errno=True); result=[]
for number,args in [(101,(0,0,0,0)),(272,(0x10000000,)),(308,(-1,0)),(425,(1,0))]:
 ctypes.set_errno(0);value=lib.syscall(number,*args);result.append([value,ctypes.get_errno()])
print(json.dumps({"calls":result,"status":pathlib.Path("/proc/self/status").read_text(),"cpus":len(os.sched_getaffinity(0))}))''')
        self.assertTrue(all(value == [-1, 1] for value in result["calls"]))
        self.assertIn("NoNewPrivs:\t1", result["status"])
        self.assertIn("CapEff:\t0000000000000000", result["status"])
        self.assertLessEqual(result["cpus"], 2)

    def test_real_scratch_limit_and_root_readonly(self):
        result = self.run_code('''import os,pathlib,json,resource
v=os.statvfs("/home/agent"); result={"scratch":v.f_blocks*v.f_frsize,"nofile":resource.getrlimit(resource.RLIMIT_NOFILE),"fsize":resource.getrlimit(resource.RLIMIT_FSIZE)}
try:pathlib.Path("/root-write").write_text("bad");result["root_write"]=True
except OSError:result["root_write"]=False
pathlib.Path("/home/agent/ok").write_text("allowed")
print(json.dumps(result))''')
        self.assertLessEqual(result["scratch"], 64 * 1024**2)
        self.assertFalse(result["root_write"])
        self.assertEqual(result["nofile"], [256, 256])
        self.assertEqual(result["fsize"], [16 * 1024**2, 16 * 1024**2])

    def test_cancel_kills_forked_namespace_descendants(self):
        child = self.sandbox.start(self.view, ["/usr/bin/python3", "-c",
            'import os,time; pid=os.fork(); os.setsid() if pid==0 else None; print("ready",flush=True); time.sleep(30)'])
        self.assertIn(b"ready", child.stdout.readline())
        def descendants(pid):
            try:
                children = [int(p) for p in Path(f"/proc/{pid}/task/{pid}/children").read_text().split()]
            except FileNotFoundError:
                return []
            return children + [item for value in children for item in descendants(value)]
        pids = descendants(child.pid)
        self.assertTrue(pids)
        self.sandbox.stop()
        child.stdout.close();child.stderr.close();child.stdin.close()
        for _ in range(20):
            alive = []
            for pid in pids:
                try:
                    if Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z": alive.append(pid)
                except FileNotFoundError: pass
            if not alive: break
            time.sleep(.05)
        self.assertEqual(alive, [])

    def test_pinned_binary_and_missing_cgroup_fail_closed(self):
        with self.assertRaises(SandboxError):
            Sandbox("/usr/bin/true", "0" * 64)
        def read(path):
            if str(path) == "/proc/self/cgroup": return "0::/fixture"
            return "max 100000" if path.name == "cpu.max" else "max"
        with mock.patch.object(Path, "read_text", read):
            with self.assertRaises(SandboxError): verify_cgroup()


class ToolTests(ComputeTestCase):
    def setUp(self):
        super().setUp()
        self.directory = self.tmp / "job"
        self.directory.mkdir(mode=0o700)
        class Client:
            def __init__(inner, runtime): inner.runtime = runtime
            def submit(inner, request): return inner.runtime.submit(request)
            def logs(inner, run_id, **kw): return inner.runtime.logs(run_id, **kw)
            def cancel(inner, run_id): return inner.runtime.cancel(run_id)
        self.tools = JobTools(self.manager, self.identity(), self.directory, Client(self.runtime), "note-1")

    def test_edits_save_preimage_and_model_view_has_no_git(self):
        before = (self.handle.paths.src / "README.md").read_text()
        self.tools.invoke("write_file", {"path": "README.md", "content": "new source"})
        self.assertEqual((self.tools.view / "README.md").read_text(), "new source")
        self.assertEqual(next((self.directory / "rescue").iterdir()).read_text(), before)
        self.assertFalse((self.tools.view / ".git").exists())
        self.assertIn("edit-complete", (self.directory / "audit.jsonl").read_text())

    def test_malicious_paths_and_ambiguous_edit_refused(self):
        for path in ("../other", "/etc/passwd", ".git/config", "x/.git/y"):
            with self.assertRaises(ValueError): self.tools.invoke("write_file", {"path": path, "content": "bad"})
        with self.assertRaises(ValueError):
            self.tools.invoke("edit_file", {"path": "README.md", "old": "missing", "new": "bad"})

    def test_snapshot_and_writes_share_real_lock(self):
        import threading
        entered, release, edited = threading.Event(), threading.Event(), threading.Event()
        from real_agent import job_tools
        original = job_tools.export_source
        def capture(*args, **kw):
            entered.set(); release.wait(2); return original(*args, **kw)
        with mock.patch.object(job_tools, "export_source", side_effect=capture):
            compute = threading.Thread(target=lambda: self.tools.invoke("compute", {"request_id": "test", "argv": ["/bin/true"]}))
            compute.start();self.assertTrue(entered.wait(2))
            edit = threading.Thread(target=lambda: (self.tools.invoke("write_file", {"path": "README.md", "content": "after export"}), edited.set()))
            edit.start();self.assertFalse(edited.wait(.1));release.set()
            compute.join(5);edit.join(5)
        self.assertTrue(edited.is_set())

    def test_budget_and_closed_job_refuse_without_deletion(self):
        self.tools.max_bytes = 1
        with self.assertRaises(Exception):
            self.tools.invoke("write_file", {"path": "README.md", "content": "new"})
        self.assertEqual((self.handle.paths.src / "README.md").read_text(), "seed\n")
        self.tools.close()
        with self.assertRaises(ValueError):
            self.tools.invoke("compute", {"request_id": "test", "argv": ["/bin/true"]})

    def test_snapshot_rejection_restores_source_and_retains_proposal(self):
        with self.assertRaises(Exception):
            self.tools.invoke("write_file", {"path": '"unsupported-name', "content": "proposal"})
        self.assertFalse((self.tools.source / '"unsupported-name').exists())
        self.assertFalse(self.tools.poisoned)
        self.assertEqual((self.directory / "rescue/proposed-1").read_text(), "proposal")
        self.assertEqual((self.tools.view / "README.md").read_text(), "seed\n")
