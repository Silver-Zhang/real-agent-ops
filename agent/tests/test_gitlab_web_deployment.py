import hashlib
import importlib.util
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


RELEASE_DIR = Path(__file__).resolve().parents[2] / "gitlab_integration/release"
spec = importlib.util.spec_from_file_location("gitlab_web_deploy", RELEASE_DIR / "deploy.py")
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)

REVISION = "a" * 40
RELEASE_REF = f"{deploy.REPOSITORY}:{REVISION}"
BASE_LAYER = "sha256:" + "1" * 64
RELEASE_LAYER = "sha256:" + "2" * 64
BASE_DIGEST = json.loads((RELEASE_DIR / "base.json").read_text())["image_manifest_digest"]
BASE = {"ref": f"gitlab/gitlab-ee@{BASE_DIGEST}", "id": "sha256:" + "3" * 64}
RELEASE_ID = "sha256:" + "4" * 64
REVISION_LABEL = {"org.opencontainers.image.revision": REVISION}


class GitLabWebDeploymentTest(unittest.TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        self.deployment = deploy.Deployment({
            "state_dir": scratch, "project_dir": scratch, "project": "fixture",
            "compose_files": [], "service": "gitlab",
        })
        self.layers = [BASE_LAYER, RELEASE_LAYER]
        config = json.dumps({"config": {"Labels": REVISION_LABEL}, "rootfs": {"diff_ids": self.layers}}).encode()
        self.config_digest = hashlib.sha256(config).hexdigest()
        self.archive = Path(scratch) / "fixture.tar.gz"
        manifest = [{"Config": "config.json", "RepoTags": [RELEASE_REF]}]
        with tarfile.open(self.archive, "w:gz") as archive:
            for name, data in (("manifest.json", json.dumps(manifest).encode()), ("config.json", config)):
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
        self.release = {"ref": RELEASE_REF, "id": RELEASE_ID, "config_id": "sha256:" + self.config_digest}
        self.images = {
            BASE["ref"]: {"Id": BASE["id"], "RootFS": {"Layers": [BASE_LAYER]}},
            RELEASE_REF: {"Id": RELEASE_ID, "RootFS": {"Layers": self.layers}, "Config": {"Labels": REVISION_LABEL}},
        }
        self.enterContext(patch.object(deploy, "inspect_image", self.images.__getitem__))
        self.enterContext(patch.object(self.deployment, "running", return_value={
            "Config": {"Image": BASE["ref"]}, "Image": BASE["id"],
        }))
        self.enterContext(patch.object(self.deployment, "wait_ready"))
        self.clean = self.enterContext(patch.object(self.deployment, "clean"))
        self.activate = self.enterContext(patch.object(self.deployment, "activate"))
        self.docker = self.enterContext(patch.object(deploy, "docker"))

    def publish(self):
        with patch.object(deploy, "receive", side_effect=lambda path, _digest: shutil.copyfile(self.archive, path)):
            self.deployment.deploy(REVISION, "0" * 64, self.config_digest)

    def test_first_release_and_retry_use_docker_id_for_running_image(self):
        self.publish()
        self.assertEqual(self.deployment.state(), {"active": self.release, "previous": BASE})
        self.activate.assert_called_once_with(self.release)
        self.publish()
        self.assertEqual(self.docker.call_count, 1)
        self.activate.assert_called_once_with(self.release)

    def test_wrong_loaded_layers_cannot_activate(self):
        self.images[RELEASE_REF]["RootFS"]["Layers"] = [BASE_LAYER]
        with self.assertRaisesRegex(ValueError, "received image does not match"):
            self.publish()
        self.activate.assert_not_called()
        self.assertEqual(self.deployment.state(), {"active": BASE, "previous": None})

    def test_failed_activation_recovers_baseline_using_its_docker_id(self):
        self.activate.side_effect = [RuntimeError("unhealthy fixture"), None]
        with self.assertRaisesRegex(RuntimeError, "unhealthy fixture"):
            self.publish()
        self.assertEqual([args.args[0] for args in self.activate.call_args_list], [self.release, BASE])
        self.assertEqual(self.deployment.state(), {"active": BASE, "previous": None})

    def test_retained_tag_cannot_be_reloaded_with_different_configuration(self):
        self.publish()
        self.config_digest = "5" * 64
        with self.assertRaisesRegex(ValueError, "refusing to replace a retained release tag"):
            self.publish()
        self.assertEqual(self.docker.call_count, 1)

    def test_recovery_cleans_an_orphan_import_without_pending_state(self):
        del self.images[RELEASE_REF]
        with self.assertRaises(KeyError):
            self.publish()
        self.docker.assert_called_once()
        state = self.deployment.state()
        self.assertNotIn("pending", state)
        self.clean.reset_mock()
        self.deployment.recover(state)
        self.activate.assert_not_called()
        self.clean.assert_called_once_with(state)

    def test_image_cleanup_attempts_other_tags_when_one_removal_fails(self):
        unreachable = f"{deploy.REPOSITORY}:{'b' * 40}"
        removable = f"{deploy.REPOSITORY}:{'c' * 40}"
        self.docker.side_effect = [
            "\n".join([RELEASE_REF, unreachable, removable]),
            subprocess.CalledProcessError(1, ["docker"]),
            "",
        ]
        state = {"active": self.release, "previous": BASE}
        with self.assertRaisesRegex(RuntimeError, "Unable to remove superseded GitLab images"):
            deploy.Deployment.clean(self.deployment, state)
        self.assertEqual([call.args for call in self.docker.call_args_list[1:]], [
            ("image", "rm", unreachable), ("image", "rm", removable),
        ])
