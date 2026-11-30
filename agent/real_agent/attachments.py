"""Transfer files between a Worker and GitLab project comments."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from unicodedata import category
from urllib.parse import quote, unquote, urlsplit


_UPLOAD_PATH = re.compile(r"(?:/-/project/([0-9]+))?/uploads/([0-9a-f]{32})/([^/]+)")
_TASK_REQUEST = Path("/control/request.json")


def check_filename(name):
    if name in (".", "..") or any(char in ("/", "\\") or category(char) == "Cc" for char in name):
        raise ValueError("invalid attachment filename")


def download_target(base, project, link):
    url = urlsplit(link)
    match = _UPLOAD_PATH.fullmatch(url.path)
    if (url.scheme or url.netloc) and (url.scheme, url.netloc) != (base.scheme, base.netloc):
        raise ValueError("expected an attachment link from the configured GitLab")
    if not match:
        raise ValueError("expected a GitLab project attachment link")
    linked_project, secret, encoded_name = match.groups()
    name = unquote(encoded_name, errors="strict")
    check_filename(name)
    endpoint = f"/api/v4/projects/{linked_project or project}/uploads/{secret}/{quote(name, safe='')}"
    return endpoint, name


def request(endpoint, output, args=(), *, pass_fds=()):
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    token = (credentials / "gitlab-mcp-token").read_text().strip()
    if not token or any(char.isspace() for char in token):
        raise ValueError("invalid GitLab token credential")
    config = "header = " + json.dumps(f"PRIVATE-TOKEN: {token}") + "\n"
    base_url = os.environ["RA_GITLAB_BASE_URL"].rstrip("/")
    result = subprocess.run(
        ["curl", "-q", "--config", "-", "--proto", "=https", "--noproxy", "*",
         "--silent", "--show-error", "--fail", "--max-time", os.environ["RA_GITLAB_HTTP_TIMEOUT"],
         "--cacert", str(credentials / "gitlab-ca-bundle"), "--output", str(output),
         "--write-out", "%{http_code}", *args, "--url", base_url + endpoint],
        input=config, stdout=subprocess.PIPE, text=True, check=False, pass_fds=pass_fds,
    )
    return result.returncode, result.stdout


def download(project, link):
    base = urlsplit(os.environ["RA_GITLAB_BASE_URL"])
    endpoint, name = download_target(base, project, link)
    directory = Path(tempfile.mkdtemp(prefix="ra-attachment-", dir="/tmp"))
    output = directory / name
    try:
        # Leave space for the Agent and other temporary files in this Worker.
        limit = shutil.disk_usage(directory).free // 2
        if not limit:
            raise ValueError("no temporary storage available for the attachment")
        error, status = request(endpoint, output, ("--max-filesize", str(limit)))
        if error == 63:
            raise ValueError(f"attachment exceeds the temporary download limit ({limit} bytes)")
        if error or status != "200":
            raise ValueError(f"attachment download failed (HTTP {status})")
    except Exception:
        shutil.rmtree(directory)
        raise
    return str(output)


def upload(project, file):
    task = json.loads(_TASK_REQUEST.read_bytes())
    if not isinstance(task, dict) or task.get("gitlab_write") is not True:
        raise ValueError("this task does not allow GitLab attachment uploads")
    # O_PATH pins the selected file before checking it, without opening it for I/O.
    fd = os.open(file, os.O_PATH)
    try:
        reference = Path("/proc/self/fd") / str(fd)
        selected = Path(os.readlink(reference))
        if not any(selected.is_relative_to(directory) for directory in ("/tmp", "/workspace", "/build")):
            raise ValueError("select an attachment from /tmp, /workspace, or /build")
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("select a regular file to upload")
        check_filename(selected.name)
        name = selected.name.replace('"', '\\"')
        with tempfile.TemporaryDirectory(prefix="ra-attachment-", dir="/tmp") as directory:
            response = Path(directory) / "response.json"
            error, status = request(f"/api/v4/projects/{project}/uploads", response,
                                    ("--form", f'file=@{reference};filename="{name}"'), pass_fds=(fd,))
            if status.startswith("4"):
                raise ValueError(f"GitLab rejected the attachment upload (HTTP {status})")
            if not error and status == "201":
                try:
                    markdown = json.loads(response.read_bytes()).get("markdown")
                    if isinstance(markdown, str) and markdown.strip():
                        return markdown
                except (AttributeError, OSError, ValueError):
                    pass
    finally:
        os.close(fd)
    raise ValueError("attachment upload unconfirmed; keep the original and do not repeat the upload")


def main():
    parser = argparse.ArgumentParser(prog="ra-attachment", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    get = commands.add_parser("download", help="download a GitLab attachment to task-local /tmp")
    get.add_argument("project_id", type=int)
    get.add_argument("link")
    put = commands.add_parser("upload", help="upload a file and print its GitLab Markdown")
    put.add_argument("project_id", type=int)
    put.add_argument("file")
    args = parser.parse_args()
    try:
        if args.project_id <= 0:
            raise ValueError("expected a positive project ID")
        result = (download(args.project_id, args.link) if args.command == "download"
                  else upload(args.project_id, args.file))
    except (KeyError, OSError, ValueError) as exc:
        parser.exit(1, f"ra-attachment: {exc}\n")
    print(result)


if __name__ == "__main__":
    main()
