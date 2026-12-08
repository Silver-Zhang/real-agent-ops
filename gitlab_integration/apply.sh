#!/usr/bin/env bash
set -euo pipefail

check_only=false
if [[ ${1:-} == --check ]]; then
    check_only=true
    shift
fi
if [[ $# != 1 ]]; then
    printf 'Usage: %s [--check] GITLAB_SOURCE_DIRECTORY\n' "$0" >&2
    exit 2
fi

integration=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
source_dir=$(cd -- "$1" && pwd)
source "$integration/source.sh"
baseline=$(read_gitlab_base "$integration/release/base.json")
read -r version _ <<< "$baseline"
patch="$integration/mr.patch"
overlay="$integration/overlay"

if [[ ! -f "$source_dir/VERSION" ]] || [[ $(<"$source_dir/VERSION") != "$version" ]]; then
    printf 'Expected an isolated GitLab %s source tree.\n' "$version" >&2
    exit 1
fi

if git -C "$source_dir" apply --check "$patch" 2>/dev/null; then
    applied=false
elif git -C "$source_dir" apply --reverse --check "$patch" 2>/dev/null; then
    applied=true
else
    printf 'GitLab MR source does not match the %s integration patch.\n' "$version" >&2
    exit 1
fi

mapfile -d '' sources < <(find "$overlay" -type f -print0 | sort -z)
for file in "${sources[@]}"; do
    relative=${file#"$overlay/"}
    destination="$source_dir/$relative"
    if [[ -e "$destination" ]] && ! cmp -s -- "$file" "$destination"; then
        printf 'Destination differs from this candidate: %s\n' "$relative" >&2
        exit 1
    fi
done

if "$check_only"; then
    exit 0
fi

if ! "$applied"; then
    git -C "$source_dir" apply "$patch"
fi
for file in "${sources[@]}"; do
    relative=${file#"$overlay/"}
    destination="$source_dir/$relative"
    if [[ ! -e "$destination" ]]; then
        install -D -m 0644 -- "$file" "$destination"
    fi
done
