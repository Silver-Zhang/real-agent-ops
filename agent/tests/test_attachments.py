import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from real_agent.attachments import download, download_target, upload


class AttachmentTests(unittest.TestCase):
    base = urlsplit("https://gitlab.example.test")
    secret = "0123456789abcdef" * 2
    link = f"/uploads/{secret}/%E6%8A%A5%E5%91%8A%20v1.txt"

    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        self.task = self.directory / "request.json"
        self.task.write_text('{"gitlab_write": true}')
        self.enterContext(patch("real_agent.attachments._TASK_REQUEST", self.task))

    def test_relative_and_rendered_links_keep_their_project_context(self):
        for link, project in ((self.link, 496), (f"{self.base.geturl()}/-/project/497{self.link}", 497)):
            with self.subTest(link=link):
                self.assertEqual(download_target(self.base, 496, link),
                                 (f"/api/v4/projects/{project}{self.link}", "报告 v1.txt"))

    def test_reject_external_links_and_encoded_path_traversal(self):
        for link in ("https://elsewhere.example.test" + self.link,
                     "//elsewhere.example.test" + self.link,
                     f"/uploads/{self.secret}/%2E%2E",
                     f"/uploads/{self.secret}/%2Fetc%2Fpasswd",
                     f"/uploads/{self.secret}/report%1B.txt"):
            with self.subTest(link=link), self.assertRaises(ValueError):
                download_target(self.base, 496, link)

    def test_uncertain_upload_is_attempted_once_and_preserves_the_file(self):
        with patch("real_agent.attachments.request", return_value=(22, "503")) as request:
            file = self.directory / "result.txt"
            file.write_text("result")
            with self.assertRaisesRegex(ValueError, "upload unconfirmed"):
                upload(496, file)
            request.assert_called_once()
            self.assertEqual(file.read_text(), "result")

    def test_upload_rejects_symlink_to_system_file(self):
        file = self.directory / "result.txt"
        file.symlink_to("/etc/hosts")
        with self.assertRaisesRegex(ValueError, "select an attachment from"):
            upload(496, file)

    def test_dry_run_cannot_send_an_upload(self):
        self.task.write_text('{"gitlab_write": false}')
        with patch("real_agent.attachments.request") as request:
            with self.assertRaisesRegex(ValueError, "does not allow"):
                upload(496, self.directory / "result.txt")
            request.assert_not_called()

    def test_download_limits_transfer_and_cleans_partial_file(self):
        directory = self.directory / "download"
        directory.mkdir()

        def exceed_limit(endpoint, output, args):
            self.assertEqual(args, ("--max-filesize", "64"))
            output.write_bytes(b"x" * 64)
            return 63, "200"

        with (patch.dict(os.environ, {"RA_GITLAB_BASE_URL": self.base.geturl()}),
              patch("real_agent.attachments.tempfile.mkdtemp", return_value=str(directory)),
              patch("real_agent.attachments.shutil.disk_usage", return_value=SimpleNamespace(free=128)),
              patch("real_agent.attachments.request", side_effect=exceed_limit)):
            with self.assertRaisesRegex(ValueError, "exceeds the temporary download limit"):
                download(496, self.link)
        self.assertFalse(directory.exists())

    def test_upload_pins_the_selected_file_when_its_path_is_replaced(self):
        file = self.directory / "result.txt"
        file.write_bytes(b"original")

        def upload_file(endpoint, output, args, *, pass_fds):
            replacement = self.directory / "replacement.txt"
            replacement.write_bytes(b"replacement")
            replacement.replace(file)
            fd, = pass_fds
            reference = Path(f"/proc/self/fd/{fd}")
            self.assertEqual(args, ("--form", f'file=@{reference};filename="result.txt"'))
            self.assertEqual(reference.read_bytes(), b"original")
            output.write_text('{"markdown": "uploaded"}')
            return 0, "201"

        with patch("real_agent.attachments.request", side_effect=upload_file):
            self.assertEqual(upload(496, file), "uploaded")
