"""Pinned OpenCode release identity."""
import json
from pathlib import Path

_lock = json.loads(Path(__file__).with_name("opencode.lock.json").read_text())
OPENCODE_VERSION = _lock["version"]
OPENCODE_SHA256 = _lock["binary_sha256"]
