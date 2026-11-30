"""Prepare the successful and deliberately failing deployment archives."""
import hashlib
import io
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile

RELEASE_PATHS = ("deployment.toml", "agent/real_agent", "agent/tools", "agent/deploy")
FAULTS = {
    "unhealthy": "agent/deploy/control/real-agent-control.service",
    "bad-runtime": "agent/deploy/runtime/real-agent-runtime.service",
}


def working_tree_files(repo):
    paths = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", *RELEASE_PATHS],
        cwd=repo,
    )
    for raw in sorted(set(paths.split(b"\0")) - {b""}):
        name = os.fsdecode(raw)
        path = repo / name
        if not path.exists():
            continue
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode):
            raise ValueError(f"unexpected release input: {name}")
        yield name, 0o755 if mode & stat.S_IXUSR else 0o644, path.read_bytes()


def committed_files(path):
    with tarfile.open(path, mode="r:") as archive:
        for member in archive:
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError(f"unexpected release input: {member.name}")
            yield member.name, member.mode, archive.extractfile(member).read()


def write_fixture(destination, label, files):
    fault = FAULTS.get(label)
    if fault is not None and all(name != fault for name, _, _ in files):
        raise ValueError(f"missing fault injection input: {fault}")
    entries = []
    digest = hashlib.sha256()
    for name, mode, data in files:
        if name == fault:
            data = b"\n".join(b"ExecStart=/usr/bin/sleep infinity" if line.startswith(b"ExecStart=") else line
                              for line in data.split(b"\n"))
        member = tarfile.TarInfo(name)
        member.mode = mode
        member.size = len(data)
        digest.update(member.tobuf() + data)
        entries.append((member, data))

    identity = digest.hexdigest()[:40]
    (destination / f"{label}.sha").write_text(identity + "\n")
    with tarfile.open(destination / f"{label}.tar", "w", pax_headers={"comment": identity}) as archive:
        directories = {parent for member, _ in entries for parent in Path(member.name).parents if parent != Path(".")}
        for directory in sorted(directories):
            info = tarfile.TarInfo(str(directory))
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            archive.addfile(info)
        for member, data in entries:
            archive.addfile(member, io.BytesIO(data))


def main():
    repo, destination = map(Path, sys.argv[1:])
    candidate = destination / "two.tar"
    if candidate.is_file():
        with candidate.open("rb") as source:
            commit = subprocess.check_output(["git", "get-tar-commit-id"], stdin=source, text=True)
        (destination / "two.sha").write_text(commit)
        files = list(committed_files(candidate))
    else:
        files = list(working_tree_files(repo))
        write_fixture(destination, "two", files)
    for label in FAULTS:
        write_fixture(destination, label, files)


if __name__ == "__main__":
    main()
