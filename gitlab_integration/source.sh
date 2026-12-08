#!/usr/bin/env bash

read_gitlab_base() {
    python3 -I -B - "$1" <<'PY'
import json
import re
import sys
from pathlib import Path

base = json.loads(Path(sys.argv[1]).read_text())
values = []
for key, pattern in (
    ("version", r"[0-9]+\.[0-9]+\.[0-9]+-ee"),
    ("source_commit", r"[0-9a-f]{40}"),
    ("image_manifest_digest", r"sha256:[0-9a-f]{64}"),
    ("image_config_digest", r"sha256:[0-9a-f]{64}"),
):
    value = base.get(key)
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        sys.exit(f"Invalid GitLab release baseline field: {key}")
    values.append(value)
print(*values)
PY
}

checkout_gitlab_source() {
    local directory=$1 version=$2 commit=$3
    git init --quiet "$directory"
    git -C "$directory" fetch --depth=1 --no-tags https://gitlab.com/gitlab-org/gitlab.git "refs/tags/v$version"
    git -C "$directory" checkout --quiet --detach FETCH_HEAD
    if [[ $(git -C "$directory" rev-parse HEAD) != "$commit" ]]; then
        printf 'GitLab v%s does not match the configured source commit.\n' "$version" >&2
        return 1
    fi
}
