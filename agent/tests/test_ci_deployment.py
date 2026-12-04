import hashlib
import io
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from tools import deploy_from_ci


class CIDeploymentTest(unittest.TestCase):
    def test_request_verifies_checksum_and_keeps_plan_separate(self):
        data = b"release"
        commit = "a" * 40
        digest = hashlib.sha256(data).hexdigest()
        with tempfile.TemporaryDirectory() as area:
            path = Path(area)
            request = f"plan\n{commit}\n{digest}\n\n".encode()
            self.assertEqual(deploy_from_ci.receive(io.BytesIO(request + data), path / "valid.tar"),
                             ("plan", commit, digest, ""))
            self.assertEqual((path / "valid.tar").read_bytes(), data)
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                deploy_from_ci.receive(io.BytesIO(request + b"other"), path / "wrong.tar")
            with self.assertRaisesRegex(ValueError, "invalid deployment request"):
                deploy_from_ci.receive(io.BytesIO(request.replace(b"plan", b"apply")), path / "no-auth.tar")
            with self.assertRaisesRegex(ValueError, "incomplete deployment request"):
                deploy_from_ci.receive(io.BytesIO(request.splitlines()[0]), path / "short.tar")

    def test_cli_fetch_scope_requires_verified_apply(self):
        data = b"release fixture"
        commit = "a" * 40
        digest = hashlib.sha256(data).hexdigest()
        with tempfile.TemporaryDirectory() as area:
            (Path(area) / "incoming").mkdir()
            for mode, token in (("plan", ""), ("apply", "fixture-job-token")):
                with self.subTest(mode=mode):
                    request = f"{mode}\n{commit}\n{digest}\n{token}\n".encode() + data
                    calls = mock.Mock()
                    with mock.patch.object(deploy_from_ci.os, "geteuid", return_value=0), \
                         mock.patch.object(deploy_from_ci.os, "umask") as umask, \
                         mock.patch.dict(deploy_from_ci.os.environ, {"RA_FETCH_LOCKED_CLI": "1"}, clear=True), \
                         mock.patch.object(deploy_from_ci.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(request))), \
                         mock.patch.object(deploy_from_ci.subprocess, "check_output", return_value=area), \
                         mock.patch.object(deploy_from_ci.subprocess, "run", calls.run), \
                         mock.patch.object(deploy_from_ci, "verify_main", calls.verify), \
                         mock.patch.object(deploy_from_ci, "check_host_tools", calls.tools), \
                         mock.patch.object(deploy_from_ci, "apply", calls.apply):
                        deploy_from_ci.main("https://git.example/project", "/base", "/seed-opencode")
                    umask.assert_called_once_with(0o077)
                    order = [name for name, _, _ in calls.mock_calls]
                    plan = calls.run.call_args_list[0]
                    self.assertEqual(plan.args[0][1:3], ["plan", "--locked-cli"])
                    self.assertEqual(plan.kwargs["env"], {})
                    self.assertEqual(sorted(p.name for p in (Path(area) / "incoming").iterdir()),
                                     [".receiver-lock"])
                    if mode == "apply":
                        self.assertEqual(order, ["verify", "tools", "run", "apply", "run"])
                        self.assertEqual(calls.apply.call_args.args[-1], {"RA_FETCH_LOCKED_CLI": "1"})
                        self.assertEqual(calls.run.call_args.args[0][-4:],
                                         ["prune-scratch", Path(area) / "incoming", "incoming", "--apply"])
                    else:
                        self.assertEqual(order, ["tools", "run"])

    def test_main_verification_binds_archive_content_and_branch(self):
        with tempfile.TemporaryDirectory() as area:
            root = Path(area)
            repo = root / "repo"
            subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
            (repo / "deployment.toml").write_text("# fixture\n")
            for name in deploy_from_ci.RELEASE_PATHS[1:]:
                folder = repo / name
                folder.mkdir(parents=True)
                (folder / "fixture").write_text(name)
            subprocess.run(["git", "-C", repo, "add", "."], check=True)
            subprocess.run(["git", "-C", repo, "-c", "user.name=CI", "-c", "user.email=ci@example.invalid",
                            "commit", "-qm", "release"], check=True)
            sha = subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True).strip()
            archive = subprocess.check_output(
                ["git", "-C", repo, "archive", "--format=tar", sha, *deploy_from_ci.RELEASE_PATHS]
            )
            digest = hashlib.sha256(archive).hexdigest()
            for index, (commit, checksum, failure) in enumerate((
                (sha, digest, None), (sha, "0" * 64, "differs"), ("0" * 40, digest, "no longer main"),
            )):
                scratch = root / str(index)
                scratch.mkdir()
                args = repo.as_uri(), scratch, commit, checksum, deploy_from_ci.git_environment("fixture")
                if failure:
                    with self.assertRaisesRegex(ValueError, failure):
                        deploy_from_ci.verify_main(*args)
                else:
                    deploy_from_ci.verify_main(*args)
