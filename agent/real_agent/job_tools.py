"""Reconcile edit journals left by older Workers without replaying edits."""
import hashlib
import json
import os
from pathlib import Path

from .evidence import sync_directory
from .handoff import source_name
from .local_runtime import _write_json


def recover_edits(manager, identity, directory):
    """Resolve interrupted edits by observation only. Never overwrite source.

    Legacy intents lacking preimage identity can only be accepted if already
    completed. A malformed/truncated audit is evidence, not permission to retry.
    """
    directory = Path(directory)
    audit = directory / "audit.jsonl"
    if not audit.exists(): return
    try:
        pending = {}
        contents = audit.read_text()
        if contents and not contents.endswith("\n"): raise ValueError("incomplete audit frame")
        for line in contents.splitlines():
            record = json.loads(line)
            action = record["action"]
            key = record.get("transaction", record.get("path"))
            if action == "edit-intent":
                if key in pending: raise ValueError("ambiguous edit transaction")
                pending[key] = record
            elif action in ("edit-complete", "edit-rejected-restored", "edit-recovered-before", "edit-recovered-applied"):
                pending.pop(key, None)
        if pending and manager is None:
            raise ValueError("pending legacy edits require their original workspace and operator review")
        for key, record in pending.items():
            source_name(record["path"])
            target = manager.paths_for(identity).src / record["path"]
            source = manager.paths_for(identity).src
            if any(source.rglob(".agent-edit-*")) or any(source.rglob(".agent-rollback-*")):
                raise ValueError("unconfirmed source staging files retained")
            for part in (target, *target.parents):
                if part == source.parent: break
                if part.is_symlink(): raise ValueError("source link during recovery")
            if target.exists() and (not target.is_file() or target.stat().st_nlink != 1):
                raise ValueError("nonregular edit target")
            before, after = record["before"], record["after"]
            if "preimage" not in record: raise ValueError("legacy unresolved edit")
            if before is not None:
                name = source_name(record["preimage"])
                preimage = directory / name
                if (not name.startswith("rescue/") or preimage.is_symlink()
                        or preimage.stat().st_size > 1024**2
                        or hashlib.sha256(preimage.read_bytes()).hexdigest() != before):
                    raise ValueError("unverified preimage")
            current = None
            if target.exists():
                if target.stat().st_size > 1024**2: raise ValueError("unbounded edit target")
                current = hashlib.sha256(target.read_bytes()).hexdigest()
            if current != before and current != after:
                raise ValueError("edit source outcome uncertain")
            # The inactive view is never reused. A new note exports afresh.
            result = {"action": "edit-recovered-before" if current == before else "edit-recovered-applied",
                      "transaction": key, "path": record["path"], "sha256": current}
            with audit.open("a") as output:
                output.write(json.dumps(result, sort_keys=True) + "\n");output.flush();os.fsync(output.fileno())
            sync_directory(directory)
    except Exception:
        _write_json(directory / "WORKSPACE-REVIEW.json", {"reason": "edit transaction outcome uncertain"})
        raise ValueError("source transaction requires operator review") from None
