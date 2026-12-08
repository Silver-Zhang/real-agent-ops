#!/usr/bin/env bash
set -euo pipefail
umask 077

release=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch="/tmp/ra-ci-gitlab-web.$CI_JOB_ID"
engine=(podman --root "$scratch/store" --runroot "$scratch/run" --tmpdir "$scratch/libpod")

clean() {
    local directory=$1 containers
    [[ -d $directory && ! -L $directory && -O $directory ]] || return 0
    local -a storage=(podman --root "$directory/store" --runroot "$directory/run" --tmpdir "$directory/libpod")
    mkdir -p -- "$directory/tmp" || return 1
    if [[ -d $directory/store ]]; then
        containers=$(TMPDIR="$directory/tmp" "${storage[@]}" ps --all --external --quiet) || return 1
        if [[ -n $containers ]]; then
            local -a ids
            mapfile -t ids <<< "$containers"
            TMPDIR="$directory/tmp" "${storage[@]}" rm --force --volumes "${ids[@]}" >/dev/null || return 1
        fi
    fi
    # Enter the rootless namespace without recreating the job storage on exit.
    env -u TMPDIR podman unshare bash -ec '
        overlay="$1/store/overlay"
        overlay_mounted=false
        mounts=$(findmnt --raw --noheadings --output TARGET)
        while IFS= read -r mount; do
            case "$mount" in
                "$overlay") overlay_mounted=true ;;
                "$1"|"$1"/*) printf "GitLab web scratch still mounted: %s\n" "$mount" >&2; exit 1 ;;
            esac
        done <<< "$mounts"
        if "$overlay_mounted"; then umount -- "$overlay"; fi
        rm -rf --one-file-system -- "$1"
    ' cleanup "$directory" || return 1
    [[ ! -e $directory ]]
}

finish() {
    local status=$?
    if ! clean "$scratch"; then
        printf 'GitLab web scratch cleanup incomplete: %s\n' "$scratch" >&2
        if (( status == 0 )); then status=1; fi
    fi
    exit "$status"
}

if [[ ${1:-} == --clean ]]; then
    finish
fi

# CI's existing resource group serializes jobs using this Runner-local workspace.
for abandoned in /tmp/ra-ci-gitlab-web.*; do
    [[ ${abandoned##*.} =~ ^[0-9]+$ && $abandoned != "$scratch" ]] || continue
    clean "$abandoned" || printf 'GitLab web scratch cleanup incomplete: %s\n' "$abandoned" >&2
done
mkdir "$scratch"
trap finish EXIT
export TMPDIR="$scratch/tmp"
mkdir -- "$TMPDIR"
revision=$CI_COMMIT_SHA
ref="localhost/real-gitlab-web:$revision"
bash "$release/build.sh" "$scratch" "$revision" "${engine[@]}"
bash "$release/smoke.sh" "$ref" "${engine[@]}"
read -r config_digest < <("${engine[@]}" image inspect --format '{{.Id}}' "$ref")
config_digest=${config_digest#sha256:}
"${engine[@]}" save --format docker-archive "$ref" | gzip -1 > "$scratch/image.tar.gz"
read -r digest _ < <(sha256sum "$scratch/image.tar.gz")
printf 'GitLab web configuration SHA256 %s, archive SHA256 %s\n' "$config_digest" "$digest"

# Skip this candidate if main now contains different GitLab image inputs.
git fetch --quiet --no-tags origin "refs/heads/$CI_DEFAULT_BRANCH"
if ! git diff --quiet "$revision" FETCH_HEAD -- \
    gitlab_integration/apply.sh \
    gitlab_integration/mr.patch \
    gitlab_integration/source.sh \
    gitlab_integration/overlay/ \
    gitlab_integration/release/; then
    printf 'A newer GitLab web candidate supersedes %s\n' "$revision"
    exit 0
fi
{
    printf '%s\n' "$revision" "$digest" "$config_digest"
    cat "$scratch/image.tar.gz"
} | ssh -T -F "$HOME/.ssh/real-gitlab-web-deploy.conf" real-gitlab-production
