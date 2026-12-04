import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from types import SimpleNamespace
from contextlib import redirect_stdout
from unittest.mock import patch

from real_agent import review_workflow as review
from real_agent.worker_baseline import WorkerBaseline, retire_review_objects
from real_agent.workspace import GitRepositoryCache, MergeRequestBaseline
from real_agent.worker_runner import run_agent, WorkerTerminated

# Real child processes on the OpenCode adapter entry point, using only a deterministic model fixture.
CLI = '''#!/usr/bin/python3
import json, os, sys, time
from pathlib import Path
data = json.load(sys.stdin)
role = data["role"]
out = Path(os.environ["TEST_REVIEW_EVENTS"])
env = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
assert env["permission"].get("*") == "deny" and env["permission"]["read"] == "allow"
assert "mcp" not in env and "--session" not in sys.argv
assert Path("source/lib/caller.py").read_text() == "run(0)\\n"
assert Path("source/lib/change.py").read_text() == "answer = 5\\n"
assert not Path("source/evil").exists()
assert Path("1/after").read_text() == "answer = 5\\n"
(out / role).write_text(json.dumps({"pid":os.getpid(), "home": os.environ["HOME"], "begin":time.monotonic()}))
if role in ("correctness", "tests"):
    assert "candidates" not in data
    peer = "tests" if role == "correctness" else "correctness"
    until = time.monotonic() + 3
    while not (out / peer).exists() and time.monotonic() < until:
        time.sleep(.01)
    assert (out / peer).exists()
mode = os.getenv("TEST_REVIEW_MODE", "")
if mode == "stall" and role == "tests":
    time.sleep(60)
if mode == "disk" and role == "tests":
    print("SQLITE_FULL: database or disk is full", file=sys.stderr)
    sys.exit(1)
if mode == "fail" and role == "tests":
    sys.exit(1)
finding = {"title":"reviewer wording", "body":"proposed change", "severity":"medium",
           "side":"new", "path":"lib/change.py","line":1,"evidence":"draft"}
if role == "adjudicator":
    items = data["candidates"]
    assert all(it["original_line"] == "answer = 5" for it in items)
    decisions = [{"id":it["id"],"verdict":"accept" if i == 0 else "duplicate",
                  "title":"judge title","body":"judge body","evidence":"verified caller run(0)",
                  "reason":"read source/lib/caller.py",
                  "verification":{"path":"lib/caller.py","line":1,"side":"new",
                                  "quote":"wrong" if mode == "bad-proof" else "run(0)"}} for i,it in enumerate(items)]
    if mode == "incomplete" and decisions:
        decisions.pop()
    payload = {"decisions":decisions,"limitations":[]}
else:
    payload = {"findings":[finding],"limitations":[]}
if mode == "no-anchor" and role != "adjudicator":
    payload["findings"][0]["line"] = 55
for kind,part in [("step_start",{}),("text",{"text":json.dumps(payload)}),
                  ("step_finish",{"reason":"stop"})]:
    print(json.dumps({"type":kind,"sessionID":"ses_" + role,"part":part}))
'''


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.events = self.root / "events"
        self.events.mkdir()
        self.cli = self.root / "cli"
        self.cli.write_text(CLI)
        self.cli.chmod(0o700)
        self.control = self.root / "task-channel"
        self.control.mkdir()
        self.env = patch.dict(os.environ, {"HOME": str(self.root), "RA_CONTROL": str(self.control),
                                           "RA_OPENCODE": str(self.cli), "TEST_REVIEW_EVENTS": str(self.events)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.repo / "lib").mkdir()
        (self.repo / "lib/change.py").write_text("answer = 1\n")
        (self.repo / "lib/caller.py").write_text("run(0)\n")
        (self.repo / "evil").symlink_to(self.root)
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "lib/change.py").write_text("answer = 5\n")
        self.git("commit", "-qam", "change")
        head = self.git("rev-parse", "HEAD")
        self.refs = {"base_sha": base, "start_sha": base, "head_sha": head}
        current = MergeRequestBaseline(1, 2, 1, "main", head, base_sha=base, start_sha=base)
        self.baseline = WorkerBaseline(GitRepositoryCache(self.root / "cache"), self.repo / ".git", current)
        self.baseline.publish_review_objects(self.control, "note-1")
        self.spec = {"workflow": "mr_review", "review_objects": "note-1", "query_only": True,
                     "base": head, "merge_request": self.refs,
                     "goal": "请审查这个 MR", "adapter": "opencode",
                     "continuation": {"previous_adapter": "opencode", "session": "ses_history"},
                     "model": {"model": "offline", "context_tokens": 8000, "output_tokens": 1024,
                               "endpoint": "http://model.invalid", "timeout": 1}}
        (self.repo / "lib/change.py").write_text("DIRTY\n")
        (self.repo / "lib/caller.py").write_text("LOCAL ONLY\n")
        (self.repo / ".gitattributes").write_text("*.py -diff\n")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def run_review(self, mode="", seconds=12):
        out = io.StringIO()
        with patch.dict(os.environ, {"TEST_REVIEW_MODE": mode}), redirect_stdout(out), patch(
                "real_agent.review_workflow.Path.cwd", return_value=self.repo):
            rc, timed_out = run_agent(self.spec, time.monotonic() + seconds)
        self.assertEqual((rc, timed_out), (0, False))
        handoff = self.root / "handoff"
        handoff.write_text(out.getvalue())
        return review.read_result(handoff, self.refs)

    def test_native_roles_overlap_fresh_and_judge_reads_committed_caller(self):
        result = self.run_review()
        self.assertEqual(result["status"], "complete")
        traces = [json.loads((self.events / role).read_text()) for role in review.ROLES]
        self.assertEqual(len(set(r["home"] for r in traces)), 3)
        self.assertEqual(len(set(r["pid"] for r in traces)), 3)
        self.assertEqual([f["title"] for f in result["findings"]], ["judge title"])
        self.assertIn("lib/caller.py", result["findings"][0]["evidence"])
        self.assertEqual((self.repo / "lib/change.py").read_text(), "DIRTY\n")

    def test_claude_roles_use_read_tools_without_mcp_or_shared_sessions(self):
        self.spec["adapter"] = "claude-code"
        self.spec["model"]["effort"] = "high"
        credentials = self.root / "dummy-files"
        credentials.mkdir()
        for name in ("gitlab-mcp-token", "claude-api-key"):
            (credentials / name).touch()
        self.cli.write_text("""#!/usr/bin/python3
import json, os, sys, uuid
from pathlib import Path
payload = json.load(sys.stdin)
role = payload["role"]
for option in ("--tools","--allowedTools"):
    assert set(sys.argv[sys.argv.index(option)+1].split(",")) == {"Read","Glob","Grep"}
assert "--resume" not in sys.argv and "--mcp-config" not in sys.argv
assert sys.argv[sys.argv.index("--effort")+1] == "high"
assert sys.argv[sys.argv.index("--model")+1] == "offline"
(Path(os.environ["TEST_REVIEW_EVENTS"]) / role).write_text(os.environ["CLAUDE_CONFIG_DIR"])
body = {"decisions" if role == "adjudicator" else "findings": [], "limitations":[]}
print(json.dumps({"type":"result", "subtype":"success", "is_error":False, "stop_reason":"end_turn",
                  "result":json.dumps(body), "session_id":str(uuid.uuid4())}))
""")
        with patch.dict(os.environ, {"RA_CLAUDE":str(self.cli), "CREDENTIALS_DIRECTORY": str(credentials)}):
            result = self.run_review()
        self.assertEqual(result["status"], "complete")
        self.assertEqual(len({(self.events / r).read_text() for r in review.ROLES}), 3)

    def test_one_failure_keeps_partial_adjudicated_work(self):
        result = self.run_review("fail")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["roles"]["tests"], "failed")
        self.assertEqual(len(result["findings"]), 1)

    def test_role_temporary_storage_failure_is_visible_in_partial_result(self):
        result = self.run_review("disk")
        self.assertEqual((result["status"], result["roles"]["tests"]), ("partial", "storage_exhausted"))
        self.assertIn("临时空间不足", review.summary(result))

    def test_one_timeout_leaves_time_for_adjudication(self):
        result = self.run_review("stall", seconds=3)
        self.assertEqual(result["roles"]["tests"], "timed_out")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["roles"]["adjudicator"], "succeeded")
        pid = json.loads((self.events / "tests").read_text())["pid"]
        self.assertFalse(Path(f"/proc/{pid}").exists())

    def test_renamed_file_binds_old_and_new_positions_to_original_diff(self):
        from real_agent.review_evidence import make_view, pinned_repo
        (self.repo / "before name").write_text("one\ntwo\nthree\nfour\nfive\n")
        self.git("add", "before name")
        self.git("commit", "-qm", "before rename")
        base = self.git("rev-parse", "HEAD")
        self.git("mv", "before name", "after name")
        (self.repo / "after name").write_text("one\ntwo\nchanged\nfour\nfive\n")
        self.git("add", "after name")
        self.git("commit", "-qm", "rename")
        head = self.git("rev-parse", "HEAD")
        repo = pinned_repo(self.root, {"head_sha": head, "base_sha": base}, None, objects=self.repo / ".git/objects")
        view = self.root / "snapshot"
        view.mkdir()
        anchors, gaps = make_view(view, {"base_sha":base,"head_sha":head}, None, repo=repo)
        self.assertEqual(gaps, [])
        self.assertEqual(anchors["before name", "old", 3], ("before name", "after name", "three"))
        self.assertEqual(anchors["after name", "new", 3], ("before name", "after name", "changed"))

    def test_runner_cancellation_reaps_both_roles(self):
        from real_agent import review_roles
        sleep = time.sleep
        def interrupt(_):
            if all((self.events / r).exists() for r in review.REVIEWERS):
                raise WorkerTerminated
            sleep(.01)
        with patch.object(review.Path, "cwd", return_value=self.repo), patch.object(review_roles.time, "sleep", interrupt):
            with self.assertRaises(WorkerTerminated):
                review.run(self.spec, time.monotonic() + 15, lambda *_a, **_kw: None)
        for role in review.REVIEWERS:
            pid = json.loads((self.events / role).read_text())["pid"]
            self.assertFalse(Path(f"/proc/{pid}").exists())
        self.assertFalse((self.events / "adjudicator").exists())

    def test_missing_decision_or_anchor_never_leaks_raw_comments(self):
        result = self.run_review("incomplete")
        self.assertEqual((result["status"], result["findings"]), ("blocked", []))
        self.assertNotIn("reviewer wording", review.summary(result))
        result = self.run_review("no-anchor")
        self.assertEqual((result["status"], result["findings"]), ("partial", []))
        self.assertTrue(result["limitations"])

    def test_fabricated_judge_citation_withholds_finding(self):
        result = self.run_review("bad-proof")
        self.assertEqual((result["status"], result["findings"]), ("partial", []))
        self.assertIn("引文", result["limitations"][0])

    def test_closed_review_reads_only_note_scoped_objects_without_checkout(self):
        from real_agent.review_evidence import pinned_repo
        control = self.root / "channel"
        control.mkdir()
        current = MergeRequestBaseline(1, 2, 1, "main", self.refs["head_sha"],
                                       base_sha=self.refs["base_sha"], start_sha=self.refs["start_sha"])
        baseline = WorkerBaseline(GitRepositoryCache(self.root / "cache"), self.repo / ".git", current)
        (self.repo / "unrelated").write_text("unreachable content")
        hidden = self.git("hash-object", "-w", "unrelated")
        with patch("real_agent.worker_baseline.available_storage", return_value=0):
            with self.assertRaisesRegex(ValueError, "insufficient storage"):
                baseline.publish_review_objects(control, "note-1")
        baseline.publish_review_objects(control, "note-7")
        objects = control / "review-objects-note-7"
        checked = pinned_repo(self.root, self.refs, None, objects=objects)
        self.assertNotEqual(subprocess.run(["git", "-C", str(checked), "cat-file", "-e", hidden],
                                           stderr=subprocess.DEVNULL).returncode, 0)
        self.assertEqual(sorted(f.suffix for f in (objects / "pack").iterdir()), [".idx", ".pack"])
        self.assertEqual((objects / "refs.json").stat().st_mode & 0o777, 0o440)
        self.spec.update(review_objects="note-7", query_only=True)
        self.repo.rename(self.root / "offline-repo")
        with patch.dict(os.environ, {"RA_CONTROL": str(control)}):
            self.assertEqual(self.run_review()["status"], "complete")
            self.spec["base"] = self.refs["base_sha"]
            self.refs["head_sha"] = self.spec["base"]
            self.assertEqual(self.run_review()["status"], "blocked")
        other = control / "review-objects-note-8"
        other.mkdir()
        retire_review_objects(control, "note-7")
        self.assertFalse(objects.exists())
        self.assertTrue(other.exists())

    def test_review_pack_omits_intermediate_commits_and_reachable_historical_blobs(self):
        from real_agent.review_evidence import pinned_repo
        base = self.refs["head_sha"]
        path = self.repo / "temporary-history"
        path.write_text("large historical artifact" * 90000)
        self.git("add", path.name)
        self.git("commit", "-qm", "intermediate")
        middle = self.git("rev-parse", "HEAD")
        retired_blob = self.git("rev-parse", "HEAD:" + path.name)
        self.git("rm", path.name)
        (self.repo / "endpoint").write_text("final source")
        self.git("add", "endpoint")
        self.git("commit", "-qm", "final")
        head = self.git("rev-parse", "HEAD")
        refs = {"base_sha": base, "head_sha": head, "start_sha": base}
        mr = MergeRequestBaseline(1, 2, 1, "main", head, base_sha=base, start_sha=base)
        WorkerBaseline(self.baseline.cache, self.baseline.repo, mr).publish_review_objects(self.control, "note-2")
        isolated = pinned_repo(self.root, refs, None, objects=self.control / "review-objects-note-2")
        for oid in (middle, retired_blob, self.refs["base_sha"]):
            self.assertNotEqual(subprocess.run(["git", "-C", str(isolated), "cat-file", "-e", oid],
                                               stderr=subprocess.DEVNULL).returncode, 0)
        self.assertEqual(subprocess.check_output(["git", "-C", str(isolated), "diff", "--name-only", base, head],
                                                 text=True).strip(), "endpoint")
        self.assertEqual(subprocess.check_output(["git", "-C", str(isolated), "show", f"{head}:endpoint"],
                                                 text=True), "final source")

    def test_snapshot_charges_blocks_and_entries_including_empty_files_and_directories(self):
        from real_agent.review_evidence import make_view, pinned_repo
        # Materializing 4 KiB plus one byte requires two data blocks per file.
        for index in range(12):
            parent = self.repo / "tree" / str(index)
            parent.mkdir(parents=True)
            (parent / "empty").touch()
            (parent / "small").write_bytes(b"x" * 4097)
        self.git("add", "tree")
        self.git("commit", "-qm", "add unchanged tree")
        base = self.git("rev-parse", "HEAD")
        (self.repo / "changed").write_text("line")
        self.git("add", "changed")
        self.git("commit", "-qm", "one edit")
        refs = {"base_sha": base, "head_sha": self.git("rev-parse", "HEAD")}
        isolated = pinned_repo(self.root, refs, None, objects=self.repo / ".git/objects")
        root = self.root / "view"
        root.mkdir()
        fs = SimpleNamespace(f_frsize=4096, f_bavail=108, f_files=1000, f_favail=900)
        with patch("real_agent.review_evidence.os.statvfs", return_value=fs):
            anchors, gaps = make_view(root, refs, None, repo=isolated)
        self.assertIn(("changed", "new", 1), anchors)
        self.assertTrue(any("源码树" in gap for gap in gaps))
        self.assertGreater(len(list((root / "source/tree").glob("*/small"))), 0)
        self.assertLess(len(list((root / "source/tree").glob("*/small"))), 12)
        inodes, blocks = set(), 0
        for item in root.rglob("*"):
            info = item.stat()
            blocks += 1  # directory entry, including each link and empty file
            if item.is_file() and info.st_ino not in inodes:
                blocks += (info.st_size + fs.f_frsize - 1) // fs.f_frsize
            inodes.add(info.st_ino)
        self.assertLessEqual(blocks, fs.f_bavail // 3)

    def test_parent_validates_bound_head_and_adjudicated_only(self):
        result = self.run_review()
        handoff = self.root / "bad"
        for change in ({"diff_refs": {**self.refs, "start_sha": "a"*40}},
                       {"roles": {**result["roles"], "adjudicator": "failed"}},
                       {"status":"blocked"}):
            handoff.write_text(json.dumps({**result, **change}))
            with self.assertRaises(ValueError):
                review.read_result(handoff, self.refs)
