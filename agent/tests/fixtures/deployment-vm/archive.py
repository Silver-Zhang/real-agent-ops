"""Package the local release inputs with a content-derived rehearsal identity."""
import hashlib
import io
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile

repo, destination = map(Path, sys.argv[1:])
paths = subprocess.check_output(["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--",
                                 "deployment.toml", "agent/real_agent", "agent/tools", "agent/deploy"], cwd=repo)
for label in ("two", "unhealthy", "bad-runtime"):
    entries = []
    digest = hashlib.sha256()
    for raw in sorted(set(paths.split(b"\0")) - {b""}):
        name = os.fsdecode(raw)
        path = repo / name
        if not path.exists():
            continue
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode):
            raise ValueError(f"unexpected release input: {name}")
        data = path.read_bytes()
        if (label, name) in (("unhealthy", "agent/deploy/control/real-agent-control.service"),
                             ("bad-runtime", "agent/deploy/runtime/real-agent-runtime.service")):
            data = b"\n".join(b"ExecStart=/usr/bin/sleep infinity" if line.startswith(b"ExecStart=") else line
                              for line in data.split(b"\n"))
        member = tarfile.TarInfo(name)
        member.mode = 0o755 if mode & stat.S_IXUSR else 0o644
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
