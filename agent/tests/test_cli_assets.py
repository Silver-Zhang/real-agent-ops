import base64
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import time
from unittest import TestCase, mock
from urllib.parse import quote

from tools import cli_assets


class CliAssetsTests(TestCase):
    def setUp(self):
        work = self.enterContext(TemporaryDirectory())
        self.work = Path(work)
        self.cache = self.work / "cache"
        self.binary = b"test platform binary"
        self.digest = hashlib.sha256(self.binary).hexdigest()

    def test_cache_prune_keeps_current_rollback_rehearsal_and_active_assets(self):
        self.cache.mkdir()
        locks = []
        for label, digest in (("current", "a"), ("rollback", "b"), ("baseline", "c")):
            folder = self.work / label
            folder.mkdir()
            (folder / "opencode.lock.json").write_text(json.dumps({"binary_sha256": digest * 64}))
            locks.append(folder)
        (locks[0] / "claude.lock.json").write_text(json.dumps({"binary_sha256": "d" * 64}))
        kept = [self.cache / ("opencode-" + value * 64) for value in "abc"]
        kept.append(self.cache / ("claude-" + "d" * 64))
        pinned = self.cache / ("opencode-" + "e" * 64)
        active = self.cache / ("claude-" + "f" * 64)
        obsolete = self.cache / ("opencode-" + "1" * 64)
        unknown = self.cache / "operator-file"
        for path in (*kept, pinned, active, obsolete, unknown):
            path.touch()
        link = self.cache / ("claude-" + "2" * 64)
        link.symlink_to(unknown)
        with active.open("rb"):
            cli_assets.prune_cache(self.cache, locks, [pinned])
            self.assertTrue(obsolete.exists())
            cli_assets.prune_cache(self.cache, locks, [pinned], apply=True)
        self.assertFalse(obsolete.exists())
        for path in (*kept, pinned, active, unknown, link):
            self.assertTrue(path.exists(), path)

    def test_scratch_prune_only_removes_old_inactive_owned_directories(self):
        abandoned, active, fresh, unknown = (
            self.work / name for name in ("ra-ci-smoke.101", "ra-ci-smoke.102", "ra-ci-smoke.103", "user-work")
        )
        for path in (abandoned, active, fresh, unknown):
            path.mkdir()
            (path / "console.log").touch()
        old = time.time() - cli_assets.STALE_SECONDS * 2
        for path in (abandoned, active, unknown):
            os.utime(path, (old, old))
        (self.work / "ra-ci-smoke.104").symlink_to(unknown, target_is_directory=True)
        with (active / "console.log").open("rb"):
            cli_assets.prune_scratch(self.work, "runner")
            self.assertTrue(abandoned.exists())
            cli_assets.prune_scratch(self.work, "runner", apply=True)
        self.assertFalse(abandoned.exists())
        for path in (active, fresh, unknown, self.work / "ra-ci-smoke.104"):
            self.assertTrue(path.exists(), path)

    def release(self, tool, version, *, symlink=False):
        package, channel, platform, member = cli_assets.PACKAGES[tool]
        tarball = BytesIO()
        with tarfile.open(fileobj=tarball, mode="w:gz") as tar:
            entry = tarfile.TarInfo(member)
            if symlink:
                entry.type = tarfile.SYMTYPE
                entry.linkname = "other"
                tar.addfile(entry)
            else:
                entry.size = len(self.binary)
                tar.addfile(entry, BytesIO(self.binary))
        archive = tarball.getvalue()
        path = f"{platform}/-/{platform.rsplit('/', 1)[-1]}-{version}.tgz"
        return {
            f"{quote(package, safe='@')}/{channel}": json.dumps({
                "name": package, "version": version, "optionalDependencies": {platform: version},
            }).encode(),
            f"{quote(platform, safe='@')}/{version}": json.dumps({
                "name": platform, "version": version,
                "dist": {"tarball": cli_assets.REGISTRY + path,
                         "integrity": "sha512-" + base64.b64encode(hashlib.sha512(archive).digest()).decode()},
            }).encode(),
            path: archive,
        }

    def test_discovers_each_cli_and_reuses_verified_cache(self):
        for tool in ("opencode", "claude"):
            with self.subTest(tool=tool):
                responses = self.release(tool, "1.12.1")
                with mock.patch.object(cli_assets, "open_registry",
                                       side_effect=lambda path: BytesIO(responses[path])) as requests:
                    lock = cli_assets.discover_lock(tool, {"version": "1.9.9"}, self.cache)
                    self.assertEqual(requests.call_count, 3)
                    binary = cli_assets.ensure(tool, lock, self.cache)
                    self.assertEqual(requests.call_count, 3)
                self.assertEqual(lock["version"], "1.12.1")
                self.assertEqual(lock["binary_sha256"], self.digest)
                self.assertEqual(binary.stat().st_mode & 0o777, 0o555)
                self.assertEqual(binary.read_bytes(), self.binary)
                archive_path = lock["archive_url"].removeprefix(cli_assets.REGISTRY)
                self.assertEqual(lock["archive_sha256"], hashlib.sha256(responses[archive_path]).hexdigest())
                if tool == "claude":
                    upstream = cli_assets.CLAUDE_RELEASES + "/1.12.1"
                    self.assertEqual(lock["platform"], "linux-x64")
                    self.assertEqual(lock["manifest_url"], upstream + "/manifest.json")
                    self.assertEqual(lock["binary_url"], upstream + "/linux-x64/claude")

    def test_does_not_propose_same_or_older_version(self):
        responses = self.release("claude", "2.1.330")
        for locked in ("2.1.330", "2.1.333"):
            with mock.patch.object(cli_assets, "open_registry",
                                   side_effect=lambda path: BytesIO(responses[path])) as requests:
                self.assertIsNone(cli_assets.discover_lock("claude", {"version": locked}, self.cache))
                requests.assert_called_once_with("@anthropic-ai%2Fclaude-code/latest")
        self.assertFalse(self.cache.exists())

    def test_new_binary_matches_historical_lock_from_different_archive(self):
        lock = {"version": "1.19.5", "binary_sha256": self.digest,
                "archive_url": "https://github.com/anomalyco/opencode/releases/download/v1.19.5/opencode-linux-x64-baseline.tar.gz",
                "archive_sha256": "0" * 64}
        responses = self.release("opencode", lock["version"])
        preferred = self.work / "older"
        preferred.write_bytes(b"wrong CLI version")
        preferred.chmod(0o555)
        with mock.patch.object(cli_assets, "open_registry", side_effect=lambda path: BytesIO(responses[path])):
            binary = cli_assets.ensure("opencode", lock, self.cache, preferred)
        self.assertEqual(binary.read_bytes(), self.binary)
        self.assertEqual(preferred.read_bytes(), b"wrong CLI version")

    def test_bad_archive_integrity_leaves_no_cached_binary(self):
        responses = self.release("opencode", "1.19.5")
        archive_path = next(path for path in responses if path.endswith(".tgz"))
        responses[archive_path] += b"invalid"
        lock = {"version": "1.19.5", "binary_sha256": self.digest}
        with mock.patch.object(cli_assets, "open_registry", side_effect=lambda path: BytesIO(responses[path])):
            with self.assertRaisesRegex(ValueError, "integrity digest"):
                cli_assets.ensure("opencode", lock, self.cache)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_rejects_unlocked_binary_and_archive_digests(self):
        version = "2.1.333"
        responses = self.release("claude", version)
        archive_path = next(path for path in responses if path.endswith(".tgz"))
        lock = {"version": version, "binary_sha256": "0" * 64}
        wrong_archive = {"binary_sha256": self.digest, "archive_url": cli_assets.REGISTRY + archive_path,
                         "archive_sha256": "0" * 64}
        with mock.patch.object(cli_assets, "open_registry", side_effect=lambda path: BytesIO(responses[path])):
            with self.assertRaisesRegex(ValueError, "binary does not match"):
                cli_assets.ensure("claude", lock, self.cache)
            with self.assertRaisesRegex(ValueError, "archive does not match"):
                cli_assets.ensure("claude", {**lock, **wrong_archive}, self.cache)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_requires_a_regular_archive_member(self):
        responses = self.release("claude", "2.1.333", symlink=True)
        with mock.patch.object(cli_assets, "open_registry", side_effect=lambda path: BytesIO(responses[path])):
            with self.assertRaisesRegex(ValueError, "regular CLI binary"):
                cli_assets.ensure("claude", {"version": "2.1.333", "binary_sha256": self.digest}, self.cache)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_cli_prints_only_absolute_preferred_path(self):
        lock = self.work / "lock.json"
        lock.write_text(json.dumps({"version": "1.19.5", "binary_sha256": self.digest}))
        binary = self.work / "opencode"
        binary.write_bytes(self.binary)
        binary.chmod(0o555)
        result = subprocess.run([sys.executable, "-I", "-B", cli_assets.__file__, "ensure", "opencode",
                                 lock, self.cache, "--prefer", binary], check=True, capture_output=True, text=True)
        self.assertEqual(result.stdout, f"{binary}\n")
        self.assertEqual(result.stderr, "")
        self.assertFalse(self.cache.exists())
