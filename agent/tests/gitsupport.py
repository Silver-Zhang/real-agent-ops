"""Local git fixtures for the workspace tests.

Everything runs against throw-away repositories under a temporary directory.
No network, no GitLab, no RMC: the tests exercise the same code paths the
service uses (``git clone --bare``, worktrees, fetch, ff-only merge) against a
repository we can advance at will.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

GIT = "git"

_ENV = {
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_CONFIG_NOSYSTEM": "1",
    "LC_ALL": "C",
}


def git(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.update(_ENV)
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    result = subprocess.run([GIT, *args], cwd=str(cwd), env=env, capture_output=True,
                            text=True, check=False)
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr or result.stdout}")
    return result


class Origin:
    """A working repository plus the bare repository that acts as 'origin'."""

    def __init__(self, root: Path, branch: str = "main"):
        self.root = root
        self.branch = branch
        self.work = root / "seed"
        self.bare = root / "origin.git"
        self.work.mkdir(parents=True)
        git("init", "--quiet", cwd=self.work)
        git("checkout", "--quiet", "-b", branch, cwd=self.work)
        self.commit({"README.md": "seed\n"}, message="seed")
        git("clone", "--bare", "--quiet", str(self.work), str(self.bare), cwd=root)

    @property
    def url(self) -> str:
        return str(self.bare)

    def commit(self, files: dict[str, str], message: str = "change") -> str:
        for name, content in files.items():
            target = self.work / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        git("add", "-A", cwd=self.work)
        git("commit", "--quiet", "-m", message, cwd=self.work)
        return self.head

    def push(self) -> str:
        git("push", "--quiet", str(self.bare), self.branch, cwd=self.work)
        return self.head

    def new_branch(self, name: str, files: dict[str, str], message: str = "branch") -> str:
        """Create ``name`` from the current branch, push it, and return its head."""
        git("checkout", "--quiet", "-b", name, cwd=self.work)
        sha = self.commit(files, message=message)
        git("push", "--quiet", str(self.bare), name, cwd=self.work)
        git("checkout", "--quiet", self.branch, cwd=self.work)
        return sha

    def set_bare_head(self, branch: str) -> None:
        """Make ``branch`` the bare repository's default (what origin/HEAD means)."""
        git("symbolic-ref", "HEAD", f"refs/heads/{branch}", cwd=self.bare)

    def branch_head(self, branch: str) -> str:
        return git("rev-parse", branch, cwd=self.bare).stdout.strip()

    @property
    def head(self) -> str:
        return git("rev-parse", "HEAD", cwd=self.work).stdout.strip()


def head_of(path: Path) -> str:
    return git("rev-parse", "HEAD", cwd=path).stdout.strip()


def status_porcelain(path: Path) -> str:
    return git("status", "--porcelain", cwd=path).stdout
